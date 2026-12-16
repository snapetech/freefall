"""Hold transitions through the real session, gate and acknowledging wire.

Synthetic frames and fake models only: no desktop capture or OS input.
"""

import asyncio
import json

import pytest

from brain_host import as_brain_host
from freefall.providers.fake import FakeProvider
from freefall.safety import acting
from test_frames_held import HELD, state
from test_server import ack, client, frame, send, until


@pytest.fixture(autouse=True)
def acting_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(acting, "lock_path", lambda: tmp_path / "acting.lock")


async def finish(ws, work):
    """Acknowledge every delivered command, including an unexpected one.

    A regression fails on the delivered lines, rather than hanging on the
    client's missing acknowledgement or hiding it behind a timeout.
    """
    commands = []
    while not work.done():
        receive = asyncio.create_task(ws.recv())
        try:
            done, _ = await asyncio.wait({receive, work}, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            assert done, "session did not finish"
            if receive in done:
                event = json.loads(receive.result())
                if event["type"] == "computer.commands":
                    for c in event["data"]["cmds"]:
                        commands.append(c)
                        await ack(ws, c)
        finally:
            receive.cancel()
            await asyncio.gather(receive, return_exceptions=True)
    return commands, await work


def act(s, entry, lines):
    return s.live_act(lines) if entry == "live" else s.call("act", lines=lines)


@pytest.mark.parametrize("entry", ["live", "mcp", "planner"])
def test_a_hold_before_the_first_ack_stops_the_remaining_commands(entry):
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            lines = ["click 10 10", "click 20 20"]
            if entry == "planner":
                b = s.brain(planning=True, model=FakeProvider(script='click 10 10\nclick 20 20\ndone "ok"\n'))
                b.cfg.verify_done = False
                b.cfg.early_done_threshold = None
                b.cfg.replan_check = False
                b.cfg.frames_held_max_s = 0.2
                work = asyncio.create_task(b.run("click the two fixture buttons"))
            else:
                work = asyncio.create_task(act(s, entry, lines))
            first = (await until(ws, "computer.commands"))["cmds"][0]
            assert first["line"] == lines[0]
            await state(ws, frames_held=HELD)
            await ack(ws, first)
            commands, result = await finish(ws, work)
            assert commands == []
            assert s.frames_held is not None
            if entry == "planner":
                assert result.status != "done"
                assert not any(c.startswith("done ") and c.endswith("(ok)") for c in b.confirmed)
            else:
                assert result[0] == "click 10 10 (ok)"
                assert len(result) == 2 and "held:" in result[1]

    asyncio.run(run())


@pytest.mark.parametrize("recover_before_send", [False, True])
def test_a_hold_during_the_last_label_invalidates_that_commands_frame(monkeypatch, recover_before_send):
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            label = s.label

            async def hold_in_label(value):
                if value == "Working":
                    s.note_frames_held(HELD)
                    if recover_before_send:
                        s.note_frames_held(None)
                        s.media(frame(18))
                await label(value)

            monkeypatch.setattr(s, "label", hold_in_label)
            commands, result = await finish(ws, asyncio.create_task(s.live_act(["click 10 10"])))
            assert commands == []
            assert "held:" in result[0]

    asyncio.run(run())


def test_approving_a_confirmation_after_a_hold_does_not_send_the_action(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["press cmd+delete"]))
            question = await until(ws, "confirm.request")
            await state(ws, frames_held=HELD)
            await send(ws, "confirm.reply", confirm_id=question["confirm_id"], approved=True)
            commands, result = await finish(ws, work)
            assert commands == [] and "held:" in result[0]

    asyncio.run(run())


@pytest.mark.parametrize("op", ["observe", "decide", "live", "mcp"])
def test_a_clear_waits_for_a_new_frame_before_observing_judging_or_acting(op):
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            await state(ws, frames_held=HELD)
            await state(ws)
            if op == "observe":
                request = s.call("observe")
            elif op == "decide":
                request = s.call("decide", questions=[dict(name="saved", kind="predicate", instructions="Saved?")])
            else:
                request = act(s, op, ["click 10 10"])
            work = asyncio.create_task(request)
            await asyncio.sleep(0.03)
            assert not work.done() and not s.pending
            await ws.send(frame(18))
            commands, result = await finish(ws, work)
            if op == "observe":
                assert result["seq"] == 18
            elif op in ("live", "mcp"):
                assert len(commands) == 1 and commands[0]["frame_seq"] == 18
                assert result == ["click 10 10 (ok)"]
            else:
                assert result[0]["name"] == "saved"

    asyncio.run(run())


def test_a_frame_received_while_held_cannot_resume_the_session():
    async def run():
        async with client("background") as (ws, s):
            await state(ws, frames_held=HELD)
            await ws.send(frame(18))
            await state(ws)
            work = asyncio.create_task(s.call("observe"))
            await asyncio.sleep(0.03)
            assert not work.done()
            await ws.send(frame(19))
            assert (await asyncio.wait_for(work, 2))["seq"] == 19

    asyncio.run(run())


