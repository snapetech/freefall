"""Offline checks for OpenAI Realtime failures in both session modes."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.live.agent import LiveAgent
from freefall.live.openai import OpenAIRealtimeBackend
from freefall.providers import openai_realtime
from freefall.providers.base import ProviderError


@pytest.mark.parametrize("key", [None, ""])
def test_missing_key_fails_before_connecting(monkeypatch, key):
    if key is None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENAI_API_KEY", key)
    connect = Mock(side_effect=AssertionError("unexpected WebSocket connection"))
    monkeypatch.setattr(openai_realtime, "connect", connect)
    with pytest.raises(ProviderError, match="OPENAI_API_KEY"):
        asyncio.run(anext(openai_realtime.OpenAIRealtime().stream([])))
    connect.assert_not_called()


@pytest.mark.parametrize("response", [None, {}, {"status": None}])
def test_missing_single_turn_status_is_a_provider_error(monkeypatch, response):
    socket = AsyncMock()
    socket.recv.return_value = json.dumps({"type": "response.done", "response": response})
    connect = Mock(return_value=AsyncMock())
    connect.return_value.__aenter__.return_value = socket
    monkeypatch.setattr(openai_realtime, "connect", connect)
    provider = openai_realtime.OpenAIRealtime(api_key="dummy")
    with pytest.raises(ProviderError, match="status"):
        asyncio.run(anext(provider.stream([])))


@pytest.mark.parametrize(
    "status,errors",
    [
        ("failed", ["Realtime response: failed"]),
        ("incomplete", ["Realtime response: incomplete"]),
        (None, ["Realtime response missing status"]),
        ("completed", []),
        ("cancelled", []),
    ],
)
def test_live_summary_records_failures_and_keeps_the_next_turn(status, errors):
    async def run():
        backend = OpenAIRealtimeBackend(api_key="dummy")
        backend._ws = AsyncMock()
        backend._ws.recv.side_effect = [
            json.dumps(
                {
                    "type": "response.done",
                    "response": {
                        "status": status,
                        "status_details": {"error": {"message": "private detail"}},
                        "usage": {"output_tokens": 3},
                    },
                }
            ),
            json.dumps({"type": "response.done", "response": {"status": "completed", "usage": {"output_tokens": 2}}}),
        ]
        session = Mock(emit=AsyncMock())
        session.clock.now.return_value = 1.0
        agent = LiveAgent(session, backend, Mock(stats={}), None)
        turns = 0
        async for event in backend.events():
            await agent._on_event(event)
            if event.kind == "turn_complete":
                turns += 1
                if turns == 2:
                    break
        return agent.summary()

    summary = asyncio.run(run())
    assert summary["usage"]["out_text"] == 5
    assert summary["interrupts"] == int(status == "cancelled")
    assert summary["errors"] == errors
