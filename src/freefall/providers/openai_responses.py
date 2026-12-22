"""Stream text commands from the OpenAI Responses SSE endpoint."""

import base64
import json
from dataclasses import asdict

import httpx

from ..config import env_key
from ._http import _http_error_text, _safe_error_text, stated_wait
from .base import Frame, Message, ProviderError, StreamTiming

# OpenAI counts reasoning tokens against max_output_tokens. Leave room for a
# longer thought before Freefall's planned command lines are written.
THINKING_HEADROOM = 8192


def image_part(frame: Frame):
    data = base64.b64encode(frame.jpeg).decode("ascii")
    return {"type": "input_image", "image_url": "data:image/jpeg;base64," + data}


def inputs(messages, images):
    items = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        if not items or items[-1]["role"] != "user":
            items.append({"role": "user", "content": ""})
        text = items[-1]["content"]
        parts = [{"type": "input_text", "text": text}] if text else []
        items[-1]["content"] = parts + [image_part(f) for f in images]
    return items


class OpenAIResponses:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model="gpt-6-luna", *, api_key=None, base_url="https://api.openai.com/v1"):
        self.model = model
        self.name = f"openai:{model}"
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    async def stream(self, messages: list[Message], *, images=(), tools=(), max_tokens=800):
        self.timing = StreamTiming()
        body = {
            "model": self.model,
            "input": inputs(messages, images),
            "stream": True,
            "store": False,
            "max_output_tokens": max_tokens + THINKING_HEADROOM,
        }
        if tools:
            body["tools"] = [{"type": "function", **asdict(t)} for t in tools]
        key = self.api_key or env_key("OPENAI_API_KEY")
        if not key:
            raise ProviderError("no OpenAI API key (set OPENAI_API_KEY)")
        async with httpx.AsyncClient(timeout=60) as client:
            async with client.stream(
                "POST",
                f"{self.base_url}/responses",
                headers={"Authorization": f"Bearer {key}"},
                json=body,
            ) as response:
                self.timing.mark_headers()
                host = httpx.URL(self.base_url).host
                if not response.is_success:
                    # The body says why (invalid_api_key, model_not_found,
                    # rate_limit_exceeded); keys are scrubbed from it.
                    reason = await _http_error_text(response, limit=200)
                    try:
                        body = response.content
                    except RuntimeError:
                        body = b""
                    raise ProviderError(
                        f"HTTP {response.status_code} from {host}" + (f": {reason}" if reason else ""),
                        status=response.status_code,
                        retry_after=stated_wait(response, body),
                    )
                saw_event = False
                pending: str | None = None
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data:
                        # A `data:` line with no value is a keep-alive, not a
                        # broken reply: providers/_http.py skips it the same way.
                        continue
                    if data == "[DONE]":
                        self.timing.mark_done()
                        return
                    if pending is not None:
                        # The SSE spec joins an event's `data:` lines with
                        # newlines, so a server may wrap one JSON object over
                        # several lines.
                        data = f"{pending}\n{data}"
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError as exc:
                        # Only an incomplete final line can continue on the
                        # next `data:` line (providers/_http.py does the same);
                        # a reply that is broken mid-object fails fast.
                        if exc.pos == len(data):
                            pending = data
                            continue
                        raise ProviderError(f"{host} sent a reply that is not valid JSON") from None
                    pending = None
                    saw_event = True
                    kind = event.get("type") if isinstance(event, dict) else None
                    if kind == "response.output_text.delta":
                        self.timing.mark_token()
                        yield event["delta"]
                    elif kind == "response.completed":
                        self.timing.mark_done()
                        usage = event["response"].get("usage") or {}
                        self.timing.input_tokens = usage.get("input_tokens")
                        self.timing.output_tokens = usage.get("output_tokens")
                        return
                    elif kind in (
                        "error",
                        "response.failed",
                        "response.incomplete",
                        "response.refusal.done",
                    ):
                        raise ProviderError(
                            f"OpenAI Responses: {kind}" + _event_reason(event),
                            code=(_event_error(event) or event).get("code"),
                            in_stream=True,
                        )
                if not saw_event:
                    kind = response.headers.get("content-type", "").split(";")[0] or "no content type"
                    raise ProviderError(f"{host} sent no stream events (reply type {kind})")
                raise ProviderError("Responses stream ended prematurely")


def _event_error(event: dict) -> dict:
    err = event.get("error")
    if not isinstance(err, dict):
        response = event.get("response")
        err = response.get("error") or response.get("incomplete_details") if isinstance(response, dict) else None
    if not isinstance(err, dict) and event.get("type") == "error":
        # Responses puts these fields on the event itself. Never echo the whole event.
        message = event.get("message")
        code = event.get("code")
        if isinstance(message, str) and message.strip():
            err = {"message": message, "code": code}
        elif isinstance(code, str) and code.strip():
            err = {"message": code}
    return err if isinstance(err, dict) else {}


def _event_reason(event: dict) -> str:
    """Return a scrubbed reason for a failed stream, or an empty string."""
    err = _event_error(event)
    if not err:
        return ""
    text = _safe_error_text(json.dumps({"error": err}).encode(), limit=200)
    return f": {text}" if text else ""


def create(model, config):
    return OpenAIResponses(
        model,
        api_key=config.api_key("openai"),
        base_url=config.base_url("openai") or "https://api.openai.com/v1",
    )
