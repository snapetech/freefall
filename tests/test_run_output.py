"""A dry run must work when Windows redirects stdout to a legacy code page."""

from contextlib import redirect_stdout
from io import BytesIO, TextIOWrapper
from types import SimpleNamespace

import pytest

from freefall import cli, providers
from freefall.act import backend
from freefall.act.quartz import DryRunBackend
from freefall.brain import Printer
from freefall.capture import backends, displays
from freefall.capture.capturer import Capturer
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.telemetry import read_run
from freefall.types import DisplayGeometry, Frame

TEXT = "café 中🙂"


def test_printer_escapes_for_a_stream_with_no_encoding():
    buf = BytesIO()
    with TextIOWrapper(buf, encoding="ascii") as out:
        stream = SimpleNamespace(write=out.write, flush=out.flush, encoding=None)
        Printer(SessionClock(), out=stream).raw("中")
        assert buf.getvalue().splitlines() == [rb"\u4e2d"]


@pytest.mark.parametrize(
    "encoding, task, typed, reply, folder",
    [
        ("cp1252", TEXT, "sample", "ok", "runs"),
        ("cp1252", "demo", TEXT, "ok", "runs"),
        ("cp1252", "demo", "sample", TEXT, "runs"),
        ("cp1252", "demo", "sample", "ok", TEXT),
        ("utf-8", TEXT, TEXT, TEXT, TEXT),
    ],
    ids=["task", "command", "reply", "log-path", "utf8"],
)
def test_redirected_run_output(monkeypatch, tmp_path, encoding, task, typed, reply, folder):
    display = DisplayGeometry(1, 0, 0, 640, 480)
    runs = tmp_path / folder
    cfg = Config(provider="fake:demo", decider="local", data_dir=str(tmp_path), runs_dir=str(runs))
    provider = FakeProvider(script=f'type "{typed}"\ndone "{reply}"\n')
    recorder = DryRunBackend()
    monkeypatch.setattr(cli, "load_config", lambda *_: cfg)
    monkeypatch.setattr(providers, "get_provider", lambda *_: provider)
    monkeypatch.setattr(displays, "pick_display", lambda *_: display)
    monkeypatch.setattr(displays, "cursor_position", lambda: (10, 10))
    monkeypatch.setattr(backends, "make_backend", lambda *_: SimpleNamespace(name="test"))
    monkeypatch.setattr(Capturer, "start", lambda c: c.ring.push(Frame(b"test", 640, 480, 0, display=display)))
    monkeypatch.setattr(backend, "make_input_backend", lambda _: recorder)

    buf = BytesIO()
    with TextIOWrapper(buf, encoding=encoding, write_through=True) as out, redirect_stdout(out):
        assert cli.main(["run", "--text", task, "--no-tap"]) == 0
        assert out.encoding == encoding and out.errors == "strict"
        output = buf.getvalue().decode(encoding)

    def shown(value):
        return "café " + r"\u4e2d\U0001f642" if encoding == "cp1252" and value == TEXT else value

    progress, report = output.split("Per-action clocks")
    assert f"task: {shown(task)}" in progress and "result: done" in progress
    assert f'type "{shown(typed)}"' in report
    assert f'done "{shown(reply)}"' in report
    assert shown(folder) in report.split("log: ")[1]
    assert task in provider.calls[0]["messages"][1].content
    assert [e.text for e in recorder.posted] == [typed]
    events = read_run(next(runs.glob("*.jsonl")))
    assert not any(e["type"] == "provider_error" for e in events)
    assert any(e["type"] == "timing" and e["command"] == f'type "{typed}"' for e in events)
    assert [e["summary"] for e in events if e["type"] == "run_done"] == [reply]
