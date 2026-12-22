"""Only simultaneous decisions for one frame share its JPEG encoding."""

import asyncio
from dataclasses import replace

import httpx
import pytest

from freefall.decide import openai_decisions as decisions
from freefall.decide.base import risk
from freefall.types import Frame


@pytest.mark.parametrize("end", ["ok", "cancel", "error"])
def test_overlapping_questions_keep_independent_answers_and_release_the_image(monkeypatch, end):
    frame = Frame(b"fixture", 16, 16, 0)
    decider = decisions.OpenAIDecisions(api_key="test", base_url="https://fixture.invalid")
    started, finish = asyncio.Event(), asyncio.Event()
    encoded, sent = [], []
    original = decisions.image_part

    def encode(image):
        encoded.append(image)
        return original(image)

    async def respond(request):
        sent.append(request.content)
        score = len(sent)
        if score == 1:
            started.set()
            await finish.wait()
            if end == "error":
                raise httpx.ReadError("fixture")
        return httpx.Response(200, json={"answers": [{"name": "risk", "type": "score", "score": score}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
            monkeypatch.setattr(decisions, "client", lambda _: client)
            monkeypatch.setattr(decisions, "image_part", encode)
            first = asyncio.create_task(decider.decide([risk()], text="first", images=[frame]))
            async with asyncio.timeout(2):
                await started.wait()
            second = await decider.decide([risk()], text="second", images=[frame])
            assert second[0].score == 2
            assert len(encoded) == 1 and len(sent) == 2
            assert b"first" in sent[0] and b"second" in sent[1]
            if end == "cancel":
                first.cancel()
            finish.set()
            if end == "ok":
                assert (await first)[0].score == 1
            else:
                with pytest.raises(asyncio.CancelledError if end == "cancel" else httpx.ReadError):
                    await first
            # Even with the original task still referenced, a later call encodes again.
            await decider.decide([risk()], images=[frame])
            assert len(encoded) == 2 and len(sent) == 3

    asyncio.run(run())


@pytest.mark.parametrize("change", ["frame", "pixels"])
def test_new_frame_and_new_pixels_are_independent(monkeypatch, change):
    frame = Frame(b"fixture", 16, 16, 0)
    decider = decisions.OpenAIDecisions(api_key="test", base_url="https://fixture.invalid")
    started, finish = asyncio.Event(), asyncio.Event()
    encoded = []
    original = decisions.image_part

    def encode(image):
        encoded.append(image.jpeg)
        return original(image)

    async def respond(request):
        if not started.is_set():
            started.set()
            await finish.wait()
        return httpx.Response(200, json={"answers": [{"name": "risk", "type": "score", "score": 0}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
            monkeypatch.setattr(decisions, "client", lambda _: client)
            monkeypatch.setattr(decisions, "image_part", encode)
            first = asyncio.create_task(decider.decide([risk()], images=[frame]))
            async with asyncio.timeout(2):
                await started.wait()
            try:
                if change == "frame":
                    current = replace(frame)
                else:
                    frame.jpeg = b"next"
                    current = frame
                await decider.decide([risk()], images=[current])
            finally:
                finish.set()
                await first
        assert encoded == [b"fixture", current.jpeg]

    asyncio.run(run())
