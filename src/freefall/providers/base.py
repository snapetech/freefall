"""Provider contract shared by every model adapter.

A provider streams plain text. The brain parses complete command lines out of
that text while the model is still writing, so adapters must yield text
deltas as soon as they arrive and never buffer the whole reply.

Adapter conventions (all providers, including the OpenAI ones):

- Module exposes `create(model: str, config) -> Provider`. `config` is an
  `freefall.config.Config`; use `config.api_key(vendor)` and
  `config.base_url(vendor)` instead of reading env vars directly.
- Set `self.timing` (a `StreamTiming`) at the start of every `stream()` call so
  the brain can split transport time from inference time. Optional: the brain
  falls back to first-token time if it is missing.
- Use httpx directly. No vendor SDKs.
- Never log or raise with the API key in the message.
- An adapter that can see the same text twice (a retried turn, a reconnect
  that resends, a tool call delivered again) yields `Delta`s: text with its
  position in the reply and the attempt it belongs to. The brain then runs
  each line once (`brain/stream_guard.py`). Plain `str` deltas are taken as
  they come.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol, Sequence, runtime_checkable

from ..types import Frame, Message, ToolSpec

__all__ = [
    "Frame",
    "Message",
    "ToolSpec",
    "Provider",
    "StreamTiming",
    "ProviderError",
    "Delta",
]


class Delta(str):
    """A text delta that says where it belongs: `offset` is its position in
    the reply's text for this `attempt`. A provider that starts the reply over
    (a retried turn, a reconnect that resends) counts `attempt` up and starts
    again at offset 0. The text is the str itself."""

    offset: int
    attempt: int

    def __new__(cls, text: str, offset: int, attempt: int = 0) -> Delta:
        d = super().__new__(cls, text)
        d.offset = offset
        d.attempt = attempt
        return d


class ProviderError(RuntimeError):
    """Raised for HTTP or protocol errors. The message is scrubbed of
    configured keys and token shapes (`freefall.redact`) as a backstop;
    adapters should still never put a key in it."""

    def __init__(self, *args: object, status: int | None = None, retry_after: float | None = None) -> None:
        from ..redact import redact

        super().__init__(*(redact(a) if isinstance(a, str) else a for a in args))
        # The HTTP status of the reply that failed, and its Retry-After in
        # seconds, when there was one (blip_delay and next_step read them).
        self.status = status
        self.retry_after = retry_after


# A model blip: the server was busy or failed, or the connection did. Planning
# the same turn once more usually works (fix for "a single network error ends
# the task"). Anything else (a refused key, a bad request, a missing model) is
# not retried.
BLIP_STATUS = frozenset({429, 500, 502, 503, 504})
BLIP_WAIT_S = 1.0
BLIP_MAX_WAIT_S = 5.0
_HTTP_STATUS = re.compile(r"\bHTTP (\d{3})\b")


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After in seconds (the delta form; an HTTP date is ignored)."""
    try:
        s = float((value or "").strip())
    except ValueError:
        return None
    return s if s >= 0 and math.isfinite(s) else None


def _chain(exc: BaseException):
    seen: set[int] = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        yield e
        e = e.__cause__ or e.__context__


def _request_refusal(exc: BaseException) -> ProviderError | None:
    """Identify the current HTTP refusal, looking through adapter wrappers."""
    for e in _chain(exc):
        if isinstance(e, ProviderError):
            if e.status is not None:
                return e if e.status in (401, 403) else None
            if getattr(e, "code", None) is not None:
                break  # An in-stream error is not an HTTP refusal.
            # Older adapters supplied only this prefix. A quoted status in
            # a parser error does not describe the current request.
            if m := re.match(r"HTTP ([0-9]{3}) from \S+(?:: |$)", str(e)):
                return e if m[1] in ("401", "403") else None
        elif _network(e):
            break
    return None


def _status(e: BaseException) -> int | None:
    status = getattr(e, "status", None) if isinstance(e, ProviderError) else None
    if status is None and isinstance(e, ProviderError):
        m = _HTTP_STATUS.search(str(e))  # adapters that raise "HTTP 503 from host: ..."
        status = int(m.group(1)) if m else None
    return status


def _network(e: BaseException) -> bool:
    # Timeouts (connect, read, write, pool), a refused or failed connection,
    # and a stream the server dropped part way. Imported here: the safety
    # gate imports this module, and the parity fixture generators import the
    # gate with the standard library only.
    import httpx

    return isinstance(e, (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError))


