//! Freefall client for Linux.
//!
//! The session, protocol, safety and privacy rules come from
//! `freefall-client-core`. This crate adds the Linux backends:
//!
//! - X11 ([`x11`]): full screen from the root window (the default); Private
//!   mode pastes only the bound process's own window pixmaps (Composite,
//!   `_NET_WM_PID` plus the /proc start time) onto a black frame, and fails
//!   closed: a window shows only after the Damage extension reports the app
//!   drew into it. Drive-mode input with XTest. Esc twice from XInput2 raw events.
//! - Wayland ([`portal_dbus`]): the ScreenCast portal (monitor source for full
//!   screen, window source for Private mode) with frames from PipeWire
//!   (`pipewire` feature); drive-mode input through the RemoteDesktop portal;
//!   the GlobalShortcuts portal binds a stop shortcut that stops everything.
//! - Accessibility on both ([`atspi`], [`ax`], [`atspi_dbus`]): AT-SPI over
//!   D-Bus, only the target's own connections (pid plus start time), checked
//!   again for every bus name met while walking. Background mode acts through
//!   Action, EditableText and Component.GrabFocus, never the pointer. Password
//!   text is never read. Full-screen sessions do not touch AT-SPI at all.
//!
//! `platform: "linux"` in session.create comes from the client name (core
//! `platform_of`). User input reaches the session through the core runner's
//! `RunHooks.user_events`; acting modes are refused without a working stop
//! monitor.
//!
//! Everything OS-specific is behind `cfg(target_os = "linux")`; the rules
//! (pixels, ownership, paint tracking, the AT-SPI walk, key maps, event
//! mapping, portal parsing) are pure and tested on any OS.

pub mod atspi;
pub mod ax;
pub mod confirm;
pub mod display;
pub mod input;
pub mod keysyms;
pub mod monitor;
pub mod pixels;
pub mod portal;
pub mod proc;
pub mod target;
pub mod windows;

#[cfg(any(target_os = "linux", test))]
mod window;

#[cfg(target_os = "linux")]
pub mod atspi_dbus;
#[cfg(target_os = "linux")]
pub mod grants;
#[cfg(target_os = "linux")]
pub mod portal_dbus;
#[cfg(all(target_os = "linux", feature = "pipewire"))]
pub mod pw;
#[cfg(target_os = "linux")]
pub mod x11;

use freefall_client_core::backend::Backends;
use freefall_client_core::consent::Gate;
use freefall_client_core::fakes;
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;
use freefall_client_core::runner::{self, Args, FAKE_TARGET, RunHooks};
use freefall_client_core::safety::{UserEvent, UserEventKind};
use freefall_client_core::session::{Confirmer, UserMonitor};

use crate::monitor::ChannelMonitor;

pub const CLIENT_NAME: &str = concat!(
    "freefall-linux/",
    env!("CARGO_PKG_VERSION_MAJOR"),
    ".",
    env!("CARGO_PKG_VERSION_MINOR")
);

/// Shown after consent, before the first frame is sent.
pub fn disclosure(a: &Args, server: crate::display::DisplayServer, monitored: bool) -> String {
    let wayland = server == crate::display::DisplayServer::Wayland;
    let what = match (&a.private, wayland) {
        (Some(name), true) => {
            format!("the window you picked (Private mode, the app cannot be verified as {name})")
        }
        (Some(name), false) => format!("only the windows of {name} (Private mode)"),
        (None, true) => "the display you picked".into(),
        (None, false) => "your full screen (display 1)".into(),
    };
    let stop = if !monitored {
        "No stop shortcut is available. Press Ctrl+C in this terminal to exit."
    } else if wayland {
        "Use the stop shortcut you confirmed to stop everything."
    } else {
        "Press Esc twice to stop everything."
    };
    format!(
        "Freefall is sharing {what} with the brain at {} until this run ends. {stop}",
        a.brain
    )
}

/// The real backends for one run, with the app instance `--private` resolved
/// to and the user-input monitor (None when none could start).
pub struct Real {
    pub server: crate::display::DisplayServer,
    pub backends: Backends,
    pub target: Option<TargetBinding>,
    pub monitor: Option<ChannelMonitor>,
    /// Why no monitor started; folded into the "needs a way to stop" refusal
    /// so a portal error (for example "An app id is required") is visible.
    pub monitor_error: Option<String>,
}

