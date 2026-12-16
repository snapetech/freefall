import json
import hashlib
from dataclasses import asdict
from pathlib import Path

import pytest

from freefall.bench_live import RunResult, summary
from scripts import bench_export as bench


def sample():
    return {
        "args": {"runs": 2, "seed": 1},
        "results": {
            "search": [
                {"run": 1, "ok": True, "action_ms": 200, "acted": ["type fixture"]},
                {"run": 2, "ok": False, "action_ms": 100, "state": "failure"},
            ]
        },
    }


@pytest.mark.parametrize("place", ["metadata", "action", "state", "filename"])
@pytest.mark.parametrize("kind", ["credential", "mail", "home", "typed", "title", "url", "jpeg", "audio"])
def test_only_derived_fields_leave_the_fixture(tmp_path, kind, place):
    marker = "DO_NOT_COPY_" + kind
    doc = sample()
    if place == "metadata":
        doc["machine"] = marker
    if place == "action":
        doc["results"]["search"][0]["acted"] = [{"nested": marker}]
    if place == "state":
        doc["results"]["search"][1]["state"] = marker
    source = tmp_path / (marker if place == "filename" else "data")
    raw = json.dumps(doc)
    source.write_text(raw)
    out = tmp_path / "public.json"
    bench.export(source, out)
    assert source.read_text() == raw
    assert marker not in out.read_text()
    assert json.loads(out.read_text()) == bench.summary(sample())


def test_all_committed_suites_and_optional_synthetic_reproduction():
    paths = list((Path(__file__).resolve().parents[1] / "benchmarks").glob("*.json"))
    assert paths
    for path in paths:
        doc = json.loads(path.read_text(encoding="utf-8"))
        clean = bench.summary(doc)
        assert clean["summary"]["attempted"] == sum(len(r) for r in doc["results"].values())
        assert clean["summary_sha256"] == hashlib.sha256(bench.encoded(clean["summary"])).hexdigest()
    r = bench.summary(sample(), True)["summary"]
    assert r["failed_fixture_runs"] == [["search", 2]]
    assert r["timed_successes"] == 1 and r["median_ms"] == 200


def test_live_drops_free_text_and_handles_guards():
    r = RunResult("planner", 1, notes=["placeholder note"], actions=["placeholder command"])
    doc = {"summary": summary([r]), "runs": [asdict(r)]}
    assert "placeholder" not in json.dumps(bench.summary(doc))
    with pytest.raises(ValueError):
        bench.summary(doc, True)
    doc["runs"][0]["guard_tripped"] = "blocked"
    with pytest.raises(ValueError):
        bench.summary(doc)


def test_click_summaries_do_not_copy_provider_or_case_names():
    doc = {
        "schema": "click-v1",
        "summary": {"private": {"trials": 1}},
        "trials": [{"case_id": "private", "provider": "private", "repeat": 1, "status": "timeout"}],
    }
    result = bench.summary(doc)
    assert "private" not in json.dumps(result) and result["summary"]["failed"] == 1


@pytest.mark.parametrize("field,value", [("action_ms", float("nan")), ("ok", "yes"), ("run", 2), ("unknown", 42)])
def test_invalid_rows_are_not_shared(field, value):
    d = sample()
    d["results"]["search"][0][field] = value
    with pytest.raises(ValueError):
        bench.summary(d)


def test_no_overwrite_or_partial_export(tmp_path, monkeypatch):
    path = tmp_path / "raw"
    path.write_text(json.dumps(sample()))
    out = tmp_path / "summary"
    out.write_text("preserve")
    with pytest.raises(FileExistsError):
        bench.export(path, out)
    assert out.read_text() == "preserve"

    def failed(*a):
        raise OSError

    monkeypatch.setattr(bench.os, "link", failed)
    with pytest.raises(OSError):
        bench.export(path, tmp_path / "new")
    assert {p.name for p in tmp_path.iterdir()} == {"raw", "summary"}


def test_one_file_only_no_unknown_fields_or_duplicate_keys(tmp_path, capsys):
    src = tmp_path / "private-name"
    src.write_text('{"results":{},"results":{}}')
    out = tmp_path / "clean"
    for path in (src, tmp_path):
        with pytest.raises(SystemExit):
            bench.main([str(path), "--out", str(out)])
    assert "private-name" not in capsys.readouterr().err
    assert not out.exists()


