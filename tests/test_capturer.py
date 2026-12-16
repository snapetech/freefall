"""Offline capture recovery with generated pixels and a deterministic clock."""

from types import SimpleNamespace

import pytest
from PIL import Image

from freefall.capture import capturer
from freefall.capture.gate import encode_jpeg
from freefall.types import DisplayGeometry


def capture(colors, times):
    images = iter(Image.new("RGB", (32, 24), color) for color in colors)
    backend = SimpleNamespace(name="synthetic", grab=lambda *_: next(images))
    clock = SimpleNamespace(now=iter(times).__next__)
    return capturer.Capturer(backend, DisplayGeometry(1, 0, 0, 32, 24), clock)


def fail_encode(*args):
    raise OSError("JPEG failed")


def test_encoding_failure_does_not_verify_the_previous_image(monkeypatch):
    c = capture(["black", "white", "white", "white"], [0, 0.1, 0.2, 0.3])
    old = c.capture_once()
    with monkeypatch.context() as m:
        m.setattr(capturer, "encode_jpeg", fail_encode)
        with pytest.raises(OSError, match="JPEG failed"):
            c.capture_once()

    new = c.capture_once()
    assert "verified_t" not in old.meta
    assert new is not None and new.changed and new.seq == 2
    assert new.jpeg == encode_jpeg(Image.new("RGB", (32, 24), "white"))
    assert c.capture_once() is None
    assert new.meta["verified_t"] == 0.3


@pytest.mark.parametrize("times, heartbeat", [([0, 0.1], False), ([0, 2, 2.1], True)])
def test_failed_first_frame_or_heartbeat_is_retried(monkeypatch, times, heartbeat):
    c = capture(["black"] * len(times), times)
    if heartbeat:
        c.capture_once()
    with monkeypatch.context() as m:
        m.setattr(capturer, "encode_jpeg", fail_encode)
        with pytest.raises(OSError, match="JPEG failed"):
            c.capture_once()

    retry = c.capture_once()
    assert retry is not None and retry.changed == (not heartbeat)
    assert c.stats["kept"] == (2 if heartbeat else 1)


def test_only_a_successful_push_advances_the_reference(monkeypatch):
    c = capture(["black"] * 3, [0, 0.1, 0.2])

    def fail(frame):
        raise RuntimeError("unavailable")

    with monkeypatch.context() as m:
        m.setattr(c.ring, "push", fail)
        with pytest.raises(RuntimeError, match="unavailable"):
            c.capture_once()
    assert c.stats["kept"] == 0

    # A callback failure happens after the frame became available to readers.
    c.on_frame = fail
    with pytest.raises(RuntimeError, match="unavailable"):
        c.capture_once()
    assert c.capture_once() is None
    assert c.stats["kept"] == 1
    assert c.ring.newest().meta["verified_t"] == 0.2
