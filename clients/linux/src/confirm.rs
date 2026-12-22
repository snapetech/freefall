//! Safety-gate questions as desktop notifications with Allow and Deny.
//!
//! An MCP stay session can type into other apps, so a terminal prompt would
//! move keyboard focus. On X11, a notification asks in place; approval is
//! tied to the exact command and window and fails closed if either changes.

use std::collections::HashMap;
use std::io::Read;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use freefall_client_core::protocol::ConfirmRequest;
use freefall_client_core::session::Confirmer;

const MAX_WAIT: Duration = Duration::from_secs(120);

pub trait Windows {
    /// The window that has the keyboard now, or None if it is unclear.
    fn front(&mut self) -> Option<u32>;
    fn title(&mut self, id: u32) -> String;
    /// The process reported by the window manager, when available.
    fn process(&mut self, _id: u32) -> Option<u32> {
        None
    }
    /// Restore `id` and report whether it has the keyboard afterward.
    fn bring_back(&mut self, id: u32) -> bool;
}

pub const WINDOW_CHANGED: &str = "bad_command: the window you approved this for is not in front any more";
pub const COMMAND_MISMATCH: &str = "bad_command: this command does not match the open confirmation";
const CONFIRM_PENDING: &str = "bad_command: confirmation is still pending";
const CONFIRM_DENIED: &str = "bad_command: confirmation was denied or expired";

enum Permit {
    Pending { window: u32 },
    Approved { window: u32, until: Instant },
    Denied,
    Used,
}

struct Open {
    id: String,
    cmd_id: String,
    window: u32,
    child: Child,
    until: Instant,
}

pub struct Notifications {
    program: String,
    windows: Box<dyn Windows>,
    open: Vec<Open>,
    permits: HashMap<String, Permit>,
    unbound_request: bool,
    expected: Option<(u32, String)>,
}

impl Notifications {
    pub fn new(windows: Box<dyn Windows>) -> Self {
        Self::with_program("notify-send", windows)
    }

    pub fn with_program(program: &str, windows: Box<dyn Windows>) -> Self {
        Self {
            program: program.into(),
            windows,
            open: Vec::new(),
            permits: HashMap::new(),
            unbound_request: false,
            expected: None,
        }
    }

    /// Require each approval to name and return to this exact X11 app window.
    pub fn for_target(windows: Box<dyn Windows>, pid: u32, title: &str) -> Self {
        Self::with_program_target("notify-send", windows, pid, title)
    }

    fn with_program_target(program: &str, windows: Box<dyn Windows>, pid: u32, title: &str) -> Self {
        let mut confirmer = Self::new(windows);
        confirmer.program = program.into();
        confirmer.expected = Some((pid, title.to_string()));
        confirmer
    }

    fn is_expected(&mut self, id: u32) -> bool {
        match self.expected.as_ref() {
            Some((pid, title)) => self.windows.process(id) == Some(*pid) && self.windows.title(id) == *title,
            None => true,
        }
    }

    fn deny_active(&mut self) {
        for permit in self.permits.values_mut() {
            if matches!(permit, Permit::Pending { .. } | Permit::Approved { .. }) {
                *permit = Permit::Denied;
            }
        }
        for q in &mut self.open {
            close(&mut q.child);
        }
        self.open.clear();
    }
}

fn plain(text: &str) -> String {
    text.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;")
}

impl Confirmer for Notifications {
    fn ask(&mut self, r: &ConfirmRequest) -> Result<(), String> {
        let Some(cmd_id) = r.cmd_id.clone() else {
            self.unbound_request = true;
            self.deny_active();
            return Err("cannot ask: the question names no command".into());
        };
        if self.permits.contains_key(&cmd_id) {
            self.deny_active();
            self.permits.insert(cmd_id, Permit::Denied);
            return Err("cannot ask: the command already has a confirmation".into());
        }
        let wait = match Duration::try_from_secs_f64(r.countdown_s) {
            Ok(wait) if !wait.is_zero() => wait.min(MAX_WAIT),
            _ => {
                self.permits.insert(cmd_id, Permit::Denied);
                return Err("cannot ask: confirmation has no valid time remaining".into());
            }
        };
        let Some(window) = self.windows.front() else {
            self.permits.insert(cmd_id, Permit::Denied);
            return Err("cannot ask: no window has the keyboard, so an answer would not say where it goes".into());
        };
        if !self.is_expected(window) {
            self.permits.insert(cmd_id, Permit::Denied);
            return Err("cannot ask: the selected accessibility window is not in front".into());
        }
        let title: String = self.windows.title(window).chars().take(80).collect();
        let child = match Command::new(&self.program)
            .args(["--app-name=Freefall", "--urgency=critical", "--wait"])
            .args(["--action=allow=Allow", "--action=deny=Deny", "--"])
            .arg("Freefall asks before it acts")
            .arg(plain(&format!("{}\nIn window: {title}", r.summary)))
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
        {
            Ok(child) => child,
            Err(e) => {
                self.permits.insert(cmd_id, Permit::Denied);
                return Err(format!("cannot show a notification with {}: {e}", self.program));
            }
        };
        let until = Instant::now() + wait;
        self.permits.insert(cmd_id.clone(), Permit::Pending { window });
        self.open.push(Open {
            id: r.confirm_id.clone(),
            cmd_id,
            window,
            child,
            until,
        });
        Ok(())
    }

