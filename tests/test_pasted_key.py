"""A key pasted with a space, a line break, quotes or an invisible character around it.

The request failed before it was sent, with "LocalProtocolError: Illegal header value" or
"UnicodeEncodeError", or the provider refused a key that looks right. The key is now used
without them. Offline: the transport is a stand-in and the key is made up.
"""

import asyncio

import httpx
import pytest

from freefall.config import Config
from freefall.decide.base import Question
from freefall.decide.gemini_decisions import GeminiDecider
from freefall.decide.jev import JevDecider
from freefall.decide.openai_decisions import OpenAIDecisions
from freefall.providers import get_provider
from freefall.providers.base import Message, ProviderError
from freefall.providers.openai_responses import OpenAIResponses
from freefall.redact import redact

KEY = "sk-proj-" + "Ab1" * 14
PASTED = {
    "a space after": f"{KEY} ",
    "a line break after": f"{KEY}\n",
    "a Windows line break after": f"{KEY}\r\n",
    "spaces and a tab before": f"  \t{KEY}",
    "double quotes": f'"{KEY}"',
    "single quotes": f"'{KEY}'",
    "curly quotes": f"\u201c{KEY}\u201d",
    "quotes and a space": f' "{KEY}" ',
    "a zero-width space": f"{KEY}\u200b",
    "a no-break space": f"\u00a0{KEY}",
    "a byte order mark": f"\ufeff{KEY}",
}


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch):
    for names in Config().key_envs.values():
        for name in names:
            monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("pasted", PASTED.values(), ids=PASTED)
@pytest.mark.parametrize(
    "spec,name,header",
    [
        ("openai:gpt-6-luna", "OPENAI_API_KEY", "authorization"),
        ("anthropic:claude-haiku-5-5", "ANTHROPIC_API_KEY", "x-api-key"),
    ],
)
def test_the_request_carries_the_key_alone(monkeypatch, spec, name, header, pasted):
    monkeypatch.setenv(name, pasted)
    sent = []

    async def refuse(self, request):
        sent.append(request.headers[header])
        return httpx.Response(401, json={"error": {"message": "refused"}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)

    async def ask():
        async for _ in get_provider(spec, Config()).stream([Message("user", "hi")]):
            pass

    with pytest.raises(ProviderError, match="HTTP 401"):
        asyncio.run(ask())
    assert [value.removeprefix("Bearer ") for value in sent] == [KEY]


@pytest.mark.parametrize("empty", ["", "  ", "\r\n", '""', "\u200b"])
def test_nothing_but_quotes_or_spaces_is_no_key(monkeypatch, empty):
    monkeypatch.setenv("GEMINI_API_KEY", empty)
    cfg = Config()
    assert cfg.api_key("gemini") is None and cfg.api_key_source("gemini") is None
    monkeypatch.setenv("GOOGLE_API_KEY", KEY)  # the next name it may have
    assert cfg.api_key("gemini") == KEY and cfg.api_key_source("gemini") == "GOOGLE_API_KEY"


@pytest.mark.parametrize("empty", ["  ", '""'])
@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "GEMINI_API_KEY", "TYPESAFE_API_KEY", "OPENROUTER_API_KEY"])
def test_an_adapter_without_a_key_sends_nothing(monkeypatch, name, empty):
    # The adapters read the variable again when Config gave them no key.
    monkeypatch.setenv(name, empty)

    async def nothing(self, request):
        raise AssertionError(f"sent {request.headers}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", nothing)

    async def ask():
        question = [Question("ok", "predicate", "Is it?")]
        if name == "OPENAI_API_KEY":
            await OpenAIDecisions().decide(question)
        elif name == "GEMINI_API_KEY":
            await GeminiDecider().decide(question)
        else:
            await JevDecider(openrouter=name == "OPENROUTER_API_KEY").decide(question)

    async def plan():
        async for _ in OpenAIResponses().stream([Message("user", "hi")]):
            pass

    for call in (ask, plan) if name == "OPENAI_API_KEY" else (ask,):
        with pytest.raises(RuntimeError, match=f"(?i)no .*key.*{name}"):
            asyncio.run(call())


@pytest.mark.parametrize("key", [KEY, "gateway=user:pa'ss\"word+/==", "local", "a b"])
def test_what_is_inside_a_key_stays(monkeypatch, key):
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", key)
    assert Config().api_key("openai-compatible") == key


def test_the_key_is_hidden_in_messages_with_and_without_the_quotes(monkeypatch):
    plain = "correct horse battery staple"  # no known key shape, so only its value hides it
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", f'"{plain}"')
    for text in (f'refused "{plain}".', f"refused {plain}."):
        assert plain not in redact(text)