/// Acting modes need a way for the user to stop the agent.
pub fn require_monitor(mode: Mode, monitor: Option<ChannelMonitor>) -> Result<ChannelMonitor, String> {
    match monitor {
        Some(m) => Ok(m),
        None if mode.posts_nothing() => Ok(ChannelMonitor::idle()),
        None => Err(format!(
            "{} mode needs a way to stop the agent (Esc twice on X11, a bound stop shortcut on Wayland), and none is available",
            mode.as_str()
        )),
    }
}

/// The refusal with why the stop monitor did not start (public #906): the
/// portal's own words, such as "An app id is required", instead of only
/// "none is available".
pub fn with_cause(why: String, cause: Option<String>) -> String {
    match cause {
        Some(c) => format!("{why}: {c}"),
        None => why,
    }
}

/// The Linux client's own flag, after the shared ones in `--help`.
pub const MAX_WIDTH_USAGE: &str = "       [--max-width N]  scale screenshots down to at most N px wide (default 1920; \
     1280 helps a slow model on this computer, public #1225)";

pub const STAY_USAGE: &str = "       [--stay [SECONDS]]  stay connected for MCP clients until stopped (optional time limit)\n       \
     [--mode drive]  real mouse and keyboard; asks for a typed yes on every run";
pub const WINDOW_USAGE: &str =
    "       [--window-title TITLE]  use only the named window's accessibility tree (requires --private APP)";

/// Smallest and largest `--max-width`.
pub const MAX_WIDTH_RANGE: std::ops::RangeInclusive<u32> = 320..=7680;

/// Take `--max-width N` out of the arguments (the shared parser does not know
/// it): the rest, and the width when given.
pub fn take_max_width(args: Vec<String>) -> Result<(Vec<String>, Option<u32>), String> {
    let mut rest = Vec::with_capacity(args.len());
    let mut width = None;
    let mut it = args.into_iter();
    while let Some(arg) = it.next() {
        if arg != "--max-width" {
            rest.push(arg);
            continue;
        }
        let value = it.next().ok_or("--max-width needs a value")?;
        let w: u32 = value
            .parse()
            .ok()
            .filter(|w| MAX_WIDTH_RANGE.contains(w))
            .ok_or_else(|| {
                format!(
                    "--max-width must be a number from {} to {}",
                    MAX_WIDTH_RANGE.start(),
                    MAX_WIDTH_RANGE.end()
                )
            })?;
        width = Some(w);
    }
    Ok((rest, width))
}

#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct LinuxFlags {
    pub remember_drive: bool,
    pub forget_grants: bool,
}

pub const LINUX_USAGE: &str = "       [--remember-drive]  keep a Drive mode portal grant between runs (off by default); \
       --forget-grants      delete all kept portal grants and exit";

pub fn split_linux_flags(args: &[String]) -> (LinuxFlags, Vec<String>) {
    const TAKES_VALUE: [&str; 6] = [
        "--brain",
        "--text",
        "--mode",
        "--private",
        "--seconds",
        "--window-title",
    ];
    let mut flags = LinuxFlags::default();
    let mut rest = Vec::new();
    let mut it = args.iter();
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "--remember-drive" => flags.remember_drive = true,
            "--forget-grants" => flags.forget_grants = true,
            flag => {
                rest.push(arg.clone());
                if TAKES_VALUE.contains(&flag)
                    && let Some(value) = it.next()
                {
                    rest.push(value.clone());
                }
            }
        }
    }
    (flags, rest)
}

fn take_window_title(args: Vec<String>) -> Result<(Vec<String>, Option<String>), String> {
    let mut rest = Vec::with_capacity(args.len());
    let mut title = None;
    let mut it = args.into_iter();
    while let Some(arg) = it.next() {
        if arg == "--window-title" {
            if title.is_some() {
                return Err("--window-title may only be given once".into());
            }
            title = Some(
                it.next()
                    .filter(|value| !value.trim().is_empty())
                    .ok_or("--window-title needs a title")?,
            );
            continue;
        }
        let has_value = matches!(
            arg.as_str(),
            "--brain" | "--text" | "--mode" | "--private" | "--seconds"
        );
        rest.push(arg);
        if has_value {
            rest.extend(it.next());
        }
    }
    Ok((rest, title))
}

pub fn forget_grants() -> Result<String, String> {
    #[cfg(target_os = "linux")]
    {
        let gone = grants::forget_all()?;
        let paths: Vec<String> = gone.iter().map(|p| p.display().to_string()).collect();
        Ok(format!(
            "forgot the kept portal grants ({}); the next run shows the portal dialog",
            paths.join(", ")
        ))
    }
    #[cfg(not(target_os = "linux"))]
    {
        Err("portal grants are kept on Linux only".into())
    }
}

