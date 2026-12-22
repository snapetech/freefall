//! Input. Background mode: window messages posted to the bound target only
//! (the window under the point; for keys the window Freefall last acted in),
//! against the target's pid and start time; the pointer never moves.
//! Drive mode: SendInput records tagged with EVENT_TAG in dwExtraInfo,
//! refused while the user holds a modifier (keys the agent holds aside), kept
//! on the target's window in Private mode; what the agent holds is tracked
//! and released (`keys::drive`, `Input::release_all`).

use std::time::Duration;

use freefall_client_core::backend::Input;
use freefall_client_core::plan::{Held, PlannedEvent};
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::{Mode, Point};
use windows::Win32::Foundation::{HWND, LPARAM, POINT, WPARAM};
use windows::Win32::Graphics::Gdi::ScreenToClient;
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, GetKeyboardLayout, HKL, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBD_EVENT_FLAGS,
    KEYBDINPUT, MAPVK_VK_TO_VSC, MOUSE_EVENT_FLAGS, MOUSEINPUT, MapVirtualKeyW, SendInput, VIRTUAL_KEY, VkKeyScanExW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    CWP_SKIPINVISIBLE, CWP_SKIPTRANSPARENT, ChildWindowFromPointEx, GA_PARENT, GA_ROOT, GA_ROOTOWNER, GUITHREADINFO,
    GWL_STYLE, GetAncestor, GetCursorPos, GetForegroundWindow, GetGUIThreadInfo, GetSystemMetrics, GetWindowLongPtrW,
    GetWindowThreadProcessId, IsWindowVisible, PostMessageW, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_SWAPBUTTON,
    SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, WS_CAPTION, WindowFromPoint,
};

use super::{ax, monitor, probe};
use crate::background::{self, Msg};
use crate::keys::{self, EXTRA_INFO, Record};
use crate::{surface, winlist};

/// Holds what the agent holds down in drive mode, so the modifier guard
/// skips it and `release_all` lets go of it.
#[derive(Default)]
pub struct WinInput {
    held: Held,
    /// The layout the keys in `held` went down with (public #1561).
    held_layout: keys::HeldLayout<HKL>,
    /// The app's main windows Freefall acted in, the latest last. The first is
    /// the one that had the keyboard when the session began.
    used: Vec<isize>,
    /// The control Freefall last clicked or typed in, 0 for none.
    clicked: isize,
    /// The app's windows just before Freefall's last action, minimized ones too.
    seen: Vec<isize>,
    /// UIA support for apps that ignore posted pointer messages.
    at_point: Option<ax::AtPoint>,
}

/// The keyboard is in a window of the app that Freefall did not act in.
const OTHER_WINDOW: &str = "other_window";

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("input: {what}: {e}")
}

/// The window is the bound instance's (same pid, same start time).
/// Resolves Store app frames (`ApplicationFrameWindow` and their frame-host
/// children) through `probe::window_owner_pid` so Private mode recognizes a
/// foreground or clicked Store app without matching other Store apps.
fn owned_by(h: HWND, target: TargetBinding) -> bool {
    !h.0.is_null() && probe::owner_of(h).0 == target.pid && probe::start_time(target.pid) == Some(target.start_time)
}

/// The window a wheel message for `h` goes to. In Edge, Chrome and Electron
/// apps the page is a window inside the browser's, and a message posted there
/// scrolls twice as far as the real wheel. One posted to the window around it
/// scrolls once.
fn wheel_window(h: HWND, target: TargetBinding) -> HWND {
    if probe::class_name(h) != "Chrome_RenderWidgetHostHWND" {
        return h;
    }
    // SAFETY: a plain query; null without a parent.
    let around = unsafe { GetAncestor(h, GA_PARENT) };
    if owned_by(around, target) { around } else { h }
}

