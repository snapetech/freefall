"""A busy server gets the same single retry whether it says so in the HTTP
status or inside the stream.

A 503 before any line of a turn went out has been planned once more for a
while. Anthropic's "overloaded" (HTTP 529, or an SSE error event of type
overloaded_error after HTTP 200) ended the task at once, as did an error event
with code 503 inside a Gemini or Chat Completions stream (OpenRouter sends
errors that way). Now they get the same single retry, only before any line of
the turn went out, and a second failure says what to do. A 4xx, a missing code
and other error types are unchanged, and an event's own code decides even when
its message quotes another status ("HTTP 529"). Offline: the real adapters over an
in-memory HTTP transport, a recording input backend, no model or real input.
"""

import asyncio
import json

import httpx
import pytest

from freefall.decide.fake import FakeDecider
from freefall.providers import _http, openai_responses
from freefall.providers.anthropic import AnthropicProvider
from freefall.providers.base import ProviderError, blip_delay, next_step
from freefall.providers.chatgpt import codex_error
from freefall.providers.gemini import GeminiProvider
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.providers.vercel import VercelProvider
from test_brain import _clicks, _live

URL = "https://model.example.invalid"
BUSY = "Try again in a minute or pick another model."


def sse(*events):
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events)


class Anthropic:
    make = staticmethod(lambda: AnthropicProvider("fixture", "key", URL))
    done = sse(
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": 'done "checked"\n'}},
        {"type": "message_stop"},
    )

    @staticmethod
    def error(kind):
        return {"type": "error", "error": {"type": kind, "message": "synthetic"}}

    @staticmethod
    def text(line):
        return {"type": "content_block_delta", "delta": {"type": "text_delta", "text": line}}


class Gemini:
    make = staticmethod(lambda: GeminiProvider("gemini-2.5-flash", "key", URL, thinking=None))
    done = sse({"candidates": [{"content": {"parts": [{"text": 'done "checked"\n'}]}, "finishReason": "STOP"}]})

    @staticmethod
    def error(code, status="UNAVAILABLE"):
        return {"error": {"code": code, "status": status, "message": "synthetic"}}

    @staticmethod
    def text(line):
        return {"candidates": [{"content": {"parts": [{"text": line}]}}]}


class Chat:
    make = staticmethod(lambda: OpenAICompatibleProvider("m", "key", URL))
    done = sse(
        {"choices": [{"delta": {"content": 'done "checked"\n'}}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    )

    @staticmethod
    def error(code, kind="server_error"):
        return {"error": {"code": code, "type": kind, "message": "synthetic"}}

    @staticmethod
    def text(line):
        return {"choices": [{"delta": {"content": line}}]}


class Vercel(Chat):
    make = staticmethod(lambda: VercelProvider("m", "key", URL))


stream = sse  # a reply that begins with HTTP 200: its SSE body


def http(status):
    """A reply that fails with this HTTP status (and Retry-After: 2)."""
    return status


def held(first, rest):
    """A reply that begins with HTTP 200, sends `first`, and sends `rest` only
    once the input backend has posted a click."""
    return (first, rest)


def run(monkeypatch, api, *replies):
    """One turn against scripted replies: result, request count, waits, clicks."""

    async def go():
        brain, _, backend, _ = _live(
            "", decider=FakeDecider({"risk": 0, "step_done": 0.99}), max_turns=1, early_done_threshold=None
        )
        calls, waits = [], []

        def respond(request):
            calls.append(request)
            reply = replies[min(len(calls), len(replies)) - 1]
            if isinstance(reply, int):
                return httpx.Response(reply, headers={"retry-after": "2"}, json=Anthropic.error("overloaded_error"))
            if isinstance(reply, tuple):
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=after_click(*reply))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=reply)

        async def after_click(first, rest):
            yield first.encode()
            for _ in range(400):
                if _clicks(backend):
                    break
                await asyncio.sleep(0.005)
            yield rest.encode()

        async def wait(seconds):
            waits.append(seconds)

        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                monkeypatch.setattr(_http, "client", lambda _base: client)
                brain.provider = api.make()
                brain._blip_sleep = wait
                result = await brain.run("check the page")
            return result, len(calls), waits, _clicks(backend)
        finally:
            brain.tasks.close()

    return asyncio.run(go())


