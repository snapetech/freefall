//! UI Automation on the bound target only: ElementFromHandleBuildCache on each
//! of the target's top-level windows with one cache request (control view,
//! subtree), then `uia::to_ax`. Field values are read afterwards for plain
//! text fields only; a password field, and anything under one, is never read.
//!
//! A Store app is read from its CoreWindow (winlist::owner), never from the
//! frame host that draws every Store app.
//!
//! Acting never touches the pointer: InvokePattern, TogglePattern,
//! SelectionItemPattern, ExpandCollapsePattern, ValuePattern.SetValue and
//! SetFocus on the element the session picked from the table, and as the last
//! press choice LegacyIAccessible DoDefaultAction (classic Win32 controls with
//! none of those patterns). One action is chosen in `uia::plan_act`; never a
//! password field.

use freefall_client_core::backend::{Accessibility, AxAction, Focus};
use freefall_client_core::privacy::{AxNode, TargetBinding};
use freefall_client_core::protocol::AxElement;
use windows::Win32::Foundation::{HWND, LPARAM, POINT, RECT, WPARAM};
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::System::Variant::VARIANT;
use windows::Win32::UI::Accessibility::{
    CUIAutomation, CUIAutomation8, ExpandCollapseState_Expanded, IUIAutomation, IUIAutomation2,
    IUIAutomationCacheRequest, IUIAutomationElement, IUIAutomationExpandCollapsePattern, IUIAutomationInvokePattern,
    IUIAutomationLegacyIAccessiblePattern, IUIAutomationScrollPattern, IUIAutomationSelectionItemPattern,
    IUIAutomationTogglePattern, IUIAutomationTreeWalker, IUIAutomationValuePattern, TreeScope_Descendants,
    TreeScope_Subtree, UIA_AutomationIdPropertyId, UIA_BoundingRectanglePropertyId, UIA_ClassNamePropertyId,
    UIA_ControlTypePropertyId, UIA_E_TIMEOUT, UIA_ExpandCollapsePatternId, UIA_HelpTextPropertyId, UIA_InvokePatternId,
    UIA_IsDialogPropertyId, UIA_IsEnabledPropertyId, UIA_IsPasswordPropertyId, UIA_LegacyIAccessiblePatternId,
    UIA_NamePropertyId, UIA_PROPERTY_ID, UIA_ProcessIdPropertyId, UIA_ScrollPatternId,
    UIA_SelectionItemIsSelectedPropertyId, UIA_SelectionItemPatternId, UIA_TogglePatternId,
    UIA_ToggleToggleStatePropertyId, UIA_ValuePatternId, UIA_WindowIsModalPropertyId,
};
use windows::Win32::UI::Input::KeyboardAndMouse::IsWindowEnabled;
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, GWL_STYLE, GetWindowLongPtrW, GetWindowRect, IsWindowVisible, SMTO_NORMAL, SendMessageTimeoutW,
    WM_GETTEXT, WM_GETTEXTLENGTH,
};
use windows::core::{BOOL, BSTR, Interface};

use super::probe;
use crate::surface::{self, Axis, Gesture};
use crate::uia::{self, FocusNode, Patterns, UiaAct, UiaElement, property};
use crate::winlist;

// The pure module's ids are the SDK's: checked when this compiles for Windows.
const _: () = {
    assert!(UIA_ToggleToggleStatePropertyId.0 == property::TOGGLE_STATE);
    assert!(UIA_SelectionItemIsSelectedPropertyId.0 == property::IS_SELECTED);
    assert!(UIA_BoundingRectanglePropertyId.0 == property::BOUNDING_RECTANGLE);
    assert!(UIA_ProcessIdPropertyId.0 == property::PROCESS_ID);
    assert!(UIA_ControlTypePropertyId.0 == property::CONTROL_TYPE);
    assert!(UIA_NamePropertyId.0 == property::NAME);
    assert!(UIA_IsEnabledPropertyId.0 == property::IS_ENABLED);
    assert!(UIA_AutomationIdPropertyId.0 == property::AUTOMATION_ID);
    assert!(UIA_HelpTextPropertyId.0 == property::HELP_TEXT);
    assert!(UIA_IsPasswordPropertyId.0 == property::IS_PASSWORD);
    assert!(UIA_ClassNamePropertyId.0 == property::CLASS_NAME);
    assert!(UIA_WindowIsModalPropertyId.0 == property::WINDOW_IS_MODAL);
    assert!(UIA_IsDialogPropertyId.0 == property::IS_DIALOG);
};

