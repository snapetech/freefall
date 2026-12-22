//! The bundled brain (public #1213).
//!
//! The MSI puts the client in `bin\` (on PATH) and the brain's Python one
//! folder up, in `brain\python\`. A client started by hand connected to a
//! brain nobody had started and stopped at "connection refused". Now, when
//! nothing listens at `--brain` and the bundled brain is there, the client
//! starts it, waits until it listens, and stops it when the run ends, as the
//! Linux AppImage's AppRun does. If the brain exits first, or never listens,
//! the error carries the brain's own output.
//!
//! OS-neutral: the tests stand a shell script in for the brain's Python.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use freefall_client_core::owner::{self, Place};

/// How long a brain may take to listen. Its first start can be slow while
/// Windows scans the files; the Start menu entry waits as long.
pub const START_WAIT: Duration = Duration::from_secs(60);
/// The most brain output lines kept for an error (the last ones).
const KEEP_LINES: usize = 200;

/// The bundled brain's Python for the client at `exe`:
/// `<install>\bin\freefall-windows.exe` -> `<install>\brain\python\python.exe`.
/// None outside an install (a cargo build, a copied binary).
pub fn bundled_python(exe: &Path) -> Option<PathBuf> {
    let python = exe.parent()?.parent()?.join("brain").join("python").join("python.exe");
    python.is_file().then_some(python)
}

/// How long local instant-command classification may take before we give up
/// and keep the missing-key refusal.
pub const INSTANT_WAIT: Duration = Duration::from_secs(3);

/// Only on a missing planner key: use the installed brain's exact grammar
/// locally. No shell, no request in the command line, no screen or network.
/// If the helper fails, runs longer than [`INSTANT_WAIT`], or the run stops,
/// kill it and keep the original missing-key refusal.
pub fn instant_check(python: PathBuf) -> freefall_client_core::runner::InstantCheck {
    instant_check_with_wait(python, INSTANT_WAIT)
}

/// [`instant_check`] with an explicit wait limit.
pub fn instant_check_with_wait(python: PathBuf, wait: Duration) -> freefall_client_core::runner::InstantCheck {
    Box::new(move |text, target, stop| {
        let mut cmd = Command::new(python);
        cmd.args(["-I", "-B", "-m", "freefall.instant", target.unwrap_or_default()])
            .env_remove(owner::TOKEN_ENV);
        run_instant_check(cmd, text, wait, stop)
    })
}

fn run_instant_check(mut cmd: Command, text: &str, wait: Duration, stop: &mut dyn FnMut() -> bool) -> bool {
    if stop() {
        return false;
    }
    let Ok(mut child) = cmd
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
    else {
        return false;
    };
    let stdin = child.stdin.take();
    let bytes = text.as_bytes().to_vec();
    let writer = std::thread::spawn(move || {
        if let Some(mut pipe) = stdin {
            pipe.write_all(&bytes).is_ok()
        } else {
            false
        }
    });
    let stdout = child.stdout.take();
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(pipe) = stdout {
            let _ = pipe.take(16).read_to_end(&mut buf);
        }
        buf
    });
    let deadline = Instant::now() + wait;
    let status = loop {
        if stop() {
            let _ = child.kill();
            let _ = child.wait();
            break None;
        }
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) if Instant::now() < deadline => {
                let left = deadline.saturating_duration_since(Instant::now());
                std::thread::sleep(left.min(Duration::from_millis(10)));
            }
            Ok(None) | Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
        }
    };
    let sent = writer.join().unwrap_or(false);
    let out = reader.join().unwrap_or_default();
    sent && status.is_some_and(|s| s.success()) && out == b"instant"
}

/// The brain command `freefall-brain.cmd` runs, on `addr`. Its owner token is
/// sent on stdin (`--owner-token-stdin`), never in arguments or its environment.
pub fn command(python: &Path, addr: SocketAddr) -> Command {
    let mut cmd = Command::new(python);
    // -I: isolated, so user site-packages, PYTHONPATH and PYTHONUSERBASE
    // cannot load code into the brain (as freefall-brain.cmd).
    cmd.args(["-I", "-B", "-m", "freefall.cli", "serve", "--host"])
        .arg(addr.ip().to_string())
        .arg("--port")
        .arg(addr.port().to_string())
        // The brain keeps the shell's keys (the planner's key lives there),
        // but uses a hosted safety checker or speech-to-text only when the
        // user named one (config file, FREEFALL_DECIDER / _STT): a key
        // in the environment alone never sends anything to its company.
        .arg("--only-named-hosted")
        // A brain given an owner token serves only the app holding it.
        .arg("--owner-token-stdin")
        // The brain exits when its stdin closes: when this client exits,
        // even if it crashes, so no brain outlives the run.
        .env("FREEFALL_EXIT_WITH_APP", "1")
        .env_remove(owner::TOKEN_ENV);
    cmd
}

