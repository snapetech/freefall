"""Google Gemini Decisions API adapter (`gemini[:<model>]`, POST /v1beta/decisions).

Uses Gemini Decision 2 by default (`gemini-decision-2`) over httpx with no
vendor SDK, sending text, JSON state and inline JPEG frames as multimodal
input parts and evaluating predicate (`noul`), choice and score questions in
one forward pass.

A reply that is not a complete, well-formed answer set (an error status, no
JSON, empty, a missing question, a wrong type or an out-of-range value) raises
MalformedDecision so the safety gate fails closed and asks instead of treating
a bad reply as safe. A network failure or timeout propagates as a failed
decider, like any other backend. Errors never echo keys, reply bodies or URLs.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from time import perf_counter

import httpx

from ..providers._http import client
from ..types import Frame
from .base import Answer, MalformedDecision, Question
from .jev import systemone_answers, systemone_questions
from .structured import validate

MODEL = "gemini-decision-2"
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


def _build_input(text: str, state: dict | None, images: Sequence[Frame]) -> list[dict]:
    parts: list[dict] = []
    if text:
        # The Decisions API concatenates adjacent text blocks with no separator.
        parts.append({"type": "text", "text": f"{text}\n" if state is not None else text})
    if state is not None:
        parts.append({"type": "text", "text": json.dumps(state)})
    for frame in images:
        parts.append({"type": "image", "mime_type": frame.mime, "data": frame.b64()})
    if not parts:
        # The Decisions API rejects an empty input payload.
        parts.append({"type": "text", "text": "{}"})
    return parts


class GeminiDecisions:
    def __init__(
        self,
        model: str = MODEL,
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
    ):
        self.model = (model or MODEL).removeprefix("models/")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.name = f"gemini:{self.model}"

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: Sequence[Frame] = (),
        state: dict | None = None,
    ) -> list[Answer]:
        if not questions:
            return []
        validate(questions)
        key = self.api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not key:
            raise ValueError("no Gemini API key (set GEMINI_API_KEY)")
        start = perf_counter()
        body = {
            "model": self.model,
            "input": _build_input(text, state, images),
            "questions": systemone_questions(questions),
        }
        # Pooled per base URL so risk, step_done and replan reuse one warm TLS session.
        response = await client(self.base_url).post(
            f"{self.base_url}/decisions",
            json=body,
            headers={"x-goog-api-key": key, "content-type": "application/json"},
            timeout=httpx.Timeout(30.0, connect=10.0),
        )
        if response.status_code >= 400:
            raise MalformedDecision(f"Gemini Decisions answered HTTP {response.status_code}")
        try:
            return systemone_answers(questions, response.json(), self.name, start)
        except (ValueError, RecursionError):
            raise MalformedDecision("Gemini Decisions sent no usable answers") from None


def create(model: str, config) -> GeminiDecisions:
    return GeminiDecisions(
        model or MODEL,
        api_key=config.api_key("gemini"),
        base_url=config.base_url("gemini") or DEFAULT_BASE_URL,
    )
