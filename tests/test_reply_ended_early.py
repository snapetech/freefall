"""A planner reply whose stream closes before its stop event (no
finish_reason, no finishReason) may have been cut anywhere: `click 640 300`
cut to `click 640 3`, or `press #12` cut to `press #1`, is a valid command the
model never meant. The finished lines still run; the unfinished last line runs
only when it does not act. A reply that did send its stop event still runs a
last line without a newline, as before. The model is asked to resend the line
after a dropped stream, and never after a content filter stopped the reply."""

import asyncio
import json

import httpx
import pytest

from freefall.act.events import HeldState
from freefall.providers import get_provider
from test_brain import _clicks, _live
import test_providers
from test_providers import cfg_with, collect

mock = test_providers.mock  # the fixture that answers HTTP requests in memory

TEXT = "click 640 300\nclick 640 3"


def chat(text):
    return [{"choices": [{"delta": {"content": text}}]}]


def chat_stop(reason="stop"):
    return [{"choices": [{"delta": {}, "finish_reason": reason}]}]


def gemini(text):
    return [{"candidates": [{"content": {"parts": [{"text": text}]}}]}]


def gemini_stop(reason="STOP"):
    return [{"candidates": [{"content": {"parts": []}, "finishReason": reason}]}]


# spec -> (environment, text events, stop events, sends [DONE] after the stop)
ADAPTERS = {
    "openrouter:some/model": ({"OPENROUTER_API_KEY": "k"}, chat, chat_stop, True),
    "ollama:some-model": ({}, chat, chat_stop, True),
    "vercel:google/gemini-3.1-flash-lite": ({"AI_GATEWAY_API_KEY": "k"}, chat, chat_stop, True),
    "gemini:gemini-3.1-flash-lite": ({"GEMINI_API_KEY": "g"}, gemini, gemini_stop, False),
}


def body(events, done):
    text = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + ("data: [DONE]\n\n" if done else "")
    return httpx.Response(200, content=text.encode(), headers={"content-type": "text/event-stream"})


def run(mock, monkeypatch, spec, first, *, ended_early, reason=None, refused_first=False, second=None, held=None):
    """Turn 1 streams `first`, closing early, or with the adapter's normal stop
    event, or with stop reason `reason`; then `second`, if given, closing
    early; then a turn says done. `refused_first`: the first request gets an
    HTTP 400, so turn 1 is the adapter's retry. `held`: the executor's
    HeldState, in place of its own."""
    env, deltas, stop, sends_done = ADAPTERS[spec]
    calls = []

    def handler(request):
        calls.append(request)
        if refused_first and len(calls) == 1:
            return httpx.Response(400, json={"error": {"message": "thinking is not supported"}})
        n = len(calls) - refused_first
        if n == 1 and ended_early or n == 2 and second is not None:
            return body(deltas(first if n == 1 else second), done=False)
        end = stop(reason) if n == 1 and reason is not None else stop()
        return body(deltas(first if n == 1 else 'done "ok"\n') + end, done=sends_done)

    mock(handler)
    brain, _, backend, _ = _live(first, max_turns=2 + (second is not None))
    if held is not None:
        brain.executor.held = held
    brain.provider = get_provider(spec, cfg_with(monkeypatch, **env))
    logged = []
    log = brain._log
    brain._log = lambda kind, **kw: (logged.append((kind, kw)), log(kind, **kw))
    told = []
    stream = brain.provider.stream

    def recording(messages, **kw):
        told.append(messages[1].content)
        return stream(messages, **kw)

    brain.provider.stream = recording
    try:
        result = asyncio.run(brain.run("click the button"))
    finally:
        brain.tasks.close()
    run.requests = calls
    return result, backend, logged, told


@pytest.mark.parametrize("spec", list(ADAPTERS))
def test_a_reply_that_ends_early_does_not_run_its_cut_last_line(mock, monkeypatch, spec):
    result, backend, logged, told = run(mock, monkeypatch, spec, TEXT, ended_early=True)
    assert _clicks(backend) == 1  # click 640 300 ran; click 640 3 did not
    assert ("reply_ended_early", {"turn": 1, "raw": "click 640 3"}) in logged
    assert len(told) == 2
    assert "ended before it was finished" in told[1] and "'click 640 3' did not run" in told[1]
    assert "Resend that command if it is still needed" in told[1]  # a dropped stream: the line may be sent again
    assert result.summary == "ok"  # turn 2's done ran


