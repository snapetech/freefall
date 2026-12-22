//! Background clicks and scrolls by position in Windows' newer (XAML) apps,
//! pure. Settings, File Explorer's toolbar and most Store apps draw their
//! controls themselves and take input from the system's pointer queue only: a
//! posted WM_LBUTTONDOWN or WM_MOUSEWHEEL arrives and nothing happens. There
//! the control at the point is used through UI Automation instead (`win::ax`),
//! and what has no such control is refused, never reported as done.

use freefall_client_core::backend::AxAction;
use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent;

use crate::uia::{self, UiaAct, UiaElement, control};

/// UIA's FrameworkId of the surfaces that ignore posted mouse messages.
pub const FRAMEWORK: &str = "XAML";

/// Frame pixels per scroll line: the brain's 120 px notch is three lines.
const LINE_PX: f64 = 40.0;

/// ScrollPattern's "leave this axis alone" (UIA_ScrollPatternNoScroll).
pub const NO_SCROLL: f64 = -1.0;

/// What one line asks of the pointer.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Gesture {
    Click {
        x: f64,
        y: f64,
    },
    Scroll {
        x: f64,
        y: f64,
        dx: i64,
        dy: i64,
    },
    /// Another button, a double click, a drag or a held button.
    Other {
        x: f64,
        y: f64,
    },
}

impl Gesture {
    pub fn point(&self) -> (f64, f64) {
        match *self {
            Gesture::Click { x, y } | Gesture::Scroll { x, y, .. } | Gesture::Other { x, y } => (x, y),
        }
    }
}

/// The pointer gesture of a planned line; None for keys and for a move alone.
pub fn gesture(events: &[PlannedEvent]) -> Option<Gesture> {
    use PlannedEvent::*;
    let mut at = None;
    let mut found = None;
    let steps: Vec<&PlannedEvent> = events.iter().filter(|e| !matches!(e, Sleep { .. })).collect();
    for e in &steps {
        match e {
            MouseMove { x, y } if found.is_none() => at = Some((*x, *y)),
            MouseDown { .. } | MouseUp { .. } | Scroll { .. } if found.is_none() => found = at,
            _ => {}
        }
    }
    let (x, y) = found?;
    Some(match steps[..] {
        [
            MouseMove { .. },
            MouseDown { button: Button::Left },
            MouseUp { button: Button::Left },
        ] => Gesture::Click { x, y },
        [MouseMove { .. }, Scroll { dx, dy }] => Gesture::Scroll { x, y, dx: *dx, dy: *dy },
        _ => Gesture::Other { x, y },
    })
}

/// The refusal: the brain hints at `press #N` for this code.
pub fn refused(why: &str) -> String {
    format!("background_click: this app ignores mouse messages in Background mode and {why}")
}

/// The point is on this element (screen pixels, `[left, top, width, height]`).
pub fn covers(rect: [f64; 4], x: f64, y: f64) -> bool {
    x >= rect[0] && y >= rect[1] && x < rect[0] + rect[2] && y < rect[1] + rect[3]
}

/// A click on this element is meant for it. The text and the picture inside a
/// button are not controls: the button around them is.
pub fn is_control(control_type: i32) -> bool {
    !matches!(uia::role(control_type), "text" | "image" | "window" | "group")
}

/// What a left click does to the control under the point. `expanded`: its
/// list or menu is open now, so the click closes it.
pub fn click(e: &UiaElement, expanded: bool) -> Result<UiaAct, String> {
    if !e.is_enabled {
        return Err("element_disabled".into());
    }
    if e.is_password {
        return Err(refused("a password field is never used by element"));
    }
    let act = uia::plan_act(e, &AxAction::Press, None, false)
        .map_err(|_| refused("the control at that point has no action of its own"))?;
    match act {
        // Only a click could put the caret there, and focusing by element
        // is what Background mode never does (#747).
        UiaAct::Focus => Err(refused("a text field takes no click there")),
        _ if e.control_type == control::EDIT => Err(refused("a text field takes no click there")),
        UiaAct::Expand if expanded => Ok(UiaAct::Collapse),
        act => Ok(act),
    }
}

/// One axis of a ScrollPattern: the position in percent, how much of the
/// content shows in percent, and the length of the part that shows in pixels.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Axis {
    pub scrollable: bool,
    pub percent: f64,
    pub view_size: f64,
    pub length: f64,
}

impl Axis {
    /// Where `lines` (positive up or left, as `PlannedEvent::Scroll`) take
    /// this axis; None when it cannot move.
    fn after(&self, lines: i64) -> Option<f64> {
        let hidden = self.length * (100.0 - self.view_size) / self.view_size;
        if !self.scrollable || !hidden.is_finite() || hidden <= 0.0 || !(0.0..=100.0).contains(&self.percent) {
            return None;
        }
        Some((self.percent - lines as f64 * LINE_PX / hidden * 100.0).clamp(0.0, 100.0))
    }
}

