//! Background mode for raw lines (click X Y, type, press): window messages
//! posted to the bound target only, pure. The user's pointer never moves and
//! nothing goes to the foreground app: each message is posted to a window
//! the real backend has checked belongs to the target instance (the window
//! under the point for mouse messages, the target's focused window for keys).
//!
//! Element lines (press #N, type #N, focus #N) do not come here: they go
//! through UI Automation patterns ([`crate::uia`]), which is the preferred
//! path. Posted messages do not change the keyboard state, so shortcuts with
//! modifiers (ctrl+s) are refused here: they need drive mode.

use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent;

use crate::keys::{self, Vk};

pub const WM_KEYDOWN: u32 = 0x0100;
pub const WM_KEYUP: u32 = 0x0101;
pub const WM_CHAR: u32 = 0x0102;
pub const WM_MOUSEMOVE: u32 = 0x0200;
pub const WM_LBUTTONDOWN: u32 = 0x0201;
pub const WM_LBUTTONUP: u32 = 0x0202;
pub const WM_RBUTTONDOWN: u32 = 0x0204;
pub const WM_RBUTTONUP: u32 = 0x0205;
pub const WM_MBUTTONDOWN: u32 = 0x0207;
pub const WM_MBUTTONUP: u32 = 0x0208;
pub const WM_MOUSEWHEEL: u32 = 0x020A;
pub const WM_MOUSEHWHEEL: u32 = 0x020E;
pub const MK_LBUTTON: usize = 0x0001;
pub const MK_RBUTTON: usize = 0x0002;
pub const MK_MBUTTON: usize = 0x0010;

/// One message to post. Mouse messages carry the global point; the backend
/// finds the window under it, checks its owner and converts to client
/// coordinates (wheel messages keep screen coordinates, as Windows does).
/// `TypedKey` is a Return or Tab inside typed text, see `typed_key`.
#[derive(Debug, Clone, PartialEq)]
pub enum Msg {
    Mouse { msg: u32, x: f64, y: f64, wparam: usize },
    Wheel { msg: u32, x: f64, y: f64, delta: i16 },
    Key { msg: u32, vk: u16 },
    TypedKey { vk: u16 },
    Char { unit: u16 },
    Sleep { ms: u64 },
}

fn button_msgs(b: Button) -> (u32, u32, usize) {
    match b {
        Button::Left => (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON),
        Button::Right => (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON),
        Button::Middle => (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON),
    }
}

const MODIFIER_NAMES: [&str; 15] = [
    "cmd",
    "win",
    "rightcmd",
    "rightwin",
    "shift",
    "rightshift",
    "control",
    "ctrl",
    "rightcontrol",
    "rightctrl",
    "option",
    "alt",
    "rightoption",
    "rightalt",
    "fn",
];