const LISTEN_WAIT: Duration = Duration::from_millis(300);

/// Whether something accepts connections at `addr`.
pub fn listening(addr: SocketAddr) -> bool {
    TcpStream::connect_timeout(&addr, LISTEN_WAIT).is_ok()
}

/// A brain this client started. Dropping it stops the brain.
pub struct StartedBrain {
    child: Child,
    output: Arc<Mutex<Vec<String>>>,
    readers: Vec<JoinHandle<()>>,
}

impl StartedBrain {
    /// Start `cmd` and wait up to `wait` for it to listen at `addr`. The
    /// error says why it did not, with what the brain printed.
    pub fn start(cmd: Command, addr: SocketAddr, wait: Duration) -> Result<Self, String> {
        Self::start_with_token(cmd, addr, wait, None)
    }

    /// Start `cmd`, write the optional token line while keeping stdin open for
    /// `FREEFALL_EXIT_WITH_APP`, and wait for the brain to listen at `addr`.
    pub fn start_with_token(
        mut cmd: Command,
        addr: SocketAddr,
        wait: Duration,
        token: Option<&str>,
    ) -> Result<Self, String> {
        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| {
                format!(
                    "cannot start the bundled brain ({}): {e}",
                    cmd.get_program().to_string_lossy()
                )
            })?;
        let output = Arc::new(Mutex::new(Vec::new()));
        let mut readers = Vec::new();
        if let Some(out) = child.stdout.take() {
            readers.push(read_lines(out, output.clone()));
        }
        if let Some(err) = child.stderr.take() {
            readers.push(read_lines(err, output.clone()));
        }
        if let Some(token) = token
            && let Some(stdin) = child.stdin.as_mut()
        {
            let _ = stdin.write_all(token.as_bytes());
            let _ = stdin.write_all(b"\n");
            let _ = stdin.flush();
        }
        let mut brain = StartedBrain { child, output, readers };
        let start = Instant::now();
        loop {
            if let Ok(Some(status)) = brain.child.try_wait() {
                brain.stop();
                return Err(format!(
                    "the brain exited ({}) before it listened on {addr}.{}",
                    describe(status),
                    brain.printed()
                ));
            }
            if listening(addr) {
                return Ok(brain);
            }
            if start.elapsed() >= wait {
                brain.stop();
                return Err(format!(
                    "the brain did not listen on {addr} within {} s, so it was stopped.{}",
                    wait.as_secs(),
                    brain.printed()
                ));
            }
            std::thread::sleep(Duration::from_millis(200));
        }
    }

    /// The brain's notes so far (missing keys, the checker it fell back to).
    pub fn notes(&self) -> Vec<String> {
        let lines = self.output.lock().unwrap_or_else(|e| e.into_inner());
        lines.iter().filter(|l| l.starts_with("note:")).cloned().collect()
    }

    /// When the brain has exited during the run: why, with its output.
    pub fn exited(&mut self) -> Option<String> {
        let status = self.child.try_wait().ok().flatten()?;
        self.stop();
        Some(format!(
            "the brain exited ({}) during the run.{}",
            describe(status),
            self.printed()
        ))
    }

    /// Stop the brain and collect the rest of its output. Safe to repeat.
    fn stop(&mut self) {
        drop(self.child.stdin.take());
        let _ = self.child.kill();
        let _ = self.child.wait();
        for reader in self.readers.drain(..) {
            let _ = reader.join();
        }
    }

    /// What the brain printed, one `brain:` line each, for an error.
    fn printed(&self) -> String {
        let lines = self.output.lock().unwrap_or_else(|e| e.into_inner());
        if lines.is_empty() {
            return " It printed nothing.".into();
        }
        let mut text = String::from(" Its output:");
        for line in lines.iter() {
            text.push_str("\nbrain: ");
            text.push_str(line);
        }
        text
    }
}

