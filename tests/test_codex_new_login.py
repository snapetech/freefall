"""ChatGPT plan: signing in again works without restarting Freefall.

One `codex app-server` serves the brain for as long as the brain runs, and it
reads the login only when it starts. Freefall already starts a new one when
nobody was signed in at first (public #1533). A login that worked and then
stopped working (the account is at its usage limit, or was signed out) also
needs a new one after `codex login`.

In-memory transport only: no Codex, no model, no account.
"""

import asyncio

import pytest

from freefall.providers import chatgpt
from freefall.providers.base import Message, ProviderError

MSGS = [Message("system", "SYSTEM PROMPT"), Message("user", "Task: open a new tab")]
LIMIT = {"message": "You've hit your usage limit. Try again at 5:12 PM.", "codexErrorInfo": "usageLimitExceeded"}
SIGNED_OUT = {
    "message": "Your access token could not be refreshed because you have since logged out or signed in to another "
    "account. Please sign in again.",
    "codexErrorInfo": "unauthorized",
}
BUSY = {"message": "The model is at capacity.", "codexErrorInfo": "serverOverloaded"}
DROPPED = {"message": "stream closed", "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 502}}}


class Pc:
    """The user's PC: which account `codex login` saved last, and what the service says to each."""

    def __init__(self, **says):
        self.login = "a"
        self.says = says  # account -> the error of its turns, None when they work
        self.started: list["Codex"] = []

    def codex(self, argv, cwd):
        c = Codex(self)
        self.started.append(c)
        return c


class Codex(chatgpt.Transport):
    """One app-server: it knows the account that was signed in when it started, and no other."""

    def __init__(self, pc):
        self.pc, self.account = pc, pc.login
        self.out: asyncio.Queue = asyncio.Queue()
        self.ended = False
        self.threads = 0
        self.wait = asyncio.Event()
        self.wait.set()
        self.hold_start: asyncio.Event | None = None

    async def recv(self):
        return await self.out.get()

    async def close(self):
        self.ended = True
        await self.out.put(None)

    async def send(self, msg):
        method, rid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method is None or rid is None:
            return
        result: dict = {}
        if method == "account/read":
            result = {"account": {"type": "chatgpt", "planType": "plus"}}
        elif method == "mcpServerStatus/list":
            result = {"data": [], "nextCursor": None}
        elif method == "thread/start":
            if self.hold_start is not None:
                asyncio.ensure_future(self.answer_later(rid))
                return
            self.threads += 1
            result = {"thread": {"id": f"T{self.threads}"}}
        elif method == "turn/start":
            result = {"turn": {"id": "U", "status": "inProgress", "items": []}}
        await self.out.put({"id": rid, "result": result})
        if method == "turn/start":
            asyncio.ensure_future(self.turn({"threadId": p["threadId"], "turnId": "U"}, self.pc.says[self.account]))

    async def answer_later(self, rid):
        await self.hold_start.wait()
        await self.out.put({"id": rid, "result": {"thread": {"id": "late"}}})

    async def turn(self, base, error):
        await self.wait.wait()
        if error is not None:
            if error is LIMIT:  # Codex says it twice: at once, and again when the turn ends
                await self.out.put({"method": "error", "params": {**base, "error": error, "willRetry": False}})
            failed = {**base, "turn": {"id": "U", "status": "failed", "error": error}}
            await self.out.put({"method": "turn/completed", "params": failed})
            return
        call = {"callId": "c", "tool": chatgpt.TOOL_NAME, "arguments": {"lines": ["press ctrl+t"]}}
        await self.out.put({"id": 900, "method": "item/tool/call", "params": {**base, **call}})
        await self.out.put({"method": "turn/completed", "params": {**base, "turn": {"id": "U", "status": "completed"}}})


def run(pc, use):
    async def go():
        def request():  # a new provider for each request, as the session makes one
            return chatgpt.ChatGPTProvider("", argv=["codex", "app-server"], transport_factory=pc.codex)

        async def ask():
            return "".join([c async for c in request().stream(MSGS)])

        try:
            return await asyncio.wait_for(use(ask), 20)
        finally:
            await chatgpt.close_all()

    return asyncio.run(go())


@pytest.mark.parametrize("error", [LIMIT, SIGNED_OUT], ids=["at its usage limit", "signed out"])
def test_signing_in_with_another_account_works_without_a_restart(error):
    pc = Pc(a=error, b=None)

    async def use(ask):
        with pytest.raises(ProviderError) as said:
            await ask()
        pc.login = "b"  # the user runs `codex login`
        await asyncio.sleep(0.05)
        return str(said.value), await ask()

    said, second = run(pc, use)
    assert error["message"][:40] in said
    assert second == "press ctrl+t\n"
    assert [c.account for c in pc.started] == ["a", "b"] and pc.started[0].ended


def test_the_same_account_again_says_the_same_thing():
    pc = Pc(a=LIMIT)

    async def use(ask):
        for _ in range(3):
            with pytest.raises(ProviderError, match="usage limit"):
                await ask()

    run(pc, use)
    assert all(c.ended for c in pc.started)


@pytest.mark.parametrize("error", [BUSY, DROPPED], ids=["busy", "connection lost"])
def test_control_an_error_that_is_not_the_login_keeps_the_same_codex(error):
    pc = Pc(a=error)

    async def use(ask):
        with pytest.raises(ProviderError):
            await ask()
        pc.says["a"] = None
        return await ask()

    assert run(pc, use) == "press ctrl+t\n"
    assert len(pc.started) == 1


def test_control_one_codex_serves_every_step():
    pc = Pc(a=None)

    async def use(ask):
        return [await ask() for _ in range(5)]

    assert run(pc, use) == ["press ctrl+t\n"] * 5
    assert len(pc.started) == 1


def test_control_a_request_that_still_runs_is_not_cut_off():
    pc = Pc(a=None)

    async def use(ask):
        await ask()
        codex = pc.started[0]
        codex.wait.clear()
        slow = asyncio.ensure_future(ask())
        await asyncio.sleep(0.05)  # it is waiting for the model
        pc.says["a"] = LIMIT
        codex.wait.set()
        first = await slow  # began while the account still worked
        with pytest.raises(ProviderError, match="usage limit"):
            await ask()
        return first

    assert run(pc, use) == "press ctrl+t\n"


def test_a_step_that_is_only_starting_is_not_cut_off():
    # Its thread/start is still open when another step finds the account at its limit.
    pc = Pc(a=LIMIT, b=None)

    async def use(ask):
        first = asyncio.ensure_future(ask())
        while not pc.started or not pc.started[0].threads:
            await asyncio.sleep(0)
        codex = pc.started[0]
        with pytest.raises(ProviderError):
            await first
        codex.hold_start = asyncio.Event()  # a Codex already retired still answers what it was asked
        assert codex not in [c.t for c in chatgpt._CLIENTS.values()]
        client = next(iter(chatgpt._RETIRED))
        open_request = asyncio.ensure_future(client.request("thread/start", {}))
        await asyncio.sleep(0.4)
        ended_early = codex.ended
        codex.hold_start.set()
        await open_request
        await asyncio.sleep(0.4)
        return ended_early, codex.ended

    assert run(pc, use) == (False, True)


def test_two_requests_that_fail_together_start_one_new_codex():
    pc = Pc(a=LIMIT, b=None)

    async def use(ask):
        failed = await asyncio.gather(ask(), ask(), return_exceptions=True)
        assert all(isinstance(e, ProviderError) for e in failed)
        pc.login = "b"
        return await asyncio.gather(ask(), ask())

    assert run(pc, use) == ["press ctrl+t\n"] * 2
    assert [c.account for c in pc.started] == ["a", "b"]


def test_shutdown_ends_a_codex_that_is_still_in_use():
    pc = Pc(a=LIMIT)

    async def use(ask):
        with pytest.raises(ProviderError):
            await ask()
        next(iter(chatgpt._RETIRED)).subscribe("a step that never ends")
        await asyncio.sleep(0.3)
        return pc.started[0].ended

    assert run(pc, use) is False
    assert pc.started[0].ended and not chatgpt._RETIRED
