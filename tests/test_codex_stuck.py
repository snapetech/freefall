"""ChatGPT plan: a Codex that stopped answering, or ended, must not end every task after it.

One `codex app-server` serves the brain for as long as the brain runs, which in
the Windows app is all week. It can stay alive and answer nothing any more; its
own users then end the program by hand (openai/codex #48333, #50033, #47842).
Freefall waited a minute, ended the task, and asked the same stuck program
again for the next one, until Freefall itself was closed.

In-memory transport only: no Codex, no model, no account.
"""

import asyncio

import pytest

from freefall.decide.fake import FakeDecider
from freefall.providers import chatgpt
from freefall.providers.base import Message, ProviderError
from test_brain import _clicks, _live

MSGS = [Message("system", "SYSTEM PROMPT"), Message("user", "Task: open the report")]
OK = "click 100 200\n"


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    """A request waits 60 s for its answer: shorter here."""
    monkeypatch.setattr(chatgpt, "REQUEST_TIMEOUT_S", 0.3)


class Codex(chatgpt.Transport):
    """One app-server on two queues. It can work, be stuck (alive, answers nothing), be slow (the model takes long),
    end before the first line of a step, or end after it."""

    def __init__(self, state="works"):
        self.out: asyncio.Queue = asyncio.Queue()
        self.state, self.ended, self.threads = state, False, 0
        self.unanswered: list[dict] = []

    async def recv(self):
        return await self.out.get()

    async def close(self):
        self.ended = True
        await self.out.put(None)

    async def send(self, msg):
        method, rid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if self.state == "pipe is closed":
            raise ProviderError("the Codex CLI closed its input")
        if self.state == "ends while starting":
            return await self.out.put(None)
        stuck = self.state == "stuck" or (self.state == "stuck at the turn" and method != "thread/start")
        if stuck or method is None or rid is None:
            self.unanswered.append(msg)
            return
        result: dict = {}
        if method == "account/read":
            result = {"account": {"type": "chatgpt", "planType": "plus"}}
        elif method == "mcpServerStatus/list":
            result = {"data": [], "nextCursor": None}
        elif method == "thread/start":
            self.threads += 1
            result = {"thread": {"id": f"T{self.threads}"}}
        elif method == "turn/start":
            result = {"turn": {"id": "U", "status": "inProgress", "items": []}}
        await self.out.put({"id": rid, "result": result})
        if method != "turn/start" or self.state == "slow":
            return
        if self.state == "ends at once":
            return await self.out.put(None)
        base = {"threadId": p["threadId"], "turnId": "U"}
        call = {"callId": "c", "tool": chatgpt.TOOL_NAME, "arguments": {"lines": ["click 100 200"]}}
        await self.out.put({"id": 900, "method": "item/tool/call", "params": {**base, **call}})
        if self.state == "ends after a line":
            return await self.out.put(None)
        await self.out.put({"method": "turn/completed", "params": {**base, "turn": {"id": "U", "status": "completed"}}})


def run(use, *states):
    """`states`: how each Codex behaves, in the order they are started; the ones after them work."""
    started: list[Codex] = []

    def start(argv, cwd):
        started.append(Codex(*states[len(started) : len(started) + 1]))
        return started[-1]

    def provider():  # a new one for each request, as the session makes one
        argv = ["codex", "app-server"]
        return chatgpt.ChatGPTProvider("", argv=argv, transport_factory=start, turn_timeout_s=0.6)

    async def go():
        try:
            return await asyncio.wait_for(use(provider, started), 20)
        finally:
            await chatgpt.close_all()

    return asyncio.run(go()), started


async def ask(provider):
    return "".join([c async for c in provider().stream(MSGS)])


async def task(provider):
    """One whole task, with one step for the model; how often it clicked."""
    decider = FakeDecider({"risk": 0, "step_done": 0.99})
    brain, _, backend, _ = _live("", decider=decider, max_turns=1, early_done_threshold=None)
    brain.provider = provider()

    async def no_wait(s):
        pass

    brain._blip_sleep = no_wait
    result = await brain.run("open the report")
    return result, _clicks(backend)