    fn answers(&mut self) -> Vec<(String, bool)> {
        let mut answers = Vec::new();
        let (windows, permits) = (&mut self.windows, &mut self.permits);
        self.open.retain_mut(|q| {
            let done = match q.child.try_wait() {
                Ok(None) if Instant::now() < q.until => return true,
                Ok(Some(status)) => {
                    let mut said = String::new();
                    if let Some(out) = q.child.stdout.as_mut() {
                        let _ = out.read_to_string(&mut said);
                    }
                    status.success() && said.trim() == "allow" && windows.bring_back(q.window)
                }
                _ => {
                    close(&mut q.child);
                    false
                }
            };
            let approved = if matches!(permits.get(&q.cmd_id), Some(Permit::Pending { window }) if *window == q.window)
            {
                if done {
                    permits.insert(
                        q.cmd_id.clone(),
                        Permit::Approved {
                            window: q.window,
                            until: q.until,
                        },
                    );
                    true
                } else {
                    permits.insert(q.cmd_id.clone(), Permit::Denied);
                    false
                }
            } else {
                false
            };
            answers.push((q.id.clone(), approved));
            false
        });
        answers
    }

    fn ready(&mut self, cmd_id: &str) -> Result<(), String> {
        if self.unbound_request {
            self.deny_active();
            return Err(CONFIRM_DENIED.into());
        }
        match self.permits.get(cmd_id) {
            Some(Permit::Pending { .. }) => {
                self.deny_active();
                Err(CONFIRM_PENDING.into())
            }
            Some(Permit::Denied | Permit::Used) => Err(CONFIRM_DENIED.into()),
            Some(Permit::Approved { window, until }) => {
                let (window, until) = (*window, *until);
                self.permits.insert(cmd_id.into(), Permit::Used);
                if Instant::now() >= until {
                    return Err(CONFIRM_DENIED.into());
                }
                if self.windows.front() != Some(window) || !self.is_expected(window) {
                    return Err(WINDOW_CHANGED.into());
                }
                Ok(())
            }
            None => {
                let another_is_open = self
                    .permits
                    .values()
                    .any(|p| matches!(p, Permit::Pending { .. } | Permit::Approved { .. }));
                if another_is_open {
                    self.deny_active();
                    Err(COMMAND_MISMATCH.into())
                } else {
                    Ok(())
                }
            }
        }
    }
}

