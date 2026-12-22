"""A Guide reply blocked by a capture hold did not reach the user."""

import asyncio
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER, Session
from freefall.types import Frame

HELD = "frame held: Accessibility is off, so password fields cannot be hidden"


@pytest.mark.parametrize("edge", ["stream", "resumed", "label", "spoken"])
def test_guide_reply_on_an_invalidated_frame_does_not_complete(monkeypatch, edge):
    async def run():
        s = Session(Config(provider="fake", decider="fake", log_sessions=False), ws=AsyncMock())
        try:
            await s.create(
                dict(mode="guide", modes=["guide"], target_app="Fixture", capture="app", capabilities=["draw"])
            )
            s.ring.push(Frame(b"synthetic", 64, 48, 0))
            s.request = AsyncMock(return_value={"ok": True})
            s.emit = AsyncMock()
            model = FakeProvider()

            async def stream(*args, **kwargs):
                if edge != "label":
                    s.note_frames_held(HELD)
                    if edge == "resumed":
                        s.note_frames_held(None)
                        data = BytesIO()
                        Image.new("RGB", (64, 48), "green").save(data, "JPEG")
                        s.media(HEADER.pack(1, 0.5, 2) + data.getvalue())
                yield 'say "A heading"\n' if edge == "spoken" else 'answer "A heading"\n'

            async def label(value):
                if edge == "label" and value == "Working":
                    s.note_frames_held(HELD)

            s.label = label
            model.stream = stream
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: model)
            task = await s.start("Read the heading", user=True)
            await s.job
            status = await s.call("task_status", id=task["task_id"])
            assert status["outcome"] == status["state"] == "stopped"
            assert await s.call("tasks") == [status]
            s.request.assert_not_awaited()
            assert not any(call.args[0] == "say" for call in s.emit.await_args_list)
        finally:
            await s.close()

    asyncio.run(run())
