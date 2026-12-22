//! A first-run question can outlast the brain's WebSocket keepalive deadline.
use std::net::{TcpListener, TcpStream};
use std::sync::mpsc;
use std::time::{Duration, Instant};

use freefall_client_core::consent::{Ask, Gate};
use freefall_client_core::fakes;
use freefall_client_core::protocol::{encode, ev};
use freefall_client_core::runner::{RunHooks, parse_args, run_with};
use serde_json::json;
use tungstenite::{Message, WebSocket};

const LIMIT: Duration = Duration::from_secs(3);

fn run(
    answer: &'static str,
    brain: impl FnOnce(WebSocket<TcpStream>, mpsc::Sender<()>) + Send + 'static,
) -> (Result<Vec<String>, String>, u32) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
    let args = parse_args(&["--brain".into(), url, "--text".into(), "hello".into()]).unwrap();
    let (ready, prompt) = mpsc::channel();
    let (finish, wait) = mpsc::channel();
    let peer = std::thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        stream.set_read_timeout(Some(LIMIT)).unwrap();
        let mut ws = tungstenite::accept(stream).unwrap();
        assert!(ws.read().unwrap().to_text().unwrap().contains(ev::SESSION_CREATE));
        let created = json!({"session":"s", "brain":"fixture"});
        ws.send(Message::text(encode(ev::SESSION_CREATED, Some("s"), 0., 1, &created)))
            .unwrap();
        prompt.recv_timeout(LIMIT).unwrap();
        brain(ws, finish);
    });
    let (backends, handles) = fakes::backends(None);
    let grabs = handles.grabs.clone();
    let mut hooks = RunHooks::fake();
    hooks.consent = Some(Gate::new(
        None,
        false,
        Box::new(move |_| {
            ready.send(()).unwrap();
            // Only answer after the peer has observed the expected control frames.
            wait.recv_timeout(2 * LIMIT).unwrap();
            assert_eq!(*grabs.borrow(), 0);
            Some(answer.into())
        }),
    ));
    let result = run_with("fixture", &args, backends, hooks);
    peer.join().unwrap();
    (result, *handles.grabs.borrow())
}

fn finish_task(ws: &mut WebSocket<TcpStream>) {
    let mut frame = false;
    loop {
        match ws.read().unwrap() {
            Message::Binary(_) => frame = true,
            Message::Text(t) if t.contains(ev::INPUT_TEXT_APPEND) => break,
            Message::Text(_) => {}
            other => panic!("unexpected {other:?}"),
        }
    }
    assert!(frame);
    let done = json!({"task_id":"t", "state":"done", "title":"fixture"});
    ws.send(Message::text(encode(ev::TASK_UPDATED, Some("s"), 1., 4, &done)))
        .unwrap();
}

#[test]
fn immediate_acceptance_still_sends_the_task() {
    let (result, _) = run("yes", |mut ws, answer| {
        answer.send(()).unwrap();
        finish_task(&mut ws);
    });
    result.unwrap();
}

#[test]
fn pongs_during_consent_but_only_shares_after_acceptance() {
    let (result, _) = run("yes", |mut ws, answer| {
        // A normal brain sends a label immediately after session.created.
        for (i, (kind, data)) in [
            (ev::LABEL_UPDATED, json!({"label":"Waiting for you"})),
            (ev::SAY, json!({"text":"queued"})),
        ]
        .into_iter()
        .enumerate()
        {
            ws.send(Message::text(encode(kind, Some("s"), 0., i as u64 + 2, &data)))
                .unwrap();
            let payload = tungstenite::Bytes::from(vec![i as u8]);
            ws.send(Message::Ping(payload.clone())).unwrap();
            assert_eq!(ws.read().expect("pong before consent"), Message::Pong(payload));
        }
        answer.send(()).unwrap();
        finish_task(&mut ws);
    });
    assert!(result.unwrap().iter().any(|line| line == "say: queued"));
}

#[test]
fn declining_sends_no_request_or_frame() {
    let (result, grabs) = run("n", |mut ws, answer| {
        // Dispatching a command here would send a result before the pong.
        let command = json!({"cmds":[{"cmd_id":"c1", "line":"press a", "mode":"dry-run"}]});
        ws.send(Message::text(encode(ev::COMMANDS, Some("s"), 0., 2, &command)))
            .unwrap();
        ws.send(Message::Ping(Default::default())).unwrap();
        assert_eq!(ws.read().unwrap(), Message::Pong(Default::default()));
        answer.send(()).unwrap();
        assert!(matches!(ws.read(), Err(_) | Ok(Message::Close(_))));
    });
    assert_eq!(result.unwrap_err(), "no screen sent: you did not accept");
    assert_eq!(grabs, 0);
}

