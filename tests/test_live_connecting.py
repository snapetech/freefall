"""The session keeps listening while a Live model connects.

A model can take many seconds to answer. The brain reads the client's messages
one at a time and used to wait for the connection first, so Esc twice, Live off
and command results did nothing until it was up or had failed.
Offline: a fake Live model that connects only when the test lets it.
"""

import asyncio
from contextlib import asynccontextmanager

import pytest
from test_live import tone
from test_server import ack, client, send, until

from freefall.live.fake import FakeLiveBackend
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER


class SlowModel(FakeLiveBackend):
    stubborn = False  # goes on after a cancel, as a call that swallows it does
    fails = False

    def __init__(self, made):
        super().__init__("fixture")
        self.connecting, self.answers = asyncio.Event(), asyncio.Event()
        self.closed, self.heard = asyncio.Event(), []
        made.append(self)

    async def connect(self, system, tools):
        self.connecting.set()
        try:
            await self.answers.wait()
        except asyncio.CancelledError:
            if not self.stubborn:
                raise
            await self.answers.wait()
        if self.fails:
            raise ConnectionError("fixture")
        await super().connect(system, tools)

    async def send_audio(self, pcm, rate):
        self.heard.append(pcm)

    async def close(self):
        self.closed.set()
        await super().close()


@asynccontextmanager
async def connecting(monkeypatch, *lines):
    """A client whose Live model is connecting, and whose planner wrote `lines`."""
    made, finish = [], asyncio.Event()

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            for line in lines:
                yield line + "\n"
            await finish.wait()
            yield 'done "ok"\n'

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())
    monkeypatch.setattr("freefall.live.make_backend", lambda *a, **k: SlowModel(made))
    monkeypatch.setattr("freefall.live.fallbacks", lambda spec: ["fake:second"])
    async with client() as (ws, s):
        try:
            first = None
            if lines:
                await send(ws, "input.text.append", text="two clicks")
                first = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "live.start", provider="fake:fixture")
            async with asyncio.timeout(3):
                while not made:
                    await asyncio.sleep(0.005)
                await made[0].connecting.wait()
            yield ws, s, made, first
        finally:
            finish.set()
            for model in made:
                model.answers.set()


def test_esc_twice_stops_the_task_and_the_connection(monkeypatch):
    async def run():
        async with connecting(monkeypatch, "click 4 6") as (ws, s, made, _):
            await send(ws, "computer.input.nack", scope="escape", cmd_ids=[])
            await until(ws, "task.updated", state="stopped")
            await until(ws, "live.state", on=False)
            assert made[0].closed.is_set() and len(made) == 1  # no fallback model after a stop
            assert s.live is None

    asyncio.run(run())


def test_command_results_are_read_and_live_still_comes_on(monkeypatch):
    async def run():
        async with connecting(monkeypatch, "click 4 6", "click 9 9") as (ws, s, made, first):
            await ack(ws, first)
            (second,) = (await until(ws, "computer.commands"))["cmds"]
            assert second["line"] == "click 9 9"
            made[0].answers.set()
            await until(ws, "live.state", on=True)
            assert s.live is not None

    asyncio.run(run())


def test_live_off_and_on_again_while_the_first_model_connects(monkeypatch):
    async def run():
        async with connecting(monkeypatch) as (ws, s, made, _):
            await send(ws, "live.start", provider="fake:fixture")  # already starting: nothing new
            await send(ws, "live.stop")
            await until(ws, "live.state", on=False, provider="fake:fixture")
            assert made[0].closed.is_set() and len(made) == 1

            await send(ws, "live.start", provider="fake:fixture")
            async with asyncio.timeout(3):
                while len(made) < 2:
                    await asyncio.sleep(0.005)
            made[0].answers.set()  # too late: it was turned off
            made[1].answers.set()
            await until(ws, "live.state", on=True)
            assert s.live.backend is made[1]

    asyncio.run(run())


