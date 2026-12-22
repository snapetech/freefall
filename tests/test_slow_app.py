"""An app that is only slow must not get the same press twice.

After a click or Return the brain looks for a change for
app_response_timeout_s. An app that answers later used to be reported as an
action that did not work, and a planner that believed it pressed again: two
messages sent, two songs skipped. The next press now waits for a late answer,
and does not run when the screen changed after the picture it was planned on.

Fakes only: scripted planner, pictures pushed by the test, dry-run backend.
"""

import asyncio
import time
from dataclasses import replace

import pytest

from freefall.brain import loop
from freefall.elements import ElementStore, parse_table
from freefall.types import Frame
from test_brain import DISPLAY, FakeDecider, make

PRESS = "click 300 200\n"


def app(script, answers=None, think=0.0, **cfg):
    """A brain whose app shows its first press `answers` seconds later (None:
    never). The planner takes `think` seconds."""
    brain, provider, backend, _ = make(
        script,
        decider=FakeDecider({"risk": 0, "step_done": 0.9, "needs_replan": 0}),
        dry_run=False,
        early_done_threshold=None,
        **{"max_turns": 5, "app_response_timeout_s": 0.1, **cfg},
    )
    brain.gate.confirmations = False
    run, stream, pressed = brain.executor.execute, provider.stream, []

    def show():
        brain.ring.push(Frame(b"\xff\xd8answered", 1280, 831, brain.clock.now(), display=DISPLAY))

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        if cmd.verb in ("click", "press"):
            pressed.append((cmd.raw, time.monotonic()))
            if len(pressed) == 1 and answers is not None:
                asyncio.get_running_loop().call_later(answers, show)
        return res

    async def slow(*a, **kw):
        await asyncio.sleep(think)
        async for chunk in stream(*a, **kw):
            yield chunk

    brain.executor.execute, provider.stream = execute, slow
    return brain, provider, pressed


def told(provider, turn):
    return provider.calls[turn]["messages"][1].content


@pytest.mark.parametrize("think", [0.0, 0.2])
@pytest.mark.parametrize("line", [PRESS, "press return\n"])
def test_a_late_answer_drops_the_second_press(line, think):
    # The app answers after the look for a change ended, while the planner
    # writes or while its press waits.
    brain, provider, pressed = app([line, line, 'done "sent"\n'], answers=0.25, think=think)
    result = asyncio.run(brain.run("send the reply"))
    assert result.status == "done" and [p[0] for p in pressed] == [line.strip()]
    assert "The app may only be slow" in told(provider, 1)
    assert "did not run: the screen changed after your last screenshot" in told(provider, 2)
    assert "The user interrupted" not in told(provider, 2)


def test_return_and_then_the_send_button_is_one_message():
    brain, _, pressed = app(["press return\n", PRESS, 'done "sent"\n'], answers=0.25)
    asyncio.run(brain.run("send the reply"))
    assert [p[0] for p in pressed] == ["press return"]


def test_a_dead_button_is_pressed_again_after_the_wait():
    brain, provider, pressed = app([PRESS, PRESS, PRESS])
    result = asyncio.run(brain.run("send the reply"))
    assert result.status == "stuck" and len(pressed) == 2
    assert pressed[1][1] - pressed[0][1] >= 0.35  # four times the look for a change
    assert "try a different control" in told(provider, 1)


def test_the_planners_own_time_counts_as_waiting():
    brain, _, pressed = app([PRESS, PRESS, 'done "sent"\n'], think=0.6)
    asyncio.run(brain.run("send the reply"))
    assert len(pressed) == 2 and pressed[1][1] - pressed[0][1] < 1.1


def test_a_change_the_planner_saw_does_not_drop_its_press():
    # The answer is in the picture of the second turn: that press is meant.
    brain, provider, pressed = app([PRESS, "wait 300\n", "click 500 400\n", 'done "ok"\n'], answers=0.2)
    asyncio.run(brain.run("next, then finish"))
    assert [p[0] for p in pressed] == ["click 300 200", "click 500 400"]
    assert not any("did not run" in told(provider, i) for i in range(1, len(provider.calls)))