#[test]
fn a_closed_session_cannot_start_capture_after_a_yes() {
    use tungstenite::protocol::{CloseFrame, frame::coding::CloseCode};

    let (result, grabs) = run("yes", |mut ws, answer| {
        ws.close(Some(CloseFrame {
            code: CloseCode::Normal,
            reason: "fixture stopped".into(),
        }))
        .unwrap();
        answer.send(()).unwrap();
        assert!(matches!(ws.read(), Err(_) | Ok(Message::Close(_))));
    });
    assert_eq!(result.unwrap_err(), "brain closed the session: fixture stopped");
    assert_eq!(grabs, 0);
}

/// Time from `session.created` to the first frame, for a gate that asks nothing.
fn first_frame_delay(gate: Gate) -> Duration {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
    let args = parse_args(&["--brain".into(), url, "--text".into(), "hello".into()]).unwrap();
    let peer = std::thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        stream.set_read_timeout(Some(LIMIT)).unwrap();
        let mut ws = tungstenite::accept(stream).unwrap();
        assert!(ws.read().unwrap().to_text().unwrap().contains(ev::SESSION_CREATE));
        let created = json!({"session":"s", "brain":"fixture"});
        let sent = Instant::now();
        ws.send(Message::text(encode(ev::SESSION_CREATED, Some("s"), 0., 1, &created)))
            .unwrap();
        let delay = loop {
            match ws.read().unwrap() {
                Message::Binary(_) => break sent.elapsed(),
                Message::Text(t) => assert!(!t.contains(ev::INPUT_TEXT_APPEND), "request before the frame"),
                other => panic!("unexpected {other:?}"),
            }
        };
        loop {
            if let Message::Text(t) = ws.read().unwrap()
                && t.contains(ev::INPUT_TEXT_APPEND)
            {
                break;
            }
        }
        let done = json!({"task_id":"t", "state":"done", "title":"fixture"});
        ws.send(Message::text(encode(ev::TASK_UPDATED, Some("s"), 1., 4, &done)))
            .unwrap();
        delay
    });
    let (backends, _handles) = fakes::backends(None);
    let mut hooks = RunHooks::fake();
    hooks.consent = Some(gate);
    run_with("fixture", &args, backends, hooks).unwrap();
    peer.join().unwrap()
}

fn never_asked() -> Ask {
    Box::new(|q: &str| panic!("asked although the answer is known: {q}"))
}

/// Median of a few runs: one slow scheduler tick must not decide it.
fn median_first_frame(mut gate: impl FnMut() -> Gate) -> Duration {
    let mut runs: Vec<Duration> = (0..5).map(|_| first_frame_delay(gate())).collect();
    runs.sort();
    runs[runs.len() / 2]
}

// The keepalive reader polls in 50 ms steps. A run that asks nothing must not
// wait for one of them before its first frame.
const NO_QUESTION_BOUND: Duration = Duration::from_millis(25);

#[test]
fn yes_on_the_command_line_sends_the_first_frame_without_waiting_on_the_reader() {
    let median = median_first_frame(|| Gate::new(None, true, never_asked()));
    assert!(median < NO_QUESTION_BOUND, "median {median:?}");
}