/// Bounds of one read, so a huge app cannot stall the session.
const MAX_NODES: usize = 3000;
const MAX_DEPTH: usize = 40;
const CLOSED_LIST_DEPTH: usize = 4;

/// How long a press waits for a slow click; the brain gives a command 30 s.
const CLICK_WAIT: std::time::Duration = std::time::Duration::from_secs(20);

/// Presses a Windows Forms button with a posted click; None for anything else.
/// Such a button answers UI Automation only when its click code is over. If that
/// shows a dialog, the call waits for the dialog to close and UI Automation reads
/// nothing of the app until then. The same click as a message leaves both free.
/// A button that is off, or behind the dialog of its own window, is left to UI
/// Automation, which refuses it; the message would press it.
/// An error that says "click sent" must not lead to a second press: the brain
/// stops the task at it.
fn click_forms_button(live: &IUIAutomationElement) -> Option<Result<(), String>> {
    use std::time::{Duration, Instant};

    use windows::Win32::Foundation::{LPARAM, WPARAM};
    use windows::Win32::UI::Input::KeyboardAndMouse::IsWindowEnabled;
    use windows::Win32::UI::WindowsAndMessaging::{
        BM_CLICK, GA_ROOT, GetAncestor, GetClassNameW, IsWindow, PostMessageW, SMTO_NORMAL, SendMessageTimeoutW,
        WM_NULL,
    };
    // SAFETY: a property read on a live element, a class name into our buffer,
    // and messages without pointers to the element's own window.
    unsafe {
        let hwnd = live.CurrentNativeWindowHandle().ok().filter(|h| !h.is_invalid())?;
        let mut class = [0u16; 64];
        let n = GetClassNameW(hwnd, &mut class) as usize;
        let class = String::from_utf16_lossy(&class[..n]).to_ascii_lowercase();
        let on = IsWindowEnabled(hwnd).as_bool() && IsWindowEnabled(GetAncestor(hwnd, GA_ROOT)).as_bool();
        if !class.starts_with("windowsforms10.button.") || !on {
            return None;
        }
        if let Err(e) = PostMessageW(Some(hwnd), BM_CLICK, WPARAM(0), LPARAM(0)) {
            return Some(Err(err("act")(e)));
        }
        // Until the app answers again, so the next picture shows what a slow
        // click did; an open dialog answers at once. Twice, because an app that
        // was busy answers the first before it gets to the click. No answer from
        // a button that is gone is fine: the click closed its window.
        let end = Instant::now() + CLICK_WAIT;
        for _ in 0..2 {
            std::thread::sleep(Duration::from_millis(30));
            let left = end.saturating_duration_since(Instant::now()).as_millis() as u32;
            if SendMessageTimeoutW(hwnd, WM_NULL, WPARAM(0), LPARAM(0), SMTO_NORMAL, left.max(1), None).0 == 0 {
                if IsWindow(Some(hwnd)).as_bool() {
                    let s = CLICK_WAIT.as_secs();
                    return Some(Err(format!(
                        "click sent, effect unknown: the app has not answered for {s} seconds"
                    )));
                }
                break;
            }
        }
        Some(Ok(()))
    }
}

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("uia: {what}: {e}")
}

/// Every child window inside a window.
fn children(h: HWND) -> Vec<HWND> {
    unsafe extern "system" fn collect(h: HWND, lparam: LPARAM) -> BOOL {
        // SAFETY: lparam is the &mut Vec<HWND> passed to EnumChildWindows below.
        unsafe { &mut *(lparam.0 as *mut Vec<HWND>) }.push(h);
        BOOL(1)
    }
    let mut out = Vec::new();
    // SAFETY: the callback only pushes into `out`, which outlives the call.
    let _ = unsafe { EnumChildWindows(Some(h), Some(collect), LPARAM(&mut out as *mut Vec<HWND> as isize)) };
    out
}

/// A visible, enabled classic edit box. Password and read-only controls are
/// kept on the UIA path, where its existing checks reject or handle them.
fn is_edit(h: HWND) -> bool {
    let class = probe::class_name(h).to_ascii_lowercase();
    if class != "edit" && !class.starts_with("windowsforms10.edit.") {
        return false;
    }
    const PASSWORD_OR_READONLY: u32 = 0x0020 | 0x0800;
    // SAFETY: read-only queries on a window handle; a stale handle fails harmlessly.
    unsafe {
        let style = GetWindowLongPtrW(h, GWL_STYLE) as u32;
        style & PASSWORD_OR_READONLY == 0 && IsWindowVisible(h).as_bool() && IsWindowEnabled(h).as_bool()
    }
}