def test_a_task_goes_on_with_a_new_codex_when_the_old_one_is_stuck():
    async def use(provider, started):
        first = await task(provider)
        started[0].state = "stuck"
        return first, await task(provider), await task(provider)

    (first, second, third), started = run(use)
    for result, clicks in (first, second, third):
        assert result.status != "error", result.error
        assert clicks == 1
    assert len(started) == 2


def test_a_task_goes_on_with_a_new_codex_when_it_ends_before_the_first_line():
    async def use(provider, started):
        return await task(provider)

    (result, clicks), started = run(use, "ends at once")
    assert result.status != "error", result.error
    assert clicks == 1 and len(started) == 2


def test_a_stuck_codex_is_ended():
    async def use(provider, started):
        assert await ask(provider) == OK
        started[0].state = "stuck"
        with pytest.raises(ProviderError, match="did not answer thread/start"):
            await ask(provider)
        answer = await ask(provider)
        await asyncio.sleep(0.4)
        return answer, [c.ended for c in started]

    (answer, ended), _ = run(use)
    assert answer == OK
    assert ended == [True, False]


@pytest.mark.parametrize("asked, state", [("thread/start", "stuck"), ("turn/start", "stuck at the turn")])
def test_a_late_answer_of_the_stuck_codex_runs_nothing(asked, state):
    """The old Codex took the request after all: it answers, starts its turn and calls the tool, too late."""
    said = []

    async def use(provider, started):
        assert await ask(provider) == OK
        old = started[0]
        old.state = state
        brain, _, backend, _ = _live(
            "", decider=FakeDecider({"risk": 0, "step_done": 0.99}), max_turns=1, early_done_threshold=None
        )
        brain.provider = provider()

        async def answered_late(_):  # between the first try and the second
            [late] = [m for m in old.unanswered if m.get("method") == asked]
            said.append(late)
            thread = (late["params"] or {}).get("threadId", "OLD")
            result = {"turn": {"id": "L"}} if asked == "turn/start" else {"thread": {"id": thread}}
            await old.out.put({"id": late["id"], "result": result})
            call = {"callId": "late", "tool": chatgpt.TOOL_NAME, "arguments": {"lines": ["click 640 400"]}}
            await old.out.put(
                {"id": 901, "method": "item/tool/call", "params": {"threadId": thread, "turnId": "L", **call}}
            )
            await asyncio.sleep(0.05)

        brain._blip_sleep = answered_late
        result = await brain.run("open the report")
        await asyncio.sleep(0.4)
        return result, _clicks(backend), old

    (result, clicks, old), started = run(use)
    assert said and result.status != "error" and clicks == 1 and len(started) == 2
    # Its call was refused, no more turns were started there, and it is ended.
    assert [m for m in old.unanswered if m.get("id") == 901 and "error" in m]
    assert [m.get("method") for m in old.unanswered].count("turn/start") == (1 if asked == "turn/start" else 0)
    assert old.ended


@pytest.mark.parametrize("stop_at", ["the old one", "the wait", "the new one"])
def test_a_stop_holds_and_leaves_no_codex_running(stop_at):
    """The app's Stop cancels the task, wherever it waits."""

    async def use(provider, started):
        assert await ask(provider) == OK
        started[0].state = "stuck"
        brain, _, backend, _ = _live(
            "", decider=FakeDecider({"risk": 0, "step_done": 0.99}), max_turns=1, early_done_threshold=None
        )
        brain.provider = provider()
        waits = asyncio.Event()

        async def wait(_):
            waits.set()
            await asyncio.sleep(60 if stop_at == "the wait" else 0)

        brain._blip_sleep = wait
        work = asyncio.create_task(brain.run("open the report"))
        if stop_at == "the old one":
            await asyncio.sleep(0.1)
        else:
            await waits.wait()
            await asyncio.sleep(0.1)
        assert len(started) == (2 if stop_at == "the new one" else 1)
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
        clicks = _clicks(backend)
        if stop_at == "the old one":  # stopped before the wait was over: the next request finds out
            with pytest.raises(ProviderError, match="did not answer"):
                await ask(provider)
            # The stopped request is still unanswered. That does not keep the old one running.
        await asyncio.sleep(0.8)
        return clicks, [c.ended for c in started]

    (clicks, ended), _ = run(use, "works", "slow")
    assert clicks == 0 and ended[0] is True