#[test]
fn an_earlier_yes_sends_the_first_frame_without_waiting_on_the_reader() {
    let dir = std::env::temp_dir().join(format!("freefall-consent-keepalive-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let path = dir.join("client-consent.json");
    // The first run accepts and keeps the recipients; later runs ask nothing.
    first_frame_delay(Gate::new(Some(path.clone()), true, never_asked()));
    assert!(path.exists());
    let median = median_first_frame(|| Gate::new(Some(path.clone()), false, never_asked()));
    let _ = std::fs::remove_dir_all(&dir);
    assert!(median < NO_QUESTION_BOUND, "median {median:?}");
}

type Queued = Vec<(&'static str, serde_json::Value)>;

fn labels(n: usize) -> Queued {
    vec![(ev::LABEL_UPDATED, json!({"label":"Listening"})); n]
}

/// `session.created`, the `queued` messages and, with `close`, a normal Close,
/// all already buffered when the gate returns. Returns the run, the grabs and
/// whether the peer saw a frame.
fn queued_before_the_gate(gate: Gate, queued: Queued, close: bool) -> (Result<Vec<String>, String>, u32, bool) {
    use tungstenite::protocol::{CloseFrame, frame::coding::CloseCode};

    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
    let args = parse_args(&["--brain".into(), url, "--text".into(), "hello".into()]).unwrap();
    let peer = std::thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        stream.set_read_timeout(Some(LIMIT)).unwrap();
        let mut ws = tungstenite::accept(stream).unwrap();
        assert!(ws.read().unwrap().to_text().unwrap().contains(ev::SESSION_CREATE));
        let created = json!({"session":"s", "brain":"fixture"});
        ws.write(Message::text(encode(ev::SESSION_CREATED, Some("s"), 0., 1, &created)))
            .unwrap();
        for (i, (kind, data)) in queued.into_iter().enumerate() {
            ws.write(Message::text(encode(kind, Some("s"), 0., i as u64 + 2, &data)))
                .unwrap();
        }
        if close {
            ws.write(Message::Close(Some(CloseFrame {
                code: CloseCode::Normal,
                reason: "fixture stopped".into(),
            })))
            .unwrap();
        }
        ws.flush().unwrap();
        let mut frame = false;
        loop {
            match ws.read() {
                Ok(Message::Binary(_)) => frame = true,
                Ok(Message::Text(t)) if !close && t.contains(ev::INPUT_TEXT_APPEND) => {
                    let done = json!({"task_id":"t", "state":"done", "title":"fixture"});
                    ws.send(Message::text(encode(ev::TASK_UPDATED, Some("s"), 1., 4, &done)))
                        .unwrap();
                }
                Ok(Message::Close(_)) | Err(_) => break frame,
                Ok(_) => {}
            }
        }
    });
    let (backends, handles) = fakes::backends(None);
    let mut hooks = RunHooks::fake();
    hooks.consent = Some(gate);
    let result = run_with("fixture", &args, backends, hooks);
    let frame = peer.join().unwrap();
    let grabs = *handles.grabs.borrow();
    (result, grabs, frame)
}

fn answers_yes_at_once() -> Ask {
    Box::new(|_: &str| Some("yes".into()))
}

#[test]
fn a_close_queued_behind_a_label_stops_capture_after_an_immediate_yes() {
    for _ in 0..5 {
        let (result, grabs, frame) =
            queued_before_the_gate(Gate::new(None, false, answers_yes_at_once()), labels(1), true);
        assert_eq!(result.unwrap_err(), "brain closed the session: fixture stopped");
        assert_eq!((grabs, frame), (0, false));
    }
}

#[test]
fn a_close_queued_behind_a_label_stops_capture_with_yes_on_the_command_line() {
    for _ in 0..5 {
        let (result, grabs, frame) = queued_before_the_gate(Gate::new(None, true, never_asked()), labels(1), true);
        assert_eq!(result.unwrap_err(), "brain closed the session: fixture stopped");
        assert_eq!((grabs, frame), (0, false));
    }
}

#[test]
fn a_queued_label_without_a_close_still_reaches_the_first_frame() {
    for gate in [
        Gate::new(None, false, answers_yes_at_once()),
        Gate::new(None, true, never_asked()),
    ] {
        let (result, grabs, frame) = queued_before_the_gate(gate, labels(1), false);
        result.unwrap();
        assert!(grabs > 0 && frame);
    }
}

#[test]
fn what_is_read_before_the_first_frame_stays_bounded() {
    let (result, grabs, frame) = queued_before_the_gate(Gate::new(None, true, never_asked()), labels(64), false);
    result.unwrap();
    assert!(grabs > 0 && frame);
    let (result, grabs, frame) = queued_before_the_gate(Gate::new(None, true, never_asked()), labels(65), false);
    assert_eq!(result.unwrap_err(), "too much data while waiting for consent");
    assert_eq!((grabs, frame), (0, false));
}

#[test]
fn messages_read_before_the_first_frame_are_still_handled_in_order() {
    let queued = vec![
        (ev::LABEL_UPDATED, json!({"label":"Listening"})),
        (ev::SAY, json!({"text":"queued"})),
    ];
    let (result, grabs, frame) = queued_before_the_gate(Gate::new(None, true, never_asked()), queued, false);
    assert!(result.unwrap().iter().any(|line| line == "say: queued"));
    assert!(grabs > 0 && frame);
}

#[test]
fn bytes_read_while_the_question_is_open_stay_bounded() {
    let (result, grabs) = run("yes", |mut ws, answer| {
        let label = json!({ "label": "x".repeat(1024 * 1024) });
        ws.send(Message::text(encode(ev::LABEL_UPDATED, Some("s"), 0., 2, &label)))
            .unwrap();
        // The reader refuses the message and stops reading, so no pong can
        // confirm it: give the megabyte time to arrive before answering.
        std::thread::sleep(Duration::from_millis(300));
        answer.send(()).unwrap();
        while ws.read().is_ok() {}
    });
    assert_eq!(result.unwrap_err(), "too much data while waiting for consent");
    assert_eq!(grabs, 0);
}
