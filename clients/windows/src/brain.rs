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

/// The brain command `freefall-brain.cmd` runs, on `addr`.
/// `token`: the owner token the brain proves to this client.
pub fn command(python: &Path, addr: SocketAddr, token: &str) -> Command {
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
        // The brain exits when its stdin closes: when this client exits,
        // even if it crashes, so no brain outlives the run.
        .env("FREEFALL_EXIT_WITH_APP", "1")
        // A brain given an owner token serves only the app holding it.
        // The brain reads it once and removes it from its environment.
        .env(owner::TOKEN_ENV, token);
    cmd
}

/// Whether something accepts connections at `addr`.
pub fn listening(addr: SocketAddr) -> bool {
    TcpStream::connect_timeout(&addr, Duration::from_millis(300)).is_ok()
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
    pub fn start(mut cmd: Command, addr: SocketAddr, wait: Duration) -> Result<Self, String> {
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

/// [`ensure`] with the launcher's token for `url` (None: no launcher).
pub fn ensure_with(url: &str, exe: &Path, wait: Duration, launcher: Option<String>) -> Result<Ensured, String> {
    let unverified = || Ensured {
        started: None,
        url: url.to_string(),
        owner_token: None,
    };
    let addr = freefall_client_core::transport::loopback_addr(url)?;
    // The launcher's brain, while it still listens. If it has gone (its
    // window was closed), start our own below with a fresh token, as when no
    // launcher was involved.
    if let Some(token) = launcher
        && listening(addr)
    {
        return Ok(Ensured {
            owner_token: Some(token),
            ..unverified()
        });
    }
    let Some(python) = bundled_python(exe) else {
        return Ok(unverified());
    };
    match owner::place(addr, &|a| owner::listener(a, PROBE_WAIT))? {
        Place::Use(_) => Ok(unverified()),
        Place::Start { addr, moved } => {
            if let Some(note) = moved {
                eprintln!("{note}");
            }
            eprintln!("Starting the bundled brain on {addr}. It stops when this run ends.");
            let token = owner::random_hex()?;
            let started = StartedBrain::start(command(&python, addr, &token), addr, wait)?;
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
        let cmd = command(Path::new("python.exe"), addr, &"a".repeat(64));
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
                "--only-named-hosted"
            ]
        );
        let envs: Vec<_> = cmd.get_envs().collect();
        assert!(envs.contains(&("FREEFALL_EXIT_WITH_APP".as_ref(), Some("1".as_ref()))));
        let token = "a".repeat(64);
        assert!(envs.contains(&("FREEFALL_OWNER_TOKEN".as_ref(), Some(token.as_ref()))));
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

    #[cfg(unix)]
    #[test]
    fn a_listening_brain_is_used_and_stopped_on_drop() {
        // Only our child can report the probe it accepted. Another test may
        // have taken the port released by free_addr().
        let addr = free_addr();
        let script = format!(
            "exec python3 -c 'import socket, time; s = socket.socket(); \
             s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind((\"127.0.0.1\", {})); \
             s.listen(); s.accept()[0].close(); \
             print(\"note: model x needs KEY, which is not set\", flush=True); time.sleep(60)'",
            addr.port()
        );
        let wait = Duration::from_secs(20);
        let deadline = Instant::now() + wait;
        let mut brain = StartedBrain::start(sh(&script), addr, wait).unwrap();
        // A successful connect does not mean the pipe reader has run yet.
        while brain.notes().is_empty() && brain.exited().is_none() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(brain.notes(), ["note: model x needs KEY, which is not set"]);
        assert!(brain.exited().is_none(), "still running");
        drop(brain);
        assert!(!listening(addr), "the brain stopped with the run");
    }

    #[cfg(unix)]
    #[test]
    fn a_brain_that_dies_during_the_run_says_why() {
        let addr = free_addr();
        let script = format!(
            "exec python3 -c 'import socket, sys, time; s = socket.socket(); \
             s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind((\"127.0.0.1\", {})); s.listen(); \
             time.sleep(1); print(\"error: boom\", file=sys.stderr); sys.exit(4)'",
            addr.port()
        );
        let mut brain = StartedBrain::start(sh(&script), addr, Duration::from_secs(20)).unwrap();
        let deadline = Instant::now() + Duration::from_secs(20);
        let why = loop {
            if let Some(why) = brain.exited() {
                break why;
            }
            assert!(Instant::now() < deadline, "the stand-in brain should exit");
            std::thread::sleep(Duration::from_millis(100));
        };
        assert_eq!(
            why,
            "the brain exited (exit code 4) during the run. Its output:\nbrain: error: boom"
        );
    }
}
