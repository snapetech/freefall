"""Google Gemini Decisions API adapter (`--decider gemini[:<model>]`).

Tests stay offline (httpx.MockTransport only):
- request wire format (POST /v1beta/decisions, x-goog-api-key, multimodal input,
  noul/choice/score questions);
- Answer and SafetyGate Verdict parity with JevDecider;
- fail-closed MalformedDecision on HTTP errors or malformed/incomplete replies;
- unreachable network errors propagate as a failed decider;
- missing key fails before making any network call;
- keys, reply bodies and custom base URLs never leak into errors or logs.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest
from brain_host import as_brain_host

from freefall.audio.voice import VoicePipeline
from freefall.cli import _key_vendor
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide import get_decider
from freefall.decide.base import Answer, MalformedDecision, Question
from freefall.decide.gemini_decision import DEFAULT_BASE_URL, MODEL, GeminiDecisions
from freefall.decide.gemini_decisions import GeminiDecider
from freefall.decide.jev import JevDecider
from freefall.safety.gate import SafetyGate, Verdict
from freefall.types import Frame


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    as_brain_host(monkeypatch, "macos")


SECRET = "fake-" + "gemini" * 4  # built at runtime so leak scanners never flag it
FRAME = Frame(b"abc", 2, 1, 0)
QUESTIONS = [
    Question("done", "predicate", "Open?"),
    Question("target", "choice", "Which?", ["a", "b"]),
    Question("risk", "score", "Risk?", levels=3),
]
GOOD = {
    "answers": {
        "done": {"type": "noul", "noul": 0.9, "probabilities": {"yes": 0.9, "no": 0.1}},
        "target": {"type": "choice", "choice": "b", "probabilities": {"a": 0.2, "b": 0.8}, "confidence": 0.85},
        "risk": {"type": "score", "score": 0.4, "confidence": 0.7},
    }
}


@contextmanager
def server(reply, seen=None):
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return reply(request) if callable(reply) else reply

    c = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    with (
        patch("httpx.AsyncClient", return_value=c),
        patch("freefall.decide.gemini_decision.client", return_value=c),
    ):
        yield


def ok(body) -> httpx.Response:
    return httpx.Response(200, json=body)


# ------------------------------------------------ request wire format & parity
def test_multimodal_request_and_answers_match_jev():
    seen: list[httpx.Request] = []
    with server(ok(GOOD), seen):
        gem = asyncio.run(
            GeminiDecisions(api_key="test-key").decide(QUESTIONS, text="hi", state={"app": "Safari"}, images=[FRAME])
        )
    with server(ok(GOOD)):
        jev = asyncio.run(JevDecider(api_key="test-key").decide(QUESTIONS, text="hi"))

    (request,) = seen
    assert str(request.url) == f"{DEFAULT_BASE_URL}/decisions"
    assert request.headers["x-goog-api-key"] == "test-key"
    assert "authorization" not in request.headers

    body = json.loads(request.content)
    assert body["model"] == MODEL
    assert body["input"] == [
        {"type": "text", "text": "hi\n"},
        {"type": "text", "text": '{"app": "Safari"}'},
        {"type": "image", "mime_type": "image/jpeg", "data": "YWJj"},
    ]
    assert body["questions"]["done"] == {"type": "noul", "instructions": "Open?"}
    assert body["questions"]["target"]["criteria"] == {"a": "a", "b": "b"}
    assert len(body["questions"]["risk"]["criteria"]) == 3

    assert all(type(a) is Answer for a in gem)

    def shape(rows):
        return [{k: v for k, v in vars(a).items() if k not in ("backend", "latency_ms")} for a in rows]

    assert shape(gem) == shape(jev)
    assert {a.backend for a in gem} == {f"gemini:{MODEL}"}


def test_empty_input_sends_non_empty_text_part():
    seen: list[httpx.Request] = []
    with server(ok({"answers": {"done": {"type": "noul", "noul": 0.25}}}), seen):
        (ans,) = asyncio.run(GeminiDecisions(api_key="test-key").decide([QUESTIONS[0]]))
    assert ans.probability == 0.25
    assert json.loads(seen[0].content)["input"] == [{"type": "text", "text": "{}"}]


def test_empty_and_invalid_questions_never_call_network():
    seen: list[httpx.Request] = []
    d = GeminiDecisions(api_key="test-key")
    with server(ok(GOOD), seen):
        assert asyncio.run(d.decide([])) == []
        for bad in (QUESTIONS * 2, [Question("x", "score", "?", levels=11)]):
            with pytest.raises(ValueError):
                asyncio.run(d.decide(bad))
    assert seen == []


def test_missing_key_raises_before_network(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    seen: list[httpx.Request] = []
    with server(ok(GOOD), seen), pytest.raises(ValueError, match="GEMINI_API_KEY"):
        asyncio.run(GeminiDecisions().decide([QUESTIONS[0]], text="hi"))
    assert seen == []


def test_google_api_key_fallback(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "google-fallback-key")
    seen: list[httpx.Request] = []
    with server(ok({"answers": {"done": {"type": "noul", "noul": 0.6}}}), seen):
        (ans,) = asyncio.run(GeminiDecisions().decide([QUESTIONS[0]], text="hi"))
    assert ans.probability == 0.6
    assert seen[0].headers["x-goog-api-key"] == "google-fallback-key"


def test_registry_specs_and_key_vendor_aliases(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    d_default = get_decider("gemini", Config())
    assert isinstance(d_default, GeminiDecider)
    assert (d_default.model, d_default.name, d_default.base_url) == (
        MODEL,
        f"gemini-decision:{MODEL}",
        DEFAULT_BASE_URL,
    )

    d_v1 = get_decider("gemini:gemini-decision-1", Config())
    assert (d_v1.model, d_v1.name) == ("gemini-decision-1", "gemini-decision:gemini-decision-1")

    d_alias = get_decider("gemini-decision", Config())
    assert d_alias.model == MODEL

    d_prefixed = get_decider("gemini-decisions:models/gemini-decision-2", Config())
    assert d_prefixed.model == MODEL

    for spec in ("gemini", "gemini:gemini-decision-2", "gemini-decision", "gemini-decisions"):
        assert _key_vendor(spec) == "gemini"


def test_gate_verdict_matches_jev():
    reply = ok({"answers": {"risk": {"type": "score", "score": 4}}})

    def verdict(decider):
        with server(reply):
            return asyncio.run(
                SafetyGate(decider, platform="macos").check(
                    parse_line("click 500 300"), None, "Task: open the weather app"
                )
            )

    gem, jev = verdict(GeminiDecisions(api_key="test")), verdict(JevDecider(api_key="test"))
    assert type(gem) is type(jev) is Verdict
    assert (
        (gem.action, gem.risk, gem.reason) == (jev.action, jev.risk, jev.reason) == ("confirm", 1.0, "risk 1.00 >= 0.6")
    )
    assert gem.backend == f"gemini:{MODEL}"


# ------------------------------------------------ fail closed on bad output
MALFORMED = {
    "HTTP 500": httpx.Response(500, text="internal error"),
    "HTTP 400 JSON": httpx.Response(400, json={"error": "bad request"}),
    "HTTP 402": httpx.Response(402, json={"error": "payment_required"}),
    "empty body": httpx.Response(200, content=b""),
    "not JSON": httpx.Response(200, text="<html>gateway</html>"),
    "JSON list": ok([]),
    "JSON null": ok(None),
    "no answers": ok({}),
    "empty answers": ok({"answers": {}}),
    "answers as a list": ok({"answers": [{"name": "risk", "type": "score", "score": 0}]}),
    "row not an object": ok({"answers": {"risk": "low"}}),
    "no score": ok({"answers": {"risk": {"type": "score"}}}),
    "score out of range": ok({"answers": {"risk": {"type": "score", "score": 9}}}),
    "negative score": ok({"answers": {"risk": {"type": "score", "score": -1}}}),
    "score as text": ok({"answers": {"risk": {"type": "score", "score": "0"}}}),
    "score as boolean": ok({"answers": {"risk": {"type": "score", "score": False}}}),
    "NaN score": httpx.Response(200, content=b'{"answers": {"risk": {"type": "score", "score": NaN}}}'),
    "wrong type": ok({"answers": {"risk": {"type": "noul", "noul": 0.0}}}),
    "noul without a value": ok({"answers": {"risk": {"type": "noul"}}}),
    "another question": ok({"answers": {"other": {"type": "score", "score": 0}}}),
    "an extra answer": ok({"answers": {"risk": {"type": "score", "score": 0}, "other": {"type": "score", "score": 0}}}),
}


@pytest.mark.parametrize("reply", MALFORMED.values(), ids=MALFORMED.keys())
def test_bad_output_raises_malformed_decision(reply):
    with server(reply), pytest.raises(MalformedDecision):
        asyncio.run(GeminiDecisions(api_key="test").decide([QUESTIONS[2]], text="hi"))


@pytest.mark.parametrize("reply", MALFORMED.values(), ids=MALFORMED.keys())
def test_gate_asks_on_bad_output(reply):
    cmd, task = parse_line("click 500 300"), "Task: open the weather app"
    assert asyncio.run(SafetyGate(platform="macos").check(cmd, None, task)).action == "allow"
    with server(reply):
        v = asyncio.run(SafetyGate(GeminiDecisions(api_key="test"), platform="macos").check(cmd, None, task))
    assert v.action == "confirm" and v.risk is None
    assert v.backend.startswith(f"gemini:{MODEL} (malformed reply)")


@pytest.mark.parametrize("reply", list(MALFORMED.values())[:8], ids=list(MALFORMED)[:8])
def test_speech_check_skips_utterance_on_bad_output(reply):
    loop = VoicePipeline(stt=None, decider=GeminiDecisions(api_key="test"))
    with server(reply):
        probability, _ = asyncio.run(loop._addressed("open safari"))
    assert probability is None


def test_unreachable_server_propagates_as_failed_decider():
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    with server(refuse):
        v = asyncio.run(
            SafetyGate(GeminiDecisions(api_key="test"), platform="macos").check(
                parse_line("click 500 300"), None, "Task: send the payment"
            )
        )
    assert v.action == "confirm" and v.backend == "local (decider failed: ConnectError)"


# ------------------------------------------------ secret & URL redaction
def test_key_url_and_reply_body_never_leak(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    echo = httpx.Response(500, json={"error": {"message": f"bad key {SECRET}"}})
    decider = GeminiDecisions(api_key=SECRET, base_url="https://custom.gemini.example:9443/v1beta")
    with server(echo), pytest.raises(MalformedDecision) as err:
        asyncio.run(decider.decide([QUESTIONS[2]], text="hi"))
    with server(echo):
        v = asyncio.run(SafetyGate(decider, platform="macos").check(parse_line("click 500 300"), None, "Task: x"))
    for text in (str(err.value), v.reason, v.backend, caplog.text, *capsys.readouterr()):
        assert SECRET not in text and "bad key" not in text
    for text in (str(err.value), v.reason, v.backend):
        assert "custom.gemini.example" not in text and "9443" not in text