/// The new `(horizontal, vertical)` percents for a scroll; None when this
/// element cannot scroll that way, so the one around it is asked.
pub fn scroll(horizontal: Axis, vertical: Axis, dx: i64, dy: i64) -> Option<(f64, f64)> {
    let on = |axis: Axis, lines: i64| if lines == 0 { None } else { axis.after(lines) };
    let (h, v) = (on(horizontal, dx), on(vertical, dy));
    (h.is_some() || v.is_some()).then(|| (h.unwrap_or(NO_SCROLL), v.unwrap_or(NO_SCROLL)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::lines::parse;
    use freefall_client_core::plan::{Mapping, plan};

    fn planned(line: &str) -> Vec<PlannedEvent> {
        let map = Mapping {
            region: [0.0, 0.0, 1000.0, 800.0],
            frame: [1000, 800],
        };
        plan(&parse(line).unwrap(), &map).unwrap()
    }

    fn element(control_type: i32) -> UiaElement {
        UiaElement {
            control_type,
            is_enabled: true,
            ..Default::default()
        }
    }

    #[test]
    fn a_line_is_one_gesture() {
        let (x, y) = (10.5, 20.5);
        assert_eq!(gesture(&planned("click 10 20")), Some(Gesture::Click { x, y }));
        assert_eq!(
            gesture(&planned("scroll 10 20 0 240")),
            Some(Gesture::Scroll { x, y, dx: 0, dy: -6 })
        );
        for other in ["double 10 20", "click 10 20 right", "drag 10 20 300 400"] {
            assert_eq!(gesture(&planned(other)), Some(Gesture::Other { x, y }), "{other}");
        }
        for none in ["move 10 20", "type hello", "press enter", "wait 100"] {
            assert_eq!(gesture(&planned(none)), None, "{none}");
        }
    }

    #[test]
    fn a_pause_inside_a_click_is_still_a_click() {
        let button = Button::Left;
        let events = [
            PlannedEvent::MouseMove { x: 1.0, y: 2.0 },
            PlannedEvent::MouseDown { button },
            PlannedEvent::Sleep { ms: 30 },
            PlannedEvent::MouseUp { button },
        ];
        assert_eq!(gesture(&events), Some(Gesture::Click { x: 1.0, y: 2.0 }));
    }

    #[test]
    fn a_click_is_for_the_control_around_the_text() {
        for inside in [control::TEXT, control::IMAGE, control::WINDOW, 0] {
            assert!(!is_control(inside), "{inside}");
        }
        for own in [
            control::BUTTON,
            control::COMBO_BOX,
            control::LIST_ITEM,
            control::EDIT,
            control::CHECK_BOX,
        ] {
            assert!(is_control(own), "{own}");
        }
        assert!(covers([10.0, 10.0, 5.0, 5.0], 14.9, 10.0));
        assert!(!covers([10.0, 10.0, 5.0, 5.0], 15.0, 10.0));
    }

    #[test]
    fn a_click_uses_the_controls_own_action() {
        let mut switch = element(control::BUTTON);
        switch.patterns.toggle = true;
        assert_eq!(click(&switch, false), Ok(UiaAct::Toggle));
        switch.is_enabled = false;
        assert_eq!(click(&switch, false), Err("element_disabled".into()));

        let mut row = element(control::LIST_ITEM);
        row.patterns.selection_item = true;
        assert_eq!(click(&row, false), Ok(UiaAct::Select));

        // A drop-down opens, and a second click closes it.
        let mut list = element(control::COMBO_BOX);
        list.patterns.expand_collapse = true;
        assert_eq!(click(&list, false), Ok(UiaAct::Expand));
        assert_eq!(click(&list, true), Ok(UiaAct::Collapse));
    }

    #[test]
    fn what_no_action_can_do_is_refused_and_never_ok() {
        let mut field = element(control::EDIT);
        field.patterns.value = true;
        assert!(click(&field, false).unwrap_err().starts_with("background_click: "));
        // A drop-down with nothing to open could only be focused.
        assert!(
            click(&element(control::COMBO_BOX), false)
                .unwrap_err()
                .starts_with("background_click: ")
        );
        // A slider has no single action: said so, with the code that gets a hint.
        assert!(
            click(&element(control::SLIDER), false)
                .unwrap_err()
                .starts_with("background_click: ")
        );
        let mut secret = element(control::EDIT);
        secret.is_password = true;
        secret.patterns.invoke = true;
        assert!(click(&secret, false).is_err());
    }

    #[test]
    fn a_scroll_moves_by_the_pixels_asked_for() {
        // 500 px show a quarter of the content, so 1500 px are hidden.
        let v = Axis {
            scrollable: true,
            percent: 10.0,
            view_size: 25.0,
            length: 500.0,
        };
        let still = Axis { scrollable: false, ..v };
        let (h, down) = scroll(still, v, 0, -3).unwrap();
        assert_eq!(h, NO_SCROLL);
        assert!((down - 18.0).abs() < 1e-9, "{down}"); // 120 of 1500 px
        assert_eq!(scroll(still, v, 0, 30), Some((NO_SCROLL, 0.0))); // up, to the top
        assert_eq!(scroll(still, v, 0, -300), Some((NO_SCROLL, 100.0)));
        assert_eq!(scroll(still, v, -3, 0), None); // no sideways: ask the one around it
        assert_eq!(scroll(still, still, 0, -3), None);
        // Everything shows, or the app gives no usable numbers.
        for view_size in [100.0, 0.0, f64::NAN, -1.0] {
            assert_eq!(scroll(still, Axis { view_size, ..v }, 0, -3), None, "{view_size}");
        }
        assert_eq!(scroll(still, Axis { percent: -1.0, ..v }, 0, -3), None);
    }
}
