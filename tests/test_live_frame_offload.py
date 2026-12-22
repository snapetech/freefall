"""Tests that LiveAgent._frames runs decode/diff/crop off the event loop thread."""

import asyncio
import io
import threading
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from freefall.live.agent import LiveAgent
from freefall.types import Frame


def _jpeg(color=(20, 24, 32), patch_box=None) -> bytes:
    img = Image.new("RGB", (320, 180), color)
    if patch_box is not None:
        ImageDraw.Draw(img).rectangle(patch_box, fill=(255, 80, 80))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return buf.getvalue()


class _FakeRing:
    def __init__(self, frames: list[Frame]):
        self._frames = frames
        self._idx = 0

    async def wait_for(self, pred, timeout=5):
        while self._idx < len(self._frames):
            f = self._frames[self._idx]
            self._idx += 1
            if pred(f):
                return f
        raise asyncio.CancelledError

    def newest(self):
        return self._frames[max(0, self._idx - 1)]


class _FakeBackend:
    name = "fake"
    model = "fake-live"
    max_fps = 100.0
    prefers_crops = True
    idle_s = 0.0

    def __init__(self):
        self.sent: list[tuple[Frame, str]] = []

    async def send_frame(self, frame: Frame, note: str = "") -> bool:
        self.sent.append((frame, note))
        return True


def _make_agent(frames: list[Frame], backend: _FakeBackend, hold_fn=None) -> LiveAgent:
    session = SimpleNamespace(
        ring=_FakeRing(frames),
        clock=SimpleNamespace(now=lambda: 100.0),
        frame_hold=hold_fn,
        frames_held=None,
    )
    agent = LiveAgent.__new__(LiveAgent)
    agent.s = session
    agent.backend = backend
    agent.crop_below = 0.5
    agent.idle_gap_s = 0.0
    agent.busy_hold_s = 1.0
    agent.burst_s = 0.0
    agent.keepalive_s = 60.0
    agent.last_voice_t = 0.0
    agent.last_tool_t = 0.0
    agent.last_act_t = None
    agent.tasks = set()
    agent.metrics = SimpleNamespace(frames_sent=0, frames_skipped=0, crops_sent=0)
    return agent


def test_frames_offloads_prepare_frame_off_event_loop():
    async def run():
        loop_thread = threading.get_ident()
        worker_threads: list[int] = []
        f1 = Frame(_jpeg(), 320, 180, 1.0, seq=1)
        f2 = Frame(_jpeg(patch_box=(10, 10, 30, 30)), 320, 180, 2.0, seq=2)
        f3 = Frame(_jpeg(patch_box=(10, 10, 30, 30)), 320, 180, 3.0, seq=3)
        f4 = Frame(b"not-a-jpeg", 320, 180, 4.0, seq=4)

        backend = _FakeBackend()
        agent = _make_agent([f1, f2, f3, f4], backend)
        orig_prepare = agent._prepare_frame

        def spy(frame, prev):
            worker_threads.append(threading.get_ident())
            return orig_prepare(frame, prev)

        agent._prepare_frame = spy

        with pytest.raises(asyncio.CancelledError):
            await agent._frames()

        assert worker_threads, "_prepare_frame was never called"
        assert all(tid != loop_thread for tid in worker_threads)
        assert agent.metrics.frames_sent == 2
        assert agent.metrics.crops_sent == 1
        assert agent.metrics.frames_skipped == 1  # f3 unchanged; f4 invalid is not counted as skipped
        assert len(backend.sent) == 2
        assert "Screen update:" in backend.sent[1][1]

    asyncio.run(run())


def test_frames_rechecks_hold_after_offloaded_decode():
    async def run():
        f1 = Frame(_jpeg(), 320, 180, 1.0, seq=1)
        hold_state = {"held": False}

        def hold_fn(frame):
            return "held" if hold_state["held"] else None

        backend = _FakeBackend()
        agent = _make_agent([f1], backend, hold_fn=hold_fn)
        orig_prepare = agent._prepare_frame

        def prepare_then_hold(frame, prev):
            res = orig_prepare(frame, prev)
            hold_state["held"] = True
            return res

        agent._prepare_frame = prepare_then_hold

        with pytest.raises(asyncio.CancelledError):
            await agent._frames()

        assert agent.metrics.frames_sent == 0
        assert agent.metrics.frames_skipped == 1
        assert backend.sent == []

    asyncio.run(run())