/// The messages for planned events. Mouse events need a point first (every
/// planned click starts with a move); modifier keys are refused.
pub fn messages(events: &[PlannedEvent]) -> Result<Vec<Msg>, String> {
    if let [PlannedEvent::MouseMove { x, y }] = events {
        return Ok(vec![Msg::Mouse {
            msg: WM_MOUSEMOVE,
            x: *x,
            y: *y,
            wparam: 0,
        }]);
    }
    let mut out = Vec::new();
    let mut at: Option<(f64, f64)> = None;
    let mut buttons = 0usize;
    for e in events {
        match e {
            PlannedEvent::MouseMove { x, y } => at = Some((*x, *y)),
            PlannedEvent::MouseDown { button } | PlannedEvent::MouseUp { button } => {
                let (x, y) = at.ok_or("bad_command: no point for the click")?;
                let (down, up, mk) = button_msgs(*button);
                let msg = if matches!(e, PlannedEvent::MouseDown { .. }) {
                    buttons |= mk;
                    down
                } else {
                    buttons &= !mk;
                    up
                };
                out.push(Msg::Mouse {
                    msg,
                    x,
                    y,
                    wparam: buttons,
                });
            }
            PlannedEvent::Scroll { dx, dy } => {
                let (x, y) = at.ok_or("bad_command: no point for the scroll")?;
                // Same units and signs as drive mode's SendInput records (keys::records).
                let (Some(up), Some(left)) = (keys::wheel_units(*dy), keys::wheel_units(*dx)) else {
                    return Err("scroll distance exceeds the Windows wheel range".into());
                };
                // i16::MIN has no positive twin: refused like any distance out of range.
                let right = left
                    .checked_neg()
                    .ok_or("scroll distance exceeds the Windows wheel range")?;
                for (msg, delta) in [(WM_MOUSEWHEEL, up), (WM_MOUSEHWHEEL, right)] {
                    if delta != 0 {
                        out.push(Msg::Wheel { msg, x, y, delta });
                    }
                }
            }
            PlannedEvent::KeyDown { key } | PlannedEvent::KeyUp { key } => {
                if MODIFIER_NAMES.contains(&key.to_ascii_lowercase().as_str()) {
                    return Err("bad_command: shortcuts with modifiers need drive mode on Windows".into());
                }
                let vk = match keys::virtual_key(key)? {
                    Vk::Code(vk) => vk,
                    Vk::NeedsLayout(c) => {
                        // A punctuation key in background: its character, typed.
                        if matches!(e, PlannedEvent::KeyDown { .. }) {
                            out.extend(
                                keys::utf16_units(&c.to_string())
                                    .into_iter()
                                    .map(|unit| Msg::Char { unit }),
                            );
                        }
                        continue;
                    }
                };
                let msg = if matches!(e, PlannedEvent::KeyDown { .. }) {
                    WM_KEYDOWN
                } else {
                    WM_KEYUP
                };
                out.push(Msg::Key { msg, vk });
            }
            PlannedEvent::Unicode { text } => {
                let typed = keys::typed(text);
                let last_char = typed.iter().rposition(|p| matches!(p, keys::Typed::Unit(_)));
                for (i, piece) in typed.into_iter().enumerate() {
                    match piece {
                        keys::Typed::Key(vk) if Some(i) < last_char => out.push(Msg::TypedKey { vk }),
                        keys::Typed::Key(vk) => {
                            out.push(Msg::Key { msg: WM_KEYDOWN, vk });
                            out.push(Msg::Key { msg: WM_KEYUP, vk });
                        }
                        keys::Typed::Unit(unit) => out.push(Msg::Char { unit }),
                    }
                }
            }
            PlannedEvent::Sleep { ms } => out.push(Msg::Sleep { ms: *ms }),
        }
    }
    Ok(out)
}

/// Firefox and Thunderbird act on a Return by themselves when its character is
/// not the next message, and then act again when the character comes: one Return
/// pressed two buttons.
pub fn acts_on_the_key(class: &str) -> bool {
    class.starts_with("Mozilla")
}

/// The key-down and optional character messages for a Mozilla window. The
/// released bit keeps TranslateMessage from appending a second character after
/// the key-up already in the queue. Return, Tab, Backspace and Escape have no
/// character; space, letters and digits carry one explicitly.
pub fn key_down_once(vk: u16, scan: u32) -> Option<Vec<(u32, usize, isize)>> {
    let unit = match vk {
        0x08 | keys::VK_TAB | keys::VK_RETURN | 0x1B => None,
        0x20 | 0x30..=0x39 => Some(vk),
        0x41..=0x5A => Some(vk + 0x20),
        _ => return None,
    };
    let down = key_lparam(WM_KEYDOWN, scan, false);
    let mut out = vec![(WM_KEYDOWN, vk as usize, down | i32::MIN as isize)];
    out.extend(unit.map(|u| (WM_CHAR, u as usize, down)));
    Some(out)
}

