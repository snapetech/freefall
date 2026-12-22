//! UI Automation elements to the core's normalized accessibility nodes. Pure:
//! the real backend reads these fields with IUIAutomation (cached properties,
//! a cache request scoped to the target's top-level windows) and hands them
//! here, so the mapping and the privacy rules are tested on any OS.

use freefall_client_core::backend::{AxAction, Focus};
use freefall_client_core::privacy::{AxNode, TargetBinding};
use freefall_client_core::protocol::AxElement;

/// UIA_*ControlTypeId values.
pub mod control {
    pub const BUTTON: i32 = 50000;
    pub const CHECK_BOX: i32 = 50002;
    pub const COMBO_BOX: i32 = 50003;
    pub const EDIT: i32 = 50004;
    pub const HYPERLINK: i32 = 50005;
    pub const IMAGE: i32 = 50006;
    pub const LIST_ITEM: i32 = 50007;
    pub const MENU_ITEM: i32 = 50011;
    pub const RADIO_BUTTON: i32 = 50013;
    pub const SLIDER: i32 = 50015;
    pub const SPINNER: i32 = 50016;
    pub const TAB_ITEM: i32 = 50019;
    pub const TEXT: i32 = 50020;
    pub const TREE_ITEM: i32 = 50024;
    pub const DATA_ITEM: i32 = 50029;
    pub const DOCUMENT: i32 = 50030;
    pub const SPLIT_BUTTON: i32 = 50031;
    pub const WINDOW: i32 = 50032;
}

pub fn role(control_type: i32) -> &'static str {
    use control::*;
    match control_type {
        BUTTON | SPLIT_BUTTON => "button",
        EDIT => "field",
        DOCUMENT => "document", // a whole page or document: not a text field for the focus floor
        HYPERLINK => "link",
        TAB_ITEM => "tab",
        MENU_ITEM => "menuitem",
        DATA_ITEM => "cell",
        LIST_ITEM | TREE_ITEM => "row",
        CHECK_BOX => "checkbox",
        RADIO_BUTTON => "radio",
        COMBO_BOX => "combobox",
        SLIDER | SPINNER => "slider",
        TEXT => "text",
        IMAGE => "image",
        WINDOW => "window",
        _ => "group",
    }
}

/// UIA_*PropertyId values the backend's one cache request holds. The value
/// (ValuePattern.Value) is deliberately not cached: it is read afterwards for
/// text fields only, and never for a password field or anything under it.
pub mod property {
    pub const BOUNDING_RECTANGLE: i32 = 30001;
    pub const PROCESS_ID: i32 = 30002;
    pub const CONTROL_TYPE: i32 = 30003;
    pub const NAME: i32 = 30005;
    pub const IS_ENABLED: i32 = 30010;
    pub const AUTOMATION_ID: i32 = 30011;
    pub const HELP_TEXT: i32 = 30013;
    pub const IS_PASSWORD: i32 = 30019;
    pub const CLASS_NAME: i32 = 30012;
    /// WindowPattern.IsModal.
    pub const WINDOW_IS_MODAL: i32 = 30077;
    /// Windows 10 1809 and later; added to the cache request when the
    /// system knows it (an older one refuses the id).
    pub const IS_DIALOG: i32 = 30174;

    pub const CACHED: [i32; 8] = [
        BOUNDING_RECTANGLE,
        PROCESS_ID,
        CONTROL_TYPE,
        NAME,
        IS_ENABLED,
        AUTOMATION_ID,
        HELP_TEXT,
        IS_PASSWORD,
    ];

    /// Cached too, each only when the system accepts it: they tell a dialog
    /// (`uia::is_dialog`), and an unknown one reads as "not a dialog".
    pub const DIALOG: [i32; 3] = [CLASS_NAME, WINDOW_IS_MODAL, IS_DIALOG];
    /// TogglePattern.ToggleState.
    pub const TOGGLE_STATE: i32 = 30086;
    /// SelectionItemPattern.IsSelected.
    pub const IS_SELECTED: i32 = 30079;
    /// Cached too: whether a switch is on (`uia::state`).
    pub const STATE: [i32; 2] = [TOGGLE_STATE, IS_SELECTED];
}

/// The window class of a classic Win32 dialog box (MessageBox, the common
/// dialogs, DialogBox).
pub const DIALOG_CLASS: &str = "#32770";

/// A dialog or alert: UIA's IsDialog (set by apps and browsers for
/// role="dialog" and role="alertdialog"), a modal window (WindowPattern
/// IsModal), or a classic Win32 dialog box window. Its name and text are the
/// `dialog` of every element in it.
pub fn is_dialog(e: &UiaElement) -> bool {
    e.is_dialog || e.is_modal || (e.control_type == control::WINDOW && e.class_name == DIALOG_CLASS)
}

/// Windows calls a drop-down list's arrow "Open", and "Close" while the
/// list is out. Name it for the list so it is distinct from dialog buttons.
pub fn name_list_arrow(e: &mut UiaElement) {
    if e.control_type != control::COMBO_BOX {
        return;
    }
    let whose = e.name.trim().trim_end_matches(':').trim_end();
    let name = if whose.is_empty() {
        "list".to_string()
    } else {
        format!("{whose}: list")
    };
    // Classic Win32 and Windows Forms combo boxes. A web page's own button
    // inside a combo box keeps its app-provided name.
    let class = e.class_name.to_ascii_lowercase();
    let classic = matches!(class.as_str(), "combobox" | "comboboxex32") || class.contains(".combobox.");
    for c in e.children.iter_mut().filter(|c| {
        c.control_type == control::BUTTON && (c.automation_id == "DropDown" || classic && c.automation_id.is_empty())
    }) {
        c.name.clone_from(&name);
    }
}

/// Longest field value put in an element table.
pub use freefall_client_core::privacy::MAX_VALUE_CHARS;

/// Is the value of this element read for the table? Text fields and combo
/// boxes only, never a password field, never anything under one.
pub fn reads_value(control_type: i32, is_password: bool, under_password: bool) -> bool {
    !is_password && !under_password && matches!(control_type, control::EDIT | control::COMBO_BOX)
}

