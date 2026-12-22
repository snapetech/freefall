//! public #1213: the binary, with no brain listening and no bundled brain
//! next to it (a cargo build), says how to start one; a peer that accepts
//! and fails the handshake keeps its own error. Loopback and --fake only.

use std::net::TcpListener;
use std::process::Command;

fn run(url: &str) -> (Option<i32>, String) {
    let output = Command::new(env!("CARGO_BIN_EXE_freefall-windows"))
        .args(["--fake", "--brain", url])
        .output()
        .unwrap();
    (output.status.code(), String::from_utf8(output.stderr).unwrap())
}

#[test]
fn only_a_refused_connection_suggests_starting_the_brain() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
    let (closed, peer) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let (connection, _) = listener.accept().unwrap();
        connection.shutdown(std::net::Shutdown::Both).unwrap();
        drop(listener);
        closed.send(()).unwrap();
    });
    let (code, error) = run(&url);
    assert_eq!(code, Some(1));
    assert!(error.contains("handshake failed:"), "{error}");
    assert!(!error.contains("freefall-brain.cmd"), "{error}");

    // A second test could bind the port freed by the refusal check. Reuse
    // this address only after our peer has closed its listener.
    peer.recv_timeout(std::time::Duration::from_secs(5))
        .expect("the client did not reach the test listener");
    let (code, error) = run(&url);
    assert_eq!(code, Some(1));
    assert!(error.contains("cannot reach the brain:"), "{error}");
    assert!(error.contains("freefall-brain.cmd"), "{error}");
}
