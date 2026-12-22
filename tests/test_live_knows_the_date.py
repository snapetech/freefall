"""Live is told the date and time where the user is, so "next Friday" is not a
guess. Offline: every socket here is made up."""

import asyncio
import json
import locale
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.live.base import read_time_zone, with_now
from freefall.live.gemini import GeminiLiveBackend
from freefall.live.interactions import GeminiInteractionsBackend
from freefall.live.openai import OpenAIRealtimeBackend
from freefall.live.qwen import QwenOmniBackend

MONDAY = "Mon, 21 Dec 2026 23:58:00 -0500"
TUESDAY = "Tue, 22 Dec 2026 00:08:00 -0500"


@pytest.fixture
def today(monkeypatch):
    now = [MONDAY]
    monkeypatch.setattr("freefall.live.base.formatdate", lambda localtime: now[0])
    return now


def socket(*messages):
    ws = AsyncMock()
    ws.recv.side_effect = [json.dumps(m) for m in messages]
    cm = AsyncMock()
    cm.__aenter__.return_value = ws
    return ws, Mock(return_value=cm)


def sent(ws) -> dict:
    return json.loads(ws.send.await_args_list[0].args[0])


@pytest.mark.parametrize("backend", [OpenAIRealtimeBackend, QwenOmniBackend])
def test_realtime_models_are_told_the_date(backend, today, monkeypatch):
    ws, connect = socket()
    monkeypatch.setattr("freefall.live.openai.connect", connect)
    asyncio.run(backend(api_key="k").connect("be brief", []))
    text = sent(ws)["session"]["instructions"]
    assert text.startswith("be brief\n") and MONDAY in text


def test_the_duplex_model_is_told_the_date(today):
    ws, connect = socket({"event_type": "interaction.created", "interaction_id": "i"})

    async def run():
        backend = GeminiInteractionsBackend(api_key="k", connector=connect)
        await backend.connect("be brief", [])
        await backend.close()

    asyncio.run(run())
    text = sent(ws)["system_instruction"]
    assert text.startswith("be brief\n") and MONDAY in text


def test_a_new_gemini_connection_gets_the_new_date(today, monkeypatch):
    """Gemini Live replaces its connection every few minutes and gets the
    whole text again."""
    seen = []

    async def run():
        backend = GeminiLiveBackend(api_key="k")
        for day in (MONDAY, TUESDAY):
            today[0] = day
            ws, connect = socket({"setupComplete": {}})
            monkeypatch.setattr("freefall.providers.gemini_live.connect", connect)
            if backend.session is None:
                await backend.connect("be brief", [])
            else:
                await backend.session.connect()
            seen.append(sent(ws)["setup"]["systemInstruction"]["parts"][0]["text"])
        await backend.session.close()

    asyncio.run(run())
    first, second = seen
    assert first.startswith("be brief\n") and MONDAY in first
    assert TUESDAY in second and MONDAY not in second


def test_the_day_is_named_in_english_whatever_the_language():
    before = locale.setlocale(locale.LC_TIME)
    try:
        for name in ("de_DE.UTF-8", "de-DE"):
            try:
                locale.setlocale(locale.LC_TIME, name)
            except locale.Error:
                continue
        line = with_now("x").splitlines()[-1]
    finally:
        locale.setlocale(locale.LC_TIME, before)
    day = line.split(": ")[1].split(",")[0]
    assert day in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    assert line.endswith("the user's local time")


def test_a_new_time_zone_is_noticed_while_the_brain_runs(monkeypatch):
    try:
        with monkeypatch.context() as m:
            m.setenv("TZ", "XXX-9:37")  # this process only, and a zone no PC has
            assert " +0937, the user's local time" in with_now("x")
    finally:
        read_time_zone()  # the zone of this PC again, for the next tests
    assert " +0937," not in with_now("x")
