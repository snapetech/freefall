//! The WebSocket to the brain, and an in-memory pair for tests.
//!
//! The skeleton speaks plain `ws://` to a brain on this machine only
//! (127.0.0.1, ::1 or localhost). A remote brain over `wss://` is a later,
//! opt-in step.

use std::io::ErrorKind;
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::time::{Duration, Instant};

use tungstenite::{Message, WebSocket};

use crate::protocol::SESSION_PATH;

/// Largest inbound WebSocket message the client accepts: 8 MiB, matching the
/// brain's server (`max_size=8 << 20` in `server/__init__.py`). tungstenite's
/// default is 64 MiB; a brain or loopback peer must not be able to make the
/// client allocate more than the protocol allows.
pub const MAX_MESSAGE_SIZE: usize = 8 << 20;

/// The WebSocket limits used for the brain connection.
pub fn ws_config() -> tungstenite::protocol::WebSocketConfig {
    tungstenite::protocol::WebSocketConfig::default()
        .max_message_size(Some(MAX_MESSAGE_SIZE))
        .max_frame_size(Some(MAX_MESSAGE_SIZE))
}

#[derive(Debug, Clone, PartialEq)]
pub enum Incoming {
    Text(String),
    Binary(Vec<u8>),
    Closed,
}

pub trait Transport {
    fn send_text(&mut self, text: String) -> Result<(), String>;
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String>;
    /// None when nothing arrived within `timeout`.
    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String>;
}

/// Parse `ws://HOST:PORT/v1/session` and refuse anything that is not loopback.
/// Returns every resolved loopback address (`localhost` resolves to both `::1`
/// and `127.0.0.1` on Windows and macOS, while the brain binds `127.0.0.1`).
pub fn loopback_addrs(url: &str) -> Result<Vec<SocketAddr>, String> {
    let rest = url
        .strip_prefix("ws://")
        .ok_or("only ws:// to a local brain is supported")?;
    let (authority, path) = rest
        .split_once('/')
        .map(|(a, p)| (a, format!("/{p}")))
        .unwrap_or((rest, String::new()));
    if path != SESSION_PATH {
        return Err(format!("brain URL must end in {SESSION_PATH}"));
    }
    if authority.contains('@') {
        return Err("no credentials in the brain URL".into());
    }
    let addrs: Vec<SocketAddr> = authority
        .to_socket_addrs()
        .map_err(|e| format!("bad brain address: {e}"))?
        .collect();
    if addrs.is_empty() {
        return Err("bad brain address".into());
    }
    if !addrs.iter().all(|a| a.ip().is_loopback()) {
        return Err("the brain must be on this machine (loopback)".into());
    }
    Ok(addrs)
}

/// Parse `ws://HOST:PORT/v1/session` and return the first loopback address.
pub fn loopback_addr(url: &str) -> Result<SocketAddr, String> {
    loopback_addrs(url).map(|addrs| addrs[0])
}

/// Connect to the first reachable address in `addrs` within the shared
/// `timeout`, dividing the remaining budget across remaining addresses so a
/// slow refused IPv6 loopback on Windows still leaves time for `127.0.0.1`.
fn connect_loopback(addrs: &[SocketAddr], timeout: Duration) -> Result<TcpStream, String> {
    if addrs.is_empty() {
        return Err("bad brain address".into());
    }
    if !addrs.iter().all(|a| a.ip().is_loopback()) {
        return Err("the brain must be on this machine (loopback)".into());
    }
    let deadline = Instant::now() + timeout;
    let mut last_err = None;
    for (i, addr) in addrs.iter().enumerate() {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        let left = (addrs.len() - i) as u32;
        let step = (remaining / left).max(Duration::from_millis(1));
        match TcpStream::connect_timeout(addr, step) {
            Ok(stream) => return Ok(stream),
            Err(e) => last_err = Some(e),
        }
    }
    let reason = last_err.map_or_else(|| "timed out".into(), |e| e.to_string());
    Err(format!("cannot reach the brain: {reason}"))
}

