"""Anthropic Messages API (streaming SSE) over httpx."""

from __future__ import annotations

from typing import AsyncIterator, Sequence

from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec

API_VERSION = "2023-06-01"

# Only expose known stop reasons. Stop sequences and other response fields can
# contain private text supplied by the user or model.
_STOP_REASONS = {
    "end_turn",
    "max_tokens",
    "stop_sequence",
    "tool_use",
    "pause_turn",
    "refusal",
    "model_context_window_exceeded",
}


def build_payload(model: str, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
    system = "\n\n".join(m.content for m in messages if m.role == "system")
    convo: list[dict] = []
    for m in messages:
        if m.role == "system":
            continue
        convo.append({"role": m.role, "content": [{"type": "text", "text": m.content}]})
    if images:
        if not convo or convo[-1]["role"] != "user":
            convo.append({"role": "user", "content": []})
        blocks = [
            {"type": "image", "source": {"type": "base64", "media_type": f.mime, "data": f.b64()}} for f in images
        ]
        # Images before the text of the last user turn, as Anthropic recommends.
        convo[-1]["content"] = blocks + convo[-1]["content"]
    payload = {"model": model, "max_tokens": max_tokens, "messages": convo, "stream": True}
    if system:
        payload["system"] = system
    return payload


class AnthropicProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str, api_key: str | None, base_url: str):
        self.model = model
        self.name = f"anthropic:{model}"
        self._key = api_key
        self.base_url = base_url
        self.timing = StreamTiming()
        self.empty_reply_note = ""

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self._key:
            raise ProviderError("no Anthropic API key (set ANTHROPIC_API_KEY)")
        self.timing = StreamTiming()
        self.empty_reply_note = ""
        note = ""
        saw_text = False
        headers = {"x-api-key": self._key, "anthropic-version": API_VERSION, "content-type": "application/json"}
        payload = build_payload(self.model, messages, images, max_tokens)
        async for ev in sse_json(
            f"{self.base_url}/messages",
            headers=headers,
            payload=payload,
            timing=self.timing,
            base_url=self.base_url,
            model_spec=self.name,
        ):
            kind = ev.get("type")
            if kind == "content_block_delta":
                delta = ev.get("delta")
                if not isinstance(delta, dict):
                    raise ProviderError("Anthropic sent an invalid content block delta")
                if delta.get("type") != "text_delta":
                    continue
                text = delta.get("text")
                if not isinstance(text, str):
                    raise ProviderError("Anthropic sent an invalid content block delta")
                if text:
                    saw_text = True
                    self.timing.mark_token()
                    yield text
            elif kind == "message_start":
                message = ev.get("message") or {}
                usage = message.get("usage") or {} if isinstance(message, dict) else {}
                if not isinstance(usage, dict):
                    raise ProviderError("Anthropic sent invalid usage data")
                if (input_tokens := usage.get("input_tokens")) is not None:
                    self.timing.input_tokens = input_tokens
                if (output_tokens := usage.get("output_tokens")) is not None:
                    self.timing.output_tokens = output_tokens
            elif kind == "message_delta":
                usage = ev.get("usage") or {}
                if not isinstance(usage, dict):
                    raise ProviderError("Anthropic sent invalid usage data")
                if (input_tokens := usage.get("input_tokens")) is not None:
                    self.timing.input_tokens = input_tokens
                if (output_tokens := usage.get("output_tokens")) is not None:
                    self.timing.output_tokens = output_tokens
                delta = ev.get("delta")
                if delta is not None and not isinstance(delta, dict):
                    raise ProviderError("Anthropic sent an invalid message delta")
                reason = delta.get("stop_reason") if delta else None
                if isinstance(reason, str) and reason in _STOP_REASONS:
                    note = f"Anthropic stop_reason={reason}"
                if reason == "max_tokens":
                    self.timing.truncated = True
                    if not saw_text:
                        raise ProviderError("Anthropic response cut off at the token limit (max_tokens)")
            elif kind == "error":
                error = ev.get("error")
                detail = error.get("type") if isinstance(error, dict) else None
                name = detail or "unknown"
                raise ProviderError(f"Anthropic error: {name}", code=name, in_stream=True)
            elif kind == "message_stop":
                self.empty_reply_note = note
                self.timing.mark_done()
                return
        raise ProviderError("Anthropic stream ended before message_stop")


def create(model: str, config) -> AnthropicProvider:
    return AnthropicProvider(model, config.api_key("anthropic"), config.base_url("anthropic"))
