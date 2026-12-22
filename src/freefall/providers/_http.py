"""Small shared HTTP helpers for adapters (httpx only, no vendor SDKs)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.request import getproxies

import httpx

from ..config import _is_loopback
from ..redact import redact_provider_text
from .base import ProviderError, StreamTiming, parse_retry_after

DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
# A model server on this computer (Ollama, LM Studio, vLLM...) may need well
# over a minute before its first token on a modest GPU or the CPU, most of it
# reading a large screenshot (public #1225). Nothing is billed and nothing
# leaves the machine, so it gets longer; the task's own time limit
# (max_seconds) still ends a run that takes too long.
LOCAL_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)


def timeout_for(url: str) -> httpx.Timeout:
    """LOCAL_TIMEOUT for a loopback server, DEFAULT_TIMEOUT for anything else."""
    try:
        host = httpx.URL(url).host
    except Exception:
        return DEFAULT_TIMEOUT
    return LOCAL_TIMEOUT if host and _is_loopback(host) else DEFAULT_TIMEOUT


USER_AGENT = "freefall/0.1"

# base URL -> (event loop, pooled client). An httpx.AsyncClient belongs to
# the loop that first used it (its pool holds loop-owned sockets and locks),
# so a client from a finished loop must never be handed to the next one: the
# CLI runs several asyncio.run() blocks in one process.
_clients: dict[str, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}
_client_proxy_settings: dict[str, tuple[tuple[str, str], ...] | None] = {}
_client_leases: dict[httpx.AsyncClient, "_LeasedClient"] = {}


class _LeasedClient:
    """Keep an old pool alive until its in-flight requests finish."""

    def __init__(self, raw: httpx.AsyncClient):
        self.raw = raw
        self.active = 0
        self.retired = False
        self.closed = asyncio.Event()

    @property
    def is_closed(self) -> bool:
        return self.raw.is_closed

    @property
    def trust_env(self) -> bool:
        return self.raw.trust_env

    @asynccontextmanager
    async def _lease(self):
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1
            if self.retired and self.active == 0:
                asyncio.create_task(self._close())

    async def request(self, *args, **kwargs):
        async with self._lease():
            return await self.raw.request(*args, **kwargs)

    async def get(self, *args, **kwargs):
        return await self.request("GET", *args, **kwargs)

    async def post(self, *args, **kwargs):
        return await self.request("POST", *args, **kwargs)

    async def put(self, *args, **kwargs):
        return await self.request("PUT", *args, **kwargs)

    async def patch(self, *args, **kwargs):
        return await self.request("PATCH", *args, **kwargs)

    async def delete(self, *args, **kwargs):
        return await self.request("DELETE", *args, **kwargs)

    async def head(self, *args, **kwargs):
        return await self.request("HEAD", *args, **kwargs)

    async def options(self, *args, **kwargs):
        return await self.request("OPTIONS", *args, **kwargs)

    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        async with self._lease():
            async with self.raw.stream(*args, **kwargs) as response:
                yield response

    async def retire(self, *, wait: bool = False) -> None:
        self.retired = True
        if self.active == 0:
            asyncio.create_task(self._close())
        if wait:
            await self.closed.wait()

    async def _close(self) -> None:
        if self.closed.is_set():
            return
        try:
            await self.raw.aclose()
        except Exception:
            # A retired connection must never make a new provider request fail.
            pass
        finally:
            self.closed.set()
            _client_leases.pop(self.raw, None)

    def __getattr__(self, name: str):
        return getattr(self.raw, name)


def _origin(url: str) -> str:
    """Keep local and remote pools separate without caching paths or query strings."""
    target = httpx.URL(url)
    return f"{target.scheme}://{target.netloc.decode('ascii')}"


def client(base_url: str = "") -> _LeasedClient:
    """One pooled client per base URL and event loop so TLS sessions are reused."""
    loop = asyncio.get_running_loop()
    entry = _clients.get(base_url)
    local = _is_loopback(httpx.URL(base_url).host)
    proxy_settings = None if local else tuple(sorted((str(k), str(v)) for k, v in getproxies().items()))
    current_settings = _client_proxy_settings.get(base_url)
    if (
        entry is not None
        and entry[0] is loop
        and not entry[1].is_closed
        and entry[1] in _client_leases
        and current_settings != proxy_settings
    ):
        old = _client_leases[entry[1]]
        if old is not None:
            asyncio.create_task(old.retire())
        entry = None
    if entry is None or entry[0] is not loop or entry[1].is_closed:
        # Match doctor: a local model should not require NO_PROXY to be reachable.
        try:
            raw = httpx.AsyncClient(
                timeout=timeout_for(base_url),
                headers={"user-agent": USER_AGENT},
                trust_env=not local,
            )
        except (TypeError, ValueError):
            raise ProviderError("Invalid HTTP client configuration") from None
        c = _client_leases.get(raw)
        if c is None:
            c = _LeasedClient(raw)
            _client_leases[raw] = c
        _clients[base_url] = (loop, raw)
        _client_proxy_settings[base_url] = proxy_settings
    else:
        raw = entry[1]
        c = _client_leases.get(raw)
        if c is None:
            c = _LeasedClient(raw)
            _client_leases[raw] = c
        _client_proxy_settings[base_url] = proxy_settings
    return c


async def aclose_all() -> None:
    """Close this loop's pooled clients. Clients from another loop cannot be
    closed safely from here; they are dropped and reclaimed by the GC."""
    loop = asyncio.get_running_loop()
    for key in [k for k, (owner, _) in _clients.items() if owner is loop]:
        _, raw = _clients.pop(key)
        _client_proxy_settings.pop(key, None)
        pooled = _client_leases.get(raw)
        if pooled is None:
            await raw.aclose()
        else:
            await pooled.retire(wait=True)


async def _http_error_text(resp: httpx.Response, limit: int = 400) -> str:
    """Keep a refusal even if the server disconnects while sending the explanation."""
    try:
        body = await resp.aread()
    except httpx.RequestError:
        if resp.status_code not in (401, 403):
            raise
        return "error details unavailable"
    return _safe_error_text(body, limit)


def _safe_error_text(body: bytes, limit: int = 400) -> str:
    """Error message only, with credentials scrubbed. Drops account ids and
    other echoed fields; keeps the error code when the body has one."""
    text = body.decode("utf-8", "replace")
    try:
        data = json.loads(text)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, list) and err and isinstance(err[0], dict):
            err = err[0].get("error", err[0])
        if isinstance(err, dict):
            text = str(err.get("message") or err.get("type") or err.get("status") or err)
            code = err.get("code") or err.get("status")
            if isinstance(code, (str, int)) and str(code) not in text:
                # After the message, not before: "invalid_api_key: Incorrect..."
                # reads to redact() as "api_key: <value>" and loses a word.
                text = f"{text} ({code})"
        else:
            text = str(err)
    except (ValueError, AttributeError):
        pass
    # Scrub before cutting, so a key is never left half-visible at the limit.
    return redact_provider_text(text)[:limit]


async def _sse_data(resp: httpx.Response, timing: StreamTiming | None = None) -> AsyncIterator[str | None]:
    """Mark event boundaries with None, including a missing final blank line."""
    saw_data = False
    first_line = True
    async for line in resp.aiter_lines():
        if first_line:
            line = line.removeprefix("\ufeff")
            first_line = False
        if not line:
            yield None
        elif line.startswith("data:"):
            data = line[5:].strip()
            if not data:
                continue
            saw_data = True
            if data == "[DONE]":
                if timing:
                    timing.mark_terminated()
                break
            yield data
    if not saw_data:
        kind = resp.headers.get("content-type", "").split(";")[0] or "no content type"
        raise ProviderError(f"{resp.url.host} sent no stream events (reply type {kind})")
    yield None


def model_not_found_hint(model_spec: str) -> str:
    """After a 404: which model Freefall asked for, and where that name is
    set (public #1276: a config model that was not the one used)."""
    vendor = model_spec.partition(":")[0]
    return (
        f' Freefall asked this server for the model "{model_spec}", from the `provider` setting.'
        " Pick a model the server has: in the app, Settings > Models; in ~/.config/freefall/config.toml,"
        f' provider = "{vendor}:<model name>".'
    )


async def sse_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timing: StreamTiming | None = None,
    base_url: str = "",
    model_spec: str = "",
) -> AsyncIterator[dict[str, Any]]:
    """POST `payload` and yield each SSE `data:` JSON object as it arrives.
    `model_spec` ("ollama:qwen2.5vl:7b") is named when the server answers 404."""
    c = client(base_url or _origin(url))
    async with c.stream("POST", url, headers=headers, json=payload) as resp:
        if timing:
            timing.mark_headers()
        if resp.status_code >= 400:
            reason = await _http_error_text(resp)
            text = f"HTTP {resp.status_code} from {httpx.URL(url).host}: {reason}"
            if resp.status_code == 404 and model_spec:
                text += model_not_found_hint(model_spec)
            raise ProviderError(
                text,
                status=resp.status_code,
                retry_after=parse_retry_after(resp.headers.get("retry-after")),
            )
        pending: list[str] = []
        async for data in _sse_data(resp, timing):
            if data is None:
                if not pending:
                    continue
                raw = "\n".join(pending)
                pending.clear()
            elif pending:
                pending.append(data)
                continue
            else:
                # Some compatible servers omit separators between complete objects.
                raw = data
            try:
                event = json.loads(raw)
            except json.JSONDecodeError as exc:
                # Only an incomplete first line can continue after a newline.
                if data is not None and exc.pos == len(raw):
                    pending.append(data)
                continue
            if isinstance(event, dict):
                yield event


async def post_json(
    url: str, *, headers: dict[str, str], payload: dict[str, Any], base_url: str = "", timeout: float | None = None
) -> dict[str, Any]:
    c = client(base_url or _origin(url))
    resp = await c.post(url, headers=headers, json=payload, timeout=timeout or timeout_for(url))
    if resp.status_code >= 400:
        raise ProviderError(
            f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(resp.content)}",
            status=resp.status_code,
            retry_after=parse_retry_after(resp.headers.get("retry-after")),
        )
    return resp.json()