def quoting(code, status_text, **extra):
    """An in-stream error event whose message quotes another server's status."""
    return {
        "error": {"code": code, "message": f"Invalid choice. Earlier {status_text} from previous provider.", **extra}
    }


def quoting_without_code(status_text, **extra):
    """The same event with no code at all."""
    event = quoting(None, status_text, **extra)
    del event["error"]["code"]
    return event


BUSY_CASES = {
    "anthropic-http-529": (Anthropic, http(529), 2.0),  # Retry-After honoured
    "anthropic-in-band-overloaded": (Anthropic, stream(Anthropic.error("overloaded_error")), 1.0),
    "anthropic-http-503-control": (Anthropic, http(503), 2.0),  # unchanged
    "gemini-in-stream-503": (Gemini, stream(Gemini.error(503)), 1.0),
    "chat-in-stream-503": (Chat, stream(Chat.error(503)), 1.0),
    # A limit of requests a minute, or the service's own failure, said inside the stream.
    "anthropic-in-band-rate-limit": (Anthropic, stream(Anthropic.error("rate_limit_error")), 1.0),
    "anthropic-in-band-api-error": (Anthropic, stream(Anthropic.error("api_error")), 1.0),
    "gemini-in-stream-429": (Gemini, stream(Gemini.error(429, "RESOURCE_EXHAUSTED")), 1.0),
    "chat-in-stream-429-naming-overloaded": (
        Chat,
        stream({"error": {"code": 429, "message": "Provider returned error: overloaded_error"}}),
        1.0,
    ),
    "chat-in-stream-429-quoting-http-529": (Chat, stream(quoting(429, "HTTP 529")), 1.0),
}


@pytest.mark.parametrize("case", list(BUSY_CASES))
def test_a_busy_server_before_any_line_is_planned_once_more(monkeypatch, case):
    api, failure, wait = BUSY_CASES[case]
    result, calls, waits, clicks = run(monkeypatch, api, failure, api.done)
    assert waits == [wait], result.error
    assert calls == 2
    assert result.status != "error", result.error
    assert clicks == 0


NOT_BUSY_CASES = {
    "anthropic-http-400": (Anthropic, http(400)),
    "gemini-in-stream-400": (Gemini, stream(Gemini.error(400, "INVALID_ARGUMENT"))),
    "gemini-in-stream-no-code": (Gemini, stream({"error": {"status": "UNAVAILABLE"}})),
    "chat-in-stream-400": (Chat, stream(Chat.error(400, "invalid_request_error"))),
    # A relay passing an Anthropic body through in a 4xx event: its code decides.
    "chat-in-stream-400-naming-overloaded": (
        Chat,
        stream({"error": {"code": 400, "message": "Provider returned error: overloaded_error"}}),
    ),
    # The event's code decides, not an "HTTP NNN" its message quotes.
    "chat-in-stream-400-quoting-http-529": (Chat, stream(quoting(400, "HTTP 529"))),
    "gemini-in-stream-400-quoting-http-529": (Gemini, stream(quoting(400, "HTTP 529", status="INVALID_ARGUMENT"))),
    "chat-in-stream-400-quoting-http-503": (Chat, stream(quoting(400, "HTTP 503"))),  # retried on main
    # With no code, or a null one, nothing in the event names a status: never its text.
    "chat-in-stream-no-code-quoting-http-529": (Chat, stream(quoting_without_code("HTTP 529"))),
    "chat-in-stream-null-code-quoting-http-529": (Chat, stream(quoting(None, "HTTP 529"))),
    "chat-in-stream-no-code-quoting-http-503": (Chat, stream(quoting_without_code("HTTP 503"))),  # retried on main
    "chat-in-stream-null-code-quoting-http-503": (Chat, stream(quoting(None, "HTTP 503"))),  # retried on main
    "gemini-in-stream-no-code-quoting-http-529": (
        Gemini,
        stream(quoting_without_code("HTTP 529", status="INVALID_ARGUMENT")),
    ),
    "gemini-in-stream-null-code-quoting-http-503": (
        Gemini,
        stream(quoting(None, "HTTP 503", status="INVALID_ARGUMENT")),
    ),
    # Adapters that raise an error event as text alone: a status its message
    # quotes is not read either (only the adapters' own "HTTP 503 from host").
    "vercel-in-stream-quoting-http-529": (Vercel, stream(quoting(None, "HTTP 529"))),
    "vercel-in-stream-quoting-http-503": (Vercel, stream(quoting(None, "HTTP 503"))),  # retried on main
    "chat-in-stream-text-code": (Chat, stream(Chat.error("503"))),
    "chat-in-stream-string-error": (Chat, stream({"error": "overloaded"})),
}


