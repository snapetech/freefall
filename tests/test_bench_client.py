"""A failed bench client start must not leak the log file or the child."""

import asyncio
import gc
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from freefall.bench_live import Bench
from freefall.config import Config


class _Hub:
    sessions: set = set()


def test_client_up_closes_the_log_and_reaps_the_child_when_it_never_connects(tmp_path, monkeypatch):
    if sys.platform == "win32":
        fake = tmp_path / "freefall.cmd"
        fake.write_text("@exit /b 3\r\n", encoding="utf-8")
    else:
        fake = tmp_path / "freefall"
        fake.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
        fake.chmod(0o755)
    bench = Bench(Config(), freefall=fake, fixture=tmp_path, out_dir=tmp_path)
    bench.hub = _Hub()

    opened = []
    real_open = Path.open

    def tracking_open(self, *args, **kwargs):
        fh = real_open(self, *args, **kwargs)
        opened.append(fh)
        return fh

    monkeypatch.setattr(Path, "open", tracking_open)

    procs = []
    real_exec = asyncio.create_subprocess_exec

    async def tracking_exec(*args, **kwargs):
        proc = await real_exec(*args, **kwargs)
        procs.append(proc)
        return proc

    async def fast_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracking_exec)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    async def scenario():
        with pytest.raises(RuntimeError):
            await bench.client_up(tmp_path / "client.log")

    asyncio.run(scenario())
    assert opened and all(fh.closed for fh in opened)
    assert procs and procs[0].returncode is not None


class _Proc:
    returncode = None

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


def _bench(tmp_path):
    bench = Bench(Config(), freefall=tmp_path / "freefall", fixture=tmp_path, out_dir=tmp_path)
    bench.hub, bench.port = _Hub(), 0
    bench.hub.sessions = set()
    return bench


async def _until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def test_client_up_opens_closes_and_reads_the_log_off_the_loop(tmp_path, monkeypatch):
    ran_on = {}
    real_open, real_read = Path.open, Path.read_text

    def tracking_open(self, mode="r", *args, **kwargs):
        fh = real_open(self, mode, *args, **kwargs)
        if mode == "w":
            ran_on["open"] = threading.get_ident()
            real_close = fh.close

            def close():
                ran_on["close"] = threading.get_ident()
                real_close()

            fh.close = close
        return fh

    def tracking_read(self, *args, **kwargs):
        ran_on["read"] = threading.get_ident()
        return real_read(self, *args, **kwargs)

    async def fake_exec(*_args, stdout, **_kwargs):
        stdout.write("no capturable window\n")
        return _Proc()

    async def fast_sleep(_seconds):
        return None

    monkeypatch.setattr(Path, "open", tracking_open)
    monkeypatch.setattr(Path, "read_text", tracking_read)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    # The message is only on disk once the log is closed, so this also checks the order.
    with pytest.raises(RuntimeError, match="not on screen"):
        asyncio.run(_bench(tmp_path).client_up(tmp_path / "client.log"))
    assert set(ran_on) == {"open", "close", "read"}
    assert threading.get_ident() not in ran_on.values()


@pytest.mark.parametrize("cancels", [1, 2])
@pytest.mark.parametrize("loop_ends_first", [False, True])
@pytest.mark.parametrize("open_fails", [False, True])
def test_cancelled_client_up_leaves_no_log_open(tmp_path, monkeypatch, cancels, loop_ends_first, open_fails):
    """The open finishes in its thread after client_up was cancelled."""
    entered, release = threading.Event(), threading.Event()
    opened, started, unhandled = [], [], []
    real_open = Path.open

    def blocked_open(self, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        if open_fails:
            opened.append(None)
            raise PermissionError("locked")
        opened.append(real_open(self, *args, **kwargs))
        return opened[-1]

    async def fake_exec(*args, **_kwargs):
        started.append(args)
        return _Proc()

    monkeypatch.setattr(Path, "open", blocked_open)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    async def scenario():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unhandled.append(context))
        task = asyncio.create_task(_bench(tmp_path).client_up(tmp_path / "client.log"))
        await _until(entered.is_set)
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await task
        if loop_ends_first:  # Ctrl-C: asyncio.run cancels every task, then waits for the threads
            threading.Timer(0.1, release.set).start()
            return
        release.set()
        await _until(lambda: opened and (open_fails or opened[0].closed))

    try:
        asyncio.run(scenario())
        gc.collect()  # an exception nobody retrieved is reported when its future goes away
        assert len(opened) == 1 and (open_fails or opened[0].closed)
        assert started == [] and unhandled == []
    finally:
        release.set()
        for fh in filter(None, opened):
            fh.close()


@pytest.mark.parametrize("cancels", [1, 2])
@pytest.mark.parametrize("close_fails", [False, True])
def test_late_log_is_closed_off_the_loop(tmp_path, monkeypatch, cancels, close_fails):
    """client_up has already returned, so a failed close goes to the loop's handler."""
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    closed_on, unhandled = [], []
    real_open = Path.open

    def blocked_open(self, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        fh = real_open(self, *args, **kwargs)
        real_close = fh.close

        def close():
            closed_on.append(threading.get_ident())
            real_close()
            closed.set()
            if close_fails:
                raise OSError("disk full")

        fh.close = close
        return fh

    monkeypatch.setattr(Path, "open", blocked_open)

    async def scenario():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unhandled.append(context["exception"]))
        task = asyncio.create_task(_bench(tmp_path).client_up(tmp_path / "client.log"))
        await _until(entered.is_set)
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await _until(closed.is_set)

    try:
        asyncio.run(scenario())
    finally:
        release.set()
    gc.collect()  # an exception nobody retrieved is reported when its future goes away
    assert [str(error) for error in unhandled] == (["disk full"] if close_fails else [])
    assert len(closed_on) == 1 and closed_on[0] != threading.get_ident()


def test_cancelled_client_up_closes_the_log_when_every_thread_is_busy(tmp_path, monkeypatch):
    """A second cancel must not drop a close that is still waiting for a thread."""
    release = threading.Event()
    handles = []

    async def fake_exec(*_args, stdout, **_kwargs):
        handles.append(stdout)
        asyncio.get_running_loop().run_in_executor(None, release.wait, 5)
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    async def scenario():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        task = asyncio.create_task(_bench(tmp_path).client_up(tmp_path / "client.log"))
        await _until(lambda: handles)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()  # its close is queued behind the busy thread
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()

    try:
        asyncio.run(scenario())
        assert handles[0].closed
    finally:
        release.set()
        for fh in handles:
            fh.close()


def test_connected_client_up_hands_over_an_open_log(tmp_path, monkeypatch):
    class Session:
        class ring:
            @staticmethod
            async def wait_first(_timeout):
                return True

    bench, session = _bench(tmp_path), Session()

    async def fake_exec(*_args, **_kwargs):
        bench.hub.sessions.add(session)
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    proc, got, fh = asyncio.run(bench.client_up(tmp_path / "client.log"))
    try:
        assert got is session and proc.returncode is None and not fh.closed
    finally:
        fh.close()
