"""The session clock keeps its resolution on Windows before Python 3.13, where
time.monotonic is GetTickCount64 and moves in 15.6 ms steps."""

import asyncio
import time

import pytest
from PIL import Image

from freefall.capture.capturer import Capturer
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.providers.base import StreamTiming
from freefall.types import Frame


@pytest.fixture
def clocks(monkeypatch):
    """That clock pair, with time standing still until a test moves it.
    100.0 is a whole tick, so the few ms a test adds stay inside one."""
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0] // 0.015625 * 0.015625)
    monkeypatch.setattr(time, "perf_counter", lambda: now[0])
    return now


def test_a_change_a_few_ms_after_an_action_is_seen(clocks):
    clock, ring = SessionClock(), FrameRing()
    posted = clock.now()
    clocks[0] += 0.004
    frame = ring.push(Frame(b"jpeg", 64, 40, clock.now()))
    assert asyncio.run(ring.wait_change_after(posted, 0)) is frame


def test_request_marks_share_the_session_clock(clocks):
    clock = SessionClock()
    timing = StreamTiming()
    clocks[0] += 0.002
    timing.mark_headers()
    clocks[0] += 0.002
    timing.mark_token()
    clocks[0] += 0.002
    timing.mark_done()
    marks = (timing.headers_at, timing.first_token_at, timing.done_at)
    assert [clock.from_mono(m) for m in marks] == pytest.approx([0.002, 0.004, 0.006])


def test_a_short_grab_is_not_reported_as_zero(clocks):
    class Backend:
        name = "fake"

        def grab(self, display, max_edge):
            clocks[0] += 0.005
            return Image.new("RGB", (64, 40))

    capturer = Capturer(Backend(), None, SessionClock())
    capturer.capture_once()
    assert capturer.stats["grab_ms"] == 5.0