@pytest.mark.parametrize("case", list(NOT_BUSY_CASES))
def test_other_errors_are_not_taken_for_a_busy_server(monkeypatch, case):
    api, failure = NOT_BUSY_CASES[case]
    result, calls, waits, _ = run(monkeypatch, api, failure, api.done)
    assert waits == [] and calls == 1
    assert result.status == "error"


@pytest.mark.parametrize(
    "api, failure",
    [
        (Anthropic, http(529)),
        (Anthropic, stream(Anthropic.error("overloaded_error"))),
        (Gemini, stream(Gemini.error(503))),
        (Chat, stream(Chat.error(503))),
    ],
    ids=["anthropic-http-529", "anthropic-in-band-overloaded", "gemini-in-stream-503", "chat-in-stream-503"],
)
def test_a_second_busy_reply_ends_the_task_with_what_to_do(monkeypatch, api, failure):
    result, calls, waits, _ = run(monkeypatch, api, failure, failure)
    assert calls == 2 and len(waits) == 1
    assert result.status == "error"
    assert result.error.startswith(BUSY)
    assert "after one retry" in result.error


@pytest.mark.parametrize(
    "api, cut",
    [
        (Anthropic, stream(Anthropic.text("click 100 200\n"), Anthropic.error("overloaded_error"))),
        (Gemini, stream(Gemini.text("click 100 200\n"), Gemini.error(503))),
        (Chat, stream(Chat.text("click 100 200\n"), Chat.error(503))),
    ],
    ids=["anthropic", "gemini", "chat"],
)
def test_never_again_once_a_line_of_the_turn_went_out(monkeypatch, api, cut):
    result, calls, waits, _ = run(monkeypatch, api, cut, api.done)
    assert calls == 1 and waits == [], "a line of the turn was handed on: planning again could repeat it"
    assert result.status == "error"


def test_a_partial_line_cut_by_a_busy_server_is_planned_once_more(monkeypatch):
    # No newline yet: the line never reached the input backend, so planning
    # the turn again cannot repeat it.
    cut = stream(Chat.text("click 100 2"), Chat.error(503))
    result, calls, waits, clicks = run(monkeypatch, Chat, cut, Chat.done)
    assert waits == [1.0] and calls == 2, result.error
    assert result.status != "error", result.error
    assert clicks == 0


def test_a_busy_server_after_a_click_went_out_is_not_retried(monkeypatch):
    # The 503 arrives only once the click was posted: planning again could click twice.
    cut = held(stream(Chat.text("click 100 200\n")), stream(Chat.error(503)))
    result, calls, waits, clicks = run(monkeypatch, Chat, cut, Chat.done)
    assert clicks == 1
    assert calls == 1 and waits == []
    assert result.status == "error"


def test_a_refused_key_is_not_retried(monkeypatch):
    result, calls, waits, _ = run(monkeypatch, Anthropic, http(401), Anthropic.done)
    assert calls == 1 and waits == []
    assert result.error.startswith("Re-enter the key")


def responses_error(monkeypatch, event):
    """The error the OpenAI Responses adapter raises for this event in a stream that began with HTTP 200."""
    body = sse(event)
    real = httpx.AsyncClient

    def respond(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    monkeypatch.setattr(
        openai_responses.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw)
    )
    provider = openai_responses.OpenAIResponses("m", api_key="key", base_url=URL)

    async def go():
        with pytest.raises(ProviderError) as caught:
            async for _ in provider.stream([]):
                pass
        return caught.value

    return asyncio.run(go())


