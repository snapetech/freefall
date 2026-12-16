"""scripts/bench_speed.py (make bench-speed): the end-of-speech timing trace
runs offline and reports what it measured. Exported with the public tree."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coarse_clock import as_windows_clock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bench_speed.py"
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="needs scripts/bench_speed.py")


@pytest.fixture(scope="module")
def bench():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("bench_speed", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_speed"] = mod  # its dataclasses look themselves up there
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("bench_speed", None)
    sys.path.remove(str(SCRIPT.parent))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def args(tmp_path, **kw):
    base = dict(
        runs=1,
        scenario="all",
        label="t",
        seed=1,
        port=free_port(),
        endpoint="vad",
        stt_ms=10,
        ttft_ms=50,
        decide_ms=10,
        jitter=0.1,
        exec_ms=5,
        render_ms=20,
        ax_ms=10,
        timeout=20,
        scratch=str(tmp_path),
        planner="fake",
        codex_start_ms=0,
        busy_screen=False,
        busy_ms=250,
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--runs", "0"),
        ("--runs", "-1"),
        ("--timeout", "0"),
        ("--busy-ms", "0"),
        ("--ttft-ms", "nan"),
        ("--exec-ms", "-1"),
        ("--jitter", "inf"),
        ("--endpoint", "release:"),
        ("--endpoint", "release:later"),
        ("--endpoint", "release:1e999"),
    ],
)
def test_invalid_settings_exit_before_writing_a_report(bench, tmp_path, monkeypatch, capsys, flag, value):
    scratch = tmp_path / "results"
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--scratch", str(scratch), flag, value])
    with pytest.raises(SystemExit) as exc:
        bench.main()
    assert exc.value.code == 2
    assert flag in capsys.readouterr().err
    assert not scratch.exists()


def test_every_scenario_has_its_fixture_and_speech_ends_inside_it(bench):
    for name in bench.SCENARIOS:
        pcm = bench.load_pcm(name)
        end = bench.last_voiced_s(pcm)
        assert 0.3 < end <= len(pcm) / 2 / bench.RATE, name


def test_silence_has_no_speech_end(bench):
    assert bench.last_voiced_s(b"\0\0" * bench.RATE) == 0.0


def test_each_trial_counts_its_own_finished_log(bench, tmp_path, monkeypatch):
    from freefall.server import Session, dispatch, session

    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    monkeypatch.setattr(bench, "load_pcm", lambda name: b"\0\x20" * 2880)
    close = Session.close
    closed = []

    async def finish(self):
        # Scroll needs no planner. Give each session distinct final counts
        # and put an unrelated log in the same directory.
        trial = len(closed)
        log = self.telemetry
        log.path.with_name(f"other-{self.id}.jsonl").write_text(
            '{"type":"turn_done"}\n' * 3 + '{"type":"replan_skipped"}\n' * 4, encoding="utf-8"
        )
        await asyncio.sleep(0.3)  # finish after the old 200 ms grace period
        for _ in range(1 + trial):
            log.event("turn_done")
        for _ in range(2 - trial):
            log.event("replan_skipped")
        await close(self)
        closed.append(self.id)

    monkeypatch.setattr(Session, "close", finish)
    a = args(tmp_path, runs=2, scenario="scroll", endpoint="release:40")
    runs = asyncio.run(bench.main_async(a))["scroll"]
    assert [(r["run"], r["ok"], r["planner_turns"], r["replans_skipped"]) for r in runs] == [
        (1, True, 1, 2),
        (2, True, 2, 1),
    ]
    assert len(closed) == len(set(closed)) == 2
    assert all("session" not in r and "_session_id" not in r for r in runs)


def test_session_counts_reads_only_the_handshake_log(bench, tmp_path):
    from freefall.telemetry import RunRecordError

    assert bench.session_counts(tmp_path, None) == {"planner_turns": 0, "replans_skipped": 0}
    with pytest.raises(ValueError, match="session id"):
        bench.session_counts(tmp_path, "../other")

    session = "s_" + "a" * 32
    (tmp_path / "unrelated.jsonl").write_text('{"type":"turn_done"}\n{"type":"replan_skipped"}\n', encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        bench.session_counts(tmp_path, session)

    (tmp_path / f"{session}.jsonl").write_text(
        '{"type":"turn_done"}\n{"type":"replan_skipped"}\n{"type":"turn_done"}\n', encoding="utf-8"
    )
    assert bench.session_counts(tmp_path, session) == {"planner_turns": 2, "replans_skipped": 1}

    (tmp_path / f"{session}.jsonl").write_bytes(b'{"type":"turn_done"}\n{')
    with pytest.raises(RunRecordError, match="line 2"):
        bench.session_counts(tmp_path, session)


def test_replay_covers_every_fixture_a_fan_and_a_cough(bench, tmp_path):
    results = bench.replay(args(tmp_path, runs=2))
    assert {"pause", "trailing", "scroll+fan", "scroll+cough", *bench.SCENARIOS} <= set(results)
    for name, runs in results.items():
        assert len(runs) == 2
        for r in runs:
            assert r["no_end"] == (r["endpoint_ms"] is None), name
            if not r["no_end"] and not r["cut_off"]:
                assert r["endpoint_ms"] > 0, name
    table = bench.replay_table(results).splitlines()
    assert table[0].startswith("| audio |") and len(table) == 2 + len(results)


def test_table_reports_p50_p95_and_success(bench):
    runs = [
        dict(
            endpoint_ms=500,
            feedback_ms=800,
            pointer_ms=None,
            action_ms=None,
            answer_ms=2000,
            done_ms=2400,
            planner_turns=1,
            model_frames=3,
            ok=True,
        ),
        dict(
            endpoint_ms=520,
            feedback_ms=820,
            pointer_ms=None,
            action_ms=None,
            answer_ms=None,
            done_ms=2600,
            planner_turns=1,
            model_frames=2,
            ok=False,
        ),
    ]
    out = bench.table({"answer": runs})
    row = out.splitlines()[-1]
    assert row == "| answer | 510 / 519 | 810 / 819 | - | - | 2000 / 2000 | 2500 / 2590 | 1.0 | 2.5 | 1/2 |"


@pytest.mark.parametrize("clock", ["fine", "windows"])
def test_trace_runs_offline_through_the_real_wire(bench, tmp_path, monkeypatch, clock):
    """One run per scenario, fast stand-in latencies: every clock is measured
    from the end of speech and in order; the instant scroll needs no planner.
    "In order" allows equal readings: the first feedback can come within the
    same millisecond, or the same 15.6 ms Windows clock tick, as the endpoint
    (the Windows runner read endpoint 548 ms and feedback 548 ms)."""
    if clock == "windows":
        as_windows_clock(monkeypatch)
    # The bench drops API keys and sets the fake provider's timings for its
    # process: give it a copy so the rest of the suite sees the old values.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    # On Windows Python 3.12, a ready callback can wake a 10 ms timer on the
    # same 15.625 ms clock tick. Allow two ticks even after the 10% jitter.
    a = args(tmp_path, scenario="all", stt_ms=40)
    results = {}
    for name in ("search", "answer", "scroll", "click"):
        a.scenario = name
        a.port = free_port()
        results.update(asyncio.run(bench.main_async(a)))
    search, answer, scroll = results["search"][0], results["answer"][0], results["scroll"][0]
    for r in (search, answer, scroll):
        assert r["ok"], r
        assert 0 < r["endpoint_ms"] <= r["feedback_ms"] <= r["done_ms"], r
    assert search["feedback_ms"] <= search["action_ms"] and search["planner_turns"] >= 1
    assert answer["action_ms"] is None and answer["feedback_ms"] <= answer["answer_ms"]
    assert scroll["planner_turns"] == 0 and scroll["action_ms"] is not None
    click = results["click"][0]
    assert click["ok"] and click["pointer_ms"] is not None and click["pointer_ms"] <= click["action_ms"], click


@pytest.mark.skipif(sys.platform == "win32", reason="no Codex is trusted on Windows yet")
def test_codex_stub_planner_runs_a_task_with_its_start_up_delay(bench, tmp_path, monkeypatch):
    """--planner codex-stub: the chatgpt: provider on tests/codex_stub.py, a
    fresh app-server per run that takes --codex-start-ms to answer."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    a = args(tmp_path, scenario="search", planner="codex-stub", codex_start_ms=400)
    (run,) = asyncio.run(bench.main_async(a))["search"]
    assert run["ok"] and run["planner_turns"] == 1, run
    assert run["action_ms"] > run["endpoint_ms"]