/// A plain HTTP answer means something else owns the port (Docker Desktop on
/// 8765 in issue 1048): name that instead of a bare HTTP status.
fn handshake_error(addr: SocketAddr, error: tungstenite::Error) -> String {
    match error {
        tungstenite::Error::Http(response) => format!(
            "something other than a Freefall brain answered on {addr} (HTTP {}). \
             Another program may own that port: start the brain with --port and pass --brain with the same port.",
            response.status().as_u16()
        ),
        other => format!("handshake failed: {other}"),
    }
}

pub struct WsTransport {
    ws: WebSocket<TcpStream>,
}

impl WsTransport {
    pub fn connect(url: &str, timeout: Duration) -> Result<Self, String> {
        let addrs = loopback_addrs(url)?;
        let stream = connect_loopback(&addrs, timeout)?;
        let addr = stream.peer_addr().map_err(|e| e.to_string())?;
        stream.set_nodelay(true).ok();
        stream
            .set_read_timeout(Some(timeout.max(Duration::from_millis(1))))
            .map_err(|e| e.to_string())?;
        let (ws, _resp) =
            tungstenite::client::client_with_config(url, stream, Some(ws_config())).map_err(|e| match e {
                tungstenite::HandshakeError::Failure(error) => handshake_error(addr, error),
                tungstenite::HandshakeError::Interrupted(_) => "handshake interrupted".to_string(),
            })?;
        Ok(WsTransport { ws })
    }
}

impl Transport for WsTransport {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        self.ws.send(Message::text(text)).map_err(|e| e.to_string())
    }
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
        self.ws.send(Message::binary(bytes)).map_err(|e| e.to_string())
    }
    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String> {
        if timeout.is_zero() {
            // A wait is due. Check for a buffered stop without adding a
            // socket timeout. Tungstenite may already have the next frame.
            self.ws.get_mut().set_nonblocking(true).map_err(|e| e.to_string())?;
        } else {
            self.ws
                .get_mut()
                .set_read_timeout(Some(timeout.max(Duration::from_millis(1))))
                .map_err(|e| e.to_string())?;
        }
        let incoming = loop {
            break match self.ws.read() {
                Ok(Message::Text(t)) => Ok(Some(Incoming::Text(t.as_str().to_string()))),
                Ok(Message::Binary(b)) => Ok(Some(Incoming::Binary(b.to_vec()))),
                Ok(Message::Close(_)) => Ok(Some(Incoming::Closed)),
                Ok(_) => continue, // ping/pong: tungstenite answers on the next write
                Err(tungstenite::Error::Io(e)) if matches!(e.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {
                    Ok(None)
                }
                Err(tungstenite::Error::ConnectionClosed | tungstenite::Error::AlreadyClosed) => {
                    Ok(Some(Incoming::Closed))
                }
                Err(e) => Err(e.to_string()),
            };
        };
        if timeout.is_zero() {
            self.ws.get_mut().set_nonblocking(false).map_err(|e| e.to_string())?;
        }
        incoming
    }
}

/// One end of an in-memory connection.
pub struct MemTransport {
    tx: Sender<Incoming>,
    rx: Receiver<Incoming>,
}

/// (client end, brain end).
pub fn mem_pair() -> (MemTransport, MemTransport) {
    let (a_tx, a_rx) = channel();
    let (b_tx, b_rx) = channel();
    (MemTransport { tx: a_tx, rx: b_rx }, MemTransport { tx: b_tx, rx: a_rx })
}

