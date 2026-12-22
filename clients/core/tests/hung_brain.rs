//! A brain that hangs with its socket open (a suspended process, a stuck event
//! loop) reads nothing more. Esc twice and `--seconds` still end the run, and a
//! held key is let go. Fake backends, loopback only.
use std::net::TcpListener;
use std::sync::{Arc, Mutex, mpsc};
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Capture, Frame};
use freefall_client_core::fakes;
use freefall_client_core::privacy::{CapturePlan, WindowInfo};
use freefall_client_core::protocol::{DisplayInfo, encode, ev};
use freefall_client_core::runner::{FAKE_TARGET, RunHooks, parse_args, run_with_output};
use freefall_client_core::safety::{UserEvent, UserEventKind};
use serde_json::json;
use tungstenite::Message;

/// More than the socket buffers of either end hold, on any system.
const FRAME: usize = 12 << 20;
/// A run that waits for the hung brain ends only when its socket closes, now.
const HANGS: Duration = Duration::from_secs(10);

struct BigFrames(Box<dyn Capture>);

impl Capture for BigFrames {
    fn displays(&self) -> Vec<DisplayInfo> {
        self.0.displays()
    }
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        self.0.display_bounds(display)
    }
    fn windows(&self) -> Vec<WindowInfo> {
        self.0.windows()
    }
    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let mut frame = self.0.grab(display, plan)?;
        frame.jpeg.resize(FRAME, 0);
        Ok(frame)
    }
}

/// A Background run that holds shift. Then the brain hangs, or keeps reading.
/// Esc twice comes 2.5 s later, with a frame on its way. Returns the
/// result, its lines and how long the run went on after Esc (or its start).
fn run(hangs: bool, seconds: &str, esc: bool) -> (Result<(), String>, Vec<String>, Duration) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
    let holding = Arc::new(Mutex::new(None::<Instant>));
    let (over, ended) = mpsc::channel::<()>();
    let since = holding.clone();
    let brain = std::thread::spawn(move || {
        let mut ws = tungstenite::accept(listener.accept().unwrap().0).unwrap();
        let say = |ws: &mut tungstenite::WebSocket<_>, kind: &str, data| {
            ws.send(Message::text(encode(kind, Some("s"), 1.0, 1, &data))).unwrap();
        };
        ws.read().unwrap();
        say(
            &mut ws,
            ev::SESSION_CREATED,
            json!({"session": "s", "brain": "fixture"}),
        );
        while !ws.read().unwrap().is_binary() {}
        let hold = json!({"cmds": [{"cmd_id": "c", "line": "hold shift", "frame_seq": 1}]});
        say(&mut ws, ev::COMMANDS, hold);
        loop {
            let m = ws.read().unwrap();
            if m.is_text() && m.to_text().unwrap().contains(ev::COMMAND_RESULTS) {
                break;
            }
        }
        *since.lock().unwrap() = Some(Instant::now());
        if hangs {
            let _ = ended.recv_timeout(HANGS);
        } else {
            while ws.read().is_ok() {}
        }
    });
    let args = ["--fake", "--brain", &url, "--text", "x", "--seconds", seconds];
    let args = [&args[..], &["--mode", "background", "--private", "FixtureApp"]].concat();
    let args = parse_args(&args.iter().map(|s| s.to_string()).collect::<Vec<_>>()).unwrap();
    let (mut backends, handles) = fakes::backends(Some(FAKE_TARGET));
    backends.capture = Box::new(BigFrames(backends.capture));
    let from = Arc::new(Mutex::new(Instant::now()));
    let pressed_at = from.clone();
    let mut pressed = !esc;
    let hooks = RunHooks {
        user_events: Box::new(move || {
            let due = holding
                .lock()
                .unwrap()
                .is_some_and(|t| t.elapsed() >= Duration::from_millis(2500));
            if pressed || !due {
                return Vec::new();
            }
            pressed = true;
            *pressed_at.lock().unwrap() = Instant::now();
            let kind = UserEventKind::KeyDown { escape: true };
            [0.0, 0.2].map(|t| UserEvent { kind, tag: 0, t }).into()
        }),
        ..RunHooks::fake()
    };
    let mut lines = Vec::new();
    let result = run_with_output("test", &args, backends, hooks, |l| lines.push(l));
    let took = from.lock().unwrap().elapsed();
    drop(over);
    brain.join().unwrap();
    assert!(handles.held.borrow().names().is_empty(), "shift is let go: {lines:?}");
    (result, lines, took)
}

#[test]
fn esc_twice_ends_a_run_whose_brain_hangs() {
    for hangs in [false, true] {
        let (result, lines, took) = run(hangs, "60", true);
        assert!(took < Duration::from_secs(4), "hangs {hangs}: {took:?} after Esc twice");
        assert_eq!(result, Ok(()), "{lines:?}");
        assert!(lines.iter().any(|l| l == "stopped: Esc pressed twice"), "{lines:?}");
    }
}

#[test]
fn seconds_end_a_run_whose_brain_hangs() {
    for hangs in [false, true] {
        let (result, lines, took) = run(hangs, "5", false);
        assert!(
            took < Duration::from_secs(9),
            "hangs {hangs}: {took:?} with --seconds 5"
        );
        assert_eq!(result, Err("timed out before the task ended".into()), "{lines:?}");
        // No more frames pile up behind the one the brain does not read.
        assert_eq!(
            lines.iter().any(|l| l.contains("the brain has not read")),
            hangs,
            "{lines:?}"
        );
    }
}
