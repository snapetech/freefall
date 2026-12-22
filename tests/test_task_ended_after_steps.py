"""A task that ends early after a step ran says so: "try again" alone could
order the same thing twice, and in Background the app may not be in view. The
next request hears which steps ran, never the text they typed. No model, app
or real input."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from brain_host import as_brain_host
from freefall.brain import RunResult
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session
from test_server import client, send

SAID = "Some steps already ran, so check the app before you ask again."
CLICK = ("click", "click 340 330")


def finish(end, ran=(), mode="background", before=()):
    """What the user reads and what the next request hears when a task ends with `end`."""

    async def run():
        s = Session(Config(max_seconds=0.2))
        s.emit, s.mode, s.memory = AsyncMock(), mode, "Recent tasks: none"
        s.acted.extend((s.clock.now() - 5, *line) for line in before)
        task = s.tasks.add("add one ticket", activate=True)
        s.current = task.id

        async def fake_run(_):
            s.acted.extend((s.clock.now(), *line) for line in ran)
            if end == "time limit":
                await asyncio.sleep(30)
            return end

        try:
            brain = SimpleNamespace(run=fake_run, cfg=SimpleNamespace(guide=mode == "guide"), said=[])
            await s.plan(brain, task)
            said = [c.kwargs["message"] for c in s.emit.await_args_list if c.args == ("error",)]
            notes = s.tasks.notes(task.id)
            return said, [row[1] for row in s.history], notes
        finally:
            await s.close()

    return asyncio.run(run())


LOST = RunResult("error", error="ConnectError: getaddrinfo failed")
ENDS = {
    "connection lost": (LOST, "Task failed: ConnectError: getaddrinfo failed"),
    "turn limit": (RunResult("max_turns", turns=6), "Stopped after 6 turns without finishing"),
    "time limit": ("time limit", "Task exceeded its time limit"),
    "the brain's own time limit": (RunResult("timeout"), "Task exceeded its time limit"),
}


@pytest.mark.parametrize("name", ENDS)
def test_the_user_and_the_next_request_hear_that_steps_ran(name):
    end, message = ENDS[name]
    said, history, notes = finish(end, [CLICK])
    assert said == [f"{message}. {SAID}"] and notes == said
    assert len(history) == 1 and history[0].startswith("these steps ran before it ended: click 340 330. not finished (")


@pytest.mark.parametrize("name", ENDS)
def test_nothing_is_added_when_nothing_ran(name):
    end, message = ENDS[name]
    said, history, _ = finish(end)
    assert said == [message]
    assert len(history) == 1 and history[0].startswith("not finished (")


@pytest.mark.parametrize("line", [("scroll", "scroll 10 10 0 300"), ("open", 'open "Mail"'), ("el_focus", "focus #2")])
def test_a_step_that_is_safe_twice_is_not_mentioned(line):
    assert finish(LOST, [line])[0] == [ENDS["connection lost"][1]]


def test_steps_of_an_earlier_task_do_not_count():
    assert finish(LOST, before=[CLICK])[0] == [ENDS["connection lost"][1]]


def test_dry_run_did_nothing():
    assert finish(LOST, [CLICK], mode="dry-run")[0] == [ENDS["connection lost"][1]]


def test_the_typed_text_is_left_out():
    ran = [CLICK, ("type", 'type "my private words"'), ("el_type", 'type #4 "more of them"'), ("press", "press return")]
    _, history, _ = finish(LOST, ran)
    assert "click 340 330; type ...; type ...; press return. " in history[0]
    assert "private" not in history[0] and "more of them" not in history[0]


def test_a_task_the_user_stopped_does_not_say_it():
    said, _, _ = finish(RunResult("stopped", summary="stopped"), [CLICK])
    assert said == ["Task stopped"]


def test_a_finished_task_does_not_say_it():
    said, history, notes = finish(RunResult("done", summary="one ticket is in the basket"), [CLICK])
    assert said == [] and history == notes == ["one ticket is in the basket"]


def test_a_long_reason_keeps_the_sentence():
    said, _, _ = finish(RunResult("error", error="x" * 900), [CLICK])
    assert len(said[0]) == 300 and said[0].endswith(SAID)


@pytest.mark.parametrize(
    "answers,message",
    [
        (["", "refused"], f"Task stopped: command failed or denied. {SAID}"),
        (["refused"], "Task stopped: command failed or denied"),
    ],
)
def test_a_task_that_stops_by_itself_says_it(monkeypatch, answers, message):
    """Through a whole task: the app refuses a step, so the brain stops the task itself."""

    class Planner(FakeProvider):
        async def stream(self, *args, **kwargs):
            yield "click 4 6\nclick 8 6\n"

    as_brain_host(monkeypatch, "windows")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())

    async def run():
        left = list(answers)
        async with asyncio.timeout(20), client("background", platform="windows") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"  # the fake one runs in Dry-run only
            await send(ws, "input.text.append", text="add one ticket")
            while True:
                event = json.loads(await ws.recv())
                data = event["data"]
                if event["type"] == "computer.commands" and (error := left.pop(0)) is not None:
                    result = dict(cmd_id=data["cmds"][0]["cmd_id"], at=1, ok=not error, error=error)
                    await send(ws, "computer.command.results", results=[result])
                if event["type"] == "error":
                    return data["message"]

    assert asyncio.run(run()) == message
