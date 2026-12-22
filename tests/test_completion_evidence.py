"""Completion must not be inferred from a known pre-action screen."""

import asyncio

import pytest

from brain_host import as_brain_host
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.types import Frame
from test_brain import _live
from test_server import client, send, until
from test_instant import NoNetwork
from test_settle_race import frame


@pytest.mark.parametrize(
    "capture, color, before_ack, expected",
    [
        (None, None, False, False),  # no observation at all
        (1.4, "black", False, False),  # changed but captured before the input
        (1.6, "black", False, True),  # changed after input
        (1.5, "black", True, True),  # coarse clock and frame before ack
        (1.6, "white", False, True),  # fresh unchanged heartbeat
        (None, "black", False, False),  # timing missing on a timed capture stream
    ],
)
def test_wire_completion_needs_post_action_evidence(monkeypatch, capture, color, before_ack, expected):
    as_brain_host(monkeypatch, "macos")
    network = NoNetwork(monkeypatch)
    verifier = FakeDecider({"risk": 0, "step_done": 0.99, "needs_replan": 0.0})

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            yield 'type "example"\n'
            yield 'done "typed"\n'

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: verifier)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    async def run():
        async with client("background", platform="macos") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.app_response_timeout_s = 0.15
            # Initial screen definitely predates the action.
            await frame(ws, 18, 1.0, "white", 1.0)
            assert await s.ring.wait_for(lambda f: f.seq == 18 and f.meta.get("captured") == 1.0, 1)
            await send(ws, "input.text.append", text="Enter the example in the field")
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["line"] == 'type "example"'
            if before_ack:
                await frame(ws, 19, 2.0, color, capture)
                assert await s.ring.wait_for(lambda f: f.seq == 19 and f.meta.get("meta_received"), 1)
            await send(ws, "computer.command.results", results=[dict(cmd_id=command["cmd_id"], ok=True, at=1.5)])
            done = (await until(ws, "computer.commands"))["cmds"][0]
            assert done["line"] == 'done "typed"'
            await send(ws, "computer.command.results", results=[dict(cmd_id=done["cmd_id"], ok=True, at=1.7)])
            if color is not None and not before_ack:
                await frame(ws, 19, 2.0, color, capture)
            await asyncio.wait_for(s.job, 3)
            assert len(s.acted) == 1
            assert bool(s.stopped) == (not expected), "unexpected task outcome"
            if not expected:
                error = await until(ws, "error", code="unverified")
                assert "check before retrying" in error["message"]

    asyncio.run(run())
    assert not network.calls
    assert any("step_done" in call["questions"] for call in verifier.calls) == expected


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("mode", ["background", "drive"])
def test_wire_early_completion_and_retry_require_post_action_evidence(monkeypatch, mode, fresh):
    as_brain_host(monkeypatch, "macos")
    network = NoNetwork(monkeypatch)
    verifier = FakeDecider({"risk": 0, "step_done": 0.99, "needs_replan": 0.0})
    turns = []

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            turns.append(1)
            yield 'type "example"\n' if len(turns) == 1 else "press tab\n"

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: verifier)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    async def run():
        async with client(mode, platform="macos", drive_consent=True) as (ws, s):
            assert s.mode == mode
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.app_response_timeout_s = 0.15
            await frame(ws, 18, 1.0, "white", 1.0)
            assert await s.ring.wait_for(lambda f: f.seq == 18 and f.meta.get("captured") == 1.0, 1)
            await send(ws, "input.text.append", text="Enter the example in the field")
            command = (await until(ws, "computer.commands"))["cmds"][0]
            await send(ws, "computer.command.results", results=[dict(cmd_id=command["cmd_id"], ok=True, at=1.5)])
            if fresh:
                await frame(ws, 19, 2.0, "black", 1.6)
            await asyncio.wait_for(s.job, 3)
            assert len(s.acted) == 1
            assert bool(s.stopped) == (not fresh), "unexpected task outcome"
            if not fresh:
                error = await until(ws, "error", code="unverified")
                assert "check before retrying" in error["message"]

    asyncio.run(run())
    assert any("step_done" in call["questions"] for call in verifier.calls) == fresh
    if not fresh:
        assert len(turns) == 1  # no planner retry from a stale observation
    assert not network.calls


def test_late_pre_action_frame_at_turn_start_cannot_trigger_new_input():
    # Between the outer loop's evidence check and the planner acquiring its
    # frame, an old JPEG can arrive. It must not license another action.
    brain, provider, backend, decider = _live(
        ['type "example"\n', 'type "again"\ndone "typed"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.99}),
        early_done_threshold=None,
    )
    execute = brain.executor.execute
    turn = brain._turn

    async def execute_with_frame(cmd, prior):
        result = await execute(cmd, prior)
        if cmd.verb == "type":
            brain.ring.push(Frame(b"after", prior.width, prior.height, brain.clock.now(), meta={"captured": 1.6}))
            result.posted_client_t = 1.5
        return result

    async def turn_with_late_frame(index):
        if index == 2:
            prior = brain.ring.newest()
            brain.ring.push(Frame(b"before", prior.width, prior.height, brain.clock.now(), meta={"captured": 1.4}))
        return await turn(index)

    brain.executor.execute = execute_with_frame
    brain._turn = turn_with_late_frame
    result = asyncio.run(brain.run("enter the example in the field"))
    assert result.status == "unverified" and result.verified_p is None
    assert "check before retrying" in result.error
    assert len(provider.calls) == 1
    assert not any("step_done" in call["questions"] for call in decider.calls)
    # The only executed typing line was the first. No extra input ran.
    assert [t.command for t in result.timings if t.command.startswith("type")] == ['type "example"']
