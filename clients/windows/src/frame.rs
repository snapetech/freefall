//! Captured pixels to the frame that is sent, pure: D3D11 readback rows to a
//! packed BGRA image, the full-screen crop, the Private-mode composite (only
//! the target's own window captures on black, nothing else), downscaling,
//! and the 24-bit BGR rows the JPEG encoder takes.

/// Packed 8-bit BGRA, `width * 4` bytes per row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Bgra {
    pub width: u32,
    pub height: u32,
    pub data: Vec<u8>,
}

/// Frames wider than this are scaled down before encoding (the brain refuses
/// frames over 16 MP, and models see less detail than this anyway).
pub const MAX_WIDTH: u32 = 1920;

/// Whether a captured frame's content size has pixels to read. Windows
/// Graphics Capture sends 0x0 (or negative) sizes while a window is
/// minimized or being resized; such a frame is skipped.
pub fn has_pixels(width: i32, height: i32) -> bool {
    width > 0 && height > 0
}

impl Bgra {
    pub fn black(width: u32, height: u32) -> Bgra {
        let mut data = vec![0u8; width as usize * height as usize * 4];
        for px in data.chunks_exact_mut(4) {
            px[3] = 255;
        }
        Bgra { width, height, data }
    }

    /// Rows of a mapped staging texture (`row_pitch` bytes apart, padded).
    pub fn from_rows(width: u32, height: u32, row_pitch: usize, src: &[u8]) -> Result<Bgra, String> {
        let row = (width as usize)
            .checked_mul(4)
            .ok_or("capture: invalid texture readback layout")?;
        let required_len = row_pitch
            .checked_mul((height as usize).saturating_sub(1))
            .and_then(|offset| offset.checked_add(row))
            .ok_or("capture: invalid texture readback layout")?;
        if row_pitch < row || src.len() < required_len {
            return Err("capture: short texture readback".into());
        }
        let mut data = Vec::with_capacity(row * height as usize);
        for y in 0..height as usize {
            data.extend_from_slice(&src[y * row_pitch..y * row_pitch + row]);
        }
        Ok(Bgra { width, height, data })
    }

    /// Return the same stride and rows as [`to_bgr24`], reusing the final frame's allocation.
    pub fn into_bgr24(mut self) -> (u32, Vec<u8>) {
        let width = self.width as usize;
        let stride = (width * 3).div_ceil(4) * 4;
        for y in 0..self.height as usize {
            // Even with padding, the new stride never exceeds width * 4.
            // Moving forward can't overwrite an unread pixel.
            for x in 0..width {
                let s = (y * width + x) * 4;
                self.data.copy_within(s..s + 3, y * stride + x * 3);
            }
            self.data[y * stride + width * 3..(y + 1) * stride].fill(0);
        }
        self.data.truncate(stride * self.height as usize);
        (stride as u32, self.data)
    }

    fn px(&self, x: u32, y: u32) -> &[u8] {
        let i = (y as usize * self.width as usize + x as usize) * 4;
        &self.data[i..i + 4]
    }
}

fn clamp_rect(r: [f64; 4], w: u32, h: u32) -> Option<[u32; 4]> {
    let x0 = r[0].floor().max(0.0) as i64;
    let y0 = r[1].floor().max(0.0) as i64;
    let x1 = ((r[0] + r[2]).ceil() as i64).min(w as i64);
    let y1 = ((r[1] + r[3]).ceil() as i64).min(h as i64);
    (x1 > x0 && y1 > y0).then_some([x0 as u32, y0 as u32, (x1 - x0) as u32, (y1 - y0) as u32])
}

/// The part of `src` (whose top-left pixel is at global `origin`) inside
/// `region` (global pixels).
pub fn crop(src: &Bgra, origin: [f64; 2], region: [f64; 4]) -> Result<Bgra, String> {
    let local = [region[0] - origin[0], region[1] - origin[1], region[2], region[3]];
    let [x, y, w, h] = clamp_rect(local, src.width, src.height).ok_or("capture: region outside the display")?;
    let mut data = Vec::with_capacity(w as usize * h as usize * 4);
    for row in y..y + h {
        let start = (row as usize * src.width as usize + x as usize) * 4;
        data.extend_from_slice(&src.data[start..start + w as usize * 4]);
    }
    Ok(Bgra {
        width: w,
        height: h,
        data,
    })
}