/// The messages (msg, wParam, lParam) of a Return or Tab with more text behind it.
/// An app makes the character of a posted key only when it takes the key, and
/// that character goes behind everything already posted: "a\nb" arrived as
/// "ab\n". So the character is posted here, in its place, and the key carries
/// the "released" bit, which keeps the app from making a second one.
pub fn typed_key(vk: u16, scan: u32) -> [(u32, usize, isize); 3] {
    let down = key_lparam(WM_KEYDOWN, scan, false);
    [
        (WM_KEYDOWN, vk as usize, down | i32::MIN as isize),
        // Return and Tab have the code of their character.
        (WM_CHAR, vk as usize, down),
        (WM_KEYUP, vk as usize, key_lparam(WM_KEYUP, scan, false)),
    ]
}

/// lParam of a WM_KEYDOWN or WM_KEYUP: repeat count 1, the scan code, and
/// for key up the previous-state and transition bits.
pub fn key_lparam(msg: u32, scan: u32, extended: bool) -> isize {
    let mut l = 1u32 | ((scan & 0xFF) << 16);
    if extended {
        l |= 1 << 24;
    }
    if msg == WM_KEYUP {
        l |= (1 << 30) | (1 << 31);
    }
    l as i32 as isize
}

/// lParam with a point: x in the low word, y in the high word, both signed.
pub fn point_lparam(x: i32, y: i32) -> isize {
    (((y as u16 as u32) << 16) | (x as u16 as u32)) as i32 as isize
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_standalone_move_posts_one_mouse_move() {
        let ev = [PlannedEvent::MouseMove { x: -84.75, y: 70.25 }];
        assert_eq!(
            messages(&ev).unwrap(),
            [Msg::Mouse {
                msg: WM_MOUSEMOVE,
                x: -84.75,
                y: 70.25,
                wparam: 0,
            }]
        );
    }

    #[test]
    fn a_click_is_down_and_up_at_the_planned_point() {
        let ev = [
            PlannedEvent::MouseMove { x: 120.5, y: 40.5 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
        ];
        assert_eq!(
            messages(&ev).unwrap(),
            vec![
                Msg::Mouse {
                    msg: WM_LBUTTONDOWN,
                    x: 120.5,
                    y: 40.5,
                    wparam: MK_LBUTTON
                },
                Msg::Mouse {
                    msg: WM_LBUTTONUP,
                    x: 120.5,
                    y: 40.5,
                    wparam: 0
                },
            ]
        );
        assert!(
            messages(&[PlannedEvent::MouseDown { button: Button::Left }]).is_err(),
            "no point"
        );
    }

    #[test]
    fn text_is_chars_and_named_keys_are_key_messages() {
        let ev = [
            PlannedEvent::Unicode { text: "é😀".into() },
            PlannedEvent::KeyDown { key: "return".into() },
            PlannedEvent::KeyUp { key: "return".into() },
            PlannedEvent::KeyDown { key: ";".into() },
            PlannedEvent::KeyUp { key: ";".into() },
        ];
        let m = messages(&ev).unwrap();
        assert_eq!(m.len(), 3 + 2 + 1);
        assert_eq!(
            m[3],
            Msg::Key {
                msg: WM_KEYDOWN,
                vk: 0x0D
            }
        );
        assert_eq!(m[5], Msg::Char { unit: ';' as u16 });
        for alias in ["rightwin", "rightctrl", "rightalt"] {
            assert!(
                messages(&[PlannedEvent::KeyDown { key: alias.into() }]).is_err(),
                "{alias}"
            );
        }
    }

    #[test]
    fn modifier_shortcuts_are_refused_in_background() {
        let ev = [
            PlannedEvent::KeyDown { key: "control".into() },
            PlannedEvent::KeyDown { key: "s".into() },
        ];
        assert!(messages(&ev).unwrap_err().contains("drive mode"));
    }

    #[test]
    fn wheel_deltas_match_drive_mode() {
        let ev = [
            PlannedEvent::MouseMove { x: 1.0, y: 2.0 },
            PlannedEvent::Scroll { dx: -1, dy: -2 },
        ];
        // Lines, positive up and left: 2 lines down, 1 line right.
        assert_eq!(
            messages(&ev).unwrap(),
            vec![
                Msg::Wheel {
                    msg: WM_MOUSEWHEEL,
                    x: 1.0,
                    y: 2.0,
                    delta: -80
                },
                Msg::Wheel {
                    msg: WM_MOUSEHWHEEL,
                    x: 1.0,
                    y: 2.0,
                    delta: 40
                },
            ]
        );
        // The same numbers drive mode sends through SendInput.
        let drive = keys::records(&ev, [0, 0, 100, 100]).unwrap();
        assert_eq!(
            drive[1],
            keys::Record::Mouse {
                dx: 0,
                dy: 0,
                data: -80,
                flags: keys::MOUSEEVENTF_WHEEL
            }
        );
        assert_eq!(
            drive[2],
            keys::Record::Mouse {
                dx: 0,
                dy: 0,
                data: 40,
                flags: keys::MOUSEEVENTF_HWHEEL
            }
        );
    }

    #[test]
    fn lparams_pack_like_win32() {
        assert_eq!(point_lparam(10, 20), 0x0014_000A);
        assert_eq!(point_lparam(-1, 0), 0x0000_FFFF);
        assert_eq!(key_lparam(WM_KEYDOWN, 0x1C, false), 0x001C_0001);
        assert_eq!(key_lparam(WM_KEYUP, 0x1C, false) as u32, 0xC01C_0001);
    }

    #[test]
    fn firefox_gets_no_character_it_could_act_on_a_second_time() {
        assert!(acts_on_the_key("MozillaWindowClass"));
        assert!(!acts_on_the_key("Chrome_RenderWidgetHostHWND"));
        let key = (WM_KEYDOWN, 0x0D, 0x801C_0001_u32 as i32 as isize);
        assert_eq!(key_down_once(keys::VK_RETURN, 0x1C), Some(vec![key]));
        for key in ["tab", "delete", "esc"] {
            let Ok(Vk::Code(vk)) = keys::virtual_key(key) else {
                panic!("{key}")
            };
            assert_eq!(key_down_once(vk, 1).unwrap().len(), 1, "{key}");
        }
        for (key, unit) in [("a", 'a'), ("7", '7'), ("space", ' ')] {
            let Ok(Vk::Code(vk)) = keys::virtual_key(key) else {
                panic!("{key}")
            };
            let got = key_down_once(vk, 1).unwrap();
            assert_eq!(got[1..], [(WM_CHAR, unit as usize, 0x0001_0001)], "{key}");
        }
        for key in ["down", "f5", "home", "forwarddelete"] {
            let Ok(Vk::Code(vk)) = keys::virtual_key(key) else {
                panic!("{key}")
            };
            assert_eq!(key_down_once(vk, 1), None, "{key}");
        }
    }

    #[test]
    fn unicode_newlines_and_tabs_emit_key_messages() {
        let got = messages(&[PlannedEvent::Unicode {
            text: "a\r\n\tb\n".into(),
        }])
        .unwrap();
        let key = |msg, vk| Msg::Key { msg, vk };
        assert_eq!(
            got,
            vec![
                Msg::Char { unit: b'a' as u16 },
                Msg::TypedKey { vk: keys::VK_RETURN },
                Msg::TypedKey { vk: keys::VK_TAB },
                Msg::Char { unit: b'b' as u16 },
                // Nothing is typed behind this one: an ordinary key.
                key(WM_KEYDOWN, keys::VK_RETURN),
                key(WM_KEYUP, keys::VK_RETURN),
            ]
        );
    }

    #[test]
    fn a_typed_key_brings_its_character_and_makes_no_second_one() {
        assert_eq!(
            typed_key(keys::VK_RETURN, 0x1C),
            [
                // Bit 31, "released": TranslateMessage makes no character.
                (WM_KEYDOWN, 0x0D, 0x801C_0001_u32 as i32 as isize),
                (WM_CHAR, '\r' as usize, 0x001C_0001),
                (WM_KEYUP, 0x0D, 0xC01C_0001_u32 as i32 as isize),
            ]
        );
    }
}