/// The main window `h` belongs to: a control's or a dialog's, 0 when it is gone.
fn main_window(h: isize) -> isize {
    // SAFETY: a plain query; a stale handle gives null.
    unsafe { GetAncestor(probe::hwnd(h), GA_ROOTOWNER) }.0 as isize
}

/// The target's windows on screen, bottom first, each with its main window.
fn on_screen(target: TargetBinding) -> Vec<(isize, isize)> {
    let windows = winlist::paint_order(&probe::windows(), target);
    windows.iter().map(|(h, _)| (*h, main_window(*h))).collect()
}

fn has_title_bar(h: isize) -> bool {
    // SAFETY: a plain query; 0 for a stale handle.
    let style = unsafe { GetWindowLongPtrW(probe::hwnd(h), GWL_STYLE) } as u32;
    style & WS_CAPTION.0 == WS_CAPTION.0
}

/// The focus, the caret's window and the active window of the thread `h`
/// belongs to; 0 for none.
fn keyboard_of(h: HWND) -> [isize; 3] {
    let mut gui = GUITHREADINFO {
        cbSize: size_of::<GUITHREADINFO>() as u32,
        ..Default::default()
    };
    // SAFETY: plain queries; both fail for a stale handle.
    match unsafe { GetGUIThreadInfo(GetWindowThreadProcessId(h, None), &mut gui) } {
        Ok(()) => [gui.hwndFocus, gui.hwndCaret, gui.hwndActive].map(|h| h.0 as isize),
        Err(_) => [0; 3],
    }
}

/// The active window of its thread, also with another app in front. One that
/// opens without the keyboard, such as a reminder, is not.
fn is_active(h: isize) -> bool {
    // A Store app's input thread is its CoreWindow's, not the frame host's.
    let own = probe::owner_of(probe::hwnd(h)).1;
    [h, own].iter().any(|w| keyboard_of(probe::hwnd(*w))[2] == *w)
}

/// The target's control that takes keys (`winlist::window_for_keys`, then
/// `winlist::control_for_keys`). With nothing in `used` yet it is wherever
/// the app's topmost window has the keyboard. It must belong to the target.
fn focus_window(target: TargetBinding, used: &[isize], clicked: isize) -> Result<HWND, String> {
    let windows = on_screen(target);
    let top = windows.last().ok_or("off_target_window")?.0;
    let window = match used {
        [] => top,
        // SAFETY: a plain query; false for a stale handle.
        used => winlist::window_for_keys(&windows, used, &|h| {
            unsafe { IsWindowVisible(probe::hwnd(h)) }.as_bool()
        })
        .ok_or(OTHER_WINDOW)?,
    };
    let main = main_window(window);
    // Another of the app's windows on screen, not a helper that is never shown.
    let elsewhere = |h| main_window(h) != main && windows.iter().any(|(_, m)| *m == main_window(h));
    // SAFETY: a plain query; a stale handle gives null.
    let root = unsafe { GetAncestor(probe::hwnd(clicked), GA_ROOT) }.0 as isize;
    let clicked = if root == window { clicked } else { 0 };
    // A Store app's input thread is its CoreWindow's, not the frame host's.
    let window = probe::hwnd(probe::owner_of(probe::hwnd(window)).1);
    let h = winlist::control_for_keys(keyboard_of(window), clicked, window.0 as isize, &|h| {
        used.is_empty() || !elsewhere(h)
    });
    let h = probe::hwnd(h.ok_or(OTHER_WINDOW)?);
    if !owned_by(h, target) {
        return Err("off_target_window".into());
    }
    Ok(h)
}

/// The innermost child of `window` at a point of the screen, whatever covers it.
fn control_at(window: HWND, screen: POINT) -> HWND {
    let mut h = window;
    loop {
        let mut at = screen;
        // SAFETY: plain queries; a stale handle finds no child.
        let child = unsafe {
            let _ = ScreenToClient(h, &mut at);
            ChildWindowFromPointEx(h, at, CWP_SKIPINVISIBLE | CWP_SKIPTRANSPARENT)
        };
        if child.is_invalid() || child == h {
            return h;
        }
        h = child;
    }
}

