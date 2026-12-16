import asyncio
import json

import httpx
import pytest

from freefall.providers import _http
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from scripts import bench_provider as bench


def test_all_profiles_are_offline_and_report_capabilities(monkeypatch):
    def denied(*a, **kw):
        pytest.fail("real network")

    # Windows asyncio creates its own socket pair over loopback. Guard the
    # outbound HTTP transport, not the socket calls needed by the event loop.
    requests = []
    handle = httpx.MockTransport.handle_async_request

    async def record(transport, request):
        requests.append(request.url.host)
        return await handle(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", denied)
    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", record)
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-live-credential")
    monkeypatch.setenv("FREEFALL_FAKE_SCRIPT_FILE", "must-not-be-read")
    client, pool = httpx.AsyncClient, _http._clients
    data = asyncio.run(bench.report(bench.PROFILES))
    assert httpx.AsyncClient is client and _http._clients is pool
    assert requests == ["127.0.0.1"] * sum(r["profile"] != "fake" for r in data["trials"])
    assert data["offline"] and "not-a-live-credential" not in json.dumps(data)
    assert {r["live_model"] for r in data["trials"]} == {"untested"}
    failures = [r for r in data["trials"] if r["verdict"] == "failed"]
    assert not failures
    assert data["summary"] == {"passed": 48, "failed": 0, "not_applicable": 2}
    assert {(r["profile"], r["scenario"]) for r in data["trials"] if r["verdict"] == "not_applicable"} == {
        ("fake", "timeout"),
        ("fake", "refused"),
    }
    assert {r["profile"] for r in data["trials"] if r.get("tool_schema_sent")} == {
        "vercel",
        "openai",
        "gemini-computer-use",
    }


@pytest.mark.parametrize("profile", list(bench.PROFILES))
def test_success_is_a_parsed_point_not_a_ping(profile):
    r = asyncio.run(bench.probe(profile, "fragmented"))
    assert r["parsed_clicks"] == [(32, 16)] and r["image_in_request"]
    assert r["usage"] == ([None, None] if profile == "fake" else [17, 5])
    assert r["verdict"] == "passed"


@pytest.mark.parametrize("scenario,error", [("timeout", "timeout"), ("refused", "provider_error"), ("empty", None)])
def test_negative_controls(scenario, error):
    row = asyncio.run(bench.probe("openai-compatible", scenario))
    assert row["error"] == error and not row["parsed_clicks"] and row["verdict"] == "passed"


def test_accepting_the_image_argument_but_dropping_the_file_fails(monkeypatch):
    orig = OpenAICompatibleProvider.payload

    def lose_image(self, messages, images, max_tokens):
        return orig(self, messages, [], max_tokens)

    monkeypatch.setattr(OpenAICompatibleProvider, "payload", lose_image)
    r = asyncio.run(bench.probe("openai-compatible", "single"))
    assert r["declared_images"] and not r["image_in_request"]
    assert r["parsed_clicks"] == [(32, 16)] and r["failures"] == ["images"]


def test_error_redaction_and_continuation(monkeypatch, capsys):
    def unavailable(*a):
        raise RuntimeError("fake private error message")

    monkeypatch.setattr(bench, "get_provider", unavailable)
    assert bench.main(["--profile", "openai", "--profile", "fake"]) == 1
    raw = capsys.readouterr().out
    assert "private" not in raw
    data = json.loads(raw)
    assert data["summary"]["failed"] == 6 and data["summary"]["passed"] == 4


def test_unexpected_action_is_not_accepted(monkeypatch):
    monkeypatch.setattr(
        bench, "events", lambda *_: [{"choices": [{"delta": {"content": 'type "ignored"\nclick 32 16\n'}}]}]
    )
    r = asyncio.run(bench.probe("openai-compatible", "no_usage"))
    assert r["failures"] == ["command"]


def test_register_an_existing_compatible_adapter(monkeypatch):
    monkeypatch.setitem(bench.PROFILES, "ollama", "chat")
    data = asyncio.run(bench.report(["ollama"]))
    assert data["summary"]["passed"] == 6 and not data["summary"]["failed"]
