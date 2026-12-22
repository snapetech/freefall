//! End to end on a real Windows desktop (the windows-latest runner): the real
//! backends against the Win32 fixture app and the real brain with a scripted
//! fake model. Private mode, background mode: the client reads the fixture's
//! UI Automation tree, the scripted planner types into the Name field and
//! presses the button by element number, and the fixture reports the press.
//! Also: a press that opens a dialog, a full-screen frame, and the hooks seeing
//! Esc twice.
//!
//! These inject input and capture the screen, so they only run when
//! FREEFALL_WINDOWS_E2E=1 (CI sets it); elsewhere they return at once. With
//! it set, the Private-mode test needs FREEFALL_PYTHON pointing at a Python
//! with the brain installed, and fails without it rather than skipping.
#![cfg(windows)]

use std::cell::RefCell;
use std::io::{BufRead, BufReader};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::rc::Rc;
use std::sync::mpsc::{Receiver, channel};
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Accessibility, AxAction, Backends, Capture, Frame};
use freefall_client_core::privacy::{self, AxNode, CapturePlan, CaptureScope, TargetBinding, WindowInfo};
use freefall_client_core::protocol::{AxElement, BrainEvent, DisplayInfo, Mode};
use freefall_client_core::safety::{Decision, InputArbiter};
use freefall_client_core::transport::WsTransport;
use freefall_client_core::{Client, ClientConfig};
use freefall_windows::{CLIENT_NAME, win};
use windows::Win32::Foundation::HWND;
use windows::Win32::System::Threading::CREATE_NO_WINDOW;

const SECRET: &str = "fixture-secret-7f3a";

fn enabled() -> bool {
    if std::env::var("FREEFALL_WINDOWS_E2E").as_deref() != Ok("1") {
        eprintln!("skipped: set FREEFALL_WINDOWS_E2E=1 on a Windows desktop you can give to the test");
        return false;
    }
    true
}

fn repo() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join("..")
}

struct Proc(Child);

impl Drop for Proc {
    fn drop(&mut self) {
        drop(self.0.stdin.take());
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn lines(child: &mut Child) -> Receiver<String> {
    let (tx, rx) = channel();
    let out = child.stdout.take().unwrap();
    std::thread::spawn(move || {
        for line in BufReader::new(out).lines().map_while(Result::ok) {
            if tx.send(line).is_err() {
                break;
            }
        }
    });
    rx
}

/// The real brain with the scripted fake model, reading its replies from `script`.
/// Only called once `enabled()`: with FREEFALL_WINDOWS_E2E=1 a missing
/// FREEFALL_PYTHON fails the test, so a CI step without it cannot pass by
/// skipping.
fn brain(script: &Path) -> (Proc, String) {
    let python = std::env::var("FREEFALL_PYTHON")
        .expect("FREEFALL_WINDOWS_E2E=1 needs FREEFALL_PYTHON: a Python with the brain installed");
    let root = repo();
    let data = root.join(".scratch").join("fake-brain-windows");
    std::fs::create_dir_all(&data).unwrap();
    let child = Command::new(python)
        .arg(root.join("clients").join("scripts").join("fake_brain.py"))
        .args(["--provider", "fake:scripted", "--data-dir"])
        .arg(&data)
        .current_dir(&root)
        .env("FREEFALL_FAKE_SCRIPT_FILE", script)
        .env_remove("OPENAI_API_KEY")
        .env_remove("ANTHROPIC_API_KEY")
        .env_remove("GEMINI_API_KEY")
        .env_remove("OPENROUTER_API_KEY")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("start the fake brain with FREEFALL_PYTHON or python on PATH");
    let mut brain = Proc(child);
    let rx = lines(&mut brain.0);
    let line = rx
        .recv_timeout(Duration::from_secs(30))
        .expect("fake brain printed no port; set FREEFALL_PYTHON to a Python with the brain installed");
    let port = line
        .trim()
        .strip_prefix("PORT ")
        .unwrap_or_else(|| panic!("fake brain said {line:?}"))
        .to_string();
    (brain, format!("ws://127.0.0.1:{port}/v1/session"))
}

struct Fixture {
    _proc: Proc,
    pid: u32,
    out: Receiver<String>,
}

fn fixture() -> Fixture {
    fixture_with(&[])
}

fn fixture_with(args: &[&str]) -> Fixture {
    let mut child = Command::new(env!("CARGO_BIN_EXE_freefall-fixture"))
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("start the fixture");
    let out = lines(&mut child);
    let ready = out.recv_timeout(Duration::from_secs(10)).expect("fixture not ready");
    let pid = ready
        .strip_prefix("ready pid=")
        .and_then(|p| p.parse().ok())
        .unwrap_or_else(|| panic!("{ready:?}"));
    Fixture {
        _proc: Proc(child),
        pid,
        out,
    }
}

/// The fixture with its dialog open: target app, dialog handle and bounds.
fn with_dialog(args: &[&str]) -> (Fixture, TargetBinding, HWND, [f64; 4]) {
    win::init().unwrap();
    let fx = fixture_with(args);
    let deadline = Instant::now() + Duration::from_secs(10);
    let target = loop {
        match win::find_target("freefall-fixture") {
            Ok(t) => break t,
            Err(e) if Instant::now() > deadline => panic!("{e}"),
            Err(_) => std::thread::sleep(Duration::from_millis(100)),
        }
    };
    assert_eq!(target.pid, fx.pid);
    let dialog = win::probe::raw_windows()
        .into_iter()
        .find(|w| w.pid == target.pid && w.class == "FreefallFixtureDialog")
        .expect("the dialog is open");
    (fx, target, win::probe::hwnd(dialog.hwnd), dialog.rect())
}

/// Records every tree the real backend returns.
struct RecordingAx {
    inner: Box<dyn Accessibility>,
    trees: Rc<RefCell<Vec<Vec<AxNode>>>>,
    reads: Rc<RefCell<Vec<TargetBinding>>>,
}

impl Accessibility for RecordingAx {
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.reads.borrow_mut().push(target);
        let t = self.inner.tree(target, region, frame)?;
        self.trees.borrow_mut().push(t.clone());
        Ok(t)
    }
    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        self.inner.act(target, element, action)
    }
}