@pytest.mark.parametrize("line", ["wait 50\n", 'say "one moment"\nwait 50\n', "inspect 200 150 200 100\n"])
def test_a_turn_that_only_waits_does_not_forget_the_press(line):
    brain, provider, pressed = app([PRESS, line, PRESS, 'done "sent"\n'], answers=0.6, app_response_timeout_s=0.2)
    asyncio.run(brain.run("send the reply"))
    assert len(pressed) == 1 and "did not run: the screen changed" in told(provider, 3)


@pytest.mark.parametrize("more", [0, 20])
def test_an_answer_seen_while_waiting_holds_nothing_back(more):
    """Also when the ring has let go of the picture that showed it."""
    script = [PRESS, "wait 300\n", "click 500 400\n", 'done "ok"\n']
    brain, _, pressed = app(script, answers=0.35, app_response_timeout_s=0.3)
    push = brain.ring.push

    def and_the_same_again(frame):
        push(frame)
        for _ in range(more):
            push(replace(frame, changed=False))

    brain.ring.push = and_the_same_again
    asyncio.run(brain.run("next, then finish"))
    assert len(pressed) == 2 and pressed[1][1] - pressed[0][1] < 1.0  # held back it would be 1.2 s


def test_a_press_long_after_a_quiet_one_is_not_dropped():
    # The first press is over. What changes now, like a clock, is no answer to it.
    brain, _, pressed = app([PRESS, "wait 500\n", PRESS, 'done "ok"\n'], answers=1.0, think=0.25)
    asyncio.run(brain.run("press it again later"))
    assert len(pressed) == 2


def test_typing_after_a_quiet_click_does_not_wait_and_its_return_runs(monkeypatch):
    # What the typing itself shows on screen must not drop the Return after it.
    monkeypatch.setattr(loop, "SLOW_APP_S", 60.0)
    brain, _, pressed = app([PRESS, 'type "hi"\npress return\n', 'done "ok"\n'])
    run = brain.executor.execute

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        if cmd.verb == "type":
            brain.ring.push(Frame(b"\xff\xd8typed", 1280, 831, brain.clock.now(), display=DISPLAY))
        return res

    brain.executor.execute = execute
    start = time.monotonic()
    asyncio.run(brain.run("say hi"))
    assert [p[0] for p in pressed] == ["click 300 200", "press return"]
    assert time.monotonic() - start < 2.0


NOWHERE = "The text may have gone nowhere"


def typed(script, shows, posted=10.0, captured=10.5):
    """A brain whose app shows typed text on screen, or (another window has
    the keyboard) does not. The client says ok both times, says when it typed
    (None: no client) and when it took the next picture (None: none came)."""
    brain, provider, pressed = app(script)
    run, lines = brain.executor.execute, []

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        if cmd.verb == "type":
            lines.append(cmd.raw)
            res.posted_client_t = posted
            if captured is not None:
                f = Frame(b"\xff\xd8typed", 1280, 831, brain.clock.now(), display=DISPLAY, changed=shows)
                f.meta["captured"] = captured
                brain.ring.push(f)
        return res

    brain.executor.execute = execute
    return asyncio.run(brain.run("write eggs on the page")), provider, lines, pressed


def test_text_that_went_nowhere_is_not_called_done():
    result, provider, lines, _ = typed(['type "eggs"\ndone "I wrote it"\n', 'done "it is there"\n'], shows=False)
    assert NOWHERE in told(provider, 1)
    # A field that hides what is typed: done alone is taken, nothing is typed twice.
    assert result.status == "done" and len(provider.calls) == 2 and len(lines) == 1


def test_a_press_after_quiet_typing_does_not_wait(monkeypatch):
    monkeypatch.setattr(loop, "SLOW_APP_S", 60.0)
    start = time.monotonic()
    _, provider, _, pressed = typed(['type "eggs"\n', "press return\n", 'done "ok"\n'], shows=False)
    assert NOWHERE in told(provider, 1) and pressed and time.monotonic() - start < 2.0