impl Drop for StartedBrain {
    fn drop(&mut self) {
        self.stop();
    }
}

fn read_lines(stream: impl Read + Send + 'static, output: Arc<Mutex<Vec<String>>>) -> JoinHandle<()> {
    std::thread::spawn(move || {
        let mut reader = BufReader::new(stream);
        let mut buf = Vec::new();
        while matches!(reader.read_until(b'\n', &mut buf), Ok(n) if n > 0) {
            let line = String::from_utf8_lossy(&buf).trim_end().to_string();
            buf.clear();
            let mut lines = output.lock().unwrap_or_else(|e| e.into_inner());
            lines.push(line);
            if lines.len() > KEEP_LINES {
                lines.remove(0);
            }
        }
    })
}

fn describe(status: ExitStatus) -> String {
    match status.code() {
        Some(code) => format!("exit code {code}"),
        None => "stopped by a signal".into(),
    }
}

/// The brain a real run talks to.
pub struct Ensured {
    /// The brain this run started; dropping it stops the brain.
    pub started: Option<StartedBrain>,
    /// Where to connect: the asked URL, or the next free port when another
    /// program holds the asked one.
    pub url: String,
    /// The token the brain must prove (None: a brain this run did not start).
    pub owner_token: Option<String>,
}

/// How long one probe of the brain port may take.
const PROBE_WAIT: Duration = Duration::from_secs(1);

/// Before a run. A launcher (the Start menu entry) that started a brain for
/// `url` gave its token in the environment: while something listens there,
/// that brain must prove it. Otherwise,
/// in an install, start the bundled brain with a fresh owner token when
/// nothing listens at `url`, or on the next free port when another program
/// (not a Freefall brain) holds it. A Freefall brain someone else runs is
/// used as it is, unverified. Outside an install nothing is started.
pub fn ensure(url: &str, exe: &Path, wait: Duration) -> Result<Ensured, String> {
    ensure_with(url, exe, wait, owner::from_env(url))
}

/// Only an unanswered address permits trying another address of the same URL.
/// Keep the existing occupied-port policy and never adopt a neighbouring port.
fn place_for_url(addrs: &[SocketAddr], probe: &dyn Fn(SocketAddr) -> owner::Listener) -> Result<Place, String> {
    let (&first, rest) = addrs.split_first().ok_or("bad brain address")?;
    if !addrs
        .iter()
        .all(|addr| addr.ip().is_loopback() && addr.port() == first.port())
    {
        return Err("expected loopback addresses for the same port".into());
    }
    let place = owner::place(first, probe)?;
    if matches!(place, Place::Start { moved: None, .. })
        && let Some(&other) = rest.iter().find(|&&addr| addr != first)
        && probe(other) == owner::Listener::Freefall
    {
        return Ok(Place::Use(other));
    }
    Ok(place)
}

/// Keep the selected endpoint and the original launcher's proof requirement
/// together, including a brain that answered only on the second check.
fn use_existing(url: &str, addr: SocketAddr, launcher: Option<String>) -> Result<Ensured, String> {
    let selected = owner::url(addr);
    // The runner also checks the final URL. Do not silently inherit a
    // launcher credential that did not match the original URL.
    if launcher.is_none() && selected != url && owner::from_env(&selected).is_some() {
        return Err(format!(
            "Use --brain {selected} to verify the brain started by the launcher."
        ));
    }
    Ok(Ensured {
        started: None,
        url: selected,
        owner_token: launcher,
    })
}

/// [`ensure`] with the launcher's token for `url` (None: no launcher).
pub fn ensure_with(url: &str, exe: &Path, wait: Duration, launcher: Option<String>) -> Result<Ensured, String> {
    let unverified = || Ensured {
        started: None,
        url: url.to_string(),
        owner_token: None,
    };
    let addrs = freefall_client_core::transport::loopback_addrs(url)?;
    // The launcher's brain, while it still listens. If it has gone (its
    // window was closed), start our own below with a fresh token, as when no
    // launcher was involved.
    if launcher.is_some() && listening(addrs[0]) {
        return use_existing(url, addrs[0], launcher);
    }
    let Some(python) = bundled_python(exe) else {
        return Ok(unverified());
    };
    let probe = |addr: SocketAddr| {
        // Preserve the first check and the existing neighbouring-port policy.
        if addr == addrs[0] || addr.port() != addrs[0].port() {
            owner::listener(addr, PROBE_WAIT)
        } else {
            owner::listener_with_connect_limit(addr, PROBE_WAIT, LISTEN_WAIT)
        }
    };
    match place_for_url(&addrs, &probe)? {
        Place::Use(addr) => use_existing(url, addr, launcher),
        Place::Start { addr, moved } => {
            if let Some(note) = moved {
                eprintln!("{note}");
            }
            eprintln!("Starting the bundled brain on {addr}. It stops when this run ends.");
            let token = owner::random_hex()?;
            let started = StartedBrain::start_with_token(command(&python, addr), addr, wait, Some(&token))?;
            Ok(Ensured {
                started: Some(started),
                url: owner::url(addr),
                owner_token: Some(token),
            })
        }
    }
}