@pytest.mark.parametrize("status_text", ["HTTP 529", "HTTP 503"])  # 503 was retried on main
@pytest.mark.parametrize("kind", ["response.failed", "response.incomplete"])
def test_a_responses_event_quoting_a_status_is_not_taken_for_a_busy_server(monkeypatch, kind, status_text):
    event = {
        "type": kind,
        "response": {"error": {"code": "invalid_prompt", "message": f"Earlier {status_text} from gateway."}},
    }
    error = responses_error(monkeypatch, event)
    assert status_text in str(error)
    assert blip_delay(error) is None and next_step(error) is None


@pytest.mark.parametrize(
    "event, wait",
    [
        ({"type": "response.failed", "response": {"error": {"code": "server_error", "message": "synthetic"}}}, 1.0),
        ({"type": "response.failed", "response": {"error": {"code": "rate_limit_exceeded"}}}, 1.0),
        ({"type": "error", "code": "server_error", "message": "synthetic"}, 1.0),  # the code is on the event itself
        ({"type": "response.failed", "response": {"error": {"code": "insufficient_quota"}}}, None),
        ({"type": "error", "code": "invalid_prompt", "message": "server_error"}, None),
    ],
)
def test_the_name_of_a_responses_error_decides(monkeypatch, event, wait):
    assert blip_delay(responses_error(monkeypatch, event)) == wait


def test_classification():
    from freefall.providers.base import stream_status  # new here

    in_band = ProviderError("Anthropic error: overloaded_error")
    assert blip_delay(in_band) == 1.0
    assert next_step(in_band) == BUSY
    assert blip_delay(ProviderError("HTTP 529 from api.anthropic.com: overloaded", status=529, retry_after=30)) == 5.0
    assert next_step(ProviderError("HTTP 529 from api.anthropic.com: overloaded", status=529)) == BUSY
    # Its status decides for an HTTP error, whatever its body names.
    named = ProviderError('HTTP 400 from api.anthropic.com: {"type": "overloaded_error"}', status=400)
    assert blip_delay(named) is None and next_step(named) is None
    for other in ("rate_limit_error", "api_error", "overloaded"):
        assert blip_delay(ProviderError(f"Anthropic error: {other}")) is None
    # Another provider's message quoting the type is not Anthropic's in-band error.
    for text in (
        "openai-compatible error: Provider returned error: overloaded_error",
        'openai-compatible error: {"type":"error","error":{"type":"overloaded_error"}}',
    ):
        assert blip_delay(ProviderError(text)) is None and next_step(ProviderError(text)) is None
    # An in-stream event's code decides; text it quotes does not.
    quoted = "openai-compatible error: Invalid choice. Earlier HTTP 529 from previous provider."
    for code in (400, "503", None):
        assert blip_delay(ProviderError(quoted, code=code, in_stream=True)) is None
        assert next_step(ProviderError(quoted, code=code, in_stream=True)) is None
    assert blip_delay(ProviderError("Gemini error: UNAVAILABLE", code=503, in_stream=True)) == 1.0
    # Without a code, the adapters' own "HTTP 503 from host" form still counts,
    # and only at the start: not a status quoted further on, as Codex passes on.
    assert blip_delay(ProviderError("HTTP 503 from api.example.invalid: busy")) == 1.0
    for status_text in ("HTTP 529", "HTTP 503"):
        quoted = ProviderError(
            codex_error("Codex turn failed", {"message": f"Earlier {status_text} from gateway"}, None)
        )
        assert blip_delay(quoted) is None and next_step(quoted) is None
    # In a stream: only the code or name of a busy server or of a limit becomes a status.
    assert [stream_status(c) for c in (429, 500, 502, 503, 504, 529)] == [429, 500, 502, 503, 504, 529]
    assert [stream_status(c) for c in ("server_error", "rate_limit_exceeded", "api_error")] == [500, 429, 500]
    for code in (400, 401, 402, 403, 404, 501, None, "503", 503.0, True, "insufficient_quota", "invalid_prompt"):
        assert stream_status(code) is None
