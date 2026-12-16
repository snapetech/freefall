import types

import pytest

from freefall.config import Config
from freefall.decide import get_decider
from freefall.decide.fake import FakeDecider
from freefall.decide.local import LocalDecider
from freefall.providers import VENDORS, get_provider, instantiate
from freefall.providers.base import Message, ProviderError
from freefall.providers.fake import FakeProvider
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.providers.openrouter import OpenRouterProvider
from freefall.types import Frame


@pytest.fixture
def cfg(monkeypatch):
    for name in ("OPENROUTER_API_KEY", "OPENAI_COMPATIBLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return Config()


def test_unknown_provider_vendor_lists_the_known_ones(cfg):
    with pytest.raises(ValueError, match="unknown provider vendor 'nope'") as e:
        get_provider("nope:model", cfg)
    assert "openrouter" in str(e.value)


@pytest.mark.parametrize("spec", ["openai", "openrouter:", "ollama:  "])
def test_provider_spec_without_a_model_is_refused(spec, cfg):
    with pytest.raises(ValueError, match="needs a model"):
        get_provider(spec, cfg)


def test_fake_provider_needs_no_model(cfg):
    assert isinstance(get_provider("fake", cfg), FakeProvider)


def test_vendor_names_are_case_insensitive(cfg):
    assert isinstance(get_provider("FAKE:demo", cfg), FakeProvider)


def test_missing_provider_module_is_reported(cfg, monkeypatch):
    monkeypatch.setitem(VENDORS, "ghost", "no_such_module")
    with pytest.raises(ValueError, match="'ghost' is not available in this build"):
        get_provider("ghost:m", cfg)


def test_local_servers_use_their_own_vendor_name(cfg):
    p = get_provider("ollama:llama3", cfg)
    assert isinstance(p, OpenAICompatibleProvider)
    assert p.name == "ollama:llama3" and p.base_url == "http://localhost:11434/v1"
    assert "authorization" not in p.headers()


def test_unknown_decider_lists_the_known_ones(cfg):
    with pytest.raises(ValueError, match="unknown decider 'nope'") as e:
        get_decider("nope", cfg)
    assert "structured" in str(e.value)


@pytest.mark.parametrize("spec", ["local", "heuristic", "none"])
def test_local_decider_aliases(spec, cfg):
    assert isinstance(get_decider(spec, cfg), LocalDecider)


def test_fake_decider_reads_scripted_answers_from_the_environment(cfg, monkeypatch):
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 3}')
    d = get_decider("fake", cfg)
    assert isinstance(d, FakeDecider) and d.answers == {"risk": 3}


def make_module(**members):
    mod = types.ModuleType("fake_adapter")
    for name, value in members.items():
        if isinstance(value, type):
            value.__module__ = mod.__name__
        setattr(mod, name, value)
    return mod


def test_instantiate_prefers_create(cfg):
    class SomeProvider:
        pass

    mod = make_module(create=lambda rest, config: ("created", rest), SomeProvider=SomeProvider)
    assert instantiate(mod, "Provider", "m", cfg) == ("created", "m")


def test_instantiate_passes_extras_to_create(cfg):
    mod = make_module(create=lambda rest, config, vendor: (rest, vendor))
    assert instantiate(mod, "Provider", "m", cfg, vendor="v") == ("m", "v")


def test_instantiate_falls_back_to_a_matching_class(cfg):
    class EchoProvider:
        def __init__(self, model, config, vendor=None):
            self.args = (model, config, vendor)

    mod = make_module(EchoProvider=EchoProvider)
    p = instantiate(mod, "Provider", "m", cfg, vendor="v", unused="x")
    assert p.args == ("m", cfg, "v")


def test_instantiate_only_passes_the_arguments_a_class_takes(cfg):
    class BareDecider:
        def __init__(self):
            self.ok = True

    assert instantiate(make_module(BareDecider=BareDecider), "Decider", "m", cfg, vendor="v").ok


def test_instantiate_ignores_classes_imported_from_elsewhere(cfg):
    mod = types.ModuleType("fake_adapter")
    mod.ImportedProvider = type("ImportedProvider", (), {"__module__": "elsewhere"})
    with pytest.raises(ValueError, match="no create\\(\\) or \\*Provider class"):
        instantiate(mod, "Provider", "m", cfg)


def test_openrouter_needs_a_key_for_headers(cfg):
    p = get_provider("openrouter:google/gemini-3.1-flash-lite", cfg)
    assert isinstance(p, OpenRouterProvider)
    with pytest.raises(ProviderError, match="OPENROUTER_API_KEY"):
        p.headers()


def test_openrouter_headers_carry_the_key_and_title(cfg, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")
    h = get_provider("openrouter:x/y", Config()).headers()
    assert h["authorization"] == "Bearer or-test-key"
    assert h["x-title"] == "Freefall" and h["content-type"] == "application/json"


def test_openrouter_payload_turns_reasoning_off_and_asks_for_usage(cfg):
    p = get_provider("openrouter:x/y", cfg)
    body = p.payload([Message("system", "sys"), Message("user", "go")], [Frame(b"jpg", 4, 2, 0.0)], 77)
    assert body["model"] == "x/y" and body["stream"] is True and body["max_tokens"] == 77
    assert body["reasoning"] == {"enabled": False}
    assert body["usage"] == {"include": True}
    parts = body["messages"][-1]["content"]
    assert parts[0]["type"] == "image_url" and parts[-1] == {"type": "text", "text": "go"}