def test_match_synthetic_failure_without_copying_the_original(tmp_path, capsys):
    source = tmp_path / "report.json"
    dest = tmp_path / "public.json"
    data = sample()
    source.write_text(json.dumps(data))
    assert bench.main([str(source), "--fixture-ids", "--out", str(dest)]) == 0
    assert hashlib.sha256(dest.read_bytes()).hexdigest() in capsys.readouterr().out
    card = json.loads(dest.read_bytes())
    assert card["summary"]["reproduction"] == "synthetic_fixture_ids"
    assert card["summary"]["failed_fixture_runs"] == [["search", 2]]
    check = [str(source), "--fixture-ids", "--match", card["summary_sha256"]]
    assert bench.main(check) == 0
    data["args"]["seed"] += 1
    source.write_text(json.dumps(data))
    assert bench.main(check) == 1
    assert set(tmp_path.iterdir()) == {source, dest}
    assert "report.json" not in capsys.readouterr().out


def test_aggregate_cannot_be_mistaken_for_a_fixture_reference(tmp_path):
    src = tmp_path / "input"
    src.write_text(json.dumps(sample()))
    card = bench.derive(src)
    assert card["summary"]["reproduction"] == "aggregate_only"
    assert "failed_fixture_runs" not in card["summary"]
    assert bench.main([str(src), "--fixture-ids", "--match", card["summary_sha256"]]) == 1
    with pytest.raises(SystemExit):
        bench.main([str(src), "--match", "not-a-digest"])


@pytest.mark.parametrize("invalid", ["NaN", "Infinity", "-Infinity", "1e500"])
def test_rejects_nonfinite_numbers_even_in_omitted_fields(tmp_path, invalid):
    src = tmp_path / "input"
    src.write_text(json.dumps(sample()).replace('"failure"', invalid))
    with pytest.raises(ValueError):
        bench.derive(src)


def click_group(name, status, start=10):
    rows = [
        dict(
            provider=name,
            family="PRIVATE_FAMILY",
            case_id=f"PRIVATE_{n}",
            intent="click",
            repeat=1,
            status="passed",
            first_correct=True,
            first_hit_ms=start + n,
        )
        for n in (1, 2)
    ]
    if status == "no_passed_position_check":
        rows[1].update(status="miss", first_correct=False, first_hit_ms=None)
    meta = dict(
        trials=2,
        latency_status=status,
        position_checks=dict(groups=int(status != "no_position_check"), passed=int(status == "observed")),
    )
    return dict(schema="click-v1", summary={name: meta}, runs=1, trials=rows)


@pytest.mark.parametrize("status", ["no_position_check", "no_passed_position_check"])
def test_click_timing_is_filtered_per_provider_without_sharing_names(status):
    doc = click_group("PRIVATE_PROVIDER", status)
    first = bench.summary(doc)["summary"]
    assert first["timed_successes"] == 0 and first["median_ms"] is None
    assert first["passed"] == (1 if status == "no_passed_position_check" else 2)
    other = click_group("PRIVATE_OTHER", "observed", 100)
    doc["summary"].update(other["summary"])
    doc["trials"] += other["trials"]
    doc["trials"].reverse()
    result = bench.summary(doc)
    clean = result["summary"]
    assert clean["attempted"] == 4 and clean["passed"] == first["passed"] + 2
    assert clean["timed_successes"] == 2 and clean["median_ms"] == 101.5
    assert clean["timing_withheld_groups"] == 1
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize(
    "patch",
    [
        {"latency_status": "PRIVATE_UNKNOWN"},
        {"latency_status": "no_passed_position_check"},
        {"position_checks": None},
        {"position_checks": {"groups": 1, "passed": True}},
        {"position_checks": {"groups": 2, "passed": 1}},
        {"first_hits": 1},
        {"passed": 3},
    ],
)
def test_invalid_position_checks_cannot_publish_a_summary(patch):
    doc = click_group("p", "observed")
    doc["summary"]["p"].update(patch)
    with pytest.raises(ValueError):
        bench.summary(doc)