@pytest.mark.parametrize("spec", list(ADAPTERS))
def test_a_finished_reply_still_runs_its_last_line_without_a_newline(mock, monkeypatch, spec):
    _, backend, logged, told = run(mock, monkeypatch, spec, TEXT, ended_early=False)
    assert _clicks(backend) == 2
    assert not any(kind == "reply_ended_early" for kind, _ in logged)
    assert "ended before it was finished" not in told[1]


@pytest.mark.parametrize("spec", ["openrouter:some/model", "gemini:gemini-3.1-flash-lite"])
@pytest.mark.parametrize("last", ['done "clicked"', 'say "clicked it"'])
def test_done_and_say_still_run_when_the_reply_ends_early(mock, monkeypatch, spec, last):
    """A last line that does not act runs either way: the run goes exactly as
    it does for the same reply with its stop event."""
    reply = f"click 640 300\n{last}"
    early, early_backend, early_log, early_told = run(mock, monkeypatch, spec, reply, ended_early=True)
    whole, whole_backend, whole_log, whole_told = run(mock, monkeypatch, spec, reply, ended_early=False)
    assert _clicks(early_backend) == _clicks(whole_backend) == 1
    assert [kind for kind, _ in early_log] == [kind for kind, _ in whole_log]
    assert not any(kind == "reply_ended_early" for kind, _ in early_log)
    assert (early.status, early.summary) == (whole.status, whole.summary)
    assert early_told[1:] == whole_told[1:]
    if last.startswith("done"):
        assert any(kind == "done_check" for kind, _ in early_log)  # the done was checked against the screen


def test_a_reply_that_ends_early_before_any_newline_runs_nothing(mock, monkeypatch):
    _, backend, logged, told = run(mock, monkeypatch, "openrouter:some/model", "click 640 3", ended_early=True)
    assert _clicks(backend) == 0
    assert ("reply_ended_early", {"turn": 1, "raw": "click 640 3"}) in logged
    assert "ended before it was finished" in told[1]


@pytest.mark.parametrize(
    "spec, reason",
    [
        ("openrouter:some/model", "content_filter"),
        ("vercel:google/gemini-3.1-flash-lite", "content_filter"),
        ("gemini:gemini-3.1-flash-lite", "SAFETY"),
        ("gemini:gemini-3.1-flash-lite", "RECITATION"),
        ("gemini:gemini-3.1-flash-lite", "PROHIBITED_CONTENT"),
        ("gemini:gemini-3.1-flash-lite", "OTHER"),
        ("openrouter:some/model", "a_reason_not_known_here"),
    ],
)
def test_a_reply_stopped_for_its_content_is_not_asked_for_again(mock, monkeypatch, spec, reason):
    """A content filter also leaves the last line unfinished: it does not run,
    and the model is neither asked to resend it nor shown it again."""
    _, backend, logged, told = run(mock, monkeypatch, spec, TEXT, ended_early=False, reason=reason)
    assert _clicks(backend) == 1
    assert ("reply_ended_early", {"turn": 1, "raw": "click 640 3"}) in logged
    assert "stopped your last reply" in told[1] and "Do not write that line again" in told[1]
    assert "Resend" not in told[1] and "'click 640 3'" not in told[1]


FILTERS = [
    ("openrouter:some/model", "content_filter"),
    ("vercel:google/gemini-3.1-flash-lite", "content_filter"),
    ("gemini:gemini-3.1-flash-lite", "SAFETY"),
]


@pytest.mark.parametrize("spec, reason", FILTERS)
@pytest.mark.parametrize("before", ["", "click 640 300\n"], ids=["alone", "after-a-click"])
@pytest.mark.parametrize("last", ['type "zqx filtered', 'open "zqx filtered', 'task add "zqx filtered'])
def test_a_line_a_filter_cut_inside_a_quote_is_not_quoted_back(mock, monkeypatch, spec, reason, before, last):
    """The open quote makes it a rejected line, which is normally named to the model."""
    _, backend, logged, told = run(mock, monkeypatch, spec, before + last, ended_early=False, reason=reason)
    assert _clicks(backend) == (1 if before else 0)
    assert ("reply_ended_early", {"turn": 1, "raw": last}) in logged
    assert "Do not write that line again" in told[1]
    assert "zqx" not in told[1] and "rejected" not in told[1] and "no valid command lines" not in told[1]


