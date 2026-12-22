"""A control table cannot make Guide execute an instant open."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.server.session import Session
from freefall.types import Frame


@pytest.mark.parametrize("spoken", [False, True])
def test_guide_refuses_private_open_without_waiting_for_controls(spoken):
    async def run():
        s = Session(Config(provider="fake", decider="fake", app_notes=False), ws=AsyncMock())
        s.emit = AsyncMock()
        try:
            await s.create(dict(mode="guide", modes=["guide"], capture="app", target_app="Fixture"))
            s.elements.receive(dict(table="t1", frame_seq=1, frame=[128, 96], elements=[]))
            s.ring.push(Frame(b"fixture", 128, 96, s.clock.now()), seq=2)
            store = s.elements
            store.wait_for = AsyncMock(return_value=store.latest)
            await s.receive(json.dumps(dict(type="input.text.append", data=dict(text="open Fixture", spoken=spoken))))
            async with asyncio.timeout(3):
                await s.job
            events = s.emit.await_args_list
            assert not any(e.args[0] in {"computer.commands", "confirm.request"} for e in events)
            errors = [e.kwargs for e in events if e.args[0] == "error"]
            assert len(errors) == 1 and errors[0]["code"] == "instant"
            assert "Guide mode never acts" in errors[0]["message"]
            assert s.stopped and not s.acted and s.elements is store
            store.wait_for.assert_not_awaited()
        finally:
            await s.close()

    asyncio.run(run())
