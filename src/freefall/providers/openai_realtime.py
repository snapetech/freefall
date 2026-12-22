"""One explicit turn per WebSocket. Audio chunks are raw mono PCM16LE at 24 kHz."""

import asyncio
import base64
import json
import os
import re
import ssl
from dataclasses import asdict
from urllib.parse import urlencode

import certifi
from websockets.asyncio.client import connect

from ..config import ws_proxy
from .base import ProviderError, StreamTiming
from .openai_responses import image_part


class OpenAIRealtime:
    supports_images = True
    supports_audio_in = True

    def __init__(
        self,
        model="gpt-realtime-2.1",
        *,
        api_key=None,
        base_url="https://api.openai.com/v1",
    ):
        self.model = model
        self.name = f"openai-realtime:{model}"
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800, audio=None):
        """Supply a finite async iterable of PCM chunks via audio to stream an utterance."""
        self.timing = StreamTiming()
        key = self.api_key or os.environ.get("OPENAI_API_KEY")
        if not isinstance(key, str) or not key.strip():
            raise ProviderError("no OpenAI API key (set OPENAI_API_KEY)")
        url = self.base_url.replace("https://", "wss://", 1) + "/realtime?" + urlencode({"model": self.model})
        async with connect(
            url,
            ssl=ssl.create_default_context(cafile=certifi.where()),
            additional_headers={"Authorization": f"Bearer {key}"},
            proxy=ws_proxy(url),
            happy_eyeballs_delay=0.25,
        ) as ws:
            self.timing.mark_headers()

            async def send(kind, **fields):
                await ws.send(json.dumps({"type": kind, **fields}))

            session = {
                "type": "realtime",
                "output_modalities": ["text"],
                "max_output_tokens": max_tokens,
                "audio": {
                    "input": {
                        "turn_detection": None,
                        "format": {"type": "audio/pcm", "rate": 24000},
                    }
                },
            }
            if tools:
                session["tools"] = [{"type": "function", **asdict(t)} for t in tools]
            instructions = [m.content for m in messages if m.role in ("system", "developer")]
            if instructions:
                session["instructions"] = "\n".join(instructions)
            await send("session.update", session=session)
            for message in messages:
                if message.role in ("system", "developer"):
                    continue
                kind = "output_text" if message.role == "assistant" else "input_text"
                await send(
                    "conversation.item.create",
                    item={
                        "type": "message",
                        "role": message.role,
                        "content": [{"type": kind, "text": message.content}],
                    },
                )
            for frame in images:
                await send(
                    "conversation.item.create",
                    item={
                        "type": "message",
                        "role": "user",
                        "content": [image_part(frame)],
                    },
                )
            size = 0
            if audio is not None:
                async for chunk in audio:
                    if chunk:
                        size += len(chunk)
                        await send(
                            "input_audio_buffer.append",
                            audio=base64.b64encode(chunk).decode("ascii"),
                        )
            if size:
                await send("input_audio_buffer.commit")
            await send("response.create")
            while True:
                # asyncio.timeout around the read only (never the yield), not
                # wait_for: on Python 3.11 wait_for drops a cancel that lands
                # as a message arrives.
                async with asyncio.timeout(60):
                    raw = await ws.recv()
                try:
                    event = json.loads(raw)
                except (TypeError, ValueError):
                    raise ProviderError("Realtime sent a message that is not JSON") from None
                kind = event.get("type") if isinstance(event, dict) else None
                if not isinstance(kind, str) or not kind.strip():
                    raise ProviderError("Realtime sent an event without a type")
                if kind == "response.output_text.delta":
                    delta = event.get("delta")
                    if not isinstance(delta, str):
                        raise ProviderError("Realtime sent a text delta without text")
                    if not delta:
                        continue
                    self.timing.mark_token()
                    yield delta
                elif kind == "error":
                    # Error text can contain private data or an old HTTP status
                    # that the planner would mistake for a retryable response.
                    err = event.get("error")
                    code = err.get("code") if isinstance(err, dict) else None
                    if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
                        raise ProviderError(f"Realtime error: {code}")
                    raise ProviderError("Realtime returned an error")
                elif kind == "response.done":
                    self.timing.mark_done()
                    response = event.get("response")
                    status = response.get("status") if isinstance(response, dict) else None
                    if not isinstance(status, str) or not status.strip():
                        raise ProviderError("Realtime sent a done event without a status")
                    if status != "completed":
                        if status in {"cancelled", "failed", "incomplete"}:
                            raise ProviderError(f"Realtime response: {status}")
                        raise ProviderError("Realtime response did not complete")
                    return


def create(model, config):
    return OpenAIRealtime(
        model,
        api_key=config.api_key("openai"),
        base_url=config.base_url("openai") or "https://api.openai.com/v1",
    )
