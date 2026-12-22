//! FixtureApp for Windows: the end-to-end test's target. A borderless window
//! (no title bar, so its accessibility tree holds only these controls) with
//! a Name field, a Password field holding a known secret, and a button.
//! It prints `ready pid=N` once shown, `pressed name=TEXT` on every press of
//! the button, `return in N of TITLE` when a Return reaches its control N,
//! and exits by itself after two minutes. With `--second` it opens a second
//! window like it at the right, which gets the keyboard. With `--dialog` it
//! opens a colored dialog extending past the main window's right edge.

#[cfg(not(windows))]
fn main() {
    eprintln!("freefall-fixture is a Win32 app; it runs on Windows only");
    std::process::exit(2);
}

#[cfg(windows)]
fn main() {
    if let Err(e) = app::run() {
        eprintln!("fixture: {e}");
        std::process::exit(1);
    }
}

#[cfg(windows)]
mod app {
    use std::io::Write;

    use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, WPARAM};
    use windows::Win32::Graphics::Gdi::{COLOR_WINDOW, CreateSolidBrush, HBRUSH};
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::Input::KeyboardAndMouse::{SetFocus, VK_RETURN};
    use windows::Win32::UI::WindowsAndMessaging::{
        BN_CLICKED, BS_PUSHBUTTON, CreateWindowExW, DefWindowProcW, DispatchMessageW, ES_AUTOHSCROLL, ES_PASSWORD,
        GA_ROOT, GetAncestor, GetDlgCtrlID, GetDlgItem, GetMessageW, GetWindowTextW, HMENU, IDC_ARROW, KillTimer,
        LoadCursorW, MSG, PostQuitMessage, RegisterClassW, SW_SHOW, SetForegroundWindow, SetTimer,
        SetWindowDisplayAffinity, ShowWindow, TranslateMessage, WINDOW_DISPLAY_AFFINITY, WINDOW_EX_STYLE, WINDOW_STYLE,
        WM_COMMAND, WM_DESTROY, WM_KEYDOWN, WM_TIMER, WNDCLASSW, WS_BORDER, WS_CAPTION, WS_CHILD, WS_POPUP, WS_TABSTOP,
        WS_VISIBLE,
    };
    use windows::core::{PCWSTR, w};

    pub const NAME_ID: i32 = 1;
    pub const PASSWORD_ID: i32 = 2;
    pub const BUTTON_ID: i32 = 3;
    /// The fixture's secret: the test checks it never leaves the client.
    pub const SECRET: &str = "fixture-secret-7f3a";
    const LIFETIME_MS: u32 = 120_000;

    fn text(hwnd: HWND, id: i32) -> String {
        // SAFETY: a child of our own window; the buffer outlives the call.
        unsafe {
            let Ok(child) = GetDlgItem(Some(hwnd), id) else {
                return String::new();
            };
            let mut buf = [0u16; 512];
            let n = GetWindowTextW(child, &mut buf);
            String::from_utf16_lossy(&buf[..n.max(0) as usize])
        }
    }

    extern "system" fn wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
        match msg {
            WM_COMMAND
                if (wparam.0 & 0xFFFF) as i32 == BUTTON_ID && ((wparam.0 >> 16) & 0xFFFF) as u32 == BN_CLICKED =>
            {
                println!("pressed name={}", text(hwnd, NAME_ID));
                let _ = std::io::stdout().flush();
                LRESULT(0)
            }
            WM_TIMER => {
                // SAFETY: our own window and timer.
                unsafe {
                    let _ = KillTimer(Some(hwnd), 1);
                    PostQuitMessage(0);
                }
                LRESULT(0)
            }
            WM_DESTROY => {
                // SAFETY: ends this thread's message loop.
                unsafe { PostQuitMessage(0) };
                LRESULT(0)
            }
            // SAFETY: default handling for everything else.
            _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
        }
    }

    fn child(
        parent: HWND,
        class: PCWSTR,
        title: PCWSTR,
        style: u32,
        id: i32,
        rect: [i32; 4],
    ) -> windows::core::Result<HWND> {
        // SAFETY: a child window of our own top-level window.
        unsafe {
            CreateWindowExW(
                WINDOW_EX_STYLE(0),
                class,
                title,
                WS_CHILD | WS_VISIBLE | WINDOW_STYLE(style),
                rect[0],
                rect[1],
                rect[2],
                rect[3],
                Some(parent),
                Some(HMENU(id as isize as *mut _)),
                None,
                None,
            )
        }
    }

    fn window(title: PCWSTR, x: i32) -> windows::core::Result<HWND> {
        // SAFETY: a plain Win32 window of this thread.
        unsafe {
            let instance = GetModuleHandleW(None)?;
            let class = w!("FreefallFixture");
            let wc = WNDCLASSW {
                lpfnWndProc: Some(wndproc),
                hInstance: instance.into(),
                lpszClassName: class,
                hCursor: LoadCursorW(None, IDC_ARROW)?,
                hbrBackground: HBRUSH((COLOR_WINDOW.0 + 1) as isize as *mut _),
                ..Default::default()
            };
            RegisterClassW(&wc); // the second time it is there already
            let hwnd = CreateWindowExW(
                WINDOW_EX_STYLE(0),
                class,
                title,
                WS_POPUP | WS_BORDER | WS_VISIBLE,
                x,
                120,
                440,
                200,
                None,
                None,
                Some(instance.into()),
                None,
            )?;
            child(hwnd, w!("STATIC"), w!("Name"), 0, 100, [12, 16, 80, 20])?;
            child(
                hwnd,
                w!("EDIT"),
                w!(""),
                (WS_BORDER | WS_TABSTOP).0 | ES_AUTOHSCROLL as u32,
                NAME_ID,
                [100, 12, 300, 26],
            )?;
            child(hwnd, w!("STATIC"), w!("Password"), 0, 101, [12, 56, 80, 20])?;
            let secret: Vec<u16> = SECRET.encode_utf16().chain(Some(0)).collect();
            child(
                hwnd,
                w!("EDIT"),
                PCWSTR(secret.as_ptr()),
                (WS_BORDER | WS_TABSTOP).0 | (ES_PASSWORD | ES_AUTOHSCROLL) as u32,
                PASSWORD_ID,
                [100, 52, 300, 26],
            )?;
            child(
                hwnd,
                w!("BUTTON"),
                w!("Press me"),
                WS_TABSTOP.0 | BS_PUSHBUTTON as u32,
                BUTTON_ID,
                [100, 110, 140, 34],
            )?;
            let _ = ShowWindow(hwnd, SW_SHOW);
            Ok(hwnd)
        }
    }

    pub fn run() -> windows::core::Result<()> {
        let hwnd = window(w!("Freefall Fixture"), 120)?;
        if std::env::args().any(|a| a == "--dialog") {
            let instance = unsafe { GetModuleHandleW(None)? };
            let class = w!("FreefallFixtureDialog");
            let wc = WNDCLASSW {
                lpfnWndProc: Some(wndproc),
                hInstance: instance.into(),
                lpszClassName: class,
                hCursor: unsafe { LoadCursorW(None, IDC_ARROW)? },
                hbrBackground: unsafe { CreateSolidBrush(COLORREF(0x0032_96C8)) },
                ..Default::default()
            };
            unsafe { RegisterClassW(&wc) };
            let dialog = unsafe {
                CreateWindowExW(
                    WINDOW_EX_STYLE(0),
                    class,
                    w!("Fixture dialog"),
                    WS_POPUP | WS_CAPTION | WS_VISIBLE,
                    480,
                    160,
                    240,
                    140,
                    Some(hwnd),
                    None,
                    Some(instance.into()),
                    None,
                )?
            };
            let affinity = std::env::args().find_map(|a| a.strip_prefix("--affinity=")?.parse().ok());
            if let Some(n) = affinity {
                unsafe { SetWindowDisplayAffinity(dialog, WINDOW_DISPLAY_AFFINITY(n))? };
            }
        }
        if std::env::args().any(|a| a == "--second") {
            let second = window(w!("Freefall Fixture 2"), 600)?;
            // SAFETY: our own windows.
            unsafe {
                let _ = SetForegroundWindow(second);
                let _ = SetFocus(Some(GetDlgItem(Some(second), NAME_ID)?));
            }
        }
        // SAFETY: a timer of our own window and this thread's message loop.
        unsafe {
            SetTimer(Some(hwnd), 1, LIFETIME_MS, None);
            println!("ready pid={}", std::process::id());
            let _ = std::io::stdout().flush();
            let mut msg = MSG::default();
            // 0 is WM_QUIT and -1 an error: both end the loop (never spin on -1).
            while freefall_windows::hooks::pumped(GetMessageW(&mut msg, None, 0, 0).0)
                == freefall_windows::hooks::Pumped::Message
            {
                if msg.message == WM_KEYDOWN && msg.wParam.0 == VK_RETURN.0 as usize {
                    let mut title = [0u16; 64];
                    let n = GetWindowTextW(GetAncestor(msg.hwnd, GA_ROOT), &mut title);
                    let title = String::from_utf16_lossy(&title[..n.max(0) as usize]);
                    println!("return in {} of {title}", GetDlgCtrlID(msg.hwnd));
                    let _ = std::io::stdout().flush();
                }
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
        Ok(())
    }
}