@pytest.mark.parametrize("clock", [None, True, -1, float("inf")])
def test_missing_or_bad_hit_clocks_still_fail_on_a_withheld_provider(clock):
    doc = click_group("p", "no_passed_position_check")
    doc["trials"][0]["first_hit_ms"] = clock
    with pytest.raises(ValueError):
        bench.summary(doc)


def test_a_negative_trial_does_not_contribute_a_click_clock():
    doc = click_group("p", "observed")
    doc["trials"].append(
        dict(doc["trials"][0], case_id="other", intent="TARGET_ABSENT", first_correct=False, first_hit_ms=1)
    )
    doc["summary"]["p"]["trials"] += 1
    info = bench.summary(doc)["summary"]
    assert info["passed"] == 3 and info["timed_successes"] == 2 and info["median_ms"] == 11.5


def test_old_click_report_still_exports_the_recorded_hit():
    doc = click_group("p", "no_passed_position_check")
    doc["summary"]["p"] = {"trials": 2}
    assert bench.summary(doc)["summary"]["median_ms"] == 11


@pytest.mark.parametrize("defect", ["single", "failed", "missing"])
def test_incomplete_speed_clicks_do_not_change_other_scenarios_or_fixture_ids(defect):
    doc = sample()
    clicks = [dict(run=1, ok=True, action_ms=1), dict(run=2, ok=True, action_ms=2)]
    if defect == "single":
        doc["args"]["runs"] = 1
        doc["results"]["search"].pop()
        clicks.pop()
    elif defect == "failed":
        clicks[1]["ok"] = False
    else:
        clicks[1].pop("action_ms")
    doc["results"]["click"] = clicks
    info = bench.summary(doc, True)["summary"]
    assert info["timed_successes"] == 1 and info["median_ms"] == 200
    assert info["passed"] == 1 + sum(r["ok"] for r in clicks)
    assert (["click", 2] in info["failed_fixture_runs"]) is (defect == "failed")


@pytest.mark.parametrize(
    ("mode", "expected"), [("builtin", 0), ("fixed", 0), ("moved", 1), ("repeat", 1), ("all_hits", 2), ("negative", 1)]
)
def test_legacy_fixed_hits_keep_accuracy_without_a_speed_claim(mode, expected):
    provider = "fake:fixed" if mode == "builtin" else "legacy:example"
    doc = click_group(provider, "observed")
    doc["summary"] = {provider: {"trials": 2}}
    first, second = doc["trials"]
    for row in doc["trials"]:
        row.update(provider=provider, intent="click", first_correct=True, frame_sha256="a" * 64, point_px=[734, 144])
    second.update(frame_sha256="b" * 64, first_correct=False, first_hit_ms=None, status="miss")
    if mode == "builtin":
        for row in doc["trials"]:
            row.pop("point_px")
    elif mode == "moved":
        second["point_px"] = [124, 144]
    elif mode == "repeat":
        second["frame_sha256"] = first["frame_sha256"]
    elif mode == "all_hits":
        second.update(first_correct=True, first_hit_ms=30, status="passed")
    elif mode == "negative":
        second["intent"] = "TARGET_ABSENT"
    clean = bench.summary(doc)["summary"]
    assert clean["passed"] == 1 + int(mode == "all_hits")
    assert clean["timed_successes"] == expected and (clean["median_ms"] is None) == (expected == 0)
    assert provider not in json.dumps(clean)


