use std::io::{BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::process::Command;
use std::time::{Duration, Instant};

use freefall_windows::brain::{StartedBrain, listening};

fn free_addr() -> SocketAddr {
    TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap()
}

fn fixture(mode: &str, addr: SocketAddr, token: &str) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_freefall-brain-fixture"));
    cmd.args([mode, &addr.port().to_string(), token]);
    cmd
}

fn send_token(addr: SocketAddr, token: &str) {
    let mut conn = TcpStream::connect_timeout(&addr, Duration::from_secs(5))
        .unwrap_or_else(|e| panic!("connect to stand-in brain at {addr}: {e}"));
    conn.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
    conn.set_write_timeout(Some(Duration::from_secs(5))).unwrap();
    writeln!(conn, "{token}").unwrap();
    conn.flush().unwrap();
    let mut ack = String::new();
    BufReader::new(&conn)
        .read_line(&mut ack)
        .expect("stand-in brain should acknowledge token");
    assert_eq!(ack.trim_end(), "ok", "unexpected reply from peer at {addr}");
}

#[test]
fn a_listening_brain_is_used_and_stopped_on_drop() {
    let addr = free_addr();
    let token = format!("ping-{}-{}", std::process::id(), addr.port());
    let mut brain = StartedBrain::start(fixture("listen", addr, &token), addr, Duration::from_secs(20)).unwrap();
    send_token(addr, &token);
    let note_deadline = Instant::now() + Duration::from_secs(5);
    while brain.notes().is_empty() && Instant::now() < note_deadline {
        if let Some(why) = brain.exited() {
            panic!("the stand-in brain exited before reporting its note: {why}");
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    assert_eq!(brain.notes(), ["note: model x needs KEY, which is not set"]);
    assert!(brain.exited().is_none(), "still running");
    let stopped = Instant::now();
    drop(brain);
    assert!(
        stopped.elapsed() < Duration::from_secs(10),
        "stopped on drop, not waited out"
    );
    assert!(!listening(addr), "the brain stopped with the run");
}

#[test]
fn a_brain_that_dies_during_the_run_says_why() {
    let addr = free_addr();
    let trigger = format!("die-{}-{}", std::process::id(), addr.port());
    let mut brain = StartedBrain::start(fixture("die", addr, &trigger), addr, Duration::from_secs(20)).unwrap();
    assert!(brain.exited().is_none(), "still running after startup");

    send_token(addr, &trigger);

    let deadline = Instant::now() + Duration::from_secs(20);
    let why = loop {
        if let Some(why) = brain.exited() {
            break why;
        }
        assert!(Instant::now() < deadline, "the stand-in brain should exit");
        std::thread::sleep(Duration::from_millis(10));
    };
    assert_eq!(
        why,
        "the brain exited (exit code 4) during the run. Its output:\nbrain: error: boom"
    );
    assert!(!listening(addr), "the listener closed when the brain exited");
}