fn rect(h: HWND) -> Option<RECT> {
    let mut r = RECT::default();
    // SAFETY: valid out pointer; a stale handle fails.
    unsafe { GetWindowRect(h, &mut r) }.is_ok().then_some(r)
}

/// The classic edit box inside a field, editable drop-down or number box.
unsafe fn edit_box(e: &IUIAutomationElement, target: TargetBinding) -> Option<HWND> {
    // SAFETY: property reads on a live element and plain window queries.
    unsafe {
        if let Some(at) = e.CurrentNativeWindowHandle().ok().filter(|h| !h.is_invalid()) {
            if is_edit(at) {
                return Some(at);
            }
            let boxes: Vec<HWND> = children(at).into_iter().filter(|h| is_edit(*h)).collect();
            return (boxes.len() == 1).then(|| boxes[0]);
        }
        // File Explorer's rename box may not name its native window: find the
        // single visible edit child at the exact screen rectangle in the app.
        let r = e.CurrentBoundingRectangle().ok()?;
        let near = |a: i32, b: i32| (a - b).abs() <= 3;
        probe::raw_windows()
            .into_iter()
            .filter(|w| w.pid == target.pid && w.on_screen())
            .flat_map(|w| children(probe::hwnd(w.hwnd)))
            .find(|h| {
                is_edit(*h)
                    && rect(*h).is_some_and(|b| {
                        near(b.left, r.left) && near(b.top, r.top) && near(b.right, r.right) && near(b.bottom, r.bottom)
                    })
            })
    }
}

/// Replace text through the classic edit control's normal edit messages, so
/// the owning program receives the same notifications as keyboard typing.
unsafe fn replace_text(hwnd: HWND, text: &str) -> Result<(), String> {
    const EM_SETSEL: u32 = 0x00B1;
    const EM_REPLACESEL: u32 = 0x00C2;
    const WAIT_MS: u32 = 20_000;
    const MAX_READ_UNITS: usize = 1_000_000;
    let send = |message, w: usize, l: isize| {
        let mut answer = 0;
        // SAFETY: Windows copies the text between processes; buffers live until the call returns.
        let sent = unsafe {
            SendMessageTimeoutW(
                hwnd,
                message,
                WPARAM(w),
                LPARAM(l),
                SMTO_NORMAL,
                WAIT_MS,
                Some(&mut answer),
            )
        };
        (sent.0 != 0).then_some(answer)
    };
    let shown = || {
        let n = send(WM_GETTEXTLENGTH, 0, 0)?;
        if n > MAX_READ_UNITS {
            return None;
        }
        let mut buf = vec![0u16; n + 1];
        let written = send(WM_GETTEXT, buf.len(), buf.as_mut_ptr() as isize)?;
        Some(String::from_utf16_lossy(&buf[..written.min(buf.len())]))
    };
    let before = shown().ok_or("uia: act: the app does not answer")?;
    let (from, to, new) = match text.strip_prefix(before.as_str()) {
        Some(new) => {
            let end = before.encode_utf16().count();
            (end, end as isize, new)
        }
        None => (0, -1, text),
    };
    let units: Vec<u16> = new.encode_utf16().chain([0]).collect();
    if send(EM_SETSEL, from, to).is_none() {
        return Err("uia: act: the app does not answer".into());
    }
    if send(EM_REPLACESEL, 1, units.as_ptr() as isize).is_none() {
        return Err("text sent, effect unknown: the app has not answered for 20 seconds".into());
    }
    uia::took_text(&before, text, &shown().unwrap_or_else(|| text.into()))
}

/// A cached boolean property; false when it is not cached, not supported or
/// not a boolean.
unsafe fn cached_bool(e: &IUIAutomationElement, id: i32) -> bool {
    // SAFETY: a cached read on an element from this thread's UIA client.
    unsafe { e.GetCachedPropertyValue(UIA_PROPERTY_ID(id)) }
        .ok()
        .and_then(|v| bool::try_from(&v).ok())
        .unwrap_or(false)
}

/// A cached property of a pattern; None when the element does not have it.
/// Without the flag Windows answers with a default, which reads as "off".
unsafe fn cached_state<T: for<'a> TryFrom<&'a windows::Win32::System::Variant::VARIANT>>(
    e: &IUIAutomationElement,
    id: i32,
) -> Option<T> {
    // SAFETY: a cached read on an element from this thread's UIA client.
    unsafe { e.GetCachedPropertyValueEx(UIA_PROPERTY_ID(id), true) }
        .ok()
        .and_then(|v| T::try_from(&v).ok())
}