def test_an_identical_heartbeat_on_the_same_clock_tick_is_a_fresh_generation(monkeypatch):
    async def run():
        async with client("background") as (_, s):
            original = s.ring.newest()
            monkeypatch.setattr(s.clock, "now", lambda: original.t)
            s.note_frames_held(HELD)
            s.note_frames_held(None)
            b = s.brain(planning=True)
            work = asyncio.create_task(b._wait_frames())
            await asyncio.sleep(0)
            s.media(frame(18))
            assert await asyncio.wait_for(work, 2) is None
            assert s.ring.newest().t == original.t and not s.ring.newest().changed
            assert s.frame_hold(original) is not None and s.frame_hold() is None

    asyncio.run(run())


def test_a_hold_that_cleared_before_the_planner_wait_still_requires_a_new_frame():
    async def run():
        async with client("background") as (ws, s):
            await state(ws, frames_held=HELD)
            await state(ws)
            work = asyncio.create_task(s.brain(planning=True)._wait_frames())
            await asyncio.sleep(0.03)
            assert not work.done()
            await ws.send(frame(18))
            assert await asyncio.wait_for(work, 2) is None

    asyncio.run(run())


def test_a_new_task_keeps_the_planners_hold_wait_instead_of_failing_at_entry():
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            await state(ws, frames_held=HELD)
            await s.start("fill in the fixture form carefully")
            await asyncio.sleep(0.03)
            assert not s.job.done() and s.current is not None
            await s.stop()

    asyncio.run(run())


def test_the_planners_kill_switch_ends_a_recovery_wait_promptly():
    async def run():
        async with client("background") as (ws, s):
            await state(ws, frames_held=HELD)
            await state(ws)
            b = s.brain(planning=True)
            work = asyncio.create_task(b._wait_frames())
            await asyncio.sleep(0.03)
            b.killswitch.trigger("Stop")
            await asyncio.wait_for(work, 1)
            assert b.killswitch.stopped

    asyncio.run(run())


def test_another_hold_during_recovery_refuses_the_waiting_action():
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            await state(ws, frames_held=HELD)
            await state(ws)
            work = asyncio.create_task(s.call("act", lines=["click 10 10"]))
            await asyncio.sleep(0)
            await state(ws, frames_held=HELD)
            with pytest.raises(ValueError, match="held:"):
                await asyncio.wait_for(work, 2)
            assert not s.pending

    asyncio.run(run())


@pytest.mark.parametrize("stop", [False, True])
def test_cancellation_or_stop_during_recovery_sends_no_input(stop):
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            await state(ws, frames_held=HELD)
            await state(ws)
            work = asyncio.create_task(s.call("act", lines=["click 10 10"]))
            await asyncio.sleep(0.03)
            if stop:
                await s.stop()
                with pytest.raises(ValueError, match="interrupted"):
                    await work
            else:
                work.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await work
            assert not s.pending and not s.turn_busy()

    asyncio.run(run())


def test_recovery_timeout_keeps_the_frame_invalid(monkeypatch):
    async def run():
        async with client("background") as (ws, s):
            await state(ws, frames_held=HELD)
            await state(ws)
            wait = s.ring.wait_for

            async def short_wait(predicate, timeout, poll=None):
                return await wait(predicate, min(timeout, 0.03), poll)

            monkeypatch.setattr(s.ring, "wait_for", short_wait)
            for _ in range(2):
                with pytest.raises(ValueError, match="waiting for a fresh frame"):
                    await s.call("observe")
            assert s.frame_hold() is not None

    asyncio.run(run())


def test_mouse_cleanup_still_moves_back_and_releases_during_a_hold():
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            work = asyncio.create_task(s.call("act", lines=["move 4 4", "hold mouse", "click 10 10"]))
            for line in ("move 4 4", "hold mouse"):
                item = (await until(ws, "computer.commands"))["cmds"][0]
                assert item["line"] == line
                if line == "hold mouse":
                    await state(ws, frames_held=HELD)
                await ack(ws, item)
            commands, result = await finish(ws, work)
            assert [c["line"] for c in commands] == ["move 4 4", "release mouse"]
            assert any("click 10 10 (error: held:" in line for line in result)

    asyncio.run(run())


def test_a_key_release_can_still_be_delivered_during_a_hold():
    async def run():
        async with client("background", target_app="FixtureApp") as (ws, s):
            await send(ws, "client.state", frames_held=HELD, held=["shift"])
            await asyncio.sleep(0.05)
            commands, result = await finish(ws, asyncio.create_task(s.brain().raw(["release shift"])))
            assert [c["line"] for c in commands] == ["release shift"]
            assert result == ["release shift (ok)"]

    asyncio.run(run())
