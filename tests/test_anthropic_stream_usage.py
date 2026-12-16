import asyncio
import json

import httpx
import pytest

from freefall.providers import _http
from freefall.providers.anthropic import AnthropicProvider
from freefall.providers.base import Message


@pytest.mark.parametrize(
    "deltas,expected",
    [
        ([{"input_tokens": None}], (9, 1)),
        ([{"output_tokens": 4}, {"input_tokens": 10}], (10, 4)),
        ([{"output_tokens": 4}, {"output_tokens": 7}], (9, 7)),
        ([{"output_tokens": 0}], (9, 0)),
    ],
)
def test_anthropic_keeps_latest_reported_usage_per_field(monkeypatch, deltas, expected):
    async def run():
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 9, "output_tokens": 1}}},
            *({"type": "message_delta", "usage": usage} for usage in deltas),
            {"type": "message_stop"},
        ]
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=body))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda _: client)
            provider = AnthropicProvider("test", "test", "https://example.invalid")
            assert [text async for text in provider.stream([Message("user", "Hello")])] == []
            assert (provider.timing.input_tokens, provider.timing.output_tokens) == expected

    asyncio.run(run())