/// One captured window of the target: its pixels and where they sit
/// (global pixels, top-left), and the parts of it the plan keeps.
pub struct Layer<'a> {
    pub image: &'a Bgra,
    pub origin: [f64; 2],
    pub keep: [f64; 4],
}

/// Private mode: a black frame of `region`, with each layer's own pixels
/// painted inside its `keep` rect, bottom layer first. Pixels from anything
/// but these per-window captures never enter it.
pub fn composite(region: [f64; 4], layers: &[Layer]) -> Bgra {
    let w = region[2].round().max(1.0) as u32;
    let h = region[3].round().max(1.0) as u32;
    let mut out = Bgra::black(w, h);
    for l in layers {
        let local = [l.keep[0] - region[0], l.keep[1] - region[1], l.keep[2], l.keep[3]];
        let Some([x, y, kw, kh]) = clamp_rect(local, w, h) else {
            continue;
        };
        // Find contiguous source columns, then reuse each span across rows.
        let src_x = |ox: u32| region[0] + ox as f64 - l.origin[0];
        let mut ox = x;
        while ox < x + kw {
            let gx = src_x(ox);
            if !(0.0..l.image.width as f64).contains(&gx) {
                ox += 1;
                continue;
            }
            let sx = gx as u32;
            // Usually one run. With fractional origins the global-to-window
            // calculation can repeat or skip a column at a rounding boundary.
            let limit = (x + kw - ox).min(l.image.width - sx);
            let len = (1..limit).find(|&i| src_x(ox + i) as u32 != sx + i).unwrap_or(limit);
            let bytes = len as usize * 4;
            for oy in y..y + kh {
                let gy = region[1] + oy as f64 - l.origin[1];
                if !(0.0..l.image.height as f64).contains(&gy) {
                    continue;
                }
                let s = (gy as usize * l.image.width as usize + sx as usize) * 4;
                let d = (oy as usize * w as usize + ox as usize) * 4;
                let src = &l.image.data[s..s + bytes];
                let dst = &mut out.data[d..d + bytes];
                for (to, from) in dst.chunks_exact_mut(4).zip(src.chunks_exact(4)) {
                    to[..3].copy_from_slice(&from[..3]); // keep the frame opaque
                }
            }
            ox += len;
        }
    }
    out
}

// At 3840x2160 the default width gives exact 2x2 boxes. Add all four
// samples before dividing so the box filter rounds only once.
fn half_size(src: &Bgra, width: u32, height: u32) -> Bgra {
    let mut data = vec![0u8; width as usize * height as usize * 4];
    let stride = src.width as usize * 4;
    for (y, row) in data.chunks_exact_mut(width as usize * 4).enumerate() {
        let start = 2 * y * stride;
        let (top, bottom) = src.data[start..start + 2 * stride].split_at(stride);
        let boxes = top.chunks_exact(8).zip(bottom.chunks_exact(8));
        for ((a, b), pixel) in boxes.zip(row.chunks_exact_mut(4)) {
            for c in 0..4 {
                let sum = a[c] as u16 + a[c + 4] as u16 + b[c] as u16 + b[c + 4] as u16;
                pixel[c] = (sum / 4) as u8;
            }
        }
    }
    Bgra { width, height, data }
}

/// Scale down to at most `max_width` wide (box filter), keeping the aspect.
pub fn downscale(src: Bgra, max_width: u32) -> Bgra {
    if src.width <= max_width {
        return src;
    }
    let w = max_width;
    let h = ((src.height as u64 * w as u64) / src.width as u64).max(1) as u32;
    if src.width as u64 == 2 * w as u64 && src.height as u64 == 2 * h as u64 {
        return half_size(&src, w, h);
    }
    let mut data = vec![0u8; w as usize * h as usize * 4];
    for y in 0..h {
        let y0 = y as u64 * src.height as u64 / h as u64;
        let y1 = ((y as u64 + 1) * src.height as u64 / h as u64).max(y0 + 1);
        for x in 0..w {
            let x0 = x as u64 * src.width as u64 / w as u64;
            let x1 = ((x as u64 + 1) * src.width as u64 / w as u64).max(x0 + 1);
            let mut acc = [0u64; 4];
            for sy in y0..y1 {
                for sx in x0..x1 {
                    let p = src.px(sx as u32, sy as u32);
                    for c in 0..4 {
                        acc[c] += p[c] as u64;
                    }
                }
            }
            let n = (y1 - y0) * (x1 - x0);
            let i = (y as usize * w as usize + x as usize) * 4;
            for c in 0..4 {
                data[i + c] = (acc[c] / n) as u8;
            }
        }
    }
    Bgra {
        width: w,
        height: h,
        data,
    }
}

