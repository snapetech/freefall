from copy import deepcopy

import pytest

from scripts import bench_reaction as bench


def fixture():
    return [
        dict(event="start", plannedTrials=4, seed="11"),
        dict(
            event="trial",
            trial=1,
            slot=2,
            delayMs=850,
            outcome="hit",
            misses=0,
            visibleAtNs=1_000_000,
            hitAtNs=51_000_000,
        ),
        dict(
            event="trial",
            trial=2,
            slot=4,
            delayMs=770,
            outcome="hit",
            misses=2,
            visibleAtNs=8_000_000,
            hitAtNs=108_000_000,
        ),
        dict(event="trial", trial=3, slot=5, delayMs=900, outcome="timeout", misses=1, visibleAtNs=0),
        dict(event="trial", trial=4, slot=1, delayMs=970, outcome="cancelled", misses=0),
        dict(event="summary", trials=4),
    ]


def test_clean_hit_recovery_timeout_and_cancel_are_distinct():
    result, _ = bench.read(fixture())
    s = result["summary"]
    assert result["complete"] and s["trials"] == 4
    assert s["first_hits"] == 1 and s["recoveries"] == 1 and s["misses"] == 3
    assert s["outcomes"] == {"hit": 2, "timeout": 1, "cancelled": 1}
    assert s["stale_attempts"] is None and s["unobserved"] == 1
    assert s["median_ms"] == 75 and s["p95_nearest_rank_ms"] == 100


def test_moving_controls_and_vanished_targets():
    events = list(bench.demo(7))
    assert list(bench.demo(7)) == events
    report, _ = bench.read(events)
    assert report["summary"]["stale_attempts"] == 48
    assert report["summary"]["outcomes"] == {"hit": 72, "withheld": 24}
    assert report["by_condition"]["ax/moved"]["recoveries"] == 12
    assert report["by_condition"]["pixel/vanished"]["first_hits"] == 0


def test_retired_target_is_not_a_valid_hit():
    moved = next(e for e in bench.demo(11) if e.get("variant") == "moved")
    moved["attempts"][-1]["slot"] = moved["slot"]
    with pytest.raises(ValueError, match="attempts"):
        bench.score(moved)


@pytest.mark.parametrize(
    "change",
    [
        {"clock": "camera"},
        {"hitAtNs": 999},
        {"guard_tripped": True},
        {"misses": -1},
        {"trial": 2},
        {"visibleAtNs": None},
        {"outcome": "timeout"},
        {"outcome": "other"},
    ],
)
def test_rejects_invalid_events(change):
    rows = fixture()
    rows[1].update(change)
    with pytest.raises(ValueError):
        bench.read(rows)


def test_brain_times_never_mix_with_fixture_timestamps():
    row = fixture()[1]
    row["brainMarks"] = dict(clock="session", frame_t=1234.0, decided_t=1234.1, posted_t=1234.12, acked_t=1234.13)
    result = bench.score(row)
    assert result["appearance_to_hit_ms"] == 50
    assert result["brain_ms"] == {"frame_to_decided": 100, "decided_to_posted": 20, "posted_to_ack": 10}
    row["brainMarks"]["decided_t"] = 0
    with pytest.raises(ValueError, match="session timing"):
        bench.score(row)


def test_unfinished_run_keeps_individual_trials_but_cannot_pair():
    a = bench.read(fixture()[:3])
    assert len(a[0]["trials"]) == 2 and not a[0]["complete"]
    with pytest.raises(ValueError, match="complete"):
        bench.pair(a, a)


@pytest.mark.parametrize("change", [{"slot": 1}, {"delayMs": 1}, {"signal": "pixel"}])
def test_same_seed_is_not_enough_to_pair(change):
    a = fixture()
    b = deepcopy(a)
    b[1].update(change)
    with pytest.raises(ValueError, match="matching"):
        bench.pair(bench.read(a), bench.read(b))


