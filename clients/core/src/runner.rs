//! The command line both client binaries share.
//!
//! ```text
//! freefall-windows --fake [--brain ws://127.0.0.1:8765/v1/session] [--text "..."]
//!                  [--mode dry-run|background|drive] [--private NAME] [--seconds N]
//!                  [--stay [SECONDS]]
//! ```
//!
//! Dry-run is the default. `--fake` uses the fake backends (fixture frame,
//! scripted accessibility tree, input recorder): nothing on this machine is
//! captured or touched. Without `--fake` the OS backends are used once they
//! exist. A headless client denies every confirmation.

use std::time::{Duration, Instant};

use crate::backend::Backends;
use crate::consent;
use crate::disclosure;
use crate::fakes;
use crate::owner;
use crate::privacy::{CaptureScope, TargetBinding, private_display};
use crate::protocol::{BrainEvent, CommandResult, DEFAULT_BRAIN_URL, Mode};
use crate::session::{ANOTHER_FREEFALL, Client, ClientConfig, Confirmer, UserMonitor};
use crate::transport::{Transport, WsTransport};

#[derive(Debug, Clone, PartialEq)]
pub struct Args {
    pub brain: String,
    pub text: Option<String>,
    pub mode: Mode,
    pub private: Option<String>,
    pub fake: bool,
    pub seconds: u64,
    /// Accept the recipients the run names without being asked (real runs
    /// ask in the terminal before the first frame).
    pub yes: bool,
    /// Stay connected with no task of its own. None: no stay; Some(0): until
    /// stopped; Some(n): for n seconds.
    pub stay: Option<u64>,
}

pub fn parse_args(args: &[String]) -> Result<Args, String> {
    parse_args_impl(args, false)
}

/// Arguments for a client that has tested its live desktop stop and Drive paths.
pub fn parse_args_with_drive(args: &[String]) -> Result<Args, String> {
    parse_args_impl(args, true)
}

fn parse_args_impl(args: &[String], stay_and_drive: bool) -> Result<Args, String> {
    let mut a = Args {
        brain: DEFAULT_BRAIN_URL.into(),
        text: None,
        mode: Mode::DryRun,
        private: None,
        fake: false,
        seconds: 30,
        yes: false,
        stay: None,
    };
    let mut it = args.iter().peekable();
    while let Some(flag) = it.next() {
        match flag.as_str() {
            "--brain" => a.brain = it.next().cloned().ok_or(format!("{flag} needs a value"))?,
            arg if matches!(arg.split('=').next(), Some("--provider" | "--model")) => {
                return Err(format!(
                    "Start the brain with --provider PROVIDER:MODEL to select the model.\n\
                     Use --brain URL to connect this client to a running brain.\n{USAGE}"
                ));
            }
            "--text" => a.text = Some(it.next().cloned().ok_or(format!("{flag} needs a value"))?),
            "--mode" => {
                let mode = it.next().cloned().ok_or(format!("{flag} needs a value"))?;
                a.mode = Mode::parse(&mode).ok_or("mode is dry-run, background, guide or drive")?;
            }
            "--private" => a.private = Some(it.next().cloned().ok_or(format!("{flag} needs a value"))?),
            "--seconds" => {
                a.seconds = it
                    .next()
                    .cloned()
                    .ok_or(format!("{flag} needs a value"))?
                    .parse()
                    .map_err(|_| "seconds must be a number")?;
            }
            "--stay" => {
                let seconds = if it.peek().is_some_and(|next| !next.starts_with('-')) {
                    it.next()
                        .expect("peeked stay duration")
                        .parse()
                        .map_err(|_| "stay must be a number of seconds")?
                } else {
                    0
                };
                a.stay = Some(seconds);
            }
            "--fake" => a.fake = true,
            "--yes" => a.yes = true,
            "--help" | "-h" => return Err(USAGE.into()),
            other => return Err(format!("unknown argument {other}\n{USAGE}")),
        }
    }
    // Drive is enabled only for the Linux client with a typed yes and the
    // independent brain-side drive_allowed setting. Windows still refuses it.
    if a.mode == Mode::Drive && !stay_and_drive {
        return Err("drive mode needs the app's consent flow, which this headless client does not have".into());
    }
    if a.private.as_ref().is_some_and(|name| name.chars().count() > 256) {
        return Err("--private needs an app name or path of at most 256 characters".into());
    }
    if a.mode == Mode::Background && a.private.is_none() {
        return Err("background mode acts on one app: add --private APP, for example --private notepad".into());
    }
    if a.text.as_ref().is_some_and(|text| text.trim().is_empty()) {
        return Err("--text needs a non-empty request".into());
    }
    if a.stay.is_some() && a.text.is_some() {
        return Err("--stay takes its work from an MCP client: leave out --text".into());
    }
    Ok(a)
}

impl Args {
    /// A run with no task and no stay only checks the connection; it captures
    /// nothing. A stay run needs real capture backends for its external driver.
    pub fn connection_check(&self) -> bool {
        self.text.is_none() && self.stay.is_none()
    }
}

pub const USAGE: &str = "usage: --fake [--brain URL] [--text TEXT] [--mode dry-run|background|guide] [--private NAME] [--seconds N] [--yes] [--stay [SECONDS]]";

/// The fake app instance `--private` binds to in fake runs.
pub const FAKE_TARGET: TargetBinding = TargetBinding {
    pid: 4242,
    start_time: 1,
};
const TASK_TIMEOUT: &str = "timed out before the task ended";
/// The shared app has ended, often because the request closed it.
const APP_CLOSED: &str = "The app you shared has closed.";
const APP_CRASHED: &str = "The app you shared crashed, so the request may not be finished.";
const APP_HIDDEN: &str = "The window you shared is minimized or closed, so Freefall can no longer see it.";
/// Once the app is gone, give the brain time to finish its answer.
const LAST_WORD: Duration = Duration::from_secs(30);
/// Brain errors that refuse the request itself: the model has no key, or a
/// scripted demo model was asked to act outside dry-run.
const REFUSED_REQUEST: [&str; 2] = ["missing_key", "dry_run_only"];
/// What a run without `--text` prints: it captured nothing.
pub const NO_SCREEN_SENT: &str = "connected, no screen sent (no --text or --stay: connection check only)";
/// Printed for a brain this launch did not start: it holds no token we
/// gave it, so it cannot prove what it is.
pub const NOT_VERIFIED: &str = "brain not verified: this launch did not start the brain";

/// The binaries' exit code for a run: 0 when the task finished (or there was
/// no task, only a connection check), 3 when another Freefall's brain refused
/// the run, 1 with the reason on stderr otherwise.
/// Lines already went to stdout, so a failed task still shows its results.
pub fn exit_code(result: Result<(), String>) -> i32 {
    match result {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("error: {e}");
            if e.starts_with(ANOTHER_FREEFALL) {
                ANOTHER_FREEFALL_EXIT
            } else {
                1
            }
        }
    }
}

/// The exit code when another Freefall's brain refused this run: the Start
/// menu entry tells the user to close that Freefall instead of starting a
/// second brain that cannot get the port.
pub const ANOTHER_FREEFALL_EXIT: i32 = 3;

/// Read the CLI arguments without panicking on text the protocol cannot represent.
pub fn args_from_env() -> Result<Vec<String>, String> {
    std::env::args_os()
        .skip(1)
        .map(|arg| {
            arg.into_string()
                .map_err(|_| "error: command-line arguments must be valid Unicode".to_owned())
        })
        .collect()
}

