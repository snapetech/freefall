"""A model that thinks before it writes, on a server that counts the thought
into max_tokens (LM Studio, vLLM, a server of one's own, Vercel's gateway).
Offline: a made-up service."""

import asyncio
import json

import httpx
import pytest

from freefall.config import Config
from freefall.providers import _http, get_provider, thought_room
from freefall.providers.base import Message, ProviderError
from test_brain import make
from test_providers import sse

SPECS = ["lmstudio:made-up", "vllm:made-up", "openai-compatible:made-up", "vercel:made/up"]


@pytest.fixture
def service(monkeypatch):
    """`service(thinks, context)`: how long the model thinks and the most the
    server takes; returns the limits it was asked for."""
    monkeypatch.setattr(thought_room, "_rooms", {})
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    state = {"thinks": 0, "context": 100_000, "status": 400, "field": "reasoning_content", "asked": []}

    def answer(request):
        limit = json.loads(request.content)["max_tokens"]
        state["asked"].append(limit)
        if limit > state["context"]:
            return httpx.Response(state["status"], json={"error": {"message": "max_tokens is too large"}})
        delta = {state["field"]: "The button is"} if state["field"] else {"role": "assistant"}
        thought = {"choices": [{"delta": delta, "finish_reason": None}]}
        if state["thinks"] + 20 > limit:
            return sse([thought, {"choices": [{"delta": {}, "finish_reason": "length"}]}])
        return sse([thought, {"choices": [{"delta": {"content": "click 1 2\n"}, "finish_reason": "stop"}]}])

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(transport=httpx.MockTransport(answer)))

    def start(**kw):
        state.update(kw)
        return state["asked"]

    return start


def ask(spec):
    """One reply from a new provider, as every task makes its own."""
    cfg = Config()
    cfg.base_urls["openai-compatible"] = "http://127.0.0.1:9999/v1"
    provider = get_provider(spec, cfg)

    async def collect():
        return "".join([t async for t in provider.stream([Message("user", "click it")], max_tokens=600)])

    return asyncio.run(collect()), provider.timing


@pytest.mark.parametrize("spec", SPECS)
def test_a_long_thought_is_asked_again_with_room_and_only_once(service, spec):
    asked = service(thinks=2000)
    text, timing = ask(spec)
    assert text == "click 1 2\n" and not timing.truncated
    assert asked == [600, 600 + 8192]
    assert ask(spec)[0] == "click 1 2\n"
    assert asked[2:] == [600 + 8192]  # the next task knows


@pytest.mark.parametrize("spec", SPECS)
def test_a_model_that_needs_no_room_is_asked_as_before(service, spec):
    asked = service(thinks=50)
    assert ask(spec)[0] == "click 1 2\n" and asked == [600]


@pytest.mark.parametrize("spec", SPECS)
@pytest.mark.parametrize("status", [400, 422])
def test_a_server_with_no_room_to_give_ends_as_before(service, spec, status):
    asked = service(thinks=2000, context=4096, status=status)
    text, timing = ask(spec)
    assert text == "" and timing.truncated  # the empty reply it was, not a new error
    assert asked == [600, 600 + 8192]
    ask(spec)
    assert asked[2:] == [600]  # never offered again


def test_room_that_no_longer_fits_goes_back_to_the_old_limit(service):
    asked = service(thinks=2000)
    ask("vllm:made-up")
    service(thinks=50, context=4096)  # a longer conversation leaves less
    assert ask("vllm:made-up")[0] == "click 1 2\n"
    assert asked == [600, 8792, 8792, 600]


def test_an_empty_reply_without_a_thought_is_not_asked_again(service):
    asked = service(thinks=2000, field=None)
    text, timing = ask("lmstudio:made-up")
    assert text == "" and timing.truncated and asked == [600]


def test_the_other_name_for_a_thought(service):
    asked = service(thinks=2000, field="reasoning")
    assert ask("vllm:made-up")[0] == "click 1 2\n" and asked == [600, 8792]


def test_another_failure_on_the_second_try_is_said(service):
    service(thinks=2000, context=4096, status=503)
    with pytest.raises(ProviderError, match="HTTP 503"):
        ask("lmstudio:made-up")


def test_a_thought_longer_than_the_room_is_not_asked_a_third_time(service):
    asked = service(thinks=50_000)
    text, timing = ask("lmstudio:made-up")
    assert text == "" and timing.truncated and asked == [600, 8792]


def test_services_with_their_own_way_are_asked_once(service):
    for spec in ("deepseek:made-up", "openrouter:made/up"):
        asked = service(thinks=50_000, asked=[])
        ask(spec)
        assert len(asked) == 1, spec


def test_a_failure_on_the_second_try_is_not_remembered(service):
    asked = service(thinks=2000, context=4096, status=500)
    with pytest.raises(ProviderError, match="HTTP 500"):
        ask("lmstudio:made-up")
    service(thinks=50)
    assert ask("lmstudio:made-up")[0] == "click 1 2\n" and asked == [600, 8792, 600]


def test_two_first_replies_at_once_both_get_room(service, monkeypatch):
    asked = service(thinks=2000)
    provider = get_provider("lmstudio:made-up", Config())

    async def reply():
        first = True
        text = ""
        async for part in provider.stream([Message("user", "click it")], max_tokens=600):
            if first:  # another reply learned it meanwhile
                thought_room._rooms[(provider.base_url, provider.model)] = 8192
                first = False
            text += part
        return text

    assert asyncio.run(reply()) == "click 1 2\n" and asked == [600, 8792]


@pytest.mark.parametrize("by", ["stop", "takeover"])
@pytest.mark.parametrize("known", [False, True])
def test_a_stop_during_the_thought_ends_it(monkeypatch, by, known):
    """`freefall do` sees a stop only when a chunk arrives: no second request
    after it, and no waiting for the rest of a longer thought."""
    brain, _, backend, _ = make("", verify_done=False)
    brain.provider = get_provider("lmstudio:made-up", Config())
    server = (brain.provider.base_url, "made-up")
    monkeypatch.setattr(thought_room, "_rooms", {server: 8192} if known else {})
    asked, sent = [], [0]

    class Thought(httpx.AsyncByteStream):
        def __init__(self, limit):
            self.limit = limit

        async def __aiter__(self):
            for n in range(self.limit):
                if len(asked) == 1 and n == 100:
                    if by == "stop":
                        brain.killswitch.trigger("user stop")
                    else:
                        brain.interrupt()
                sent[0] += 1
                yield b'data: {"choices":[{"delta":{"reasoning_content":"x"}}]}\n\n'
            yield b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\ndata: [DONE]\n\n'

    def answer(request):
        asked.append(json.loads(request.content)["max_tokens"])
        if len(asked) > 1:
            return sse([{"choices": [{"delta": {"content": 'done "ok"\n'}, "finish_reason": "stop"}]}])
        return httpx.Response(200, stream=Thought(asked[0]), headers={"content-type": "text/event-stream"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            monkeypatch.setattr(_http, "client", lambda base_url: client)
            return await brain.run("read the label")

    result = asyncio.run(run())
    limit = 8792 if known else 600
    assert sent[0] < 110 and not backend.posted
    if by == "stop":
        assert result.status == "stopped" and asked == [limit]
    else:
        assert asked == [limit, limit]  # the next turn, as for any takeover
