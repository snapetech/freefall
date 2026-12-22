"""The planner is told the date and time on every turn, so "fill in today's
date" or "book it for next Friday" is not a guess. In Background the picture
shows one window and no clock. No model, no real input."""

import asyncio
from datetime import datetime

import pytest

from freefall.brain import loop, prompt
from freefall.brain.prompt import build_context, system_prompt
from freefall.types import Frame

from test_brain import make


def context(**kw):
    frame = Frame(b"\xff\xd8jpeg", 1280, 800, 0.0)
    return build_context(
        task="fill in today's date",
        frame=frame,
        turn=1,
        max_turns=3,
        held="none",
        confirmed=[],
        feedback=[],
        **kw,
    )


@pytest.mark.parametrize(
    "now, told",
    [
        (datetime(2026, 12, 22, 1, 39), "Now: Tuesday 2026-12-22 01:39"),
        (datetime(2027, 1, 3, 23, 5, 59), "Now: Sunday 2027-01-03 23:05"),
        (datetime(2028, 2, 29, 0, 0), "Now: Tuesday 2028-02-29 00:00"),
    ],
)
@pytest.mark.parametrize("guide", [False, True])
def test_the_date_follows_the_task(monkeypatch, now, told, guide):
    monkeypatch.setattr(prompt, "local_now", lambda: now, raising=False)
    lines = context(guide=guide).splitlines()
    assert (
        lines[0].endswith("fill in today's date")
        and lines[1] == f"{told}, local time on the computer that runs Freefall's brain"
    )


class GermanDate(datetime):
    """A date on a PC whose locale is German (strftime and format() both ask here)."""

    def strftime(self, fmt):
        return super().strftime(fmt.replace("%A", "Dienstag").replace("%a", "Di"))


def test_the_day_is_in_english_whatever_the_language_of_the_pc(monkeypatch):
    now = GermanDate(2026, 12, 22, 1, 39)
    assert f"{now:%A}" == "Dienstag"
    monkeypatch.setattr(prompt, "local_now", lambda: now, raising=False)
    assert "Now: Tuesday 2026-12-22 01:39," in context()


@pytest.mark.parametrize("guide", [False, True])
def test_every_turn_gets_the_time_of_that_turn_and_the_log_the_same(monkeypatch, guide):
    minutes = iter(range(60))

    def clock():  # a minute later at every read
        return datetime(2026, 12, 22, 1, next(minutes))

    monkeypatch.setattr(prompt, "local_now", clock, raising=False)
    monkeypatch.setattr(loop, "local_now", clock, raising=False)
    brain, provider, _, _ = make(["wait 50\n", 'done "ok"\n'], guide=guide)
    logged = []
    brain._log = lambda kind, **data: logged.append(data["context"]) if kind == "turn" else None
    asyncio.run(brain.run("fill in today's date"))
    seen = [call["messages"][-1].content.splitlines()[1] for call in provider.calls]
    assert len(seen) == len(set(seen)) == (1 if guide else 2)  # Guide answers in one turn
    assert all(line.startswith("Now: Tuesday 2026-12-22 01:") for line in seen)
    assert [text.splitlines()[1] for text in logged] == seen


def test_the_part_that_is_cached_has_no_date(monkeypatch):
    before = system_prompt()
    monkeypatch.setattr(prompt, "local_now", lambda: datetime(2031, 5, 6, 7, 8), raising=False)
    assert system_prompt() == before and "Now:" not in before