@pytest.mark.parametrize(
    "mode, timed",
    [
        ("fixed_grid", 0),
        ("fixed_pixels", 0),
        ("model_only", 0),
        ("moving", 1),
        ("single_frame", 1),
        ("negative", 1),
        ("no_miss", 2),
        ("mixed_spaces", 1),
        ("unknown_space", 1),
    ],
)
def test_legacy_grid_clicks_across_frame_sizes(mode, timed):
    doc = click_group("p", "observed")
    doc["summary"] = {"p": {"trials": 2}}
    first, second = doc["trials"]
    for row in doc["trials"]:
        row.update(space="norm1000", intent="click", first_correct=True, point_model=[840, 250])
    first.update(frame_sha256="a" * 64, point_px=[732, 144])
    second.update(frame_sha256="b" * 64, point_px=[1075, 200], status="miss", first_correct=False, first_hit_ms=None)
    if mode in ("moving", "fixed_pixels"):
        second["point_model"] = [572, 180]
        if mode == "fixed_pixels":
            second["point_px"] = first["point_px"]
    elif mode == "model_only":
        for row in doc["trials"]:
            row.pop("point_px")
    elif mode == "single_frame":
        second["frame_sha256"] = first["frame_sha256"]
    elif mode == "negative":
        second["intent"] = "TARGET_ABSENT"
    elif mode == "no_miss":
        second.update(status="passed", first_correct=True, first_hit_ms=31)
    elif mode == "mixed_spaces":
        second["space"] = "pixels"
    elif mode == "unknown_space":
        for row in doc["trials"]:
            row.pop("space")
    clean = bench.summary(doc)["summary"]
    assert clean["passed"] == 1 + int(mode == "no_miss")
    assert clean["timed_successes"] == timed
    assert (clean["median_ms"] is None) == (timed == 0)
    assert clean.get("timing_withheld_groups", 0) == int(timed == 0)


@pytest.mark.parametrize(
    "acted",
    [
        ["click 734 144"],
        ["click 735 144"],
        ["click 114 144 right"],
        ["click 114 144 x2"],
        ["double 114 144"],
        ["click 114 144", "click 114 144"],
        ["click 114 144 left x1 PRIVATE"],
        ["click 114 144 x1 left"],
        ["click +114 144"],
        ["click １１４ 144"],
        ["click 114.0 144"],
        ["click 114 168"],
        ["click 47 144"],
        ["click 180 144"],
        ["click 114 119"],
        ["click #2"],
        ["click " + "1" * 5000 + " 144"],
        [None],
        [],
        None,
        "click 114 144",
    ],
)
def test_recorded_speed_clicks_require_one_left_click_on_each_side(acted):
    runs = [
        dict(run=1, ok=True, action_ms=10, feedback_ms=3, acted=["click 734 144"]),
        dict(run=2, ok=True, action_ms=20, feedback_ms=4, acted=acted),
    ]
    doc = dict(args={"runs": 2}, results={"click": runs})
    original = json.dumps(doc)
    result = bench.summary(doc)
    clean = result["summary"]
    assert clean["passed"] == clean["attempted"] == 2
    assert clean["median_ms"] is None and clean["timed_successes"] == 0
    assert clean["timing_withheld_groups"] == 1
    assert "PRIVATE" not in json.dumps(result) and "acted" not in json.dumps(result)
    assert json.dumps(doc) == original
    doc["results"]["search"] = sample()["results"]["search"]
    mixed = bench.summary(doc)["summary"]
    assert mixed["median_ms"] == 200 and mixed["timed_successes"] == 1 and mixed["passed"] == 3


@pytest.mark.parametrize(
    "left, right",
    [
        ("click 114 144", "click 734 144"),
        ("click 48 120 left", "click 668 120 x1"),
        ("CLICK  179 167 LEFT X1", "click 799 167"),
    ],
)
def test_speed_retains_valid_placements_and_legacy_clocks_but_rejects_partial_actions(left, right):
    runs = [
        dict(run=1, ok=True, action_ms=10, acted=[left]),
        dict(run=2, ok=True, action_ms=20, acted=[right]),
    ]
    doc = dict(args={"runs": 2}, results={"click": runs})
    assert bench.summary(doc)["summary"]["median_ms"] == 15
    runs[1].pop("acted")
    assert bench.summary(doc)["summary"]["median_ms"] is None
    runs[0].pop("acted")
    assert bench.summary(doc)["summary"]["median_ms"] == 15


def test_two_valid_speed_placements_cannot_hide_a_bad_third_action():
    runs = [
        dict(run=i, ok=True, action_ms=i, acted=[line])
        for i, line in enumerate(("click 734 144", "click 114 144", "click 800 144"), 1)
    ]
    doc = dict(args={"runs": 3}, results={"click": runs})
    assert bench.summary(doc)["summary"]["timed_successes"] == 0
    runs[2]["acted"] = ["click 734 144"]
    assert bench.summary(doc)["summary"]["timed_successes"] == 3