fn post(h: HWND, msg: u32, wparam: usize, lparam: isize) -> Result<(), String> {
    // SAFETY: PostMessageW copies the values; the window was checked to be the target's.
    unsafe { PostMessageW(Some(h), msg, WPARAM(wparam), LPARAM(lparam)) }.map_err(err("post"))
}

fn post_key(h: HWND, msg: u32, vk: u16) -> Result<(), String> {
    // SAFETY: a pure mapping call.
    let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
    if msg == background::WM_KEYDOWN
        && background::acts_on_the_key(&probe::class_name(h))
        && let Some(msgs) = background::key_down_once(vk, scan)
    {
        return msgs.into_iter().try_for_each(|(msg, w, l)| post(h, msg, w, l));
    }
    let extended = keys::EXTENDED_VKS.contains(&vk);
    post(h, msg, vk as usize, background::key_lparam(msg, scan, extended))
}

/// Post one key or character to `h`.
fn post_typed(h: HWND, m: &Msg) -> Result<(), String> {
    match *m {
        Msg::Key { msg, vk } => post_key(h, msg, vk),
        Msg::TypedKey { vk } => {
            // SAFETY: a pure mapping call.
            let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
            background::typed_key(vk, scan)
                .into_iter()
                .try_for_each(|(msg, w, l)| post(h, msg, w, l))
        }
        Msg::Char { unit } => post(h, background::WM_CHAR, unit as usize, 1),
        _ => Ok(()),
    }
}

/// The target window under a point, with its screen coordinates.
fn window_at(x: f64, y: f64, target: TargetBinding) -> Result<(HWND, POINT), String> {
    let screen = POINT {
        x: x.floor() as i32,
        y: y.floor() as i32,
    };
    // SAFETY: a plain query; the result is checked before use.
    let window = unsafe { WindowFromPoint(screen) };
    if !owned_by(window, target) {
        return Err("off_target_window".into());
    }
    Ok((window, screen))
}

fn background(input: &mut WinInput, events: &[PlannedEvent], target: TargetBinding) -> Result<&'static str, String> {
    let msgs = background::messages(events)?;
    let mut focus: Option<HWND> = None;
    for m in msgs {
        match m {
            Msg::Mouse { msg, x, y, wparam } => {
                let (h, screen) = window_at(x, y, target)?;
                let mut client = screen;
                // SAFETY: valid window and out pointer.
                unsafe {
                    let _ = ScreenToClient(h, &mut client);
                }
                if [
                    background::WM_LBUTTONDOWN,
                    background::WM_RBUTTONDOWN,
                    background::WM_MBUTTONDOWN,
                ]
                .contains(&msg)
                {
                    input.before_action(target);
                    input.uses(h);
                }
                post(h, msg, wparam, background::point_lparam(client.x, client.y))?;
            }
            Msg::Wheel { msg, x, y, delta } => {
                let (h, screen) = window_at(x, y, target)?;
                post(
                    wheel_window(h, target),
                    msg,
                    ((delta as u16) as usize) << 16,
                    background::point_lparam(screen.x, screen.y),
                )?;
            }
            Msg::Key { .. } | Msg::TypedKey { .. } | Msg::Char { .. } => {
                let h = match focus {
                    Some(h) => h,
                    None => *focus.insert(input.keys_go_to(target)?),
                };
                post_typed(h, &m)?;
            }
            Msg::Sleep { ms } => std::thread::sleep(Duration::from_millis(ms)),
        }
    }
    Ok("pid-events")
}

fn input(r: &Record, swapped: bool) -> Option<INPUT> {
    Some(match *r {
        Record::Mouse { dx, dy, data, flags } => INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: data as u32,
                    dwFlags: MOUSE_EVENT_FLAGS(if swapped { keys::swap_buttons(flags) } else { flags }),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Key { vk, scan, flags } => INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VIRTUAL_KEY(vk),
                    wScan: scan,
                    dwFlags: KEYBD_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Sleep { .. } => return None,
    })
}

