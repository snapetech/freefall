"""MCP screen reads cannot outlive the app connection that supplied them."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.config import Config
from freefall.server.session import Session
from freefall.types import Frame

QUESTION = {"name": "q", "kind": "predicate", "instructions": "Is a dialog open?"}


def remote_session():
    return Session(Config(decider="fake"), ws=AsyncMock())


def fake_decider(monkeypatch, decide):
    decider = AsyncMock()
    decider.decide.side_effect = decide
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: decider)
    return decider


@pytest.mark.parametrize("op", ["observe", "decide"])
def test_disconnect_cancels_and_awaits_a_pending_screen_read(monkeypatch, op):
    async def run():
        started = asyncio.Event()
        finished = asyncio.Event()

        async def wait(*args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                finished.set()

        session = remote_session()
        if op == "observe":
            session.ring.wait_first = AsyncMock(side_effect=wait)
        else:
            fake_decider(monkeypatch, wait)

        args = {"questions": [QUESTION]} if op == "decide" else {}
        pending = asyncio.create_task(session.call(op, **args))
        await started.wait()
        session.ws.send.reset_mock()

        await session.close()

        assert finished.is_set()
        with pytest.raises(ValueError, match="app disconnected"):
            await pending
        session.ws.send.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_close_waits_for_read_cleanup_before_closing_session_resources(monkeypatch):
    async def run():
        started = asyncio.Event()
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        resources_closed = asyncio.Event()

        async def decide(*args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cleanup_started.set()
                await release_cleanup.wait()
                return []

        fake_decider(monkeypatch, decide)
        session = remote_session()
        session.capture = SimpleNamespace(stop=Mock())
        real_tasks_close = session.tasks.close

        def close_tasks():
            resources_closed.set()
            real_tasks_close()

        session.tasks.close = close_tasks
        pending = asyncio.create_task(session.call("decide", questions=[QUESTION]))
        await started.wait()

        try:
            closing = asyncio.create_task(session.close())
            await cleanup_started.wait()
            assert not resources_closed.is_set()
            assert not session.capture.stop.called

            release_cleanup.set()
            await closing

            assert resources_closed.is_set()
            session.capture.stop.assert_called_once()
            with pytest.raises(ValueError, match="app disconnected"):
                await pending
        finally:
            release_cleanup.set()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_cancelling_close_waits_for_read_cleanup_then_runs_resource_cleanup(monkeypatch):
    async def run():
        read_started = asyncio.Event()
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        events = []

        async def decide(*args, **kwargs):
            read_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cleanup_started.set()
                await release_cleanup.wait()
                events.append("read cleanup finished")
                return []

        fake_decider(monkeypatch, decide)
        session = remote_session()
        session.capture = SimpleNamespace(stop=Mock(side_effect=lambda: events.append("capture closed")))
        real_tasks_close = session.tasks.close

        def close_tasks():
            events.append("TaskStore closed")
            real_tasks_close()

        session.tasks.close = close_tasks
        pending = asyncio.create_task(session.call("decide", questions=[QUESTION]))
        await read_started.wait()

        try:
            closing = asyncio.create_task(session.close())
            await cleanup_started.wait()
            await asyncio.sleep(0)
            assert not closing.done()
            assert events == []

            closing.cancel()
            await asyncio.sleep(0)

            assert not closing.done()
            assert events == []

            release_cleanup.set()
            with pytest.raises(asyncio.CancelledError):
                await closing

            with pytest.raises(ValueError, match="app disconnected"):
                await pending
            assert events == ["read cleanup finished", "capture closed", "TaskStore closed"]
        finally:
            release_cleanup.set()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_a_late_frame_after_disconnect_is_reported_as_disconnected():
    async def run():
        session = remote_session()
        started = asyncio.Event()
        original_wait_first = session.ring.wait_first

        async def wait_first(*args, **kwargs):
            started.set()
            return await original_wait_first(*args, **kwargs)

        session.ring.wait_first = AsyncMock(side_effect=wait_first)
        pending = asyncio.create_task(session.call("observe"))
        await started.wait()

        # Closing closes the task store. A frame that arrives afterwards must
        # not revive the parked observer and query the closed SQLite database.
        await session.close()
        session.ring.push(Frame(b"jpeg", 64, 40, session.clock.now()), seq=42)

        with pytest.raises(ValueError, match="app disconnected"):
            await pending

    asyncio.run(asyncio.wait_for(run(), 3))


def test_observe_after_close_rejects_before_accessing_the_closed_task_store():
    async def run():
        session = remote_session()
        session.tasks.list = Mock(side_effect=AssertionError("closed TaskStore touched"))

        await session.close()

        with pytest.raises(ValueError, match="app disconnected"):
            await session.call("observe")
        session.tasks.list.assert_not_called()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_close_cancellation_cleanup_error_is_reported_as_disconnected(monkeypatch):
    async def run():
        started = asyncio.Event()

        async def decide(*args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError as exc:
                raise RuntimeError("read cleanup failed") from exc

        fake_decider(monkeypatch, decide)
        session = remote_session()
        pending = asyncio.create_task(session.call("decide", questions=[QUESTION]))
        await started.wait()

        await session.close()

        with pytest.raises(ValueError, match="app disconnected"):
            await pending

    asyncio.run(asyncio.wait_for(run(), 3))


def test_late_decision_after_disconnect_is_not_returned_or_labelled(monkeypatch):
    async def run():
        started = asyncio.Event()

        async def late_decide(*args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                # Model cleanup can finish after cancellation. Its answer is
                # late, and its label must not reach the closed app socket.
                await asyncio.sleep(0)
                return []

        fake_decider(monkeypatch, late_decide)
        session = remote_session()
        pending = asyncio.create_task(session.call("decide", questions=[QUESTION]))
        await started.wait()
        session.ws.send.reset_mock()
        session.held.add("shift")

        await session.close()

        with pytest.raises(ValueError, match="app disconnected"):
            await pending
        assert session.status == "Listening"
        assert not session.held
        session.ws.send.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_an_answer_completed_before_disconnect_still_reaches_its_caller(monkeypatch):
    async def run():
        session = remote_session()
        session.status = "Working"  # no label cleanup around this completed answer
        closing = None

        async def decide(*args, **kwargs):
            nonlocal closing
            # The answer is ready now. The socket closes on the next loop turn.
            closing = asyncio.create_task(session.close())
            return []

        fake_decider(monkeypatch, decide)

        assert await session.call("decide", questions=[QUESTION]) == []
        await closing

    asyncio.run(asyncio.wait_for(run(), 3))


def test_an_independent_read_error_completed_before_disconnect_is_preserved(monkeypatch):
    async def run():
        session = remote_session()
        closing = None

        async def decide(*args, **kwargs):
            nonlocal closing
            closing = asyncio.create_task(session.close())
            raise RuntimeError("read failed")

        fake_decider(monkeypatch, decide)

        with pytest.raises(RuntimeError, match="read failed"):
            await session.call("decide", questions=[QUESTION])
        await closing

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("cleanup", ["suppressed", "masked"])
def test_a_callers_own_cancellation_still_propagates(monkeypatch, cleanup):
    async def run():
        started = asyncio.Event()

        async def decide(*args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                if cleanup == "masked":
                    raise RuntimeError("read cleanup failed") from None
                return []  # Even a cancellation-swallowing read must not hide it.

        fake_decider(monkeypatch, decide)
        session = remote_session()
        pending = asyncio.create_task(session.call("decide", questions=[QUESTION]))
        await started.wait()

        try:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert not session.closing
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_cancelling_one_observer_keeps_the_next_frame_for_the_other():
    async def run():
        session = remote_session()
        both_started = asyncio.Event()
        original_wait_first = session.ring.wait_first
        calls = 0

        async def wait_first(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                both_started.set()
            return await original_wait_first(*args, **kwargs)

        session.ring.wait_first = AsyncMock(side_effect=wait_first)
        first = asyncio.create_task(session.call("observe"))
        second = asyncio.create_task(session.call("observe"))
        await both_started.wait()

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        session.ring.push(Frame(b"jpeg", 64, 40, session.clock.now()), seq=42)
        assert (await second)["seq"] == 42
        assert (await session.call("observe"))["seq"] == 42

        await session.close()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_a_local_read_is_not_cancelled_by_session_close(monkeypatch):
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def decide(*args, **kwargs):
            started.set()
            await release.wait()
            return []

        fake_decider(monkeypatch, decide)
        session = Session(Config(decider="fake"))
        session.capture = SimpleNamespace(stop=Mock())
        session.ring.push(Frame(b"jpeg", 64, 40, session.clock.now()))
        pending = asyncio.create_task(session.call("decide", questions=[QUESTION]))
        await started.wait()

        await session.close()
        assert not pending.done()

        release.set()
        assert await pending == []

    asyncio.run(asyncio.wait_for(run(), 3))


def test_labels_after_close_update_state_without_emitting():
    async def run():
        session = remote_session()
        session.status = "Thinking"
        session.held.add("shift")

        await session.close()
        await session.label("Listening")

        assert session.status == "Listening"
        assert not session.held
        session.ws.send.assert_not_awaited()

    asyncio.run(asyncio.wait_for(run(), 3))