/// Run against the brain with the real Linux backends.
pub fn run_real(
    a: &Args,
    flags: &LinuxFlags,
    window_title: Option<&str>,
    mut output: impl FnMut(String),
) -> Result<(), String> {
    validate_window_title(a, window_title)?;
    let real = match window_title {
        Some(title) => window_backends(
            a.mode,
            a.private.as_deref().ok_or("--window-title needs --private APP")?,
            title,
        )?,
        None => real_backends(a.mode, a.private.as_deref(), flags.remember_drive)?,
    };
    let sharing = match window_title {
        Some(title) => {
            let stop = if real.monitor.is_none() {
                "No stop shortcut is available. Press Ctrl+C in this terminal to exit."
            } else if real.server == crate::display::DisplayServer::Wayland {
                "Use the stop shortcut you confirmed to stop everything."
            } else {
                "Press Esc twice to stop everything."
            };
            format!(
                "Freefall is sharing accessibility data from {title:?} with the brain at {} until this run ends. {stop}",
                a.brain
            )
        }
        None => disclosure(a, real.server, real.monitor.is_some()),
    };
    let monitor = require_monitor(a.mode, real.monitor).map_err(|why| with_cause(why, real.monitor_error))?;
    let consent = Gate::terminal(a.yes).sharing(sharing);
    let consent = if window_title.is_some() {
        consent.window_accessibility()
    } else {
        consent
    };
    let confirmation_target = match window_title {
        Some(title) => Some((
            real.target
                .ok_or("selected accessibility window has no bound process")?
                .pid,
            title,
        )),
        None => None,
    };
    let hooks = RunHooks {
        // Unused without --private (full screen binds nothing).
        target: real.target.unwrap_or(FAKE_TARGET),
        user_events: if a.stay.is_some() {
            stop_on_ctrl_c(user_monitor(monitor))
        } else {
            user_monitor(monitor)
        },
        // What is shared, printed once the user said yes.
        consent: Some(consent),
        is_instant: None,
        owner_token: None,
        confirmer: if a.stay.is_some() {
            confirmer(&mut output, confirmation_target)
        } else {
            None
        },
    };
    runner::run_with_output(CLIENT_NAME, a, real.backends, hooks, output)
}

fn validate_window_title(a: &Args, title: Option<&str>) -> Result<(), String> {
    if title.is_none() {
        return Ok(());
    }
    if a.private.is_none() {
        return Err("--window-title needs --private APP".into());
    }
    if a.mode == Mode::Guide {
        return Err("guide mode needs a screen frame; use dry-run or background with --window-title".into());
    }
    if a.mode == Mode::Drive {
        return Err("--window-title supports dry-run and background modes only".into());
    }
    if a.fake {
        return Err("--window-title cannot be used with --fake".into());
    }
    Ok(())
}

/// Asks with notifications only where the window a yes is for can be told
/// apart and brought back. On Wayland, confirmation stays denied.
#[cfg(target_os = "linux")]
fn confirmer(output: &mut dyn FnMut(String), target: Option<(u32, &str)>) -> Option<Box<dyn Confirmer>> {
    if display::detect(&|name| std::env::var(name).ok()) != display::DisplayServer::X11 {
        output("note: on Wayland, everything the safety gate would ask about is refused".into());
        return None;
    }
    if notifications_off() {
        output(format!("warning: {NOTIFICATIONS_OFF}"));
    }
    match x11::X11::connect() {
        Ok(x) => Some(Box::new(match target {
            Some((pid, title)) => confirm::Notifications::for_target(Box::new(x), pid, title),
            None => confirm::Notifications::new(Box::new(x)),
        })),
        Err(why) => {
            output(format!("note: cannot ask you anything, so the answer is no: {why}"));
            None
        }
    }
}

#[cfg(not(target_os = "linux"))]
fn confirmer(_: &mut dyn FnMut(String), _: Option<(u32, &str)>) -> Option<Box<dyn Confirmer>> {
    None
}

pub const NOTIFICATIONS_OFF: &str = "desktop notifications are turned off, so you will not see Freefall's \
     Allow and Deny questions, and each one counts as no after its timeout. Turn them on in System Settings > \
     Notifications";

#[cfg(target_os = "linux")]
fn notifications_off() -> bool {
    let desktop = std::env::var("XDG_CURRENT_DESKTOP")
        .unwrap_or_default()
        .to_ascii_lowercase();
    let Some((schema, key)) = notification_setting(&desktop) else {
        return false;
    };
    std::process::Command::new("gsettings")
        .args(["get", schema, key])
        .output()
        .is_ok_and(|o| String::from_utf8_lossy(&o.stdout).trim() == "false")
}

