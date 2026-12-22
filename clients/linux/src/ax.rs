//! The core's `Accessibility` over AT-SPI: read the bound target's tree, and
//! act on its elements without the pointer (Action, Component.GrabFocus,
//! EditableText). Generic over the D-Bus seam so it is tested on any OS.

use freefall_client_core::backend::{Accessibility, AxAction};
use freefall_client_core::privacy::{AxNode, ProcessProbe, TargetBinding};
use freefall_client_core::protocol::AxElement;

use crate::atspi::{self, Listed, PRESS_ACTIONS, Source, WindowTarget};

pub struct AtspiAx<S: Source> {
    pub src: S,
    probe: Box<dyn ProcessProbe>,
    /// Objects behind the last tree read (the session re-reads right before acting).
    listed: Vec<Listed>,
    cut: bool,
    last_target: Option<TargetBinding>,
    window: Option<WindowTarget>,
}

impl<S: Source> AtspiAx<S> {
    pub fn new(src: S, probe: Box<dyn ProcessProbe>) -> Self {
        AtspiAx {
            src,
            probe,
            listed: Vec::new(),
            cut: false,
            last_target: None,
            window: None,
        }
    }

    pub fn for_window(src: S, probe: Box<dyn ProcessProbe>, window: WindowTarget) -> Self {
        Self {
            window: Some(window),
            ..Self::new(src, probe)
        }
    }
}

