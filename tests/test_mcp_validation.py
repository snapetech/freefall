"""Unit tests for MCP point instruction and HTTP listen address validation."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall import mcp


@pytest.mark.parametrize(
    "instruction",
    [
        "",
        "   ",
        "click OK\nkey Return",
        "click\rOK",
        "click\x00OK",
    ],
)
def test_freefall_point_rejects_multiline_or_non_printable(instruction):
    bridge = AsyncMock()
    server = mcp.build(bridge=bridge)
    tool = server._tool_manager.get_tool("freefall_point")

    with pytest.raises(ValueError, match="point instruction"):
        asyncio.run(tool.fn(instruction))
    bridge.call.assert_not_called()


@pytest.mark.parametrize(
    "bad_http",
    [
        "8766",
        "127.0.0.1:notaport",
        "127.0.0.1:0",
        "127.0.0.1:70000",
    ],
)
def test_run_rejects_invalid_http_listen_spec(bad_http):
    with pytest.raises(ValueError, match="MCP HTTP"):
        mcp.run(bad_http)