/// Owner, width and height of one captured frame.
type FrameRecord = (Option<TargetBinding>, u32, u32);

/// Records the owner and size of every frame.
struct RecordingCapture {
    inner: Box<dyn Capture>,
    frames: Rc<RefCell<Vec<FrameRecord>>>,
}

impl Capture for RecordingCapture {
    fn displays(&self) -> Vec<DisplayInfo> {
        self.inner.displays()
    }
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        self.inner.display_bounds(display)
    }
    fn windows(&self) -> Vec<WindowInfo> {
        self.inner.windows()
    }
    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let f = self.inner.grab(display, plan)?;
        assert_eq!(&f.jpeg[..2], &[0xFF, 0xD8], "a JPEG");
        self.frames.borrow_mut().push((f.owner, f.width, f.height));
        Ok(f)
    }
}

fn secure_fields(nodes: &[AxNode], target: TargetBinding) -> usize {
    let mut count = 0;
    for n in nodes {
        if n.owner == Some(target) && n.role == "field" && n.secure {
            assert!(n.value.is_none(), "password field retained a value");
            assert!(n.children.is_empty(), "password field retained children");
            count += 1;
        }
        count += secure_fields(&n.children, target);
    }
    count
}

fn values(nodes: &[AxNode], out: &mut Vec<String>) {
    for n in nodes {
        out.extend(n.value.clone());
        out.extend(n.title.clone());
        out.extend(n.label.clone());
        out.extend(n.placeholder.clone());
        out.extend(n.id.clone());
        values(&n.children, out);
    }
}

/// A Windows Forms button answers UI Automation only when its click code is
/// over: one that shows a dialog held the client, and the dialog could not be
/// read either. A slow click without a dialog is still waited for, but not for
/// ever: then the answer says that the click was sent, and it is not sent again.
/// A button behind the dialog is still refused, and one that closes its window
/// is an ordinary press. Another app is in front, as in Background mode.
#[test]
fn a_press_that_opens_a_dialog_comes_back_and_the_dialog_can_be_answered() {
    if !enabled() {
        return;
    }
    const FORM: &str = "Add-Type -AssemblyName System.Windows.Forms; \
        $f = New-Object Windows.Forms.Form; $b = New-Object Windows.Forms.Button; $b.Text = 'Export'; \
        $b.Add_Click({ [Console]::Out.WriteLine('asks'); \
            [Console]::Out.WriteLine([Windows.Forms.MessageBox]::Show('Export now?', 'Question')) }); \
        $s = New-Object Windows.Forms.Button; $s.Text = 'Count'; $s.Top = 40; \
        $s.Add_Click({ [Threading.Thread]::Sleep(3000); [Console]::Out.WriteLine('counted') }); \
        $l = New-Object Windows.Forms.Button; $l.Text = 'Long'; $l.Top = 80; \
        $l.Add_Click({ [Threading.Thread]::Sleep(24000); [Console]::Out.WriteLine('long done') }); \
        $c = New-Object Windows.Forms.Button; $c.Text = 'Leave'; $c.Top = 120; \
        $c.Add_Click({ [Console]::Out.WriteLine('leaves'); $f.Close() }); \
        $f.Controls.AddRange(@($b, $s, $l, $c)); $f.Add_Shown({ [Console]::Out.WriteLine('ready') }); \
        [Windows.Forms.Application]::Run($f)";
    win::init().unwrap();
    let mut child = Command::new("powershell")
        .args(["-NoProfile", "-STA", "-Command", FORM])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let out = lines(&mut child);
    let pid = child.id();
    let _form = Proc(child);
    // The first start of PowerShell on a fresh PC takes a while.
    assert_eq!(out.recv_timeout(Duration::from_secs(120)).as_deref(), Ok("ready"));
    let _in_front = fixture();
    let target = TargetBinding {
        pid,
        start_time: win::probe::start_time(pid).unwrap(),
    };
    let mut b = win::backends(Some(target), true).unwrap();
    let screen = b.capture.display_bounds(1).unwrap();
    let size = [screen[2] as u32, screen[3] as u32];
    let find = |b: &mut Backends, name: &str| {
        let start = Instant::now();
        loop {
            let tree = b.ax.tree(target, screen, size).unwrap();
            let (table, _) = privacy::element_table(&tree, target, size);
            if let Some(e) = table.iter().find(|e| e.title.as_deref() == Some(name)) {
                break e.clone();
            }
            assert!(start.elapsed() < Duration::from_secs(10), "no {name} in {table:?}");
            std::thread::sleep(Duration::from_millis(100));
        }
    };
    let count = find(&mut b, "Count");
    assert_eq!(b.ax.act(target, &count, &AxAction::Press), Ok("ax-press"));
    let soon = Duration::from_millis(500);
    assert_eq!(
        out.recv_timeout(soon).as_deref(),
        Ok("counted"),
        "the press waited for it"
    );
    let start = Instant::now();
    let export = find(&mut b, "Export");
    assert_eq!(b.ax.act(target, &export, &AxAction::Press), Ok("ax-press"));
    assert_eq!(out.recv_timeout(Duration::from_secs(10)).as_deref(), Ok("asks"));
    let ok = find(&mut b, "OK");
    let count = find(&mut b, "Count");
    b.ax.act(target, &count, &AxAction::Press)
        .expect_err("behind the dialog");
    assert_eq!(b.ax.act(target, &ok, &AxAction::Press), Ok("ax-press"));
    assert!(start.elapsed() < Duration::from_secs(10), "{:?}", start.elapsed());
    assert_eq!(out.recv_timeout(Duration::from_secs(10)).as_deref(), Ok("OK"));
    assert!(out.recv_timeout(Duration::from_secs(4)).is_err(), "each pressed once");
    let long = find(&mut b, "Long");
    let start = Instant::now();
    let unknown = b.ax.act(target, &long, &AxAction::Press).unwrap_err();
    let took = start.elapsed();
    assert!(unknown.starts_with("click sent, effect unknown"), "{unknown}");
    assert!((20..23).contains(&took.as_secs()), "{took:?}");
    assert_eq!(out.recv_timeout(Duration::from_secs(10)).as_deref(), Ok("long done"));
    // A second click on "Long" would be handled, and heard, before this one.
    let leave = find(&mut b, "Leave");
    assert_eq!(b.ax.act(target, &leave, &AxAction::Press), Ok("ax-press"));
    assert_eq!(out.recv_timeout(Duration::from_secs(60)).as_deref(), Ok("leaves"));
}

