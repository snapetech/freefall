"""A stream can have valid events and still give the planner no text (#832)."""

import asyncio
import json
from contextlib import closing

import httpx
import pytest

from freefall.providers import _http
from freefall.providers.anthropic import AnthropicProvider
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from test_brain import make

ROLE = 'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
BLANK = 'data: {"choices":[{"delta":{"content":" \\t\\n"}}]}\n\n'
COMMAND = 'data: {"choices":[{"delta":{"content":"done \\"ready\\""}}]}\n\n'
USAGE = 'data: {"choices":[],"usage":{"prompt_tokens":7}}\n\n'
EMPTY_AT_LIMIT = 'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
END = "data: [DONE]\n\n"


def plan(monkeypatch, body, *, stop=False, provider=None):
    brain, _, backend, _ = make("", verify_done=False)
    brain.provider = provider or OpenAICompatibleProvider("test", None, "https://example.invalid")
    requests = []

    def reply(request):
        requests.append(request)
        if stop:
            brain.killswitch.trigger("user stop")
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            monkeypatch.setattr(_http, "client", lambda base_url: client)
            return await brain.run("read the label")

    with closing(brain.tasks):
        result = asyncio.run(run())
    assert len(requests) == 1
    assert not backend.posted
    return result


@pytest.mark.parametrize("body", [END, USAGE, ROLE + END, BLANK + BLANK + END, EMPTY_AT_LIMIT])
def test_empty_plan_stops_without_sending_the_screen_again(monkeypatch, body):
    result = plan(monkeypatch, body)
    assert result.status == "error" and result.failed_model == "openai-compatible:test"
    assert result.error == "the planner returned no text"
    assert result.commands == 0


def test_text_can_follow_a_role_and_whitespace_and_end_with_usage(monkeypatch):
    result = plan(monkeypatch, ROLE + BLANK + COMMAND + USAGE + END)
    assert result.status == "done" and result.commands == 1 and result.summary == "ready"


def test_stopping_before_the_first_token_is_not_a_model_failure(monkeypatch):
    result = plan(monkeypatch, END, stop=True)
    assert result.status == "stopped" and result.summary == "user stop"
    assert not result.failed_model


def anthropic_reply(reason, *, text=None):
    events = [{"type": "message_start", "message": {"usage": {"input_tokens": 12}}}]
    if text is not None:
        events.append({"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}})
    events.extend(
        [
            {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": "private text"}},
            {"type": "message_stop"},
        ]
    )
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events)


@pytest.mark.parametrize(
    "reason",
    ["end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn", "refusal", "model_context_window_exceeded"],
)
def test_empty_anthropic_plan_reports_a_known_stop_reason(monkeypatch, reason):
    provider = AnthropicProvider("test", "fake", "https://example.invalid")
    result = plan(monkeypatch, anthropic_reply(reason), provider=provider)
    assert result.status == "error" and result.failed_model == "anthropic:test"
    assert result.commands == 0
    if reason == "max_tokens":
        assert result.error == "Anthropic response cut off at the token limit (max_tokens)"
    else:
        assert result.error == f"the planner returned no text: Anthropic stop_reason={reason}"


@pytest.mark.parametrize("reason", [None, "private text", ["end_turn"]])
def test_anthropic_does_not_report_private_or_previous_stop_reason(monkeypatch, reason):
    provider = AnthropicProvider("test", "fake", "https://example.invalid")
    result = plan(monkeypatch, anthropic_reply(reason), provider=provider)
    assert result.error == "the planner returned no text"


def test_anthropic_stop_reason_does_not_replace_text_or_user_stop(monkeypatch):
    provider = AnthropicProvider("test", "fake", "https://example.invalid")
    result = plan(monkeypatch, anthropic_reply("end_turn", text='done "ready"'), provider=provider)
    assert result.status == "done" and result.summary == "ready"
    result = plan(monkeypatch, anthropic_reply("end_turn"), provider=provider, stop=True)
    assert result.status == "stopped" and not result.failed_model


@pytest.mark.parametrize("delta", ["private text", ["max_tokens"], 1, [], False])
def test_malformed_anthropic_message_delta_is_a_provider_error(monkeypatch, delta):
    provider = AnthropicProvider("test", "fake", "https://example.invalid")
    body = f'data: {json.dumps({"type": "message_delta", "delta": delta})}\n\ndata: {{"type":"message_stop"}}\n\n'
    result = plan(monkeypatch, body, provider=provider)
    assert result.status == "error" and result.failed_model == "anthropic:test"
    assert result.error == "Anthropic sent an invalid message delta"
