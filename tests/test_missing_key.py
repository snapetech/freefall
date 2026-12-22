"""A model that needs an API key says so up front, as the `missing_key` error."""

import asyncio
import json

import pytest
from test_firstrun import _send, _session
from ws_test_server import socket_dir, ws_connection

from freefall.config import Config
from freefall.server import Hub
from freefall.server.dispatch import MissingKey


@pytest.mark.parametrize(
    ("provider", "opt_in", "configured", "missing"),
    [
        ("openrouter:example", True, False, True),
        ("openrouter:example", False, False, False),
        ("openrouter:example", True, True, False),
        ("ollama:example", True, False, False),
        ("fake:demo", True, False, False),
    ],
)
def test_planner_key_hint_before_any_frame(monkeypatch, provider, opt_in, configured, missing):
    monkeypatch.delenv("FREEFALL_APP_KEYS", raising=False)
    monkeypatch.delenv("TEST_PLANNER_KEY", raising=False)
    if configured:
        monkeypatch.setenv("TEST_PLANNER_KEY", "synthetic-test-value")
    cfg = Config(provider=provider, decider="local", stt="off", key_envs={"openrouter": ["TEST_PLANNER_KEY"]})

    async def run():
        hub = Hub(cfg)
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                await _send(ws, "session.create", platform="windows", capabilities=["planner.key"] if opt_in else [])
                reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
                assert reply["type"] == "session.created"
                assert "synthetic-test-value" not in str(reply)
                if missing:
                    assert reply["data"]["planner_key_error"] == str(
                        MissingKey("openrouter", "TEST_PLANNER_KEY", "windows")
                    )
                else:
                    assert "planner_key_error" not in reply["data"]

    asyncio.run(run())


def test_missing_key_is_raised_before_any_work(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def run():
        async with _session(Config(provider="openai:gpt-4o", decider="local"), "dry-run") as (_, s):
            with pytest.raises(MissingKey) as e:
                await s.call("run_task", text="write a long poem about my cat")
            assert "OPENAI_API_KEY" in str(e.value)
            assert s.job is None

    asyncio.run(run())


def test_a_keyless_provider_is_not_blocked(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def run():
        async with _session(Config(provider="fake:demo", decider="local"), "dry-run") as (_, s):
            s.require_key("fake:demo")  # no key needed: must not raise

    asyncio.run(run())