#[test]
fn private_background_session_types_and_presses_through_ui_automation() {
    if !enabled() {
        return;
    }
    let script = repo().join(".scratch").join("windows-e2e-script.txt");
    std::fs::create_dir_all(script.parent().unwrap()).unwrap();
    std::fs::write(&script, "done \"nothing yet\"\n").unwrap();
    let (_brain, url) = brain(&script);
    win::init().unwrap();
    let fx = fixture();

    let deadline = Instant::now() + Duration::from_secs(10);
    let target = loop {
        match win::find_target("freefall-fixture") {
            Ok(t) => break t,
            Err(e) if Instant::now() > deadline => panic!("{e}"),
            Err(_) => std::thread::sleep(Duration::from_millis(100)),
        }
    };
    assert_eq!(target.pid, fx.pid);

    // A Background session: focus-stealing UIA actions are refused (#747);
    // typing (SetValue) and pressing (Invoke) still run.
    let mut b = win::backends(Some(target), true).unwrap();
    let trees = Rc::new(RefCell::new(Vec::new()));
    let reads = Rc::new(RefCell::new(Vec::new()));
    let frames = Rc::new(RefCell::new(Vec::new()));
    b.ax = Box::new(RecordingAx {
        inner: b.ax,
        trees: trees.clone(),
        reads: reads.clone(),
    });
    b.capture = Box::new(RecordingCapture {
        inner: b.capture,
        frames: frames.clone(),
    });

    let mut cfg = ClientConfig::new(CLIENT_NAME);
    cfg.mode = Mode::Background;
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: target,
        name: "freefall-fixture".into(),
    };
    assert_eq!(cfg.platform.as_deref(), Some("windows"));
    let t = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
    let mut c = Client::new(cfg, t, b);
    c.start(Duration::from_secs(10)).unwrap();
    assert!(c.capture_once().unwrap(), "first Private-mode frame: {:?}", c.log);

    // Number the elements exactly as the client did, then script the planner.
    let (owner, w, h) = *frames.borrow().last().unwrap();
    assert_eq!(owner, Some(target), "Private-mode frames come from the target only");
    let tree = trees.borrow().last().unwrap().clone();
    // A missing password control would also leave just one field in the table.
    assert_eq!(
        secure_fields(&tree, target),
        1,
        "expected the fixture's password field before filtering"
    );
    let (table, _) = privacy::element_table(&tree, target, [w, h]);
    let field = table
        .iter()
        .find(|e| e.role == "field")
        .expect("no editable field in the fixture table");
    let button = table
        .iter()
        .find(|e| e.title.as_deref() == Some("Press me"))
        .expect("no button in the fixture table");
    assert_eq!(
        table.iter().filter(|e| e.role == "field").count(),
        1,
        "the password field is never listed"
    );
    std::fs::write(
        &script,
        format!(
            "type #{} \"hello from freefall\"\npress #{}\ndone \"typed and pressed\"\n",
            field.n.unwrap(),
            button.n.unwrap()
        ),
    )
    .unwrap();

    c.send_text("fill in the name and press the button").unwrap();
    let deadline = Instant::now() + Duration::from_secs(40);
    let mut last = Instant::now();
    loop {
        assert!(
            Instant::now() < deadline,
            "task did not finish: {:?} {:?}",
            c.results,
            c.log
        );
        if let Some(BrainEvent::TaskUpdated(t)) = c.pump(Duration::from_millis(100)).unwrap()
            && t.state == "done"
        {
            break;
        }
        if last.elapsed() > Duration::from_millis(500) {
            c.capture_once().unwrap();
            last = Instant::now();
        }
    }
    let via: Vec<String> = c
        .results
        .iter()
        .map(|r| r.observed.as_ref().map(|o| o["via"].to_string()).unwrap_or_default())
        .collect();
    assert!(c.results.iter().all(|r| r.ok), "{:?}", c.results);
    assert!(via.iter().any(|v| v.contains("ax-value")), "{via:?}");
    assert!(via.iter().any(|v| v.contains("ax-press")), "{via:?}");
    let pressed = fx
        .out
        .recv_timeout(Duration::from_secs(5))
        .expect("the fixture saw no press");
    assert_eq!(pressed, "pressed name=hello from freefall");

    // Privacy: the secret never left the client, nothing else was read.
    let mut seen = Vec::new();
    for t in trees.borrow().iter() {
        values(t, &mut seen);
    }
    assert!(
        !seen.iter().any(|v| v.contains(SECRET)),
        "the fixture password appeared in the accessibility tree"
    );
    assert!(reads.borrow().iter().all(|r| *r == target));
    assert!(frames.borrow().iter().all(|(o, _, _)| *o == Some(target)));
}

