import asyncio

import httpx
import pytest

from freefall.providers import _http
from freefall.providers.base import Message, ProviderError
from freefall.providers.openai_compatible import OpenAICompatibleProvider


def collect(monkeypatch, body: str) -> list[str]:
    async def stream():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=body))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda base_url: client)
            provider = OpenAICompatibleProvider("test", None, "https://example.invalid")
            return [s async for s in provider.stream([Message("user", "hello")])]

    return asyncio.run(stream())


def test_comments_alone_are_not_stream_data(monkeypatch):
    with pytest.raises(ProviderError, match="sent no stream events"):
        collect(monkeypatch, ": keepalive\n\n")


def test_stream_can_finish_without_text(monkeypatch):
    assert collect(monkeypatch, "data: [DONE]\n\n") == []
    assert collect(monkeypatch, ': keepalive\n\ndata: {"usage": {"prompt_tokens": 7}}\n\n') == []


def test_multiline_event_keeps_nested_data_and_ignores_comments(monkeypatch):
    body = (
        "event: message\r\n"
        'data: {"choices": [\r\n'
        ": keepalive\r\n"
        'data: {"delta": {"content": "hello"}}\r\n'
        "data:]}\r\n\r\n"
        "data: [DONE]\r\n\r\n"
        'data: {"choices": [{"delta": {"content": "ignored"}}]}\r\n\r\n'
    )
    assert collect(monkeypatch, body) == ["hello"]


def test_blank_line_discards_incomplete_event_and_eof_keeps_last_event(monkeypatch):
    body = 'data: {"choices":\n\ndata: {"choices":\ndata: [{"delta": {"content": "last"}}]}'
    assert collect(monkeypatch, body) == ["last"]


def test_single_line_events_without_blank_separators(monkeypatch):
    body = (
        'data: {"choices": [{"delta": {"content": "one"}}]}\n'
        'data: {"choices": [{"delta": {"content": "two"}}]}\n'
        "data: [DONE]\n"
    )
    assert collect(monkeypatch, body) == ["one", "two"]


def test_bad_line_does_not_hide_next_complete_object(monkeypatch):
    body = 'data: not-json\ndata: {"choices": [{"delta": {"content": "ok"}}]}\n\n'
    assert collect(monkeypatch, body) == ["ok"]


@pytest.mark.parametrize("choices", ['"bad"', '[{"delta":{"content":"partial"}},null]'])
def test_bad_choices(monkeypatch, choices):
    with pytest.raises(ProviderError, match="invalid stream choices"):
        collect(monkeypatch, 'data: {"choices":' + choices + "}")


def test_interleaved_alternative(monkeypatch):
    body = (
        'data: {"choices":[{"index":1,"delta":{"content":"other"}},{"index":0,"delta":{"content":"a"}}]}\n'
        'data: {"choices":[{"index":1,"delta":{"content":"ignored"}}]}\n'
        'data: {"choices":[{"index":0,"delta":{"content":"b"}}]}'
    )
    assert collect(monkeypatch, body) == ["a", "b"]


@pytest.mark.parametrize("delta", ['"bad"', '{"content":42}', '{"content":["private"]}'])
def test_bad_delta(monkeypatch, delta):
    with pytest.raises(ProviderError) as exc:
        collect(monkeypatch, 'data: {"choices":[{"delta":' + delta + "}]}")
    assert "private" not in str(exc.value)


def test_unusable_accounting_trailer(monkeypatch):
    body = 'data: {"choices":[{"delta":{"content":"ok"}}]}\ndata: {"usage":"unavailable"}'
    assert collect(monkeypatch, body) == ["ok"]
