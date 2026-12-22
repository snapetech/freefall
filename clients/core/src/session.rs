//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults are the safe ones: dry-run mode (plan, post nothing), full-screen
//! capture unless the user picks Private mode, confirmations denied by a
//! client without UI, Esc twice stops everything.

use std::collections::{HashMap, VecDeque};
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::backend::{AxAction, Backends};
use crate::lines::{self, Line};
use crate::media::{self, MediaKind};
use crate::owner;
use crate::plan::{self, Mapping};
use crate::privacy::{self, CaptureScope, FrameGuard, MAX_VALUE_CHARS, TargetBinding};
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent};
use crate::transport::{Incoming, Transport};

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "freefall-windows/0.2".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub drive_consent: bool,
    pub confirm: ConfirmPolicy,
    /// `platform` in session.create (macos, windows, linux): the brain plans
    /// ctrl shortcuts on Windows and Linux. From the client name by default.
    pub platform: Option<String>,
    /// Request the planner key hint only when we can check instant commands locally.
    pub check_planner_key: bool,
    /// The token the launcher started the brain with. Set: `start` sends
    /// the owner proof and fails unless the brain proves the same token, so
    /// nothing is captured for a program that only holds the port.
    pub owner_token: Option<String>,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::DryRun,
            scope: CaptureScope::FullScreen { display: 1 },
            drive_consent: false,
            confirm: ConfirmPolicy::Deny,
            platform: platform_of(client_name).map(str::to_string),
            check_planner_key: false,
            owner_token: None,
        }
    }
}

/// `start` with an owner token, when the brain did not prove it holds it.
pub const NOT_OURS: &str = "brain not verified: the program at the brain's address did not prove it is the brain \
     this launch started, so nothing was sent. Another program may hold the port; close Freefall and start it again";

/// The brain's close reason when it serves only the app that started it
/// (in the brain's server/__init__.py).
const OWNER_ONLY_REASON: &str = "serves only the app that started it";

/// Said instead of a bare close when another Freefall's brain holds the port.
pub const ANOTHER_FREEFALL: &str = "another Freefall is running, and its brain serves only the Freefall that started it, \
     so this run sent nothing. Close that Freefall first (on Windows, the \"Freefall brain\" window on the taskbar), \
     then start Freefall again";

/// What the brain may send before the first frame: normally just a label.
const CONSENT_MESSAGES: usize = 64;
const CONSENT_BYTES: usize = 1024 * 1024;

fn closed(reason: Option<String>) -> String {
    match reason {
        Some(r) => format!("brain closed the session: {r}"),
        None => "brain closed the session".into(),
    }
}

/// A session refused because another Freefall started the brain gets the
/// plain words; any other error stays as it is.
fn another_freefall(error: String) -> String {
    if error.contains(OWNER_ONLY_REASON) {
        ANOTHER_FREEFALL.into()
    } else {
        error
    }
}

/// Drains the user's input since the last call (the OS monitor).
pub type UserMonitor = Box<dyn FnMut() -> Vec<UserEvent>>;

// Frame mappings by seq, about one a second. A command names the frame its
// model saw, and a thinking model can take longer than 16 s, so keep a
// minute's worth like the macOS app (64). A mapping is a few numbers.
const KEEP_FRAMES: usize = 64;
pub const STATE_LAG: Duration = Duration::from_millis(1200);
const POINTER_STEP: f64 = 50.0;
const KEEP_TABLES: usize = 8;

/// One line break is one character, however the app writes it.
fn line_ends(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}

/// Whether the field still holds `before`. Only the start of a long text is read.
fn holds(now: Option<&String>, before: &str) -> bool {
    let Some(now) = now else { return false };
    let (read, before) = (line_ends(now), line_ends(before));
    read == before || now.chars().count() >= MAX_VALUE_CHARS && before.starts_with(&read)
}

const POINTER_REFUSAL_HINT: &str =
    "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
const KEYBOARD_REFUSAL_HINT: &str = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";

struct InputRefusal {
    cmd_id: String,
    hint: &'static str,
}

/// Only attribute refusals when the plan identifies exactly one input family.
fn refusal_hint(events: &[plan::PlannedEvent]) -> Option<&'static str> {
    let (mut pointer, mut keys) = (false, false);
    for e in events {
        match e {
            plan::PlannedEvent::MouseMove { .. }
            | plan::PlannedEvent::MouseDown { .. }
            | plan::PlannedEvent::MouseUp { .. }
            | plan::PlannedEvent::Scroll { .. } => pointer = true,
            plan::PlannedEvent::KeyDown { .. }
            | plan::PlannedEvent::KeyUp { .. }
            | plan::PlannedEvent::Unicode { .. } => keys = true,
            plan::PlannedEvent::Sleep { .. } => {}
        }
    }
    match (pointer, keys) {
        (true, false) => Some(POINTER_REFUSAL_HINT),
        (false, true) => Some(KEYBOARD_REFUSAL_HINT),
        _ => None,
    }
}

/// Puts the safety gate's questions to the user without blocking the session:
/// frames, Esc twice and takeover go on while a question is open.
pub trait Confirmer {
    /// Show the question. An error means no one can be asked: the answer is no.
    fn ask(&mut self, request: &ConfirmRequest) -> Result<(), String>;
    /// The answers since the last call, as (confirm_id, approved).
    fn answers(&mut self) -> Vec<(String, bool)>;
    /// Called right before a command posts input: an error refuses it. An
    /// approved command must still go where it was going when the user was asked.
    fn ready(&mut self, _cmd_id: &str) -> Result<(), String> {
        Ok(())
    }
}

struct SavedTable {
    id: String,
    size: [u32; 2],
    entries: Vec<privacy::TableEntry>,
    truncated: bool,
}

