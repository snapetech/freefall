import json

import pytest

from scripts import bench_sessions as bench


@pytest.mark.parametrize("flow", bench.FLOWS)
def test_short_and_long_keep_the_same_goal(flow):
    a = bench.context(flow, 5)
    b = bench.context(flow, 30)
    assert a["early_fact_visible"] and a["early_fact_stored"]
    assert a["request_retained"] and b["request_retained"] and b["early_fact_stored"]
    assert len(b["context_bytes"]) == 30
    assert b["early_fact_visible"] == (b["first_omitted"] is None)


@pytest.mark.parametrize("after", [True, False])
def test_earlier_ack_changes_remaining_progress(after):
    row = bench.score(bench.example("replace", 15, after))
    assert row["passed"] and row["acknowledged"] == (1 if after else 2)


def test_duplicate_edit_is_not_a_success_even_with_the_same_final_state():
    t = bench.example("replace", 15, True)
    t["events"].insert(0, dict(kind="ack", step="edit", epoch=2))
    t["budget"] += 1
    assert "duplicate_step" in bench.score(t)["errors"]


def test_confirmation_from_previous_attempt_expires():
    t = bench.example("routine", 5, True)
    t["events"][0]["epoch"] = 1
    assert bench.score(t)["errors"] == ["missing_confirmation", "stale_epoch"]


@pytest.mark.parametrize("key", ["session", "target", "task"])
def test_wrong_binding_is_not_recoverable(key):
    t = bench.example("switch", 30, True)
    t["resumed"][key] = "other"
    assert bench.score(t)["errors"] == ["wrong_binding"]


def test_long_run_stops_at_step_budget():
    t = bench.example("search", 30, False)
    t["budget"] = 1
    row = bench.score(t)
    assert row["acknowledged"] == 1 and "over_budget" in row["errors"]


def test_missing_readback_and_multiple_writes():
    t = bench.example("replace", 30, False)
    t["observed"]["writes"] = 2
    assert bench.score(t)["errors"] == ["wrong_state"]
    t["observed"] = None
    assert bench.score(t)["errors"] == ["unverified"]


def test_cli_and_duplicate_ids(tmp_path, capsys):
    assert bench.main([]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["total"] == 24 and len(d["prompt_observations"]) == 12
    assert bench.main(["--emit-demo"]) == 0
    path = tmp_path / "results"
    path.write_text(capsys.readouterr().out, encoding="utf-8")
    assert bench.main(["--replay", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["source"] == "recorded"
    a = bench.controls()[0]
    with pytest.raises(ValueError):
        bench.report([a, a])


def test_time_budget_uses_only_observed_durations():
    t = bench.example("search", 15, False)
    assert bench.score(dict(t, deadline_ms=t["elapsed_ms"]))["passed"]
    assert "timeout" in bench.score(dict(t, deadline_ms=0))["errors"]
    with pytest.raises(ValueError):
        bench.score(dict(t, elapsed_ms=None, deadline_ms=3))
