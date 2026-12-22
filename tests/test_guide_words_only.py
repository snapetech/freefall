"""Guide for the Windows and Linux clients, which show only the text of a say line.

They were told that a pointer flies to the target and that they can draw circles, so
"Where do I change my password?" could end with just "It is right here."

Offline: scripted planner, the test plays the client.
"""

import asyncio

import pytest

from freefall.brain.prompt import GUIDE_PROMPT_V1, guide_words_only, system_prompt
from freefall.commands import NORM1000
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server import Hub

from brain_host import as_brain_host
from test_elements import FIELD, RESULT, SEARCH, SEND, payload
from test_server import frame, send, until
from ws_test_server import socket_dir, ws_connection

# What only a client that points or draws can show.
SHOWS = ("point X Y", "point #N", "overlay", "circle", "arrow", "highlight", "box #N", "clear   ")


def _asked(monkeypatch, platform, script, capabilities=("ax.elements",)):
    """One Guide question: (the lines the client got, the planner's messages of each turn)."""
    as_brain_host(monkeypatch, platform)
    planner = FakeProvider(script=script)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        hub, lines = Hub(Config(provider="fake", decider="fake", stt="off")), []
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                create = dict(mode="guide", modes=["dry-run", "background", "guide"], platform=platform)
                await send(ws, "session.create", **create, capabilities=list(capabilities), target_app="FixtureApp")
                await until(ws, "session.created")
                await ws.send(frame())
                await send(ws, "media.frame.meta", seq=17, display=7)
                await next(iter(hub.sessions)).ring.wait_first()
                await send(ws, "ax.elements", **payload(FIELD, SEARCH, SEND, RESULT))
                await asyncio.sleep(0.05)
                await send(ws, "input.text.append", text="where do I search")
                c = (await until(ws, "computer.commands"))["cmds"][0]
                lines.append(c["line"])
                await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
                await until(ws, "task.updated", state="done")
        return lines

    return asyncio.run(run()), [[m.content for m in call["messages"]] for call in planner.calls]


@pytest.mark.parametrize("platform,name", [("windows", "Windows"), ("linux", "Linux")])
def test_the_model_is_told_that_only_words_are_seen(monkeypatch, platform, name):
    answer = 'say "Click Search, the button at the top right."'
    lines, turns = _asked(monkeypatch, platform, ["click 30 20\n", answer + "\n"])
    assert lines == [answer]
    prompt, context = turns[0]
    assert f"things on their {name} computer" in prompt
    assert "sees only the text of your say lines" in prompt and "never write #N in a say line" in prompt
    assert [word for word in SHOWS if word in prompt] == []
    assert "sees only your say lines" in context and "point and draw" not in context
    # A refused click asks for words too, not for a pointer.
    refused = turns[1][1]
    assert "Guide mode never acts. Say what to use and where it is" in refused and "Show it with point" not in refused


def test_the_mac_app_without_drawing_still_points(monkeypatch):
    # An older Mac app shows point, circle, arrow and highlight.
    lines, turns = _asked(monkeypatch, "macos", ["click 30 20\n", 'say "Here."\n'])
    prompt, context = turns[0]
    assert prompt.startswith(GUIDE_PROMPT_V1) and 'point #N "label"' in prompt
    assert "answer, point and draw, then stop" in context
    assert "Show it with point, circle or arrow" in turns[1][1]


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_a_client_that_draws_keeps_the_drawing_text(platform):
    assert not guide_words_only(platform, draw=True)
    prompt = system_prompt(guide=True, platform=platform, elements=True)
    assert "the pointer overlay glides to X Y" in prompt and "box #N" in prompt


def test_the_zoom_line_follows_the_grid():
    prompt = system_prompt(NORM1000, guide=True, draw=False, platform="windows")
    assert "0-1000 grid" in prompt and "pixels in the attached screenshot" not in prompt and "inspect X Y W H" in prompt


@pytest.mark.parametrize("platform", ["windows", "linux"])
@pytest.mark.parametrize("shown", ["point 30 20", "point #2", "circle 30 20 10", 'box #2 "Search"', 'answer "Search"'])
def test_a_line_that_shows_nothing_leads_to_words(monkeypatch, platform, shown):
    # The task ended after such a line, with nothing on the screen.
    answer = 'say "Click Search, the button at the top right."'
    lines, turns = _asked(monkeypatch, platform, [shown + "\n", answer + "\n"])
    assert lines == [answer]
    assert f"{shown} refused: the user sees only your say lines. Say what to use and where it is" in turns[1][1]