pub struct Client<T: Transport> {
    pub cfg: ClientConfig,
    t: T,
    /// Brain messages read for keepalive, in wire order, until consent is granted.
    pending: VecDeque<String>,
    b: Backends,
    /// Successful button holds when the backend does not identify the button.
    unreported_buttons: plan::Held,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    /// Keyboard focus observed beside each frame, with the count of our own
    /// actions completed before that capture.
    focus: VecDeque<(u32, u64, Option<Vec<i32>>)>,
    acted: u64,
    guard: FrameGuard,
    tables: VecDeque<SavedTable>,
    /// What a field holds after a `type #N`, by list and number, and the number of
    /// that line in `lines`. The lines of one turn all carry the list from its
    /// start, so the next one finds our own text.
    typed: HashMap<(String, u32), (String, u64)>,
    lines: u64,
    table_serial: u32,
    arbiter: InputArbiter,
    /// Commands not finished yet, the running one first.
    queue: VecDeque<WireCommand>,
    /// When the `wait` at the front of the queue is over.
    wake: Option<Instant>,
    /// Results not sent yet.
    finished: Vec<CommandResult>,
    stopped: bool,
    /// The last capture found no visible window of the shared app.
    hidden: bool,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// Asks the user what the gate asks. None: `cfg.confirm` answers.
    confirmer: Option<Box<dyn Confirmer>>,
    last_ran: Option<(String, Instant)>,
    last_state: Option<ClientState>,
    pub state_lag: Duration,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
    /// Local Windows diagnostics, kept separate from the session log and wire results.
    refusals: Vec<InputRefusal>,
}

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        Client {
            cfg,
            t,
            pending: VecDeque::new(),
            b,
            unreported_buttons: plan::Held::default(),
            started: Instant::now(),
            ids: 0,
            session: None,
            seq: 0,
            frames: VecDeque::new(),
            focus: VecDeque::new(),
            acted: 0,
            guard,
            tables: VecDeque::new(),
            typed: HashMap::new(),
            lines: 0,
            table_serial: 0,
            arbiter: InputArbiter::new(),
            queue: VecDeque::new(),
            wake: None,
            finished: Vec::new(),
            stopped: false,
            hidden: false,
            monitor: None,
            confirmer: None,
            last_ran: None,
            last_state: None,
            state_lag: STATE_LAG,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
            refusals: Vec::new(),
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        let mut modes = vec![Mode::DryRun];
        if self.cfg.mode != Mode::DryRun {
            modes.push(self.cfg.mode);
        }
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if target_app.is_some() {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables need a bound target
        }
        if self.cfg.check_planner_key {
            capabilities.push(CAPABILITIES[2].to_string()); // planner.key
        }
        // The brain uses the first display until the frame metadata arrives.
        let mut displays = self.b.capture.displays();
        if self.cfg.platform.as_deref() == Some("windows")
            && let CaptureScope::Private { display, .. } = self.cfg.scope
            && let Some(index) = displays.iter().position(|d| d.id == display)
        {
            displays[..=index].rotate_right(1);
        }
        let mut create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays,
            modes,
            mode: self.cfg.mode,
            input_backend: if self.cfg.mode.posts_nothing() {
                "dry-run".into()
            } else {
                self.b.input.name().into()
            },
            target_app,
            capabilities,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            platform: self.cfg.platform.clone(),
            owner_nonce: None,
            owner_proof: None,
        };
        let mut expected = None;
        if let Some(token) = &self.cfg.owner_token {
            let nonce = owner::random_hex()?;
            create.owner_proof = Some(owner::proof(token, owner::Role::App, &nonce));
            expected = Some(owner::proof(token, owner::Role::Brain, &nonce));
            create.owner_nonce = Some(nonce);
        }
        self.send(ev::SESSION_CREATE, &create)?;
        let deadline = Instant::now() + timeout;
        let Some(expected) = expected else {
            while Instant::now() < deadline {
                let event = self.pump(deadline - Instant::now()).map_err(another_freefall)?;
                if let Some(BrainEvent::SessionCreated(c)) = event {
                    return Ok(c);
                }
            }
            return Err("no session.created from the brain".into());
        };
        // Until the brain proves the token, nothing it sends is acted on:
        // only session.created is read and every other event is dropped (no
        // command runs, no element table or confirmation reply goes out), as
        // in the Mac app. A brain started with a token closes a session that
        // does not prove it; one that does not answer is no more ours.
        while Instant::now() < deadline {
            let text = match self.t.recv(deadline - Instant::now()) {
                Ok(None) | Ok(Some(Incoming::Binary(_))) => continue,
                Ok(Some(Incoming::Text(t))) => t,
                Ok(Some(Incoming::Closed)) => {
                    let why = closed(self.t.close_reason());
                    return Err(another_freefall(format!("{NOT_OURS} ({why})")));
                }
                Err(e) => return Err(format!("{NOT_OURS} ({e})")),
            };
            let Ok(BrainEvent::SessionCreated(c)) = BrainEvent::parse(&text) else {
                continue;
            };
            if !c.owner_proof.as_deref().is_some_and(|p| owner::matches(p, &expected)) {
                return Err(NOT_OURS.into());
            }
            self.handle(&BrainEvent::SessionCreated(c.clone()))?;
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        if self.stopped {
            return Ok(());
        }
        self.send(ev::INPUT_TEXT_APPEND, &json!({ "text": text }))
    }

    pub fn send_request(&mut self, text: &str) -> Result<(), String> {
        self.publish_state()?;
        self.send_text(text)
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        if self.stopped || self.guard.tripped().is_some() {
            return Ok(false);
        }
        if self.t.behind() {
            self.log.push("no frame: the brain has not read the last one".into());
            return Ok(false);
        }
        // Live layout first (#748): bounds, windows and input must agree
        // with the OS right now, not with startup coordinates.
        self.b.capture.refresh();
        let display = self.cfg.scope.display();
        let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
        let windows = self.b.capture.windows();
        let plan = match privacy::plan_capture(&self.cfg.scope, bounds, &windows) {
            Ok(p) => p,
            Err(why) => {
                self.hidden = why == privacy::Refusal::NoTargetWindow;
                self.log.push(format!("no frame: {why:?}"));
                return Ok(false);
            }
        };
        // Commands run in this same loop, so every input acknowledged so far
        // was posted before this instant and none during the grab.
        let captured = self.now();
        let focused = self.binding().and_then(|target| self.b.ax.focused(target));
        let frame = self.b.capture.grab(display, &plan)?;
        // A stop or a takeover during the grab is reported here. The brain
        // treats any later frame as newer, so discard this older one.
        if self.poll_user()? != Decision::Ignore {
            return Ok(false);
        }
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.log
                .push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        self.hidden = false;
        self.seq += 1;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        let private = plan.keep.is_some();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / plan.region[2],
            changed_rect: None,
            region: private.then_some(plan.region),
            windows: plan.windows,
            captured: Some(captured),
        };
        self.send(ev::FRAME_META, &meta)?;
        self.focus.push_back((seq, self.acted, focused));
        if self.focus.len() > KEEP_FRAMES {
            self.focus.pop_front();
        }
        self.frames.push_back((
            seq,
            Mapping {
                region: plan.region,
                frame: size,
            },
        ));
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        if let Some(target) = self.binding() {
            self.send_table(target, seq, plan.region, size)?;
        }
        Ok(true)
    }

    /// Whether the bound app instance has ended or its pid was reused.
    pub fn app_closed(&self) -> bool {
        self.binding()
            .is_some_and(|target| self.b.probe.start_time(target.pid) != Some(target.start_time))
    }

    /// Whether the bound app ended in a crash.
    pub fn app_crashed(&self) -> bool {
        self.binding().is_some_and(|target| self.b.probe.crashed(target))
    }

    /// The process is still running, but its last capture found no window.
    pub fn app_hidden(&self) -> bool {
        self.hidden && !self.app_closed()
    }

    /// Whether plain keyboard input would go to a different control than the
    /// one that had focus for this screenshot. Read twice so controls whose
    /// identity changes on every UIA read do not create false refusals.
    fn keyboard_moved(&mut self, line: &Line, seq: u32) -> bool {
        if self.cfg.mode == Mode::DryRun || !matches!(line, Line::Type { .. } | Line::Press { .. }) {
            return false;
        }
        let Some(target) = self.binding() else { return false };
        let Some((_, acted, Some(planned))) = self.focus.iter().find(|(s, ..)| *s == seq) else {
            return false;
        };
        if *acted != self.acted {
            return false; // our own earlier input may have moved the focus
        }
        let planned = planned.clone();
        let now = self.b.ax.focused(target);
        now.as_ref().is_some_and(|now| now != &planned) && self.b.ax.focused(target) == now
    }

    fn send_table(&mut self, target: TargetBinding, seq: u32, region: [f64; 4], size: [u32; 2]) -> Result<(), String> {
        let tree = self.b.ax.tree(target, region, size)?;
        if self.stopped_during_read()? {
            return Ok(());
        }
        let (entries, table_truncated) = privacy::table_entries(&tree, target, size);
        let truncated = table_truncated || self.b.ax.cut_short();
        if let Some(last) = self.tables.back()
            && last.size == size
            && last.entries == entries
            && last.truncated == truncated
        {
            let table = last.id.clone();
            self.typed.retain(|(t, _), _| *t != table);
            return self.send(
                ev::AX_ELEMENTS,
                &AxElements {
                    table,
                    frame_seq: seq,
                    frame: size,
                    elements: None,
                    truncated: None,
                    unchanged: Some(true),
                },
            );
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        let elements = entries.iter().map(|e| e.element.clone()).collect();
        self.tables.push_back(SavedTable {
            id: table.clone(),
            size,
            entries,
            truncated,
        });
        while self.tables.len() > KEEP_TABLES {
            if let Some(old) = self.tables.pop_front() {
                self.typed.retain(|(t, _), _| *t != old.id);
            }
        }
        self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
            },
        )
    }

    /// Reading the WebSocket answers pings. Borrow just the transport while
    /// the terminal blocks, never the OS backends or the command dispatcher.
    pub(crate) fn during_consent(&mut self, ask: impl FnOnce() -> Result<(), String>) -> Result<(), String>
    where
        T: Send,
    {
        let (transport, pending) = (&mut self.t, &mut self.pending);
        std::thread::scope(|scope| {
            // Dropping the sender also stops the reader if the prompt unwinds.
            let (done, waiting) = std::sync::mpsc::channel::<()>();
            let reader = std::thread::Builder::new()
                .spawn_scoped(scope, move || {
                    // Normally just the initial label. Bound both bytes and
                    // message count even if the question stays open indefinitely.
                    let mut remaining = CONSENT_BYTES;
                    loop {
                        match transport.recv(Duration::from_millis(50))? {
                            Some(Incoming::Closed) => return Err(closed(transport.close_reason())),
                            Some(Incoming::Text(text)) => {
                                if pending.len() >= CONSENT_MESSAGES || text.len() > remaining {
                                    return Err("too much data while waiting for consent".into());
                                }
                                remaining -= text.len();
                                pending.push_back(text);
                            }
                            // As in pump, audio is unused by this client.
                            Some(Incoming::Binary(_)) | None => {}
                        }
                        if !matches!(waiting.try_recv(), Err(std::sync::mpsc::TryRecvError::Empty)) {
                            return Ok(());
                        }
                    }
                })
                .map_err(|e| format!("cannot start consent reader: {e}"))?;
            let decision = ask();
            drop(done);
            decision.and(reader.join().expect("consent reader panicked"))
        })
    }

    /// One bounded pass over what the brain already sent, before the first
    /// frame: a close queued behind a label stops the run here. A close that
    /// arrives later is handled where it arrives.
    pub(crate) fn closed_before_capture(&mut self) -> Result<(), String> {
        let mut remaining = CONSENT_BYTES.saturating_sub(self.pending.iter().map(String::len).sum());
        let mut seen = self.pending.len();
        loop {
            let incoming = self.t.recv(Duration::ZERO)?;
            if incoming.is_some() {
                seen += 1;
            }
            match incoming {
                None => return Ok(()),
                Some(Incoming::Closed) => return Err(closed(self.t.close_reason())),
                _ if seen > CONSENT_MESSAGES => return Err("too much data while waiting for consent".into()),
                Some(Incoming::Text(text)) => {
                    if text.len() > remaining {
                        return Err("too much data while waiting for consent".into());
                    }
                    remaining -= text.len();
                    self.pending.push_back(text);
                }
                // As in pump, audio is unused by this client.
                Some(Incoming::Binary(_)) => {}
            }
        }
    }

    /// Receive and handle at most one message, and carry on after a `wait`
    /// that is over. Returns early when a `wait` ends before `timeout`.
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        self.send_answers()?;
        let left = |t: Instant| t.saturating_duration_since(Instant::now());
        let timeout = self.wake.map_or(timeout, |t| timeout.min(left(t)));
        let incoming = match self.pending.pop_front() {
            Some(text) => Some(Incoming::Text(text)),
            None => self.t.recv(timeout)?,
        };
        let text = match incoming {
            // Only when nothing has arrived: a stop already sent comes first.
            None => {
                self.run_queue()?;
                self.publish_state()?;
                return Ok(None);
            }
            Some(Incoming::Binary(_)) => return Ok(None), // agent voice: not in this skeleton
            Some(Incoming::Closed) => return Err(closed(self.t.close_reason())),
            Some(Incoming::Text(t)) => t,
        };
        let event = BrainEvent::parse(&text)?;
        self.handle(&event)?;
        Ok(Some(event))
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => self.session = Some(c.session.clone()),
            BrainEvent::Label(l) => {
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS, what is left never runs and
                    // nothing stays held; the brain forgets its holds here too.
                    self.queue.clear();
                    self.wake = None;
                    self.release_input();
                }
                self.labels.push(l.label.clone());
            }
            BrainEvent::Say(s) => self.said.push(s.text.clone()),
            BrainEvent::Error(e) => self.log.push(format!("brain error {}: {}", e.code, e.message)),
            BrainEvent::Commands(c) => {
                self.queue.extend(c.cmds.iter().cloned());
                if self.wake.is_some() {
                    // A stop may already be behind this batch. Even an expired
                    // wait resumes only when pump finds the inbox empty.
                    self.poll_user()?;
                } else {
                    self.run_queue()?;
                }
            }
            BrainEvent::ConfirmRequest(r) => {
                if let Some(asker) = self.confirmer.as_mut().filter(|_| !self.stopped) {
                    match asker.ask(r) {
                        Ok(()) => {
                            self.log.push(format!("asking you: {}", r.summary));
                            return Ok(());
                        }
                        Err(why) => self.log.push(why),
                    }
                }
                let approved = self.cfg.confirm == ConfirmPolicy::Approve && !self.stopped;
                self.log.push(format!("confirm {:?}: {}", approved, r.summary));
                self.send_confirm(r.confirm_id.clone(), approved)?;
            }
            BrainEvent::AxQuery(q) => {
                // Only the bound target's elements; without one, nothing (no other app is read).
                let (elements, frame) = match (self.binding(), self.frames.back().map(|(_, m)| *m)) {
                    (Some(target), Some(m)) => {
                        let tree = match self.b.ax.tree(target, m.region, m.frame) {
                            Err(_) if self.app_closed() => Vec::new(),
                            result => result?,
                        };
                        if self.stopped_during_read()? {
                            return Ok(());
                        }
                        (privacy::element_table(&tree, target, m.frame).0, Some(m.frame))
                    }
                    _ => (Vec::new(), None),
                };
                let app = match &self.cfg.scope {
                    CaptureScope::Private { name, .. } => Some(name.clone()),
                    CaptureScope::FullScreen { .. } => None,
                };
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        query_id: q.query_id.clone(),
                        app,
                        elements,
                        frame,
                    },
                )?;
            }
            BrainEvent::TaskUpdated(_) | BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    fn send_confirm(&mut self, confirm_id: String, approved: bool) -> Result<(), String> {
        self.send(ev::CONFIRM_REPLY, &ConfirmReply { confirm_id, approved })
    }

    fn send_answers(&mut self) -> Result<(), String> {
        let answers = self.confirmer.as_mut().map(|c| c.answers()).unwrap_or_default();
        for (id, approved) in answers {
            self.log
                .push(format!("you answered: {}", if approved { "allow" } else { "no" }));
            self.send_confirm(id, approved)?;
        }
        Ok(())
    }

    /// Run queued commands up to a `wait` that is not over, and send their
    /// results. It never sleeps: frames, queries and stop go on meanwhile.
    fn run_queue(&mut self) -> Result<(), String> {
        while let Some(c) = self.queue.front().cloned() {
            // The user moves first: a takeover or Esc twice since the last
            // command NACKs the rest, which then never run.
            if self.poll_user()? != Decision::Ignore {
                break;
            }
            if let Ok(Line::Wait { ms }) = lines::parse(&c.line)
                && !self.stopped
            {
                let now = Instant::now();
                if now < *self.wake.get_or_insert(now + Duration::from_millis(ms)) {
                    break;
                }
                self.wake = None;
            }
            let result = self.execute(&c);
            self.last_ran = Some((c.cmd_id.clone(), Instant::now()));
            self.finished.push(result);
            self.queue.pop_front();
        }
        self.send_results()
    }

    fn send_results(&mut self) -> Result<(), String> {
        if self.finished.is_empty() {
            return Ok(());
        }
        let results = std::mem::take(&mut self.finished);
        self.results.extend(results.iter().cloned());
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        self.lines += 1;
        let outcome = self.run(c);
        let nothing_done = match &outcome {
            Ok(o) => o["via"] == "noop" || o["via"] == "dry-run",
            // This refusal happens before anything is posted; old frames must
            // keep detecting the same moved keyboard focus.
            Err(e) => e == "stale_target",
        };
        if !nothing_done {
            self.acted += 1;
        }
        let at = self.now();
        match outcome {
            Ok(observed) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: true,
                at,
                error: None,
                observed: Some(observed),
            },
            Err(error) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: false,
                at,
                error: Some(error),
                observed: None,
            },
        }
    }

    fn run(&mut self, c: &WireCommand) -> Result<Value, String> {
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        let line = lines::parse(&c.line).map_err(|e| format!("bad_command: {e}"))?;
        if !line.posts_input() {
            return Ok(json!({ "via": "noop" }));
        }
        let target = self.binding();
        safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, target.is_some())?;
        if line.is_element() {
            return self.run_element(c, &line);
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["release all"] }));
            }
            // The brain's own `release all` ends a drag where the pointer is.
            if let Some(asker) = self.confirmer.as_mut() {
                asker.ready(&c.cmd_id)?;
            }
            let released = self.release(false);
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if let Line::Open { target } = &line {
            return self.open(target);
        }
        let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
        let mapping = self
            .frames
            .iter()
            .find(|(s, _)| *s == seq)
            .map(|(_, m)| *m)
            .ok_or("no_frame_mapping")?;
        if self.keyboard_moved(&line, seq) {
            return Err("stale_target".into());
        }
        let events = plan::plan(&line, &mapping)?;
        // Resolve standalone releases only. A complete click or drag owns its paired up event.
        let events = if let [plan::PlannedEvent::MouseUp { button }] = events.as_slice() {
            let bare = lines::bare_mouse_release(&c.line);
            match self.cfg.mode {
                Mode::Drive => {
                    let Some(button) = self.held_button((!bare).then_some(*button))? else {
                        return Ok(json!({ "via": "noop" }));
                    };
                    vec![plan::PlannedEvent::MouseUp { button }]
                }
                Mode::DryRun if bare => return Ok(json!({ "via": "dry-run", "planned": ["release mouse"] })),
                _ if bare => return Err("bad_command: release mouse needs a held button".into()),
                _ => events,
            }
        } else {
            events
        };
        if self.cfg.mode == Mode::DryRun {
            let planned: Vec<String> = events.iter().map(ToString::to_string).collect();
            return Ok(json!({ "via": "dry-run", "planned": planned }));
        }
        if let Some(asker) = self.confirmer.as_mut() {
            asker.ready(&c.cmd_id)?;
        }
        match self.b.input.post(&events, self.cfg.mode, target) {
            Ok(via) => {
                self.note_posted_buttons(&events);
                Ok(json!({ "via": via }))
            }
            Err(e) => {
                // Part of the events may have gone out: let go of anything
                // the agent still holds before reporting the failure.
                let released = self.release_input();
                if !released.is_empty() {
                    self.log.push(format!("released after a failed post: {released:?}"));
                }
                if self.cfg.platform.as_deref() == Some("windows")
                    && self.cfg.mode == Mode::Background
                    && e == "off_target_window"
                    && let Some(hint) = refusal_hint(&events)
                {
                    self.refusals.push(InputRefusal {
                        cmd_id: c.cmd_id.clone(),
                        hint,
                    });
                }
                Err(e)
            }
        }
    }

    /// Some backends report nothing or only "mouse". Only use local evidence
    /// for those. A specific report supersedes any earlier fallback.
    fn button_report(&mut self) -> Option<Vec<String>> {
        let names = self.b.input.held();
        if names.is_empty()
            || (names.iter().any(|key| key == "mouse") && !names.iter().any(|key| plan::mouse_button(key).is_some()))
        {
            return None;
        }
        self.unreported_buttons.clear();
        Some(names)
    }

    fn held_button(&mut self, requested: Option<lines::Button>) -> Result<Option<lines::Button>, String> {
        let held = self.button_report().unwrap_or_else(|| self.unreported_buttons.names());
        let mut buttons = held
            .iter()
            .filter_map(|key| plan::mouse_button(key))
            .filter(|button| requested.is_none_or(|wanted| *button == wanted));
        let first = buttons.next();
        if buttons.next().is_some() {
            return Err("bad_command: multiple mouse buttons held, specify which to release".into());
        }
        Ok(first)
    }

    fn note_posted_buttons(&mut self, events: &[plan::PlannedEvent]) {
        if self.cfg.mode != Mode::Drive {
            return;
        }
        if let [down @ plan::PlannedEvent::MouseDown { .. }] = events
            && self.button_report().is_none()
        {
            self.unreported_buttons.apply(down);
        }
        if !self.unreported_buttons.is_empty() {
            for event in events {
                if matches!(event, plan::PlannedEvent::MouseUp { .. }) {
                    self.unreported_buttons.apply(event);
                }
            }
        }
    }

    /// Let go of every key and button the agent holds (drive mode), as a stop
    /// does: a held mouse button goes back to where it went down first.
    /// Returns the names released; a failure is logged, never fatal.
    pub fn release_input(&mut self) -> Vec<String> {
        self.release(true)
    }

    fn release(&mut self, back: bool) -> Vec<String> {
        self.unreported_buttons.clear();
        if self.cfg.mode.posts_nothing() {
            return Vec::new();
        }
        let res = if back {
            self.b.input.let_go()
        } else {
            self.b.input.release_all()
        };
        match res {
            Ok(names) => names,
            Err(e) => {
                self.log.push(format!("release failed: {e}"));
                Vec::new()
            }
        }
    }

    /// The OS user-input monitor, polled between brain messages and before
    /// every command.
    pub fn set_user_monitor(&mut self, monitor: UserMonitor) {
        self.monitor = Some(monitor);
    }

    /// Ask the user instead of answering every confirmation with `cfg.confirm`.
    pub fn set_confirmer(&mut self, confirmer: Option<Box<dyn Confirmer>>) {
        self.confirmer = confirmer;
    }

    /// Feed everything the user did since the last poll to the session.
    /// Returns the strongest decision (KillAll over Interrupt over Ignore).
    pub fn poll_user(&mut self) -> Result<Decision, String> {
        let events = match self.monitor.as_mut() {
            Some(m) => m(),
            None => return Ok(Decision::Ignore),
        };
        let mut strongest = Decision::Ignore;
        for e in events {
            match self.on_user_event(e)? {
                Decision::KillAll => strongest = Decision::KillAll,
                Decision::Interrupt if strongest == Decision::Ignore => strongest = Decision::Interrupt,
                _ => {}
            }
        }
        Ok(strongest)
    }

    /// Screen and control reads can take seconds in a busy app. Check input
    /// once more after each read so data from a stopped capture is not sent.
    fn stopped_during_read(&mut self) -> Result<bool, String> {
        self.poll_user()?;
        Ok(self.stopped)
    }

    /// `open "name"`: no input events. A session with a target app opens only
    /// that app (`Notepad` is `notepad.exe`). Dry-run plans it; the clients
    /// have no launcher yet, so acting says so instead of acknowledging it.
    fn open(&self, name: &str) -> Result<Value, String> {
        let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope
            && app(name) != app(target)
        {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["open"] }));
        }
        Err("bad_command: this client cannot open apps or folders yet".into())
    }

    fn run_element(&mut self, c: &WireCommand, line: &Line) -> Result<Value, String> {
        let target = self.binding().ok_or("no_target_app")?;
        let r = c.element.as_ref().ok_or("bad_command: element line without a table")?;
        let n = match line {
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => *n,
            _ => unreachable!(),
        };
        if n != r.n {
            return Err("bad_command: element id differs from the table reference".into());
        }
        let table = self.tables.iter().find(|t| t.id == r.table).ok_or("stale_target")?;
        let planned = table
            .entries
            .iter()
            .find(|e| e.element.n == Some(n))
            .ok_or("stale_target")?;
        let el = &planned.element;
        // Re-read: the element must still be there with the same role, name
        // and frame, in the same window. Two windows of one app can look alike.
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, _) = privacy::table_entries(&tree, target, m.frame);
        let same = |e: &AxElement| {
            e.role == el.role
                && e.window == el.window
                && (
                    e.title.as_ref(),
                    e.label.as_ref(),
                    e.placeholder.as_ref(),
                    e.id.as_ref(),
                ) == (
                    el.title.as_ref(),
                    el.label.as_ref(),
                    el.placeholder.as_ref(),
                    el.id.as_ref(),
                )
                && (e.x - el.x).abs() <= 1
                && (e.y - el.y).abs() <= 1
                && (e.w - el.w).abs() <= 1
                && (e.h - el.h).abs() <= 1
        };
        let live = now.into_iter().find(|e| same(&e.element)).ok_or("stale_target")?;
        // A list can reuse the same button and bounds for a different item.
        if planned.row_id.is_some() && planned.row_id != live.row_id {
            return Err("stale_target".into());
        }
        let current = live.element;
        let action = match line {
            Line::PressElement { .. } => AxAction::Press,
            Line::FocusElement { .. } => AxAction::Focus,
            Line::TypeElement { text, .. } => AxAction::Insert(text.clone()),
            _ => unreachable!(),
        };
        // An OK button can keep its name and bounds while the question changes.
        if current.dialog != el.dialog {
            return Err("stale_target".into());
        }
        if current.enabled == Some(false) && action != AxAction::Focus {
            return Err("element_disabled".into());
        }
        // If the planner saw text, a missing read cannot confirm it is still safe to append.
        let row = (r.table.clone(), n);
        if matches!(action, AxAction::Insert(_))
            && let Some(listed) = &el.value
            && !match self.typed.get(&row) {
                // Right behind our own text only that counts: a slow app may still
                // show the old one. Another line may have emptied the field since.
                Some((ours, line)) => {
                    holds(current.value.as_ref(), ours)
                        || (self.lines > line + 1 && holds(current.value.as_ref(), listed))
                }
                None => el.value == current.value,
            }
        {
            return Err("stale_target".into());
        }
        // Background mode must not steal foreground focus (#747): a Focus
        // action (or Press on a text field, which focuses) is refused
        // recoverably so the planner can use coordinates or ask for Drive.
        // Dry-run above already planned it without posting anything.
        if self.cfg.mode == Mode::Background
            && (matches!(action, AxAction::Focus)
                || (matches!(action, AxAction::Press)
                    && matches!(current.role.as_str(), "field" | "combobox" | "document")))
        {
            return Err(
                "background_focus: focusing would steal the foreground in Background mode; use coordinates or Drive mode"
                    .into(),
            );
        }
        let read_back = json!({ "role": current.role, "title": current.title, "label": current.label });
        if self.cfg.mode == Mode::DryRun {
            let verb = match action {
                AxAction::Press => "press",
                AxAction::Focus => "focus",
                AxAction::Insert(_) => "insert",
            };
            return Ok(json!({ "via": "dry-run", "planned": [format!("ax {verb} #{n}")], "element": read_back }));
        }
        if let Some(asker) = self.confirmer.as_mut() {
            asker.ready(&c.cmd_id)?;
        }
        self.b.input.before_action(target);
        let via = self.b.ax.act(target, &current, &action)?;
        if let (AxAction::Insert(text), Some(old)) = (&action, &current.value) {
            self.typed.insert(row, (old.clone() + text, self.lines));
        }
        if let Some(window) = current.window
            && let Ok(at) = m.to_global(current.x + current.w / 2, current.y + current.h / 2)
        {
            self.b.input.acted_in(window, at);
        }
        Ok(json!({ "via": via, "element": read_back }))
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight.
    ///
    /// Takeover follows the macOS client: it applies while commands are in
    /// flight or the agent holds a key or button, and not in background or
    /// guide mode (the user keeps working elsewhere there). Esc twice applies
    /// in every mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        let interrupts = !matches!(self.cfg.mode, Mode::Background | Mode::Guide);
        let busy = interrupts
            && (!self.queue.is_empty() || !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty());
        let d = self.arbiter.observe(e, busy);
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => NackScope::UserInput,
            Decision::KillAll => {
                self.stopped = true;
                self.confirmer = None; // an open question can no longer be allowed
                NackScope::Escape
            }
        };
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()?;
        Ok(d)
    }

    /// `client.state` with the pointer and held keys. `frontmost` is the
    /// frontmost app instance; only the target's name is ever sent.
    pub fn send_state(
        &mut self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        let state = self.state(held, pointer, frontmost, None);
        self.send(ev::CLIENT_STATE, &state)
    }

    fn state(
        &self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
        ax_focus: Option<AxFocus>,
    ) -> ClientState {
        ClientState {
            held,
            frontmost_app: privacy::frontmost_for_wire(frontmost, &self.cfg.scope),
            pointer,
            ax_focus,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
        }
    }

    pub fn publish_state(&mut self) -> Result<(), String> {
        if self.session.is_none() || self.stopped || !self.queue.is_empty() {
            return Ok(());
        }
        if self
            .last_ran
            .as_ref()
            .is_some_and(|(_, at)| at.elapsed() < self.state_lag)
        {
            return Ok(());
        }
        let Some(pointer) = self.b.input.pointer() else {
            return Ok(());
        };
        let after_cmd = self.last_ran.as_ref().map(|(id, _)| id.clone());
        let ax_focus = self
            .binding()
            .and_then(|target| self.b.ax.focus(target))
            .filter(|f| !f.role.is_empty())
            .map(|f| AxFocus {
                role: f.role,
                title: f.title,
                context: (!f.context.trim().is_empty()).then_some(f.context),
                after_cmd,
            });
        let state = self.state(self.b.input.held(), pointer, self.b.probe.frontmost(), ax_focus);
        let mut coarse = state.clone();
        coarse.pointer = Point {
            x: (pointer.x / POINTER_STEP).round() * POINTER_STEP,
            y: (pointer.y / POINTER_STEP).round() * POINTER_STEP,
        };
        if self.last_state.as_ref() == Some(&coarse) {
            return Ok(());
        }
        self.last_state = Some(coarse);
        self.send(ev::CLIENT_STATE, &state)
    }

    /// The CLI prints these once at exit, after releasing input.
    pub fn refusal_hints(&self) -> impl Iterator<Item = String> + '_ {
        self.refusals.iter().map(|r| format!("{}: {}", r.cmd_id, r.hint))
    }

    /// Take the local Windows diagnostics in a long-lived session.
    pub fn take_refusal_hints(&mut self) -> Vec<String> {
        self.refusals
            .drain(..)
            .map(|r| format!("{}: {}", r.cmd_id, r.hint))
            .collect()
    }
}

