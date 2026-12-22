"""The model's service takes no more requests for a while: the task waits.

A free model at OpenRouter takes 20 requests a minute, a new account there
gets fewer in its first days, a small balance is held back while requests still
run, and Google's free tier takes 5 to 15 a minute. Freefall asks once per
step, so a longer task reaches the limit, and it used to end there after one
try. Offline: the real adapters against a made-up service on 127.0.0.1, whose
clock is the time the brain waited; a recording input backend.
"""

import asyncio
import json
import math
import time
from unittest.mock import AsyncMock, call

import httpx
import pytest

from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers import _http, base, get_provider
from freefall.providers.base import ProviderError, next_step
from freefall.server.dispatch import SessionBrain
from freefall.server.session import Session
from test_brain import _clicks, _live
from test_unreadable_reply_retry import Planner

SECONDS = {"retry-after": lambda s: str(math.ceil(s))}
SAID = {  # what each service sends, by its public pages
    "openrouter free model": (
        "openrouter",
        429,
        {"X-RateLimit-Reset": lambda s: str(round((time.time() + s) * 1000))},
        "Rate limit exceeded: free-models-per-min",
    ),
    "openrouter new account": ("openrouter", 429, {}, "Rate limit reached: new accounts are limited"),
    "openrouter small balance": (
        "openrouter",
        402,
        SECONDS,
        "This request would exceed your available credits given your current in-flight requests.",
    ),
    "openai": ("openai", 429, SECONDS, "Rate limit reached for requests"),
    "openai says it in the text": ("openai", 429, {}, "Rate limit reached for requests per min (RPM): Limit 3."),
    "anthropic": ("anthropic", 429, SECONDS, "This request would exceed your organization's rate limit"),
    "gemini": ("gemini", 429, {}, "You exceeded your current quota, please check your plan and billing details."),
}