/// A form with a drop-down list and an "Open" button, and Windows' own file
/// dialogs: only the button that opens the file is called "Open".
#[test]
fn only_the_open_button_is_called_open() {
    if !enabled() {
        return;
    }
    const FORM: &str = "Add-Type -AssemblyName System.Windows.Forms; [Windows.Forms.Application]::EnableVisualStyles(); \
        $f = New-Object Windows.Forms.Form; \
        $c = New-Object Windows.Forms.ComboBox; $c.AccessibleName = 'Size'; $f.Controls.Add($c); \
        $b = New-Object Windows.Forms.Button; $b.Text = 'Open'; $b.Top = 60; $f.Controls.Add($b); \
        $f.Add_Shown({ [Console]::Out.WriteLine('ready'); if ('DIALOG') { \
            $d = New-Object Windows.Forms.DIALOG; $d.Filter = 'Text|*.txt'; [void]$d.ShowDialog($f) } }); \
        [Windows.Forms.Application]::Run($f)";
    win::init().unwrap();
    for (dialog, opens) in [("", 0), ("OpenFileDialog", 1), ("SaveFileDialog", 0)] {
        let mut child = Command::new("powershell")
            .args(["-NoProfile", "-STA", "-Command", &FORM.replace("DIALOG", dialog)])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let out = lines(&mut child);
        let pid = child.id();
        let _form = Proc(child);
        while out.recv_timeout(Duration::from_secs(120)).expect("the form is open") != "ready" {}
        let target = TargetBinding {
            pid,
            start_time: win::probe::start_time(pid).unwrap(),
        };
        let mut b = win::backends(Some(target), true).unwrap();
        let screen = b.capture.display_bounds(1).unwrap();
        let size = [screen[2] as u32, screen[3] as u32];
        let end = Instant::now() + Duration::from_secs(20);
        loop {
            let tree = b.ax.tree(target, screen, size).unwrap();
            let (table, _) = privacy::element_table(&tree, target, size);
            let title = |e: &AxElement| e.title.clone().unwrap_or_default();
            // A dialog can be listed twice, under its form and by itself: count places.
            let places = |wanted: &dyn Fn(&AxElement) -> bool| {
                let at: std::collections::BTreeSet<_> =
                    table.iter().filter(|e| wanted(e)).map(|e| (e.x, e.y)).collect();
                at.len()
            };
            let open = places(&|e| e.role == "button" && title(e) == "Open");
            let arrows = places(&|e| title(e).ends_with(": list"));
            let wanted = if dialog.is_empty() { (1, 1) } else { (1 + opens, 3) };
            if (open, arrows) == wanted {
                let pressable = |e: &&AxElement| {
                    let t = title(e);
                    t.ends_with(": list") && (dialog.is_empty() || t != "Size: list")
                };
                let list = table.iter().rfind(pressable).unwrap();
                b.ax.act(target, list, &AxAction::Press).unwrap();
                break;
            }
            assert!(Instant::now() < end, "{dialog}: {table:#?}");
            std::thread::sleep(Duration::from_millis(500));
        }
    }
}

/// A text set through UI Automation shows up in a drop-down and in a box with
/// several lines, but their program is not told and goes on with the old one.
#[test]
fn a_program_hears_of_the_text_typed_by_number() {
    if !enabled() {
        return;
    }
    const FORM: &str = "Add-Type -AssemblyName System.Windows.Forms; $f = New-Object Windows.Forms.Form; $y = 0; \
        $heard = { [Console]::Out.WriteLine($this.AccessibleName + ': ' + $this.Text.Replace([string][char]13, '')) }; \
        foreach ($n in 'Drop','Lines','Line','Short','Full','Number') { \
            $c = if ($n -eq 'Drop') { New-Object Windows.Forms.ComboBox } \
                elseif ($n -eq 'Number') { New-Object Windows.Forms.NumericUpDown } \
                else { New-Object Windows.Forms.TextBox }; \
            if ($n -eq 'Lines') { $c.Multiline = $true; $c.Height = 50 }; \
            if ($n -in 'Short','Full') { $c.MaxLength = 4 }; if ($n -eq 'Full') { $c.Text = 'shopping' }; \
            $c.AccessibleName = $n; $c.Top = $y; $y += 60; $c.Add_TextChanged($heard); $f.Controls.Add($c) }; \
        $f.Height = 400; $f.Add_Shown({ [Console]::Out.WriteLine('ready') }); [Windows.Forms.Application]::Run($f)";
    win::init().unwrap();
    let mut child = Command::new("powershell")
        .args(["-NoProfile", "-STA", "-Command", FORM])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let out = lines(&mut child);
    let pid = child.id();
    let _form = Proc(child);
    while out.recv_timeout(Duration::from_secs(120)).expect("the form is open") != "ready" {}
    let target = TargetBinding {
        pid,
        start_time: win::probe::start_time(pid).unwrap(),
    };
    let mut b = win::backends(Some(target), true).unwrap();
    let screen = b.capture.display_bounds(1).unwrap();
    let size = [screen[2] as u32, screen[3] as u32];
    let mut wrong = Vec::new();
    let short = "text sent, effect unknown: the box took only 4 of 8 letters";
    // The program itself put more into "Full" than fits: that text must stay.
    let full = "uia: act: the box did not take the text";
    for (name, text, says, hears) in [
        ("Drop", "two", Ok("ax-value"), Some("Drop: two")),
        ("Lines", "two", Ok("ax-value"), Some("Lines: two")),
        ("Line", "two", Ok("ax-value"), Some("Line: two")),
        ("Short", "shopping", Err(short), Some("Short: shop")),
        ("Full", "x", Err(full), None),
        ("Number", "7", Ok("ax-value"), Some("Number: 7")),
    ] {
        let tree = b.ax.tree(target, screen, size).unwrap();
        let (table, _) = privacy::element_table(&tree, target, size);
        let types = |e: &&AxElement| matches!(e.role.as_str(), "field" | "combobox" | "slider");
        let Some(e) = table.iter().filter(types).find(|e| e.title.as_deref() == Some(name)) else {
            wrong.push(format!("{name} is not listed: {table:?}"));
            continue;
        };
        let said = b.ax.act(target, e, &AxAction::Insert(text.into()));
        let heard = out.recv_timeout(Duration::from_secs(5)).ok();
        if said.as_deref().map_err(String::as_str) != says || heard.as_deref() != hears {
            wrong.push(format!("{name} ({}): said {said:?}, heard {heard:?}", e.role));
        }
    }
    assert!(wrong.is_empty(), "{wrong:#?}");
}

/// "Save this as ..." went over the old file: the dialog showed the new name
/// and saved under the one it had. The box for the name is listed twice, as a
/// drop-down and as a field.
#[test]
fn a_save_dialog_takes_the_name_typed_by_number() {
    if !enabled() {
        return;
    }
    win::init().unwrap();
    for role in ["combobox", "field"] {
        save_as(role);
    }
}