@pytest.mark.parametrize("spec, reason", FILTERS)
@pytest.mark.parametrize("last", ['say "zqx filtered', "say zqx filtered", "type zqx filtered"])
def test_a_filtered_line_after_a_rejected_line_is_not_quoted_back(mock, monkeypatch, spec, reason, last):
    """The finished rejected line is still named; the cut one is not listed as skipped."""
    _, _, _, told = run(mock, monkeypatch, spec, f'type "open\n{last}', ended_early=False, reason=reason)
    assert "rejected 'type \"open'" in told[1] and "Do not write that line again" in told[1]
    assert "zqx" not in told[1]


@pytest.mark.parametrize("spec", list(ADAPTERS))
@pytest.mark.parametrize("ended_early", [True, False])
def test_other_replies_still_name_a_rejected_last_line(mock, monkeypatch, spec, ended_early):
    """A dropped stream and a normal stop: the model needs to know what was wrong."""
    _, _, logged, told = run(mock, monkeypatch, spec, 'type "zqx cut', ended_early=ended_early)
    assert "rejected 'type \"zqx cut'" in told[1] and "Do not write that line again" not in told[1]
    assert not any(kind == "reply_ended_early" for kind, _ in logged)


@pytest.mark.parametrize("spec", ["openrouter:some/model", "vercel:google/gemini-3.1-flash-lite"])
@pytest.mark.parametrize("reason", ["insufficient_system_resource", "error"])
def test_a_reply_that_failed_for_a_technical_reason_may_be_resent(mock, monkeypatch, spec, reason):
    """A known transient failure is safe to retry, like a dropped stream."""
    env, deltas, stop, _ = ADAPTERS[spec]
    calls = []

    def handler(request):
        calls.append(request)
        first = len(calls) == 1
        return body(deltas(TEXT if first else 'done "ok"\n') + stop(reason if first else "stop"), done=True)

    mock(handler)
    brain, _, backend, _ = _live(TEXT, max_turns=2)
    brain.provider = get_provider(spec, cfg_with(monkeypatch, **env))
    try:
        asyncio.run(brain.run("click the button"))
    finally:
        brain.tasks.close()
    told = calls[1].content.decode()
    assert _clicks(backend) == 1
    assert "'click 640 3' did not run" in told and "Resend that command if it is still needed" in told
    assert "Do not write that line again" not in told


@pytest.mark.parametrize("reason", ["", False])
def test_empty_or_invalid_finish_reason_does_not_finish_a_reply(mock, monkeypatch, reason):
    _, backend, logged, told = run(
        mock, monkeypatch, "openrouter:some/model", TEXT, ended_early=False, reason=reason
    )
    assert _clicks(backend) == 1
    assert ("reply_ended_early", {"turn": 1, "raw": "click 640 3"}) in logged
    assert "Do not write that line again" in told[1]
    assert "Resend" not in told[1] and "'click 640 3'" not in told[1]


@pytest.mark.parametrize("reason", ["stop", "tool_calls", "function_call"])
def test_every_normal_finish_reason_still_runs_the_last_line(mock, monkeypatch, reason):
    _, backend, logged, _ = run(mock, monkeypatch, "openrouter:some/model", TEXT, ended_early=False, reason=reason)
    assert _clicks(backend) == 2
    assert not any(kind == "reply_ended_early" for kind, _ in logged)


DRAG = "move 300 300\nhold mouse\nmove 400 300\nmove 640 3"


def _drag_points(backend):
    return [(e.x, e.y) for e in backend.posted if e.kind == "mouse_drag"]


def test_a_cut_move_while_the_mouse_is_held_does_not_extend_the_drag(mock, monkeypatch):
    _, early_backend, logged, told = run(mock, monkeypatch, "openrouter:some/model", DRAG, ended_early=True)
    _, whole_backend, _, _ = run(mock, monkeypatch, "openrouter:some/model", DRAG, ended_early=False)
    cut_point = (756.6, 4.1)  # where `move 640 3` drags to on this frame
    assert cut_point in _drag_points(whole_backend)  # the finished reply drags there
    early = _drag_points(early_backend)
    assert cut_point not in early and early[0] == _drag_points(whole_backend)[0]  # move 400 300 still dragged
    assert ("reply_ended_early", {"turn": 1, "raw": "move 640 3"}) in logged
    assert "ended before it was finished" in told[1]