pub struct WinAx {
    /// Background mode (#747) also refuses explicit focus actions in plan_act.
    background: bool,
    uia: IUIAutomation,
    cache: IUIAutomationCacheRequest,
    /// Live elements of the last read, indexed by `UiaElement::handle`.
    store: Vec<IUIAutomationElement>,
    last: Vec<UiaElement>,
    /// The last tree left something out at MAX_NODES or MAX_DEPTH.
    cut: bool,
}

impl WinAx {
    pub fn new(background: bool) -> Result<WinAx, String> {
        // SAFETY: COM is initialized (MTA) by win::init.
        unsafe {
            // UIA normally focuses the element before actions such as SetValue and Invoke.
            // CUIAutomation8 exposes IUIAutomation2 so Background can opt out (#747).
            let class = if background { &CUIAutomation8 } else { &CUIAutomation };
            let uia: IUIAutomation =
                CoCreateInstance(class, None, CLSCTX_INPROC_SERVER).map_err(err("CUIAutomation"))?;
            if background {
                let options = uia.cast::<IUIAutomation2>().map_err(err("IUIAutomation2"))?;
                options.SetAutoSetFocus(false).map_err(err("disable UIA auto-focus"))?;
                if options.AutoSetFocus().map_err(err("read UIA auto-focus"))?.as_bool() {
                    return Err("uia: automatic focus is still enabled in background mode".into());
                }
            }
            let cache = uia.CreateCacheRequest().map_err(err("cache request"))?;
            for id in property::CACHED {
                cache.AddProperty(UIA_PROPERTY_ID(id)).map_err(err("cache property"))?;
            }
            for id in property::DIALOG.into_iter().chain(property::STATE) {
                // An older system refuses IsDialog: the others still tell a dialog.
                let _ = cache.AddProperty(UIA_PROPERTY_ID(id));
            }
            cache.SetTreeScope(TreeScope_Subtree).map_err(err("tree scope"))?;
            cache
                .SetTreeFilter(&uia.ControlViewCondition().map_err(err("control view"))?)
                .map_err(err("tree filter"))?;
            Ok(WinAx {
                background,
                uia,
                cache,
                store: Vec::new(),
                last: Vec::new(),
                cut: false,
            })
        }
    }

    /// One cached element to the pure struct; its value read only when allowed.
    /// `top_window`: the window whose tree this is.
    fn read(
        &mut self,
        e: &IUIAutomationElement,
        top_window: isize,
        under_password: bool,
        depth: usize,
    ) -> Result<UiaElement, String> {
        // SAFETY: cached reads on an element from this thread's UIA client.
        unsafe {
            let control_type = e.CachedControlType().map(|c| c.0).unwrap_or(0); // unknown: "group", never listed as a control
            let is_password = e.CachedIsPassword().map(|b| b.as_bool()).unwrap_or(true); // unknown: treat as secret
            let r = e.CachedBoundingRectangle().unwrap_or_default();
            let mut out = UiaElement {
                handle: self.store.len(),
                control_type,
                name: e.CachedName().map(|s| s.to_string()).unwrap_or_default(),
                automation_id: e.CachedAutomationId().map(|s| s.to_string()).unwrap_or_default(),
                help_text: e.CachedHelpText().map(|s| s.to_string()).unwrap_or_default(),
                is_enabled: e.CachedIsEnabled().map(|b| b.as_bool()).unwrap_or(false),
                is_password,
                process_id: e.CachedProcessId().unwrap_or(0) as u32,
                top_window,
                class_name: e.CachedClassName().map(|s| s.to_string()).unwrap_or_default(),
                is_dialog: cached_bool(e, property::IS_DIALOG),
                is_modal: cached_bool(e, property::WINDOW_IS_MODAL),
                toggle: cached_state(e, property::TOGGLE_STATE),
                selected: cached_state(e, property::IS_SELECTED),
                // Screen rect for now; mapped to frame pixels by `tree`.
                rect: [
                    r.left as i64,
                    r.top as i64,
                    (r.right - r.left) as i64,
                    (r.bottom - r.top) as i64,
                ],
                ..Default::default()
            };
            self.store.push(e.clone());
            if uia::reads_value(control_type, is_password, under_password)
                && let Ok(p) = e.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                && let Ok(v) = p.CurrentValue()
            {
                out.value = Some(uia::clip_value(&v.to_string()));
            }
            if let Ok(children) = e.GetCachedChildren() {
                let n = children.Length().unwrap_or(0);
                for i in 0..n {
                    if depth >= MAX_DEPTH || self.store.len() >= MAX_NODES {
                        self.cut = true;
                        break;
                    }
                    if let Ok(c) = children.GetElement(i) {
                        let child = self.read(&c, top_window, under_password || is_password, depth + 1)?;
                        out.children.push(child);
                    }
                }
            }
            uia::name_list_arrow(&mut out);
            Ok(out)
        }
    }

