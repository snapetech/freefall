import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import freefall.mcp as mcp


def connection(monkeypatch, platform, reader, writer):
    monkeypatch.setattr(mcp, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(mcp, "socket_path", lambda _: "unused-control-endpoint")
    if platform == "win32":
        monkeypatch.setattr(mcp.Bridge, "_open_windows", AsyncMock(return_value=(reader, writer, "run-token")))
    else:
        monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer)), raising=False)


@pytest.mark.parametrize("platform", ["darwin", "win32"])
@pytest.mark.parametrize("operation", ["observe", "tasks", "task_status"])
@pytest.mark.parametrize("stalled", ["send", "reply"])
def test_control_queries_time_out_without_local_fallback(monkeypatch, platform, operation, stalled):
    async def never():
        await asyncio.Event().wait()

    async def run():
        reader = SimpleNamespace(readline=AsyncMock(side_effect=never))
        writer = Mock(drain=AsyncMock(side_effect=never if stalled == "send" else None))
        connection(monkeypatch, platform, reader, writer)
        monkeypatch.setattr(mcp, "CONTROL_QUERY_TIMEOUT_S", 0.01, raising=False)
        local_session = Mock()
        monkeypatch.setattr(mcp, "Session", local_session)
        bridge = mcp.Bridge()

        with pytest.raises(ValueError, match="Brain control query timed out"):
            async with asyncio.timeout(1):
                await bridge.call(operation)

        writer.close.assert_called_once()
        local_session.assert_not_called()
        assert bridge.local is None
        assert writer.write.call_count == 1
        if platform == "win32":
            assert json.loads(writer.write.call_args.args[0])["token"] == "run-token"

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_control_query_returns_normal_reply(monkeypatch, platform):
    async def run():
        reader = SimpleNamespace(readline=AsyncMock(return_value=b'{"value": []}\n'))
        writer = Mock(drain=AsyncMock())
        connection(monkeypatch, platform, reader, writer)
        bridge = mcp.Bridge()

        assert await bridge.call("tasks") == []
        writer.close.assert_called_once()
        assert json.loads(writer.write.call_args.args[0])["op"] == "tasks"

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["act", "run_task", "set_mode", "stop", "decide"])
def test_non_query_operations_keep_their_existing_wait(monkeypatch, operation):
    async def delayed_reply():
        await asyncio.sleep(0.02)
        return b'{"value": "finished"}\n'

    async def run():
        reader = SimpleNamespace(readline=AsyncMock(side_effect=delayed_reply))
        writer = Mock(drain=AsyncMock())
        connection(monkeypatch, "darwin", reader, writer)
        monkeypatch.setattr(mcp, "CONTROL_QUERY_TIMEOUT_S", 0.001, raising=False)
        bridge = mcp.Bridge()

        assert await bridge.call(operation) == "finished"
        writer.close.assert_called_once()

    asyncio.run(run())


def test_control_query_preserves_external_cancellation(monkeypatch):
    async def run():
        waiting = asyncio.Event()

        async def pending_reply():
            waiting.set()
            await asyncio.Event().wait()

        reader = SimpleNamespace(readline=AsyncMock(side_effect=pending_reply))
        writer = Mock(drain=AsyncMock())
        connection(monkeypatch, "darwin", reader, writer)
        bridge = mcp.Bridge()
        task = asyncio.create_task(bridge.call("tasks"))
        async with asyncio.timeout(1):
            await waiting.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        writer.close.assert_called_once()
        assert bridge.local is None

    asyncio.run(run())
