"""Repeat detection also applies to failed completion checks and app sessions (#95)."""

import asyncio

import pytest

from freefall.commands import MAX_STROKE_POINTS
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session
from freefall.types import Frame
from test_brain import _clicks, _live, _screen_moves_after_each_action


@pytest.mark.parametrize("limit", [3, 6])
def test_a_failed_done_check_does_not_reset_repeated_clicks(limit):
    brain, provider, backend, _ = _live('click 746 519\ndone "opened"\n', max_turns=limit)
    result = asyncio.run(brain.run("open the video"))
    assert result.status == "stuck" and result.turns == 3
    assert _clicks(backend) == 2 and len(provider.calls) == 3
    assert "click 746 519" in result.error
    feedback = provider.calls[2]["messages"][1].content
    # The click changed nothing, so done was refused before the verifier (public #624).
    assert "the screen has not changed since your last action" in feedback and "exactly the same actions" in feedback


def test_a_failed_verifier_check_does_not_reset_repeated_actions():
    """Typing is outside the no-change check: the verifier refuses the done."""
    brain, provider, backend, _ = _live('type "video"\ndone "opened"\n', max_turns=6)
    result = asyncio.run(brain.run("open the video"))
    assert result.status == "stuck" and result.turns == 3 and len(provider.calls) == 3
    feedback = provider.calls[2]["messages"][1].content
    assert "Verifier thinks" in feedback and "exactly the same actions" in feedback


def test_shorter_third_attempt_reports_only_the_skipped_prefix():
    pair = "click 1 1\nclick 20 20\n"
    brain, _, backend, _ = _live([pair, pair, "click 1 1\n"])
    result = asyncio.run(brain.run("select"))
    assert result.status == "stuck" and _clicks(backend) == 4
    assert "third attempt" in result.error and "click 1 1" in result.error and "click 20 20" not in result.error


def test_retries_with_a_changed_screen_can_make_progress():
    brain, _, backend, _ = _live('click 746 519\ndone "finished"\n', max_turns=4)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("finish the setup wizard"))
    assert result.status == "unverified" and _clicks(backend) == 4


def test_a_failed_done_check_does_not_settle_twice():
    brain, _, _, _ = _live('click 746 519\ndone "opened"\n', max_turns=2)
    calls = []

    async def settle():
        calls.append(True)

    brain._settle = settle
    result = asyncio.run(brain.run("open the video"))
    assert result.status == "unverified" and len(calls) == 2


@pytest.mark.parametrize("verb", ["type", "write"])
def test_stuck_error_omits_typed_text(verb):
    # Regression suggested by @5aranx in #274. Keep comparison on the original lines.
    brain, _, _, _ = _live(f'click 1 1\n{verb} "sample message"\n')
    result = asyncio.run(brain.run("fill the box"))
    assert result.status == "stuck" and "click 1 1" in result.error
    assert "type [redacted]" in result.error and "sample message" not in result.error


def test_different_text_after_two_attempts_is_still_a_new_action():
    brain, _, backend, _ = _live(['type "one"\n', 'type "one"\n', 'type "two"\n'], max_turns=3)
    asyncio.run(brain.run("fill the box"))
    assert [e.text for e in backend.posted if e.kind == "unicode"] == ["one", "one", "two"]


def test_repeated_click_and_type_pair_is_skipped_even_when_screen_changes():
    script = [
        'click 768 626\ntype "same"\n',
        'click 768 626\ntype "same"\n',
        'done "typed once"\n',
    ]
    brain, provider, backend, _ = _live(
        script,
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        early_done_threshold=None,
        max_turns=4,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("type once"))
    assert result.status == "done"
    assert [e.text for e in backend.posted if e.kind == "unicode"] == ["same"]
    assert any("already typed" in c["messages"][1].content for c in provider.calls)


def test_same_text_in_two_different_fields_is_not_skipped():
    script = [
        'click 100 100\ntype "same"\n',
        'click 200 200\ntype "same"\n',
        'done "filled"\n',
    ]
    brain, _, backend, _ = _live(
        script,
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        early_done_threshold=None,
        max_turns=4,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("fill both fields"))
    assert result.status == "done"
    assert [e.text for e in backend.posted if e.kind == "unicode"] == ["same", "same"]


@pytest.mark.parametrize(
    "starts, status, strokes",
    [([100, 120, 140], "max_turns", 3), ([100, 100, 120, 120, 120], "stuck", 4)],
)
def test_mouse_strokes_repeat_only_at_the_same_start_point(starts, status, strokes):
    # Thin strokes can leave the screen change counter unchanged. All end at the same point.
    scripts = [f"move {x} 100\nhold mouse left\nmove 150 105\nmove 160 100\nrelease mouse\n" for x in starts]
    brain, _, backend, _ = _live(scripts, max_turns=len(starts))
    result = asyncio.run(brain.run("draw curves on the canvas"))
    kinds = [e.kind for e in backend.posted]
    assert result.status == status and result.turns == len(starts)
    assert kinds.count("mouse_down") == kinds.count("mouse_up") == strokes
    assert kinds.count("mouse_drag") == 2 * strokes


def test_move_past_the_stroke_limit_does_not_change_the_next_press_point():
    # The path returns to its start. Only the skipped move would leave it elsewhere.
    path = "move 110 105\nmove 100 100\n" * (MAX_STROKE_POINTS // 2)
    stroke = "hold mouse left\n" + path + "move 200 100\nrelease mouse\n"
    brain, _, backend, _ = _live(["move 100 100\n" + stroke, stroke, stroke], max_turns=3)
    result = asyncio.run(brain.run("draw a closed path"))
    assert result.status == "stuck" and _clicks(backend) == 2
    assert sum(e.kind == "mouse_drag" for e in backend.posted) == 2 * MAX_STROKE_POINTS


@pytest.mark.parametrize("rest", ["", 'click 30 10\ndone "selected"\n'])
def test_app_skips_just_the_repeated_line_and_finishes_the_check(rest):
    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        s.local = False
        s.ring.push(Frame(b"test", 80, 60, 0))
        sent, started, finished = [], [], []

        async def emit(kind, **data):
            if kind == "computer.safety.started":
                started.append(data["cmd_id"])
            if kind == "computer.safety.finished":
                finished.append((data["cmd_id"], data["outcome"]))

        async def request(key, kind, timeout, *, cmds):
            sent.append(cmds[0]["line"])
            return {"ok": True}

        s.emit, s.request = emit, request
        try:
            click = "click 1 1\n"
            brain = s.brain(model=FakeProvider(script=[click, click, click + rest]))
            result = await brain.run("select the button")
            assert result.status == ("done" if rest else "stuck")
            assert sent == ["click 1 1", "click 1 1", *rest.splitlines()]
            assert [cmd_id for cmd_id, _ in finished] == started
            assert finished[2][1] == "block"
            assert not brain.killswitch.stopped
        finally:
            await s.close()

    asyncio.run(run())
