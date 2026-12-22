"""An Anthropic message_stop can follow a token cutoff, even mid-command."""

import asyncio
import json

import httpx
import pytest

from freefall.providers import _http
from freefall.providers.anthropic import AnthropicProvider
from test_brain import make as make_brain


@pytest.mark.parametrize(
    "chunks,reason,status",
    [
        (["click 40 ", "5"], "max_tokens", "max_turns"),
        (["do", "ne"], "max_tokens", "max_turns"),
        (["do", "ne"], "end_turn", "done"),
    ],
)
def test_anthropic_final_planner_line(monkeypatch, chunks, reason, status):
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 12}}},
        *({"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}} for text in chunks),
        {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 32}},
        {"type": "message_stop"},
    ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    brain, _, backend, _ = make_brain("", max_tokens=32)
    brain.provider = AnthropicProvider("test", "fixture", "https://example.invalid")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            return await brain.run("test")

    result = asyncio.run(run())
    assert len(requests) == (brain.cfg.max_turns if status == "max_turns" else 1)
    assert result.status == status
    assert brain.provider.timing.output_tokens == 32
    assert backend.posted == []
    if status == "max_turns":
        assert result.timings == []
        assert brain.provider.timing.done_at is not None
    else:
        assert [t.command for t in result.timings] == ["done"]
        assert brain.provider.timing.done_at is not None