impl Transport for MemTransport {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        self.tx.send(Incoming::Text(text)).map_err(|_| "peer gone".into())
    }
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
        self.tx.send(Incoming::Binary(bytes)).map_err(|_| "peer gone".into())
    }
    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String> {
        match self.rx.recv_timeout(timeout) {
            Ok(m) => Ok(Some(m)),
            Err(RecvTimeoutError::Timeout) => Ok(None),
            Err(RecvTimeoutError::Disconnected) => Ok(Some(Incoming::Closed)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn polling_reads_buffered_frames_and_leaves_the_next_read_blocking() {
        use std::net::TcpListener;
        use tungstenite::protocol::Role;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let stream = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        stream.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        let timeout = stream.read_timeout().unwrap();
        let (peer, _) = listener.accept().unwrap();
        let mut brain = WebSocket::from_raw_socket(peer, Role::Server, None);
        // An unmasked text frame ("a") already read ahead by Tungstenite.
        let ws = WebSocket::from_partially_read(stream, vec![0x81, 1, b'a'], Role::Client, None);
        let mut client = WsTransport { ws };
        assert_eq!(client.recv(Duration::ZERO).unwrap(), Some(Incoming::Text("a".into())));
        assert_eq!(client.recv(Duration::ZERO).unwrap(), None);
        assert_eq!(client.ws.get_ref().read_timeout().unwrap(), timeout);

        let send = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(10));
            brain.send(Message::text("b")).unwrap();
        });
        let next = client.recv(Duration::from_secs(2)).unwrap();
        send.join().unwrap();
        assert_eq!(next, Some(Incoming::Text("b".into())));
    }

    #[test]
    fn only_loopback_brains() {
        assert!(loopback_addr("ws://127.0.0.1:8765/v1/session").is_ok());
        assert!(loopback_addr("ws://[::1]:8765/v1/session").is_ok());
        assert!(loopback_addr("ws://10.0.0.2:8765/v1/session").is_err());
        assert!(loopback_addr("ws://8.8.8.8:80/v1/session").is_err());
        assert!(loopback_addr("wss://127.0.0.1:8765/v1/session").is_err());
        assert!(loopback_addr("ws://127.0.0.1:8765/other").is_err());
        let with_credentials = format!("ws://user{}127.0.0.1:8765/v1/session", '@');
        assert!(loopback_addr(&with_credentials).is_err());
        assert!(!loopback_addrs("ws://localhost:8765/v1/session").unwrap().is_empty());
    }

    #[test]
    fn connect_falls_back_across_loopback_addresses() {
        use std::net::TcpListener;

        let live = TcpListener::bind("127.0.0.1:0").unwrap();
        let live_addr = live.local_addr().unwrap();
        let dead = TcpListener::bind("127.0.0.1:0").unwrap();
        let dead_addr = dead.local_addr().unwrap();
        drop(dead);

        let server = std::thread::spawn(move || live.accept().unwrap());
        let stream = connect_loopback(&[dead_addr, live_addr], Duration::from_secs(5)).unwrap();
        assert_eq!(stream.peer_addr().unwrap(), live_addr);
        server.join().unwrap();
    }

    #[test]
    fn localhost_connects_to_ipv4_only_brain() {
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let url = format!("ws://localhost:{port}/v1/session");
        let addrs = loopback_addrs(&url).unwrap();
        if !addrs.iter().any(SocketAddr::is_ipv4) {
            return;
        }
        let server = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut ws = tungstenite::accept(stream).unwrap();
            ws.send(Message::text("ok")).unwrap();
            let _ = ws.close(None);
        });
        let mut client = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
        assert_eq!(
            client.recv(Duration::from_secs(2)).unwrap(),
            Some(Incoming::Text("ok".into()))
        );
        server.join().unwrap();
    }

    #[test]
    fn inbound_messages_are_capped_like_the_brain() {
        // The brain's websocket server caps a message at 8 MiB (server/__init__.py
        // max_size=8<<20); the client must not accept more than that from a
        // brain or a loopback peer. tungstenite's default is 64 MiB.
        assert_eq!(MAX_MESSAGE_SIZE, 8 << 20);
        assert_eq!(ws_config().max_message_size, Some(MAX_MESSAGE_SIZE));
    }

    #[test]
    fn a_plain_http_answer_names_the_likely_port_owner() {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 1024];
            let _ = stream.read(&mut buf);
            let _ = stream.write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n");
        });
        let url = format!("ws://127.0.0.1:{port}/v1/session");
        let error = match WsTransport::connect(&url, Duration::from_secs(5)) {
            Ok(_) => panic!("a plain HTTP answer is not a brain"),
            Err(e) => e,
        };
        server.join().unwrap();
        assert!(error.contains("something other than a Freefall brain"), "{error}");
        assert!(error.contains("404"), "{error}");
        assert!(error.contains("--port"), "{error}");
    }
}
