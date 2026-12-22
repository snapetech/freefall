use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::time::Duration;

const MAX_LIFETIME: Duration = Duration::from_secs(60);
const STARTUP_NOTE: &str = "note: model x needs KEY, which is not set";
const EXIT_DIAGNOSTIC: &str = "error: boom";
const EXIT_CODE: i32 = 4;

fn main() {
    let Ok([mode, port, token]): Result<[String; 3], _> = std::env::args().skip(1).collect::<Vec<_>>().try_into()
    else {
        eprintln!("usage: freefall-brain-fixture <listen|die> <port> <token>");
        std::process::exit(2);
    };
    let exit_on_token = match mode.as_str() {
        "listen" => false,
        "die" => true,
        _ => {
            eprintln!("unknown mode {mode:?}");
            std::process::exit(2);
        }
    };
    let port: u16 = port.parse().unwrap_or_else(|e| {
        eprintln!("invalid port {port:?}: {e}");
        std::process::exit(2);
    });

    std::thread::spawn(|| {
        std::thread::sleep(MAX_LIFETIME);
        eprintln!("freefall-brain-fixture timed out after {} s", MAX_LIFETIME.as_secs());
        let _ = std::io::stderr().flush();
        std::process::exit(124);
    });

    let listener = TcpListener::bind(("127.0.0.1", port)).unwrap_or_else(|e| {
        eprintln!("failed to bind 127.0.0.1:{port}: {e}");
        std::process::exit(2);
    });
    if !exit_on_token {
        println!("{STARTUP_NOTE}");
        let _ = std::io::stdout().flush();
    }

    for conn in listener.incoming() {
        let Ok(mut stream) = conn else {
            continue;
        };
        if acknowledge_token(&mut stream, &token) && exit_on_token {
            drop(stream);
            drop(listener);
            eprintln!("{EXIT_DIAGNOSTIC}");
            let _ = std::io::stderr().flush();
            std::process::exit(EXIT_CODE);
        }
    }
}

fn acknowledge_token(stream: &mut TcpStream, token: &str) -> bool {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
    let mut line = String::new();
    let read = BufReader::new(&*stream).take(256).read_line(&mut line);
    if !matches!(read, Ok(n) if n > 0) || line.trim_end() != token {
        return false;
    }
    if stream.write_all(b"ok\n").is_err() || stream.flush().is_err() {
        return false;
    }
    let _ = stream.read(&mut [0u8; 1]);
    true
}