    fn patterns(e: &IUIAutomationElement) -> Patterns {
        // SAFETY: pattern queries on a live element; failures mean "not supported".
        unsafe {
            Patterns {
                invoke: e
                    .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                    .is_ok(),
                toggle: e
                    .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                    .is_ok(),
                selection_item: e
                    .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                    .is_ok(),
                expand_collapse: e
                    .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                    .is_ok(),
                value: e
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .is_ok(),
                default_action: e
                    .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                    .and_then(|p| p.CurrentDefaultAction())
                    .is_ok_and(|a| !a.is_empty()),
            }
        }
    }
}

/// Perform one selected UIA action on a live element of the bound target.
unsafe fn perform(live: &IUIAutomationElement, act: &UiaAct) -> windows::core::Result<()> {
    // SAFETY: the caller has located this live element in the bound target.
    unsafe {
        match act {
            UiaAct::Invoke => live
                .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                .and_then(|p| p.Invoke()),
            UiaAct::Toggle => live
                .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                .and_then(|p| p.Toggle()),
            UiaAct::Select => live
                .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                .and_then(|p| p.Select()),
            UiaAct::Expand => live
                .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                .and_then(|p| p.Expand()),
            UiaAct::Collapse => live
                .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                .and_then(|p| p.Collapse()),
            UiaAct::DefaultAction => live
                .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                .and_then(|p| p.DoDefaultAction()),
            UiaAct::Focus => live.SetFocus(),
            UiaAct::SetValue(value) => live
                .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                .and_then(|p| p.SetValue(&BSTR::from(value.as_str()))),
        }
    }
}

/// UIA control at a screen point. Used only when a Windows Background app
/// advertises XAML and ignores the window messages that normally handle input.
pub struct AtPoint {
    uia: IUIAutomation,
    walker: IUIAutomationTreeWalker,
}

impl AtPoint {
    pub fn new() -> Result<AtPoint, String> {
        // SAFETY: COM is initialized by win::init on the calling thread.
        unsafe {
            let uia: IUIAutomation =
                CoCreateInstance(&CUIAutomation8, None, CLSCTX_INPROC_SERVER).map_err(err("CUIAutomation8"))?;
            uia.cast::<IUIAutomation2>()
                .and_then(|options| options.SetAutoSetFocus(false))
                .map_err(err("SetAutoSetFocus"))?;
            let walker = uia.ControlViewWalker().map_err(err("walker"))?;
            Ok(AtPoint { uia, walker })
        }
    }