/// Signs, not words: Live finds a control by its value too, and "Office" is
/// not the switch that is "off", nor "Page 1" the tab that is "1".
const ON: &str = "[✓]";
const OFF: &str = "[ ]";
const MIXED: &str = "[-]";

/// What a checkbox, switch, radio button or tab shows by a mark. A tab says it
/// only when it is the open one. None: the element has no such state, or does
/// not tell it.
fn state(e: &UiaElement) -> Option<&'static str> {
    match (e.control_type, e.toggle, e.selected) {
        (_, Some(0), _) | (control::RADIO_BUTTON, None, Some(false)) => Some(OFF),
        (_, Some(1), _) | (control::RADIO_BUTTON | control::TAB_ITEM, None, Some(true)) => Some(ON),
        (_, Some(2), _) => Some(MIXED),
        _ => None,
    }
}

/// One column of a file in File Explorer: an edit field inside the file's list
/// item, UISmartProperty for the name in the Content view (search results). It
/// is not a text box: typing into the name renames the file, and the box for
/// that has a class of its own beside the files.
fn is_file_column(row: &UiaElement, e: &UiaElement) -> bool {
    row.control_type == control::LIST_ITEM
        && e.control_type == control::EDIT
        && matches!(e.class_name.as_str(), "UIProperty" | "UISmartProperty")
        && e.process_id == row.process_id
}

/// What the columns of a file say beside its name: "12/22/2026 3:05 AM, Text
/// Document, 1 KB". None: no such columns.
fn file_columns(row: &UiaElement) -> Option<String> {
    let columns = row.children.iter().filter(|c| is_file_column(row, c));
    let says: Vec<String> = columns
        .filter(|c| c.automation_id != "System.ItemNameDisplay" && !c.is_password)
        .filter_map(|c| c.value.as_deref())
        // Explorer puts marks for the writing direction into its dates.
        .map(|v| v.replace(['\u{200e}', '\u{200f}'], ""))
        .filter(|v| !v.trim().is_empty())
        .collect();
    (!says.is_empty()).then(|| clip_value(&says.join(", ")))
}

/// A field value as the table holds it: at most MAX_VALUE_CHARS characters.
pub fn clip_value(v: &str) -> String {
    v.chars().take(MAX_VALUE_CHARS).collect()
}

/// The control patterns an element supports, asked at act time.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Patterns {
    pub invoke: bool,
    pub toggle: bool,
    pub selection_item: bool,
    pub expand_collapse: bool,
    pub value: bool,
    /// LegacyIAccessiblePattern: classic Win32 controls that offer none of
    /// the patterns above still have a default action (from public #75).
    pub default_action: bool,
}

/// The UIA properties the backend caches for each element.
#[derive(Debug, Clone, Default)]
pub struct UiaElement {
    /// Index of the live IUIAutomationElement in the backend's store.
    pub handle: usize,
    pub patterns: Patterns,
    pub control_type: i32,
    pub name: String,
    pub automation_id: String,
    pub help_text: String,
    /// ValuePattern.Value; never read for password fields.
    pub value: Option<String>,
    /// TogglePattern.ToggleState: 0 off, 1 on, 2 in between. None: no toggle.
    pub toggle: Option<i32>,
    /// SelectionItemPattern.IsSelected. None: nothing to select.
    pub selected: Option<bool>,
    pub is_enabled: bool,
    /// UIA_IsPasswordPropertyId.
    pub is_password: bool,
    pub process_id: u32,
    /// The top-level window it was read from (HWND), 0 when unknown.
    pub top_window: isize,
    /// BoundingRectangle mapped to frame pixels by the backend.
    pub rect: [i64; 4],
    /// UIA_ClassNamePropertyId.
    pub class_name: String,
    /// UIA_IsDialogPropertyId.
    pub is_dialog: bool,
    /// UIA_WindowIsModalPropertyId.
    pub is_modal: bool,
    pub children: Vec<UiaElement>,
}

fn non_empty(s: &str) -> Option<&str> {
    (!s.trim().is_empty()).then_some(s)
}

/// `start_time` answers the start time of a pid (GetProcessTimes), so each
/// node carries the app instance it belongs to and the core can drop nodes
/// of any other process.
pub fn to_ax(e: &UiaElement, start_time: &dyn Fn(u32) -> Option<u64>) -> AxNode {
    AxNode {
        role: role(e.control_type).to_string(),
        title: non_empty(&e.name).map(str::to_owned),
        label: non_empty(&e.help_text).map(str::to_owned),
        placeholder: None,
        id: non_empty(&e.automation_id).map(str::to_owned),
        value: match &e.value {
            _ if e.is_password => None,
            Some(text) => Some(text.clone()),
            None => file_columns(e).or_else(|| state(e).map(Into::into)),
        },
        enabled: e.is_enabled,
        secure: e.is_password,
        owner: start_time(e.process_id).map(|start_time| TargetBinding {
            pid: e.process_id,
            start_time,
        }),
        rect: e.rect,
        dialog: !e.is_password && is_dialog(e),
        window: (e.top_window != 0).then_some(e.top_window as i64),
        children: if e.is_password {
            Vec::new()
        } else {
            let listed = e.children.iter().filter(|c| !is_file_column(e, c));
            listed.map(|c| to_ax(c, start_time)).collect()
        },
    }
}

/// A BoundingRectangle (`[left, top, width, height]` in screen pixels) to
/// pixels of the frame that shows `region` (global points; on Windows the
/// client is per-monitor DPI aware, so points are physical pixels) at `frame`.
pub fn frame_rect(screen: [f64; 4], region: [f64; 4], frame: [u32; 2]) -> [i64; 4] {
    let sx = frame[0] as f64 / region[2];
    let sy = frame[1] as f64 / region[3];
    [
        ((screen[0] - region[0]) * sx).round() as i64,
        ((screen[1] - region[1]) * sy).round() as i64,
        (screen[2] * sx).round() as i64,
        (screen[3] * sy).round() as i64,
    ]
}

