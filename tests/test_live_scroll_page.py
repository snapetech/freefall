"""Live scrolls "the page" a good part of what is in view. Its instructions
gave 0 5 as the example, which is five pixels, and no control is called "page",
so each scroll looked for one first. Offline: no window and no model."""

import asyncio
import re
from io import BytesIO

import pytest
from PIL import Image

from freefall.act.events import SCROLL_PX_PER_LINE
from freefall.config import Config
from freefall.elements import parse_table
from freefall.live.agent import LIVE_PROMPT
from freefall.server.session import Session
from freefall.types import Frame

MAIL = dict(role="row", title="Mail 3", x=20, y=140, w=600, h=36)


class Pictures:
    """Stands in for the model that looks for a control on a screenshot."""

    name = "pictures"

    def __init__(self):
        self.asked = []

    async def locate(self, target, frame):
        self.asked.append(target)


async def act(*lines, shown=(MAIL,), table=False, windows=None):
    """Live's answers to these `act` calls, what was sent, and the questions."""
    s = Session(Config(provider="fake:scripted", decider="local", grounder="", live_provider="fake:fixture"))
    s.capabilities, s.platform, s.local = {"ax.query", "ax.elements"}, "windows", False
    s.target_app, s.mode, s.consent, s.modes = "Mail", "background", True, {"dry-run", "background"}
    picture, sent, finder, asked = BytesIO(), [], Pictures(), []
    Image.new("RGB", (640, 480), "white").save(picture, "JPEG")
    s.ring.push(Frame(picture.getvalue(), 640, 480, s.clock.now()))
    if table:
        rows = [dict(c, n=n) for n, c in enumerate(shown, 1)]
        s.elements.put(parse_table(dict(table="l1", frame_seq=s.ring.newest().seq, frame=[640, 480], elements=rows)))

    async def request(key, kind, timeout, **data):
        if kind == "ax.query":
            asked.append(key)
            if shown is None:  # no answer in time
                return None
            more = {} if windows is None else {"windows": windows}
            return {"query_id": key, "app": "Mail", "elements": list(shown), "frame": [640, 480], **more}

    async def live_act(lines, named=()):
        sent.extend(lines)
        return [f"{line} (ok)" for line in lines]

    async def emit(kind, **data):
        pass

    s.request, s.emit = request, emit
    await s.live_start()
    s.live_act, s.live.resolver.grounder, s.live.resolver.chooser = live_act, finder, None
    try:
        return [await s.live.tool_act([line]) for line in lines], sent, asked, finder.asked
    finally:
        await s.close()


def one(line, **more):
    [answer], sent, asked, pictures = asyncio.run(act(line, **more))
    return answer, sent, asked, pictures


def test_the_example_is_more_than_a_turn_of_the_wheel():
    [(dx, dy)] = re.findall(r'scroll @"target" (-?\d+) (-?\d+)', LIVE_PROMPT)
    assert dx == "0" and int(dy) >= 3 * SCROLL_PX_PER_LINE and "in pixels" in LIVE_PROMPT


@pytest.mark.parametrize("name", ["page", "the page", "The main content", "this window", "document", "the list"])
def test_the_page_is_the_middle_and_nothing_is_looked_for(name):
    answer, sent, asked, pictures = one(f'scroll @"{name}" 0 400', table=True)
    assert answer["ok"] and sent == ["scroll 320 240 0 400"] and (asked, pictures) == ([], [])


def test_without_a_list_the_client_is_asked_once():
    answer, sent, asked, pictures = one("scroll @'page' 0 -400")
    assert answer["ok"] and sent == ["scroll 320 240 0 -400"] and len(asked) == 1 and pictures == []


@pytest.mark.parametrize("by", ["0 400", "0 -400", "300 0", "-300 0"])
def test_up_and_sideways_work_too(by):
    assert one(f'scroll @"page" {by}')[1] == [f"scroll 320 240 {by}"]


def test_the_front_window_is_scrolled_not_the_one_in_the_middle():
    """The whole screen is shared: another app's window may lie in its middle."""
    front, behind = [0, 40, 200, 400], [150, 0, 490, 480]
    assert one('scroll @"page" 0 400', windows=[front, behind])[1] == ["scroll 100 240 0 400"]
    # A small panel in front of it is not the page.
    assert one('scroll @"page" 0 400', windows=[[600, 0, 30, 20], front])[1] == ["scroll 100 240 0 400"]


def test_without_a_known_window_it_is_the_middle_of_the_picture():
    for windows in (None, [], [[600, 0, 30, 20]]):
        assert one('scroll @"page" 0 400', windows=windows)[1] == ["scroll 320 240 0 400"]
    assert one('scroll @"page" 0 400', shown=None)[1] == ["scroll 320 240 0 400"]


@pytest.mark.parametrize("table", [False, True])
@pytest.mark.parametrize("said", ["Page", "the page"])
def test_a_control_that_is_called_page_comes_first(said, table):
    page = dict(role="document", title="Page", x=100, y=100, w=200, h=300)
    assert one(f'scroll @"{said}" 0 400', shown=(MAIL, page), table=table)[1] == ["scroll 200 250 0 400"]


@pytest.mark.parametrize("role, title", [("menuitem", "View"), ("AXMenuBarItem", "View"), ("text", "View")])
def test_a_menu_or_a_caption_of_that_name_does_not(role, title):
    menu = dict(role=role, title=title, x=0, y=0, w=60, h=20)
    assert one('scroll @"view" 0 400', shown=(menu, MAIL))[1] == ["scroll 320 240 0 400"]


@pytest.mark.parametrize("table", [False, True])
def test_the_box_with_the_page_number_of_a_pdf_does_not(table):
    number = dict(role="field", title="Page", x=200, y=10, w=40, h=20)
    assert one('scroll @"the page" 0 400', shown=(number, MAIL), table=table)[1] == ["scroll 320 240 0 400"]


def test_a_control_with_one_more_word_is_looked_for_as_before():
    down = dict(role="button", title="Page down", x=600, y=400, w=20, h=20)
    assert one('scroll @"Page down" 0 400', shown=(MAIL, down))[1] == ["scroll 610 410 0 400"]
    assert one('scroll @"Mail 3" 0 400')[1] == ["scroll 320 158 0 400"]


def test_a_scroll_at_what_is_not_there_says_what_works():
    answer, sent, _, pictures = one('scroll @"Calendar" 0 400')
    assert sent == [] and pictures == ["Calendar"]
    assert "could not find 'Calendar'" in answer["error"] and 'scroll @"page"' in answer["error"]


def test_a_click_on_the_page_is_no_click_in_the_middle():
    answer, sent, *_ = one('click @"page"')
    assert not answer["ok"] and sent == [] and "scroll" not in answer["error"]


def test_the_middle_gives_no_leave_to_click_there():
    (first, second), sent, *_ = asyncio.run(act('scroll @"page" 0 400', "click 320 240"))
    assert first["ok"] and not second["ok"] and sent == ["scroll 320 240 0 400"]


def test_a_scroll_without_its_numbers_is_refused():
    answer, sent, *_ = one('scroll @"page" down')
    assert not answer["ok"] and sent == [] and answer["error"].startswith("bad line")