    /// Perform a supported click or scroll under the point. `None` means the
    /// surface is not XAML or exposes no UIA action, so the caller may use the
    /// ordinary posted window messages.
    pub fn act(&self, gesture: Gesture, target: TargetBinding) -> Result<Option<&'static str>, String> {
        if probe::start_time(target.pid) != Some(target.start_time) {
            return Err("off_target_window".into());
        }
        let (x, y) = gesture.point();
        let point = POINT {
            x: x.floor() as i32,
            y: y.floor() as i32,
        };
        // SAFETY: UIA reads and actions are limited to the target process.
        unsafe {
            let Ok(innermost) = self.uia.ElementFromPoint(point) else {
                return Ok(None);
            };
            if !innermost
                .CurrentFrameworkId()
                .is_ok_and(|framework| framework == surface::FRAMEWORK)
            {
                return Ok(None);
            }
            if innermost.CurrentProcessId().unwrap_or(0) as u32 != target.pid {
                return Err("off_target_window".into());
            }
            let mut next = Some(innermost);
            for _ in 0..MAX_DEPTH {
                let Some(element) = next else { break };
                if element.CurrentProcessId().unwrap_or(0) as u32 != target.pid {
                    break;
                }
                let bounds = element.CurrentBoundingRectangle().map_err(err("rectangle"))?;
                let rect = [
                    bounds.left,
                    bounds.top,
                    bounds.right - bounds.left,
                    bounds.bottom - bounds.top,
                ]
                .map(f64::from);
                if !surface::covers(rect, point.x as f64, point.y as f64) {
                    break;
                }
                if probe::start_time(target.pid) != Some(target.start_time) {
                    return Err("off_target_window".into());
                }
                let done = match gesture {
                    Gesture::Click { .. } if self.shows_in_closed_list(&element) => None,
                    Gesture::Click { .. } => self.click(&element)?,
                    Gesture::Scroll { dx, dy, .. } => Self::scroll(&element, rect, dx, dy)?,
                    Gesture::Other { .. } => {
                        return Err(surface::refused(
                            "only a plain left click or a scroll works by position there",
                        ));
                    }
                };
                if done.is_some() {
                    return Ok(done);
                }
                next = self.walker.GetParentElement(&element).ok();
            }
        }
        Err(surface::refused(match gesture {
            Gesture::Scroll { .. } => "nothing at that point scrolls that way",
            _ => "there is no control at that point",
        }))
    }

    /// The visible entry of a closed drop-down belongs to the drop-down;
    /// selecting that entry again would not open it.
    unsafe fn shows_in_closed_list(&self, element: &IUIAutomationElement) -> bool {
        // SAFETY: only UIA property reads on live elements.
        unsafe {
            if !element
                .CurrentControlType()
                .is_ok_and(|control_type| control_type.0 == uia::control::LIST_ITEM)
            {
                return false;
            }
            let ancestors = std::iter::successors(self.walker.GetParentElement(element).ok(), |element| {
                self.walker.GetParentElement(element).ok()
            });
            ancestors
                .take(CLOSED_LIST_DEPTH)
                .find(|parent| {
                    parent
                        .CurrentControlType()
                        .is_ok_and(|t| t.0 == uia::control::COMBO_BOX)
                })
                .is_some_and(|list| !Self::expanded(&list))
        }
    }

    unsafe fn expanded(element: &IUIAutomationElement) -> bool {
        // SAFETY: only a UIA property read on a live element.
        unsafe {
            element
                .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                .and_then(|pattern| pattern.CurrentExpandCollapseState())
                .is_ok_and(|state| state == ExpandCollapseState_Expanded)
        }
    }

    /// None: this element has no useful click action, so try its parent.
    unsafe fn click(&self, element: &IUIAutomationElement) -> Result<Option<&'static str>, String> {
        // SAFETY: UIA reads and one action on a live element of the target.
        unsafe {
            let control_type = element.CurrentControlType().map(|t| t.0).unwrap_or(0);
            if !surface::is_control(control_type) {
                return Ok(None);
            }
            let ancestors = std::iter::successors(self.walker.GetParentElement(element).ok(), |parent| {
                self.walker.GetParentElement(parent).ok()
            });
            let in_password = ancestors
                .take(MAX_DEPTH)
                .any(|parent| parent.CurrentIsPassword().map(|flag| flag.as_bool()).unwrap_or(true));
            let is_password = element.CurrentIsPassword().map(|flag| flag.as_bool()).unwrap_or(true);
            let found = UiaElement {
                control_type,
                is_enabled: element.CurrentIsEnabled().is_ok_and(|flag| flag.as_bool()),
                is_password: is_password || in_password,
                patterns: WinAx::patterns(element),
                ..Default::default()
            };
            let act = surface::click(&found, Self::expanded(element))?;
            perform(element, &act).map_err(|error| {
                if error.code().0 as u32 == UIA_E_TIMEOUT {
                    "click sent, effect unknown: the app has not answered for 20 seconds".into()
                } else {
                    err("click")(error)
                }
            })?;
            Ok(Some(act.via()))
        }
    }

    /// None: this element cannot scroll in that direction, so try its parent.
    unsafe fn scroll(
        element: &IUIAutomationElement,
        rect: [f64; 4],
        dx: i64,
        dy: i64,
    ) -> Result<Option<&'static str>, String> {
        // SAFETY: UIA reads and one action on a live element of the target.
        unsafe {
            let Ok(pattern) = element.GetCurrentPatternAs::<IUIAutomationScrollPattern>(UIA_ScrollPatternId) else {
                return Ok(None);
            };
            let horizontal = Axis {
                scrollable: pattern.CurrentHorizontallyScrollable().is_ok_and(|flag| flag.as_bool()),
                percent: pattern.CurrentHorizontalScrollPercent().unwrap_or(surface::NO_SCROLL),
                view_size: pattern.CurrentHorizontalViewSize().unwrap_or(0.0),
                length: rect[2],
            };
            let vertical = Axis {
                scrollable: pattern.CurrentVerticallyScrollable().is_ok_and(|flag| flag.as_bool()),
                percent: pattern.CurrentVerticalScrollPercent().unwrap_or(surface::NO_SCROLL),
                view_size: pattern.CurrentVerticalViewSize().unwrap_or(0.0),
                length: rect[3],
            };
            let Some((horizontal, vertical)) = surface::scroll(horizontal, vertical, dx, dy) else {
                return Ok(None);
            };
            pattern.SetScrollPercent(horizontal, vertical).map_err(err("scroll"))?;
            Ok(Some("ax-value"))
        }
    }
}

