//! Feed the element-table protocol a synthetic frame for one AT-SPI window.
//! ScreenCast supplies no portable mapping from a stream to an AT-SPI object.

use freefall_client_core::backend::{Capture, Frame};
use freefall_client_core::privacy::{CapturePlan, ProcessProbe, WindowInfo};
use freefall_client_core::protocol::DisplayInfo;

use crate::atspi::{Source, WindowTarget};
use crate::pixels::Canvas;

const SIZE: [u32; 2] = [320, 240];
const BOUNDS: [f64; 4] = [0.0, 0.0, SIZE[0] as f64, SIZE[1] as f64];

pub struct WindowCapture<S> {
    src: S,
    probe: Box<dyn ProcessProbe>,
    window: WindowTarget,
    jpeg: Vec<u8>,
}

impl<S: Source> WindowCapture<S> {
    pub fn new(src: S, probe: Box<dyn ProcessProbe>, window: WindowTarget) -> Result<Self, String> {
        Ok(Self {
            src,
            probe,
            window,
            jpeg: Canvas::black(SIZE[0], SIZE[1]).jpeg(75)?,
        })
    }
}

impl<S: Source> Capture for WindowCapture<S> {
    fn displays(&self) -> Vec<DisplayInfo> {
        vec![DisplayInfo {
            id: 1,
            origin: [0.0, 0.0],
            width_pt: BOUNDS[2],
            height_pt: BOUNDS[3],
            scale: 1.0,
        }]
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        (display == 1).then_some(BOUNDS)
    }

    fn windows(&self) -> Vec<WindowInfo> {
        vec![WindowInfo {
            owner: self.window.owner,
            rect: BOUNDS,
            on_screen: true,
        }]
    }

    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        if display != 1 || plan.keep.is_none() {
            return Err("window accessibility requires a Private session".into());
        }
        self.window.bounds(&mut self.src, self.probe.as_ref())?;
        Ok(Frame {
            jpeg: self.jpeg.clone(),
            width: SIZE[0],
            height: SIZE[1],
            owner: Some(self.window.owner),
        })
    }
}