fn save_as(role: &str) {
    const FORM: &str = "Add-Type -AssemblyName System.Windows.Forms; [Windows.Forms.Application]::EnableVisualStyles(); \
        $f = New-Object Windows.Forms.Form; $f.Text = 'Letters'; \
        $t = Join-Path $env:TEMP ('freefall-save-' + $PID); [void][IO.Directory]::CreateDirectory($t); \
        Set-Content (Join-Path $t 'report.txt') 'old'; \
        $f.Add_Shown({ [Console]::Out.WriteLine('ready'); $d = New-Object Windows.Forms.SaveFileDialog; \
        $d.FileName = 'report'; $d.InitialDirectory = $t; $d.Filter = 'Text|*.txt'; $d.OverwritePrompt = $false; \
        $said = $d.ShowDialog($f); [Console]::Out.WriteLine('' + $said + ' ' + [IO.Path]::GetFileName($d.FileName)); \
        $f.Close() }); [Windows.Forms.Application]::Run($f)";
    let mut child = Command::new("powershell")
        .args(["-NoProfile", "-STA", "-Command", FORM])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let out = lines(&mut child);
    let pid = child.id();
    let _form = Proc(child);
    assert_eq!(out.recv_timeout(Duration::from_secs(120)).as_deref(), Ok("ready"));
    let target = TargetBinding {
        pid,
        start_time: win::probe::start_time(pid).unwrap(),
    };
    let mut b = win::backends(Some(target), true).unwrap();
    let screen = b.capture.display_bounds(1).unwrap();
    let size = [screen[2] as u32, screen[3] as u32];
    let mut act = |wanted: &dyn Fn(&AxElement) -> bool, action: AxAction| {
        let end = Instant::now() + Duration::from_secs(20);
        loop {
            let tree = b.ax.tree(target, screen, size).unwrap();
            let (table, _) = privacy::element_table(&tree, target, size);
            if let Some(e) = table.iter().find(|e| wanted(e)) {
                return b.ax.act(target, e, &action);
            }
            assert!(Instant::now() < end, "not listed: {table:?}");
            std::thread::sleep(Duration::from_millis(300));
        }
    };
    let name = |e: &AxElement| e.role == role && e.value.as_deref().is_some_and(|v| v.starts_with("report"));
    assert_eq!(act(&name, AxAction::Insert(" two".into())), Ok("ax-value"));
    std::thread::sleep(Duration::from_millis(500));
    let save = |e: &AxElement| e.role == "button" && e.title.as_deref() == Some("Save");
    // The answer comes when the dialog is closed.
    let pressed = act(&save, AxAction::Press);
    let said = out.recv_timeout(Duration::from_secs(20));
    assert!(
        said.as_deref()
            .is_ok_and(|s| s.starts_with("OK report") && s.contains(" two")),
        "Save, name typed into the {role}: {pressed:?}, {said:?}"
    );
}

#[test]
fn full_screen_capture_sends_the_primary_display() {
    if !enabled() {
        return;
    }
    // Each step is logged first, so a crash in native code names its call.
    eprintln!("capture e2e: backends");
    win::init().unwrap();
    let mut b = win::backends(None, false).unwrap();
    let bounds = b.capture.display_bounds(1).unwrap();
    eprintln!("capture e2e: display 1 is {bounds:?}, grabbing");
    let plan = privacy::plan_capture(&CaptureScope::FullScreen { display: 1 }, bounds, &[]).unwrap();
    let f = b.capture.grab(1, &plan).unwrap();
    eprintln!("capture e2e: frame {}x{}", f.width, f.height);
    assert_eq!(&f.jpeg[..2], &[0xFF, 0xD8]);
    assert_eq!(f.owner, None);
    assert!(f.width as f64 <= bounds[2] && f.width <= 1920 && f.height > 0);
}

#[test]
fn the_control_with_the_keyboard_is_told_from_another() {
    if !enabled() {
        return;
    }
    win::init().unwrap();
    let fx = fixture();
    let target = win::find_target("freefall-fixture").unwrap();
    assert_eq!(target.pid, fx.pid);
    let mut b = win::backends(Some(target), false).unwrap();
    let tree = b.ax.tree(target, [0.0, 0.0, 1000.0, 1000.0], [1000, 1000]).unwrap();
    let (table, _) = privacy::element_table(&tree, target, [1000, 1000]);
    let mut focus = |role: &str| {
        let el = table.iter().find(|e| e.role == role).unwrap();
        b.ax.act(target, el, &AxAction::Focus).unwrap();
        std::thread::sleep(Duration::from_millis(300));
        // SAFETY: a plain query.
        let front = win::probe::pid_of(unsafe { windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow() });
        if front != target.pid {
            assert_eq!(b.ax.focused(target), None, "{role}: another app is in front");
            return None;
        }
        let start = Instant::now();
        let id = b.ax.focused(target);
        eprintln!("{role}: {id:?} in {:?}", start.elapsed());
        assert_eq!(b.ax.focused(target), id, "read twice");
        Some(id.unwrap_or_else(|| panic!("the {role} has the keyboard")))
    };
    if let (Some(field), Some(button), Some(again)) = (focus("field"), focus("button"), focus("field")) {
        assert_ne!(field, button);
        assert_eq!(again, field, "the same control again");
    } else {
        eprintln!("SKIPPED: another app stays in front on this desktop");
    }
    let other = TargetBinding {
        pid: std::process::id(),
        start_time: 1,
    };
    assert_eq!(b.ax.focused(other), None, "the keyboard is not in that app");
}

#[test]
fn a_dialog_its_app_keeps_out_of_captures_is_not_drawn() {
    if !enabled() {
        return;
    }
    for affinity in ["--affinity=1", "--affinity=17"] {
        let (_fx, _, dialog, rect) = with_dialog(&["--dialog", affinity]);
        assert_eq!(win::paint::window(dialog, rect), Ok(None), "{affinity}");
    }
}

