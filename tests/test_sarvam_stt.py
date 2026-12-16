"""Sarvam speech-to-text: English or code-mixed text from Indian languages. No network."""

import asyncio
import io
import wave

import httpx
import pytest

from freefall.audio import stt as stt_mod
from freefall.audio.stt import SARVAM_MODES, make_stt, missing_key, normalize_language
from freefall.audio.utterance import is_stop
from freefall.brain.prompt import system_prompt
from freefall.cli import SARVAM_MODE_CHOICES, _config_from_args, build_parser, voice_check
from freefall.config import Config

RATE = 24000
SPEC = "sarvam:saaras:v4"


def transcribe(monkeypatch, cfg, seconds=1.0, reply=None):
    """(result or exception, requests sent) for one recording."""
    monkeypatch.setenv("SARVAM_API_KEY", "test-key-12345")
    seen = []

    def handler(req):
        seen.append(req)
        return reply or httpx.Response(200, json={"transcript": " open Safari ", "language_code": "gu-IN"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            monkeypatch.setattr(stt_mod, "client", lambda *_: c)
            try:
                return await make_stt(cfg.stt, cfg).transcribe(b"\x00\x10" * int(RATE * seconds), RATE)
            except Exception as exc:
                return exc

    return asyncio.run(run()), seen


def field(req, name):
    part = req.content.split(f'name="{name}"'.encode(), 1)[1]
    return part.split(b"\r\n\r\n", 1)[1].split(b"\r\n--", 1)[0]


def test_default_request_asks_for_english(monkeypatch):
    text, (req,) = transcribe(monkeypatch, Config(stt=SPEC))
    assert text == "open Safari"
    assert str(req.url) == "https://api.sarvam.ai/speech-to-text"
    assert req.headers["api-subscription-key"] == "test-key-12345" and "authorization" not in req.headers
    assert field(req, "model") == b"saaras:v4"
    assert field(req, "mode") == b"translate"
    assert field(req, "language_code") == b"unknown"
    with wave.open(io.BytesIO(field(req, "file"))) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert w.getnframes() == pytest.approx(16000, abs=2)


@pytest.mark.parametrize("code, sent", [("gu", b"gu-IN"), ("hi", b"hi-IN"), ("or", b"od-IN"), ("fr", b"unknown")])
def test_codemix_and_language_are_sent(monkeypatch, code, sent):
    _, (req,) = transcribe(monkeypatch, Config(stt=SPEC, stt_language=code, sarvam_mode="codemix"))
    assert field(req, "mode") == b"codemix" and field(req, "language_code") == sent


def test_over_30_seconds_is_refused_before_sending(monkeypatch):
    assert transcribe(monkeypatch, Config(stt=SPEC), seconds=30)[0] == "open Safari"
    result, seen = transcribe(monkeypatch, Config(stt=SPEC), seconds=30.5)
    assert isinstance(result, stt_mod.AudioTooLong) and result.vendor_label == "Sarvam" and seen == []


def test_error_names_the_status_and_never_the_key(monkeypatch):
    reply = httpx.Response(429, json={"error": {"message": "Rate limit exceeded for test-key-12345", "code": "x"}})
    result, _ = transcribe(monkeypatch, Config(stt=SPEC), reply=reply)
    assert "429" in str(result) and "Rate limit" in str(result) and "test-key-12345" not in str(result)


def test_missing_key_and_bad_mode(monkeypatch):
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    cfg = Config(stt=SPEC)
    stt = make_stt(SPEC, cfg)
    assert missing_key(stt)
    with pytest.raises(stt_mod.MissingSTTKey) as exc:
        asyncio.run(stt.transcribe(b"\x00\x10" * 100, RATE))
    assert exc.value.vendor_label == "Sarvam"
    assert "SARVAM_API_KEY" in voice_check(cfg)[1]
    with pytest.raises(ValueError, match="sarvam_mode"):
        make_stt(SPEC, Config(sarvam_mode="english"))


def test_planner_is_told_the_language_only_when_the_text_is_in_it():
    english = Config(stt=SPEC, stt_language="gu")
    mixed = Config(stt=SPEC, stt_language="gu", sarvam_mode="codemix")
    other = Config(stt_language="gu")
    assert english.planner_language == ""
    assert mixed.planner_language == other.planner_language == "gu"
    assert "Gujarati" in system_prompt(language=normalize_language("gu-IN"))


def test_command_line_modes(monkeypatch):
    assert SARVAM_MODE_CHOICES == SARVAM_MODES
    args = build_parser().parse_args(["serve", "--stt", SPEC, "--sarvam-mode", "codemix"])
    cfg = _config_from_args(args)
    assert cfg.stt == SPEC and cfg.sarvam_mode == "codemix"


@pytest.mark.parametrize("said", ["રોકો", "રોકો!", "અટકો", "ruko", "रुको"])
def test_spoken_stop_in_gujarati_and_hindi(said):
    assert is_stop(said)
    assert not is_stop(said + " timer")
