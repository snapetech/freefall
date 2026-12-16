"""Long Live sessions, with synthetic inputs only."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from freefall import bench_live
from freefall.capture.gate import encode_jpeg
from freefall.config import Config
from freefall.live import agent as live
from freefall.live.base import LiveEvent, Usage
from freefall.live.fake import FakeLiveBackend
from freefall.live.resolve import Found, Resolver
from freefall.server.session import Session
from freefall.types import Frame


def session():
    return Session(Config(provider="fake:scripted", decider="local", grounder="", live_provider="fake:fixture"))


def make_agent():
    s = session()
    return live.LiveAgent(s, FakeLiveBackend(), Resolver(None, None, s.ring.newest), None)


def test_long_session_keeps_recent_details_and_lifetime_totals():
    async def run():
        a = make_agent()
        for i in range(1000):
            await a._on_event(LiveEvent("activity", active=True))
            await a._on_event(LiveEvent("error", text=str(i)))
            await a._on_event(LiveEvent("usage", usage=Usage(in_audio=2)))
            await a._tool(LiveEvent("tool_call", name="say", args={"text": str(i)}))
        assert len(a.trace) == live.TRACE_KEPT
        assert a.trace[-1]["args"] == {"text": "999"}
        assert len(a.metrics.tool_calls) == len(a.metrics.speech_events) == live.METRICS_KEPT
        assert len(a.metrics.errors) == 5
        summary = a.summary()
        assert summary["tool_calls"] == 1000
        assert summary["usage"]["in_audio"] == 2000
        assert summary["errors"] == [str(i) for i in range(995, 1000)]

    asyncio.run(run())


def test_long_partial_transcripts_keep_the_client_tail():
    async def run():
        a = make_agent()
        a.s.emit = AsyncMock()
        for role in ("transcript_in", "transcript_out"):
            await a._on_event(LiveEvent(role, text="x" * 5000))
            await a._on_event(LiveEvent(role, text="end"))
        tail = "x" * 397 + "end"
        assert a.user_text == a.agent_text == tail
        await a._on_event(LiveEvent("turn_complete"))
        a.s.emit.assert_awaited_with("live.transcript", role="agent", text=tail, final=True)
        assert a.trace[-1]["agent"] == a.trace[-2]["user"] == tail[-200:]
        await a._on_event(LiveEvent("transcript_in", text="corrected", final=True))
        assert a.user_text == "corrected" and not a.agent_text

    asyncio.run(run())


def test_old_target_ids_expire_without_rebinding_or_authorizing_coordinates():
    async def run():
        a = make_agent()
        assert a._ref(Found(10, 10, "first", "ax", 0)) == "t1"
        for i in range(2, live.REFS_KEPT * 2):
            ref = a._ref(Found(100, 100, "later", "ax", 0))
            assert ref == f"t{i}"
        assert len(a.refs) == live.REFS_KEPT
        assert await a._resolve_line("click @t1") == (None, "unknown ref t1")
        assert not (await a.tool_draw("circle @t1 30"))["ok"]
        assert "raw coordinates" in (await a._resolve_line("click 10 10"))[1]
        assert await a._resolve_line(f"click @{ref}") == ("click 100 100", None)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("line", "resolved"), [('drag @t1 @"new"', "drag 5 5 100 100"), ('drag @"new" @t1', "drag 100 100 5 5")]
)
def test_resolving_a_drag_at_capacity_keeps_both_endpoints(line, resolved):
    a = make_agent()
    a._ref(Found(5, 5, "first", "ax", 0))
    for _ in range(live.REFS_KEPT - 1):
        a._ref(Found(80, 80, "other", "ax", 0))
    a.resolver.find = AsyncMock(return_value=Found(100, 100, "new", "ax", 0))
    assert asyncio.run(a._resolve_line(line)) == (resolved, None)


def test_bench_keeps_full_trace_from_startup_and_counts_every_call(tmp_path, monkeypatch):
    s = session()
    s.ring.push(Frame(encode_jpeg(Image.new("RGB", (64, 64))), 64, 64, 0))
    s.ax_query = AsyncMock(return_value=[{"id": "fixture"}])
    s.ax_windows, s.ax_frame = [[0, 0, 64, 64]], [64, 64]
    start = s.live_start

    async def start_with_calls(provider):
        await start(provider)
        for i in range(500):
            await s.live._tool(LiveEvent("tool_call", name="say", args={"text": str(i)}))
        assert len(s.live.metrics.tool_calls) == live.METRICS_KEPT

    s.live_start = start_with_calls
    bench = bench_live.Bench(s.cfg, freefall=tmp_path, fixture=tmp_path, out_dir=tmp_path)
    bench.fixture_up = AsyncMock()
    proc = Mock(returncode=None, wait=AsyncMock())
    bench.client_up = AsyncMock(return_value=(proc, s, Mock()))
    bench.read_label = AsyncMock(side_effect=[bench_live.EXPECT_SEARCH, bench_live.EXPECT_OPEN])
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda delay: sleep(0))
    result = asyncio.run(
        bench.run_one("live", 1, b"", 24000, (0, 0), live_provider="fake:fixture", planner="fake:scripted", timeout_s=1)
    )
    assert result.ok and result.model_calls == 500 and result.frames_to_model == 1
    trace = json.loads((tmp_path / "trace-live-1.json").read_text())
    assert [entry["args"]["text"] for entry in trace] == [str(i) for i in range(500)]
    assert not s.bench_live_trace
