"""A control request whose caller goes away: `act` stops, the rest is unchanged.

Real control connection, Hub and Session; the app is a fake that acknowledges
each line. No screen capture and no OS input.
"""

import asyncio
import json
from contextlib import asynccontextmanager

from mcp.shared.memory import create_connected_server_and_client_session
import mcp.types as types
import pytest

from test_server import ack, client
from freefall import mcp as freefall_mcp
from freefall.server import Hub

LINES = [f"press {key}" for key in "abcdef"]


@asynccontextmanager
async def control():
    """(session, lines the app was told to run, control port)."""
    async with client("background", confirmations=False) as (ws, session):
        hub = Hub(session.cfg)
        hub.sessions.add(session)
        ran = []

        async def app():
            while True:
                event = json.loads(await ws.recv())
                if event["type"] == "computer.commands":
                    for c in event["data"]["cmds"]:
                        ran.append(c["line"])
                        await asyncio.sleep(0.05)
                        await ack(ws, c)

        app_task = asyncio.create_task(app())
        server = await asyncio.start_server(hub.control, "127.0.0.1", 0)
        try:
            yield session, ran, server.sockets[0].getsockname()[1]
        finally:
            app_task.cancel()
            server.close()


async def request(port, **req):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(json.dumps(req).encode() + b"\n")
    await writer.drain()
    return reader, writer


async def reached(ran, count):
    async with asyncio.timeout(3):
        while len(ran) < count:
            await asyncio.sleep(0.005)


def test_cancelling_an_mcp_act_stops_the_remaining_lines(monkeypatch):
    async def run():
        async with control() as (session, ran, port):

            async def connect(_path):
                return *await asyncio.open_connection("127.0.0.1", port), None

            # The same Bridge on every OS: its Windows branch takes any connection.
            monkeypatch.setattr(freefall_mcp.Bridge, "_open_windows", staticmethod(connect))
            monkeypatch.setattr(freefall_mcp, "socket_path", lambda _: "unused")
            monkeypatch.setattr(freefall_mcp.sys, "platform", "win32")
            server = freefall_mcp.build(freefall_mcp.Bridge())
            async with create_connected_server_and_client_session(server) as host:
                request_id = host._request_id
                call = asyncio.create_task(host.call_tool("freefall_act", {"lines": LINES}))
                await reached(ran, 2)
                cancel = types.CancelledNotification(
                    method="notifications/cancelled",
                    params=types.CancelledNotificationParams(requestId=request_id),
                )
                await host.send_notification(types.ClientNotification(cancel))
                with pytest.raises(Exception, match="cancelled"):
                    await call
                await asyncio.sleep(0.5)  # long enough for every line to have run
            assert len(ran) <= 3  # one more may have been on its way
            assert session.job.done() and session.status == "Listening"

    asyncio.run(run())


def test_a_new_act_runs_after_a_cancelled_one():
    async def run():
        async with control() as (session, ran, port):
            _reader, writer = await request(port, op="act", lines=LINES)
            await reached(ran, 1)
            writer.close()
            async with asyncio.timeout(3):
                while session.job is None or not session.job.done():
                    await asyncio.sleep(0.01)
            ran.clear()
            reader, writer = await request(port, op="act", lines=["press z"])
            assert json.loads(await reader.readline()) == {"value": ["press z (ok)"]}
            assert ran == ["press z"]
            writer.close()

    asyncio.run(run())


def test_an_act_whose_caller_waits_runs_every_line():
    async def run():
        async with control() as (_session, ran, port):
            reader, writer = await request(port, op="act", lines=LINES)
            assert len(json.loads(await reader.readline())["value"]) == len(LINES)
            assert ran == LINES
            writer.close()

    asyncio.run(run())


def test_a_stop_finishes_when_its_caller_leaves():
    async def run():
        async with control() as (session, _ran, port):
            stopping, finished = asyncio.Event(), asyncio.Event()

            async def stop():
                stopping.set()
                await asyncio.sleep(0.1)
                finished.set()

            session.stop = stop
            _reader, writer = await request(port, op="stop")
            await stopping.wait()
            writer.close()
            async with asyncio.timeout(3):
                await finished.wait()
            del session.stop

    asyncio.run(run())