/// Exit, an error or a panic: never leave a key or button down.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        let _ = self.release_input();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fakes::{self, FakeHandles};
    use crate::transport::{MemTransport, mem_pair};

    #[test]
    fn a_refusal_hint_needs_one_unambiguous_input_family() {
        use crate::lines::parse;
        use crate::plan::plan;
        let m = Mapping {
            region: [0.0, 0.0, 10.0, 10.0],
            frame: [10, 10],
        };
        let planned = |l: &str| plan(&parse(l).unwrap(), &m).unwrap();
        assert_eq!(refusal_hint(&planned("click 1 1")), Some(POINTER_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned(r#"type "x""#)), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("press a")), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("wait 10")), None, "sleeps only");
        assert_eq!(refusal_hint(&[]), None, "nothing to post");
        let mixed = [planned("click 1 1"), planned("press a")].concat();
        assert_eq!(refusal_hint(&mixed), None, "both families: no guess");
    }

    const APP: TargetBinding = TargetBinding { pid: 7, start_time: 1 };

    /// The Save button of one of the app's windows. All of them look alike.
    fn save(window: Option<i64>) -> privacy::AxNode {
        privacy::AxNode {
            role: "button".into(),
            title: Some("Save".into()),
            enabled: true,
            owner: Some(APP),
            rect: [600, 300, 80, 30],
            window,
            ..Default::default()
        }
    }

    fn press(table: &str) -> WireCommand {
        serde_json::from_value(json!({
            "cmd_id": "c1", "line": "press #1", "frame_seq": 1, "mode": "background",
            "element": {"table": table, "n": 1}
        }))
        .unwrap()
    }

    fn background() -> (Client<MemTransport>, MemTransport, FakeHandles) {
        let (end, brain) = mem_pair();
        let (backends, h) = fakes::backends(Some(APP));
        let mut cfg = ClientConfig::new("freefall-test/0.1");
        cfg.mode = Mode::Background;
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: APP,
            name: "FixtureApp".into(),
        };
        (Client::new(cfg, end, backends), brain, h)
    }

    struct RefuseInput;

    impl Confirmer for RefuseInput {
        fn ask(&mut self, _: &ConfirmRequest) -> Result<(), String> {
            Ok(())
        }
        fn answers(&mut self) -> Vec<(String, bool)> {
            Vec::new()
        }
        fn ready(&mut self, _: &str) -> Result<(), String> {
            Err("test confirmation refusal".into())
        }
    }

    #[test]
    fn confirmation_readiness_gates_coordinate_and_accessibility_input() {
        let (mut c, _brain, h) = background();
        h.tree.borrow_mut().push(save(Some(0xA0)));
        assert!(c.capture_once().unwrap());
        c.set_confirmer(Some(Box::new(RefuseInput)));

        let raw: WireCommand = serde_json::from_value(json!({
            "cmd_id":"raw", "line":"click 20 20", "frame_seq":1, "mode":"background"
        }))
        .unwrap();
        assert_eq!(c.run(&raw), Err("test confirmation refusal".into()));

        assert_eq!(c.run(&press("t1")), Err("test confirmation refusal".into()));
        assert!(h.posted.borrow().is_empty(), "coordinates did not reach input");
        assert!(h.acted.borrow().is_empty(), "AX did not reach the target");
    }

    #[test]
    fn a_numbered_press_stays_in_the_window_it_was_planned_for() {
        const A: Option<i64> = Some(0xA0);
        const B: Option<i64> = Some(0xB0);
        for (planned, now, pressed) in [
            (A, vec![A], true),
            // The window closed or was minimized; another one is behind it.
            (A, vec![B], false),
            (A, vec![], false),
            // Both are open, whichever is in front.
            (A, vec![A, B], true),
            (A, vec![B, A], true),
            // A backend that does not know the window works as before.
            (None, vec![None], true),
        ] {
            let (mut c, _brain, h) = background();
            h.tree.borrow_mut().push(save(planned));
            assert!(c.capture_once().unwrap());
            *h.tree.borrow_mut() = now.iter().copied().map(save).collect();
            let r = c.run(&press("t1")).map(|v| v["via"].clone());
            let want = if pressed {
                Ok(json!("ax-press"))
            } else {
                Err("stale_target".to_string())
            };
            assert_eq!(r, want, "{planned:?} -> {now:?}");
            assert_eq!(h.acted.borrow().len(), usize::from(pressed));
            // The next keys belong to the window that was acted in.
            let told: Vec<i64> = planned.filter(|_| pressed).into_iter().collect();
            assert_eq!(*h.acted_in.borrow(), told);
        }
    }

    #[test]
    fn a_lookalike_window_gets_its_own_table_and_its_handle_stays_local() {
        let (mut c, mut brain, h) = background();
        let mut tables = Vec::new();
        for window in [0xA0, 0xA0, 0xB0] {
            *h.tree.borrow_mut() = vec![save(Some(window))];
            assert!(c.capture_once().unwrap());
            while let Some(message) = brain.recv(Duration::ZERO).unwrap() {
                let Incoming::Text(text) = message else { continue };
                let event: Value = serde_json::from_str(&text).unwrap();
                if event["type"] == ev::AX_ELEMENTS {
                    tables.push(event["data"].clone());
                }
            }
        }
        // Reusing the first table would refuse every press in the window now shown.
        assert_eq!([0, 1, 2].map(|i| tables[i]["table"].clone()), ["t1", "t1", "t2"]);
        assert_eq!(tables[1]["unchanged"], true);
        assert!(c.run(&press("t2")).is_ok());
        assert_eq!(tables[0]["elements"], tables[2]["elements"]);
        assert_eq!(tables[0]["elements"][0].get("window"), None, "never sent");
    }

    #[test]
    fn the_pass_before_the_first_frame_keeps_order_and_its_budget() {
        use crate::transport::mem_pair;

        let too_much = Err("too much data while waiting for consent".to_string());
        // `pending`: what the consent reader already queued. `queued`: what the
        // brain already sent. Whole messages, so nothing depends on timing.
        let pass = |pending: &[String], queued: &[String], close: bool| {
            let (transport, mut brain) = mem_pair();
            for text in queued {
                brain.send_text(text.clone()).unwrap();
            }
            let mut c = Client::new(ClientConfig::new("test"), transport, crate::fakes::backends(None).0);
            c.pending.extend(pending.iter().cloned());
            if close {
                drop(brain);
                (c.closed_before_capture(), Vec::from(std::mem::take(&mut c.pending)))
            } else {
                let result = c.closed_before_capture();
                drop(brain);
                (result, Vec::from(std::mem::take(&mut c.pending)))
            }
        };
        let x = |n: usize| "x".repeat(n);
        let s = |v: &[&str]| v.iter().map(|t| t.to_string()).collect::<Vec<_>>();

        // In wire order after what the reader queued; nothing left to read is fine.
        let (result, pending) = pass(&s(&["a"]), &s(&["b", "c"]), false);
        assert_eq!(result, Ok(()));
        assert_eq!(pending, s(&["a", "b", "c"]));
        assert_eq!(pass(&[], &[], false).0, Ok(()));

        // A close behind a text stops the run; the text was still kept.
        let (result, pending) = pass(&[], &s(&["label"]), true);
        assert_eq!(result, Err("brain closed the session".to_string()));
        assert_eq!(pending, s(&["label"]));

        // Bytes: exactly the budget is fine, one more is refused, counted
        // together with what the reader queued.
        assert_eq!(pass(&[], &[x(CONSENT_BYTES)], false).0, Ok(()));
        assert_eq!(pass(&[], &[x(CONSENT_BYTES + 1)], false).0, too_much);
        assert_eq!(pass(&[x(CONSENT_BYTES - 10)], &[x(10)], false).0, Ok(()));
        assert_eq!(pass(&[x(CONSENT_BYTES - 10)], &[x(11)], false).0, too_much);

        // Messages: the same combined count.
        let reader = vec![x(1); CONSENT_MESSAGES - 1];
        assert_eq!(pass(&reader, &[x(1)], false).0, Ok(()));
        assert_eq!(pass(&reader, &[x(1), x(1)], false).0, too_much);
    }
}