#[cfg(any(target_os = "linux", test))]
fn notification_setting(desktop: &str) -> Option<(&'static str, &'static str)> {
    let desktop = desktop.to_ascii_lowercase();
    if desktop.contains("cinnamon") {
        Some(("org.cinnamon.desktop.notifications", "display-notifications"))
    } else if desktop.contains("gnome") {
        Some(("org.gnome.desktop.notifications", "show-banners"))
    } else {
        None
    }
}

/// The core's `UserMonitor`: the session polls it between brain messages and
/// before every command.
pub fn user_monitor(mut monitor: ChannelMonitor) -> UserMonitor {
    Box::new(move || monitor.drain())
}

/// `inner`, with Ctrl+C read as Esc twice so the session releases its holds.
pub fn stop_on_ctrl_c(mut inner: UserMonitor) -> UserMonitor {
    let mut armed = false;
    Box::new(move || {
        if !armed {
            ctrl_c::arm();
            armed = true;
        }
        let mut events = inner();
        if ctrl_c::take() {
            events.extend(escape_twice());
        }
        events
    })
}

fn escape_twice() -> [UserEvent; 2] {
    let esc = UserEvent {
        kind: UserEventKind::KeyDown { escape: true },
        tag: 0,
        t: f64::MAX,
    };
    [esc, esc]
}

mod ctrl_c {
    use std::sync::atomic::{AtomicBool, Ordering};

    static PRESSED: AtomicBool = AtomicBool::new(false);

    pub fn take() -> bool {
        PRESSED.swap(false, Ordering::SeqCst)
    }

    #[cfg(target_os = "linux")]
    pub fn arm() {
        use std::ffi::c_int;
        unsafe extern "C" {
            fn signal(signum: c_int, handler: usize) -> usize;
        }
        const SIGINT: c_int = 2;
        const SIG_DFL: usize = 0;
        extern "C" fn pressed(_: c_int) {
            PRESSED.store(true, Ordering::SeqCst);
            unsafe { signal(SIGINT, SIG_DFL) };
        }
        unsafe { signal(SIGINT, pressed as extern "C" fn(c_int) as usize) };
    }

    #[cfg(not(target_os = "linux"))]
    pub fn arm() {}
}