@pytest.mark.parametrize(
    "seen",
    [
        {"posted": None},  # no client: a few letters stay under the change gate of the capture
        {"captured": None},  # a slow PC: the next picture is not here yet
        {"captured": 9.5},  # it is here, but from before the typing
    ],
)
def test_nothing_is_said_when_no_picture_can_tell(seen):
    result, provider, lines, _ = typed(['type "eggs"\ndone "I wrote it"\n'], shows=False, **seen)
    # #2840 refuses completion when the only captured frame predates typing.
    expected = "unverified" if seen.get("captured") == 9.5 else "done"
    assert result.status == expected and len(provider.calls) == 1 and len(lines) == 1


def test_control_text_that_shows_is_done_at_once():
    result, provider, lines, _ = typed(['type "eggs"\ndone "I wrote it"\n'], shows=True)
    assert result.status == "done" and len(provider.calls) == 1 and len(lines) == 1


@pytest.mark.parametrize("how", ["stop", "takeover"])
def test_a_stop_ends_the_wait(monkeypatch, how):
    monkeypatch.setattr(loop, "SLOW_APP_S", 60.0)
    brain, _, pressed = app([PRESS, PRESS, 'done "ok"\n'])
    monkeypatch.setattr(brain, "_answers_late", lambda frame, presses, wait=brain._answers_late: held(wait, frame))

    waiting = []

    async def held(wait, frame):
        waiting.append(True)
        brain.cfg.app_response_timeout_s = 10.0  # the press waits 40 s from here
        try:
            return await wait(frame, True)
        finally:
            brain.cfg.app_response_timeout_s = 0.1

    async def run():
        task = asyncio.create_task(brain.run("send the reply"))
        while not waiting:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)  # the second press is waiting
        start = time.monotonic()
        brain.killswitch.trigger("esc") if how == "stop" else brain.interrupt("user mouse")
        result = await task
        return result, time.monotonic() - start

    result, took = asyncio.run(run())
    assert took < 5.0 and len(pressed) == 1  # the wait alone would take 40 s
    assert result.status == ("stopped" if how == "stop" else "done")


@pytest.mark.parametrize(
    ("line", "pages", "runs"), [(PRESS, 0, 2), (PRESS, 1, 3), (PRESS, 3, 5), ('type "hi"\n', 9, 2)]
)
def test_next_counts_as_working_when_its_page_shows_a_turn_later(line, pages, runs):
    """A wizard's Next, with each page showing only while the planner waits. After the last page the button does
    nothing, and it is pressed twice more and not a third time, as before. A text is typed twice at most, although
    each copy changes the screen."""
    brain, _, _ = app([line, "wait 10\n"] * 9, app_response_timeout_s=0.01, max_turns=18)
    execute, shown, ran = brain.executor.execute, [], []

    async def later(cmd, frame):
        res = await execute(cmd, frame)
        ran.extend([1] * (cmd.verb != "wait"))
        if cmd.verb == "wait" and len(shown) < pages:
            shown.append(b"\xff\xd8page%d" % len(shown))
            brain.ring.push(Frame(shown[-1], 1280, 831, brain.clock.now(), display=DISPLAY))
        return res

    brain.executor.execute = later
    result = asyncio.run(brain.run("finish the setup"))
    assert (result.status, len(ran)) == ("stuck", runs)


@pytest.mark.parametrize(("turn", "presses"), [(3, 3), (99, 2)])
def test_a_page_that_shows_while_the_third_next_is_written_counts(turn, presses):
    """The second press was judged a moment before its page came. The third was written for the page before it and does
    not run, the fourth does. When no page comes, there is no third press."""
    brain, provider, pressed = app([PRESS] * 4 + ['done "ok"\n'], app_response_timeout_s=0.01)
    stream = provider.stream

    async def writes(*a, **kw):
        if len(provider.calls) + 1 == turn:
            brain.ring.push(Frame(b"\xff\xd8page", 1280, 831, brain.clock.now(), display=DISPLAY))
        async for chunk in stream(*a, **kw):
            yield chunk

    provider.stream = writes
    result = asyncio.run(brain.run("finish the setup"))
    assert (len(pressed), result.status) == (presses, "done" if turn == 3 else "stuck")


