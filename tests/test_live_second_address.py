"""Live connects on a PC whose IPv6 leads nowhere (some VPNs and routers): the
next address of the service is tried after a moment, as for typed requests.
Offline: a made-up name, a server on this computer, and a dead address that is
only waited for."""

import asyncio
import socket

import pytest

from freefall.live.gemini import GeminiLiveBackend
from freefall.live.interactions import GeminiInteractionsBackend
from freefall.live.openai import OpenAIRealtimeBackend
from freefall.providers.openai_realtime import OpenAIRealtime

HOST, DEAD = "models.example", "2001:db8::1"  # both kept for documentation
TLS_HELLO = 0x16


async def planner(url):
    async for _ in OpenAIRealtime(api_key="k", base_url=url).stream([]):
        pass


def live(backend):
    return lambda url: backend(api_key="k", base_url=url).connect("sys", [])


SITES = [planner, *map(live, (GeminiLiveBackend, GeminiInteractionsBackend, OpenAIRealtimeBackend))]


async def service(reader, writer, seen):
    """The service itself, or the proxy in front of it: what it is asked for."""
    first = await reader.readexactly(1)
    if first == b"C":  # CONNECT host:port, an HTTP proxy
        seen.append((first + await reader.readuntil(b"\r\n\r\n")).split(b" ")[1].decode())
        writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
        first = await reader.readexactly(1)
    elif first == b"\x05":  # SOCKS 5 without a password
        await reader.readexactly((await reader.readexactly(1))[0])
        writer.write(b"\x05\x00")
        await reader.readexactly(4)
        name = await reader.readexactly((await reader.readexactly(1))[0])
        seen.append(name.decode())
        await reader.readexactly(2)
        writer.write(b"\x05\x00\x00\x01" + bytes(6))
        first = await reader.readexactly(1)
    if first[0] == TLS_HELLO:
        seen.append("tls")
    writer.close()


@pytest.mark.parametrize("way", ["direct", "http", "socks5h"])
@pytest.mark.parametrize("site", SITES, ids=["planner", "gemini", "duplex", "openai"])
def test_the_next_address_is_tried_after_a_moment(site, way, monkeypatch):
    seen, tried = [], []

    async def run():
        loop = asyncio.get_running_loop()
        server = await asyncio.start_server(lambda r, w: service(r, w, seen), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        proxies = {} if way == "direct" else {"https": f"{way}://127.0.0.1:{port}"}
        monkeypatch.setattr("urllib.request.getproxies", lambda: proxies)
        monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: False)
        lookup, dial = loop.getaddrinfo, loop.sock_connect

        async def addresses(host, port, **kw):
            if host != HOST:
                return await lookup(host, port, **kw)
            kind = (socket.SOCK_STREAM, socket.IPPROTO_TCP, "")
            return [
                (socket.AF_INET6, *kind, (DEAD, port, 0, 0)),
                (socket.AF_INET, *kind, ("127.0.0.1", port)),
            ]

        async def connect(sock, address):
            tried.append(address[0])
            if address[0] == DEAD:
                await asyncio.sleep(21)  # then Windows gives up
            await dial(sock, address)

        monkeypatch.setattr(loop, "getaddrinfo", addresses)
        monkeypatch.setattr(loop, "sock_connect", connect)
        # Only the opening: the service hangs up after the first byte of TLS.
        opening = asyncio.create_task(site(f"https://{HOST}:{port}/v1"))
        await asyncio.wait([opening], timeout=4)
        opening.cancel()
        await asyncio.gather(opening, return_exceptions=True)
        server.close()

    asyncio.run(run())
    assert seen[-1:] == ["tls"], (seen, tried)
    if way == "direct":
        assert tried == [DEAD, "127.0.0.1"]
    else:
        assert seen[0].split(":")[0] == HOST and DEAD not in tried  # the proxy looks the name up