def test_what_the_user_says_meanwhile_goes_to_live_not_to_push_to_talk(monkeypatch):
    async def run():
        async with connecting(monkeypatch) as (ws, s, made, _):
            said = [tone(0.04), tone(0.02)]
            for n, pcm in enumerate(said):
                await ws.send(HEADER.pack(2, 0.5, n) + pcm)
            async with asyncio.timeout(3):
                while len(s.live_waiting_audio) < 2:
                    await asyncio.sleep(0.005)
            assert not s.audio and s.early is None  # nothing to transcribe
            made[0].answers.set()
            await until(ws, "live.state", on=True)
            async with asyncio.timeout(3):
                while len(made[0].heard) < 2:
                    await asyncio.sleep(0.005)
            assert made[0].heard == said and not s.live_waiting_audio

    asyncio.run(run())


@pytest.mark.parametrize("stalled", [False, True])
def test_a_client_that_leaves_ends_the_connection(monkeypatch, stalled):
    monkeypatch.setattr("freefall.server.session.LIVE_TOOL_STOP_WAIT_S", 0.05)

    async def run():
        async with connecting(monkeypatch) as (ws, s, made, _):
            ended, end = asyncio.Event(), s.close

            async def close_model():
                made[0].closed.set()
                if stalled:  # a socket that does not close holds nothing up
                    await made[0].answers.wait()

            async def close_session():
                await end()
                ended.set()

            made[0].close, s.close = close_model, close_session
            await ws.close()
            await asyncio.wait_for(ended.wait(), 3)
            assert made[0].closed.is_set() and len(made) == 1 and s.live is None

    asyncio.run(run())


def test_what_was_said_is_let_go_when_no_model_connects(monkeypatch):
    async def run():
        async with connecting(monkeypatch) as (ws, s, made, _):
            monkeypatch.setattr("freefall.live.fallbacks", lambda spec: [])
            await send(ws, "live.stop")
            await until(ws, "live.state", on=False)
            await send(ws, "live.start", provider="fake:fixture")
            async with asyncio.timeout(3):
                while len(made) < 2:
                    await asyncio.sleep(0.005)
            await ws.send(HEADER.pack(2, 0.5, 0) + tone(0.02))
            async with asyncio.timeout(3):
                while not s.live_waiting_audio:
                    await asyncio.sleep(0.005)
            made[1].fails = True
            made[1].answers.set()
            await until(ws, "live.state", on=False)
            async with asyncio.timeout(3):
                while s.live_is_connecting():
                    await asyncio.sleep(0.005)
            assert s.live_waiting_audio == [] and s.live is None and len(made) == 2

    asyncio.run(run())


@pytest.mark.parametrize("fails", [False, True])
def test_a_model_that_gives_up_late_leaves_the_next_start_alone(monkeypatch, fails):
    monkeypatch.setattr("freefall.server.session.LIVE_TOOL_STOP_WAIT_S", 0.05)

    async def run():
        async with connecting(monkeypatch) as (ws, s, made, _):
            old, first = made[0], s.live_connecting
            old.stubborn, old.fails = True, fails
            await send(ws, "live.stop")
            await until(ws, "live.state", on=False)
            await send(ws, "live.start", provider="fake:fixture")
            async with asyncio.timeout(3):
                while len(made) < 2:
                    await asyncio.sleep(0.005)
            said = tone(0.04)
            await ws.send(HEADER.pack(2, 0.5, 0) + said)
            async with asyncio.timeout(3):
                while not s.live_waiting_audio:
                    await asyncio.sleep(0.005)

            old.answers.set()  # long after it was turned off
            await asyncio.wait([first], timeout=3)
            assert first.done() and old.closed.is_set()
            assert s.live is None and s.live_waiting_audio == [said]
            assert len(made) == 2  # and no fallback for the old start

            made[1].answers.set()
            state = await until(ws, "live.state")  # the next one the client hears
            assert state["on"] is True and s.live.backend is made[1]
            async with asyncio.timeout(3):
                while not made[1].heard:
                    await asyncio.sleep(0.005)
            assert made[1].heard == [said] and old.heard == []

    asyncio.run(run())