#[test]
fn private_mode_shares_an_open_dialog_with_its_window() {
    if !enabled() {
        return;
    }
    let (_fx, target, dialog, [x, y, w, h]) = with_dialog(&["--dialog"]);
    let mut b = win::backends(Some(target), true).unwrap();
    let scope = CaptureScope::Private {
        display: 1,
        binding: target,
        name: "freefall-fixture".into(),
    };
    let bounds = b.capture.display_bounds(1).unwrap();
    let plan = privacy::plan_capture(&scope, bounds, &b.capture.windows()).unwrap();
    assert!(plan.region[0] + plan.region[2] > 700.0, "{:?}", plan.region);
    let f = b.capture.grab(1, &plan).unwrap();
    assert_eq!(f.owner, Some(target));

    let img = win::paint::window(dialog, [x, y, w, h])
        .unwrap()
        .expect("it drew something");
    assert_eq!(
        [img.width as f64, img.height as f64],
        [w, h],
        "exactly its visible bounds"
    );
    let middle = (img.height / 2 * img.width + img.width / 2) as usize * 4;
    assert_eq!(
        img.data[middle..middle + 3],
        [0x32, 0x96, 0xC8],
        "its own pixels, as BGR"
    );
}

/// `client.state` `ax_focus` on a real desktop: the focused element of the
/// fixture is reported by role and name, and nothing is reported for an app
/// that does not have the focus.
#[test]
fn the_focused_element_of_the_target_is_reported_and_no_other_apps() {
    if !enabled() {
        return;
    }
    win::init().unwrap();
    let fx = fixture();
    let target = TargetBinding {
        pid: fx.pid,
        start_time: win::probe::start_time(fx.pid).expect("fixture start time"),
    };
    let mut b = win::backends(Some(target), false).unwrap();
    let bounds = b.capture.display_bounds(1).unwrap();
    let frame = [bounds[2] as u32, bounds[3] as u32];
    // Focus the fixture's text field through UI Automation, then read it back.
    let deadline = Instant::now() + Duration::from_secs(10);
    let field = loop {
        let tree = b.ax.tree(target, bounds, frame).unwrap();
        let (table, _) = privacy::element_table(&tree, target, frame);
        if let Some(f) = table.into_iter().find(|e| e.role == "field") {
            break f;
        }
        assert!(Instant::now() < deadline, "the fixture's text field never showed");
        std::thread::sleep(Duration::from_millis(100));
    };
    b.ax.act(target, &field, &AxAction::Focus).unwrap();
    let focus = loop {
        if let Some(f) = b.ax.focus(target).filter(|f| f.role == "field") {
            break f;
        }
        assert!(
            Instant::now() < deadline,
            "focus never reached the field: {:?}",
            b.ax.focus(target)
        );
        std::thread::sleep(Duration::from_millis(100));
    };
    eprintln!("focus e2e: {focus:?}");
    assert_eq!(Some(focus.title.clone()), field.title.or(field.label));
    assert_eq!(focus.context, "");
    assert!(!focus.title.contains(SECRET) && !focus.context.contains(SECRET));
    // The pointer and the app in front, as `client.state` sends them.
    assert!(b.input.pointer().is_some());
    assert_eq!(b.probe.frontmost(), Some(target));
    // This test process has no focus: nothing is read for it.
    let me = std::process::id();
    let this = TargetBinding {
        pid: me,
        start_time: win::probe::start_time(me).unwrap(),
    };
    assert_eq!(b.ax.focus(this), None);
}

#[test]
fn the_hooks_see_the_users_escape_twice_and_ignore_the_agents() {
    if !enabled() {
        return;
    }
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        INPUT, INPUT_0, INPUT_KEYBOARD, KEYBD_EVENT_FLAGS, KEYBDINPUT, KEYEVENTF_KEYUP, SendInput, VK_ESCAPE,
    };
    let monitor = win::monitor::Monitor::start().unwrap();
    let esc = |extra: usize| {
        let key = |flags| INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VK_ESCAPE,
                    wScan: 0,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: extra,
                },
            },
        };
        let inputs = [key(KEYBD_EVENT_FLAGS(0)), key(KEYEVENTF_KEYUP)];
        // SAFETY: two initialized keyboard records.
        unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) };
        std::thread::sleep(Duration::from_millis(50));
    };
    // The agent's own Esc (tagged) twice: ignored.
    esc(freefall_windows::keys::EXTRA_INFO);
    esc(freefall_windows::keys::EXTRA_INFO);
    std::thread::sleep(Duration::from_millis(200));
    let mut a = InputArbiter::new();
    let decisions: Vec<Decision> = monitor.drain().into_iter().map(|e| a.observe(e, true)).collect();
    assert!(!decisions.is_empty(), "the hooks saw nothing");
    assert!(decisions.iter().all(|d| *d == Decision::Ignore), "{decisions:?}");
    // The same keys untagged (as if the user pressed them): Esc twice stops everything.
    esc(0);
    esc(0);
    std::thread::sleep(Duration::from_millis(200));
    let decisions: Vec<Decision> = monitor.drain().into_iter().map(|e| a.observe(e, true)).collect();
    assert!(decisions.contains(&Decision::KillAll), "{decisions:?}");
}