class _ButtonNotRecorded(HeldState):
    """An executor that does not record the held button, as the app client's
    WireSink does not: only the brain and the gate know it is down."""

    button = property(lambda self: None, lambda self, value: None)


@pytest.mark.parametrize("held", [None, _ButtonNotRecorded()], ids=["executor", "app-client"])
def test_a_cut_move_while_a_button_held_from_an_earlier_turn_does_not_drag(mock, monkeypatch, held):
    first = "move 300 300\nhold mouse\nmove 400 300\n"
    _, backend, logged, told = run(
        mock, monkeypatch, "openrouter:some/model", first, ended_early=False, second="move 640 3", held=held
    )
    assert not [e for e in backend.posted if e.kind.startswith("mouse") and (e.x, e.y) == (756.6, 4.1)]
    assert ("reply_ended_early", {"turn": 2, "raw": "move 640 3"}) in logged
    assert "ended before it was finished" in told[2]


def test_a_cut_move_with_no_button_held_still_runs(mock, monkeypatch):
    reply = "move 300 300\nhold mouse\nrelease mouse\nmove 640 3"
    _, early_backend, early_log, _ = run(mock, monkeypatch, "openrouter:some/model", reply, ended_early=True)
    _, whole_backend, _, _ = run(mock, monkeypatch, "openrouter:some/model", reply, ended_early=False)
    moves = [(e.kind, e.x, e.y) for e in whole_backend.posted if e.kind.startswith("mouse")]
    assert [(e.kind, e.x, e.y) for e in early_backend.posted if e.kind.startswith("mouse")] == moves
    assert not any(kind == "reply_ended_early" for kind, _ in early_log)


@pytest.mark.parametrize("ended_early", [True, False])
def test_the_gemini_thinking_retry_reports_whether_the_reply_ended(mock, monkeypatch, ended_early):
    """A bad request is retried without thinking: the retry's reply is the one judged."""
    _, backend, logged, _ = run(
        mock, monkeypatch, "gemini:gemini-3.1-flash-lite", TEXT, ended_early=ended_early, refused_first=True
    )
    first, retry = (json.loads(r.content) for r in run.requests[:2])
    assert "thinkingConfig" in first["generationConfig"] and "thinkingConfig" not in retry["generationConfig"]
    assert _clicks(backend) == (1 if ended_early else 2)
    assert any(kind == "reply_ended_early" for kind, _ in logged) is ended_early


# ------------------------------------------- each adapter reports the stop event


@pytest.mark.parametrize("spec", list(ADAPTERS))
@pytest.mark.parametrize("stopped", [True, False])
def test_adapters_say_whether_the_stop_event_arrived(mock, monkeypatch, spec, stopped):
    env, deltas, stop, sends_done = ADAPTERS[spec]
    events = deltas("click 1 2\nclick 6") + (stop() if stopped else [])
    mock(lambda r: body(events, done=stopped and sends_done))
    p = get_provider(spec, cfg_with(monkeypatch, **env))
    assert "".join(collect(p)) == "click 1 2\nclick 6"
    assert p.timing.finished is stopped
    assert p.timing.truncated is False


@pytest.mark.parametrize("spec", ["openrouter:some/model", "vercel:google/gemini-3.1-flash-lite"])
def test_done_marker_alone_finishes_a_reply_without_finish_reason(mock, monkeypatch, spec):
    env, deltas, _, _ = ADAPTERS[spec]
    mock(lambda r: body(deltas("click 1 2"), done=True))
    p = get_provider(spec, cfg_with(monkeypatch, **env))
    assert "".join(collect(p)) == "click 1 2"
    assert p.timing.terminated is True
    assert p.timing.finished is True


@pytest.mark.parametrize("spec", ["openrouter:some/model", "gemini:gemini-3.1-flash-lite"])
def test_a_token_limit_cut_is_still_reported_as_the_token_limit(mock, monkeypatch, spec):
    env, deltas, stop, sends_done = ADAPTERS[spec]
    limit = "MAX_TOKENS" if spec.startswith("gemini") else "length"
    mock(lambda r: body(deltas("click 1 2\nclick 6") + stop(limit), done=sends_done))
    p = get_provider(spec, cfg_with(monkeypatch, **env))
    collect(p)
    # The token limit is its own report: the loop's cut branch, unchanged.
    assert p.timing.truncated is True and p.timing.finished is False
