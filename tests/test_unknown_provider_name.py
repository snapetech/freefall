"""A misspelt model provider ("olama:qwen3.5") was reported as a missing key: the first
task said to set OLAMA_API_KEY, a key that does not exist, and setting it changed nothing.

It is named as unknown instead, with the closest name that exists, when the brain starts
and on a typed or spoken request. Offline: no provider is loaded and nothing is sent.

A safety checker that cannot check ("anthropic:..." without structured: in front) had no
note at all, and every request was refused as an invalid event. The brain now says how to
write it and starts with the offline checker, as for a checker without its key.
"""

import asyncio

import pytest
from test_firstrun import _clear_keys, _send, _session
from test_missing_key_544 import SPEECH, _next_error

from freefall.cli import doctor_fixes, doctor_notes, serve_notes
from freefall.config import Config, ConfigError
from freefall.decide import DECIDERS, get_decider, unknown_decider
from freefall.providers import VENDORS, unknown_vendor

# A name a user can easily type, the variable the old message asked for, and the right name.
MISSPELT = [
    ("olama:qwen3.5", "OLAMA_API_KEY", "ollama"),
    ("lm-studio:qwen", "LM-STUDIO_API_KEY", "lmstudio"),
    ("antropic:claude-haiku-5-5", "ANTROPIC_API_KEY", "anthropic"),
]


def _request(cfg, spoken=False):
    async def run():
        async with _session(cfg, "dry-run") as (ws, s):
            if spoken:
                await s.listen(SPEECH)
            else:
                await _send(ws, "input.text.append", text="describe my screen")
            err = await _next_error(ws)
            assert s.job is None and s.tasks.list() == []
            return err

    return asyncio.run(run())


@pytest.mark.parametrize("told", [False, True], ids=["fresh", "variable set"])
@pytest.mark.parametrize("spec,env,meant", MISSPELT)
def test_a_misspelt_provider_is_named_on_a_request(monkeypatch, spec, env, meant, told):
    _clear_keys(monkeypatch)
    if told:
        monkeypatch.setenv(env, "dummy")
    err = _request(Config(provider=spec, decider="local"))
    assert err["code"] == "missing_key"  # the code on which the apps end the request at once
    assert err["message"].startswith(f"Unknown model provider '{spec.split(':')[0]}'. Did you mean {meant}?")
    assert "key" not in err["message"].lower()


def test_a_spoken_request_gets_the_same_words(monkeypatch):
    _clear_keys(monkeypatch)
    err = _request(Config(provider="olama:qwen3.5", decider="local", stt="fake:open the Downloads folder"), spoken=True)
    assert err["message"].startswith("Unknown model provider 'olama'. Did you mean ollama?")


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_the_start_note_names_it_too(monkeypatch, platform):
    _clear_keys(monkeypatch)
    monkeypatch.setattr("freefall.cli.sys.platform", platform)
    notes = [n for n in serve_notes(Config(provider="olama:qwen3.5", decider="local", stt="off")) if "olama:" in n]
    assert len(notes) == 1
    assert "Unknown model provider 'olama'. Did you mean ollama?" in notes[0]
    assert "key" not in notes[0].lower()


def test_doctor_names_an_unknown_provider_even_when_another_key_is_set(monkeypatch):
    _clear_keys(monkeypatch)
    fixes = doctor_fixes(
        [("Screen Recording", "ok", ""), ("Input Monitoring", "ok", ""), ("Post events", "ok", "")],
        {"openai"},
        set(),
        Config(provider="olama:qwen3.5", decider="local", stt="off"),
        app=(None, None),
        app_installed=True,
    )
    assert len(fixes) == 1
    assert "Unknown model provider 'olama'. Did you mean ollama?" in fixes[0]
    assert "OLAMA_API_KEY" not in fixes[0]


@pytest.mark.parametrize("vendor", ["ollama", "openai", "gemini"])
def test_a_provider_without_its_model_says_so(monkeypatch, vendor):
    _clear_keys(monkeypatch)
    cfg = Config(provider=vendor, decider="local", stt="off")
    words = (
        f"model {vendor}: The provider {vendor} needs a model too. Write {vendor}:MODEL. Tasks will fail until then."
    )
    assert [n for n in serve_notes(cfg) if n.startswith("model ")] == [words]