/// The live element the session picked from the table: walked with the same
/// rules as the table (other processes and password subtrees skipped), same
/// role and names, same top-level window, rect within a pixel. None when it
/// is gone.
pub fn locate<'a>(
    roots: &'a [UiaElement],
    el: &AxElement,
    start_time: &dyn Fn(u32) -> Option<u64>,
    target: TargetBinding,
) -> Option<&'a UiaElement> {
    fn walk<'a>(
        e: &'a UiaElement,
        el: &AxElement,
        start_time: &dyn Fn(u32) -> Option<u64>,
        target: TargetBinding,
    ) -> Option<&'a UiaElement> {
        if e.is_password || e.process_id != target.pid || start_time(e.process_id) != Some(target.start_time) {
            return None;
        }
        // Borrow the same fields as to_ax. Cloning a candidate also copies its entire subtree.
        let close = |a: i64, b: i64| a.abs_diff(b) <= 1;
        if role(e.control_type) == el.role
            && (e.top_window != 0).then_some(e.top_window as i64) == el.window
            && non_empty(&e.name) == el.title.as_deref()
            && non_empty(&e.help_text) == el.label.as_deref()
            && non_empty(&e.automation_id) == el.id.as_deref()
            && close(e.rect[0], el.x)
            && close(e.rect[1], el.y)
            && close(e.rect[2], el.w)
            && close(e.rect[3], el.h)
        {
            return Some(e);
        }
        e.children.iter().find_map(|c| walk(c, el, start_time, target))
    }
    roots.iter().find_map(|r| walk(r, el, start_time, target))
}

/// What a box shows after its text was replaced: an error when it kept the old
/// text or took only a part. A program may write it another way ("5" as "5.00").
pub fn took_text(before: &str, wanted: &str, shown: &str) -> Result<(), String> {
    let lines = |s: &str| s.replace("\r\n", "\n");
    let (before, wanted, shown) = (lines(before), lines(wanted), lines(shown));
    if shown == before && before != wanted {
        return Err("uia: act: the box did not take the text".into());
    }
    if shown != wanted && wanted.starts_with(&shown) {
        let old = if wanted.starts_with(&before) { &before } else { "" };
        let letters = |s: &str| s.chars().count().saturating_sub(old.chars().count());
        return Err(format!(
            "text sent, effect unknown: the box took only {} of {} letters",
            letters(&shown),
            letters(&wanted)
        ));
    }
    Ok(())
}

/// What the backend does through UI Automation for one action.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UiaAct {
    Invoke,
    Toggle,
    Select,
    Expand,
    /// Only for a click by position on an open list or menu ([`crate::surface`]).
    Collapse,
    /// LegacyIAccessiblePattern.DoDefaultAction: the last press fallback.
    DefaultAction,
    Focus,
    /// ValuePattern.SetValue with the whole new value.
    SetValue(String),
}

impl UiaAct {
    /// `observed.via` for the result.
    pub fn via(&self) -> &'static str {
        match self {
            UiaAct::Invoke
            | UiaAct::Toggle
            | UiaAct::Select
            | UiaAct::Expand
            | UiaAct::Collapse
            | UiaAct::DefaultAction => "ax-press",
            UiaAct::Focus => "ax-focus",
            UiaAct::SetValue(_) => "ax-value",
        }
    }
}

/// Pick the pattern for an action, without the pointer. `current` is the
/// field's ValuePattern.Value read just before (never for a password field);
/// typed text is appended to it. `background` is the session mode: in
/// Background mode the client must not steal foreground focus (#747), so
/// actions whose whole point is focusing are refused with a recoverable
/// `background_focus` error. WinAx disables UIA's automatic focus before
/// pattern actions. A control can still take focus while handling an action.
pub fn plan_act(e: &UiaElement, action: &AxAction, current: Option<&str>, background: bool) -> Result<UiaAct, String> {
    if e.is_password {
        return Err("bad_command: secure text fields are never read or typed by element".into());
    }
    if background {
        let wants_focus = match action {
            AxAction::Focus => true,
            // Press on a field plans to Focus (below): same refusal.
            AxAction::Press => matches!(role(e.control_type), "field" | "combobox" | "document"),
            AxAction::Insert(_) => false,
        };
        if wants_focus {
            return Err("background_focus: focusing would steal the foreground in Background mode; use coordinates or Drive mode".into());
        }
    }
    let p = e.patterns;
    let field = matches!(role(e.control_type), "field" | "combobox" | "document");
    Ok(match action {
        AxAction::Focus => UiaAct::Focus,
        AxAction::Press if p.invoke => UiaAct::Invoke,
        AxAction::Press if p.toggle => UiaAct::Toggle,
        AxAction::Press if p.selection_item => UiaAct::Select,
        AxAction::Press if p.expand_collapse => UiaAct::Expand,
        // "press #N" on a text field focuses it (the planner prompt says so).
        AxAction::Press if field => UiaAct::Focus,
        // Only when no modern pattern is there: one action, chosen here, never a try-and-fall-through.
        AxAction::Press if p.default_action => UiaAct::DefaultAction,
        AxAction::Press => return Err("bad_command: element has no press action".into()),
        AxAction::Insert(text) if p.value => {
            let current = current.ok_or("bad_command: could not read the current field value")?;
            // The field can change again between the fresh UIA tree and this final read.
            if let Some(before) = &e.value
                && *before != clip_value(current)
            {
                return Err("stale_target".into());
            }
            UiaAct::SetValue(format!("{current}{text}"))
        }
        AxAction::Insert(_) => return Err("bad_command: element takes no text".into()),
    })
}

/// UIA_IsTextPatternAvailablePropertyId.
pub const IS_TEXT_PATTERN_AVAILABLE: i32 = 30040;
/// Limits of a focus report, as on macOS (ElementContext.swift).
pub const NAME_LIMIT: usize = 120;
pub const DIALOG_LIMIT: usize = 200;
pub const DIALOG_NODES: usize = 80;
/// How far up from the focused element the backend walks.
pub const FOCUS_DEPTH: usize = 12;

/// The focused element, or one element above it, as the backend read it
/// live. Never a value.
#[derive(Debug, Clone, Default)]
pub struct FocusNode {
    pub control_type: i32,
    pub name: String,
    pub help_text: String,
    pub class_name: String,
    pub is_password: bool,
    /// UIA_IsDialogPropertyId.
    pub is_dialog: bool,
    /// UIA_IsTextPatternAvailablePropertyId: the element holds text a
    /// caret moves through, whatever its control type says.
    pub has_text_pattern: bool,
}