fn map_rects(e: &mut UiaElement, region: [f64; 4], frame: [u32; 2]) {
    let r = e.rect;
    e.rect = uia::frame_rect([r[0] as f64, r[1] as f64, r[2] as f64, r[3] as f64], region, frame);
    for c in &mut e.children {
        map_rects(c, region, frame);
    }
}

impl Accessibility for WinAx {
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.store.clear();
        self.last.clear();
        self.cut = false;
        if probe::start_time(target.pid) != Some(target.start_time) {
            return Err("uia: the target app exited".into());
        }
        // Only the target's own top-level windows: no other process is read.
        // File Explorer's desktop and taskbars are left out (winlist::ax_windows).
        let windows = probe::windows();
        let classes: Vec<(isize, String)> = winlist::paint_order(&windows, target)
            .into_iter()
            .rev()
            .map(|(hwnd, _)| (hwnd, probe::class_name(probe::hwnd(hwnd))))
            .collect();
        let classes: Vec<(isize, &str)> = classes.iter().map(|(h, c)| (*h, c.as_str())).collect();
        for hwnd in winlist::ax_windows(&classes) {
            // A Store app is read from its CoreWindow: the frame around it
            // belongs to the frame host, and to_ax drops other processes' nodes.
            let (pid, root) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid {
                continue; // changed owner between the list and the read
            }
            // SAFETY: a window of the target, checked just above.
            let root = match unsafe { self.uia.ElementFromHandleBuildCache(probe::hwnd(root), &self.cache) } {
                Ok(r) => r,
                Err(_) => continue, // closed between the list and the read
            };
            let mut e = self.read(&root, hwnd, false, 0)?;
            map_rects(&mut e, region, frame);
            self.last.push(e);
        }
        let start = probe::memo_start_time();
        Ok(self.last.iter().map(|e| uia::to_ax(e, &start)).collect())
    }

    fn cut_short(&self) -> bool {
        self.cut
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        let start = probe::memo_start_time();
        let found = uia::locate(&self.last, element, &start, target)
            .ok_or("stale_target")?
            .clone();
        let live = self.store.get(found.handle).ok_or("stale_target")?.clone();
        let mut e = found;
        e.patterns = Self::patterns(&live);
        // The current text, to append to (never read for a password field:
        // plan_act refuses those before anything is read or written).
        let current = if matches!(action, AxAction::Insert(_)) && !e.is_password {
            // SAFETY: ValuePattern on a live, non-password element of the target.
            unsafe {
                let p = live
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .ok();
                if let Some(p) = &p
                    && p.CurrentIsReadOnly().map(|b| b.as_bool()).unwrap_or(true)
                {
                    return Err("bad_command: the field is read-only".into());
                }
                p.and_then(|p| p.CurrentValue().ok()).map(|v| v.to_string())
            }
        } else {
            None
        };
        let act = uia::plan_act(&e, action, current.as_deref(), self.background)?;
        if let UiaAct::SetValue(text) = &act {
            // The native handle is rechecked against the bound process before
            // sending any edit messages. UIA's password and read-only refusals
            // have already run above in `plan_act`.
            let field = unsafe { edit_box(&live, target) }.filter(|h| probe::pid_of(*h) == target.pid);
            if let Some(field) = field {
                // SAFETY: `field` is a live visible edit control owned by the
                // same target process and passed the UIA privacy checks.
                return unsafe { replace_text(field, text) }.map(|()| act.via());
            }
        }
        if matches!(act, UiaAct::Invoke | UiaAct::DefaultAction)
            && let Some(clicked) = click_forms_button(&live)
        {
            return clicked.map(|()| act.via());
        }
        // SAFETY: pattern calls on a live element of the bound target.
        unsafe { perform(&live, &act) }.map_err(err("act"))?;
        Ok(act.via())
    }

    fn focus(&mut self, target: TargetBinding) -> Option<Focus> {
        if probe::start_time(target.pid) != Some(target.start_time) {
            return None;
        }
        // SAFETY: live reads on this thread's UIA client. Only elements of the
        // target process are read; the walk stops at another process.
        unsafe {
            let own = |e: &IUIAutomationElement| e.CurrentProcessId().is_ok_and(|p| p as u32 == target.pid);
            let flag = |e: &IUIAutomationElement, id: i32| {
                e.GetCurrentPropertyValue(UIA_PROPERTY_ID(id))
                    .ok()
                    .and_then(|v| bool::try_from(&v).ok())
                    .unwrap_or(false)
            };
            let node = |e: &IUIAutomationElement| FocusNode {
                control_type: e.CurrentControlType().map(|c| c.0).unwrap_or(0),
                name: e.CurrentName().map(|s| s.to_string()).unwrap_or_default(),
                help_text: e.CurrentHelpText().map(|s| s.to_string()).unwrap_or_default(),
                class_name: e.CurrentClassName().map(|s| s.to_string()).unwrap_or_default(),
                is_password: e.CurrentIsPassword().map(|b| b.as_bool()).unwrap_or(true),
                is_dialog: flag(e, property::IS_DIALOG),
                has_text_pattern: flag(e, uia::IS_TEXT_PATTERN_AVAILABLE),
            };
            let focused = self.uia.GetFocusedElement().ok()?;
            if !own(&focused) {
                return None;
            }
            let walker = self.uia.ControlViewWalker().ok()?;
            let mut above: Vec<IUIAutomationElement> = Vec::new();
            let mut parent = walker.GetParentElement(&focused).ok();
            while let Some(p) = parent {
                if above.len() >= uia::FOCUS_DEPTH || !own(&p) {
                    break;
                }
                parent = walker.GetParentElement(&p).ok();
                above.push(p);
            }
            let nodes: Vec<FocusNode> = above.iter().map(node).collect();
            let mut texts = Vec::new();
            if let Some(i) = uia::dialog_around(&nodes)
                && let Ok(is_text) = self
                    .uia
                    .CreatePropertyCondition(UIA_ControlTypePropertyId, &VARIANT::from(uia::control::TEXT))
                && let Ok(found) = above[i].FindAll(TreeScope_Descendants, &is_text)
            {
                for k in 0..found.Length().unwrap_or(0).min(uia::DIALOG_NODES as i32) {
                    if let Ok(text) = found.GetElement(k)
                        && own(&text)
                        && !text.CurrentIsPassword().map(|b| b.as_bool()).unwrap_or(true)
                        && let Ok(name) = text.CurrentName()
                    {
                        texts.push(name.to_string());
                    }
                }
            }
            Some(uia::focus_report(&node(&focused), &nodes, &texts))
        }
    }

    fn focused(&mut self, target: TargetBinding) -> Option<Vec<i32>> {
        use windows::Win32::System::Com::CoTaskMemFree;
        use windows::Win32::System::Ole::SafeArrayDestroy;
        use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;
        if probe::start_time(target.pid) != Some(target.start_time) {
            return None;
        }
        // SAFETY: only read the focused element while the bound app is in
        // front; copy and free the SAFEARRAY and native runtime-id buffer.
        unsafe {
            if probe::owner_of(GetForegroundWindow()).0 != target.pid {
                return None;
            }
            let element = self.uia.GetFocusedElement().ok()?;
            if element.CurrentProcessId().ok()? as u32 != target.pid {
                return None;
            }
            let ids = element.GetRuntimeId().ok()?;
            let mut native = std::ptr::null_mut();
            let length = self.uia.IntSafeArrayToNativeArray(ids, &mut native);
            let _ = SafeArrayDestroy(ids);
            let length = match length.ok().and_then(|n| usize::try_from(n).ok()) {
                Some(length) if length > 0 && !native.is_null() => length,
                _ => {
                    if !native.is_null() {
                        CoTaskMemFree(Some(native as *const _));
                    }
                    return None;
                }
            };
            let identity = std::slice::from_raw_parts(native, length).to_vec();
            CoTaskMemFree(Some(native as *const _));
            (probe::start_time(target.pid) == Some(target.start_time) && !identity.is_empty()).then_some(identity)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::WinAx;
    use windows::Win32::System::Com::{COINIT_MULTITHREADED, CoInitializeEx, CoUninitialize};
    use windows::Win32::UI::Accessibility::IUIAutomation2;
    use windows::core::Interface;

    #[test]
    fn background_disables_automatic_focus_before_pattern_actions() {
        // No desktop observation or input. Inspect the actual client used by WinAx.
        // SAFETY: initialize COM on this test thread and release the client before teardown.
        unsafe {
            CoInitializeEx(None, COINIT_MULTITHREADED).ok().unwrap();
            let ax = WinAx::new(true).unwrap();
            let client = ax.uia.cast::<IUIAutomation2>().unwrap();
            assert!(!client.AutoSetFocus().unwrap().as_bool());
            drop(client);
            drop(ax);
            CoUninitialize();
        }
    }
}