@pytest.mark.parametrize("vendor,guess", [("gpt", True), ("mistral", False)])
def test_the_real_names_are_listed_with_or_without_a_guess(vendor, guess):
    text = unknown_vendor(vendor)
    assert ("Did you mean" in text) == guess
    assert "openai, " in text and "ollama, " in text
    assert "fake" not in text  # the scripted demo is not a model to pick


def test_every_real_provider_is_known():
    assert [v for v in VENDORS if unknown_vendor(v) is not None] == []


def test_a_real_provider_without_its_key_still_asks_for_the_key(monkeypatch):
    _clear_keys(monkeypatch)
    cfg = Config(provider="gemini:gemini-3-flash", decider="local", stt="off")
    assert _request(cfg)["message"].startswith("No key for Gemini.")
    assert any("GEMINI_API_KEY" in n for n in serve_notes(cfg))


@pytest.mark.parametrize(
    "spec,says",
    [
        ("anthropic:claude-haiku-5-5", "write structured:anthropic:claude-haiku-5-5."),
        ("ollama:qwen3.5", "write structured:ollama:qwen3.5."),
        ("structured:olama:qwen3.5", "Did you mean ollama?"),
        ("structured:ollama", "Write structured:ollama:MODEL."),
        ("anthropic", "The provider anthropic needs a model too. Write structured:anthropic:MODEL."),
        ("ollama", "Write structured:ollama:MODEL."),
        ("codex", "write structured:codex."),
        ("openai:gpt-6-mini", "write structured:openai:gpt-6-mini."),
        ("gemini:gemini-3-flash", "write structured:gemini:gemini-3-flash."),
        ("gemini-decision:gemini-3-flash", "gemini-decision needs one of "),
        ("opnai:gpt-6-luna", "Unknown safety checker 'opnai'. Known: local, openai, "),
    ],
)
def test_a_checker_that_cannot_check_is_named_and_the_offline_one_is_used(monkeypatch, spec, says):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    cfg = Config(provider="fake", decider=spec, stt="off")
    with pytest.raises(ValueError):
        get_decider(spec, cfg)  # what every request met
    assert any(spec in n and says in n for n in doctor_notes(cfg))
    notes = [n for n in serve_notes(cfg) if n.startswith("safety checker")]
    assert len(notes) == 1 and spec in notes[0] and says in notes[0]
    assert cfg.decider == "local"


@pytest.mark.parametrize("spec", ["structured:anthropic:claude-haiku-5-5", "openai:gpt-6-luna", "local", "nemotron"])
def test_a_checker_that_works_is_kept(monkeypatch, spec):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    cfg = Config(provider="fake", decider=spec, stt="off")
    assert [n for n in serve_notes(cfg) if "checker" in n] == [] and cfg.decider == spec


def test_every_real_checker_is_known():
    specs = ["structured:fake" if k == "structured" else k for k in DECIDERS]
    specs += ["gemini:gemini-decision-2", "jev:openrouter:typesafe/jev-1.14"]
    assert [spec for spec in specs if unknown_decider(spec) is not None] == []


@pytest.mark.parametrize("vendor", VENDORS)
def test_a_checker_is_refused_for_want_of_a_model_exactly_when_it_cannot_start(monkeypatch, vendor):
    spec = f"structured:{vendor}"
    try:
        get_decider(spec, Config())
    except ConfigError:
        assert unknown_decider(spec) == f"The provider {vendor} needs a model too. Write {spec}:MODEL."
    else:
        assert unknown_decider(spec) is None


def test_a_real_checker_without_its_key_still_says_so(monkeypatch):
    _clear_keys(monkeypatch)
    cfg = Config(provider="fake", decider="openai:gpt-6-luna", stt="off")
    assert any("openai:gpt-6-luna has no key" in n for n in serve_notes(cfg)) and cfg.decider == "local"
