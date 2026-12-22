//! The Windows client against the real Python brain (fake model, fake OS
//! backends, any OS): session.create says platform windows, so the brain
//! plans ctrl, never cmd (the Windows key). Dry-run: nothing is posted.
//!
//! Runs when FREEFALL_PYTHON points at a Python with the brain installed
//! (`make test-clients` sets it); skipped otherwise.

use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use freefall_client_core::fakes;
use freefall_client_core::protocol::BrainEvent;
use freefall_client_core::runner::{self, RunHooks};
use freefall_client_core::transport::WsTransport;
use freefall_client_core::{Client, ClientConfig};

struct Brain(Child);

impl Drop for Brain {
    fn drop(&mut self) {
        drop(self.0.stdin.take());
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn brain(provider: &str) -> Option<(Brain, String)> {
    let Ok(python) = std::env::var("FREEFALL_PYTHON") else {
        eprintln!("skipped: set FREEFALL_PYTHON to a Python with the brain installed");
        return None;
    };
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join("..");
    let data = root.join(".scratch").join("fake-brain-platform");
    std::fs::create_dir_all(&data).unwrap();
    let mut child = Command::new(python)
        .arg(root.join("clients").join("scripts").join("fake_brain.py"))
        .args(["--provider", provider])
        .arg("--data-dir")
        .arg(&data)
        .current_dir(&root)
        .env_remove("OPENAI_API_KEY")
        .env_remove("ANTHROPIC_API_KEY")
        .env_remove("GEMINI_API_KEY")
        .env_remove("OPENROUTER_API_KEY")
        .env_remove("FREEFALL_OWNER_TOKEN")
        .env_remove("FREEFALL_APP_KEYS")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("start the fake brain");
    let mut line = String::new();
    BufReader::new(child.stdout.take().unwrap())
        .read_line(&mut line)
        .unwrap();
    let port = line
        .trim()
        .strip_prefix("PORT ")
        .unwrap_or_else(|| panic!("fake brain said {line:?}"))
        .to_string();
    Some((Brain(child), format!("ws://127.0.0.1:{port}/v1/session")))
}

#[test]
fn the_brain_plans_ctrl_for_the_windows_client() {
    let Some((_b, url)) = brain("fake:demo") else { return };
    let (backends, h) = fakes::backends(None);
    let cfg = ClientConfig::new(freefall_windows::CLIENT_NAME);
    assert_eq!(cfg.platform.as_deref(), Some("windows"));
    let t = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
    let mut c = Client::new(cfg, t, backends);
    c.start(Duration::from_secs(5)).unwrap();
    c.capture_once().unwrap();
    // An instant command: planned without any model.
    c.send_text("zoom in").unwrap();
    let deadline = Instant::now() + Duration::from_secs(15);
    while c.results.is_empty() {
        assert!(Instant::now() < deadline, "no command: {:?}", c.log);
        if let Some(BrainEvent::TaskUpdated(t)) = c.pump(Duration::from_millis(100)).unwrap()
            && t.state == "done"
        {
            break;
        }
    }
    let planned = c.results[0].observed.as_ref().unwrap()["planned"].to_string();
    assert!(planned.contains("key_down control"), "{planned}");
    assert!(!planned.contains("cmd"), "{planned}");
    assert!(h.posted.borrow().is_empty(), "dry-run posts nothing");
}

#[test]
fn a_keyless_windows_install_can_still_run_instant_commands() {
    use freefall_client_core::consent::Gate;

    let Some((_b, url)) = brain("openrouter:example") else {
        return;
    };
    let python = PathBuf::from(std::env::var_os("FREEFALL_PYTHON").unwrap());
    let request = |text: &str, target: Option<&str>, allow: bool| {
        let mut args = runner::parse_args(&["--brain".into(), url.clone(), "--text".into(), text.into()]).unwrap();
        args.private = target.map(str::to_string);
        let (backends, h) = fakes::backends(target.map(|_| runner::FAKE_TARGET));
        let hooks = RunHooks {
            is_instant: Some(freefall_windows::brain::instant_check(python.clone())),
            consent: Some(Gate::new(
                None,
                false,
                Box::new(move |_| Some(if allow { "yes" } else { "no" }.into())),
            )),
            ..RunHooks::fake()
        };
        let outcome = runner::run_with(freefall_windows::CLIENT_NAME, &args, backends, hooks);
        assert!(h.posted.borrow().is_empty());
        if outcome.is_err() {
            assert_eq!(*h.grabs.borrow(), 0);
            assert!(h.ax_reads.borrow().is_empty());
        } else {
            assert!(*h.grabs.borrow() > 0);
        }
        outcome
    };

    for text in ["hi", "open the settings and turn on dark mode", "reload"] {
        let err = request(text, None, true).unwrap_err();
        assert!(
            err.contains("No key for OpenRouter.") && err.contains("OPENROUTER_API_KEY"),
            "{err}"
        );
    }
    // Browser-only shortcuts depend on the Private target. Consent still applies.
    assert_eq!(
        request("atrás", Some("chrome"), false).unwrap_err(),
        "no screen sent: you did not accept"
    );
    request("atrás", Some("chrome"), true).unwrap();
    request("scroll down", None, true).unwrap();
    request("zoom in", None, true).unwrap();
}