fn close(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

impl Drop for Notifications {
    fn drop(&mut self) {
        for q in &mut self.open {
            close(&mut q.child);
        }
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    struct Fixed {
        back: bool,
        front_calls: usize,
        after: u32,
        pid: u32,
        title: &'static str,
        after_pid: Option<u32>,
        after_title: Option<&'static str>,
    }

    impl Windows for Fixed {
        fn front(&mut self) -> Option<u32> {
            let current = if self.front_calls == 0 { 7 } else { self.after };
            self.front_calls += 1;
            Some(current)
        }
        fn title(&mut self, _: u32) -> String {
            if self.front_calls >= 2 {
                self.after_title.unwrap_or(self.title).into()
            } else {
                self.title.into()
            }
        }
        fn process(&mut self, _: u32) -> Option<u32> {
            if self.front_calls >= 2 {
                self.after_pid.or(Some(self.pid))
            } else {
                Some(self.pid)
            }
        }
        fn bring_back(&mut self, _: u32) -> bool {
            self.back
        }
    }

    const SAME: Fixed = Fixed {
        back: true,
        front_calls: 0,
        after: 7,
        pid: 42,
        title: "Notes",
        after_pid: None,
        after_title: None,
    };

    fn request(cmd_id: Option<&str>, countdown_s: f64) -> ConfirmRequest {
        ConfirmRequest {
            confirm_id: "k_1".into(),
            cmd_id: cmd_id.map(str::to_string),
            summary: "type \"a b\"".into(),
            countdown_s,
        }
    }

    fn one_at_a_time() -> std::sync::MutexGuard<'static, ()> {
        static ONE: std::sync::Mutex<()> = std::sync::Mutex::new(());
        ONE.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn run(name: &str, script: &str, countdown_s: f64, windows: Fixed) -> (bool, Result<(), String>) {
        let _one = one_at_a_time();
        let path = std::env::temp_dir().join(format!("freefall-confirm-{name}-{}", std::process::id()));
        std::fs::write(&path, format!("#!/bin/sh\n{script}\n")).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
        let mut n = Notifications::with_program(path.to_str().unwrap(), Box::new(windows));
        n.ask(&request(Some("c_1"), countdown_s)).unwrap();
        let deadline = Instant::now() + Duration::from_secs(10);
        let answers = loop {
            let answers = n.answers();
            if !answers.is_empty() || Instant::now() > deadline {
                break answers;
            }
            std::thread::sleep(Duration::from_millis(10));
        };
        let _ = std::fs::remove_file(&path);
        assert_eq!(answers.len(), 1);
        assert_eq!(answers[0].0, "k_1");
        (answers[0].1, n.ready("c_1"))
    }

    #[test]
    fn approval_is_bound_to_the_command_and_front_window() {
        assert_eq!(run("same", "echo allow", 10.0, SAME), (true, Ok(())));
        let moved = Fixed {
            back: true,
            front_calls: 0,
            after: 9,
            ..SAME
        };
        assert_eq!(
            run("moved", "echo allow", 10.0, moved),
            (true, Err(WINDOW_CHANGED.into()))
        );

        let _one = one_at_a_time();
        let path = std::env::temp_dir().join(format!("freefall-confirm-mismatch-{}", std::process::id()));
        std::fs::write(&path, "#!/bin/sh\necho allow\n").unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
        let mut n = Notifications::with_program(path.to_str().unwrap(), Box::new(SAME));
        n.ask(&request(Some("c_1"), 10.0)).unwrap();
        let deadline = Instant::now() + Duration::from_secs(10);
        while n.answers().is_empty() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(n.ready("c_other"), Err(COMMAND_MISMATCH.into()));
        assert_eq!(
            n.ready("c_1"),
            Err(CONFIRM_DENIED.into()),
            "the approval cannot be replayed"
        );
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn target_approval_requires_the_selected_process_and_title() {
        let _one = one_at_a_time();
        let path = std::env::temp_dir().join(format!("freefall-confirm-target-{}", std::process::id()));
        std::fs::write(&path, "#!/bin/sh\necho allow\n").unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();

        let wrong_pid = Fixed { pid: 43, ..SAME };
        let mut n = Notifications::with_program_target(path.to_str().unwrap(), Box::new(wrong_pid), 42, "Notes");
        assert!(n.ask(&request(Some("c_1"), 10.0)).is_err());
        assert_eq!(n.ready("c_1"), Err(CONFIRM_DENIED.into()));

        let wrong_title = Fixed {
            title: "Browser",
            ..SAME
        };
        let mut n = Notifications::with_program_target(path.to_str().unwrap(), Box::new(wrong_title), 42, "Notes");
        assert!(n.ask(&request(Some("c_2"), 10.0)).is_err());
        assert_eq!(n.ready("c_2"), Err(CONFIRM_DENIED.into()));

        let changed = Fixed {
            after_title: Some("Other"),
            ..SAME
        };
        let mut n = Notifications::with_program_target(path.to_str().unwrap(), Box::new(changed), 42, "Notes");
        n.ask(&request(Some("c_3"), 10.0)).unwrap();
        let deadline = Instant::now() + Duration::from_secs(10);
        let answers = loop {
            let answers = n.answers();
            if !answers.is_empty() || Instant::now() >= deadline {
                break answers;
            }
            std::thread::sleep(Duration::from_millis(10));
        };
        assert_eq!(answers, vec![("k_1".into(), true)]);
        assert_eq!(n.ready("c_3"), Err(WINDOW_CHANGED.into()));

        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn pending_missing_and_invalid_requests_fail_closed() {
        let _one = one_at_a_time();
        let path = std::env::temp_dir().join(format!("freefall-confirm-pending-{}", std::process::id()));
        std::fs::write(&path, "#!/bin/sh\nsleep 30\n").unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
        let mut n = Notifications::with_program(path.to_str().unwrap(), Box::new(SAME));
        n.ask(&request(Some("c_pending"), 10.0)).unwrap();
        assert_eq!(n.ready("c_pending"), Err(CONFIRM_PENDING.into()));
        assert!(
            n.answers().is_empty(),
            "a canceled prompt cannot approve after a command raced it"
        );
        assert!(n.ask(&request(None, 10.0)).is_err());
        assert_eq!(n.ready("c_anything"), Err(CONFIRM_DENIED.into()));
        let _ = std::fs::remove_file(path);

        let mut bad = Notifications::new(Box::new(SAME));
        for (id, timeout) in [("negative", -1.0), ("nan", f64::NAN), ("zero", 0.0)] {
            assert!(bad.ask(&request(Some(id), timeout)).is_err());
            assert_eq!(bad.ready(id), Err(CONFIRM_DENIED.into()));
        }
    }

    #[test]
    fn only_allow_answers_and_markup_is_plain_text() {
        assert!(run("allow", "echo allow", 10.0, SAME).0);
        assert!(!run("deny", "echo deny", 10.0, SAME).0);
        assert!(!run("closed", "exit 0", 10.0, SAME).0);
        assert!(!run("failed", "echo allow; exit 1", 10.0, SAME).0);
        assert_eq!(plain("<b>&"), "&lt;b&gt;&amp;");
    }
}