pub fn main(client_name: &str, real: fn() -> Result<Backends, String>) -> i32 {
    let a = match args_from_env().and_then(|args| parse_args(&args)) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    let backends = if a.fake {
        fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0
    } else {
        match real() {
            Ok(b) => b,
            Err(e) => {
                eprintln!("{e}");
                return 2;
            }
        }
    };
    let mut hooks = RunHooks::fake();
    if !a.fake {
        hooks.consent = Some(consent::Gate::terminal(a.yes));
    }
    exit_code(run_with_output(client_name, &a, backends, hooks, |line| {
        println!("{line}")
    }))
}

/// Recognize a first-turn instant command locally, without sending the request.
/// The callback returns `true` when the user stopped the run and the check should abort.
pub type InstantCheck = Box<dyn FnOnce(&str, Option<&str>, &mut dyn FnMut() -> bool) -> bool>;

/// What an OS binary adds to [`run`]: the real Private-mode target and the
/// user-input monitor (low-level hooks on Windows).
pub struct RunHooks {
    /// The app instance `--private NAME` binds to.
    pub target: TargetBinding,
    /// User input from the OS monitor. The session owns it and polls it
    /// between brain messages and before every command (Esc twice stops
    /// everything, other input takes over).
    pub user_events: UserMonitor,
    /// The consent step before the first frame. None only for `--fake`
    /// runs, which send the fixture frame, never this computer's screen.
    pub consent: Option<consent::Gate>,
    /// Only needed if the brain reports a missing planner key.
    pub is_instant: Option<InstantCheck>,
    /// The owner token of the brain this run started itself (Windows starts
    /// the bundled brain). None: the token a launcher put in the environment
    /// for this brain URL, if any (`owner::from_env`).
    pub owner_token: Option<String>,
    /// Asks the user what the safety gate asks. None: every answer is no.
    pub confirmer: Option<Box<dyn Confirmer>>,
}

impl RunHooks {
    /// The hooks of a `--fake` run: the fake target, no user input, no
    /// consent step.
    pub fn fake() -> Self {
        RunHooks {
            target: FAKE_TARGET,
            user_events: Box::new(Vec::new),
            consent: None,
            is_instant: None,
            owner_token: None,
            confirmer: None,
        }
    }
}

/// Connect, send one request, answer the brain until the task ends or time is up.
/// A timeout or a task the brain stopped is an error; its lines are dropped
/// (the binaries use [`run_with_output`], which prints them first).
pub fn run(client_name: &str, a: &Args, backends: Backends) -> Result<Vec<String>, String> {
    run_with(client_name, a, backends, RunHooks::fake())
}

/// [`run`] with a real target and a user-input monitor.
pub fn run_with(client_name: &str, a: &Args, backends: Backends, hooks: RunHooks) -> Result<Vec<String>, String> {
    let mut lines = Vec::new();
    run_with_output(client_name, a, backends, hooks, |line| lines.push(line))?;
    Ok(lines)
}

/// [`run_with`] that hands each line to `output` as it comes, so command
/// results and replies stay visible even when the task fails.
pub fn run_with_output(
    client_name: &str,
    a: &Args,
    backends: Backends,
    mut hooks: RunHooks,
    mut output: impl FnMut(String),
) -> Result<(), String> {
    // Don't submit a task the client would abandon at once.
    if a.text.is_some() && a.seconds == 0 {
        return Err(TASK_TIMEOUT.into());
    }
    let mut cfg = ClientConfig::new(client_name);
    // A brain this launch started proves its token before anything is sent
    // (Session::start fails otherwise); any other brain is named unverified.
    cfg.owner_token = hooks.owner_token.clone().or_else(|| owner::from_env(&a.brain));
    let verified = cfg.owner_token.is_some();
    cfg.mode = a.mode;
    if a.mode == Mode::Drive {
        let gate = hooks
            .consent
            .as_mut()
            .ok_or("drive mode needs a real run: leave out --fake")?;
        gate.check_drive(&mut output)?;
        cfg.drive_consent = true;
    }
    cfg.check_planner_key = a.text.is_some() && hooks.is_instant.is_some();
    if let Some(name) = &a.private {
        // Select once. Capture still checks the bound instance on every frame.
        let display = if cfg.platform.as_deref() == Some("windows") {
            match backends.capture.displays().as_slice() {
                [] => return Err("no display".into()),
                [only] => only.id,
                displays => private_display(hooks.target, displays, &backends.capture.windows())
                    .ok_or_else(|| format!("no visible window of {name:?} on any display"))?,
            }
        } else {
            1
        };
        cfg.scope = CaptureScope::Private {
            display,
            binding: hooks.target,
            name: name.clone(),
        };
    }
    let t = WsTransport::connect(&a.brain, Duration::from_secs(5))?;
    let mut c = Client::new(cfg, t, backends);
    c.set_user_monitor(hooks.user_events);
    c.set_confirmer(hooks.confirmer);
    let created = c.start(Duration::from_secs(5)).map_err(|e| match a.mode {
        Mode::Drive => format!("{e} (drive mode also needs drive_allowed = true in the brain's own config file)"),
        _ => e,
    })?;
    output(format!("session {} with {}", created.session, created.brain));
    if verified {
        output("brain verified: it is the brain this launch started".into());
    } else {
        output(format!("{NOT_VERIFIED} at {}", a.brain));
    }
    output(disclosure::line(&created, &disclosure::env_base_url));
    // No request, no frame: a bare launch (the Linux menu entry, the Windows
    // Start menu check) only checks the connection and sends no frame. The
    // binaries give such a run the fake backends, so no screen backend (on
    // Wayland, the screen-share dialog) is even opened.
    if a.connection_check() {
        output(NO_SCREEN_SENT.into());
        return Ok(());
    }
    // Never send text to find out whether this request needs a model.
    // An instant command still passes through normal consent and safety checks.
    if let (Some(message), Some(is_instant), Some(text)) = (&created.planner_key_error, hooks.is_instant, &a.text) {
        c.poll_user()?;
        if c.stopped() {
            output("stopped: Esc pressed twice".into());
            return Ok(());
        }
        let mut poll_err = None;
        let instant = is_instant(text, a.private.as_deref(), &mut || match c.poll_user() {
            Ok(_) => c.stopped(),
            Err(e) => {
                poll_err = Some(e);
                true
            }
        });
        if let Some(e) = poll_err {
            return Err(e);
        }
        if !c.stopped() {
            c.poll_user()?;
        }
        if c.stopped() {
            output("stopped: Esc pressed twice".into());
            return Ok(());
        }
        if !instant {
            return Err(message.clone());
        }
    }
    // Real runs: the user accepts the recipients before the first frame.
    if let Some(gate) = &mut hooks.consent {
        // A brain on another machine receives the screen itself.
        let mut recipients = disclosure::recipients(&created, &disclosure::env_base_url);
        recipients.extend(disclosure::brain_recipient(&a.brain));
        // Only a question that waits on the user needs the connection kept
        // answered meanwhile; --yes and an earlier yes go straight to the frame.
        if gate.will_ask(&recipients) {
            c.during_consent(|| gate.check(&recipients, &mut output))?;
        } else {
            gate.check(&recipients, &mut output)?;
        }
        // A brain that already closed, even behind a label, gets no frame.
        c.closed_before_capture()?;
    }
    let sent = c.capture_once()?;
    for line in log_lines("capture", c.log.drain(..)) {
        output(line);
    }
    if !sent {
        // A refused first capture (Private-mode plan or guard) used to leave
        // no trace: the run exited 0 with nothing on screen (#793).
        output("first capture sent no frame".into());
    }
    let outcome = match (&a.text, a.stay) {
        (Some(text), None) => {
            c.send_request(text)?;
            let start = Instant::now();
            wait_for_task(&mut c, Duration::from_secs(a.seconds), || start.elapsed(), &mut output)
        }
        (None, Some(seconds)) => {
            output(match seconds {
                0 => "staying connected for MCP clients until stopped".to_string(),
                n => format!("staying connected for {n} s (MCP can drive this session)"),
            });
            let start = Instant::now();
            stay_connected(
                &mut c,
                (seconds > 0).then(|| Duration::from_secs(seconds)),
                || start.elapsed(),
                &mut output,
            )
        }
        (Some(_), Some(_)) => unreachable!("--text and --stay are rejected by the parser"),
        (None, None) => unreachable!("connection checks return above"),
    };
    // Exit: let go of anything the agent still holds (the Drop does it too,
    // for error paths; this one reports what was released).
    let released = c.release_input();
    for r in &c.results {
        output(format!(
            "{} ok={} {}",
            r.cmd_id,
            r.ok,
            r.error.as_deref().unwrap_or_default()
        ));
    }
    for s in &c.said {
        output(format!("say: {s}"));
    }
    if c.stopped() {
        let how = if a.stay.is_some() {
            "Esc pressed twice or Ctrl+C"
        } else {
            "Esc pressed twice"
        };
        output(format!("stopped: {how}"));
    }
    if !released.is_empty() {
        output(format!("released: {}", released.join(", ")));
    }
    // Windows Background input refusals, one hint per command (public #900).
    for hint in c.refusal_hints() {
        output(hint);
    }
    // The rest of the session log: capture refusals, brain errors,
    // confirmations and release failures (public #907, #806).
    for line in log_lines("log", c.log.drain(..)) {
        output(line);
    }
    outcome
}