/// One SendInput call; returns how many records Windows accepted.
fn send(records: &[Record]) -> usize {
    // SAFETY: a plain system metric read, at each send so a setting change applies immediately.
    let swapped = unsafe { GetSystemMetrics(SM_SWAPBUTTON) } != 0;
    let inputs: Vec<INPUT> = records.iter().filter_map(|r| input(r, swapped)).collect();
    if inputs.is_empty() {
        return records.len();
    }
    // SAFETY: a slice of fully initialized INPUT records.
    unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) as usize }
}

/// The virtual screen and the foreground thread's keyboard layout.
fn screen_and_layout() -> (keys::VirtualScreen, HKL) {
    // SAFETY: system metrics and the foreground thread's layout are plain reads.
    unsafe {
        let screen = [
            GetSystemMetrics(SM_XVIRTUALSCREEN),
            GetSystemMetrics(SM_YVIRTUALSCREEN),
            GetSystemMetrics(SM_CXVIRTUALSCREEN),
            GetSystemMetrics(SM_CYVIRTUALSCREEN),
        ];
        let front = GetForegroundWindow();
        // A Store app's input thread is its CoreWindow's, not the frame host's.
        let input_win = if front.0.is_null() {
            front
        } else {
            probe::hwnd(probe::owner_of(front).1)
        };
        let thread = GetWindowThreadProcessId(input_win, None);
        (screen, GetKeyboardLayout(thread))
    }
}

fn layout_fn(layout: HKL) -> impl Fn(char) -> Option<i16> {
    move |c| {
        let mut units = [0u16; 2];
        // SAFETY: VkKeyScanExW is a pure lookup in the layout.
        (c.encode_utf16(&mut units).len() == 1).then(|| unsafe { VkKeyScanExW(units[0], layout) })
    }
}

impl WinInput {
    pub fn new(target: Option<TargetBinding>) -> Self {
        let mut input = Self::default();
        if let Some(t) = target {
            input.before_action(t);
            let start = focus_window(t, &[], 0).ok();
            input.used = start.map(|h| main_window(h.0 as isize)).into_iter().collect();
        }
        input
    }