/// Real switches, radio buttons and tabs say in the element table what they show.
#[test]
fn the_element_table_says_what_is_switched_on() {
    if !enabled() {
        return;
    }
    const FORM: &str = "Add-Type -AssemblyName System.Windows.Forms; \
        $f = New-Object Windows.Forms.Form; $y = 0; \
        foreach ($s in 'Checked','Unchecked','Indeterminate') { \
            $c = New-Object Windows.Forms.CheckBox; $c.Text = $s; $c.ThreeState = $true; $c.CheckState = $s; \
            $c.Top = $y; $y += 25; $f.Controls.Add($c) }; \
        foreach ($s in 'Chosen','Other') { \
            $r = New-Object Windows.Forms.RadioButton; $r.Text = $s; $r.Checked = $s -eq 'Chosen'; \
            $r.Top = $y; $y += 25; $f.Controls.Add($r) }; \
        $p = New-Object Windows.Forms.Button; $p.Text = 'Plain'; $p.Top = $y; $f.Controls.Add($p); \
        $t = New-Object Windows.Forms.TabControl; $t.Top = $y + 30; $t.Height = 60; \
        $t.TabPages.Add('Front'); $t.TabPages.Add('Back'); $f.Controls.Add($t); \
        $f.Height = 330; $f.Add_Shown({ [Console]::Out.WriteLine('ready') }); [Windows.Forms.Application]::Run($f)";
    win::init().unwrap();
    let mut child = Command::new("powershell")
        .args(["-NoProfile", "-STA", "-Command", FORM])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let out = lines(&mut child);
    let pid = child.id();
    let _form = Proc(child);
    while out.recv_timeout(Duration::from_secs(120)).expect("the form is open") != "ready" {}
    let target = TargetBinding {
        pid,
        start_time: win::probe::start_time(pid).unwrap(),
    };
    let mut b = win::backends(Some(target), true).unwrap();
    let screen = b.capture.display_bounds(1).unwrap();
    let size = [screen[2] as u32, screen[3] as u32];
    let tree = b.ax.tree(target, screen, size).unwrap();
    let (table, _) = privacy::element_table(&tree, target, size);
    let shown = |name: &str| {
        let e = table.iter().find(|e| e.title.as_deref() == Some(name));
        e.unwrap_or_else(|| panic!("no {name} in {table:?}")).value.as_deref()
    };
    assert_eq!(shown("Checked"), Some("[✓]"));
    assert_eq!(shown("Unchecked"), Some("[ ]"));
    assert_eq!(shown("Indeterminate"), Some("[-]"));
    assert_eq!((shown("Chosen"), shown("Other")), (Some("[✓]"), Some("[ ]")));
    assert_eq!((shown("Front"), shown("Back")), (Some("[✓]"), None));
    assert_eq!(shown("Plain"), None);
}

/// The person types in one window of an app while a Background task works in
/// another window of it, or in another app altogether.
#[test]
fn background_keys_stay_in_the_window_the_task_works_in() {
    if !enabled() {
        return;
    }
    use freefall_client_core::lines::Button;
    use freefall_client_core::plan::PlannedEvent;
    use windows::Win32::Foundation::{HWND, LPARAM, WPARAM};
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        INPUT, INPUT_0, INPUT_MOUSE, MOUSE_EVENT_FLAGS, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEINPUT, SendInput,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        FindWindowW, GetDlgItem, GetForegroundWindow, SendMessageW, SetCursorPos, WM_GETTEXT,
    };
    use windows::core::{PCWSTR, w};

    win::init().unwrap();
    let fx = fixture_with(&["--second"]);
    std::thread::sleep(Duration::from_millis(500));
    let target = win::find_target("freefall-fixture").unwrap();
    assert_eq!(target.pid, fx.pid);
    // SAFETY: looks up the fixture's windows and their Name fields.
    let window = |title: PCWSTR| unsafe { FindWindowW(w!("FreefallFixture"), title) }.unwrap();
    let name = |h: HWND| unsafe { GetDlgItem(Some(h), 1) }.unwrap();
    let (task, mine) = (window(w!("Freefall Fixture")), window(w!("Freefall Fixture 2")));
    let text = |h: HWND| {
        std::thread::sleep(Duration::from_millis(300));
        let mut b = [0u16; 256];
        // SAFETY: the buffer outlives the call and its length is passed.
        let n = unsafe {
            SendMessageW(
                name(h),
                WM_GETTEXT,
                Some(WPARAM(256)),
                Some(LPARAM(b.as_mut_ptr() as isize)),
            )
        };
        String::from_utf16_lossy(&b[..n.0 as usize])
    };
    // The person's own click, not Freefall's.
    let person_clicks = |x: i32, y: i32| {
        let mouse = |flags: MOUSE_EVENT_FLAGS| INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dwFlags: flags,
                    ..Default::default()
                },
            },
        };
        // SAFETY: two initialized mouse records on the runner's desktop.
        unsafe {
            SetCursorPos(x, y).unwrap();
            SendInput(
                &[mouse(MOUSEEVENTF_LEFTDOWN), mouse(MOUSEEVENTF_LEFTUP)],
                size_of::<INPUT>() as i32,
            );
        }
        std::thread::sleep(Duration::from_millis(500));
    };
    let types = |t: &str| [PlannedEvent::Unicode { text: t.into() }];
    let enter = [
        PlannedEvent::KeyDown { key: "return".into() },
        PlannedEvent::KeyUp { key: "return".into() },
    ];
    // The Name fields are at 100,12 in windows at 120,120 and 600,120.
    let (task_at, mine_at) = ((300.0, 145.0), (780, 145));

    person_clicks(mine_at.0, mine_at.1);
    assert_eq!(
        unsafe { GetForegroundWindow() },
        mine,
        "the person's window is in front"
    );
    let mut b = win::backends(Some(target), true).unwrap();
    let post = |b: &mut freefall_client_core::backend::Backends, e: &[PlannedEvent]| {
        b.input.post(e, Mode::Background, Some(target))
    };

    // One window works as before: the task is in the window that was in front.
    post(&mut b, &types("a")).unwrap();
    assert_eq!((text(task), text(mine)), (String::new(), "a".into()));

    // A numbered line acted in the first one, then the person goes on typing.
    let click = [
        PlannedEvent::MouseMove {
            x: task_at.0,
            y: task_at.1,
        },
        PlannedEvent::MouseDown { button: Button::Left },
        PlannedEvent::MouseUp { button: Button::Left },
    ];
    for by_click in [false, true] {
        if by_click {
            post(&mut b, &click).unwrap();
        } else {
            b.input.acted_in(task.0 as i64, task_at);
        }
        person_clicks(mine_at.0, mine_at.1);
        let b_text = types("b");
        for line in [&b_text[..], &enter] {
            assert_eq!(post(&mut b, line).unwrap_err(), "other_window", "by click: {by_click}");
        }
        assert_eq!((text(task), text(mine)), (String::new(), "a".into()));
    }

    // Another app in front: the keys still reach the field typed in last.
    let other = fixture();
    person_clicks(300, 145);
    let front = unsafe { GetForegroundWindow() };
    assert!(front != task && front != mine, "another app is in front");
    post(&mut b, &types("c")).unwrap();
    post(&mut b, &enter).unwrap();
    assert_eq!((text(task), text(mine)), ("c".into(), "a".into()));
    let got = fx.out.recv_timeout(Duration::from_secs(5)).expect("no Return arrived");
    assert_eq!(got, "return in 1 of Freefall Fixture");
    assert_eq!(unsafe { GetForegroundWindow() }, front, "it stays in front");
    assert!(other.out.try_recv().is_err());
}

