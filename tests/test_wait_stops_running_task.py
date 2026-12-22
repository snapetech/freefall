"""While a task runs, "wait" or "that's enough" can only mean stop: anything
else that is said then is refused as busy. When nothing runs it is a request.
What counts is the task that ran when the talk keys were released: the
transcript can be late, and another task may have started by then."""

import asyncio

import pytest
from brain_host import as_brain_host
from test_server import client, send, until
from test_voice_e2e import FIRST, RECORDED, finished, local, offline, paused, whisper, wire  # noqa: F401

from freefall.server.session import Session, _means_stop_now


@pytest.mark.parametrize(
    "said",
    [
        "Wait.",
        "Wait, wait!",
        "Hold on.",
        "No, no, no!",
        "Oh no, wait!",
        "Pause.",
        "Please pause.",
        "Okay, that's enough.",
        "That is enough",
        "Enough!",
        "Stop typing.",
        "Stop doing that!",
        "Wait, stop clicking.",
        "Stop right there.",
        "Hold on a second.",
        "Just wait a minute.",
        "No, stop!",
        "Oh, stop!",
        "Just stop.",
        "No, stop it.",
        "Stop, stop, stop, stop.",
        "Stop everything.",
        "Stop the task.",
        "Stop what you're doing.",
        "Stop this.",
    ],
)
def test_phrases_that_mean_stop_during_a_task(said):
    assert _means_stop_now(said)


@pytest.mark.parametrize(
    "said",
    [
        "",
        "No.",
        "Okay.",
        "Please.",
        "Don't stop.",
        "Don't wait.",
        "Do not stop it.",
        "Stop after the third line.",
        "Stop the timer.",
        "Wait for the page to load.",
        "Wait until it is done, then stop typing.",
        "Pause the music.",
        "That's enough for the first page, open the next one.",
        "Type wait.",
    ],
)
def test_other_sentences_do_not(said):
    assert not _means_stop_now(said)


@pytest.mark.parametrize("said", ["Wait!", "That's enough.", "Stop typing.", "No, stop!", "Stop after the third line."])
def test_the_running_task_ends(said, offline, whisper, monkeypatch):  # noqa: F811
    as_brain_host(monkeypatch, "macos")
    whisper.text = RECORDED["en_open_type"]
    stops = "after" not in said

    async def body(c, created, planner):
        c.hold.clear()  # the first command is out and not confirmed yet
        await c.speak("en_open_type")
        await c.wait(lambda e: e["type"] == "computer.commands")
        mark = len(c.events)
        whisper.text = said
        await c.speak("en_stop")
        await c.wait(lambda e: paused(e) or e["type"] == "error", start=mark)
        c.hold.set()
        await c.wait(finished, 10, mark)
        await c.settle()
        assert (c.lines == [FIRST]) is stops
        assert (c.of("task.updated")[-1]["state"] == "stopped") is stops
        assert (c.of("error") == []) is stops

    wire(local("en"), body, monkeypatch)


def test_when_nothing_runs_it_is_a_request(monkeypatch):
    async def run():
        async with client() as (ws, s):
            s.cfg.provider = "fake"
            await send(ws, "input.text.append", text="Wait.", spoken=True)
            assert (await until(ws, "task.updated"))["title"] == "Wait."

    asyncio.run(run())


# ------------------------------------------------------ a late transcript
class Late:
    """Speech to text that answers when the test says so."""

    def __init__(self, monkeypatch, text="Wait."):
        self.asked, self.ready, self.text = asyncio.Event(), asyncio.Event(), text
        monkeypatch.setattr("freefall.server.session.early_enabled", lambda _cfg: False)
        monkeypatch.setattr(Session, "transcribe", self.transcribe)

    async def transcribe(self, _pcm):
        self.asked.set()
        await self.ready.wait()
        if isinstance(self.text, Exception):
            raise self.text
        return self.text


async def type_task(c, text):
    """A typed task whose first command is out and not confirmed yet."""
    c.hold.clear()
    mark = len(c.events)
    await c.send("input.text.append", text=text)
    await c.wait(lambda e: e["type"] == "computer.commands", start=mark)


async def let_it_end(c):
    mark = len(c.events)
    c.hold.set()
    await c.wait(finished, 10, mark)
    await c.settle()


async def answer(c, late, text=None):
    """The transcript arrives (from the app when `text` is given). Returns the
    first thing the app hears about it: Paused, an error or a new task."""
    mark = len(c.events)
    late.ready.set()
    if text is not None:
        await c.wait(lambda e: e["type"] == "error" and e["data"].get("speech_fallback"), start=mark)
        mark = len(c.events)
        await c.send("input.text.append", text=text, spoken=True)
    return await c.wait(lambda e: paused(e) or e["type"] in ("error", "task.updated"), start=mark)


@pytest.mark.parametrize("by_app", [False, True], ids=["brain", "app"])
@pytest.mark.parametrize("first", [False, True], ids=["nothing-ran", "another-task-ran"])
def test_a_late_wait_leaves_a_newer_task_alone(first, by_app, monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def body(c, created, planner):
        late = Late(monkeypatch, OSError("no speech model") if by_app else "Wait.")
        if first:
            await type_task(c, "task A")
        await c.speak("en_stop")
        await late.asked.wait()
        if first:
            await let_it_end(c)
        await type_task(c, "task B")
        said = await answer(c, late, "Wait." if by_app else None)
        assert said["type"] == "error" and not said["data"].get("speech_fallback")
        await let_it_end(c)
        assert not any(paused(e) for e in c.events)
        assert c.of("task.updated")[-1]["title"] == "task B"
        assert c.of("task.updated")[-1]["state"] == "done"

    wire(local("en"), body, monkeypatch)


@pytest.mark.parametrize("by_app", [False, True], ids=["brain", "app"])
def test_a_late_wait_still_stops_the_task_it_was_said_to(by_app, monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def body(c, created, planner):
        late = Late(monkeypatch, OSError("no speech model") if by_app else "Wait.")
        await type_task(c, "task A")
        await c.speak("en_stop")
        await late.asked.wait()
        assert paused(await answer(c, late, "Wait." if by_app else None))
        c.hold.set()
        await c.settle()
        assert c.lines == [FIRST]
        assert c.of("task.updated")[-1]["state"] == "stopped"

    wire(local("en"), body, monkeypatch)


def test_a_late_wait_is_no_new_task_when_the_old_one_has_ended(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def body(c, created, planner):
        late = Late(monkeypatch)
        await type_task(c, "task A")
        await c.speak("en_stop")
        await late.asked.wait()
        await let_it_end(c)
        assert paused(await answer(c, late))
        await c.settle()
        assert {t["title"] for t in c.of("task.updated")} == {"task A"}
        assert c.of("error") == []

    wire(local("en"), body, monkeypatch)


def test_a_late_plain_stop_stops_whatever_runs(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def body(c, created, planner):
        late = Late(monkeypatch, "Stop.")
        await c.speak("en_stop")
        await late.asked.wait()
        await type_task(c, "task B")
        assert paused(await answer(c, late))

    wire(local("en"), body, monkeypatch)