def sse(kind, text):
    if kind == "openrouter":
        events = [{"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}]}]
    elif kind == "gemini":
        events = [{"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}]}]
    elif kind == "anthropic":
        events = [
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
            {"type": "message_stop"},
        ]
    else:
        events = [
            {"type": "response.output_text.delta", "delta": text},
            {"type": "response.completed", "response": {"usage": {}}},
        ]
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events)


class Service:
    """Answers the first step, then nothing until `closed` seconds have passed."""

    def __init__(self, how, closed, quota="PerMinute", code="rate_limit_exceeded"):
        self.kind, self.status, self.headers, self.text = SAID[how] if isinstance(how, str) else how
        self.code = code
        self.closed, self.quota, self.asked = closed, quota, 0
        self.steps = ["click 100 200\n", "click 300 400\n", 'done "opened"\n']

    def answer(self):
        if len(self.steps) == 2 and self.closed > 0:
            error = {"code": self.status, "message": self.text}
            if self.kind == "openai":
                error = {"code": self.code, "message": self.text}
                if not self.headers:
                    error["message"] += f" Please try again in {self.closed:.3f}s."
            if self.kind == "gemini":
                error["details"] = [
                    {"violations": [{"quotaId": f"GenerateRequests{self.quota}PerProjectPerModel-FreeTier"}]},
                    {"retryDelay": f"{self.closed:.3f}s"},
                ]
            headers = {name: value(self.closed) for name, value in self.headers.items()}
            return self.status, "application/json", headers, json.dumps({"error": error})
        return 200, "text/event-stream", {}, sse(self.kind, self.steps.pop(0))

    async def serve(self, reader, writer):
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).lower()
                await reader.readexactly(int(head.split(b"content-length:")[1].split(b"\r\n")[0]))
                self.asked += 1
                status, kind, headers, body = self.answer()
                headers |= {"Content-Type": kind, "Content-Length": len(body.encode())}
                lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
                writer.write(f"HTTP/1.1 {status} X\r\n{lines}\r\n{body}".encode())
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


def task(monkeypatch, how, closed, **kw):
    service, waits = Service(how, closed, **kw), []

    async def go():
        server = await asyncio.start_server(service.serve, "127.0.0.1", 0)
        for name in ("OPENAI", "OPENROUTER", "ANTHROPIC", "GEMINI"):
            monkeypatch.setenv(f"{name}_API_KEY", "made-up")
        cfg = Config(provider=f"{service.kind}:made-up")
        cfg.base_urls = {**cfg.base_urls, service.kind: f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"}
        brain, _, backend, _ = _live(
            "", decider=FakeDecider({"risk": 0, "step_done": 0.99}), max_turns=6, early_done_threshold=None
        )
        brain.provider = get_provider(cfg.provider, cfg)

        async def wait(s):
            waits.append(s)
            service.closed -= s

        brain._blip_sleep = wait
        try:
            return await brain.run("open the report"), _clicks(backend)
        finally:
            server.close()

    result, clicks = asyncio.run(go())
    return result, clicks, service, waits


@pytest.mark.parametrize("how", SAID)
def test_the_task_waits_as_long_as_the_service_asks_and_goes_on(monkeypatch, how):
    result, clicks, service, waits = task(monkeypatch, how, closed=40)
    assert result.status == "done", result.error
    assert clicks == 2, "nothing is pressed twice"
    if how == "openrouter new account":  # it does not say how long
        assert waits == [1, 5, 15, 30]
    else:
        assert len(waits) == 1 and waits[0] == pytest.approx(41, abs=0.5)


def test_a_limit_that_ends_in_hours_is_not_waited_for_and_says_when(monkeypatch):
    result, _, service, waits = task(monkeypatch, "openrouter free model", closed=5 * 3600)
    assert result.status == "error" and waits == [] and service.asked == 2
    assert "used up for about 5 hours" in result.error


def test_a_days_limit_is_not_waited_for_although_gemini_names_seconds(monkeypatch):
    result, _, service, waits = task(monkeypatch, "gemini", closed=30, quota="PerDay")
    assert result.status == "error" and waits == [] and service.asked == 2
    assert "try again tomorrow" in result.error


NO_CREDIT = (  # what OpenAI answers a new account
    "You exceeded your current quota, please check your plan and billing details. For more information on this error, "
    "read the docs: https://platform.openai.com/docs/guides/error-codes/api-errors."
)


@pytest.mark.parametrize("headers", [SECONDS, {"x-ratelimit-reset-requests": lambda s: "0s"}])
def test_an_empty_openai_account_is_not_waited_for(monkeypatch, headers):
    how = ("openai", 429, headers, NO_CREDIT)
    result, _, service, waits = task(monkeypatch, how, closed=30, code="insufficient_quota")
    assert result.status == "error" and waits == [] and service.asked == 2
    assert "add credit" in result.error.lower()


def busy(retry_after=None, status=429, text="busy"):
    return ProviderError(f"HTTP {status} from x: {text}", status=status, retry_after=retry_after)


def test_how_long_and_how_often():
    assert [base.limit_delay(busy(), n) for n in range(5)] == [1, 5, 15, 30, None]
    assert [base.limit_delay(busy(20), n, 21 * n) for n in range(5)] == [21, 21, 21, 30, None]
    assert base.limit_delay(busy(60)) == 61 and base.limit_delay(busy(61)) is None
    assert base.limit_delay(busy(50), 2, 102) is None, "two minutes in a row are the most"
    assert base.limit_delay(busy(0)) == 1, "never at once"
    assert base.limit_delay(busy(5, 402)) == 6 and base.limit_delay(busy(None, 402)) is None
    assert base.limit_delay(busy(5, 503)) is None and base.limit_delay(ValueError("x")) is None
    assert "for about 2 minutes." in next_step(busy(61)) and "for about 90 minutes." in next_step(busy(5399))
    assert next_step(busy(5, 402)) == "Wait a minute or pick another model."
    assert "minute" not in (next_step(busy(None, 402, "Insufficient credits")) or "")


def test_the_time_is_read_from_each_place():
    def said(headers=None, body=b"", status=429):
        return _http.stated_wait(httpx.Response(status, headers=headers or {}), body)

    assert said({"retry-after": "7"}) == 7
    assert said({"x-ratelimit-reset": str(round((time.time() + 9) * 1000))}) == pytest.approx(9, abs=1)
    assert said({"x-ratelimit-reset": str(round((time.time() - 9) * 1000))}) == 0
    assert said({"x-ratelimit-reset": "12"}) is None, "not a time of day"
    assert said(body=b'{"retryDelay": "36.5s"}') == 36.5
    assert said(body=b"* Quota exceeded, limit: 0, model: x") == math.inf
    assert said(body=b"requests per day (RPD): Limit 200. Please try again in 7m12s.") == 432
    assert said(body=b"Please try again in 1h2m3.5s") == 3723.5 and said(body=b"Please try again in 20ms.") == 0.02
    assert said(body=b"try again in a while") is None and said(body=b"try again in 5m") == 300
    assert said(body=b"Rate limit exceeded: free-models-per-day") == math.inf
    assert said() is None and said(body=b'{"retryDelay": "36s"}', status=503) is None


def planned(*replies, **cfg):
    brain, _, backend, _ = _live("", decider=FakeDecider({"risk": 0, "step_done": 0.99}), **cfg)
    brain.provider = Planner(*replies)
    return brain, backend


def test_a_stop_ends_the_wait_at_once():
    async def go():
        brain, _ = planned(busy(30), 'done "never"\n')
        asyncio.get_running_loop().call_later(0.2, brain.killswitch.trigger, "user")
        began = time.monotonic()
        result = await brain.run("open the report")
        return result, len(brain.provider.calls), time.monotonic() - began

    result, calls, took = asyncio.run(go())
    assert result.status == "stopped" and calls == 1 and took < 5


def test_the_wait_ends_with_the_task():
    """Stop in the app, or talking over the task, cancels it."""

    async def go():
        brain, backend = planned(busy(30), "click 1 1\n")
        waiting, ended = asyncio.Event(), []

        async def sleep(s):
            waiting.set()
            try:
                await asyncio.sleep(s)
            except asyncio.CancelledError:
                ended.append(s)
                raise

        brain._blip_sleep = sleep
        job = asyncio.create_task(brain.run("open the report"))
        await asyncio.wait_for(waiting.wait(), 5)
        job.cancel()
        await asyncio.wait({job}, timeout=5)
        return job.done(), ended, len(brain.provider.calls), _clicks(backend)

    assert asyncio.run(go()) == (True, [31], 1, 0)


def test_the_wait_does_not_use_up_the_tasks_time():
    brain, backend = planned(busy(40), "click 1 1\n", 'done "opened"\n', max_seconds=3, max_turns=4)

    async def longer_than_the_task_may_take(s):
        await asyncio.sleep(3.2)

    brain._blip_sleep = longer_than_the_task_may_take
    result = asyncio.run(brain.run("open the report"))
    assert result.status == "done", result.error
    assert _clicks(backend) == 1


def in_the_app(*replies, wait, **cfg):
    """The task as the app runs it, with a limit of its own around it."""

    async def go():
        session = Session(Config(**cfg))
        session.emit = AsyncMock()
        brain, _, backend, _ = _live("", decider=FakeDecider({"risk": 0, "step_done": 0.99}), max_turns=4)
        brain.provider = Planner(*replies)
        brain.executor.s = session
        brain._waits_for_model = lambda s: SessionBrain._waits_for_model(brain, s)
        brain._blip_sleep = wait
        t = session.tasks.add("open the report", activate=True)
        session.current = t.id
        try:
            await session.plan(brain, t)
            told = [c for c in session.emit.await_args_list if c.args[0] in ("say", "error")]
            return session.describe(session.tasks.get(t.id))["state"], _clicks(backend), told
        finally:
            await session.close()

    return asyncio.run(go())


def test_the_wait_does_not_use_up_the_tasks_time_in_the_app():
    async def longer_than_the_task_may_take(s):
        await asyncio.sleep(1.6)

    state, clicks, told = in_the_app(
        busy(20), "click 1 1\n", 'done "opened"\n', wait=longer_than_the_task_may_take, max_seconds=1
    )
    assert (state, clicks) == ("done", 1), told
    assert told == [call("say", text="The model takes no more requests for now, so I wait 21 seconds.")]


def test_control_the_task_in_the_app_still_has_its_time_limit():
    async def much_longer_than_said(s):
        await asyncio.sleep(30)

    state, clicks, told = in_the_app(busy(), "click 1 1\n", wait=much_longer_than_said, max_seconds=0.3)
    assert (state, clicks) == ("stopped", 0)
    assert told == [call("error", code="timeout", message="Task exceeded its time limit")]


# Controls: right before the change too.


def test_control_a_server_error_is_tried_once_more_and_no_more():
    brain, _ = planned(*[busy(30, 503)] * 9)
    waits = []

    async def no_wait(s):
        waits.append(s)

    brain._blip_sleep = no_wait
    result = asyncio.run(brain.run("open the report"))
    assert result.status == "error" and waits == [5.0]
