"""OpenRouter: one key, most models. Any model id OpenRouter lists works,
e.g. openrouter:google/gemini-3.1-flash-lite or openrouter:qwen/qwen2.5-vl-72b-instruct."""

from __future__ import annotations

from typing import AsyncIterator, Sequence

from .base import Frame, Message, ProviderError
from .openai_compatible import OpenAICompatibleProvider

NO_REASONING = {"enabled": False}
LOW_REASONING = {"effort": "low", "exclude": True}
REASONING_MANDATORY = "reasoning is mandatory"


class OpenRouterProvider(OpenAICompatibleProvider):
    vendor = "openrouter"

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError("no OpenRouter API key (set OPENROUTER_API_KEY)")
        h = super().headers()
        h["x-title"] = "Freefall"
        return h

    reasoning_required = False

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        p = super().payload(messages, images, max_tokens)
        # Keep latency low: no reasoning tokens unless the model requires them.
        p["reasoning"] = LOW_REASONING if self.reasoning_required else NO_REASONING
        p["usage"] = {"include": True}
        return p

    async def stream(self, messages: list[Message], **kwargs) -> AsyncIterator[str]:
        """Some models (e.g. gemini-4-neon) refuse reasoning off; remember that and retry once with low effort."""
        yielded = False
        try:
            async for text in super().stream(messages, **kwargs):
                yielded = True
                yield text
        except ProviderError as e:
            if yielded or self.reasoning_required or REASONING_MANDATORY not in str(e).lower():
                raise
            self.reasoning_required = True
            async for text in super().stream(messages, **kwargs):
                yield text


async def list_models(base_url: str = "https://openrouter.ai/api/v1") -> list[dict]:
    """Public model list (no key needed)."""
    from ._http import client

    resp = await client(base_url).get(f"{base_url}/models")
    resp.raise_for_status()
    return resp.json().get("data", [])


def create(model: str, config) -> OpenRouterProvider:
    return OpenRouterProvider(model, config.api_key("openrouter"), config.base_url("openrouter"))
