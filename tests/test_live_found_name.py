"""Live finds a control by name and sends its centre. The safety check has to
hear the name too, also when there is no element table to look the point up in
(no app shared by name), or the control was found on the picture."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from test_live import jpeg

from freefall.config import Config
from freefall.live.resolve import Found, Resolver
from freefall.server.session import Session
from freefall.types import Frame


def button(name, x=100, y=200, **more):
    return dict(role="AXButton", title=name, x=x, y=y, w=80, h=24, **more)


class Grounder:
    """A vision model that sees every target at one place."""

    name = "fake"

    async def locate(self, target, frame):
        return 140, 212


def act(lines, elements=(), *, picture=False, before=None, answer=False, table=None):
    """Run one Live `act` with the real session, brain and safety check.
    Returns (the questions asked, the lines sent, the tool result)."""

    async def run():
        cfg = Config(provider="fake:scripted", decider="local", grounder="", live_provider="fake:fixture")
        s = Session(cfg)
        # A client's session, in Background. The fake Live model may act: the
        # answers below come from here, no input is sent anywhere.
        s.local, s.mode, s.capabilities = False, "background", {"ax.query"}
        s.modes, s.scripted_ok = {"background"}, lambda mode: True
        s.ring.push(Frame(jpeg(), 1280, 831, s.clock.now()))
        shown = [dict(e) for e in elements]
        questions, sent = [], []

        async def ax_query():
            return shown

        async def request(key, kind, timeout, **fields):
            if kind == "computer.commands":
                sent.extend(cmd["line"] for cmd in fields["cmds"])
                return {"ok": True}
            assert kind == "confirm.request", kind
            questions.append(fields["summary"])
            return answer

        s.ax_query, s.request = ax_query, request
        await s.live_start()
        try:
            agent = s.live
            if picture:
                agent.resolver = Resolver(None, Grounder(), s.ring.newest)
            if table is not None:
                brain = s.brain

                def with_table(*a, **k):
                    b = brain(*a, **k)

                    async def wait_for(*_):
                        return SimpleNamespace(table="1", elements={1: table})

                    b.elements = SimpleNamespace(wait_for=wait_for)
                    return b

                s.brain = with_table
            if before:
                await before(agent, shown)
            result = await agent.tool_act(lines)
            return questions, sent, result
        finally:
            await s.live_stop()

    return asyncio.run(run())


RISKY = ["Send", "Delete account", "Pay now", "Empty Trash"]


@pytest.mark.parametrize("name", RISKY)
@pytest.mark.parametrize("verb", ["click", "double"])
def test_a_risky_button_found_by_name_asks(verb, name):
    questions, ran, result = act([f'{verb} @"{name}"'], [button(name)])
    assert len(questions) == 1 and f'button "{name}"' in questions[0]
    assert not ran and not result["ok"]


@pytest.mark.parametrize("name", RISKY)
def test_a_risky_button_found_on_the_picture_asks(name):
    questions, ran, _ = act([f'click @"{name} button"'], picture=True)
    assert len(questions) == 1 and name in questions[0]
    assert not ran


def test_a_yes_presses_it_once():
    questions, ran, result = act(['click @"Send"'], [button("Send")], answer=True)
    assert len(questions) == 1 and ran == ["click 140 212"] and result["ok"]


@pytest.mark.parametrize("picture", [False, True])
def test_an_ordinary_button_runs_without_a_question(picture):
    questions, ran, _ = act(['click @"Next page"'], [button("Next page")], picture=picture)
    assert questions == [] and ran == ["click 140 212"]


def test_a_control_asks_by_its_own_name_not_the_words_of_the_request():
    # Asked for "next", and what matched is a button that sends.
    questions, ran, _ = act(['click @"next"'], [button("Next: send the form")])
    assert len(questions) == 1 and not ran

    async def find_message_box(agent, shown):
        async def find(_target):
            element = button("Message box")
            return Found(140, 212, 'button "Message box"', "ax", 1.0, role="AXButton", element=element)

        agent.resolver.find = find

    questions, ran, result = act(['click @"send box"'], [button("Message box")], before=find_message_box)
    assert questions == [] and ran == ["click 140 212"] and result["ok"]


@pytest.mark.parametrize(
    "names", [dict(label="Delete"), dict(help="Move to Trash"), dict(id="delete_button"), dict(dialog="Delete Report?")]
)
def test_every_name_the_app_gives_counts(names):
    questions, ran, _ = act(['click @"OK"'], [button("OK", **names)])
    assert len(questions) == 1 and not ran


@pytest.mark.parametrize("line", ["click @t1", "click 141 210"])
def test_a_ref_from_find_keeps_its_name(line):
    async def find(agent, shown):
        assert (await agent.tool_find("Send"))["ref"] == "t1"

    questions, ran, _ = act([line], [button("Send")], before=find)
    assert len(questions) == 1 and 'button "Send"' in questions[0] and not ran


def test_a_ref_does_not_ask_for_an_earlier_control_at_the_same_place():
    async def find(agent, shown):
        await agent.tool_find("Send")
        shown[:] = [button("Next page")]
        assert (await agent.tool_find("Next page"))["ref"] == "t2"

    questions, ran, _ = act(["click @t2"], [button("Send")], before=find)
    assert questions == [] and ran


@pytest.mark.parametrize("ends", [("Slide to pay", "Arrow"), ("Report", "Trash, delete")])
def test_both_ends_of_a_drag_count(ends):
    shown = [button(ends[0]), button(ends[1], x=400)]
    questions, ran, _ = act([f'drag @"{ends[0]}" @"{ends[1]}"'], shown)
    assert len(questions) == 1 and not ran
    shown = [button("Report"), button("Archive", x=400)]
    questions, ran, _ = act(['drag @"Report" @"Archive"'], shown)
    assert questions == [] and ran


def test_each_line_of_a_batch_has_its_own_name():
    shown = [button("Next page"), button("Send", x=400)]
    questions, ran, _ = act(['click @"Next page"', "press escape", 'click @"Send"'], shown)
    assert ran == ["click 140 212", "press escape"] and len(questions) == 1


def test_names_are_read_as_the_element_table_reads_them():
    questions, ran, _ = act(['click @"button"'], [button("Se\u200bnd\nnow", label=7, x=100)])
    assert questions == ['click 140 212 (button "Send now")'] and not ran


def test_moving_to_a_risky_button_is_free():
    questions, ran, _ = act(['move @"Send"', 'scroll @"Send" 0 3'], [button("Send")])
    assert questions == [] and len(ran) == 2


@pytest.mark.parametrize("listed, found", [("Send", "Next page"), ("Next page", "Send"), ("Send", "Send")])
def test_the_table_and_the_found_name_both_count(listed, found):
    questions, ran, _ = act([f'click @"{found}"'], [button(found)], table=button(listed))
    assert len(questions) == 1 and 'button "Send"' in questions[0] and not ran


def test_finding_and_drawing_never_ask():
    async def look(agent, shown):
        assert (await agent.tool_find("Send"))["found"]
        assert (await agent.tool_draw(['circle @"Send" 30']))["ok"]

    questions, ran, _ = act(['click @"Next page"'], [button("Send"), button("Next page", y=400)], before=look)
    assert questions == [] and ran == ["circle 140 212 30", "click 140 412"]


def test_a_target_without_an_entry_goes_by_what_was_asked_for():
    from freefall.live.agent import named_target

    assert named_target(Found(1, 2, "the Send button", "grounder:x", 1.0))["title"] == "the Send button"
