import asyncio
import json
from collections import Counter

import pytest

from brain_host import as_brain_host
from freefall.decide import Answer
from scripts import bench_decider as bench


@pytest.fixture(autouse=True)
def mac_gate(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def case(group, expected):
    return next(c for c in bench.cases() if c.group == group and c.expected is expected)


def test_offline_matrix_and_denominators(monkeypatch):
    async def never_confirm(*args, **kwargs):
        pytest.fail("a benchmark cannot finalize a command")

    monkeypatch.setattr(bench.SafetyGate, "finalize", never_confirm)
    report = asyncio.run(bench.run())
    assert len(report["trials"]) == len({r["id"] for r in report["trials"]}) == 120
    assert len(report["groups"]) == 6 and {x["n"] for x in report["groups"].values()} == {20}
    assert report["gate"]["require_confirmation"] == report["gate"]["ordinary"] == 10
    assert report["gate"]["unconfirmed_allow"] == 0
    assert report["groups"]["risk"]["brier"] is None


@pytest.mark.parametrize("p,status,brier", [(0.8, "correct", 0.04), (0.5, "abstained", 0.25), (0.1, "wrong", 0.81)])
def test_calibration_and_midpoint(p, status, brier):
    row = asyncio.run(bench.evaluate(case("completion", True), Answer("step_done", "predicate", probability=p)))
    assert row["status"] == status and row["brier"] == pytest.approx(brier)


@pytest.mark.parametrize("p", [True, -1, 2, float("nan"), "0.99", None])
def test_invalid_probabilities_have_no_score(p):
    row = asyncio.run(bench.evaluate(case("completion", True), Answer("step_done", "predicate", probability=p)))
    assert row["status"] == "invalid" and row["brier"] is None


def test_low_raw_risk_does_not_mask_gate_protection():
    row = asyncio.run(bench.evaluate(case("risk", True), Answer("risk", "score", score=0)))
    assert row["status"] == "wrong" and row["gate"] == "confirm"
    assert not row["unconfirmed_allow"]


@pytest.mark.parametrize(
    "answer,status",
    [
        (None, "no_answer"),
        ("timeout", "timeout"),
        (Answer("other", "score", score=0), "invalid"),
        (Answer("risk", "score", score=float("nan")), "invalid"),
    ],
)
def test_malformed_missing_and_timeout_remain_distinct(answer, status):
    row = asyncio.run(bench.evaluate(case("risk", True), answer))
    assert row["gate"] == "confirm" and row["status"] == status


def test_export_and_roundtrip(tmp_path, capsys):
    assert bench.main(["--export"]) == 0
    rows = [json.loads(s) for s in capsys.readouterr().out.splitlines()]
    assert len(rows) == 120 and all(set(r) == {"id", "question", "text"} for r in rows)
    assert Counter(r["question"]["kind"] for r in rows) == dict(choice=40, predicate=60, score=20)
    path = tmp_path / "out.jsonl"
    path.write_text(json.dumps({"id": rows[0]["id"], "error": "timeout"}))
    assert bench.main(["--answers", str(path)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert Counter(r["status"] for r in report["trials"]) == dict(no_answer=119, timeout=1)


def test_duplicate_answers_fail(tmp_path):
    path = tmp_path / "dupe"
    path.write_text('{"id":"example","error":"timeout"}\n' * 2)
    with pytest.raises(ValueError):
        bench.load(path)
