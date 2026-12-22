"""OpenAI-compatible Chat Completions streaming: Ollama, LM Studio, vLLM, any
server that speaks /v1/chat/completions. OpenRouter subclasses this."""

from __future__ import annotations

from contextlib import aclosing
from typing import AsyncIterator, Sequence
from urllib.parse import urlsplit

from ..commands import model_space
from ..config import _is_loopback
from ..redact import redact_provider_text
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec
from .thought_room import THOUGHT_ROOM, has_thought, with_thought_room

OLLAMA_PORT = 11434
# Thinking off on Ollama. /v1/chat/completions reads `reasoning_effort`
# ("none" turns thinking off; GPT-OSS maps it to "low"); the native /api/chat
# reads `think`. Ollama ignores fields it does not know, so both are sent and
# whichever this Ollama version reads takes effect.
OLLAMA_THINK_OFF = {"reasoning_effort": "none", "think": False}


def sends_temperature(model: str) -> bool:
    """Newer Claude models reject `temperature` with HTTP 400, also behind an
    OpenAI-compatible gateway (GPUStack, OpenRouter's anthropic/claude-*)."""
    return not model.rsplit("/", 1)[-1].lower().startswith("claude")


def build_payload(model: str, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
    out: list[dict] = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        if not out or out[-1]["role"] != "user":
            out.append({"role": "user", "content": ""})
        text = out[-1]["content"]
        parts: list[dict] = [{"type": "image_url", "image_url": {"url": f.data_url()}} for f in images]
        if text:
            parts.append({"type": "text", "text": text})
        out[-1]["content"] = parts
    payload = {
        "model": model,
        "messages": out,
        "stream": True,
        "max_tokens": max_tokens,
        "stream_options": {"include_usage": True},
    }
    if sends_temperature(model):
        payload["temperature"] = 0.2
    return payload


class OpenAICompatibleProvider:
    supports_images = True
    supports_audio_in = False
    vendor = "openai-compatible"
    thought_room = THOUGHT_ROOM
    thought = False  # the last reply had some thinking in it

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        vendor: str | None = None,
        think_off: bool = False,
        reasoning_effort: str = "",
    ):
        if vendor:
            self.vendor = vendor
        # Ollama thinking models spend seconds thinking before the first
        # command line; off unless config keeps it on (is_ollama, create).
        self.think_off = think_off
        # Config reasoning_effort, only from create() below: the OpenRouter,
        # DeepSeek and Vercel subclasses build their own and never send it.
        self.reasoning_effort = reasoning_effort.strip()
        self.model = model
        self.name = f"{self.vendor}:{model}"
        self._key = api_key
        self.base_url = base_url
        self.timing = StreamTiming()
        self.coordinate_space = model_space(model)

    def headers(self) -> dict[str, str]:
        h = {"content-type": "application/json"}
        if self._key:
            h["authorization"] = f"Bearer {self._key}"
        return h

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        p = build_payload(self.model, messages, images, max_tokens)
        if self.think_off:
            p.update(OLLAMA_THINK_OFF)
        elif self.reasoning_effort:
            p["reasoning_effort"] = self.reasoning_effort
        return p

    @with_thought_room
    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self.base_url:
            raise ProviderError(f"no base URL for {self.vendor}")
        # A gateway can provide the complete route. Append the suffix to the
        # path only, preserving proxy prefixes and query parameters.
        base = urlsplit(self.base_url)
        path = base.path.rstrip("/")
        if not path.endswith("/chat/completions"):
            path += "/chat/completions"
        endpoint = base._replace(path=path).geturl()
        self.timing = StreamTiming(finished=False)
        events = sse_json(
            endpoint,
            headers=self.headers(),
            payload=self.payload(messages, images, max_tokens),
            timing=self.timing,
            base_url=self.base_url,
            model_spec=self.name,
        )
        async with aclosing(events):
            async for ev in events:
                if "error" in ev:
                    err = ev["error"]
                    msg = err.get("message", "") if isinstance(err, dict) else str(err)
                    raise ProviderError(
                        f"{self.vendor} error: {redact_provider_text(msg)[:200]}",
                        code=err.get("code") if isinstance(err, dict) else None,
                        in_stream=True,
                    )
                choices = ev.get("choices")
                if choices is None:
                    choices = []
                if not isinstance(choices, list) or not all(isinstance(c, dict) for c in choices):
                    raise ProviderError(f"{self.vendor} sent invalid stream choices")
                for choice in choices:
                    # The planner consumes one command stream. Never interleave alternatives.
                    if choice.get("index", 0) != 0:
                        continue
                    if "finish_reason" in choice:
                        self.timing.mark_stop(choice["finish_reason"])
                    delta = choice.get("delta")
                    if delta is None:
                        continue
                    if not isinstance(delta, dict):
                        raise ProviderError(f"{self.vendor} sent an invalid stream delta")
                    text = delta.get("content")
                    if text is not None and not isinstance(text, str):
                        raise ProviderError(f"{self.vendor} sent non-text stream content")
                    if text:
                        self.timing.mark_token()
                        yield text
                    if choice.get("finish_reason") == "length":
                        self.timing.truncated = True
                usage = ev.get("usage")
                if isinstance(usage, dict) and usage:
                    self.timing.input_tokens = usage.get("prompt_tokens")
                    self.timing.output_tokens = usage.get("completion_tokens")
                if has_thought(ev):
                    self.thought = True
                    if self.thought_room:
                        yield ""  # let the brain check for a stop while the model thinks
        self.timing.mark_done()


def is_ollama(vendor: str, base_url: str) -> bool:
    """The `ollama:` spec, or any compatible spec at Ollama's port on this Mac."""
    if vendor == "ollama":
        return True
    try:
        parts = urlsplit(base_url)
        return parts.port == OLLAMA_PORT and _is_loopback(parts.hostname)
    except ValueError:
        return False


def create(model: str, config, vendor: str = "openai-compatible") -> OpenAICompatibleProvider:
    if vendor in {"qwen", "doubao"}:
        key_vendor = "dashscope" if vendor == "qwen" else vendor
        if not config.api_key(key_vendor):
            raise ProviderError(f"no API key for {vendor}")
    else:
        key_vendor = vendor if vendor in config.key_envs else "openai-compatible"
    base_url = config.base_url(vendor)
    think_off = is_ollama(vendor, base_url) and not config.ollama_think(model)
    return OpenAICompatibleProvider(
        model,
        config.api_key(key_vendor),
        base_url,
        vendor=vendor,
        think_off=think_off,
        reasoning_effort=config.reasoning_effort,
    )