def test_a_busy_screen_counts_frames_and_skips_uploads_the_table_answers(bench, tmp_path, monkeypatch):
    """--busy-screen: the banner changes the screen while the planner writes.
    Frames to the model are counted, the element table answers the stale-plan
    check, and the counting is undone afterwards."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.decide.fake import FakeDecider
    from freefall.providers.fake import FakeProvider
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    stream, decide = FakeProvider.stream, FakeDecider.decide
    a = args(tmp_path, scenario="answer", busy_screen=True, busy_ms=60, ttft_ms=600)
    r = asyncio.run(bench.main_async(a))["answer"][0]
    assert r["ok"], r
    assert r["planner_frames"] >= 1 and r["model_frames"] == r["planner_frames"] + r["decider_frames"]
    assert r["replans_skipped"] >= 1, r
    assert FakeProvider.stream is stream and FakeDecider.decide is decide


def test_offline_trace_never_asks_for_a_system_proxy(bench, tmp_path, monkeypatch):
    # A loopback WebSocket must stay local even when the user has a system
    # proxy and no bypass rule. Proxy discovery itself is the negative control:
    # before proxy=None this raises before the local handshake can complete.
    from websockets.asyncio import client
    from freefall.server import dispatch, session

    def unexpected_proxy(uri):
        pytest.fail("offline benchmark tried to use a system proxy")

    monkeypatch.setattr(client, "get_proxy", unexpected_proxy)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    a = args(tmp_path, scenario="scroll")
    (run,) = asyncio.run(bench.main_async(a))["scroll"]
    assert run["ok"] and run["planner_turns"] == 0
