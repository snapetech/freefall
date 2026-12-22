"""One Decisions request per shared observation."""

from time import perf_counter
from weakref import ReferenceType, ref

import httpx

from ..config import env_key
from ..providers._http import client
from ..providers.openai_responses import image_part
from ..types import Frame
from .base import MalformedDecision
from .structured import answers, levels, validate


def question(q):
    item = {"name": q.name, "type": q.kind, "instructions": q.instructions}
    if q.kind == "choice":
        item["choices"] = [{"value": option} for option in q.options]
    elif q.kind == "score":
        item["levels"] = [{"label": str(i), "description": label} for i, label in enumerate(levels(q))]
    return item


class _PendingImage:
    def __init__(self, frame: Frame):
        self.frame = frame
        self.jpeg = frame.jpeg
        self.part = image_part(frame)


class OpenAIDecisions:
    name = "openai:gpt-6-luna"

    def __init__(self, *, api_key=None, base_url="https://api.openai.com/v1"):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._pending: ReferenceType[_PendingImage] | None = None

    def _images(self, images):
        if not isinstance(images, (list, tuple)) or len(images) != 1:
            return [image_part(frame) for frame in images], None
        frame = images[0]
        if type(frame) is not Frame or type(frame.jpeg) is not bytes:
            return [image_part(frame)], None
        pending = self._pending
        active = pending() if pending else None
        if active is not None and active.frame is frame and active.jpeg is frame.jpeg:
            return [active.part.copy()], None
        image = _PendingImage(frame)
        return [image.part.copy()], image

    async def decide(self, questions, *, text="", images=(), state=None):
        if not questions:
            return []
        validate(questions)
        start = perf_counter()
        parts = [{"type": "input_text", "text": text}] if text else []
        if state is not None:
            parts.append({"type": "input_json", "data": state})
        images_in, owner = self._images(images)
        parts.extend(images_in)
        del images_in
        ticket = ref(owner) if owner is not None else None
        try:
            body = {
                "model": "gpt-6-luna",
                "input": [{"role": "user", "content": parts}],
                "questions": [question(q) for q in questions],
            }
            key = self.api_key or env_key("OPENAI_API_KEY")
            if not key:
                raise RuntimeError("no OpenAI API key (set OPENAI_API_KEY)")
            if ticket is not None:
                self._pending = ticket
            # Pooled per base URL: risk, step_done and replan questions reuse one
            # warm TLS connection instead of a fresh handshake per call.
            response = await client(self.base_url).post(
                f"{self.base_url}/decisions",
                json=body,
                headers={"Authorization": f"Bearer {key}"},
                timeout=httpx.Timeout(30.0, connect=10.0),
            )
        finally:
            if ticket is not None and self._pending is ticket:
                self._pending = None
            owner = None  # A failed request can leave its traceback alive.
        response.raise_for_status()
        try:
            rows = response.json()["answers"]
        except (KeyError, TypeError, ValueError, RecursionError):
            raise MalformedDecision("OpenAI Decisions server sent no usable answers") from None
        try:
            return answers(questions, rows, self.name, start)
        except (ValueError, RecursionError):
            raise MalformedDecision("OpenAI Decisions server sent no usable answers") from None


def create(model, config):
    if model and model != "gpt-6-luna":
        raise ValueError("Decisions requires gpt-6-luna")
    return OpenAIDecisions(
        api_key=config.api_key("openai"),
        base_url=config.base_url("openai") or "https://api.openai.com/v1",
    )