def test_comparison_retains_failures_and_unknown_context():
    a, b = fixture(), fixture()
    b[1]["hitAtNs"] += 1_000_000
    b[2].update(outcome="timeout", hitAtNs=None)
    result = bench.pair(bench.read(a), bench.read(b))
    assert result["paired_hits"] == 1 and result["median_right_minus_left_ms"] == 1
    assert result["right"]["summary"]["outcomes"]["timeout"] == 2
    assert "model" in result["missing_context"]


def test_cli_roundtrip(tmp_path, capsys):
    assert bench.main(["--emit-demo", "11"]) == 0
    path = tmp_path / "fixture.jsonl"
    path.write_text(capsys.readouterr().out, encoding="utf-8")
    assert bench.main([str(path), "--compare", str(path)]) == 0
    assert '"paired_hits": 72' in capsys.readouterr().out


def replacement():
    return next(r for r in bench.demo(11) if r.get("variant") == "replaced")


def test_same_position_does_not_prove_same_control():
    row = replacement()
    assert row["slot"] == row["changes"][0]["slot"] == row["attempts"][0]["slot"]
    result = bench.score(row)
    assert not result["first_hit"] and result["recovered"] and result["stale_attempts"] == 1
    row["attempts"].pop(0)
    row["misses"] = 0
    assert bench.score(row)["first_hit"]


@pytest.mark.parametrize("where", ["initial", "change", "attempt"])
def test_without_instance_evidence_replacement_is_not_a_clean_hit(where):
    row = replacement()
    at = {"initial": row, "change": row["changes"][0], "attempt": row["attempts"][0]}[where]
    del at["targetId"]
    with pytest.raises(ValueError, match="targetId"):
        bench.score(row)


def test_claimed_hit_of_retired_instance_is_inconsistent():
    row = replacement()
    row["attempts"][-1]["targetId"] = "old"
    with pytest.raises(ValueError, match="attempts"):
        bench.score(row)


def test_replacement_pair_needs_identical_target_history():
    one = list(bench.demo(4))
    two = deepcopy(one)
    row = next(r for r in two if r.get("variant") == "replaced")
    row["changes"][0]["targetId"] = row["attempts"][1]["targetId"] = "unrelated"
    with pytest.raises(ValueError, match="matching"):
        bench.pair(bench.read(one), bench.read(two))


@pytest.mark.parametrize("field", ["controlledWindow", "permissionsGranted"])
@pytest.mark.parametrize("index", [0, 2, -1])
def test_window_or_permission_loss_stops_the_read(field, index):
    records = fixture()
    records[0].update(permissionsGranted=True, controlledWindow=True)
    records[index][field] = False
    with pytest.raises(ValueError, match="window"):
        bench.read(records)


def test_no_native_timestamp_does_not_fall_back_to_session_clock():
    records = fixture()
    records[4]["brainMarks"] = dict(clock="session", frame_t=0, decided_t=1, posted_t=2, acked_t=3)
    row = bench.read(records)[0]["trials"][-1]
    assert row["unobserved"] and row["appearance_to_hit_ms"] is None
    assert row["brain_ms"]["frame_to_decided"] == 1000


def test_pair_keeps_missing_context_separate_from_overlay_off():
    a = fixture()
    assert bench.read(a)[0]["controlled_window"] is None
    a[0].update(
        device="fixture",
        mode="test",
        client="A",
        model="fixed",
        scale=1.5,
        controlledWindow=True,
        permissionsGranted=True,
        overlay=False,
    )
    b = deepcopy(a)
    b[0]["overlay"] = True
    result = bench.pair(bench.read(a), bench.read(b))
    assert result["missing_context"] == [] and result["left"]["overlay"] is False
    for change in ({"scale": 2}, {"model": "other"}):
        b[0].update(change)
        with pytest.raises(ValueError, match="context"):
            bench.pair(bench.read(a), bench.read(b))
        b[0].update(a[0], overlay=True)


@pytest.mark.parametrize("change", [{"scale": False}, {"scale": 0}, {"scale": float("nan")}, {"overlay": 1}])
def test_invalid_display_evidence(change):
    records = fixture()
    records[0].update(change)
    with pytest.raises(ValueError):
        bench.read(records)
