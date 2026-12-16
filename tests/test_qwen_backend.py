import asyncio
import base64
import json
import struct

import pytest

from freefall.config import Config
from freefall.live.qwen import DEFAULT_BASE_URL, QwenOmniBackend, create
from freefall.providers.base import ProviderError
from freefall.types import Frame, ToolSpec

TOOL = ToolSpec("act", "Do one thing", {"type": "object", "properties": {"line": {"type": "string"}}})


class FakeSocket:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(json.loads(text))


@pytest.fixture
def backend():
    b = QwenOmniBackend("qwen-test", api_key="k", base_url="https://dash.example/api-ws/v1")
    b._ws = FakeSocket()
    return b


def test_url_switches_to_wss_and_names_the_model(backend):
    assert backend.url() == "wss://dash.example/api-ws/v1/realtime?model=qwen-test"


def test_name_and_limits():
    b = QwenOmniBackend("m", api_key="k", base_url="https://x/v1/")
    assert b.name == "qwen-realtime:m" and b.base_url == "https://x/v1"
    assert b.max_fps == 1.0 and b.audio_rate == 16_000 and b.prefers_crops is False


def test_backend_refuses_to_start_without_a_key():
    with pytest.raises(ProviderError, match="no qwen API key"):
        QwenOmniBackend("m", api_key=None, base_url="https://x/v1")


def test_session_update_with_tools_and_text_replies(backend):
    msg = backend.session_update("be brief", [TOOL])
    s = msg["session"]
    assert msg["type"] == "session.update"
    assert s["instructions"] == "be brief" and s["modalities"] == ["text"]
    assert s["input_audio_format"] == "pcm16"
    assert s["turn_detection"] == {"type": "server_vad", "silence_duration_ms": backend.silence_ms}
    assert s["tools"] == [
        {"type": "function", "name": "act", "description": "Do one thing", "parameters": TOOL.parameters}
    ]


def test_session_update_speaks_and_leaves_out_empty_tools():
    b = QwenOmniBackend("m", api_key="k", base_url="https://x/v1", speak=True, silence_ms=450)
    s = b.session_update("sys", [])["session"]
    assert s["modalities"] == ["text", "audio"]
    assert "tools" not in s and s["turn_detection"]["silence_duration_ms"] == 450


def test_frames_go_in_as_image_buffer_items(backend):
    frame = Frame(b"\xff\xd8jpeg", 4, 2, 0.0)
    assert asyncio.run(backend.send_frame(frame, "note")) is True
    assert backend._ws.sent == [{"type": "input_image_buffer.append", "image": frame.b64()}]
    assert backend.frames_sent == 1


def test_audio_is_resampled_to_16k(backend):
    pcm = struct.pack("<300h", *range(300))
    asyncio.run(backend.send_audio(pcm, 24_000))
    (msg,) = backend._ws.sent
    assert msg["type"] == "input_audio_buffer.append"
    assert len(base64.b64decode(msg["audio"])) == 200 * 2


def test_audio_at_16k_is_sent_unchanged(backend):
    pcm = struct.pack("<4h", 1, -2, 3, -4)
    asyncio.run(backend.send_audio(pcm, 16_000))
    assert base64.b64decode(backend._ws.sent[0]["audio"]) == pcm


def test_sending_before_connect_is_an_error():
    b = QwenOmniBackend("m", api_key="k", base_url="https://x/v1")
    with pytest.raises(ProviderError, match="not connected"):
        asyncio.run(b.send_frame(Frame(b"j", 1, 1, 0.0)))


def test_create_defaults(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "ds-test")
    monkeypatch.delenv("FREEFALL_DASHSCOPE_BASE_URL", raising=False)
    b = create("", Config())
    assert b.model == "qwen3.8-omni-flash-realtime"
    assert b._key == "ds-test" and b.base_url == DEFAULT_BASE_URL


def test_create_takes_a_configured_base_url_and_options(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "ds-test")
    cfg = Config()
    cfg.base_urls["dashscope"] = "https://dashscope.aliyuncs.com/api-ws/v1/"
    b = create("qwen-x", cfg, speak=True)
    assert b.model == "qwen-x" and b.speak is True
    assert b.url() == "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-x"


def test_create_without_a_key_names_the_vendor(monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    with pytest.raises(ProviderError, match="no qwen API key"):
        create("", Config())
