//! Frames of a portal ScreenCast stream from PipeWire (Linux, `pipewire`
//! feature). The PipeWire loop runs on its own thread and keeps the newest
//! frame; capture takes a copy when it needs one.
//!
//! Only shared-memory buffers in 32-bit RGB layouts are asked for (no DMA-BUF
//! modifiers), so the compositor falls back to buffers the CPU can read.
//!
//! Startup waits for usable pixels, since connecting the stream only starts negotiation.

use std::sync::{Arc, Mutex};

use pipewire as pw;
use pw::properties::properties;
use pw::spa;
use pw::spa::param::video::VideoFormat;
use pw::spa::pod::Pod;

use crate::pixels::PixelFormat;
use crate::portal_dbus::{FrameSource, RawFrame};

type Latest = Arc<Mutex<Option<RawFrame>>>;

// Some compositors offer one fixed frame rate instead of a range (COSMIC
// offers 60/1), so the range asked for must reach past it, or negotiation
// fails with "no more output formats" and no frame ever arrives. 5/1 stays
// the preferred rate where the compositor offers a range.
const MAX_FRAMERATE: u32 = 360;

pub struct PipeWireFrames {
    latest: Latest,
    stop: pw::channel::Sender<()>,
}

impl FrameSource for PipeWireFrames {
    fn latest(&self) -> Option<RawFrame> {
        self.latest.lock().ok()?.clone()
    }
}

impl Drop for PipeWireFrames {
    fn drop(&mut self) {
        let _ = self.stop.send(());
    }
}

fn layout(f: VideoFormat) -> Option<PixelFormat> {
    // Little-endian 32-bit words: BGRx bytes are B, G, R, x.
    match f {
        VideoFormat::BGRx | VideoFormat::BGRA => Some(PixelFormat::BGRX),
        VideoFormat::RGBx | VideoFormat::RGBA => Some(PixelFormat::RGBX),
        _ => None,
    }
}

struct Negotiated {
    ready: Option<std::sync::mpsc::Sender<Result<(), String>>>,
    format: Option<PixelFormat>,
    size: [u32; 2],
}

fn has_visible_pixels(frame: &RawFrame) -> bool {
    frame.data.chunks(frame.stride).take(frame.height as usize).any(|row| {
        row.chunks_exact(4)
            .take(frame.width as usize)
            .any(|p| p[0] | p[1] | p[2] != 0)
    })
}

impl Negotiated {
    fn publish(&mut self, latest: &Latest, frame: RawFrame) {
        // KWin can deliver black placeholder buffers while the portal closes.
        // Ignore alpha/X and row padding. Once started, always replace the
        // previous image, even when the desktop legitimately turns black.
        if self.ready.is_some() && !has_visible_pixels(&frame) {
            return;
        }
        if let Ok(mut slot) = latest.lock() {
            *slot = Some(frame);
            if let Some(tx) = self.ready.take() {
                let _ = tx.send(Ok(()));
            }
        }
    }
}