/// 24-bit BGR rows (GUID_WICPixelFormat24bppBGR), each padded to 4 bytes.
/// Returns the stride and the buffer.
pub fn to_bgr24(src: &Bgra) -> (u32, Vec<u8>) {
    let stride = (src.width as usize * 3).div_ceil(4) * 4;
    let mut out = vec![0u8; stride * src.height as usize];
    for y in 0..src.height as usize {
        for x in 0..src.width as usize {
            let s = (y * src.width as usize + x) * 4;
            let d = y * stride + x * 3;
            out[d..d + 3].copy_from_slice(&src.data[s..s + 3]);
        }
    }
    (stride as u32, out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_capture_frames_have_no_pixels() {
        assert!(!has_pixels(0, 720));
        assert!(!has_pixels(1280, 0));
        assert!(!has_pixels(-1, -1));
        assert!(has_pixels(1280, 720));
    }

    fn solid(w: u32, h: u32, bgr: [u8; 3]) -> Bgra {
        let mut b = Bgra::black(w, h);
        for px in b.data.chunks_exact_mut(4) {
            px[..3].copy_from_slice(&bgr);
        }
        b
    }

    #[test]
    fn readback_strips_row_padding() {
        let mut rows = vec![0u8; 2 * 16];
        rows[..8].copy_from_slice(&[1, 2, 3, 4, 5, 6, 7, 8]);
        rows[16..24].copy_from_slice(&[9, 10, 11, 12, 13, 14, 15, 16]);
        let b = Bgra::from_rows(2, 2, 16, &rows).unwrap();
        assert_eq!(b.data, (1..=16).collect::<Vec<u8>>());
        assert!(Bgra::from_rows(2, 2, 4, &rows).is_err());
        assert!(Bgra::from_rows(2, 3, 16, &rows).is_err());
    }

    #[test]
    fn readback_rejects_overflowing_required_size() {
        assert!(Bgra::from_rows(1, 2, usize::MAX, &[0, 0, 0]).is_err());
        assert!(Bgra::from_rows(1, 3, usize::MAX, &[0, 0]).is_err());
    }

    #[test]
    fn readback_preserves_zero_and_ordinary_dimensions() {
        let empty = Bgra::from_rows(0, 0, 0, &[]).unwrap();
        assert_eq!((empty.width, empty.height, empty.data), (0, 0, Vec::new()));

        let zero_width = Bgra::from_rows(0, 2, 0, &[]).unwrap();
        assert_eq!(
            (zero_width.width, zero_width.height, zero_width.data),
            (0, 2, Vec::new())
        );

        let ordinary = Bgra::from_rows(1, 1, 4, &[1, 2, 3, 4]).unwrap();
        assert_eq!(
            (ordinary.width, ordinary.height, ordinary.data),
            (1, 1, vec![1, 2, 3, 4])
        );
    }

    #[test]
    fn crop_takes_the_region_from_a_display_with_an_origin() {
        let mut d = solid(4, 2, [0, 0, 0]);
        let (x, y, width) = (3, 1, 4);
        d.data[(y * width + x) * 4] = 77; // pixel (3, 1)
        let c = crop(&d, [-4.0, 0.0], [-1.0, 1.0, 1.0, 1.0]).unwrap();
        assert_eq!((c.width, c.height, c.data[0]), (1, 1, 77));
        assert!(crop(&d, [0.0, 0.0], [10.0, 10.0, 5.0, 5.0]).is_err());
    }

    #[test]
    fn composite_holds_only_the_target_windows_on_black() {
        let red = solid(4, 4, [0, 0, 255]);
        let blue = solid(4, 4, [255, 0, 0]);
        // Region 10x6 at (100, 100). Red window at (101, 101), blue at (104, 102) on top of it.
        let layers = [
            Layer {
                image: &red,
                origin: [101.0, 101.0],
                keep: [101.0, 101.0, 4.0, 4.0],
            },
            Layer {
                image: &blue,
                origin: [104.0, 102.0],
                keep: [104.0, 102.0, 4.0, 4.0],
            },
        ];
        let out = composite([100.0, 100.0, 10.0, 6.0], &layers);
        let at = |x: usize, y: usize| out.data[(y * 10 + x) * 4..(y * 10 + x) * 4 + 3].to_vec();
        assert_eq!((out.width, out.height), (10, 6));
        assert_eq!(at(0, 0), vec![0, 0, 0], "padding is black");
        assert_eq!(at(1, 1), vec![0, 0, 255]);
        assert_eq!(at(4, 2), vec![255, 0, 0], "upper window wins");
        assert_eq!(at(9, 0), vec![0, 0, 0]);
        // A keep rect larger than the capture: the uncaptured part stays black.
        let small = solid(1, 1, [9, 9, 9]);
        let out = composite(
            [0.0, 0.0, 3.0, 1.0],
            &[Layer {
                image: &small,
                origin: [0.0, 0.0],
                keep: [0.0, 0.0, 3.0, 1.0],
            }],
        );
        assert_eq!(&out.data[..3], &[9, 9, 9]);
        assert_eq!(&out.data[4..7], &[0, 0, 0]);
    }

    #[test]
    fn composite_keeps_lower_pixels_outside_the_upper_capture() {
        let region = [-3.0, -1.0, 5.0, 3.0];
        let lower = solid(5, 3, [9, 7, 8]);
        let mut upper = solid(3, 2, [0, 7, 8]);
        for (i, pixel) in upper.data.chunks_exact_mut(4).enumerate() {
            pixel[0] = i as u8 + 1;
            pixel[3] = 0;
        }
        // The upper window's keep rect is larger than its captured pixels.
        let layers = [
            Layer {
                image: &lower,
                origin: [-3.0, -1.0],
                keep: region,
            },
            Layer {
                image: &upper,
                origin: [-2.0, -1.0],
                keep: region,
            },
        ];
        let out = composite(region, &layers);
        let expected = [9, 1, 2, 3, 9, 9, 4, 5, 6, 9, 9, 9, 9, 9, 9];
        let pixels: Vec<_> = expected.into_iter().flat_map(|blue| [blue, 7, 8, 255]).collect();
        assert_eq!(out.data, pixels);
    }

    #[test]
    fn composite_keeps_the_pixel_mapping_at_fractional_origins() {
        let mut image = solid(7, 1, [0, 0, 0]);
        for (i, pixel) in image.data.chunks_exact_mut(4).enumerate() {
            pixel[0] = i as u8 + 1;
        }
        let layer = Layer {
            image: &image,
            origin: [0.1, 0.0],
            keep: [1.1, 0.0, 5.0, 1.0],
        };
        // At x=4, (0.1 + 4) - 0.1 rounds just below 4, repeating column 3.
        let out = composite([0.1, 0.0, 7.0, 1.0], &[layer]);
        let blue: Vec<_> = out.data.chunks_exact(4).map(|p| p[0]).collect();
        assert_eq!(blue, [0, 2, 3, 4, 4, 6, 0]);
    }

    /// The per-pixel compositor `composite` replaced: one window lookup per
    /// pixel. The column runs must give the same bytes.
    fn composite_per_pixel(region: [f64; 4], layers: &[Layer]) -> Bgra {
        let w = region[2].round().max(1.0) as u32;
        let h = region[3].round().max(1.0) as u32;
        let mut out = Bgra::black(w, h);
        for l in layers {
            let local = [l.keep[0] - region[0], l.keep[1] - region[1], l.keep[2], l.keep[3]];
            let Some([x, y, kw, kh]) = clamp_rect(local, w, h) else {
                continue;
            };
            for oy in y..y + kh {
                for ox in x..x + kw {
                    let gx = region[0] + ox as f64 - l.origin[0];
                    let gy = region[1] + oy as f64 - l.origin[1];
                    if gx < 0.0 || gy < 0.0 || gx >= l.image.width as f64 || gy >= l.image.height as f64 {
                        continue;
                    }
                    let src = l.image.px(gx as u32, gy as u32);
                    let i = (oy as usize * w as usize + ox as usize) * 4;
                    out.data[i..i + 3].copy_from_slice(&src[..3]);
                }
            }
        }
        out
    }

    struct Rng(u64);

    impl Rng {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }

        /// A whole number in [-span, span] plus a fraction. Region and
        /// origins share these fractions, so global-to-window positions land
        /// just below or above whole columns as often as they do on screen.
        fn coord(&mut self, span: u64) -> f64 {
            const FRACTIONS: [f64; 8] = [0.0, 0.0, 0.1, 0.2, 0.25, 0.3, 0.7, 0.9];
            let whole = (self.next() % (2 * span + 1)) as f64 - span as f64;
            whole + FRACTIONS[(self.next() % 8) as usize]
        }
    }

    #[test]
    fn composite_matches_the_per_pixel_mapping_on_random_layouts() {
        let mut r = Rng(0x9e37_79b9_7f4a_7c15);
        for _ in 0..2_000 {
            let region = [
                r.coord(50),
                r.coord(50),
                r.coord(30).abs() + 1.0,
                r.coord(20).abs() + 1.0,
            ];
            let images: Vec<Bgra> = (0..1 + r.next() % 3)
                .map(|_| {
                    let (w, h) = (1 + r.next() % 40, 1 + r.next() % 30);
                    let data = (0..w * h * 4).map(|_| r.next() as u8).collect();
                    Bgra {
                        width: w as u32,
                        height: h as u32,
                        data,
                    }
                })
                .collect();
            let layers: Vec<Layer> = images
                .iter()
                .map(|image| Layer {
                    image,
                    origin: [r.coord(60), r.coord(60)],
                    keep: [r.coord(60), r.coord(60), r.coord(45).abs(), r.coord(45).abs()],
                })
                .collect();
            assert_eq!(
                composite(region, &layers).data,
                composite_per_pixel(region, &layers).data,
                "region {region:?}"
            );
        }
    }

    #[test]
    fn downscale_keeps_aspect_and_averages() {
        let mut b = solid(4, 2, [0, 0, 0]);
        b.data[0] = 200; // (0,0) blue 200
        let d = downscale(b.clone(), 2);
        assert_eq!((d.width, d.height), (2, 1));
        assert_eq!(d.data[0], 50, "four pixels averaged");
        assert_eq!(downscale(b.clone(), 1920), b, "small frames untouched");
    }

    #[test]
    fn half_size_averages_all_four_channels_once_per_box() {
        let mut src = Bgra::black(4, 4);
        for (i, pixel) in src.data.chunks_exact_mut(4).enumerate() {
            let v = i as u8;
            pixel.copy_from_slice(&[v, 255 - v, 255, v * 13]);
        }
        // First blue box sums to 1 + 11. Averaging each row first would give 2.
        src.data[5 * 4] = 7;
        let small = downscale(src, 2);
        assert_eq!((small.width, small.height), (2, 2));
        assert_eq!(
            small.data,
            [3, 252, 255, 32, 4, 250, 255, 58, 10, 244, 255, 136, 12, 242, 255, 162]
        );
    }

    #[test]
    fn almost_half_size_includes_the_last_row_and_column() {
        for (w, h, expected) in [(3, 4, 63), (4, 5, 42), (5, 5, 28)] {
            let mut src = Bgra::black(w, h);
            let last = src.data.len() - 4;
            src.data[last] = 255;
            let small = downscale(src, 2);
            assert_eq!((small.width, small.height), (2, 2));
            assert_eq!(small.data[12], expected);
        }
    }

    #[test]
    fn bgr24_rows_are_padded_to_four_bytes() {
        let img = Bgra {
            width: 3,
            height: 2,
            data: (1..=24).collect(),
        };
        let (stride, buf) = to_bgr24(&img);
        assert_eq!(stride, 12);
        assert_eq!(&buf[..12], &[1, 2, 3, 5, 6, 7, 9, 10, 11, 0, 0, 0]);
        assert_eq!(&buf[12..], &[13, 14, 15, 17, 18, 19, 21, 22, 23, 0, 0, 0]);
        assert_eq!(img.into_bgr24(), (stride, buf));
    }

    #[test]
    fn owned_bgr24_reuses_the_frame_and_matches_every_padding_width() {
        for width in 0..=17 {
            for height in [0, 1, 2, 9] {
                let mut img = Bgra::black(width, height);
                for (i, byte) in img.data.iter_mut().enumerate() {
                    *byte = (i * 37 + 11) as u8;
                }
                let expected = to_bgr24(&img);
                let storage = (img.data.as_ptr(), img.data.capacity());
                let (stride, rows) = img.into_bgr24();
                assert_eq!((rows.as_ptr(), rows.capacity()), storage);
                assert_eq!((stride, rows), expected, "{width}x{height}");
            }
        }
    }
}