/// The hint added to "cannot reach the brain" when this client did not
/// start one (no bundled brain next to it, or a brain that stopped).
pub const START_HINT: &str = "Run freefall-brain.cmd (MSI) or freefall serve (source) in another terminal and leave it open. \
     Match the host and port in --brain, e.g. add --host ::1 --port 8799 for ws://[::1]:8799/v1/session. \
     For the default address you can also use the Start menu.";

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    fn free_addr() -> SocketAddr {
        TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap()
    }

    #[test]
    fn a_second_answer_to_the_same_name_can_already_be_the_brain() {
        let v4 = SocketAddr::from(([127, 0, 0, 1], 8765));
        let v6 = SocketAddr::from((std::net::Ipv6Addr::LOCALHOST, 8765));
        for (first, other) in [(v4, v6), (v6, v4)] {
            let called = std::cell::RefCell::new(Vec::new());
            let place = place_for_url(&[first, first, other], &|addr| {
                called.borrow_mut().push(addr);
                if addr == other {
                    owner::Listener::Freefall
                } else {
                    owner::Listener::Nothing
                }
            });
            assert_eq!(place, Ok(Place::Use(other)));
            assert_eq!(*called.borrow(), [first, other]);
        }
    }

    #[test]
    fn an_invalid_list_is_rejected_before_the_first_probe() {
        let local: SocketAddr = "127.0.0.1:8765".parse().unwrap();
        let remote: SocketAddr = "192.0.2.1:8765".parse().unwrap();
        let other_port: SocketAddr = "[::1]:8766".parse().unwrap();
        for addrs in [&[][..], &[local, remote], &[remote, local], &[local, other_port]] {
            assert!(place_for_url(addrs, &|_| panic!("no probe expected")).is_err());
        }
    }

    #[test]
    fn a_reply_or_an_explicit_address_does_not_start_a_family_search() {
        let v4 = SocketAddr::from(([127, 0, 0, 1], 8765));
        let v6 = SocketAddr::from((std::net::Ipv6Addr::LOCALHOST, 8765));
        let unused = |addr| {
            assert_eq!(addr, v4);
            owner::Listener::Nothing
        };
        assert_eq!(
            place_for_url(&[v4], &unused),
            Ok(Place::Start { addr: v4, moved: None })
        );
        let p = place_for_url(&[v4, v6], &|addr| {
            assert_ne!(addr, v6);
            if addr == v4 {
                owner::Listener::Other
            } else {
                owner::Listener::Nothing
            }
        })
        .unwrap();
        assert!(matches!(p, Place::Start { addr, moved: Some(_) } if addr.ip() == v4.ip() && addr.port() == 8766));
    }

    #[test]
    fn choosing_a_numeric_address_keeps_the_launchers_proof_requirement() {
        let v6 = SocketAddr::from((std::net::Ipv6Addr::LOCALHOST, 8765));
        let asked = "ws://localhost:8765/v1/session";
        let result = use_existing(asked, v6, Some("fixture".into())).unwrap();
        assert!(result.started.is_none());
        assert_eq!(result.url, "ws://[::1]:8765/v1/session");
        assert_eq!(result.owner_token.as_deref(), Some("fixture"));
    }

    #[test]
    fn an_idle_first_address_adds_at_most_one_more_check() {
        let v4 = SocketAddr::from(([127, 0, 0, 1], 8765));
        let other = SocketAddr::from(([127, 0, 0, 2], 8765));
        let v6 = SocketAddr::from((std::net::Ipv6Addr::LOCALHOST, 8765));
        let seen = std::cell::RefCell::new(Vec::new());
        let answer = place_for_url(&[v4, v4, other, v6], &|addr| {
            seen.borrow_mut().push(addr);
            owner::Listener::Nothing
        });
        assert_eq!(answer, Ok(Place::Start { addr: v4, moved: None }));
        assert_eq!(*seen.borrow(), [v4, other]);
    }

    #[test]
    fn the_bundled_python_is_one_folder_above_bin() {
        let root = std::env::temp_dir().join(format!("freefall-brain-layout-{}", std::process::id()));
        let python = root.join("brain").join("python");
        std::fs::create_dir_all(&python).unwrap();
        std::fs::create_dir_all(root.join("bin")).unwrap();
        let exe = root.join("bin").join("freefall-windows.exe");
        assert_eq!(bundled_python(&exe), None, "no python.exe yet");
        std::fs::write(python.join("python.exe"), b"").unwrap();
        assert_eq!(bundled_python(&exe), Some(python.join("python.exe")));
        assert_eq!(bundled_python(Path::new("freefall-windows.exe")), None);
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn the_command_is_freefall_brain_cmd_on_the_clients_port() {
        let addr: SocketAddr = "127.0.0.1:8799".parse().unwrap();
        let cmd = command(Path::new("python.exe"), addr);
        let args: Vec<_> = cmd.get_args().map(|a| a.to_string_lossy().into_owned()).collect();
        assert_eq!(
            args,
            [
                "-I",
                "-B",
                "-m",
                "freefall.cli",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                "8799",
                "--only-named-hosted",
                "--owner-token-stdin"
            ]
        );
        let envs: Vec<_> = cmd.get_envs().collect();
        assert!(envs.contains(&("FREEFALL_EXIT_WITH_APP".as_ref(), Some("1".as_ref()))));
        assert!(envs.contains(&(owner::TOKEN_ENV.as_ref(), None)));
    }

    #[test]
    fn nothing_starts_outside_an_install_or_when_a_brain_listens() {
        let exe = Path::new("freefall-windows.exe");
        let addr = free_addr();
        assert!(
            ensure(&format!("ws://{addr}/v1/session"), exe, START_WAIT)
                .unwrap()
                .started
                .is_none()
        );
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
        let ensured = ensure(&url, exe, START_WAIT).unwrap();
        assert!(ensured.started.is_none() && ensured.owner_token.is_none());
        assert_eq!(ensured.url, url);
        assert!(ensure("ws://example.com:8765/v1/session", exe, START_WAIT).is_err());
    }

    #[test]
    fn a_launcher_token_is_used_only_while_its_brain_listens() {
        let exe = Path::new("freefall-windows.exe");
        let token = Some("a".repeat(64));
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}/v1/session", listener.local_addr().unwrap());
        let ensured = ensure_with(&url, exe, START_WAIT, token.clone()).unwrap();
        assert_eq!(ensured.owner_token, token, "the launcher's brain proves its token");
        // The launcher's brain has gone: the token is not offered to whatever
        // comes next; the run goes on as if no launcher were involved (here
        // outside an install, so nothing starts and nothing is verified).
        // (Port 1: nothing listens there, and no other test can take it.)
        let gone = "ws://127.0.0.1:1/v1/session";
        let ensured = ensure_with(gone, exe, START_WAIT, token).unwrap();
        assert!(ensured.started.is_none() && ensured.owner_token.is_none());
    }

    #[test]
    fn a_missing_brain_program_says_so() {
        let err = StartedBrain::start(Command::new("freefall-no-such-python"), free_addr(), START_WAIT)
            .err()
            .unwrap();
        assert!(
            err.starts_with("cannot start the bundled brain (freefall-no-such-python):"),
            "{err}"
        );
    }

    #[cfg(windows)]
    fn sleep_command(seconds: u64) -> Command {
        let mut cmd = Command::new("powershell");
        cmd.args(["-NoProfile", "-Command", &format!("Start-Sleep -Seconds {seconds}")]);
        cmd
    }

    #[cfg(unix)]
    fn sleep_command(seconds: u64) -> Command {
        sh(&format!("exec sleep {seconds}"))
    }

    #[cfg(windows)]
    fn print_command(expr: &str) -> Command {
        let mut cmd = Command::new("powershell");
        cmd.args([
            "-NoProfile",
            "-Command",
            &format!("[void][Console]::In.ReadToEnd(); [Console]::Out.Write({expr})"),
        ]);
        cmd
    }

    #[cfg(unix)]
    fn print_command(expr: &str) -> Command {
        sh(&format!("cat >/dev/null; printf %s {expr}"))
    }

    #[test]
    fn instant_check_bounds_wait_and_aborts_on_stop() {
        // Already stopped: returns false without spawning.
        let missing = Command::new("freefall-no-such-instant-helper");
        assert!(!run_instant_check(
            missing,
            "scroll down",
            Duration::from_secs(1),
            &mut || true
        ));

        // Slow child without stop: killed at the wait limit instead of waiting 10 s.
        let start = Instant::now();
        assert!(!run_instant_check(
            sleep_command(10),
            "scroll down",
            Duration::from_millis(250),
            &mut || false
        ));
        assert!(
            start.elapsed() < Duration::from_secs(4),
            "timed out child waited too long: {:?}",
            start.elapsed()
        );

        // Slow child with stop: killed once stop turns true, well before the wait limit.
        let start = Instant::now();
        let mut ticks = 0u32;
        assert!(!run_instant_check(
            sleep_command(10),
            "scroll down",
            Duration::from_secs(5),
            &mut || {
                ticks += 1;
                ticks >= 3
            }
        ));
        assert!(
            start.elapsed() < Duration::from_secs(3),
            "stopped child waited too long: {:?}",
            start.elapsed()
        );
    }

    #[test]
    fn instant_check_requires_exact_output() {
        #[cfg(windows)]
        let (exact, trailing, oversized) = ("'instant'", "\"instant`n\"", "'x' * 100000");
        #[cfg(unix)]
        let (exact, trailing, oversized) = ("'instant'", "'instant\\n'", "$(printf '%*s' 100000 '' | tr ' ' x)");
        assert!(run_instant_check(
            print_command(exact),
            "scroll down",
            Duration::from_secs(5),
            &mut || false
        ));
        assert!(!run_instant_check(
            print_command(trailing),
            "scroll down",
            Duration::from_secs(5),
            &mut || false
        ));
        assert!(!run_instant_check(
            print_command(oversized),
            "scroll down",
            Duration::from_secs(5),
            &mut || false
        ));
    }

    #[cfg(unix)]
    fn sh(script: &str) -> Command {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", script]);
        cmd
    }

    #[cfg(unix)]
    #[test]
    fn stdin_stays_open_after_the_token_line() {
        // FREEFALL_EXIT_WITH_APP makes the brain exit at EOF; the pipe must
        // stay open after the token until this client run ends.
        let addr = free_addr();
        let script = format!(
            "exec python3 -c 'import socket, sys; print(\"note: token\", sys.stdin.readline().strip(), flush=True); \
             s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); \
             s.bind((\"127.0.0.1\", {})); s.listen(); sys.stdin.read()'",
            addr.port()
        );
        let token = "a".repeat(64);
        let mut brain =
            StartedBrain::start_with_token(sh(&script), addr, Duration::from_secs(20), Some(&token)).unwrap();
        std::thread::sleep(Duration::from_secs(1));
        assert_eq!(brain.exited(), None, "stdin closed while the run was on");
        assert_eq!(brain.notes(), [format!("note: token {token}")]);
    }

    #[cfg(unix)]
    #[test]
    fn a_brain_that_exits_at_once_reports_its_own_output() {
        let cmd = sh("echo 'brain python: test'; echo 'ModuleNotFoundError: No module named freefall' >&2; exit 3");
        let addr = free_addr();
        let err = StartedBrain::start(cmd, addr, START_WAIT).err().unwrap();
        assert!(
            err.starts_with(&format!("the brain exited (exit code 3) before it listened on {addr}.")),
            "{err}"
        );
        assert!(
            err.contains("\nbrain: ModuleNotFoundError: No module named freefall"),
            "{err}"
        );
        assert!(err.contains("\nbrain: brain python: test"), "{err}");
    }

    #[cfg(unix)]
    #[test]
    fn a_silent_brain_that_never_listens_is_stopped() {
        let start = Instant::now();
        let err = StartedBrain::start(sh("exec sleep 30"), free_addr(), Duration::from_millis(500))
            .err()
            .unwrap();
        assert!(err.contains("did not listen"), "{err}");
        assert!(err.ends_with("It printed nothing."), "{err}");
        assert!(start.elapsed() < Duration::from_secs(10), "stopped, not waited out");
    }
}
