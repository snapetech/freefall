//! Planned events to Linux input operations, and the background-mode rule.
//!
//! Background mode never touches the pointer or the keyboard: on Linux it
//! acts only through AT-SPI on the bound target's elements (`press #N`,
//! `type #N`, `focus #N`), so coordinate input is refused there. Drive mode
//! posts system input through XTest (X11) or the RemoteDesktop portal
//! (Wayland); both use the operations below.

use freefall_client_core::backend::Input;
use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;

use crate::keysyms;

#[derive(Debug, Clone, PartialEq)]
pub enum Op {
    /// Absolute pointer position in global points (X11 root pixels).
    Motion {
        x: f64,
        y: f64,
    },
    Button {
        button: Button,
        press: bool,
    },
    /// X button 4 to 7, `count` clicks.
    Scroll {
        x_button: u8,
        count: u32,
    },
    Key {
        keysym: u32,
        press: bool,
    },
    Sleep {
        ms: u64,
    },
}

pub fn ops(events: &[PlannedEvent]) -> Result<Vec<Op>, String> {
    Ok(tracked_ops(events)?.into_iter().map(|(op, _)| op).collect())
}

/// Operations paired with the event that changes held-input state. Scrolls
/// and the synthetic key presses used for Unicode are intentionally untracked:
/// they are complete press/release pairs from the backend's point of view.
pub fn tracked_ops(events: &[PlannedEvent]) -> Result<Vec<(Op, Option<PlannedEvent>)>, String> {
    let mut out = Vec::new();
    for e in events {
        match e {
            PlannedEvent::MouseMove { x, y } => out.push((Op::Motion { x: *x, y: *y }, Some(e.clone()))),
            PlannedEvent::MouseDown { button } => out.push((
                Op::Button {
                    button: *button,
                    press: true,
                },
                Some(e.clone()),
            )),
            PlannedEvent::MouseUp { button } => out.push((
                Op::Button {
                    button: *button,
                    press: false,
                },
                Some(e.clone()),
            )),
            PlannedEvent::Scroll { dx, dy } => {
                for (b, n) in keysyms::scroll_buttons(*dx, *dy) {
                    out.push((Op::Scroll { x_button: b, count: n }, None));
                }
            }
            PlannedEvent::KeyDown { key } => out.push((
                Op::Key {
                    keysym: keysyms::keysym(key)?,
                    press: true,
                },
                Some(e.clone()),
            )),
            PlannedEvent::KeyUp { key } => out.push((
                Op::Key {
                    keysym: keysyms::keysym(key)?,
                    press: false,
                },
                Some(e.clone()),
            )),
            PlannedEvent::Unicode { text } => {
                for c in text.chars() {
                    let keysym = keysyms::char_keysym(c).ok_or("bad_command: control character in text")?;
                    out.push((Op::Key { keysym, press: true }, None));
                    out.push((Op::Key { keysym, press: false }, None));
                }
            }
            PlannedEvent::Sleep { ms } => out.push((Op::Sleep { ms: *ms }, None)),
        }
    }
    Ok(out)
}

pub const BACKGROUND_REFUSAL: &str = "bad_command: background mode on Linux acts on elements only (press #N, type #N, focus #N); pointer and keys need drive mode";

/// Background and dry-run input: posts nothing. Drive mode gets a real backend.
pub struct ElementsOnly;

impl Input for ElementsOnly {
    fn name(&self) -> &'static str {
        "at-spi"
    }
    fn post(
        &mut self,
        _events: &[PlannedEvent],
        mode: Mode,
        _target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        match mode {
            Mode::Background => Err(BACKGROUND_REFUSAL.into()),
            Mode::Drive => Err("bad_command: drive mode was not set up for this session".into()),
            Mode::DryRun | Mode::Guide => Err("bad_command: this mode posts nothing".into()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scroll_commands_keep_the_page_direction() {
        use freefall_client_core::lines::parse;
        use freefall_client_core::plan::{Mapping, plan};

        let map = Mapping {
            region: [0.0, 0.0, 128.0, 96.0],
            frame: [128, 96],
        };
        let scroll = |s: &str| ops(&plan(&parse(s).unwrap(), &map).unwrap()).unwrap();
        assert_eq!(
            scroll("scroll 64 48 0 360")[1..],
            [Op::Scroll { x_button: 5, count: 9 }]
        );
        assert_eq!(
            scroll("scroll 64 48 80 -120")[1..],
            [
                Op::Scroll { x_button: 4, count: 3 },
                Op::Scroll { x_button: 7, count: 2 },
            ]
        );
        assert_eq!(
            scroll("scroll 64 48 -8000 0")[1..],
            [Op::Scroll {
                x_button: 6,
                count: 100
            }]
        );
    }

    #[test]
    fn events_to_ops() {
        let ev = vec![
            PlannedEvent::MouseMove { x: 10.5, y: 20.5 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
            PlannedEvent::Scroll { dx: 0, dy: -2 },
            PlannedEvent::KeyDown { key: "ctrl".into() },
            PlannedEvent::KeyUp { key: "ctrl".into() },
            PlannedEvent::Unicode { text: "é\n".into() },
            PlannedEvent::Sleep { ms: 5 },
        ];
        let o = ops(&ev).unwrap();
        assert_eq!(o[0], Op::Motion { x: 10.5, y: 20.5 });
        assert_eq!(o[3], Op::Scroll { x_button: 5, count: 2 });
        assert_eq!(
            o[4],
            Op::Key {
                keysym: 0xffe3,
                press: true
            }
        );
        assert_eq!(
            &o[6..10],
            &[
                Op::Key {
                    keysym: 0xe9,
                    press: true
                },
                Op::Key {
                    keysym: 0xe9,
                    press: false
                },
                Op::Key {
                    keysym: 0xff0d,
                    press: true
                },
                Op::Key {
                    keysym: 0xff0d,
                    press: false
                },
            ]
        );
        assert!(ops(&[PlannedEvent::KeyDown { key: "hyper".into() }]).is_err());
        assert!(ops(&[PlannedEvent::Unicode { text: "\u{7}".into() }]).is_err());
    }

    #[test]
    fn background_never_posts_coordinates() {
        let mut i = ElementsOnly;
        let r = i.post(&[PlannedEvent::MouseMove { x: 1.0, y: 1.0 }], Mode::Background, None);
        assert_eq!(r, Err(BACKGROUND_REFUSAL.into()));
        assert!(i.post(&[], Mode::Guide, None).is_err());
    }

    #[test]
    fn tracked_ops_preserve_held_events_but_not_ephemeral_input() {
        let ev = vec![
            PlannedEvent::MouseMove { x: 4.0, y: 5.0 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::KeyDown { key: "shift".into() },
            PlannedEvent::Unicode { text: "a".into() },
            PlannedEvent::KeyUp { key: "shift".into() },
        ];
        let tracked = tracked_ops(&ev).unwrap();
        assert_eq!(tracked.len(), 6);
        assert_eq!(tracked[0].1, Some(ev[0].clone()));
        assert_eq!(tracked[1].1, Some(ev[1].clone()));
        assert_eq!(tracked[2].1, Some(ev[2].clone()));
        assert!(tracked[3].1.is_none());
        assert!(tracked[4].1.is_none());
        assert_eq!(tracked[5].1, Some(ev[4].clone()));
    }
}