def blip_delay(exc: BaseException) -> float | None:
    """Seconds to wait before planning the turn once more, or None when the
    failure is not a blip. Retry-After is honoured up to BLIP_MAX_WAIT_S."""
    refusal = _request_refusal(exc)
    for e in _chain(exc):
        if e is refusal:
            return None  # An earlier network failure does not undo a refusal.
        if _status(e) in BLIP_STATUS:
            wait = getattr(e, "retry_after", None)
            return min(BLIP_MAX_WAIT_S, wait) if wait is not None else BLIP_WAIT_S
        if _network(e):
            return BLIP_WAIT_S
    return None


def next_step(exc: BaseException) -> str | None:
    """What the user can do about a failed model call, in one sentence."""
    for e in _chain(exc):
        status = _status(e)
        if status in (401, 403):
            return "Re-enter the key in Settings > Models (or check the key variable for the command line)."
        if status == 429:
            return "Wait a minute or pick another model."
        if status in BLIP_STATUS:
            return "Try again in a minute or pick another model."
        if _refused_on_this_computer(e):
            return (
                "Start your local model server (for Ollama: open the Ollama app or run `ollama serve`), then try again."
            )
        if _network(e):
            return "Check your connection or proxy, then try again."
    return None


def _refused_on_this_computer(e: BaseException) -> bool:
    # Nothing listens at a loopback model server (Ollama, LM Studio, vLLM):
    # the network and any proxy are not the cause.
    import ipaddress

    import httpx

    if not isinstance(e, httpx.ConnectError):
        return False
    try:
        host = e.request.url.host
    except RuntimeError:  # raised without a request
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def unreadable_reply(exc: BaseException) -> bool:
    """The model server ended the stream because it could not parse the
    model's own reply (public #1060): Ollama runs its Qwen tool-call parser
    over every reply, even with no tools sent, and a line that looks like
    `<tool_call>` XML ends the stream with an error event such as "XML syntax
    error on line 3: unexpected EOF" ("qwen tool call parsing failed" in its
    log). The request itself was fine, so planning the turn once more can
    work. Any other provider error is not this."""
    if not isinstance(exc, ProviderError):
        return False
    if _request_refusal(exc) is not None:
        return False  # The request was refused, even if the message quotes a parser error.
    text = str(exc).lower()
    return "xml syntax error" in text or "tool call parsing failed" in text


# Stop reasons that mean a planner reply ended normally. A token limit or
# other stop reason leaves the last streamed line untrusted.
FINISHED_REASONS = frozenset({"stop", "tool_calls", "function_call", "STOP"})
# These failures are technical: asking the model to resend an unfinished line
# is reasonable. Other non-finish reasons can be content or policy stops.
FAILED_REASONS = frozenset({"insufficient_system_resource", "error"})


@dataclass
class StreamTiming:
    """Marks for one streamed request, on SessionClock's clock (time.perf_counter seconds)."""

    request_start: float = field(default_factory=time.perf_counter)
    headers_at: float | None = None  # response headers received (transport done)
    first_token_at: float | None = None  # first non-empty text delta
    done_at: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    # The reply stopped at the output token limit (max_tokens): its last
    # line may be cut in the middle, so the loop does not run it.
    truncated: bool = False
    # None: this provider does not track completion. False: the stream ended
    # without a normal stop reason. True: the service finished the reply.
    finished: bool | None = None
    stop_reason: str | None = None
    terminated: bool = False  # OpenAI [DONE], which may stand in for finish_reason.
    saw_finish_reason: bool = False

    def mark_stop(self, reason: object) -> None:
        self.saw_finish_reason = True
        if isinstance(reason, str) and reason:
            self.stop_reason = reason
        self.finished = isinstance(reason, str) and reason in FINISHED_REASONS

    def mark_terminated(self) -> None:
        self.terminated = True
        if not self.saw_finish_reason:
            self.finished = True

    @property
    def may_resend(self) -> bool:
        """Whether the model may be asked to write its unfinished line again."""
        return not self.saw_finish_reason or self.stop_reason in FAILED_REASONS

    def mark_headers(self) -> None:
        if self.headers_at is None:
            self.headers_at = time.perf_counter()

    def mark_token(self) -> None:
        if self.first_token_at is None:
            self.first_token_at = time.perf_counter()

    def mark_done(self) -> None:
        self.done_at = time.perf_counter()


@runtime_checkable
class Provider(Protocol):
    name: str  # "openai:gpt-6.1-terra"
    supports_images: bool
    supports_audio_in: bool

    def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        """Yield text deltas. Implemented as `async def ... yield`."""
        ...