impl<S: Source> Accessibility for AtspiAx<S> {
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.last_target = None;
        self.listed.clear();
        self.cut = false;
        let (roots, listed, cut) = match &self.window {
            Some(window) if window.owner == target => {
                atspi::read_window(&mut self.src, window, self.probe.as_ref(), frame)
            }
            Some(_) => Err("stale_target".into()),
            None => atspi::read_tree(&mut self.src, target, self.probe.as_ref(), region, frame),
        }?;
        self.listed = listed;
        self.cut = cut;
        self.last_target = Some(target);
        Ok(roots)
    }

    fn cut_short(&self) -> bool {
        self.cut
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        if self.last_target != Some(target) || self.probe.start_time(target.pid) != Some(target.start_time) {
            return Err("stale_target".into());
        }
        let rect = [element.x, element.y, element.w, element.h];
        let found = atspi::find(
            &self.listed,
            &element.role,
            element.title.as_ref(),
            element.label.as_ref(),
            rect,
        )
        .ok_or("stale_target")?
        .obj
        .clone();
        if let Some(window) = &self.window {
            window.check_element(&mut self.src, self.probe.as_ref(), &found)?;
        }
        match action {
            AxAction::Press => self.src.do_action(&found, &PRESS_ACTIONS).map(|_| "ax-press"),
            AxAction::Focus => self.src.grab_focus(&found).map(|_| "ax-focus"),
            AxAction::Insert(text) => self.src.insert_text(&found, text).map(|_| "ax-insert"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::atspi::tests::{Alive, FakeBus, obj};
    use freefall_client_core::backend::Capture;
    use freefall_client_core::privacy::CapturePlan;
    use freefall_client_core::privacy::element_table;
    use std::collections::HashMap;

    #[test]
    fn window_scope_excludes_a_same_process_sibling_and_expires_on_close() {
        let owner = TargetBinding { pid: 10, start_time: 7 };
        let probe = || Box::new(Alive(HashMap::from([(10, 7)])));
        let mut bus = FakeBus::fixture();
        let app = obj(":1.5", "/org/a11y/atspi/accessible/root");
        let first = obj(":1.5", "/w");
        let sibling = obj(":1.5", "/sibling");
        let sibling_button = obj(":1.5", "/sibling-button");
        let title = "Freefall Fixture";
        let window = WindowTarget::select(&mut bus, owner, &*probe(), title).unwrap();
        bus.nodes.get_mut(&app).unwrap().1.push(sibling.clone());
        bus.add(
            sibling.clone(),
            "frame",
            23,
            title,
            [100, 100, 400, 300],
            vec![sibling_button.clone()],
            None,
        );
        bus.add(
            sibling_button.clone(),
            "push button",
            43,
            "Sibling",
            [110, 110, 80, 30],
            vec![],
            None,
        );
        assert!(
            WindowTarget::select(&mut bus, owner, &*probe(), title)
                .unwrap_err()
                .contains("more than one")
        );

        let mut ax = AtspiAx::for_window(bus, probe(), window.clone());
        ax.src.info_reads.clear();
        let region = [0.0, 0.0, 320.0, 240.0];
        let size = [320, 240];
        let (table, _) = element_table(&ax.tree(owner, region, size).unwrap(), owner, size);
        assert!(!ax.src.info_reads.contains(&sibling_button));
        assert!(!table.iter().any(|e| e.title.as_deref() == Some("Sibling")));
        let plan = CapturePlan {
            region: [0.0, 0.0, 320.0, 240.0],
            keep: Some(vec![[0.0, 0.0, 320.0, 240.0]]),
            windows: Some(1),
        };
        let mut capture = crate::window::WindowCapture::new(FakeBus::fixture(), probe(), window.clone()).unwrap();
        let frame = capture.grab(1, &plan).unwrap();
        assert_eq!((frame.width, frame.height, frame.owner), (320, 240, Some(owner)));
        let go = table.iter().find(|e| e.title.as_deref() == Some("Go")).unwrap();
        let sibling_control = freefall_client_core::protocol::AxElement {
            title: Some("Sibling".into()),
            ..go.clone()
        };
        assert!(ax.act(owner, &sibling_control, &AxAction::Press).is_err());
        assert_eq!(ax.act(owner, go, &AxAction::Press), Ok("ax-press"));
        assert_eq!(ax.src.acted, vec![("press".into(), obj(":1.5", "/go"))]);

        let go_object = obj(":1.5", "/go");
        ax.src
            .nodes
            .get_mut(&first)
            .unwrap()
            .1
            .retain(|child| child != &go_object);
        ax.src.nodes.get_mut(&sibling).unwrap().1.push(go_object);
        assert!(
            ax.act(owner, go, &AxAction::Press)
                .unwrap_err()
                .contains("outside the selected window")
        );

        ax.src.nodes.get_mut(&app).unwrap().1.retain(|child| child != &first);
        assert!(
            ax.act(owner, go, &AxAction::Press)
                .unwrap_err()
                .contains("stale_target")
        );
        assert!(ax.tree(owner, region, size).unwrap_err().contains("stale_target"));
        assert_eq!(ax.src.acted.len(), 1);
        let mut capture = crate::window::WindowCapture::new(ax.src, probe(), window).unwrap();
        assert!(capture.grab(1, &plan).unwrap_err().contains("stale_target"));
    }

    #[test]
    fn acts_on_the_listed_object_and_refuses_stale_ones() {
        let target = TargetBinding { pid: 10, start_time: 7 };
        let mut ax = AtspiAx::new(FakeBus::fixture(), Box::new(Alive(HashMap::from([(10, 7)]))));
        let region = [100.0, 100.0, 400.0, 300.0];
        let roots = ax.tree(target, region, [400, 300]).unwrap();
        let (table, _) = element_table(&roots, target, [400, 300]);
        let go = table.iter().find(|e| e.title.as_deref() == Some("Go")).unwrap().clone();
        let name = table
            .iter()
            .find(|e| e.title.as_deref() == Some("Name"))
            .unwrap()
            .clone();
        assert_eq!(ax.act(target, &go, &AxAction::Press), Ok("ax-press"));
        assert_eq!(ax.act(target, &name, &AxAction::Focus), Ok("ax-focus"));
        assert_eq!(ax.act(target, &name, &AxAction::Insert("hi".into())), Ok("ax-insert"));
        assert_eq!(
            ax.src.acted,
            vec![
                ("press".into(), obj(":1.5", "/go")),
                ("focus".into(), obj(":1.5", "/name")),
                ("insert hi".into(), obj(":1.5", "/name"))
            ]
        );
        let mut moved = go.clone();
        moved.x += 5;
        assert_eq!(ax.act(target, &moved, &AxAction::Press), Err("stale_target".into()));
        let other = TargetBinding { pid: 20, start_time: 9 };
        assert_eq!(ax.act(other, &go, &AxAction::Press), Err("stale_target".into()));
        // A password field is never in the table, so it can not be typed into.
        let pw = AxElement {
            role: "field".into(),
            title: Some("Password".into()),
            x: 10,
            y: 40,
            w: 200,
            h: 24,
            ..Default::default()
        };
        assert_eq!(
            ax.act(target, &pw, &AxAction::Insert("x".into())),
            Err("stale_target".into())
        );
    }
}