impl PipeWireFrames {
    pub fn start(fd: zbus::zvariant::OwnedFd, node: u32) -> Result<PipeWireFrames, String> {
        let fd: std::os::fd::OwnedFd = fd.into();
        let latest: Latest = Arc::new(Mutex::new(None));
        let (stop, stop_rx) = pw::channel::channel::<()>();
        let (ready_tx, ready_rx) = std::sync::mpsc::channel::<Result<(), String>>();
        let shared = latest.clone();
        std::thread::Builder::new()
            .name("freefall-pipewire".into())
            .spawn(move || {
                let fail = |tx: &std::sync::mpsc::Sender<Result<(), String>>, e: pw::Error| {
                    let _ = tx.send(Err(format!("pipewire: {e}")));
                };
                pw::init();
                let mainloop = match pw::main_loop::MainLoopRc::new(None) {
                    Ok(m) => m,
                    Err(e) => return fail(&ready_tx, e),
                };
                let context = match pw::context::ContextRc::new(&mainloop, None) {
                    Ok(c) => c,
                    Err(e) => return fail(&ready_tx, e),
                };
                let core = match context.connect_fd_rc(fd, None) {
                    Ok(c) => c,
                    Err(e) => return fail(&ready_tx, e),
                };
                let stream = match pw::stream::StreamBox::new(
                    &core,
                    "freefall-capture",
                    properties! {
                        *pw::keys::MEDIA_TYPE => "Video",
                        *pw::keys::MEDIA_CATEGORY => "Capture",
                        *pw::keys::MEDIA_ROLE => "Screen",
                    },
                ) {
                    Ok(s) => s,
                    Err(e) => return fail(&ready_tx, e),
                };
                let listener = stream
                    .add_local_listener_with_user_data(Negotiated {
                        ready: Some(ready_tx.clone()),
                        format: None,
                        size: [0, 0],
                    })
                    .state_changed(|_, n, _, state| {
                        if let pw::stream::StreamState::Error(reason) = state {
                            if let Some(tx) = n.ready.take() {
                                let _ = tx.send(Err(format!("pipewire stream: {reason}")));
                            }
                        }
                    })
                    .param_changed(|_, n, id, param| {
                        let Some(param) = param else { return };
                        if id != spa::param::ParamType::Format.as_raw() {
                            return;
                        }
                        let mut info = spa::param::video::VideoInfoRaw::default();
                        if info.parse(param).is_ok() {
                            n.format = layout(info.format());
                            n.size = [info.size().width, info.size().height];
                        }
                    })
                    .process(move |stream, n| {
                        let Some(format) = n.format else { return };
                        let Some(mut buffer) = stream.dequeue_buffer() else {
                            return;
                        };
                        let datas = buffer.datas_mut();
                        let Some(d) = datas.first_mut() else { return };
                        let (offset, size, stride) = {
                            let c = d.chunk();
                            (c.offset() as usize, c.size() as usize, c.stride())
                        };
                        let Some(bytes) = d.data() else { return };
                        let [w, h] = n.size;
                        let stride = if stride > 0 { stride as usize } else { w as usize * 4 };
                        let end = offset.saturating_add(size).min(bytes.len());
                        if w == 0
                            || h == 0
                            || end <= offset
                            || end - offset < stride * (h as usize - 1) + w as usize * 4
                        {
                            return;
                        }
                        let frame = RawFrame {
                            width: w,
                            height: h,
                            stride,
                            format,
                            data: bytes[offset..end].to_vec(),
                        };
                        n.publish(&shared, frame);
                    })
                    .register();
                let _listener = match listener {
                    Ok(l) => l,
                    Err(e) => return fail(&ready_tx, e),
                };
                let obj = spa::pod::object!(
                    spa::utils::SpaTypes::ObjectParamFormat,
                    spa::param::ParamType::EnumFormat,
                    spa::pod::property!(
                        spa::param::format::FormatProperties::MediaType,
                        Id,
                        spa::param::format::MediaType::Video
                    ),
                    spa::pod::property!(
                        spa::param::format::FormatProperties::MediaSubtype,
                        Id,
                        spa::param::format::MediaSubtype::Raw
                    ),
                    spa::pod::property!(
                        spa::param::format::FormatProperties::VideoFormat,
                        Choice,
                        Enum,
                        Id,
                        VideoFormat::BGRx,
                        VideoFormat::BGRx,
                        VideoFormat::BGRA,
                        VideoFormat::RGBx,
                        VideoFormat::RGBA
                    ),
                    spa::pod::property!(
                        spa::param::format::FormatProperties::VideoSize,
                        Choice,
                        Range,
                        Rectangle,
                        spa::utils::Rectangle {
                            width: 1920,
                            height: 1080
                        },
                        spa::utils::Rectangle { width: 1, height: 1 },
                        spa::utils::Rectangle {
                            width: 8192,
                            height: 8192
                        }
                    ),
                    spa::pod::property!(
                        spa::param::format::FormatProperties::VideoFramerate,
                        Choice,
                        Range,
                        Fraction,
                        spa::utils::Fraction { num: 5, denom: 1 },
                        spa::utils::Fraction { num: 0, denom: 1 },
                        spa::utils::Fraction {
                            num: MAX_FRAMERATE,
                            denom: 1
                        }
                    ),
                );
                let values: Vec<u8> = match spa::pod::serialize::PodSerializer::serialize(
                    std::io::Cursor::new(Vec::new()),
                    &spa::pod::Value::Object(obj),
                ) {
                    Ok(v) => v.0.into_inner(),
                    Err(_) => {
                        let _ = ready_tx.send(Err("pipewire: format pod".into()));
                        return;
                    }
                };
                let Some(pod) = Pod::from_bytes(&values) else {
                    let _ = ready_tx.send(Err("pipewire: format pod".into()));
                    return;
                };
                let mut params = [pod];
                if let Err(e) = stream.connect(
                    spa::utils::Direction::Input,
                    Some(node),
                    pw::stream::StreamFlags::AUTOCONNECT | pw::stream::StreamFlags::MAP_BUFFERS,
                    &mut params,
                ) {
                    return fail(&ready_tx, e);
                }
                let quit = mainloop.clone();
                let _stop = stop_rx.attach(mainloop.loop_(), move |_| quit.quit());
                drop(ready_tx);
                mainloop.run();
            })
            .map_err(|e| format!("pipewire thread: {e}"))?;
        // Construct first so Drop stops the worker on timeout or a stream error.
        let frames = PipeWireFrames { latest, stop };
        ready_rx
            .recv_timeout(std::time::Duration::from_secs(10))
            .map_err(|e| match e {
                std::sync::mpsc::RecvTimeoutError::Timeout => {
                    "PipeWire: no non-black frame within 10 seconds. Check the selected source and screen visibility."
                }
                std::sync::mpsc::RecvTimeoutError::Disconnected => "PipeWire thread ended before the first frame",
            })??;
        Ok(frames)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn readiness_is_sent_once_after_pixels_are_available() {
        let (tx, rx) = std::sync::mpsc::channel();
        let mut n = Negotiated {
            ready: Some(tx),
            format: Some(PixelFormat::BGRX),
            size: [1, 1],
        };
        let latest = Arc::new(Mutex::new(None));
        assert_eq!(rx.try_recv(), Err(std::sync::mpsc::TryRecvError::Empty));
        let blank = RawFrame {
            width: 1,
            height: 1,
            stride: 8,
            format: PixelFormat::BGRX,
            data: vec![0, 0, 0, 255, 42, 42, 42, 42],
        };
        for _ in 0..2 {
            n.publish(&latest, blank.clone());
            assert!(latest.lock().unwrap().is_none());
            assert_eq!(rx.try_recv(), Err(std::sync::mpsc::TryRecvError::Empty));
        }
        for value in [1, 2, 0] {
            n.publish(
                &latest,
                RawFrame {
                    width: 1,
                    height: 1,
                    stride: 4,
                    format: PixelFormat::BGRX,
                    data: vec![value; 4],
                },
            );
            if value == 1 {
                assert_eq!(rx.try_recv(), Ok(Ok(())));
            }
            assert_eq!(latest.lock().unwrap().as_ref().unwrap().data[0], value);
        }
        assert_eq!(rx.try_recv(), Err(std::sync::mpsc::TryRecvError::Disconnected));
    }
}
