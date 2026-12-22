"""Provider cancellations share Live's bounded replay history with completed calls."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

from freefall.live.agent import LiveAgent
from freefall.live.base import LiveEvent
from freefall.live.fake import FakeLiveBackend


def test_cancelled_calls_keep_only_the_latest_64_answers() -> None:
    async def run() -> None:
        session = Mock()
        session.clock.now.return_value = 0.0
        backend = FakeLiveBackend()
        agent = LiveAgent(session, backend, None, None)

        for i in range(65):
            call = LiveEvent("tool_call", name="act", call_id=f"c{i}", args={"lines": ["click 1 1"]})
            await agent._on_event(call)
            await agent._on_event(LiveEvent("tool_cancel", args={"ids": [call.call_id]}))
            await asyncio.gather(*agent.tasks, return_exceptions=True)

        assert list(agent._answered) == [f"c{i}" for i in range(1, 65)]
        assert not backend.results
        await agent._on_event(call)
        assert backend.results == [("act", {"ok": False, "error": "cancelled"})]
        session.live_act.assert_not_called()

    asyncio.run(run())