    fn background(&mut self, events: &[PlannedEvent], target: TargetBinding) -> Result<&'static str, String> {
        if let Some(gesture) = surface::gesture(events) {
            let (x, y) = gesture.point();
            window_at(x, y, target)?;
            if self.at_point.is_none() {
                self.at_point = ax::AtPoint::new().ok();
            }
            if self.at_point.is_some() {
                // Record windows before the UIA action: a button can open a
                // dialog, and the next keyboard line must notice it.
                self.before_action(target);
            }
            if let Some(at_point) = &self.at_point {
                if let Some(via) = at_point.act(gesture, target)? {
                    return Ok(via);
                }
            }
        }
        background(self, events, target)
    }

    /// The control the next keys go to. A window that opened since the last
    /// action and took the keyboard belongs to the task now.
    fn keys_go_to(&mut self, target: TargetBinding) -> Result<HWND, String> {
        let mut titled = on_screen(target);
        titled.retain(|(h, _)| has_title_bar(*h) && is_active(*h));
        for main in winlist::opened(&titled, &self.seen) {
            self.works_in(main);
        }
        self.before_action(target);
        focus_window(target, &self.used, self.clicked)
    }

    fn works_in(&mut self, main: isize) {
        self.used.retain(|w| *w != main);
        self.used.push(main);
    }

    /// Freefall clicked or typed in this control: the next keys go there.
    fn uses(&mut self, h: HWND) {
        self.clicked = h.0 as isize;
        self.works_in(main_window(self.clicked));
    }

    fn drive(&mut self, events: &[PlannedEvent], target: Option<TargetBinding>) -> Result<&'static str, String> {
        // SAFETY: GetAsyncKeyState only reads key state.
        keys::modifier_guard(
            &|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0,
            &keys::held_vks(&self.held),
        )?;
        if let Some(target) = target {
            // Private mode: the pointer and the keys stay on the bound app,
            // as in background mode. Checked before anything is sent.
            let mut cursor = POINT::default();
            // SAFETY: plain reads; results are checked before use.
            let (cursor, front) = unsafe {
                let _ = GetCursorPos(&mut cursor);
                (cursor, GetForegroundWindow())
            };
            let on_target = |x: f64, y: f64| {
                // SAFETY: a plain query; the window is checked against the target.
                owned_by(
                    unsafe {
                        WindowFromPoint(POINT {
                            x: x.floor() as i32,
                            y: y.floor() as i32,
                        })
                    },
                    target,
                )
            };
            keys::require_on_target(
                events,
                (cursor.x as f64, cursor.y as f64),
                &on_target,
                owned_by(front, target),
            )?;
        }
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_batch(front_layout);
        // Checked again before each typed character after the first (#939
        // review): Esc, a takeover, a held modifier or another window in
        // front stops the line within one pause.
        let user_input = monitor::user_input_count;
        // SAFETY: GetAsyncKeyState only reads key state.
        let modifiers =
            |held: &Held| keys::modifier_guard(&|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0, &keys::held_vks(held));
        // SAFETY: a plain read.
        let front = || unsafe { GetForegroundWindow() }.0 as isize;
        let on_target = |w: isize| target.is_none_or(|t| owned_by(HWND(w as *mut _), t));
        let mut watch = keys::TypingWatch::new(&user_input, &modifiers, &front, &on_target);
        let driven = keys::drive(
            events,
            screen,
            &layout_fn(layout),
            &mut self.held,
            &mut send,
            &mut |ms| std::thread::sleep(Duration::from_millis(ms)),
            &mut |ms, held| {
                std::thread::sleep(Duration::from_millis(ms));
                watch.check(held)
            },
        );
        self.held_layout.after_batch(&self.held, layout);
        driven?;
        Ok("hid-events")
    }
}

impl Input for WinInput {
    fn name(&self) -> &'static str {
        "win32"
    }

    fn pointer(&self) -> Option<Point> {
        let mut p = POINT::default();
        // SAFETY: a valid out pointer. Per-monitor DPI aware: physical pixels.
        unsafe { GetCursorPos(&mut p) }.ok()?;
        Some(Point {
            x: p.x as f64,
            y: p.y as f64,
        })
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        match mode {
            Mode::Background => self.background(events, target.ok_or("no_target_app")?),
            Mode::Drive => self.drive(events, target),
            Mode::DryRun | Mode::Guide => Err("bad_command: nothing is posted in this mode".into()),
        }
    }

    fn before_action(&mut self, target: TargetBinding) {
        let ours = probe::windows().into_iter().filter(|(_, w)| w.owner == target);
        self.seen = ours.map(|(h, _)| h).collect();
    }

    fn acted_in(&mut self, window: i64, (x, y): (f64, f64)) {
        let at = POINT {
            x: x.floor() as i32,
            y: y.floor() as i32,
        };
        self.uses(control_at(probe::hwnd(window as isize), at));
    }

    fn held(&self) -> Vec<String> {
        self.held.names()
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.release_with(keys::release_records)
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.release_with(keys::let_go_records)
    }
}

type Records = fn(&Held, keys::VirtualScreen, &dyn Fn(char) -> Option<i16>) -> Vec<keys::Record>;

impl WinInput {
    fn release_with(&mut self, records_for: Records) -> Result<Vec<String>, String> {
        if self.held.is_empty() {
            return Ok(Vec::new());
        }
        let names = self.held.names();
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_release(front_layout);
        let records = records_for(&self.held, screen, &layout_fn(layout));
        // Forget them either way: retrying a blocked release would only repeat.
        self.held.clear();
        if send(&records) < records.len() {
            return Err(format!("input: Windows blocked releasing {}", names.join(", ")));
        }
        Ok(names)
    }
}