/// The dialog around the focused element: the nearest window above it that
/// says it is a dialog or is a classic dialog box. `ancestors` is nearest
/// first. A titled pane or group is not one (a settings page titled
/// "Notifications for sent mail" must not make every switch in it ask).
pub fn dialog_around(ancestors: &[FocusNode]) -> Option<usize> {
    ancestors
        .iter()
        .position(|a| a.control_type == control::WINDOW && (a.is_dialog || a.class_name == DIALOG_CLASS))
}

fn one_line(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// A dialog's title and the text in it, each once, as one line of at most
/// DIALOG_LIMIT characters: "Delete report 12? This cannot be undone."
pub fn dialog_text(title: &str, texts: &[String]) -> String {
    let mut parts: Vec<String> = Vec::new();
    for t in std::iter::once(title).chain(texts.iter().map(String::as_str)) {
        let t = one_line(t);
        if !t.is_empty() && !parts.contains(&t) {
            parts.push(t);
        }
    }
    parts.join(" ").chars().take(DIALOG_LIMIT).collect()
}

/// `client.state` `ax_focus` for the focused element: what Space or Return
/// would press, for the brain's safety gate. The same rules as the macOS
/// client (AXSearch.focus):
/// - role: the table's role, "securefield" for a password field, and
///   "document" for a focused Text control with a TextPattern. A Text
///   control is a label in the table, but one that takes the keyboard
///   focus and has a TextPattern is a text area: Windows Terminal's
///   is one, and Return in it runs a command. macOS reports a
///   terminal as a text area, which the gate asks about;
/// - title: its name, else its help text, else the name of the nearest named
///   element above it that is not a window;
/// - context: the title and text of the dialog around it (`dialog_around`,
///   whose texts the backend read into `dialog_texts`), else "".
pub fn focus_report(focused: &FocusNode, ancestors: &[FocusNode], dialog_texts: &[String]) -> Focus {
    let title = [&focused.name, &focused.help_text]
        .into_iter()
        .chain(
            ancestors
                .iter()
                .filter(|a| a.control_type != control::WINDOW)
                .map(|a| &a.name),
        )
        .find(|n| !n.trim().is_empty())
        .map(|n| n.chars().take(NAME_LIMIT).collect::<String>())
        .unwrap_or_default();
    Focus {
        role: if focused.is_password {
            "securefield".into()
        } else if focused.control_type == control::TEXT && focused.has_text_pattern {
            "document".into()
        } else {
            role(focused.control_type).into()
        },
        title,
        context: dialog_around(ancestors)
            .map(|i| dialog_text(&ancestors[i].name, dialog_texts))
            .unwrap_or_default(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::privacy::element_table;

    fn node(control_type: i32, name: &str) -> FocusNode {
        FocusNode {
            control_type,
            name: name.into(),
            ..Default::default()
        }
    }

    #[test]
    fn focus_report_names_the_element_and_the_dialog_around_it() {
        let dialog = FocusNode {
            is_dialog: true,
            ..node(control::WINDOW, "Notepad")
        };
        let above = [node(0, ""), dialog, node(control::WINDOW, "notes.txt - Notepad")];
        let texts = ["Do you want to save\n changes?".to_string(), "Notepad".to_string()];
        let f = focus_report(&node(control::BUTTON, "Don't save"), &above, &texts);
        assert_eq!(
            (f.role.as_str(), f.title.as_str(), f.context.as_str()),
            ("button", "Don't save", "Notepad Do you want to save changes?")
        );
    }

    #[test]
    fn focus_report_without_a_dialog_has_no_context() {
        // The app's own window and a titled pane are not dialogs.
        let above = [
            node(0, "Notifications for sent mail"),
            node(control::WINDOW, "Settings"),
        ];
        let f = focus_report(&node(control::CHECK_BOX, "Play a sound"), &above, &[]);
        assert_eq!((f.title.as_str(), f.context.as_str()), ("Play a sound", ""));
        assert_eq!(dialog_around(&above), None);
    }

    #[test]
    fn a_classic_dialog_box_is_a_dialog_by_its_class() {
        let boxed = FocusNode {
            class_name: DIALOG_CLASS.into(),
            ..node(control::WINDOW, "Confirm delete")
        };
        let f = focus_report(&node(control::BUTTON, "Yes"), &[boxed], &["Delete 3 files?".into()]);
        assert_eq!(f.context, "Confirm delete Delete 3 files?");
    }

    #[test]
    fn an_unnamed_focus_takes_help_text_then_the_nearest_named_parent_never_a_window() {
        let help = FocusNode {
            help_text: "Search the web".into(),
            ..node(control::EDIT, " ")
        };
        assert_eq!(focus_report(&help, &[], &[]).title, "Search the web");
        let above = [node(0, ""), node(0, "Address bar"), node(control::WINDOW, "Browser")];
        assert_eq!(focus_report(&node(control::EDIT, ""), &above, &[]).title, "Address bar");
        let window_only = [node(control::WINDOW, "Browser")];
        assert_eq!(focus_report(&node(control::EDIT, ""), &window_only, &[]).title, "");
    }

    #[test]
    fn a_password_field_is_reported_as_secure_and_long_text_is_cut() {
        let secret = FocusNode {
            is_password: true,
            ..node(control::EDIT, "Password")
        };
        assert_eq!(focus_report(&secret, &[], &[]).role, "securefield");
        let long = "x".repeat(500);
        assert_eq!(
            focus_report(&node(control::BUTTON, &long), &[], &[]).title.len(),
            NAME_LIMIT
        );
        assert_eq!(dialog_text(&long, &[]).len(), DIALOG_LIMIT);
    }

    #[test]
    fn a_focused_text_control_with_a_text_pattern_is_a_document() {
        // Windows Terminal's text area: control type Text, TextPattern.
        let terminal = FocusNode {
            has_text_pattern: true,
            ..node(control::TEXT, "PowerShell")
        };
        assert_eq!(focus_report(&terminal, &[], &[]).role, "document");
        // A plain label that somehow has the focus stays a label, and the
        // pattern changes no other control's role.
        assert_eq!(focus_report(&node(control::TEXT, "Ready"), &[], &[]).role, "text");
        let button = FocusNode {
            has_text_pattern: true,
            ..node(control::BUTTON, "Send")
        };
        assert_eq!(focus_report(&button, &[], &[]).role, "button");
        // A password field is secret whatever else it is.
        let secret = FocusNode {
            has_text_pattern: true,
            is_password: true,
            ..node(control::TEXT, "PIN")
        };
        assert_eq!(focus_report(&secret, &[], &[]).role, "securefield");
    }

    #[test]
    fn a_document_is_not_a_text_field() {
        // The brain treats "field" as a text field that keeps focus; a
        // Document is a whole web page or document.
        assert_eq!(role(control::DOCUMENT), "document");
        assert_eq!(role(control::EDIT), "field");
    }

    #[test]
    fn maps_controls_and_never_lists_password_fields_or_other_processes() {
        let me = TargetBinding {
            pid: 10,
            start_time: 99,
        };
        let el = |control_type, name: &str, pid, rect| UiaElement {
            control_type,
            name: name.into(),
            is_enabled: true,
            process_id: pid,
            rect,
            ..Default::default()
        };
        let mut pw = el(control::EDIT, "Password", 10, [0, 40, 100, 20]);
        pw.is_password = true;
        pw.value = Some("hunter2".into());
        let mut window = el(control::WINDOW, "Sign in", 10, [0, 0, 400, 300]);
        window.children = vec![
            el(control::EDIT, "User", 10, [0, 10, 100, 20]),
            pw,
            el(control::BUTTON, "OK", 10, [0, 80, 50, 20]),
            el(control::BUTTON, "Injected", 11, [0, 120, 50, 20]),
        ];
        let start = |pid: u32| Some(if pid == 10 { 99 } else { 1 });
        let node = to_ax(&window, &start);
        assert_eq!(node.children[1].value, None);
        let (table, _) = element_table(&[node], me, [400, 300]);
        let names: Vec<_> = table
            .iter()
            .map(|e| (e.role.as_str(), e.title.clone().unwrap()))
            .collect();
        assert_eq!(names, vec![("field", "User".to_string()), ("button", "OK".to_string())]);
        assert_eq!(role(control::SPLIT_BUTTON), "button");
        assert_eq!(role(12345), "group");
    }

    #[test]
    fn a_button_in_a_dialog_carries_its_text() {
        let me = TargetBinding {
            pid: 10,
            start_time: 99,
        };
        let start = |pid: u32| (pid == 10).then_some(99);
        let el = |control_type, name: &str, rect| UiaElement {
            control_type,
            name: name.into(),
            is_enabled: true,
            process_id: 10,
            rect,
            ..Default::default()
        };
        type Mark = fn(&mut UiaElement);
        let dialogs: [(&str, Mark); 4] = [
            ("IsDialog", |d| d.is_dialog = true),
            ("modal window", |d| d.is_modal = true),
            ("Win32 dialog box", |d| d.class_name = DIALOG_CLASS.into()),
            ("pane with IsDialog (a web dialog)", |d| {
                d.control_type = 50033; // Pane
                d.is_dialog = true;
            }),
        ];
        for (what, mark) in dialogs {
            let mut d = el(control::WINDOW, "Delete report?", [50, 50, 300, 200]);
            mark(&mut d);
            d.children = vec![
                el(control::TEXT, "This cannot be undone.", [60, 60, 200, 20]),
                el(control::BUTTON, "OK", [60, 150, 50, 20]),
            ];
            let mut main = el(control::WINDOW, "Reports", [0, 0, 400, 300]);
            main.children = vec![el(control::BUTTON, "New", [10, 10, 50, 20]), d];
            let (table, _) = element_table(&[to_ax(&main, &start)], me, [400, 300]);
            let dialog = |t: &str| {
                table
                    .iter()
                    .find(|e| e.title.as_deref() == Some(t))
                    .unwrap()
                    .dialog
                    .clone()
            };
            assert_eq!(
                dialog("OK").as_deref(),
                Some("Delete report? This cannot be undone."),
                "{what}"
            );
            assert_eq!(dialog("New"), None, "{what}: outside the dialog");
        }
        // An ordinary window, and a pane that only has the dialog class name, are not dialogs.
        let mut pane = el(50033, "x", [0, 0, 1, 1]);
        pane.class_name = DIALOG_CLASS.into();
        assert!(!is_dialog(&el(control::WINDOW, "Reports", [0, 0, 1, 1])) && !is_dialog(&pane));
    }

    #[test]
    fn the_arrow_of_a_drop_down_list_says_whose_it_is() {
        let name = |class: &str, list: &str, id: &str| {
            let mut e = UiaElement {
                control_type: control::COMBO_BOX,
                class_name: class.into(),
                name: list.into(),
                children: vec![UiaElement {
                    control_type: control::BUTTON,
                    name: "Open".into(),
                    automation_id: id.into(),
                    ..Default::default()
                }],
                ..Default::default()
            };
            name_list_arrow(&mut e);
            e.children.remove(0).name
        };
        assert_eq!(name("ComboBox", "File name:", ""), "File name: list");
        assert_eq!(name("WindowsForms10.COMBOBOX.app.0.1", "Size", ""), "Size: list");
        assert_eq!(name("ComboBox", "", ""), "list");
        assert_eq!(name("AppControlHost", "File name:", "DropDown"), "File name: list");
        assert_eq!(name("ComboBox", "Size", "help"), "Open");
        assert_eq!(name("search combobox", "Search", ""), "Open", "a web page's own button");
    }

    #[test]
    fn a_box_that_keeps_its_text_or_cuts_the_new_one_is_said() {
        assert_eq!(took_text("a", "b", "b"), Ok(()));
        assert_eq!(took_text("a", "a", "a"), Ok(()));
        assert_eq!(took_text("a", "b\nc", "b\r\nc"), Ok(()));
        assert_eq!(took_text("", "5", "5.00"), Ok(()), "written another way");
        assert_eq!(took_text("a", "", ""), Ok(()));
        assert!(took_text("3", "5", "3").is_err());
        let cut = took_text("report", "report two shopping", "report two").unwrap_err();
        assert_eq!(cut, "text sent, effect unknown: the box took only 4 of 13 letters");
        let cut = took_text("old", "shopping", "shop").unwrap_err();
        assert_eq!(cut, "text sent, effect unknown: the box took only 4 of 8 letters");
    }

    #[test]
    fn rects_map_into_the_frame() {
        // A 2560-wide region shown in a 1280-wide frame, offset by its origin.
        assert_eq!(
            frame_rect([300.0, 200.0, 100.0, 40.0], [100.0, 100.0, 2560.0, 1600.0], [1280, 800]),
            [100, 50, 50, 20]
        );
        assert_eq!(
            frame_rect([0.0, 0.0, 10.0, 10.0], [0.0, 0.0, 100.0, 100.0], [100, 100]),
            [0, 0, 10, 10]
        );
    }

    fn fixture() -> (UiaElement, TargetBinding) {
        let me = TargetBinding {
            pid: 10,
            start_time: 99,
        };
        let mut field = UiaElement {
            handle: 1,
            control_type: control::EDIT,
            name: "Name".into(),
            is_enabled: true,
            process_id: 10,
            rect: [10, 20, 200, 24],
            ..Default::default()
        };
        field.patterns.value = true;
        let mut button = UiaElement {
            handle: 2,
            control_type: control::BUTTON,
            name: "Press me".into(),
            is_enabled: true,
            process_id: 10,
            rect: [10, 100, 90, 30],
            ..Default::default()
        };
        button.patterns.invoke = true;
        let mut pw = UiaElement {
            handle: 3,
            control_type: control::EDIT,
            name: "Press me".into(),
            is_password: true,
            is_enabled: true,
            process_id: 10,
            rect: [10, 100, 90, 30],
            ..Default::default()
        };
        pw.patterns = Patterns {
            invoke: true,
            value: true,
            ..Default::default()
        };
        let window = UiaElement {
            handle: 0,
            control_type: control::WINDOW,
            name: "Fixture".into(),
            is_enabled: true,
            process_id: 10,
            rect: [0, 0, 400, 300],
            children: vec![pw, field, button],
            ..Default::default()
        };
        (window, me)
    }

    #[test]
    fn password_field_keeps_its_identity_but_drops_its_value_and_children() {
        let (mut window, target) = fixture();
        let child = window.children[1].clone();
        let password = &mut window.children[0];
        // A provider may expose both a value and a plain edit under the password field.
        password.value = Some("synthetic".into());
        password.children.push(child);

        let tree = to_ax(&window, &|pid| (pid == target.pid).then_some(target.start_time));
        let raw = &tree.children[0];
        assert_eq!(raw.owner, Some(target));
        assert_eq!(raw.role, "field");
        assert!(raw.secure);
        assert!(raw.value.is_none());
        assert!(raw.children.is_empty());

        let (table, _) = element_table(&[tree], target, [400, 300]);
        let mut fields = table.iter().filter(|e| e.role == "field");
        assert_eq!(fields.next().and_then(|e| e.title.as_deref()), Some("Name"));
        assert!(fields.next().is_none());
    }

    #[test]
    fn locate_finds_the_table_element_and_never_a_password_field() {
        let (window, me) = fixture();
        let start = |pid: u32| (pid == 10).then_some(99);
        let (table, _) = element_table(&[to_ax(&window, &start)], me, [400, 300]);
        let button = table.iter().find(|e| e.role == "button").unwrap();
        // The password field has the same name and rect; it is skipped, the button found.
        assert_eq!(
            locate(std::slice::from_ref(&window), button, &start, me)
                .unwrap()
                .handle,
            2
        );
        let mut moved = button.clone();
        moved.y += 5;
        assert!(locate(std::slice::from_ref(&window), &moved, &start, me).is_none());
        let reused = TargetBinding { pid: 10, start_time: 1 };
        assert!(
            locate(std::slice::from_ref(&window), button, &start, reused).is_none(),
            "pid reused"
        );
    }

    #[test]
    fn locate_checks_each_candidate_once_and_matches_table_names() {
        let (mut window, me) = fixture();
        let mut field = window.children.remove(1);
        field.name = " Search ".into();
        field.help_text = " \t\u{2003}".into();
        field.automation_id = "query".into();
        // Identical candidates under a password field and another process must be skipped.
        let mut secure = window.children.remove(0);
        secure.children.push(field.clone());
        let other = UiaElement {
            process_id: me.pid + 1,
            children: vec![field.clone()],
            ..Default::default()
        };
        window.children = vec![secure, other, field];
        let start = |_: u32| Some(me.start_time);
        let (mut table, _) = element_table(&[to_ax(&window, &start)], me, [400, 300]);
        assert_eq!(table.len(), 1);
        let mut key = table.pop().unwrap();
        assert_eq!(key.title.as_deref(), Some(" Search "));
        assert_eq!(key.label, None);
        let roots = &[window];
        let calls = std::cell::Cell::new(0);
        let probe = |pid| {
            assert_eq!(pid, me.pid);
            calls.set(calls.get() + 1);
            start(pid)
        };
        let found = locate(roots, &key, &probe, me).unwrap();
        assert!(std::ptr::eq(found, &roots[0].children[2]));
        assert_eq!(calls.get(), 2, "the window and the matching field");
        key.id = None;
        assert!(locate(roots, &key, &start, me).is_none());
    }

    #[test]
    fn locate_stays_in_the_window_the_element_was_read_from() {
        let (window, me) = fixture();
        let start = |_: u32| Some(me.start_time);
        // The same window layout twice, under two window handles.
        fn read_from(e: &UiaElement, top_window: isize, handles: usize) -> UiaElement {
            UiaElement {
                handle: e.handle + handles,
                top_window,
                children: e.children.iter().map(|c| read_from(c, top_window, handles)).collect(),
                ..e.clone()
            }
        }
        let (a, b) = (read_from(&window, 0xA0, 0), read_from(&window, 0xB0, 100));
        let (table, _) = element_table(&[to_ax(&a, &start)], me, [400, 300]);
        let button = table.iter().find(|e| e.role == "button").unwrap();
        assert_eq!(button.window, Some(0xA0));
        let found = |roots: &[UiaElement]| locate(roots, button, &start, me).map(|e| e.handle);
        let own = found(std::slice::from_ref(&a));
        assert!(own.is_some());
        assert_eq!(found(&[a.clone(), b.clone()]), own);
        assert_eq!(found(&[b.clone(), a]), own, "the other window came in front");
        assert_eq!(found(&[b]), None, "only the other window is left");
        assert_eq!(found(&[window]), None, "a read without a window handle");
    }

    #[test]
    fn locate_keeps_the_one_pixel_tolerance_without_signed_overflow() {
        let (mut window, me) = fixture();
        let start = |_: u32| Some(me.start_time);
        let (table, _) = element_table(&[to_ax(&window, &start)], me, [400, 300]);
        let mut button = table.into_iter().find(|e| e.role == "button").unwrap();
        window.children[2].rect[0] = i64::MIN;
        let roots = &[window];
        button.x = i64::MIN + 1;
        assert!(locate(roots, &button, &start, me).is_some());
        for x in [i64::MIN + 2, 0, i64::MAX] {
            button.x = x;
            assert!(locate(roots, &button, &start, me).is_none());
        }
    }

    #[test]
    fn actions_pick_a_pattern_without_the_pointer() {
        let (window, _) = fixture();
        let [pw, field, button] = [&window.children[0], &window.children[1], &window.children[2]];
        assert_eq!(plan_act(button, &AxAction::Press, None, false).unwrap(), UiaAct::Invoke);
        assert_eq!(
            plan_act(button, &AxAction::Focus, None, false).unwrap().via(),
            "ax-focus"
        );
        assert!(plan_act(button, &AxAction::Insert("x".into()), None, false).is_err());
        assert_eq!(plan_act(field, &AxAction::Press, None, false).unwrap(), UiaAct::Focus);
        let insert = AxAction::Insert("lo".into());
        let set = plan_act(field, &insert, Some("hel"), false).unwrap();
        assert_eq!((set.via(), set), ("ax-value", UiaAct::SetValue("hello".into())));
        let empty = plan_act(field, &insert, Some(""), false).unwrap();
        assert_eq!(empty, UiaAct::SetValue("lo".into()));
        assert!(plan_act(field, &insert, None, false).is_err());
        assert!(plan_act(pw, &AxAction::Insert("secret".into()), None, false).is_err());
        assert!(plan_act(pw, &AxAction::Press, None, false).is_err());
        let mut check = UiaElement {
            control_type: control::CHECK_BOX,
            ..Default::default()
        };
        check.patterns.toggle = true;
        assert_eq!(plan_act(&check, &AxAction::Press, None, false).unwrap(), UiaAct::Toggle);
        let text = UiaElement {
            control_type: control::TEXT,
            ..Default::default()
        };
        assert!(plan_act(&text, &AxAction::Press, None, false).is_err());
    }

    #[test]
    fn insert_rechecks_the_visible_value_before_appending() {
        let (mut window, _) = fixture();
        let field = &mut window.children[1];
        let insert = AxAction::Insert("0".into());
        field.value = Some("1".into());
        assert_eq!(plan_act(field, &insert, Some("10"), true).unwrap_err(), "stale_target");
        assert_eq!(
            plan_act(field, &insert, Some("1"), true),
            Ok(UiaAct::SetValue("10".into()))
        );

        // The table clips by character. Append to the full text, including the unseen suffix.
        let long = "é".repeat(MAX_VALUE_CHARS + 1);
        field.value = Some(clip_value(&long));
        assert_eq!(
            plan_act(field, &insert, Some(&long), false),
            Ok(UiaAct::SetValue(format!("{long}0")))
        );
    }

    #[test]
    fn default_action_is_the_last_press_fallback_and_never_for_passwords() {
        // A classic Win32 control with only LegacyIAccessible: pressable without the pointer.
        let mut legacy = UiaElement {
            control_type: control::BUTTON,
            ..Default::default()
        };
        legacy.patterns.default_action = true;
        let act = plan_act(&legacy, &AxAction::Press, None, false).unwrap();
        assert_eq!((act.via(), act), ("ax-press", UiaAct::DefaultAction));
        // A modern pattern always wins; a text field is still focused, not "pressed".
        legacy.patterns.invoke = true;
        assert_eq!(
            plan_act(&legacy, &AxAction::Press, None, false).unwrap(),
            UiaAct::Invoke
        );
        let mut field = UiaElement {
            control_type: control::EDIT,
            ..Default::default()
        };
        field.patterns.default_action = true;
        assert_eq!(plan_act(&field, &AxAction::Press, None, false).unwrap(), UiaAct::Focus);
        // Never on a password field, and never for typing.
        let mut pw = UiaElement {
            control_type: control::EDIT,
            is_password: true,
            ..Default::default()
        };
        pw.patterns.default_action = true;
        assert!(plan_act(&pw, &AxAction::Press, None, false).is_err());
        let mut other = UiaElement {
            control_type: control::BUTTON,
            ..Default::default()
        };
        other.patterns.default_action = true;
        assert!(plan_act(&other, &AxAction::Insert("x".into()), None, false).is_err());
    }

    #[test]
    fn a_file_in_explorer_is_one_entry_with_its_columns() {
        let el = |control_type, name: &str, class: &str, value: Option<&str>, rect| UiaElement {
            control_type,
            name: name.into(),
            class_name: class.into(),
            value: value.map(Into::into),
            is_enabled: true,
            process_id: 42,
            rect,
            ..Default::default()
        };
        let columns = [
            ("System.ItemNameDisplay", "Name", "report 01"),
            (
                "System.DateModified",
                "Date modified",
                "\u{200e}12/\u{200e}22/\u{200e}2026 \u{200f}\u{200e}3:05 AM",
            ),
            ("System.ItemTypeText", "Type", "Text Document"),
            ("System.Size", "Size", "1 KB"),
        ];
        // As measured in the Details view: 31 files on the screen, each with
        // four such fields.
        let files = (0..31).map(|i| UiaElement {
            children: columns
                .iter()
                .map(|(id, name, value)| UiaElement {
                    automation_id: id.to_string(),
                    ..el(control::EDIT, name, "UIProperty", Some(value), [196, 28 * i, 200, 19])
                })
                .collect(),
            ..el(
                control::LIST_ITEM,
                &format!("report {i:02}"),
                "UIItem",
                None,
                [174, 28 * i, 598, 24],
            )
        });
        let mut list = el(control::WINDOW, "Items View", "UIItemsView", None, [170, 0, 600, 900]);
        list.children = files.collect();
        // The Content view: its name column has another class.
        let mut found = el(control::LIST_ITEM, "found", "UIItem", None, [174, 930, 598, 24]);
        found.children = vec![
            UiaElement {
                automation_id: "System.ItemNameDisplay".into(),
                ..el(
                    control::EDIT,
                    "Name",
                    "UISmartProperty",
                    Some("found"),
                    [196, 930, 200, 19],
                )
            },
            el(control::EDIT, "Size", "UIProperty", Some("2 KB"), [400, 930, 200, 19]),
        ];
        // A real text box in a row, and such a field outside a file, stay fields.
        let mut row = el(control::LIST_ITEM, "Task", "ListBoxItem", None, [174, 900, 598, 24]);
        row.children = vec![el(control::EDIT, "Note", "TextBox", Some("call"), [196, 900, 200, 19])];
        let loose = el(control::EDIT, "Tags", "UIProperty", Some("work"), [800, 0, 100, 19]);
        let start = |_| Some(1000);
        let target = TargetBinding {
            pid: 42,
            start_time: 1000,
        };
        let roots = [&list, &row, &found, &loose].map(|e| to_ax(e, &start));
        let (table, truncated) = element_table(&roots, target, [1920, 1080]);
        let has = |role: &str| -> Vec<_> {
            let of = table.iter().filter(|e| e.role == role);
            of.map(|e| (e.title.as_deref().unwrap(), e.value.as_deref())).collect()
        };
        let rows = has("row");
        assert_eq!((rows.len(), truncated), (33, false), "{rows:?}");
        let says = Some("12/22/2026 3:05 AM, Text Document, 1 KB");
        assert_eq!((rows[0], rows[30]), (("report 00", says), ("report 30", says)));
        assert_eq!(rows[31..], [("Task", None), ("found", Some("2 KB"))]);
        assert_eq!(has("field"), [("Tags", Some("work")), ("Note", Some("call"))]);
    }

    #[test]
    fn the_table_says_whether_a_switch_is_on() {
        let shown = |control_type, toggle, selected| {
            let e = UiaElement {
                control_type,
                toggle,
                selected,
                ..Default::default()
            };
            to_ax(&e, &|_| None).value
        };
        for (toggle, says) in [(0, OFF), (1, ON), (2, MIXED)] {
            for kind in [control::CHECK_BOX, control::BUTTON, control::MENU_ITEM] {
                assert_eq!(shown(kind, Some(toggle), None).as_deref(), Some(says));
            }
        }
        assert_eq!(shown(control::CHECK_BOX, Some(9), None), None, "not a state we know");
        assert_eq!(shown(control::RADIO_BUTTON, None, Some(true)).as_deref(), Some(ON));
        assert_eq!(shown(control::RADIO_BUTTON, None, Some(false)).as_deref(), Some(OFF));
        assert_eq!(shown(control::TAB_ITEM, None, Some(true)).as_deref(), Some(ON));
        for (kind, selected) in [
            (control::TAB_ITEM, Some(false)),
            (control::LIST_ITEM, Some(true)),
            (control::BUTTON, None),
        ] {
            assert_eq!(shown(kind, None, selected), None, "{kind}");
        }
        assert!(!(ON.to_string() + OFF + MIXED).contains(char::is_alphanumeric));
        let field = UiaElement {
            control_type: control::COMBO_BOX,
            value: Some("Blue".into()),
            toggle: Some(1),
            ..Default::default()
        };
        assert_eq!(to_ax(&field, &|_| None).value.as_deref(), Some("Blue"));
        let secret = UiaElement {
            is_password: true,
            ..field
        };
        assert_eq!(to_ax(&secret, &|_| None).value, None);
    }

    #[test]
    fn values_are_read_for_plain_fields_only() {
        assert!(reads_value(control::EDIT, false, false));
        assert!(!reads_value(control::EDIT, true, false), "password field");
        assert!(!reads_value(control::EDIT, false, true), "under a password field");
        assert!(!reads_value(control::BUTTON, false, false));
        assert!(!reads_value(control::DOCUMENT, false, false), "documents can be huge");
        assert_eq!(clip_value(&"x".repeat(500)).len(), MAX_VALUE_CHARS);
        assert!(
            !property::CACHED.contains(&30045) && !property::DIALOG.contains(&30045),
            "the value is never in the cache request"
        );
    }
    #[test]
    fn background_refuses_focus_stealing_actions() {
        // #747: in Background mode, Focus and Press-on-a-field (which plans
        // to Focus) would steal the foreground window. Refuse recoverably.
        let button = UiaElement {
            control_type: control::BUTTON,
            patterns: Patterns {
                invoke: true,
                ..Default::default()
            },
            ..Default::default()
        };
        let field = UiaElement {
            control_type: control::EDIT,
            patterns: Patterns {
                value: true,
                ..Default::default()
            },
            ..Default::default()
        };
        let err = plan_act(&button, &AxAction::Focus, None, true).unwrap_err();
        assert!(err.starts_with("background_focus"), "{err}");
        let err = plan_act(&field, &AxAction::Press, None, true).unwrap_err();
        assert!(err.starts_with("background_focus"), "{err}");
        // Invoke and SetValue still run in Background.
        assert_eq!(plan_act(&button, &AxAction::Press, None, true).unwrap(), UiaAct::Invoke);
        assert!(matches!(
            plan_act(&field, &AxAction::Insert("x".into()), Some(""), true).unwrap(),
            UiaAct::SetValue(_)
        ));
        // Drive mode (background=false) keeps Focus.
        assert_eq!(plan_act(&button, &AxAction::Focus, None, false).unwrap(), UiaAct::Focus);
    }
}