/// Session log lines for the terminal, each with `prefix`. A run whose
/// target stays hidden logs the same refusal on every capture, so repeats
/// in a row print once with a count.
pub fn log_lines(prefix: &str, log: impl IntoIterator<Item = String>) -> Vec<String> {
    let mut runs: Vec<(String, usize)> = Vec::new();
    for line in log {
        match runs.last_mut() {
            Some((last, n)) if *last == line => *n += 1,
            _ => runs.push((line, 1)),
        }
    }
    runs.into_iter()
        .map(|(line, n)| match n {
            1 => format!("{prefix}: {line}"),
            n => format!("{prefix}: {line} (x{n})"),
        })
        .collect()
}

/// Answer the brain until the task ends. `Ok` when it is done or the user
/// pressed Esc twice (their own stop, reported as a line); an error when the
/// brain stopped it or `budget` ran out. Polls take the remaining budget, so a
/// huge `--seconds` never overflows an `Instant`.
fn wait_for_task<T: Transport>(
    c: &mut Client<T>,
    budget: Duration,
    mut elapsed: impl FnMut() -> Duration,
    output: &mut impl FnMut(String),
) -> Result<(), String> {
    let mut last_frame = Duration::ZERO;
    // The app is gone, and when the brain last sent something since then.
    let mut gone: Option<Duration> = None;
    loop {
        let remaining = budget.saturating_sub(elapsed());
        if remaining.is_zero() {
            break;
        }
        c.poll_user()?;
        if c.stopped() {
            return Ok(());
        }
        let event = c.pump(remaining.min(Duration::from_millis(100)))?;
        if c.stopped() {
            return Ok(()); // Esc twice while a batch ran
        }
        let heard = event.is_some();
        match event {
            Some(BrainEvent::TaskUpdated(t)) => match t.state.as_str() {
                "done" => {
                    // A planner can finish with a note without sending a say event.
                    if c.said.is_empty() {
                        let summary = t.latest_note().unwrap_or_default().trim();
                        let text: String = summary.chars().filter(|ch| !ch.is_control() || *ch == '\n').collect();
                        if text.is_empty() || text == "done" {
                            output("Task completed without a written reply.".into());
                        } else {
                            output(format!("result: {text}"));
                        }
                    }
                    // The brain cannot see a crash in the client process.
                    if c.app_crashed() {
                        c.said.push(APP_CRASHED.into());
                    }
                    return Ok(());
                }
                "stopped" if c.app_closed() => return end_without_app(c, APP_CLOSED),
                "stopped" if c.app_hidden() => return end_without_app(c, APP_HIDDEN),
                "stopped" => return Err("task stopped".into()),
                _ => {}
            },
            // The brain refused the request before any task existed: no task
            // will ever end, so stop now with its words instead of waiting
            // out --seconds and saying "timed out".
            Some(BrainEvent::Error(e)) if REFUSED_REQUEST.contains(&e.code.as_str()) => return Err(e.message),
            _ => {}
        }
        // A read can cross both the refresh interval and the task timeout.
        let now = elapsed();
        if now >= budget {
            break;
        }
        if let Some(since) = &mut gone {
            if heard {
                *since = now;
            } else if now.saturating_sub(*since) >= LAST_WORD {
                break;
            }
        } else if now.saturating_sub(last_frame) >= Duration::from_secs(1) {
            let captured = c.capture_once();
            if c.app_closed() {
                gone = Some(now);
            } else {
                captured?;
            }
            last_frame = elapsed();
        }
    }
    if gone.is_some() {
        return end_without_app(c, APP_CLOSED);
    }
    Err(TASK_TIMEOUT.into())
}

/// A line reached the app; `say` and `wait` do not. An Exit button can end the
/// process before its accessibility call returns a result.
fn reached_the_app(result: &CommandResult) -> bool {
    let nothing = |observed: &serde_json::Value| matches!(observed["via"].as_str(), Some("noop" | "dry-run"));
    match &result.error {
        None => result.ok && !result.observed.as_ref().is_some_and(nothing),
        Some(error) => error.starts_with("uia: act:"),
    }
}

/// How a run ends once nothing of the shared app is left to see. Closing the
/// app can fulfill the request, but a crash is always reported as an error.
fn end_without_app<T: Transport>(c: &mut Client<T>, why: &str) -> Result<(), String> {
    if c.app_crashed() {
        return Err(APP_CRASHED.into());
    }
    if c.results.iter().any(reached_the_app) {
        c.said.push(why.into());
        return Ok(());
    }
    Err(why.into())
}

