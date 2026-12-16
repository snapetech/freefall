"""A Decisions reply that arrives but cannot be used must fail closed.

`MalformedDecision` is the contract for a backend that answered with nothing
usable: the safety gate then asks. Parsed as a plain KeyError or ValueError,
a garbage 200 reply instead looked like a backend that could not be reached,
so the gate fell back to the offline keyword check and could allow the line.
"""

import asyncio
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest

from freefall.commands import parse_line
from freefall.decide.base import MalformedDecision, Question
from freefall.decide.openai_decisions import OpenAIDecisions
from freefall.safety.gate import SafetyGate
from brain_host import as_brain_host

QUESTION = Question("risk", "score", "Risk?", levels=3)
NEUTRAL = "click 500 300"
# The task says nothing risky, so the offline check alone allows NEUTRAL.
TASK = "Task: open the weather app"


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    # The gate below names macOS: the brain reads key names like a Mac on every runner.
    as_brain_host(monkeypatch, "macos")


BAD_REPLIES = {
    "not JSON": httpx.Response(200, text="<html>gateway</html>"),
    "no answers": httpx.Response(200, json={"results": []}),
    "answers not a list": httpx.Response(200, json={"answers": {"risk": {"type": "score", "score": 0}}}),
    "missing score": httpx.Response(200, json={"answers": [{"name": "risk", "type": "score"}]}),
    "score out of range": httpx.Response(200, json={"answers": [{"name": "risk", "type": "score", "score": 9}]}),
}


@contextmanager
def responding(reply: httpx.Response):
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: reply))
    with patch("freefall.decide.openai_decisions.client", return_value=client):
        yield


@pytest.mark.parametrize("reply", BAD_REPLIES.values(), ids=BAD_REPLIES.keys())
def test_a_bad_decisions_reply_is_malformed_not_a_failed_backend(reply):
    with responding(reply), pytest.raises(MalformedDecision):
        asyncio.run(OpenAIDecisions(api_key="test").decide([QUESTION], text="hi"))


@pytest.mark.parametrize("reply", BAD_REPLIES.values(), ids=BAD_REPLIES.keys())
def test_the_gate_asks_when_decisions_answers_garbage(reply):
    cmd = parse_line(NEUTRAL)
    assert asyncio.run(SafetyGate(platform="macos").check(cmd, None, TASK)).action == "allow"
    with responding(reply):
        verdict = asyncio.run(SafetyGate(OpenAIDecisions(api_key="test"), platform="macos").check(cmd, None, TASK))
    assert verdict.action == "confirm" and verdict.risk is None