#[cfg(test)]
mod tests {
    use std::sync::mpsc::channel;
    use std::time::Instant;

    use windows::Win32::System::LibraryLoader::LoadLibraryW;
    use windows::Win32::UI::Input::KeyboardAndMouse::SetKeyboardState;
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, ES_AUTOVSCROLL, ES_MULTILINE, ES_WANTRETURN,
        GetMessageW, IsWindowVisible, MSG, PM_REMOVE, PeekMessageW, RegisterClassW, SendMessageW, TranslateMessage,
        WINDOW_EX_STYLE, WINDOW_STYLE, WM_GETTEXT, WNDCLASSW, WS_POPUP,
    };
    use windows::core::{PCWSTR, w};

    use super::*;

    /// A text control that is never shown, in this process, on a thread with
    /// an ordinary message loop that spends `each` on every message.
    fn editor(class: PCWSTR, each: Duration) -> HWND {
        let class = class.0 as usize;
        let (tx, rx) = channel();
        std::thread::spawn(move || {
            let style = WS_POPUP | WINDOW_STYLE((ES_MULTILINE | ES_WANTRETURN | ES_AUTOVSCROLL) as u32);
            // SAFETY: a window of this thread, with its message loop; the class name is static.
            unsafe {
                let _ = LoadLibraryW(w!("msftedit.dll"));
                let class = PCWSTR(class as *const u16);
                let ex = WINDOW_EX_STYLE(0);
                let h = CreateWindowExW(ex, class, w!(""), style, 0, 0, 400, 200, None, None, None, None).unwrap();
                assert!(!IsWindowVisible(h).as_bool());
                tx.send(h.0 as isize).unwrap();
                let mut m = MSG::default();
                while GetMessageW(&mut m, None, 0, 0).as_bool() {
                    std::thread::sleep(each);
                    // No key is down for this thread, whatever is held on the real
                    // keyboard: with Ctrl, a Return or Tab becomes something else.
                    let _ = SetKeyboardState(&[0; 256]);
                    let _ = TranslateMessage(&m);
                    DispatchMessageW(&m);
                }
            }
        });
        HWND(rx.recv().unwrap() as *mut _)
    }

    /// The text once the app has all `n` characters (or 30 s went by).
    fn arrived(h: HWND, n: usize) -> String {
        let start = Instant::now();
        loop {
            let mut b = vec![0u16; 4096];
            let (len, at) = (WPARAM(b.len()), LPARAM(b.as_mut_ptr() as isize));
            // SAFETY: the buffer outlives the call and its length is passed.
            let got = unsafe { SendMessageW(h, WM_GETTEXT, Some(len), Some(at)) }.0 as usize;
            let text = String::from_utf16_lossy(&b[..got]).replace("\r\n", "\n");
            if text.chars().count() >= n || start.elapsed() > Duration::from_secs(30) {
                return text;
            }
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn background_typing_keeps_line_breaks_and_tabs_in_place() {
        // Typed as separate lines, one right behind the other.
        let mail = ["The report is ready. ", "Dear team,\n\nThanks,\n\tMe", " and you\n"];
        for each in [Duration::ZERO, Duration::from_millis(1)] {
            for (name, class) in [("EDIT", w!("EDIT")), ("rich edit", w!("RICHEDIT50W"))] {
                for lines in [&["one line"][..], &["line one\nline two"], &["Name\tValue"], &mail] {
                    let h = editor(class, each);
                    for line in lines {
                        let msgs = background::messages(&[PlannedEvent::Unicode { text: (*line).into() }]).unwrap();
                        msgs.iter().for_each(|m| post_typed(h, m).unwrap());
                    }
                    let want = lines.concat();
                    assert_eq!(arrived(h, want.chars().count()), want, "{name}, {each:?} a message");
                }
            }
        }
    }

    #[test]
    fn a_scroll_over_a_web_page_goes_to_the_window_around_it() {
        let make_window = |class: PCWSTR, inside: Option<HWND>| {
            let made = WNDCLASSW {
                lpfnWndProc: Some(window),
                lpszClassName: class,
                ..Default::default()
            };
            let style = if inside.is_some() {
                windows::Win32::UI::WindowsAndMessaging::WS_CHILD
            } else {
                WS_POPUP
            };
            // SAFETY: static class names and a procedure owned by this test process.
            unsafe {
                assert_ne!(RegisterClassW(&made), 0);
                CreateWindowExW(
                    WINDOW_EX_STYLE(0),
                    made.lpszClassName,
                    w!(""),
                    style,
                    0,
                    0,
                    9,
                    9,
                    inside,
                    None,
                    None,
                    None,
                )
                .unwrap()
            }
        };
        let pid = std::process::id();
        let mine = TargetBinding {
            pid,
            start_time: probe::start_time(pid).unwrap(),
        };
        let browser = make_window(w!("Chrome_WidgetWin_1"), None);
        let page = make_window(w!("Chrome_RenderWidgetHostHWND"), Some(browser));
        let list = make_window(w!("FreefallList"), Some(browser));
        assert_eq!(wheel_window(page, mine), browser);
        assert_eq!(wheel_window(browser, mine), browser);
        assert_eq!(wheel_window(list, mine), list);
        // A page inside another program's window is not the target's.
        let other = TargetBinding { pid: 1, ..mine };
        assert_eq!(wheel_window(page, other), page);
        // SAFETY: this test owns the parent window and its child windows.
        unsafe { DestroyWindow(browser) }.unwrap();
    }

    unsafe extern "system" fn window(h: HWND, m: u32, w: WPARAM, l: LPARAM) -> windows::Win32::Foundation::LRESULT {
        // SAFETY: default handling of a window on this test thread.
        unsafe { DefWindowProcW(h, m, w, l) }
    }

    /// The queued and translated messages for one Return and one Space.
    fn keys_in(class: PCWSTR) -> [Vec<u32>; 2] {
        // SAFETY: this is an invisible test window whose class name is static.
        unsafe {
            let made = WNDCLASSW {
                lpfnWndProc: Some(window),
                lpszClassName: class,
                ..Default::default()
            };
            assert_ne!(RegisterClassW(&made), 0);
            let h = CreateWindowExW(
                WINDOW_EX_STYLE(0),
                class,
                w!(""),
                WS_POPUP,
                0,
                0,
                9,
                9,
                None,
                None,
                None,
                None,
            )
            .unwrap();
            let got = [keys::VK_RETURN, 0x20].map(|vk| {
                for msg in [background::WM_KEYDOWN, background::WM_KEYUP] {
                    post_typed(h, &Msg::Key { msg, vk }).unwrap();
                }
                let (mut m, mut got) = (MSG::default(), Vec::new());
                while PeekMessageW(&mut m, Some(h), background::WM_KEYDOWN, background::WM_CHAR, PM_REMOVE).as_bool() {
                    got.push(m.message);
                    let _ = TranslateMessage(&m);
                }
                got
            });
            DestroyWindow(h).unwrap();
            got
        }
    }

    #[test]
    fn one_return_is_one_key_and_no_character_in_firefox() {
        use background::{WM_CHAR, WM_KEYDOWN, WM_KEYUP};
        let firefox = [vec![WM_KEYDOWN, WM_KEYUP], vec![WM_KEYDOWN, WM_CHAR, WM_KEYUP]];
        assert_eq!(keys_in(w!("MozillaWindowClass")), firefox);
        let other = [WM_KEYDOWN, WM_KEYUP, WM_CHAR];
        assert_eq!(keys_in(w!("SomeOtherApp")), [other, other]);
    }
}
