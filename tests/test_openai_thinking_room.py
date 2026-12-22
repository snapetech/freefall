"""With an OpenAI key, a model that thinks for a moment still gets to write.

OpenAI counts what the model thinks into max_output_tokens. A planner turn may
have 600 tokens, so a longer thought used them up before a line was written
and the task ended with "response.incomplete: max_output_tokens".
Offline: a made-up service that follows this rule.
"""

import asyncio
import json

import httpx
import pytest

from freefall.decide.fake import FakeDecider
from freefall.providers import get_provider
from freefall.providers.openai_responses import THINKING_HEADROOM
from test_brain import _clicks, _live
from test_providers import cfg_with, sse


def click_the_button(monkeypatch, thinks):
    """The model thinks `thinks` tokens on each turn, then writes a line of 20."""
    limits = []

    def service(request):
        limits.append(json.loads(request.content)["max_output_tokens"])
        used = {"input_tokens": 1100, "output_tokens": min(thinks + 20, limits[-1])}
        if thinks + 20 > limits[-1]:
            end = {"incomplete_details": {"reason": "max_output_tokens"}, "usage": used}
            return sse([{"type": "response.incomplete", "response": end}])
        line = "click 640 300\n" if len(limits) == 1 else 'done "ok"\n'
        return sse(
            [
                {"type": "response.output_text.delta", "delta": line},
                {"type": "response.completed", "response": {"usage": used}},
            ]
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(transport=httpx.MockTransport(service)))
    brain, _, backend, _ = _live("", FakeDecider({"risk": 0, "step_done": 0.9}), max_turns=4)
    brain.provider = get_provider("openai:gpt-6-luna", cfg_with(monkeypatch, OPENAI_API_KEY="k"))
    return asyncio.run(brain.run("click the button")), _clicks(backend), limits


@pytest.mark.parametrize("thinks", [50, 700, 5000])
def test_a_thought_leaves_room_for_the_line(monkeypatch, thinks):
    result, clicks, limits = click_the_button(monkeypatch, thinks)
    assert (result.status, clicks, len(limits)) == ("done", 1, 2), result.error


def test_the_turns_own_limit_is_still_there(monkeypatch):
    _, _, limits = click_the_button(monkeypatch, 0)
    assert set(limits) == {600 + THINKING_HEADROOM}
