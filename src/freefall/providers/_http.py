"""Small shared HTTP helpers for adapters (httpx only, no vendor SDKs)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, AsyncIterator
from urllib.request import getproxies

import httpx

from ..config import _is_loopback
from ..redact import redact_provider_text
from .base import ProviderError, StreamTiming

DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
USER_AGENT = "freefall/0.1"


@dataclass
class _Pool:
    http: httpx.AsyncClient
    route: int | None
    users: int = 0


def _proxy_fingerprint() -> int:
    # HTTPX snapshots these settings at construction, including OS proxies on
    # macOS. Keep a process-local change detector, never the proxy credentials.
    proxies = getproxies()
    return hash(tuple(proxies.get(k) for k in ("http", "https", "all", "no")))


_closing: set[asyncio.Task[None]] = set()


def _retire(http: httpx.AsyncClient) -> None:
    # Cleanup belongs to the pool, not to the last caller. A canceled request
    # or a close error must not mask a result or affect the next request.
    async def close() -> None:
        with suppress(Exception):
            await http.aclose()

    task = asyncio.create_task(close())
    _closing.add(task)
    task.add_done_callback(_closing.discard)


class _PooledClient:
    """Share a client until the proxy settings change. Let existing requests finish on the old client."""

    def __init__(self, base_url: str):
        self.trust_env = not _is_loopback(httpx.URL(base_url).host)
        self._pool: _Pool | None = None

    @asynccontextmanager
    async def _borrow(self) -> AsyncIterator[httpx.AsyncClient]:
        route = _proxy_fingerprint() if self.trust_env else None
        old = self._pool
        if old is None or old.route != route or old.http.is_closed:
            try:
                http = httpx.AsyncClient(
                    timeout=DEFAULT_TIMEOUT, headers={"user-agent": USER_AGENT}, trust_env=self.trust_env
                )
            except (ValueError, httpx.InvalidURL):
                raise ProviderError("Invalid HTTP client configuration") from None
            self._pool = pool = _Pool(http, route)
        else:
            pool = old
        pool.users += 1
        try:
            if old is not None and old is not pool and not old.users:
                _retire(old.http)
            yield pool.http
        finally:
            pool.users -= 1
            if pool is not self._pool and not pool.users:
                _retire(pool.http)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        async with self._borrow() as c:
            return await c.get(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        async with self._borrow() as c:
            return await c.post(url, **kwargs)

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs: Any) -> AsyncIterator[httpx.Response]:
        # Keep the lease through the last event, including cancellation.
        async with self._borrow() as c, c.stream(method, url, **kwargs) as response:
            yield response

    async def aclose(self) -> None:
        pool, self._pool = self._pool, None
        if pool and not pool.users:
            await pool.http.aclose()


_clients: dict[str, tuple[asyncio.AbstractEventLoop, _PooledClient]] = {}


def _origin(url: str) -> str:
    """Keep local and remote pools separate without caching paths or query strings."""
    target = httpx.URL(url)
    return f"{target.scheme}://{target.netloc.decode('ascii')}"


def client(base_url: str = "") -> _PooledClient:
    """Never hand a client from a finished event loop to a later asyncio.run()."""
    loop = asyncio.get_running_loop()
    entry = _clients.get(base_url)
    if entry is None or entry[0] is not loop:
        entry = _clients[base_url] = (loop, _PooledClient(base_url))
    return entry[1]


async def aclose_all() -> None:
    """Close this loop's pooled clients. Clients from another loop cannot be
    closed safely from here; they are dropped and reclaimed by the GC."""
    loop = asyncio.get_running_loop()
    for key in [k for k, (owner, _) in _clients.items() if owner is loop]:
        await _clients.pop(key)[1].aclose()
    closing = [task for task in _closing if task.get_loop() is loop]
    if closing:
        await asyncio.gather(*(asyncio.shield(task) for task in closing))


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


async def _sse_data(resp: httpx.Response) -> AsyncIterator[str | None]:
    """Mark event boundaries with None, including a missing final blank line."""
    first_line = True
    async for line in resp.aiter_lines():
        if first_line:
            line = line.removeprefix("\ufeff")
            first_line = False
        if not line:
            yield None
        elif line.startswith("data:"):
            data = line[5:].strip()
            if data == "[DONE]":
                break
            if data:
                yield data
    yield None


async def sse_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timing: StreamTiming | None = None,
    base_url: str = "",
) -> AsyncIterator[dict[str, Any]]:
    """POST `payload` and yield each SSE `data:` JSON object as it arrives."""
    c = client(base_url or _origin(url))
    async with c.stream("POST", url, headers=headers, json=payload) as resp:
        if timing:
            timing.mark_headers()
        if resp.status_code >= 400:
            body = await resp.aread()
            raise ProviderError(f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(body)}")
        pending: list[str] = []
        async for data in _sse_data(resp):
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
    resp = await c.post(url, headers=headers, json=payload, timeout=timeout or DEFAULT_TIMEOUT)
    if resp.status_code >= 400:
        raise ProviderError(f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(resp.content)}")
    return resp.json()
