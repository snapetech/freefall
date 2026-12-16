"""A Live pump (events, frames, audio) that dies must end the Live session.

Otherwise Live stays "on" while nothing is heard or seen any more, and the
exception is only gathered (and swallowed) when the session is closed.
"""

import asyncio

from freefall.config import Config
from freefall.live.agent import LiveAgent
from freefall.live.resolve import Resolver
from freefall.server.session import Session


class FailingBackend:
    """A live backend whose event stream (or audio send) breaks."""

    name = "failing:test"
    model = "test"
    max_fps = 1.0
    audio_rate = 24000
    prefers_crops = False

    def __init__(self, fail: str):
        self.fail = fail
        self.closed = False

    async def connect(self, system, tools):
        pass

    async def send_audio(self, pcm, rate):
        if self.fail == "audio":
            raise RuntimeError("audio send broke")

    async def send_frame(self, frame, note=""):
        return True

    async def send_text(self, text):
        pass

    async def send_tool_result(self, call_id, name, result):
        pass

    async def events(self):
        if self.fail == "events":
            raise RuntimeError("event stream broke")
        while True:
            await asyncio.sleep(3600)
            yield  # pragma: no cover - only runs when cancelled

    async def close(self):
        self.closed = True


def _run(fail: str) -> LiveAgent:
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local"))
        agent = LiveAgent(s, FailingBackend(fail), Resolver(None, None, lambda: None), None)
        s.live = agent
        await agent.start()
        try:
            for _ in range(200):  # before the fix this never ends and the assert fails
                if s.live is None:
                    break
                await asyncio.sleep(0.01)
            assert s.live is None, "the dead pump left Live running"
            assert any("broke" in e for e in agent.metrics.errors), agent.metrics.errors
        finally:
            if s.live is not None:
                await agent.close()
        return agent

    return asyncio.run(run())


def test_a_dead_event_pump_ends_the_live_session():
    agent = _run("events")
    assert agent.closed


def test_a_dead_audio_pump_ends_the_live_session():
    async def run():
        s = Session(Config(provider="fake:scripted", decider="local"))
        agent = LiveAgent(s, FailingBackend("audio"), Resolver(None, None, lambda: None), None)
        s.live = agent
        await agent.start()
        try:
            agent.audio_q.put_nowait(b"\0\0")  # the send fails as soon as it is dequeued
            for _ in range(200):
                if s.live is None:
                    break
                await asyncio.sleep(0.01)
            assert s.live is None, "the dead pump left Live running"
            assert any("audio send broke" in e for e in agent.metrics.errors), agent.metrics.errors
        finally:
            if s.live is not None:
                await agent.close()

    asyncio.run(run())
