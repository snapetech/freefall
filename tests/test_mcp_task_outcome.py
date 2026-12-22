"""MCP task status: how a task ended (public #1164), and task ids that never
answer for another task (public #1159).

#1164: a run that ends on a question to the user ("asked", #94) leaves the
task "done", like a finished one, so an MCP client could not tell "Freefall
needs your answer" from "Freefall finished". The MCP read paths now add an
`outcome`; state, notes and ids are unchanged, and the app's task.updated
schema stays as it is.

#1159 / public #1178 review (Theskr142): TaskStore.add made the active task
queued before asking for the new id, so an id that failed left it queued in
an open transaction the next write committed. The id now comes first, and
both changes go in one transaction.

Offline: a Session with a fake run, no app, model, capture or input.
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.brain import RunResult
from freefall.config import Config
from freefall.server import Hub
from freefall.server.session import Session
from freefall.tasks import TaskStore


def finish(session, task, status, summary):
    async def run_once(_):
        return RunResult(status, summary=summary, turns=1)

    brain = SimpleNamespace(run=run_once, cfg=SimpleNamespace(guide=False), said=[])
    return session.plan(brain, task)


def with_session(body):
    async def run():
        session = Session(Config())
        session.emit = AsyncMock()
        try:
            await body(session)
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "status, summary, outcome, state",
    [
        ("asked", "Which folder?", "needs_input", "done"),
        ("done", "Which folder?", "completed", "done"),  # same summary: only the outcome differs
        ("failed", "it broke", "stopped", "stopped"),
    ],
)
def test_the_mcp_status_says_how_a_task_ended(status, summary, outcome, state):
    async def body(session):
        task = session.tasks.add("Prepare a draft", activate=True)
        session.current = task.id
        await finish(session, task, status, summary)
        for got in (await session.call("task_status", id=task.id), (await session.call("tasks"))[0]):
            assert got["outcome"] == outcome and got["state"] == state and got["task_id"] == task.id
        # The app's task.updated is unchanged: no outcome there.
        assert "outcome" not in session.describe(session.tasks.get(task.id))

    with_session(body)


def test_a_running_or_queued_task_has_no_outcome_yet():
    async def body(session):
        a = session.tasks.add("first", activate=True)
        b = session.tasks.add("second")
        assert (await session.call("task_status", id=a.id))["outcome"] is None
        assert (await session.call("task_status", id=b.id))["outcome"] is None

    with_session(body)


@pytest.mark.parametrize("event", ["task.finish", "task.dismiss"])
def test_the_user_closing_an_asked_task_ends_needs_input(event):
    async def body(session):
        task = session.tasks.add("Prepare a draft", activate=True)
        session.current = task.id
        await finish(session, task, "asked", "Which folder?")
        assert (await session.call("task_status", id=task.id))["outcome"] == "needs_input"
        session.current = None
        await session.receive(json.dumps({"type": event, "data": {"task_id": task.id}}))
        expected = "completed" if event == "task.finish" else "stopped"
        assert (await session.call("task_status", id=task.id))["outcome"] == expected

    with_session(body)


@pytest.mark.parametrize("read", ["tasks", "local", "app", "app-during-completion"])
def test_app_task_reads_do_not_cancel_a_local_dry_run(monkeypatch, read):
    from mcp.shared.memory import create_connected_server_and_client_session

    from freefall import mcp, server
    from ws_test_server import socket_dir

    async def run():
        cfg = Config(provider="fake", decider="fake")
        hub = Hub(cfg)
        bridge = mcp.Bridge()
        bridge.local = local = Session(cfg)
        local.capture = Mock()  # never start screen capture
        started, release = asyncio.Event(), asyncio.Event()

        async def plan(_):
            started.set()
            await release.wait()
            return RunResult("done", summary="draft ready", turns=1)

        local.brain = Mock(return_value=SimpleNamespace(run=plan, cfg=SimpleNamespace(guide=False), said=[]))
        app = Session(cfg, task_ids=hub.task_ids)
        if read == "app-during-completion":
            app_call = app.call

            async def delayed_reply(op, **args):
                release.set()
                await local.job
                return await app_call(op, **args)

            app.call = delayed_reply
        try:
            with socket_dir() as tmp:
                path = Path(tmp) / "control"
                if sys.platform == "win32":
                    control = await server._start_windows_control(hub, path)
                else:
                    control = await asyncio.start_unix_server(hub.control, str(path))
                monkeypatch.setattr(mcp, "socket_path", lambda _port: path)
                async with control, create_connected_server_and_client_session(mcp.build(bridge)) as client:
                    result = await client.call_tool("freefall_run_task", {"text": "Prepare a draft"})
                    assert not result.isError
                    task_id = json.loads(result.content[0].text)["task_id"]
                    await started.wait()
                    hub.sessions.add(app)
                    if read == "tasks":
                        result = await client.call_tool("freefall_tasks", {})
                        assert "Prepare a draft" in result.content[0].text
                    else:
                        key = task_id if read == "local" else app.tasks.add("app task").id
                        result = await client.call_tool("freefall_task_status", {"id": key})
                        assert not result.isError and json.loads(result.content[0].text)["task_id"] == key
                    if read != "app-during-completion":
                        assert not local.job.done()
                        release.set()
                    await local.job
                    result = await client.call_tool("freefall_task_status", {"id": task_id})
                    assert not result.isError and json.loads(result.content[0].text)["outcome"] == "completed"
                    assert await bridge.call("tasks") == await app.call("tasks")
                    assert bridge.local is None
                    local.capture.stop.assert_called_once()
        finally:
            await bridge.close()
            await app.close()

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("op", ["tasks", "task_status"])
@pytest.mark.parametrize("existing", [False, True])
def test_delayed_app_read_cannot_discard_a_newer_local_result(monkeypatch, op, existing):
    from freefall import mcp

    async def run():
        bridge = mcp.Bridge()
        local = Session(Config(provider="fake", decider="fake"))
        if existing:
            bridge.local = local

        # Hold a successful reply from the old app while a local run starts
        # and finishes, either in a new session or in the existing idle one.
        waiting, release = asyncio.Event(), asyncio.Event()
        value = [] if op == "tasks" else {"task_id": 42}

        async def reply():
            waiting.set()
            await release.wait()
            return json.dumps({"value": value}).encode()

        reader = SimpleNamespace(readline=reply)
        writer = Mock(drain=AsyncMock())
        if sys.platform == "win32":
            monkeypatch.setattr(bridge, "_open_windows", AsyncMock(return_value=(reader, writer, None)))
        else:
            monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer)))

        async with asyncio.TaskGroup() as group:
            request = group.create_task(bridge.call(op, **({"id": 42} if op == "task_status" else {})))
            await waiting.wait()
            bridge.local = local
            task = local.tasks.add("Prepare a draft", activate=True)
            local.current = task.id
            local.job = group.create_task(finish(local, task, "done", "draft ready"))
            await local.job
            release.set()
        assert request.result() == value
        assert bridge.local is local
        assert (await bridge.call("task_status", id=task.id))["outcome"] == "completed"
        await bridge.close()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_an_unknown_id_is_an_error_never_another_task():
    async def body(session):
        task = session.tasks.add("mine", activate=True)
        with pytest.raises(ValueError, match="unknown task"):
            await session.call("task_status", id=task.id + 1)

    with_session(body)


# ------------------------------------------------ TaskStore.add ordering


def failing_id():
    raise PermissionError("the counter file is open in another process")


def test_a_failed_id_leaves_the_active_task_and_database_unchanged():
    store = TaskStore()
    a = store.add("A", activate=True)
    store.next_id = failing_id
    with pytest.raises(PermissionError):
        store.add("B", activate=True)
    assert store.active().id == a.id and store.get(a.id).status == "active"
    assert not store.db.in_transaction
    assert [t.title for t in store.list()] == ["A"]  # B was never created
    # A later note still goes to A, and is committed with A still active.
    store.note("still here")
    assert store.notes(a.id) == ["still here"]
    assert store.get(a.id).status == "active"


def test_adding_a_second_task_without_activating_leaves_the_first_alone():
    store = TaskStore()
    a = store.add("A", activate=True)
    b = store.add("B")
    assert store.get(a.id).status == "active" and store.get(b.id).status == "queued"


def test_activating_a_second_task_queues_the_first_in_one_step():
    store = TaskStore()
    a = store.add("A", activate=True)
    b = store.add("B", activate=True)
    assert store.get(a.id).status == "queued" and store.get(b.id).status == "active"
    assert not store.db.in_transaction


# ------------------------------------------------ ids never 0


def test_a_zero_random_block_still_starts_ids_at_one(monkeypatch):
    import freefall.server as server

    monkeypatch.setattr(server, "_PROCESS_TASK_BASE", 0)
    monkeypatch.setattr(server, "_HUB_TASK_BLOCKS", iter([0]))
    hub = Hub(Config())
    assert hub.task_ids() == 1
