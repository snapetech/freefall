//! A window's own pixels without a capture item. Some Windows versions
//! (builds 20348 and 26100, not 26200) have none for an open menu, drop-down
//! list or dialog. `PrintWindow` has the window drawn into a bitmap of its
//! own, so nothing beside, under or over it is ever in the picture.

use std::ffi::c_void;

use windows::Win32::Foundation::{HWND, LPARAM, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BI_RGB, BITMAPINFO, BITMAPINFOHEADER, CreateCompatibleDC, CreateDIBSection, DIB_RGB_COLORS, DeleteDC, DeleteObject,
    GdiFlush, HBITMAP, HDC, MONITOR_DEFAULTTONEAREST, MonitorFromWindow, SelectObject,
};
use windows::Win32::Storage::Xps::{PRINT_WINDOW_FLAGS, PrintWindow};
use windows::Win32::UI::HiDpi::{GetDpiForMonitor, GetDpiForWindow, MDT_EFFECTIVE_DPI};
use windows::Win32::UI::WindowsAndMessaging::{
    GetWindowDisplayAffinity, GetWindowRect, IsWindowVisible, PW_RENDERFULLCONTENT, SMTO_ABORTIFHUNG,
    SendMessageTimeoutW, WDA_NONE, WM_NULL,
};

use crate::frame::{self, Bgra};

/// How long a window may take to answer before it is asked to draw itself:
/// `PrintWindow` has no time limit of its own.
const ANSWER_MS: u32 = 500;

struct Canvas {
    dc: HDC,
    bitmap: HBITMAP,
}

impl Drop for Canvas {
    fn drop(&mut self) {
        // SAFETY: both are ours. The context goes first, so the bitmap is no
        // longer selected when it is deleted.
        unsafe {
            let _ = DeleteDC(self.dc);
            let _ = DeleteObject(self.bitmap.into());
        }
    }
}

/// Whether the app lets this window be captured (`SetWindowDisplayAffinity`).
/// Windows promises black for a window that is kept out only to screen
/// captures, not to `PrintWindow`, so it is asked first. No answer is a no.
fn may_be_shown(h: HWND) -> bool {
    let mut affinity = u32::MAX;
    // SAFETY: a plain query on a window handle with an out parameter.
    unsafe { GetWindowDisplayAffinity(h, &mut affinity) }.is_ok() && affinity == WDA_NONE.0
}

/// The size at which the window draws itself, as a part of its size on screen.
/// Windows enlarges a window whose app knows nothing of display scaling, but
/// `PrintWindow` gets the app's own, smaller drawing.
fn drawn_scale(h: HWND) -> f64 {
    let (mut x, mut y) = (0u32, 0u32);
    // SAFETY: plain queries on a window handle with out parameters.
    unsafe {
        let own = GetDpiForWindow(h);
        let monitor = MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST);
        match GetDpiForMonitor(monitor, MDT_EFFECTIVE_DPI, &mut x, &mut y) {
            Ok(()) if own > 0 && x > 0 => own as f64 / x as f64,
            _ => 1.0,
        }
    }
}

/// The window's pixels inside `rect` (its visible bounds, global pixels).
/// None when it closed meanwhile (menus come and go between two reads), when
/// its app keeps it out of captures, or when it drew nothing: a drop shadow
/// must not black out what it lies over.
pub fn window(h: HWND, rect: [f64; 4]) -> Result<Option<Bgra>, String> {
    if !may_be_shown(h) {
        return Ok(None);
    }
    match draw(h, rect) {
        Ok(image) => Ok((!image.is_black()).then_some(image)),
        // SAFETY: a plain query; false for a handle that is gone.
        Err(_) if !unsafe { IsWindowVisible(h) }.as_bool() => Ok(None),
        Err(e) => Err(e),
    }
}

fn draw(h: HWND, rect: [f64; 4]) -> Result<Bgra, String> {
    // SAFETY: plain calls on a window handle, which fail when it is stale; the
    // bitmap is only read while `canvas` keeps it alive.
    unsafe {
        let mut r = RECT::default();
        GetWindowRect(h, &mut r).map_err(|e| format!("window bounds: {}", e.message()))?;
        let shown = [(r.right - r.left).max(0) as u32, (r.bottom - r.top).max(0) as u32];
        let scale = drawn_scale(h);
        let [width, height] = shown.map(|n| (n as f64 * scale).round() as i32);
        if !frame::has_pixels(width, height) {
            return Err("the window has no size".into());
        }
        if SendMessageTimeoutW(h, WM_NULL, WPARAM(0), LPARAM(0), SMTO_ABORTIFHUNG, ANSWER_MS, None).0 == 0 {
            return Err("the window does not answer".into());
        }
        let dc = CreateCompatibleDC(None);
        let mut canvas = Canvas {
            dc,
            bitmap: HBITMAP::default(),
        };
        let info = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: width,
                biHeight: -height, // top row first
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };
        let mut bits: *mut c_void = std::ptr::null_mut();
        canvas.bitmap = CreateDIBSection(Some(dc), &info, DIB_RGB_COLORS, &mut bits, None, 0)
            .map_err(|e| format!("bitmap: {}", e.message()))?;
        SelectObject(dc, canvas.bitmap.into());
        if !PrintWindow(h, dc, PRINT_WINDOW_FLAGS(PW_RENDERFULLCONTENT)).as_bool() {
            return Err("the window did not draw itself".into());
        }
        let _ = GdiFlush();
        let image = Bgra {
            width: width as u32,
            height: height as u32,
            data: std::slice::from_raw_parts(bits as *const u8, width as usize * height as usize * 4).to_vec(),
        };
        let image = frame::resize(image, shown[0], shown[1]);
        // The window's outer bounds include an invisible resize border.
        frame::crop(&image, [r.left as f64, r.top as f64], rect)
    }
}
