"""A leading SSE BOM must not hide the first provider event."""

import asyncio
import json

import httpx
import pytest

from freefall.providers import _http
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.types import Message


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, body: bytes):
        self.body = body

    async def __aiter__(self):
        for byte in self.body:
            yield bytes([byte])


@pytest.mark.parametrize("prefix", [b"", b"\xef\xbb\xbf"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_sse_preserves_first_event_and_unicode_text(monkeypatch, prefix, newline):
    expected = [{"text": "first"}, {"text": "\ufeff你好"}]
    text = "".join(f"data: {json.dumps(event, ensure_ascii=False)}{newline}{newline}" for event in expected)
    body = prefix + text.encode("utf-8")

    async def run():
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=ByteStream(body))
        )
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda *args, **kwargs: client)
            events = _http.sse_json("https://model.invalid/stream", headers={}, payload={})
            assert [event async for event in events] == expected

    asyncio.run(run())


def test_compatible_provider_keeps_first_text_delta(monkeypatch):
    event = {"choices": [{"delta": {"content": "done"}}]}
    body = b"\xef\xbb\xbf" + f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode()

    async def run():
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=ByteStream(body))
        )
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda *args, **kwargs: client)
            provider = OpenAICompatibleProvider("test", None, "https://model.invalid/v1")
            assert [text async for text in provider.stream([Message("user", "test")])] == ["done"]

    asyncio.run(run())