/// Answer the brain with no task of our own until the user stops it or the
/// optional time budget runs out. A long-lived session prints and drops each
/// result as it comes instead of keeping unbounded output in memory.
fn stay_connected<T: Transport>(
    c: &mut Client<T>,
    budget: Option<Duration>,
    mut elapsed: impl FnMut() -> Duration,
    output: &mut dyn FnMut(String),
) -> Result<(), String> {
    let mut next_frame = elapsed() + Duration::from_secs(1);
    let mut last_log = String::new();
    loop {
        if budget.is_some_and(|budget| elapsed() >= budget) {
            return Ok(());
        }
        c.poll_user()?;
        if !c.stopped() {
            c.pump(Duration::from_millis(100))?;
        }
        let acted = !c.results.is_empty();
        for r in c.results.drain(..) {
            let error = r.error.as_deref().unwrap_or_default();
            output(format!("{} ok={} {error}", r.cmd_id, r.ok));
        }
        for s in c.said.drain(..) {
            output(format!("say: {s}"));
        }
        c.labels.clear();
        for line in c.log.drain(..) {
            if line != last_log {
                output(format!("log: {line}"));
                last_log = line;
            }
        }
        for hint in c.take_refusal_hints() {
            output(hint);
        }
        if c.stopped() {
            return Ok(());
        }
        let now = elapsed();
        if budget.is_some_and(|budget| now >= budget) {
            return Ok(());
        }
        if acted {
            next_frame = next_frame.min(now + Duration::from_millis(200));
        }
        if now >= next_frame {
            c.capture_once()?;
            next_frame = now + Duration::from_secs(1);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stay_is_opt_in_and_excludes_a_task() {
        let bare = parse_args(&s(&[])).unwrap();
        assert!(bare.connection_check());
        assert_eq!(parse_args(&s(&["--stay"])).unwrap().stay, Some(0));
        assert_eq!(parse_args(&s(&["--stay", "45"])).unwrap().stay, Some(45));
        assert!(
            !parse_args(&s(&["--stay", "--mode", "dry-run"]))
                .unwrap()
                .connection_check()
        );
        assert!(parse_args(&s(&["--text", "hello", "--stay"])).is_err());
        assert!(parse_args(&s(&["--stay", "later"])).is_err());
        assert!(parse_args(&s(&["--mode", "drive"])).is_err());
        assert_eq!(
            parse_args_with_drive(&s(&["--mode", "drive", "--stay"])).unwrap().mode,
            Mode::Drive
        );
    }

    #[test]
    fn log_lines_prefix_each_line_and_count_repeats() {
        // public #907: a hidden Private-mode target logs one refusal per
        // capture; the exit print says it once with a count.
        let log = [
            "no frame: NoTargetWindow",
            "no frame: NoTargetWindow",
            "brain error x: y",
            "no frame: NoTargetWindow",
        ];
        assert_eq!(
            log_lines("log", log.map(String::from)),
            [
                "log: no frame: NoTargetWindow (x2)",
                "log: brain error x: y",
                "log: no frame: NoTargetWindow",
            ]
        );
        assert!(log_lines("capture", Vec::new()).is_empty());
    }

    #[test]
    fn a_session_with_an_owner_token_needs_the_brains_matching_proof() {
        use crate::protocol::{encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::{Value, json};

        let token = "k".repeat(64);
        // `answer`: what the brain puts in owner_proof for the nonce it got.
        let start = |answer: fn(&str, &str) -> Option<String>| {
            let (transport, mut brain) = mem_pair();
            let brain_token = token.clone();
            let brain_side = std::thread::spawn(move || {
                let Ok(Some(Incoming::Text(create))) = brain.recv(Duration::from_secs(5)) else {
                    panic!("no session.create");
                };
                let create: Value = serde_json::from_str(&create).unwrap();
                let data = &create["data"];
                let nonce = data["owner_nonce"].as_str().unwrap().to_string();
                assert_eq!(nonce.len(), 64);
                assert_eq!(
                    data["owner_proof"].as_str().unwrap(),
                    owner::proof(&brain_token, owner::Role::App, &nonce),
                    "the client proves the token, never sends it"
                );
                assert!(!create.to_string().contains(&brain_token));
                let mut created = json!({"session": "s_1", "brain": "test"});
                if let Some(p) = answer(&brain_token, &nonce) {
                    created["owner_proof"] = p.into();
                }
                brain
                    .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                    .unwrap();
            });
            let mut cfg = ClientConfig::new("test");
            cfg.owner_token = Some(token.clone());
            let mut c = Client::new(cfg, transport, fakes::backends(None).0);
            let result = c.start(Duration::from_secs(5)).map(|_| ());
            brain_side.join().unwrap();
            result
        };
        assert_eq!(start(|t, n| Some(owner::proof(t, owner::Role::Brain, n))), Ok(()));
        let not_ours = Err(crate::session::NOT_OURS.to_string());
        assert_eq!(start(|_, _| None), not_ours, "a brain without the token");
        // The app's proof sent back (a replay) is not the brain's.
        assert_eq!(start(|t, n| Some(owner::proof(t, owner::Role::App, n))), not_ours);
    }

    #[test]
    fn nothing_the_brain_sends_before_its_proof_is_acted_on() {
        use crate::protocol::{encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::{Value, json};

        let token = "k".repeat(64);
        let (transport, mut brain) = mem_pair();
        let brain_token = token.clone();
        let brain_side = std::thread::spawn(move || {
            let Ok(Some(Incoming::Text(create))) = brain.recv(Duration::from_secs(5)) else {
                panic!("no session.create");
            };
            let create: Value = serde_json::from_str(&create).unwrap();
            let nonce = create["data"]["owner_nonce"].as_str().unwrap().to_string();
            // Before session.created: a click, an element query and a
            // confirmation. A brain that is not ours must not get any of them run.
            let click = json!({"cmds": [{"cmd_id": "c_1", "line": "click 10 10", "mode": "background"}]});
            brain
                .send_text(encode(ev::COMMANDS, Some("s_1"), 0.0, 1, &click))
                .unwrap();
            let query = json!({"query_id": "q_1"});
            brain
                .send_text(encode(ev::AX_QUERY, Some("s_1"), 0.0, 2, &query))
                .unwrap();
            let confirm = json!({"confirm_id": "k_1", "summary": "send it", "countdown_s": 5.0});
            brain
                .send_text(encode(ev::CONFIRM_REQUEST, Some("s_1"), 0.0, 3, &confirm))
                .unwrap();
            let proof = owner::proof(&brain_token, owner::Role::Brain, &nonce);
            let created = json!({"session": "s_1", "brain": "test", "owner_proof": proof});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 4, &created))
                .unwrap();
            // Everything the client sent after its session.create.
            let mut sent = Vec::new();
            while let Ok(Some(Incoming::Text(t))) = brain.recv(Duration::from_millis(300)) {
                sent.push(t);
            }
            sent
        });
        let (backends, h) = fakes::backends(Some(FAKE_TARGET));
        let mut cfg = ClientConfig::new("test");
        cfg.owner_token = Some(token);
        cfg.mode = Mode::Background;
        cfg.confirm = crate::safety::ConfirmPolicy::Approve;
        let mut c = Client::new(cfg, transport, backends);
        let created = c.start(Duration::from_secs(5)).unwrap();
        assert_eq!(created.session, "s_1");
        drop(c);
        let sent = brain_side.join().unwrap();
        assert!(sent.is_empty(), "nothing went back to the brain: {sent:?}");
        assert!(h.posted.borrow().is_empty(), "no input was posted");
        assert!(h.ax_reads.borrow().is_empty(), "no element table was read");
    }

    #[test]
    fn a_brain_that_serves_another_freefall_is_named_plainly() {
        use crate::session::ANOTHER_FREEFALL;
        assert_eq!(exit_code(Err(ANOTHER_FREEFALL.into())), ANOTHER_FREEFALL_EXIT);
        assert_eq!(exit_code(Err("cannot reach the brain: refused".into())), 1);
    }

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    /// What a stub brain received: frames, and the kinds of text messages.
    struct Received {
        frames: usize,
        kinds: Vec<String>,
        create: serde_json::Value,
    }

    /// A WebSocket brain on a free loopback port that answers
    /// `session.created` with `created` and ends any task at once.
    fn stub_brain(created: serde_json::Value) -> (String, std::thread::JoinHandle<Received>) {
        use crate::protocol::{encode, ev};
        use tungstenite::Message;

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
        let handle = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(10))).unwrap();
            let mut ws = tungstenite::accept(stream).unwrap();
            let mut got = Received {
                frames: 0,
                kinds: Vec::new(),
                create: serde_json::Value::Null,
            };
            while let Ok(msg) = ws.read() {
                match msg {
                    Message::Binary(_) => got.frames += 1,
                    Message::Text(text) => {
                        let v: serde_json::Value = serde_json::from_str(&text).unwrap();
                        let kind = v["type"].as_str().unwrap_or_default().to_string();
                        let reply = match kind.as_str() {
                            ev::SESSION_CREATE => {
                                got.create = v["data"].clone();
                                Some(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                            }
                            ev::INPUT_TEXT_APPEND => {
                                let task = serde_json::json!({"task_id": 1, "state": "done", "title": "t"});
                                Some(encode(ev::TASK_UPDATED, Some("s_1"), 1.0, 2, &task))
                            }
                            _ => None,
                        };
                        got.kinds.push(kind);
                        if let Some(reply) = reply {
                            ws.send(Message::text(reply)).unwrap();
                        }
                    }
                    Message::Close(_) => break,
                    _ => {}
                }
            }
            got
        });
        (url, handle)
    }

    fn anthropic_brain() -> serde_json::Value {
        serde_json::json!({
            "session": "s_1", "brain": "freefall/0.2",
            "provider": "anthropic:claude-sonnet-5", "decider": "local", "stt": "off", "voice_local": false
        })
    }

    /// The hooks of a real run, with a consent gate that answers `answers`
    /// in order and records each question.
    fn real_hooks(
        path: &std::path::Path,
        answers: &[Option<&str>],
    ) -> (RunHooks, std::rc::Rc<std::cell::RefCell<Vec<String>>>) {
        let asked = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let log = asked.clone();
        let mut answers: Vec<Option<String>> = answers.iter().rev().map(|a| a.map(String::from)).collect();
        let gate = consent::Gate::new(
            Some(path.to_path_buf()),
            false,
            Box::new(move |q: &str| {
                log.borrow_mut().push(q.to_string());
                answers.pop().flatten()
            }),
        );
        let hooks = RunHooks {
            consent: Some(gate),
            ..RunHooks::fake()
        };
        (hooks, asked)
    }

    fn consent_file(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("freefall-runner-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        dir.join(consent::FILE)
    }

    #[test]
    fn a_bare_launch_connects_and_sends_no_frame() {
        // The Linux menu entry runs `freefall` with no arguments: it used to
        // send one full-screen frame before looking at --text.
        let (url, brain) = stub_brain(anthropic_brain());
        let a = parse_args(&s(&["--brain", &url])).unwrap();
        let path = consent_file("bare");
        let (mut hooks, asked) = real_hooks(&path, &[]);
        hooks.is_instant = Some(Box::new(|_, _, _| panic!("no task to classify")));
        let mut out = Vec::new();
        run_with_output("test", &a, fakes::backends(None).0, hooks, |l| out.push(l)).unwrap();
        let got = brain.join().unwrap();
        assert_eq!(got.frames, 0, "{out:?}");
        assert_eq!(got.kinds, [crate::protocol::ev::SESSION_CREATE]);
        assert!(
            !got.create["capabilities"]
                .as_array()
                .unwrap()
                .iter()
                .any(|c| c == "planner.key")
        );
        assert!(
            out.iter().any(|l| l.starts_with("connected, no screen sent")),
            "{out:?}"
        );
        assert!(asked.borrow().is_empty(), "nothing to consent to");
    }

    #[test]
    fn drive_requires_a_new_typed_yes_before_contacting_the_brain() {
        let a = parse_args_with_drive(&s(&[
            "--brain",
            "ws://127.0.0.1:9/v1/session",
            "--mode",
            "drive",
            "--stay",
            "--yes",
        ]))
        .unwrap();
        let path = consent_file("drive-runner");
        for answer in [None, Some("\n"), Some("y\n"), Some("no\n")] {
            let (hooks, _) = real_hooks(&path, &[answer]);
            let err = run_with_output("test", &a, fakes::backends(None).0, hooks, |_| {}).unwrap_err();
            assert!(err.starts_with("drive mode not started"), "{answer:?}: {err}");
        }
        let (hooks, _) = real_hooks(&path, &[Some("yes\n")]);
        let err = run_with_output("test", &a, fakes::backends(None).0, hooks, |_| {}).unwrap_err();
        assert!(!err.starts_with("drive mode not started"), "{err}");
        assert!(!path.exists(), "the drive yes is never kept");
        assert!(
            run_with_output("test", &a, fakes::backends(None).0, RunHooks::fake(), |_| {})
                .unwrap_err()
                .contains("leave out --fake")
        );
    }

    #[test]
    fn model_options_explain_where_to_select_the_provider() {
        for flag in ["--provider", "--model"] {
            for arg in [flag.to_owned(), format!("{flag}=sample-value")] {
                let err = parse_args(&s(&["--fake", &arg, "sample-value"])).unwrap_err();
                assert!(err.contains("--provider PROVIDER:MODEL"));
                assert!(err.contains("--brain URL"));
                assert!(err.contains(USAGE));
                assert!(!err.contains("sample-value"));
                let a = parse_args(&s(&["--text", &arg, "--private", &arg])).unwrap();
                assert_eq!(a.text.as_deref(), Some(arg.as_str()));
                assert_eq!(a.private.as_deref(), Some(arg.as_str()));
            }
        }
    }

    #[test]
    fn a_missing_planner_key_stops_before_consent_capture_and_text() {
        let mut created = anthropic_brain();
        let message = "No key for Anthropic.";
        created["planner_key_error"] = message.into();
        let (url, brain) = stub_brain(created);
        let a = parse_args(&s(&["--brain", &url, "--text", "describe this window"])).unwrap();
        let path = consent_file("no-key");
        let (mut hooks, asked) = real_hooks(&path, &[Some("yes")]);
        hooks.is_instant = Some(Box::new(|_, _, _| false));
        let (backends, h) = fakes::backends(None);
        let result = run_with("freefall-windows/0.3", &a, backends, hooks);
        let got = brain.join().unwrap();
        assert_eq!(result.unwrap_err(), message);
        assert!(asked.borrow().is_empty());
        assert!(!path.exists());
        assert_eq!(*h.grabs.borrow(), 0);
        assert_eq!(got.frames, 0);
        assert_eq!(got.kinds, [crate::protocol::ev::SESSION_CREATE]);
        assert!(!got.create.to_string().contains("describe this window"));
        assert!(
            got.create["capabilities"]
                .as_array()
                .unwrap()
                .iter()
                .any(|c| c == "planner.key")
        );
    }

    #[test]
    fn a_remembered_grant_cannot_skip_the_missing_key_check() {
        let path = consent_file("remembered");
        let (mut hooks, asked) = real_hooks(&path, &[Some("yes")]);
        hooks
            .consent
            .as_mut()
            .unwrap()
            .check(&["Anthropic".into()], &mut |_| {})
            .unwrap();
        let grant = std::fs::read(&path).unwrap();
        asked.borrow_mut().clear();

        let mut created = anthropic_brain();
        created["planner_key_error"] = "No key for Anthropic.".into();
        let (url, brain) = stub_brain(created);
        let a = parse_args(&s(&["--brain", &url, "--text", "hi"])).unwrap();
        hooks.is_instant = Some(Box::new(|_, _, _| false));
        let (backends, h) = fakes::backends(None);
        let mut out = Vec::new();
        let err = run_with_output("freefall-windows/0.3", &a, backends, hooks, |l| out.push(l)).unwrap_err();
        assert_eq!(err, "No key for Anthropic.");
        assert!(asked.borrow().is_empty());
        assert!(!out.iter().any(|line| line.starts_with("consent:")));
        assert_eq!(*h.grabs.borrow(), 0);
        assert_eq!(brain.join().unwrap().kinds, [crate::protocol::ev::SESSION_CREATE]);
        assert_eq!(std::fs::read(&path).unwrap(), grant);
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn stop_before_during_or_after_classification_skips_consent_capture_and_text() {
        use crate::safety::{UserEvent, UserEventKind};
        use std::cell::RefCell;
        use std::rc::Rc;

        let double_esc = || {
            vec![
                UserEvent {
                    kind: UserEventKind::KeyDown { escape: true },
                    tag: 0,
                    t: 0.1,
                },
                UserEvent {
                    kind: UserEventKind::KeyDown { escape: true },
                    tag: 0,
                    t: 0.2,
                },
            ]
        };

        let path = consent_file("stop-classify");
        let (mut seed_hooks, _) = real_hooks(&path, &[Some("yes")]);
        seed_hooks
            .consent
            .as_mut()
            .unwrap()
            .check(&["Anthropic".into()], &mut |_| {})
            .unwrap();
        let grant = std::fs::read(&path).unwrap();

        let run_case = |name: &str, use_yes: bool, prequeue: bool, during: bool, after: bool| {
            let mut created = anthropic_brain();
            created["planner_key_error"] = "No key for Anthropic.".into();
            let (url, brain) = stub_brain(created);
            let mut raw_args = vec!["--brain", &url, "--text", "scroll down"];
            if use_yes {
                raw_args.push("--yes");
            }
            let a = parse_args(&s(&raw_args)).unwrap();
            let queue = Rc::new(RefCell::new(if prequeue { double_esc() } else { Vec::new() }));
            let drain_queue = queue.clone();
            let called = Rc::new(RefCell::new(false));
            let called_ref = called.clone();
            let asked = Rc::new(RefCell::new(Vec::new()));
            let asked_ref = asked.clone();
            let gate = consent::Gate::new(
                Some(path.clone()),
                use_yes,
                Box::new(move |q: &str| {
                    asked_ref.borrow_mut().push(q.to_string());
                    Some("yes".into())
                }),
            );
            let label = name.to_string();
            let hooks = RunHooks {
                consent: Some(gate),
                user_events: Box::new(move || std::mem::take(&mut *drain_queue.borrow_mut())),
                is_instant: Some(Box::new(move |_, _, stop| {
                    *called_ref.borrow_mut() = true;
                    if during {
                        queue.borrow_mut().extend(double_esc());
                        assert!(stop(), "{label}: stop should observe queued Esc");
                        return false;
                    }
                    if after {
                        queue.borrow_mut().extend(double_esc());
                    }
                    true
                })),
                ..RunHooks::fake()
            };
            let (backends, h) = fakes::backends(None);
            let mut out = Vec::new();
            run_with_output("freefall-windows/0.3", &a, backends, hooks, |l| out.push(l)).unwrap();
            let got = brain.join().unwrap();
            assert_eq!(*called.borrow(), !prequeue, "{name}: classifier call mismatch");
            assert!(asked.borrow().is_empty(), "{name}: consent prompt should not run");
            assert!(!out.iter().any(|l| l.starts_with("consent:")), "{name}: {out:?}");
            assert!(out.iter().any(|l| l == "stopped: Esc pressed twice"), "{name}: {out:?}");
            assert_eq!(*h.grabs.borrow(), 0, "{name}: no capture");
            assert!(h.ax_reads.borrow().is_empty(), "{name}: no ax read");
            assert_eq!(got.frames, 0, "{name}: no frame sent");
            assert!(
                !got.kinds.iter().any(|k| k == crate::protocol::ev::INPUT_TEXT_APPEND),
                "{name}: text sent: {:?}",
                got.kinds
            );
            assert_eq!(
                got.kinds[0],
                crate::protocol::ev::SESSION_CREATE,
                "{name}: {:?}",
                got.kinds
            );
            assert_eq!(std::fs::read(&path).unwrap(), grant, "{name}: grant unchanged");
        };

        run_case("before-remembered", false, true, false, false);
        run_case("during-remembered", false, false, true, false);
        run_case("after-remembered", false, false, false, true);
        run_case("after-yes", true, false, false, true);
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn an_older_brain_omitting_the_hint_keeps_normal_consent() {
        let (url, brain) = stub_brain(anthropic_brain());
        let a = parse_args(&s(&["--brain", &url, "--text", "describe this window"])).unwrap();
        let (mut hooks, asked) = real_hooks(&consent_file("older"), &[Some("n")]);
        hooks.is_instant = Some(Box::new(|_, _, _| panic!("no missing key reported")));
        let err = run_with("freefall-windows/0.3", &a, fakes::backends(None).0, hooks).unwrap_err();
        assert_eq!(err, "no screen sent: you did not accept");
        assert_eq!(asked.borrow().len(), 1);
        assert_eq!(brain.join().unwrap().frames, 0);
    }

    #[test]
    fn a_real_run_names_the_recipients_and_waits_for_a_yes_before_the_first_frame() {
        let path = consent_file("ask");
        let args = |url: &str| parse_args(&s(&["--brain", url, "--text", "hi", "--seconds", "5"])).unwrap();

        // No one answers (no terminal): no frame, no request.
        let (url, brain) = stub_brain(anthropic_brain());
        let (hooks, asked) = real_hooks(&path, &[None]);
        let err = run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |_| {}).unwrap_err();
        let got = brain.join().unwrap();
        assert!(err.starts_with("no screen sent"), "{err}");
        assert_eq!(got.frames, 0);
        assert_eq!(got.kinds, [crate::protocol::ev::SESSION_CREATE]);
        assert!(asked.borrow()[0].contains("to Anthropic"), "{:?}", asked.borrow());
        assert!(!path.exists());

        // Enter: the frame and the request go out, and the yes is kept.
        let (url, brain) = stub_brain(anthropic_brain());
        let (hooks, _) = real_hooks(&path, &[Some("\n")]);
        let mut out = Vec::new();
        run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |l| out.push(l)).unwrap();
        let got = brain.join().unwrap();
        assert!(got.frames >= 1, "{out:?}");
        assert!(out.contains(&"consent: accepted for Anthropic".to_string()), "{out:?}");

        // The same recipients on the next run: no question.
        let (url, brain) = stub_brain(anthropic_brain());
        let (hooks, asked) = real_hooks(&path, &[]);
        run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |_| {}).unwrap();
        assert!(brain.join().unwrap().frames >= 1);
        assert!(asked.borrow().is_empty());

        // A hosted safety check adds OpenAI: ask again before any frame.
        let mut more = anthropic_brain();
        more["decider"] = "openai:gpt-6-luna".into();
        let (url, brain) = stub_brain(more);
        let (hooks, asked) = real_hooks(&path, &[Some("n\n")]);
        let err = run_with_output("test", &args(&url), fakes::backends(None).0, hooks, |_| {}).unwrap_err();
        assert_eq!(err, "no screen sent: you did not accept");
        assert_eq!(brain.join().unwrap().frames, 0);
        assert!(asked.borrow()[0].contains("OpenAI is new"), "{:?}", asked.borrow());
        let _ = std::fs::remove_dir_all(path.parent().unwrap());
    }

    #[test]
    fn private_target_must_fit_the_session_create_limit() {
        let path = |n| format!(r"C:\{}\App.exe", "界".repeat(n));
        let (limit, over) = (path(245), path(246));
        assert_eq!(limit.chars().count(), 256);
        for mode in ["background", "dry-run", "guide"] {
            let parse = |name| parse_args(&s(&["--mode", mode, "--private", name]));
            assert_eq!(parse(&limit).unwrap().private, Some(limit.clone()));
            assert_eq!(
                parse(&over).unwrap_err(),
                "--private needs an app name or path of at most 256 characters"
            );
        }
    }

    #[test]
    fn yes_is_a_flag() {
        assert!(parse_args(&s(&["--yes"])).unwrap().yes);
        assert!(!parse_args(&s(&[])).unwrap().yes);
    }

    #[test]
    fn a_refused_request_ends_at_once_with_the_brains_words() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let cases = [
            (
                "freefall-windows/0.2",
                "missing_key",
                "No key for OpenRouter. Run setx OPENROUTER_API_KEY <your key> in a terminal, then start Freefall again.",
            ),
            (
                "freefall-linux/0.2",
                "missing_key",
                "No key for OpenRouter. Run export OPENROUTER_API_KEY=<your key>, then start Freefall from that terminal.",
            ),
            (
                "freefall-linux/0.2",
                "dry_run_only",
                "The demo model only runs in dry run.",
            ),
        ];
        for (client, code, message) in cases {
            let (transport, mut brain) = mem_pair();
            let mut c = Client::new(ClientConfig::new(client), transport, fakes::backends(None).0);
            let created = json!({"session": "s_1", "brain": "test"});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                .unwrap();
            c.start(Duration::from_secs(1)).unwrap();
            let error = json!({"code": code, "message": message});
            brain.send_text(encode(ev::ERROR, Some("s_1"), 1.0, 2, &error)).unwrap();
            // The clock stands still for a few reads: without the fix the
            // loop waits out the whole budget and says "timed out".
            let budget = Duration::from_secs(30);
            let mut clock = [0, 0, 0, 0].into_iter().map(Duration::from_secs);
            let mut lines = Vec::new();
            let outcome = wait_for_task(&mut c, budget, || clock.next().unwrap_or(budget), &mut |line| {
                lines.push(line)
            });
            assert_eq!(outcome, Err(message.to_string()), "{client} {code}");
            assert!(lines.is_empty());
        }
    }

    #[test]
    fn refresh_only_while_the_task_is_pending() {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let check = |states: &[&str], seconds, expected, frames| {
            let (transport, mut brain) = mem_pair();
            let (backends, h) = fakes::backends(Some(FAKE_TARGET));
            let mut cfg = ClientConfig::new("test");
            cfg.scope = CaptureScope::Private {
                display: 1,
                binding: FAKE_TARGET,
                name: "Fixture".into(),
            };
            let mut c = Client::new(cfg, transport, backends);
            let created = json!({"session": "s_1", "brain": "test"});
            brain
                .send_text(encode(ev::SESSION_CREATED, Some("s_1"), 0.0, 1, &created))
                .unwrap();
            c.start(Duration::from_secs(1)).unwrap();
            c.capture_once().unwrap();
            for (i, state) in states.iter().enumerate() {
                let task = json!({"task_id": 1, "state": state, "title": "test", "notes": ["earlier", "A terminal"]});
                brain
                    .send_text(encode(ev::TASK_UPDATED, Some("s_1"), 1.0, i as u64 + 2, &task))
                    .unwrap();
            }
            // The first read reaches the one-second refresh boundary.
            let budget = Duration::from_secs(seconds);
            let mut clock = [0, 1, 1, 1].into_iter().map(Duration::from_secs);
            let mut lines = Vec::new();
            let outcome = wait_for_task(&mut c, budget, || clock.next().unwrap_or(budget), &mut |line| {
                lines.push(line)
            });
            if outcome.is_ok() {
                assert_eq!(lines, ["result: A terminal"]);
            } else {
                assert!(lines.is_empty());
            }
            assert_eq!(outcome, expected);
            assert_eq!(*h.grabs.borrow(), frames);
            assert_eq!(h.ax_reads.borrow().len(), frames as usize);
        };
        check(&["done"], u64::MAX, Ok(()), 1);
        check(&["stopped"], 2, Err("task stopped".into()), 1);
        check(&["active"], 1, Err(TASK_TIMEOUT.into()), 1);
        check(&["active", "done"], 2, Ok(()), 2);
    }

    /// Reads nothing of an app that has ended, as Windows UI Automation does.
    struct ExitedAx(std::rc::Rc<std::cell::RefCell<std::collections::HashMap<u32, u64>>>);

    impl crate::backend::Accessibility for ExitedAx {
        fn tree(
            &mut self,
            target: TargetBinding,
            _: [f64; 4],
            _: [u32; 2],
        ) -> Result<Vec<crate::privacy::AxNode>, String> {
            match self.0.borrow().get(&target.pid) {
                Some(_) => Ok(Vec::new()),
                None => Err("uia: the target app exited".into()),
            }
        }

        fn act(
            &mut self,
            _: TargetBinding,
            _: &crate::protocol::AxElement,
            _: &crate::backend::AxAction,
        ) -> Result<&'static str, String> {
            Err("uia: the target app exited".into())
        }
    }

    /// Run a small Background task, then close, crash, or hide its app and
    /// deliver the brain's final events through the regular client loop.
    fn end_of_task(lines: &str, later: &str, after: fn(&fakes::FakeHandles)) -> (Result<(), String>, Vec<String>) {
        use crate::protocol::{encode, ev};
        use crate::transport::mem_pair;
        use serde_json::json;

        let (transport, mut brain) = mem_pair();
        let (mut backends, h) = fakes::backends(Some(FAKE_TARGET));
        backends.ax = Box::new(ExitedAx(h.alive.clone()));
        let mut cfg = ClientConfig::new("test");
        cfg.mode = Mode::Background;
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: FAKE_TARGET,
            name: "Fixture".into(),
        };
        let mut c = Client::new(cfg, transport, backends);
        let mut send = |kind, id, data| brain.send_text(encode(kind, Some("s_1"), 1.0, id, &data)).unwrap();
        send(ev::SESSION_CREATED, 1, json!({"session": "s_1", "brain": "test"}));
        c.start(Duration::from_secs(1)).unwrap();
        c.capture_once().unwrap();
        for (i, line) in (1..).zip(lines.lines()) {
            let mut line = line.to_string();
            if let Some(text) = line.strip_prefix("say ") {
                send("say", i * 10, json!({"text": text}));
                line = format!("say {}", json!(text));
            }
            let cmd = json!({"cmd_id": format!("c_{i}"), "line": line, "mode": "background", "frame_seq": 1});
            send(ev::COMMANDS, i * 10 + 1, json!({"cmds": [cmd]}));
            while c.results.len() < i as usize {
                c.pump(Duration::from_secs(2)).unwrap();
            }
            assert!(c.results.iter().all(|r| r.ok), "{:?}", c.results);
        }
        after(&h);
        c.capture_once().ok();
        for (i, line) in (1000..).zip(later.lines()) {
            match line.strip_prefix("say ") {
                Some(text) => send("say", i, json!({"text": text})),
                None if line == "ask" => send(ev::AX_QUERY, i, json!({"query_id": "ax_1"})),
                None => send(
                    ev::TASK_UPDATED,
                    i,
                    json!({"task_id": 1, "state": line, "title": "test"}),
                ),
            }
        }
        let budget = Duration::from_secs(200);
        let mut now = Duration::ZERO;
        let outcome = wait_for_task(
            &mut c,
            budget,
            || {
                now += Duration::from_secs(5);
                now
            },
            &mut |_| {},
        );
        if h.alive.borrow().is_empty() && !later.ends_with("done") && !later.ends_with("stopped") {
            assert!(now >= LAST_WORD && now < budget, "silent brain: {now:?}");
        }
        (outcome, c.said.clone())
    }

    #[test]
    fn a_request_that_closes_the_app_ends_without_an_error() {
        let closed = |h: &fakes::FakeHandles| h.alive.borrow_mut().clear();
        for state in ["", "active", "stopped"] {
            assert_eq!(
                end_of_task("click 200 200", state, closed),
                (Ok(()), vec![APP_CLOSED.to_string()]),
                "{state:?}"
            );
            for (lines, said) in [("", vec![]), ("say One moment.", vec!["One moment.".to_string()])] {
                assert_eq!(
                    end_of_task(lines, state, closed),
                    (Err(APP_CLOSED.to_string()), said),
                    "{state:?}"
                );
            }
        }
    }

    #[test]
    fn brain_replies_after_app_exit_and_accessibility_errors_are_preserved() {
        let closed = |h: &fakes::FakeHandles| h.alive.borrow_mut().clear();
        let crashed = |h: &fakes::FakeHandles| {
            h.alive.borrow_mut().clear();
            h.crashed.set(true);
        };
        let later = "active\nsay One moment.\nask\nsay The total is 42 euros.\n";
        let said = |end: &[&str]| -> Vec<String> {
            ["One moment.", "The total is 42 euros."]
                .into_iter()
                .chain(end.iter().copied())
                .map(str::to_string)
                .collect()
        };
        for (state, after, outcome, end) in [
            ("done", closed as fn(&fakes::FakeHandles), Ok(()), vec![]),
            ("stopped", closed, Ok(()), vec![APP_CLOSED]),
            ("", closed, Ok(()), vec![APP_CLOSED]),
            ("done", crashed, Ok(()), vec![APP_CRASHED]),
            ("stopped", crashed, Err(APP_CRASHED.to_string()), vec![]),
        ] {
            assert_eq!(
                end_of_task("click 200 200", &format!("{later}{state}"), after),
                (outcome, said(&end)),
                "{state:?}"
            );
        }
    }

    #[test]
    fn a_crash_is_an_error_even_after_an_action_reached_the_app() {
        let crashed = |h: &fakes::FakeHandles| {
            h.alive.borrow_mut().clear();
            h.crashed.set(true);
        };
        for state in ["", "active", "stopped"] {
            for lines in ["", "click 200 200"] {
                assert_eq!(
                    end_of_task(lines, state, crashed).0,
                    Err(APP_CRASHED.to_string()),
                    "{state:?} {lines:?}"
                );
            }
        }
    }

    #[test]
    fn a_hidden_window_is_reported_when_the_task_stops() {
        let hidden = |h: &fakes::FakeHandles| h.hide.set(true);
        assert_eq!(
            end_of_task("click 200 200", "stopped", hidden),
            (Ok(()), vec![APP_HIDDEN.to_string()])
        );
        assert_eq!(
            end_of_task("click 200 200", "active", hidden).0,
            Err(TASK_TIMEOUT.into())
        );
        assert_eq!(
            end_of_task("click 200 200", "stopped", |_| {}).0,
            Err("task stopped".into())
        );
    }

    #[test]
    fn command_effects_that_never_reached_the_app_do_not_count_as_completion() {
        let result = |ok, error: &str| CommandResult {
            cmd_id: "c_1".into(),
            ok,
            at: 1.0,
            error: (!ok).then(|| error.to_string()),
            observed: ok.then(|| serde_json::json!({"via": error})),
        };
        assert!(reached_the_app(&result(true, "pid-events")));
        for nothing in ["noop", "dry-run"] {
            assert!(!reached_the_app(&result(true, nothing)), "{nothing}");
        }
        assert!(reached_the_app(&result(
            false,
            "uia: act: Catastrophic failure (0x8000FFFF)"
        )));
        for refused in ["stale_target", "off_target_window", "bad_command: read-only"] {
            assert!(!reached_the_app(&result(false, refused)), "{refused}");
        }
    }

    #[test]
    fn dry_run_is_the_default_and_drive_is_refused() {
        let a = parse_args(&s(&["--fake", "--text", "hi"])).unwrap();
        assert_eq!(
            (a.mode, a.fake, a.brain.as_str()),
            (Mode::DryRun, true, DEFAULT_BRAIN_URL)
        );
        assert!(parse_args(&s(&["--text", "  "])).is_err());
        assert!(parse_args(&s(&["--mode", "drive"])).is_err());
        assert!(
            parse_args(&s(&["--mode", "background"]))
                .unwrap_err()
                .contains("--private"),
            "full screen binds no app, so background could never act"
        );
        for mode in ["dry-run", "guide"] {
            assert!(parse_args(&s(&["--mode", mode])).is_ok(), "{mode} needs no --private");
        }
        assert!(parse_args(&s(&["--mode"])).is_err());
        assert!(parse_args(&s(&["--bogus"])).is_err());
        assert_eq!(
            parse_args(&s(&["--mode", "background", "--private", "FixtureApp"]))
                .unwrap()
                .private
                .as_deref(),
            Some("FixtureApp")
        );
    }

    #[test]
    fn stay_pumps_commands_and_refreshes_until_its_budget() {
        use crate::protocol::{encode, ev};
        use crate::transport::{Incoming, mem_pair};
        use serde_json::json;

        let (transport, mut brain) = mem_pair();
        let (backends, handles) = fakes::backends(Some(FAKE_TARGET));
        let mut cfg = ClientConfig::new("test");
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: FAKE_TARGET,
            name: "Fixture".into(),
        };
        let mut c = Client::new(cfg, transport, backends);
        brain
            .send_text(encode(
                ev::SESSION_CREATED,
                Some("s_1"),
                0.0,
                1,
                &json!({"session":"s_1","brain":"test"}),
            ))
            .unwrap();
        c.start(Duration::from_secs(1)).unwrap();
        c.capture_once().unwrap();
        brain
            .send_text(encode(
                ev::COMMANDS,
                Some("s_1"),
                1.0,
                2,
                &json!({"cmds":[{"cmd_id":"c1","line":r#"note "x""#}]}),
            ))
            .unwrap();

        let budget = Duration::from_secs(3);
        let mut clock = [0, 0, 1, 1, 2, 2, 3].into_iter().map(Duration::from_secs);
        let mut output = Vec::new();
        let result = stay_connected(&mut c, Some(budget), || clock.next().unwrap_or(budget), &mut |line| {
            output.push(line)
        });
        assert_eq!(result, Ok(()));
        assert_eq!(*handles.grabs.borrow(), 3, "initial capture plus one a second");
        assert!(output.iter().any(|line| line == "c1 ok=true "), "{output:?}");

        let mut replies = Vec::new();
        while let Ok(Some(incoming)) = brain.recv(Duration::ZERO) {
            if let Incoming::Text(text) = incoming {
                replies.push(text);
            }
        }
        assert!(
            replies
                .iter()
                .any(|line| line.contains("computer.command.results") && line.contains("c1")),
            "the MCP-style command result goes back to the brain: {replies:?}"
        );
    }
}