def test_a_person_who_stops_before_the_wait_is_over_gets_a_new_codex_too(monkeypatch):
    monkeypatch.setattr(chatgpt, "REQUEST_TIMEOUT_S", 1.0)
    monkeypatch.setattr(chatgpt, "SILENT_AFTER_S", 0.2)

    async def use(provider, started):
        assert await ask(provider) == OK
        started[0].state = "stuck"
        work = asyncio.create_task(ask(provider))
        await asyncio.sleep(0.3)
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
        answer = await ask(provider)
        await asyncio.sleep(1.2)
        return answer, [c.ended for c in started]

    (answer, ended), _ = run(use)
    assert answer == OK and ended == [True, False]


def test_a_request_that_still_waits_may_get_its_answer(monkeypatch):
    """Slow to start is not stuck: a second task gets a new Codex, and the first one finishes on the old one."""
    monkeypatch.setattr(chatgpt, "REQUEST_TIMEOUT_S", 2.0)
    monkeypatch.setattr(chatgpt, "SILENT_AFTER_S", 0.2)

    async def use(provider, started):
        assert await ask(provider) == OK
        old = started[0]
        old.state = "stuck"
        first = asyncio.create_task(ask(provider))
        await asyncio.sleep(0.3)
        second = await ask(provider)
        old.state = "works"
        [late] = [m for m in old.unanswered if m.get("method") == "thread/start"]
        await old.send(late)
        answers = await first, second
        await asyncio.sleep(0.4)
        return answers, [c.ended for c in started]

    (answers, ended), _ = run(use)
    assert answers == (OK, OK) and ended == [True, False]


def test_a_closed_pipe_counts_as_ended():
    async def use(provider, started):
        assert await ask(provider) == OK
        started[0].state = "pipe is closed"
        return await task(provider)

    (result, clicks), started = run(use)
    assert result.status != "error" and clicks == 1 and len(started) == 2


def test_a_codex_that_ends_while_starting_is_not_tried_again():
    async def use(provider, started):
        return await task(provider)

    (result, clicks), started = run(use, "ends while starting")
    assert result.status == "error" and "the Codex CLI stopped" in result.error
    assert clicks == 0 and len(started) == 1


# ---- controls: these hold today and must keep holding ----


def test_never_again_once_a_line_ran():
    async def use(provider, started):
        return await task(provider)

    (result, clicks), started = run(use, "ends after a line")
    assert result.status == "error" and "stopped mid-turn" in result.error
    assert clicks <= 1 and len(started) == 1


def test_a_slow_model_is_not_a_stuck_codex():
    async def use(provider, started):
        assert await ask(provider) == OK
        started[0].state = "slow"
        with pytest.raises(ProviderError, match="took longer than"):
            await ask(provider)
        started[0].state = "works"
        await asyncio.sleep(0.4)
        return await ask(provider)

    answer, started = run(use)
    assert answer == OK and len(started) == 1


def test_one_codex_serves_every_task_while_it_answers(monkeypatch):
    monkeypatch.setattr(chatgpt, "SILENT_AFTER_S", 0.0)  # only open requests count

    async def use(provider, started):
        return [(await task(provider))[1] for _ in range(4)]

    clicks, started = run(use)
    assert clicks == [1] * 4 and len(started) == 1


def test_a_codex_that_never_works_ends_the_task_after_one_more_try():
    async def use(provider, started):
        return await task(provider)

    (result, clicks), started = run(use, "ends at once", "ends at once", "ends at once")
    assert result.status == "error" and "stopped mid-turn" in result.error
    assert clicks == 0 and len(started) <= 2