/// A window that opens because of what the task did gets the next keys, with
/// another app in front and the person's own window of the same program open.
/// One that opens without taking the keyboard does not.
#[test]
fn background_keys_reach_a_window_the_task_opened() {
    if !enabled() {
        return;
    }
    use freefall_client_core::plan::PlannedEvent;
    win::init().unwrap();
    let script = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("opens_windows.ps1");
    let mut child = Command::new("powershell.exe")
        .args(["-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File"])
        .arg(script)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .creation_flags(CREATE_NO_WINDOW.0)
        .spawn()
        .expect("start Windows PowerShell");
    let out = lines(&mut child);
    let app = Proc(child);
    let ready = out
        .recv_timeout(Duration::from_secs(60))
        .expect("the window did not open");
    assert_eq!(ready, format!("ready pid={}", app.0.id()));
    std::thread::sleep(Duration::from_millis(500));
    let _front = fixture();
    std::thread::sleep(Duration::from_millis(500));
    let target = win::find_target("powershell").unwrap();
    assert_eq!(target.pid, app.0.id());
    let mut b = win::backends(Some(target), true).unwrap();
    let key = |k: &str| {
        vec![
            PlannedEvent::KeyDown { key: k.into() },
            PlannedEvent::KeyUp { key: k.into() },
        ]
    };
    let shown = || -> Vec<isize> {
        let windows = win::probe::windows().into_iter();
        let ours = windows.filter(|(_, w)| w.owner == target && w.on_screen);
        ours.map(|(h, _)| h).collect()
    };
    let text = || vec![PlannedEvent::Unicode { text: "x".into() }];
    for (button, line, got) in [
        ("Quiet", text(), "Task x"),
        ("Box", key("return"), "Box OK"),
        ("Save", key("escape"), "Save Cancel"),
        ("New", text(), "New x"),
    ] {
        let tree = b.ax.tree(target, [600.0, 100.0, 400.0, 260.0], [400, 260]).unwrap();
        let (table, _) = privacy::element_table(&tree, target, [400, 260]);
        let element = table
            .iter()
            .find(|e| e.role == "button" && e.title.as_deref() == Some(button))
            .unwrap_or_else(|| panic!("no {button} in {table:?}"));
        let at = |x: i64, w: i64| (x + w / 2) as f64;
        let (x, y) = (600.0 + at(element.x, element.w), 100.0 + at(element.y, element.h));
        let before = shown();
        b.input.before_action(target);
        b.ax.act(target, element, &AxAction::Press).unwrap();
        b.input.acted_in(element.window.expect("its window"), (x, y));
        // The first Save As of a program can take many seconds.
        let deadline = Instant::now() + Duration::from_secs(30);
        while shown().iter().all(|h| before.contains(h)) {
            assert!(Instant::now() < deadline, "{button} opened nothing");
            std::thread::sleep(Duration::from_millis(100));
        }
        std::thread::sleep(Duration::from_secs(2));
        b.input.post(&line, Mode::Background, Some(target)).expect(button);
        assert_eq!(
            out.recv_timeout(Duration::from_secs(15)).as_deref(),
            Ok(got),
            "{button}"
        );
    }
}

/// Drive mode is not reachable from the binary yet (runner.rs refuses it);
/// this drives the real input backend directly on the runner's desktop.
#[test]
fn drive_holds_are_tracked_released_and_kept_on_the_target() {
    if !enabled() {
        return;
    }
    use freefall_client_core::plan::PlannedEvent;
    use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
    win::init().unwrap();
    let fx = fixture();
    let deadline = Instant::now() + Duration::from_secs(10);
    let target = loop {
        match win::find_target("freefall-fixture") {
            Ok(t) => break t,
            Err(e) if Instant::now() > deadline => panic!("{e}"),
            Err(_) => std::thread::sleep(Duration::from_millis(100)),
        }
    };
    assert_eq!(target.pid, fx.pid);
    let mut b = win::backends(Some(target), false).unwrap();
    // SAFETY: reads key state only.
    let lshift_down = || unsafe { GetAsyncKeyState(0xA0) } < 0;

    // Full screen drive: hold shift, then a second post is not blocked by
    // the agent's own shift (the modifier guard leaves it out).
    let hold = [PlannedEvent::KeyDown { key: "shift".into() }];
    assert_eq!(b.input.post(&hold, Mode::Drive, None).unwrap(), "hid-events");
    assert!(lshift_down());
    assert_eq!(b.input.held(), ["shift"]);
    assert!(
        b.input
            .post(&[PlannedEvent::Sleep { ms: 1 }], Mode::Drive, None)
            .is_ok(),
        "own hold is not the user's"
    );
    // Esc twice, takeover and exit all go through release_all.
    assert_eq!(b.input.release_all().unwrap(), ["shift"]);
    assert!(!lshift_down(), "shift is up again");
    assert!(b.input.held().is_empty());

    // Private mode drive: a point far outside the fixture's window is refused
    // before anything is sent (the fixture sits at 120,120, 440x200).
    let away = [
        PlannedEvent::MouseMove { x: 5.0, y: 5.0 },
        PlannedEvent::MouseDown {
            button: freefall_client_core::lines::Button::Left,
        },
    ];
    assert!(
        b.input
            .post(&away, Mode::Drive, Some(target))
            .unwrap_err()
            .contains("off_target_window")
    );
    assert!(b.input.held().is_empty(), "nothing went down");
}
