"""ChatGPT plan: every planner step lets its Codex thread go.

One `codex app-server` runs for as long as the brain does, and each step
starts its own thread there with the instructions and the screenshot. Codex
keeps a thread loaded while the connection that started it follows it
(app-server/tests/suite/v2/thread_unsubscribe.rs in its repository).

In-memory transport only: no Codex, no model, no account.
"""

import asyncio
import time

import pytest

from freefall.providers import chatgpt
from freefall.providers.base import Message
from freefall.types import Frame

MSGS = [Message("system", "SYSTEM PROMPT"), Message("user", "Task: open a new tab")]
FRAME = Frame(b"\xff\xd8jpeg" * 50_000, 1920, 1080, 0.0)


class Codex(chatgpt.Transport):
    """The part of the app-server that matters here: a thread stays loaded
    until the connection that started it lets it go."""

    def __init__(self, *, finishes=True, unsubscribe="works", interrupt="works"):
        self.finishes, self.unsubscribe, self.interrupt = finishes, unsubscribe, interrupt
        self.out: asyncio.Queue = asyncio.Queue()
        self.loaded: dict[str, int] = {}  # thread id -> characters it holds
        self.methods: list[str] = []
        self.count = 0

    async def recv(self):
        return await self.out.get()

    async def close(self):
        await self.out.put(None)

    async def send(self, msg):
        method, rid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method:
            self.methods.append(method)
        result: dict | None = {}
        if method == "account/read":
            result = {"account": {"type": "chatgpt", "planType": "plus"}}
        elif method == "mcpServerStatus/list":
            result = {"data": [], "nextCursor": None}
        elif method == "thread/start":
            self.count += 1
            tid = f"T{self.count}"
            self.loaded[tid] = len(p["baseInstructions"])
            result = {"thread": {"id": tid}}
        elif method == "turn/start":
            self.loaded[p["threadId"]] += sum(len(i.get("url") or i.get("text") or "") for i in p["input"])
            result = {"turn": {"id": "U", "status": "inProgress", "items": []}}
        elif method == "thread/unsubscribe":
            if self.unsubscribe == "silent":
                return
            if self.unsubscribe == "unknown":
                await self.out.put(
                    {"id": rid, "error": {"code": -32600, "message": "Invalid request: unknown variant"}}
                )
                return
            gone = self.loaded.pop(p["threadId"], None)
            result = {"status": "notLoaded" if gone is None else "unsubscribed"}
        elif method == "turn/interrupt" and self.interrupt != "works":
            if self.interrupt == "refused":
                await self.out.put({"id": rid, "error": {"code": -32600, "message": "no active turn to interrupt"}})
            return
        elif method is None:
            return  # our answer to a tool call
        if rid is not None:
            await self.out.put({"id": rid, "result": result})
        if method == "turn/start":
            base = {"threadId": p["threadId"], "turnId": "U"}
            call = {"callId": "c", "tool": chatgpt.TOOL_NAME, "arguments": {"lines": ["press ctrl+t"]}}
            await self.out.put({"id": 900 + self.count, "method": "item/tool/call", "params": {**base, **call}})
            if self.finishes:
                done = {**base, "turn": {"id": "U", "status": "completed"}}
                await self.out.put({"method": "turn/completed", "params": done})


def run(codex_kw, use):
    async def go():
        codex = Codex(**codex_kw)
        p = chatgpt.ChatGPTProvider("", argv=["codex", "app-server"], transport_factory=lambda argv, cwd: codex)
        try:
            got = await use(p)
            await asyncio.sleep(0.05)  # what goes out without being waited for
            return got, codex
        finally:
            await chatgpt.close_all()

    return asyncio.run(go())


async def twenty_steps(p):
    return ["".join([c async for c in p.stream(MSGS, images=[FRAME])]) for _ in range(20)]


async def stop_while_it_thinks(p):
    steps = p.stream(MSGS, images=[FRAME])
    first = await steps.__anext__()
    waiting = asyncio.ensure_future(steps.__anext__())
    await asyncio.sleep(0.02)
    waiting.cancel()  # Esc twice
    with pytest.raises(asyncio.CancelledError):
        await waiting
    return first


def test_a_finished_step_lets_its_codex_thread_go():
    got, codex = run({}, twenty_steps)
    assert got == ["press ctrl+t\n"] * 20
    held = sum(codex.loaded.values())
    assert not codex.loaded, f"{len(codex.loaded)} of 20 finished steps are still loaded in Codex ({held:,} characters)"


@pytest.mark.parametrize("interrupt", ["works", "refused"])
def test_a_stopped_step_is_interrupted_and_then_let_go(interrupt):
    first, codex = run({"finishes": False, "interrupt": interrupt}, stop_while_it_thinks)
    assert first == "press ctrl+t\n"
    assert not codex.loaded, "the stopped step is still loaded in Codex"
    assert codex.methods[-2:] == ["turn/interrupt", "thread/unsubscribe"]


def test_one_codex_still_serves_every_step():
    got, codex = run({}, twenty_steps)
    assert got == ["press ctrl+t\n"] * 20
    assert codex.methods.count("initialize") == 1 and codex.methods.count("thread/start") == 20
    assert "turn/interrupt" not in codex.methods


@pytest.mark.parametrize("unsubscribe", ["unknown", "silent"])
def test_a_codex_that_refuses_or_ignores_the_request_still_works(unsubscribe):
    t0 = time.monotonic()
    got, _ = run({"unsubscribe": unsubscribe}, twenty_steps)
    assert got == ["press ctrl+t\n"] * 20
    assert time.monotonic() - t0 < 4, "a step or the shutdown waited for the answer"


def test_shutdown_does_not_wait_for_a_codex_that_ignores_the_interrupt():
    t0 = time.monotonic()
    first, codex = run({"finishes": False, "interrupt": "silent"}, stop_while_it_thinks)
    assert first == "press ctrl+t\n" and "turn/interrupt" in codex.methods
    assert time.monotonic() - t0 < 4, "the shutdown waited for the answer"
