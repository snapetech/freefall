"""Offline checks of Live's visual change detection."""

import asyncio
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from freefall.capture import FrameRing, encode_jpeg
from freefall.live import agent as live
from freefall.live.fake import FakeLiveBackend
from freefall.types import Frame


def frame(image):
    return Frame(encode_jpeg(image, 100), *image.size, 0)


def replay(monkeypatch, frames, *, decline=None):
    ring = FrameRing()
    pending = iter(frames)
    backend = FakeLiveBackend()
    backend.prefers_crops = True
    attempts = []
    clock = SimpleNamespace(now=lambda: ring.seq * 5.0)
    agent = live.LiveAgent(SimpleNamespace(clock=clock, ring=ring), backend, None, None)

    async def wait_for(predicate, timeout):
        capture = next(pending, None)
        if capture is None:
            raise asyncio.CancelledError
        capture.t = clock.now()
        ring.push(capture)
        assert predicate(capture)
        return capture

    async def send(frame, note=""):
        attempts.append(frame)
        return frame.seq != decline

    monkeypatch.setattr(ring, "wait_for", wait_for)
    monkeypatch.setattr(backend, "send_frame", send)
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=clock.now))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(agent._frames())
    return attempts, agent.metrics


@pytest.mark.parametrize(
    "size, expected_samples",
    [
        ((320, 160), [0, 24, 25, 26, 50, 51]),
        # A 160 x 10240 sample is too large to keep. Resample the same baseline.
        ((1, 64), [0, 24, 0, 25, 0, 26, 26, 50, 26, 51]),
    ],
)
def test_live_reuses_only_bounded_samples_of_accepted_frames(monkeypatch, size, expected_samples):
    # A difference of exactly 24 is skipped. Declining 25 leaves 0 as the baseline for 26.
    frames = [frame(Image.new("RGB", size, (v,) * 3)) for v in (0, 24, 25, 26, 50, 51)]
    resize = Image.Image.resize
    samples = []

    def track(image, size, *args, **kwargs):
        if image.mode == "L":
            samples.append(image.getpixel((0, 0)))
        return resize(image, size, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "resize", track)
    attempts, metrics = replay(monkeypatch, frames, decline=3)
    assert [f.seq for f in attempts] == [1, 3, 4, 6]
    assert (metrics.frames_sent, metrics.frames_skipped) == (3, 2)
    assert samples == expected_samples


@pytest.mark.parametrize("mode", ["RGB", "L", "CMYK"])
def test_live_decodes_before_sending_and_crops_the_original_pixels(monkeypatch, mode):
    first = frame(Image.new("RGB", (320, 160), "black"))
    changed = Image.new("RGB", (320, 160), "black")
    changed.paste("red", (0, 0, 32, 32))
    buf = BytesIO()
    changed.convert(mode).save(buf, "JPEG", quality=100)
    last = Frame(buf.getvalue(), *changed.size, 0)
    broken = Frame(last.jpeg[:-40], *changed.size, 0)
    with Image.open(BytesIO(last.jpeg)) as im:
        expected = encode_jpeg(im.convert("RGB").crop((0, 0, 57, 57)), 75)

    copy = Image.Image.copy
    copies = []

    def track(image):
        if image.format == "JPEG" and image.mode == "RGB":
            copies.append(image.size)
        return copy(image)

    monkeypatch.setattr(Image.Image, "copy", track)
    attempts, _ = replay(monkeypatch, [broken, first, last])
    assert [f.seq for f in attempts] == [2, 3]
    assert attempts[-1].meta["crop"] == [0, 0, 57, 57]
    assert attempts[-1].jpeg == expected
    assert copies == []


def test_live_skips_sampling_first_frame_and_size_changes(monkeypatch):
    # These sizes would produce identical samples. Each needs its own full frame.
    frames = [frame(Image.new("RGB", size)) for size in [(64, 32), (320, 160), (640, 320)]]

    def unexpected_resize(*args, **kwargs):
        pytest.fail("a new screen size needs no comparison")

    monkeypatch.setattr(Image.Image, "resize", unexpected_resize)
    attempts, _ = replay(monkeypatch, frames)
    assert attempts == frames


def test_diff_box_does_not_cache_across_calls_with_mutable_images():
    a = Image.new("RGB", (64, 48))
    b = a.copy()
    assert live.diff_box(a, b) == (0.0, None)
    b.paste("white", (16, 12, 32, 24))
    assert live.diff_box(a, b)[1] is not None
