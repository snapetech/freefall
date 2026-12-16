import asyncio

import httpx
import pytest

from freefall.audio import stt


def transcribe(monkeypatch, body):
    async def run():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, content=body))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(stt, "client", lambda _: client)
            model = stt.OpenAITranscription("test", "test", "https://example.invalid/v1")
            return await model.transcribe(b"\x00\x00", 16000)

    return asyncio.run(run())


@pytest.mark.parametrize("body", [b"<html>Not the API</html>", b"[]", b"{}", b'{"text":null}', b'{"text":0}'])
def test_invalid_transcription_response_is_not_silence(monkeypatch, body):
    with pytest.raises(RuntimeError, match="STT returned an invalid transcription response"):
        transcribe(monkeypatch, body)


@pytest.mark.parametrize("text,expected", [("  hello  ", "hello"), ("", "")])
def test_transcription_accepts_text_and_silence(monkeypatch, text, expected):
    body = ('{"text":"' + text + '"}').encode()
    assert transcribe(monkeypatch, body) == expected