/// The binary: `--fake` runs the fake backends on any OS; otherwise the real
/// Linux backends (Linux only).
pub fn main() -> i32 {
    let raw_args = match runner::args_from_env() {
        Ok(args) => args,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    if raw_args == ["--version"] {
        println!("freefall-linux {}", env!("CARGO_PKG_VERSION"));
        return 0;
    }
    let (args, max_width) = match take_max_width(raw_args) {
        Ok(split) => split,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    let (flags, args) = split_linux_flags(&args);
    if flags.forget_grants {
        return match forget_grants() {
            Ok(msg) => {
                println!("{msg}");
                0
            }
            Err(e) => {
                eprintln!("{e}");
                1
            }
        };
    }
    let (args, window_title) = match take_window_title(args) {
        Ok(split) => split,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    if let Some(width) = max_width {
        pixels::set_frame_width(width);
    }
    let a = match runner::parse_args_with_drive(&args) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("{e}");
            if e.starts_with("usage:") || e.contains("\nusage:") {
                eprintln!("{MAX_WIDTH_USAGE}\n{STAY_USAGE}\n{LINUX_USAGE}\n{WINDOW_USAGE}");
            }
            return 2;
        }
    };
    if let Err(e) = validate_window_title(&a, window_title.as_deref()) {
        return runner::exit_code(Err(e));
    }
    let print = |line: String| println!("{line}");
    // A run without --text or --stay only checks the connection: it builds no screen
    // backend at all (on Wayland that would open the screen-share dialog and
    // a PipeWire stream), so the fake ones stand in and no frame is sent.
    let result = if a.fake || a.connection_check() {
        let backends = fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0;
        runner::run_with_output(CLIENT_NAME, &a, backends, RunHooks::fake(), print)
    } else {
        run_real(&a, &flags, window_title.as_deref(), print)
    };
    runner::exit_code(result)
}

/// The Linux backends for this session.
pub fn real_backends(mode: Mode, private: Option<&str>, remember_drive: bool) -> Result<Real, String> {
    #[cfg(target_os = "linux")]
    {
        linux::build(mode, private, remember_drive)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (mode, private, remember_drive);
        Err("the real Linux backends run on Linux only; use --fake here".into())
    }
}

fn window_backends(mode: Mode, app: &str, title: &str) -> Result<Real, String> {
    #[cfg(target_os = "linux")]
    {
        linux::build_window(mode, app, title)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (mode, app, title);
        Err("window accessibility runs on Linux only".into())
    }
}

#[cfg(target_os = "linux")]
mod linux {
    use super::*;
    use freefall_client_core::backend::{Accessibility, AxAction, Input};
    use freefall_client_core::privacy::{AxNode, ProcessProbe};
    use freefall_client_core::protocol::AxElement;

    use crate::display::{self, DisplayServer};
    use crate::proc::ProcProbe;
    use crate::target::{self, Candidate};

    /// How long `--private NAME` waits for the app to register on the AT-SPI
    /// bus after `DbusSource::connect` turned accessibility on, and how often
    /// it looks (see [`target::resolve_waiting`]).
    const REGISTER_WAIT: std::time::Duration = std::time::Duration::from_secs(5);
    const REGISTER_POLL: std::time::Duration = std::time::Duration::from_millis(250);

    pub fn build_window(mode: Mode, app: &str, title: &str) -> Result<Real, String> {
        let server = display::detect(&|k| std::env::var(k).ok());
        if server == DisplayServer::None {
            return Err("no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)".into());
        }
        let probe = ProcProbe;
        let mut source = atspi_dbus::DbusSource::connect()
            .map_err(|err| format!("window accessibility needs the AT-SPI bus (at-spi2-core): {err}"))?;
        let owner = target::resolve_waiting(app, REGISTER_WAIT, REGISTER_POLL, || {
            target::registered_apps(&mut source, Some(app))
                .into_iter()
                .filter_map(|(pid, name)| {
                    let start_time = probe.start_time(pid)?;
                    let mut names = crate::proc::names(pid);
                    names.push(name);
                    Some(Candidate {
                        binding: TargetBinding { pid, start_time },
                        names,
                    })
                })
                .collect()
        })?;
        let window = atspi::WindowTarget::select(&mut source, owner, &probe, title)?;
        let capture = window::WindowCapture::new(source.clone(), Box::new(ProcProbe), window.clone())?;
        let (monitor, monitor_error) = if mode.posts_nothing() {
            (None, None)
        } else {
            let (monitor, tx) = ChannelMonitor::new();
            let result = match server {
                DisplayServer::X11 => x11::start_monitor(tx),
                DisplayServer::Wayland => portal_dbus::start_shortcut_monitor(tx),
                DisplayServer::None => unreachable!("checked above"),
            };
            match result {
                Ok(()) => (Some(monitor), None),
                Err(err) => (None, Some(err)),
            }
        };
        Ok(Real {
            server,
            backends: Backends {
                capture: Box::new(capture),
                ax: Box::new(ax::AtspiAx::for_window(source, Box::new(ProcProbe), window)),
                input: Box::new(input::ElementsOnly),
                probe: Box::new(ProcProbe),
            },
            target: Some(owner),
            monitor,
            monitor_error,
        })
    }

    pub fn build(mode: Mode, private: Option<&str>, remember_drive: bool) -> Result<Real, String> {
        let atspi_candidates = |src: &mut atspi_dbus::DbusSource, probe: &ProcProbe| -> Vec<Candidate> {
            target::registered_apps(src, private)
                .into_iter()
                .filter_map(|(pid, name)| {
                    let start_time = probe.start_time(pid)?;
                    let mut names = crate::proc::names(pid);
                    names.push(name);
                    Some(Candidate {
                        binding: TargetBinding { pid, start_time },
                        names,
                    })
                })
                .collect()
        };
        let server = display::detect(&|k| std::env::var(k).ok());
        let probe = ProcProbe;
        let (monitor, tx) = ChannelMonitor::new();
        // AT-SPI only in Private mode: full screen reads no app's tree, so it
        // neither connects to the accessibility bus nor turns it on.
        let mut atspi = match private {
            Some(_) => Some(
                atspi_dbus::DbusSource::connect()
                    .map_err(|err| format!("Private mode needs the AT-SPI bus (at-spi2-core): {err}"))?,
            ),
            None => None,
        };
        match server {
            DisplayServer::None => Err("no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)".into()),
            DisplayServer::X11 => {
                let x = x11::X11::connect()?;
                let target = match (private, atspi.as_mut()) {
                    (Some(name), Some(a)) => Some(target::resolve_waiting(name, REGISTER_WAIT, REGISTER_POLL, || {
                        let mut candidates = x.candidates(&probe);
                        candidates.extend(atspi_candidates(a, &probe));
                        candidates
                    })?),
                    _ => None,
                };
                let capture = x11::X11Capture::new(x, target)?;
                let input: Box<dyn Input> = if mode == Mode::Drive {
                    Box::new(x11::XTestInput::new(x11::X11::connect()?)?)
                } else {
                    Box::new(input::ElementsOnly)
                };
                let (monitor, monitor_error) = match x11::start_monitor(tx) {
                    Ok(()) => (Some(monitor), None),
                    Err(err) => (None, Some(err)),
                };
                Ok(Real {
                    server,
                    backends: Backends {
                        capture: Box::new(capture),
                        ax: ax_backend(atspi),
                        input,
                        probe: Box::new(ProcProbe),
                    },
                    target,
                    monitor,
                    monitor_error,
                })
            }
            DisplayServer::Wayland => {
                // Only acting modes need GlobalShortcuts. Start it before the
                // ScreenCast picker so missing app-id or unbound shortcut errors
                // fail fast without prompting the user to share a screen first.
                let (monitor, monitor_error) = if mode.posts_nothing() {
                    (None, None)
                } else {
                    match portal_dbus::start_shortcut_monitor(tx) {
                        Ok(()) => (Some(monitor), None),
                        Err(err) => return Err(with_cause(require_monitor(mode, None).unwrap_err(), Some(err))),
                    }
                };
                let target = match (private, atspi.as_mut()) {
                    (Some(name), Some(a)) => Some(target::resolve_waiting(name, REGISTER_WAIT, REGISTER_POLL, || {
                        atspi_candidates(a, &probe)
                    })?),
                    _ => None,
                };
                let mut session =
                    portal_dbus::Portal::connect()?.start(target.is_some(), mode == Mode::Drive, remember_drive)?;
                let frames = frame_source(session.fd.take().ok_or("no PipeWire remote")?, &session.stream)?;
                let session = std::rc::Rc::new(session);
                let capture = portal_dbus::PortalCapture::new(session.clone(), frames, target);
                let input: Box<dyn Input> = if mode == Mode::Drive {
                    Box::new(portal_dbus::RemoteInput::new(session))
                } else {
                    Box::new(input::ElementsOnly)
                };
                Ok(Real {
                    server,
                    backends: Backends {
                        capture: Box::new(capture),
                        ax: ax_backend(atspi),
                        input,
                        probe: Box::new(ProcProbe),
                    },
                    target,
                    monitor,
                    monitor_error,
                })
            }
        }
    }

    fn ax_backend(atspi: Option<atspi_dbus::DbusSource>) -> Box<dyn Accessibility> {
        match atspi {
            Some(src) => Box::new(ax::AtspiAx::new(src, Box::new(ProcProbe))),
            None => Box::new(NoAccessibility),
        }
    }

    /// Full screen: no target, so no app's tree is ever read.
    struct NoAccessibility;

    impl Accessibility for NoAccessibility {
        fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<AxNode>, String> {
            Ok(Vec::new())
        }
        fn act(&mut self, _t: TargetBinding, _e: &AxElement, _a: &AxAction) -> Result<&'static str, String> {
            Err("no_target_app".into())
        }
    }

    #[cfg(feature = "pipewire")]
    fn frame_source(
        fd: zbus::zvariant::OwnedFd,
        stream: &crate::portal::Stream,
    ) -> Result<Box<dyn portal_dbus::FrameSource>, String> {
        Ok(Box::new(pw::PipeWireFrames::start(fd, stream)?))
    }

    #[cfg(not(feature = "pipewire"))]
    fn frame_source(
        _fd: zbus::zvariant::OwnedFd,
        _stream: &crate::portal::Stream,
    ) -> Result<Box<dyn portal_dbus::FrameSource>, String> {
        Err("this build has no PipeWire support (Wayland capture); rebuild with --features pipewire".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::protocol::platform_of;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn notification_switch_is_known_for_cinnamon_and_gnome() {
        assert_eq!(
            notification_setting("X-Cinnamon"),
            Some(("org.cinnamon.desktop.notifications", "display-notifications"))
        );
        assert_eq!(
            notification_setting("ubuntu:GNOME"),
            Some(("org.gnome.desktop.notifications", "show-banners"))
        );
        assert_eq!(notification_setting("KDE"), None);
    }

    #[test]
    fn ctrl_c_becomes_escape_twice_for_session_cleanup() {
        use freefall_client_core::safety::{Decision, InputArbiter};

        for before in [None, Some(3.0)] {
            let mut arbiter = InputArbiter::new();
            if let Some(t) = before {
                let esc = UserEvent { t, ..escape_twice()[0] };
                assert_eq!(arbiter.observe(esc, false), Decision::Ignore);
            }
            let events = escape_twice();
            assert_eq!(arbiter.observe(events[0], false), Decision::Ignore);
            assert_eq!(arbiter.observe(events[1], false), Decision::KillAll);
        }
    }

    #[test]
    fn max_width_is_taken_out_before_the_shared_parser() {
        // public #1225: a slow local model answers with smaller screenshots.
        let (rest, width) = take_max_width(s(&["--mode", "guide", "--max-width", "1280", "--text", "hi"])).unwrap();
        assert_eq!(rest, s(&["--mode", "guide", "--text", "hi"]));
        assert_eq!(width, Some(1280));
        assert!(runner::parse_args(&rest).is_ok(), "the shared parser never sees it");
        let (rest, width) = take_max_width(s(&["--fake"])).unwrap();
        assert_eq!((rest, width), (s(&["--fake"]), None));
        // The last one wins, as for the shared flags.
        assert_eq!(
            take_max_width(s(&["--max-width", "800", "--max-width", "960"]))
                .unwrap()
                .1,
            Some(960)
        );
        for bad in [
            &["--max-width"][..],
            &["--max-width", "0"],
            &["--max-width", "100"],
            &["--max-width", "wide"],
        ] {
            assert!(take_max_width(s(bad)).is_err(), "{bad:?}");
        }
        assert!(MAX_WIDTH_USAGE.contains("--max-width"));
    }

    #[test]
    fn window_title_is_removed_without_consuming_request_text() {
        let (flags, rest) = split_linux_flags(&s(&[
            "--private",
            "fixture",
            "--window-title",
            "My window",
            "--text",
            "--window-title",
            "--remember-drive",
        ]));
        assert!(flags.remember_drive);
        let (rest, title) = take_window_title(rest).unwrap();
        assert_eq!(title.as_deref(), Some("My window"));
        let a = runner::parse_args_with_drive(&rest).unwrap();
        assert_eq!(a.private.as_deref(), Some("fixture"));
        assert_eq!(a.text.as_deref(), Some("--window-title"));
        assert!(validate_window_title(&a, title.as_deref()).is_ok());
        let no_private = runner::parse_args(&[]).unwrap();
        assert!(validate_window_title(&no_private, Some("My window")).is_err());
        let drive = runner::parse_args_with_drive(&s(&["--mode", "drive", "--private", "fixture"])).unwrap();
        assert!(validate_window_title(&drive, Some("My window")).is_err());
        let guide = runner::parse_args_with_drive(&s(&["--mode", "guide", "--private", "fixture"])).unwrap();
        assert!(validate_window_title(&guide, Some("My window")).is_err());
        let fake = runner::parse_args_with_drive(&s(&["--fake", "--private", "fixture"])).unwrap();
        assert!(validate_window_title(&fake, Some("My window")).is_err());
        assert!(take_window_title(s(&["--window-title"])).is_err());
        assert!(take_window_title(s(&["--window-title", "one", "--window-title", "two"])).is_err());
    }

    #[test]
    fn takes_linux_only_flags_out_without_stealing_other_flag_values() {
        let (flags, rest) = split_linux_flags(&s(&["--mode", "guide", "--remember-drive", "--fake"]));
        assert_eq!(
            flags,
            LinuxFlags {
                remember_drive: true,
                forget_grants: false
            }
        );
        assert_eq!(rest, s(&["--mode", "guide", "--fake"]));
        assert!(runner::parse_args(&rest).is_ok());
        let (flags, rest) = split_linux_flags(&s(&["--fake"]));
        assert_eq!(flags, LinuxFlags::default(), "Drive grants are not kept by default");
        assert_eq!(rest, s(&["--fake"]));
        let (flags, _) = split_linux_flags(&s(&["--forget-grants"]));
        assert!(flags.forget_grants && !flags.remember_drive);
        let (flags, rest) = split_linux_flags(&s(&["--text", "--forget-grants"]));
        assert_eq!(flags, LinuxFlags::default());
        assert_eq!(rest, s(&["--text", "--forget-grants"]));
    }

    #[test]
    fn the_frame_width_defaults_to_1920_and_follows_the_flag() {
        assert_eq!(pixels::MAX_FRAME_WIDTH, 1920);
        let before = pixels::frame_width();
        pixels::set_frame_width(1280);
        let canvas = pixels::Canvas::black(1920, 1080);
        let fitted = canvas.fit_width(pixels::frame_width());
        assert_eq!((fitted.width, fitted.height), (960, 540), "a whole factor: 1920 / 2");
        pixels::set_frame_width(before);
    }

    #[test]
    fn client_name_reports_the_package_release() {
        let release = CLIENT_NAME.strip_prefix("freefall-linux/").unwrap();
        assert!(release.split('.').eq(env!("CARGO_PKG_VERSION").split('.').take(2)));
    }

    #[test]
    fn wayland_sharing_names_the_pick_and_handles_a_missing_shortcut() {
        let a = runner::parse_args(&["--private".into(), "gedit".into()]).unwrap();
        let line = disclosure(&a, crate::display::DisplayServer::Wayland, false);
        assert!(line.contains("cannot be verified"));
        let full = runner::parse_args(&[]).unwrap();
        let shared = disclosure(&full, crate::display::DisplayServer::Wayland, true);
        assert!(shared.contains("display you picked"));
        assert!(shared.contains("shortcut you confirmed"));
        assert!(!shared.contains("Esc twice"));
        assert!(disclosure(&full, crate::display::DisplayServer::X11, false).contains("Ctrl+C"));
        assert!(line.contains("window you picked"));
        assert!(line.contains("gedit"));
        assert!(line.contains("Ctrl+C"));
        assert!(!line.contains("Esc twice"));
    }

    #[test]
    fn disclosure_platform_and_the_stop_monitor_rule() {
        let full = runner::parse_args(&["--fake".to_string()]).unwrap();
        assert!(
            disclosure(&full, crate::display::DisplayServer::X11, true).contains("full screen")
                && disclosure(&full, crate::display::DisplayServer::X11, true).contains("Esc twice")
        );
        let private = runner::parse_args(&["--private".to_string(), "gedit".to_string()]).unwrap();
        assert!(disclosure(&private, crate::display::DisplayServer::X11, true).contains("only the windows of gedit"));
        assert_eq!(platform_of(CLIENT_NAME), Some("linux"));
        assert!(require_monitor(Mode::DryRun, None).is_ok());
        assert!(require_monitor(Mode::Guide, None).is_ok());
        assert!(
            require_monitor(Mode::Background, None)
                .unwrap_err()
                .contains("stop the agent")
        );
        assert!(require_monitor(Mode::Background, Some(ChannelMonitor::new().0)).is_ok());
        // public #906: the portal's reason reaches the refusal.
        let why = require_monitor(Mode::Background, None).unwrap_err();
        let full = with_cause(why.clone(), Some("An app id is required".into()));
        assert!(
            full.starts_with(&why) && full.ends_with(": An app id is required"),
            "{full}"
        );
        assert_eq!(with_cause(why.clone(), None), why);
        let (m, tx) = ChannelMonitor::new();
        let mut poll = user_monitor(m);
        tx.send(monitor::Signal::Stop).unwrap();
        let events = poll();
        assert_eq!(events.len(), 2, "a stop reaches the session as Esc twice");
        assert!(poll().is_empty());
        #[cfg(not(target_os = "linux"))]
        assert!(
            real_backends(Mode::DryRun, None, false)
                .err()
                .unwrap()
                .contains("Linux only")
        );
    }

    #[test]
    fn a_dry_run_without_a_stop_monitor_keeps_running() {
        use freefall_client_core::safety::Decision;
        use freefall_client_core::transport::{Transport, mem_pair};
        use freefall_client_core::{Client, ClientConfig};
        use std::time::Duration;

        // Wayland without GlobalShortcuts, or a cancelled bind dialog: no monitor.
        for mode in [Mode::DryRun, Mode::Guide] {
            let (client_end, mut brain) = mem_pair();
            let created = r#"{"type":"session.created","id":"e","session":"s_1","ts":1.0,"data":{"session":"s_1","brain":"freefall/0.2"}}"#;
            brain.send_text(created.into()).unwrap();
            let mut cfg = ClientConfig::new(CLIENT_NAME);
            cfg.mode = mode;
            let mut c = Client::new(cfg, client_end, fakes::backends(None).0);
            c.set_user_monitor(user_monitor(require_monitor(mode, None).unwrap()));
            c.start(Duration::from_secs(1)).unwrap();
            for frame in 1..=3 {
                assert_eq!(
                    c.poll_user().unwrap(),
                    Decision::Ignore,
                    "{} poll {frame}",
                    mode.as_str()
                );
                assert!(c.capture_once().unwrap(), "{} frame {frame} sent", mode.as_str());
            }
            assert!(!c.stopped());
        }
    }
}