def form(script, answers, chat=False, readable=True):
    """An app with a field and a button Add. Typed text shows at once, the entry `answers` seconds after the press.
    A `chat` empties its field then, and its long list of controls does not reach the new entry."""
    brain, provider, pressed = app(script)
    brain.elements, state = ElementStore(), dict(value="", entries=[])

    def show():
        rows = [("field", "Entry", state["value"] if readable else None), ("button", "Add", None)]
        rows += [("text", entry, None) for entry in state["entries"] if not chat]
        brain.ring.push(Frame(repr((rows, state)).encode(), 1280, 831, brain.clock.now(), display=DISPLAY))
        table = [
            dict(n=n, role=r, title=t, value=v, x=100 * n, y=180, w=90, h=40) for n, (r, t, v) in enumerate(rows, 1)
        ]
        seq = brain.ring.newest().seq
        brain.elements.put(parse_table(dict(table=f"t{seq}", frame_seq=seq, frame=[1280, 831], elements=table)))

    def add():
        state["entries"].append(state["value"])
        state["value"] = "" if chat else state["value"]
        show()

    execute = brain.executor.execute

    async def live(cmd, frame):
        res = await execute(cmd, frame)
        if cmd.verb == "type":
            state["value"] = cmd.args["text"]
            asyncio.get_running_loop().call_later(0.02, show)
        elif cmd.verb in ("click", "press"):
            asyncio.get_running_loop().call_later(answers, add)
        return res

    brain.executor.execute = live
    show()
    return brain, provider, state


SAME = "the listed controls are the same as before, apart from your text"


@pytest.mark.parametrize("line", ["click 240 200\n", "press return\n"])
def test_typed_text_is_not_the_answer_to_the_press_after_it(line):
    brain, provider, state = form(['type "milk"\n' + line, line, 'done "added"\n'], answers=0.3)
    result = asyncio.run(brain.run("put milk on the list"))
    assert result.status == "done" and state["entries"] == ["milk"]
    assert SAME in told(provider, 1) and "did not run: the screen changed" in told(provider, 2)


def test_nor_after_a_turn_that_only_waits():
    script = ['type "milk"\nclick 240 200\n', "wait 50\n", "click 240 200\n", "wait 500\n"]
    brain, _, state = form([*script, 'done "added"\n'], answers=0.3)
    asyncio.run(brain.run("put milk on the list"))
    assert state["entries"] == ["milk"]


def test_an_entry_that_shows_at_once_holds_nothing_back(monkeypatch):
    monkeypatch.setattr(loop, "SLOW_APP_S", 60.0)
    brain, provider, state = form(['type "milk"\nclick 240 200\n', 'click 240 200\ndone "added"\n'], answers=0.0)
    start = time.monotonic()
    asyncio.run(brain.run("put milk on the list twice"))
    assert state["entries"] == ["milk", "milk"] and time.monotonic() - start < 2.0
    assert SAME not in told(provider, 1)


@pytest.mark.parametrize("readable", [True, False])
def test_a_chat_that_took_the_message_holds_nothing_back(monkeypatch, readable):
    """Unless the client cannot read the field: then an app that is only slow looks the same."""
    monkeypatch.setattr(loop, "SLOW_APP_S", 60.0 if readable else 0.5)
    script = ['type "on my way"\nclick 240 200\n', "click 40 200\n", 'done "sent"\n']
    brain, provider, state = form(script, answers=0.0, chat=True, readable=readable)
    start = time.monotonic()
    asyncio.run(brain.run("tell them I am on my way"))
    assert state["entries"][0] == "on my way" and time.monotonic() - start < 3.0
    assert (SAME in told(provider, 1)) != readable


def test_done_after_a_quiet_press_is_not_called_a_failure():
    brain, provider, pressed = app([PRESS + 'done "sent"\n', 'done "sent"\n'], answers=0.3)
    result = asyncio.run(brain.run("send the reply"))
    assert result.status == "done" and len(pressed) == 1
    assert "did not take effect" not in told(provider, 1) and "may only be slow" in told(provider, 1)
