"""Fresh action evidence survives a capture hold and frame metadata turnover.

Use the real session/frame parsers and fake acknowledged input, with no desktop
capture, operating system input or model-provider calls.
"""

import asyncio
import json

import pytest

from brain_host import as_brain_host
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER
from test_frame_hold_recovery import clear, hold
from test_instant import NoNetwork
from test_server import client, send, until
from test_settle_race import frame, jpeg


async def timestamp(s, seq, captured):
    await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(seq=seq, display=7, captured=captured))))


async def acknowledged_action(ws, s):
    await frame(ws, 18, 1.0, "white", 1.0)
    assert await s.ring.wait_for(lambda f: f.seq == 18 and f.meta.get("captured") == 1.0, 1)
    brain = s.brain(model=FakeProvider())
    work = asyncio.create_task(brain.raw(['type "example"']))
    command = (await until(ws, "computer.commands"))["cmds"][0]
    assert command["line"] == 'type "example"'
    await send(ws, "computer.command.results", results=[dict(cmd_id=command["cmd_id"], ok=True, at=1.5)])
    assert await asyncio.wait_for(work, 2) == ['type "example" (ok)']
    assert len(s.acted) == 1
    return brain


@pytest.mark.parametrize("captured, expected", [(1.6, True), (1.4, False), (None, False)])
def test_completion_after_capture_hold_waits_for_frame_metadata(monkeypatch, captured, expected):
    as_brain_host(monkeypatch, "macos")
    network = NoNetwork(monkeypatch)
    decider = FakeDecider({"risk": 0, "step_done": 0.99})
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: decider)

    async def run():
        async with client("background", platform="macos") as (ws, s):
            brain = await acknowledged_action(ws, s)
            entered = asyncio.Event()
            resumed = asyncio.Event()
            wait_frames = brain._wait_frames

            async def wait_for_recovery():
                entered.set()
                result = await wait_frames()
                resumed.set()
                return result

            monkeypatch.setattr(brain, "_wait_frames", wait_for_recovery)
            await hold(ws, s)
            work = asyncio.create_task(brain._verify_done("typed"))
            await asyncio.wait_for(entered.wait(), 1)
            await clear(ws, s)
            # Frame pixels can be accepted by capture recovery before the
            # metadata message arrives. Deliver both through the real parsers.
            s.media(HEADER.pack(1, 2.0, 19) + jpeg("black"))
            await asyncio.wait_for(resumed.wait(), 1)
            assert s.ring.newest().seq == 19 and not s.ring.newest().meta.get("meta_received")
            if captured is not None:
                await timestamp(s, 19, captured)
            value = await asyncio.wait_for(work, 1)
            assert (value == 0.99) == expected
            assert len(s.acted) == 1

    asyncio.run(run())
    assert any("step_done" in call["questions"] for call in decider.calls) == expected
    assert not network.calls


@pytest.mark.parametrize("captured, expected", [(1.7, True), (1.4, False), (None, False)])
def test_latest_frame_timing_turnover_does_not_end_the_grace_early(monkeypatch, captured, expected):
    as_brain_host(monkeypatch, "macos")
    network = NoNetwork(monkeypatch)
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"risk": 0}))

    async def run():
        async with client("background", platform="macos") as (ws, s):
            brain = await acknowledged_action(ws, s)
            s.media(HEADER.pack(1, 2.0, 19) + jpeg("black"))
            work = asyncio.create_task(brain._has_completion_evidence())
            await asyncio.sleep(0)
            assert not work.done()
            # Older metadata and a newer JPEG arrive before the waiter runs.
            await timestamp(s, 19, 1.6)
            s.media(HEADER.pack(1, 2.1, 20) + jpeg("red"))
            for _ in range(4):
                await asyncio.sleep(0)
            if captured is not None:
                await timestamp(s, 20, captured)
            assert await asyncio.wait_for(work, 1) is expected
            assert len(s.acted) == 1

    asyncio.run(run())
    assert not network.calls


def test_continuously_pending_new_frames_do_not_reset_metadata_deadline(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    network = NoNetwork(monkeypatch)
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"risk": 0}))

    async def run():
        async with client("background", platform="macos") as (ws, s):
            brain = await acknowledged_action(ws, s)
            s.media(HEADER.pack(1, 2.0, 19) + jpeg("black"))
            work = asyncio.create_task(brain._has_completion_evidence())

            async def emit_frames_without_metadata():
                seq = 20
                raw = jpeg("red")
                while True:
                    await asyncio.sleep(0.005)
                    s.media(HEADER.pack(1, 2.1 + seq, seq) + raw)
                    seq += 1

            stream = asyncio.create_task(emit_frames_without_metadata())
            try:
                # Continuous input cannot keep extending the bounded
                # evidence wait. No new action or verifier call is needed.
                assert await asyncio.wait_for(work, 0.5) is False
            finally:
                stream.cancel()
                await asyncio.gather(stream, return_exceptions=True)
            assert len(s.acted) == 1

    asyncio.run(run())
    assert not network.calls


@pytest.mark.parametrize("captured, expected", [(1.6, "done"), (1.4, "unverified")])
def test_task_recovers_after_hold_or_reports_unverified_without_retry(monkeypatch, captured, expected):
    as_brain_host(monkeypatch, "macos")
    network = NoNetwork(monkeypatch)
    decider = FakeDecider({"risk": 0, "step_done": 0.99})
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: decider)

    async def run():
        async with client("background", platform="macos") as (ws, s):
            await frame(ws, 18, 1.0, "white", 1.0)
            assert await s.ring.wait_for(lambda f: f.seq == 18 and f.meta.get("captured") == 1.0, 1)
            brain = s.brain(model=FakeProvider(script='type "example"\ndone "typed"\n'))
            brain.cfg.app_response_timeout_s = 0.03
            brain.cfg.replan_check = False
            entered = asyncio.Event()
            resumed = asyncio.Event()
            wait_frames = brain._wait_frames

            async def wait_for_recovery():
                held = brain._frames_held_now()
                if held:
                    entered.set()
                result = await wait_frames()
                if held:
                    resumed.set()
                return result

            monkeypatch.setattr(brain, "_wait_frames", wait_for_recovery)
            work = asyncio.create_task(brain.run("enter the example in the field"))
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["line"] == 'type "example"'
            await send(ws, "computer.command.results", results=[dict(cmd_id=command["cmd_id"], ok=True, at=1.5)])
            done = (await until(ws, "computer.commands"))["cmds"][0]
            assert done["line"] == 'done "typed"'
            await hold(ws, s)
            await send(ws, "computer.command.results", results=[dict(cmd_id=done["cmd_id"], ok=True, at=1.7)])
            await asyncio.wait_for(entered.wait(), 2)
            await clear(ws, s)
            s.media(HEADER.pack(1, 2.0, 19) + jpeg("black"))
            await asyncio.wait_for(resumed.wait(), 2)
            await timestamp(s, 19, captured)
            result = await asyncio.wait_for(work, 2)
            assert result.status == expected
            assert len(s.acted) == 1
            if expected == "unverified":
                assert result.verified_p is None
                assert "check before retrying" in result.error

    asyncio.run(run())
    assert any("step_done" in call["questions"] for call in decider.calls) == (expected == "done")
    assert not network.calls
