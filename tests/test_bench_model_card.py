import json
from datetime import date

import pytest

from freefall import catalog
from scripts import bench_model_card as cards


TODAY = date(2026, 1, 4)


def save(root, data, name="report.json"):
    path = root / name
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    return dict(file=name, sha256=cards.sha(raw))


def click(n=2):
    return dict(
        schema="click-v1",
        suite_sha256="a" * 64,
        prompt_sha256="b" * 64,
        runs=1,
        summary={"openrouter:example": dict(trials=n)},
        trials=[
            dict(
                provider="openrouter:example",
                family=str(i),
                case_id=str(i),
                repeat=1,
                status="passed",
                scripted=False,
                space="pixels",
                first_hit_ms=20 + i,
            )
            for i in range(n)
        ],
    )


def manifest(root, data):
    return dict(
        provider="openrouter:example",
        revision="1",
        gateway="standard",
        role="planner",
        client="headless",
        device="unit",
        checkout="c" * 40,
        coordinate_space="pixels",
        policy="v1",
        source="model",
        recorded_on="2026-01-02",
        prompt_sha256="b" * 64,
        dataset_sha256="a" * 64,
        report=save(root, data),
    )


def test_catalog_is_read_only_and_no_automatic_certification(tmp_path):
    before = catalog.TESTED_FILE.read_bytes()
    d = cards.build(manifest(tmp_path, click()), tmp_path, TODAY)
    assert d["decision"] == "manual_review_required" and not d["flags"]
    assert d["measured"]["wilson95"] is None
    assert catalog.TESTED_FILE.read_bytes() == before


@pytest.mark.parametrize(
    "field,value", [("gateway", "other"), ("revision", "2"), ("device", "new"), ("policy", "v2"), ("source", "control")]
)
def test_identity_changes_do_not_carry_evidence(tmp_path, field, value):
    m = manifest(tmp_path, click())
    previous = cards.build(m, tmp_path, TODAY)
    assert cards.build(m, tmp_path, TODAY, previous)["prior_identity_matches"]
    m[field] = value
    assert not cards.build(m, tmp_path, TODAY, previous)["prior_identity_matches"]


def test_mislabeled_scripted_control_is_flagged(tmp_path):
    a = click()
    a["trials"][0]["scripted"] = True
    m = manifest(tmp_path, a)
    m.update(revision="latest", expires_on="2026-01-03")
    assert set(cards.build(m, tmp_path, TODAY)["flags"]) == {"control_only", "incomplete_identity", "expired"}


def test_missing_and_failed_coverage(tmp_path):
    d = click(4)
    d["trials"].pop()
    d["trials"][0].update(status="timeout", first_hit_ms=None)
    card = cards.build(manifest(tmp_path, d), tmp_path, TODAY)
    assert card["measured"]["observed_success_rate"] == 2 / 3
    assert card["measured"]["planned_completion_rate"] == 0.5
    assert set(card["flags"]) == {"incomplete_run", "review_failures"}


def test_only_independent_groups_get_interval(tmp_path):
    data = click(20)
    d = cards.build(manifest(tmp_path, data), tmp_path, TODAY)
    low, high = d["measured"]["wilson95"]
    assert 0 < low < 1 and high == 1
    data["trials"][1]["family"] = "0"
    assert cards.build(manifest(tmp_path, data), tmp_path, TODAY)["measured"]["wilson95"] is None


def test_damaged_report_or_changed_prompt_rejected(tmp_path):
    meta = manifest(tmp_path, click())
    with pytest.raises(ValueError):
        cards.build(dict(meta, prompt_sha256="c" * 64), tmp_path, TODAY)
    (tmp_path / "report.json").write_text("{}")
    with pytest.raises(ValueError):
        cards.build(meta, tmp_path, TODAY)
    with pytest.raises(ValueError):
        cards.read(tmp_path, {"file": "../private"})


def test_cannot_count_same_trial_twice(tmp_path):
    data = click()
    data["trials"][1] = data["trials"][0]
    with pytest.raises(ValueError):
        cards.build(manifest(tmp_path, data), tmp_path, TODAY)


def test_legacy_provider_is_a_caller_assertion(tmp_path):
    data = dict(
        runs=[
            dict(mode="planner", run=1, client="headless", ok=True, end_to_verified_ms=30, notes=["private test text"])
        ],
        summary=[dict(mode="planner", runs=1, client="headless")],
    )
    card = cards.build(manifest(tmp_path, data), tmp_path, TODAY)
    assert "provider_from_manifest_only" in card["flags"]
    assert card["measured"]["clock"] == "end_to_verified_ms" and "private test text" not in json.dumps(card)


def test_adapter_report_cannot_be_the_only_evidence(tmp_path):
    with pytest.raises(KeyError):
        cards.build(manifest(tmp_path, dict(schema="provider-contract-v1")), tmp_path, TODAY)
    meta = manifest(tmp_path, click())
    meta["supporting"] = {"adapter": save(tmp_path, dict(schema="provider-contract-v1"), "adapter.json")}
    card = cards.build(meta, tmp_path, TODAY)
    assert card["supporting"]["adapter"]["scope"] == "context_only"


def test_prior_change_requires_matching_identity_and_complete_runs(tmp_path):
    prior = cards.build(manifest(tmp_path, click()), tmp_path, TODAY)
    d = click()
    d["trials"][1].update(status="miss", first_hit_ms=None)
    current = manifest(tmp_path, d)
    card = cards.build(current, tmp_path, TODAY, prior)
    assert card["descriptive_change_pp"] == -50
    assert card["measured"]["failures"] == {"miss": 1}
    assert card["coverage"]["tools"] == "untested"
    assert "descriptive_change_pp" not in cards.build(dict(current, revision="2"), tmp_path, TODAY, prior)
    d["trials"].pop()
    assert "descriptive_change_pp" not in cards.build(manifest(tmp_path, d), tmp_path, TODAY, prior)


def checked(status):
    doc = click()
    for row in doc["trials"]:
        row.update(family="search", intent="click", first_correct=True)
    if status == "no_passed_position_check":
        doc["trials"][1].update(first_correct=False, first_hit_ms=None, status="miss")
    doc["summary"]["openrouter:example"].update(
        position_checks=dict(groups=int(status != "no_position_check"), passed=int(status == "observed")),
        latency_status=status,
    )
    return doc


@pytest.mark.parametrize("status", ["no_position_check", "no_passed_position_check"])
def test_suppression_keeps_success_rates_and_prior_accuracy_but_not_hit_times(tmp_path, status):
    prior = cards.build(manifest(tmp_path, checked("observed")), tmp_path, TODAY)
    assert prior["measured"]["median_ms"] == 20.5
    data = checked(status)
    # A second provider in the file has valid timings. It cannot supply ours.
    other = checked("observed")
    data["trials"] += [dict(r, provider="other:example") for r in other["trials"]]
    data["summary"]["other:example"] = other["summary"]["openrouter:example"]
    card = cards.build(manifest(tmp_path, data), tmp_path, TODAY, prior)
    result = card["measured"]
    assert result["median_ms"] is None and result["timed_successes"] == 0
    assert result["passed"] == (1 if status == "no_passed_position_check" else 2)
    assert result["observed"] == result["planned"] == 2
    assert card["descriptive_change_pp"] == (result["passed"] - 2) * 50
    assert "no_timed_success" in card["flags"] and status in card["flags"]
    assert "other:example" not in json.dumps(card)
    selected = dict(manifest(tmp_path, data), provider="other:example")
    assert cards.build(selected, tmp_path, TODAY)["measured"]["timed_successes"] == 2


@pytest.mark.parametrize(
    "patch",
    [
        {"latency_status": "unrecognized"},
        {"latency_status": "no_position_check"},
        {"position_checks": None},
        {"position_checks": {"groups": True, "passed": 1}},
        {"position_checks": {"groups": 2, "passed": 1}},
        {"position_checks": {"groups": 1, "passed": 2}},
        {"first_hits": 1},
        {"passed": 0},
    ],
)
def test_cards_reject_contradictory_position_evidence(tmp_path, patch):
    doc = checked("observed")
    doc["summary"]["openrouter:example"].update(patch)
    with pytest.raises(ValueError):
        cards.build(manifest(tmp_path, doc), tmp_path, TODAY)


@pytest.mark.parametrize("clock", [None, False, -1, float("nan")])
def test_a_withheld_hit_still_requires_an_intact_clock(tmp_path, clock):
    doc = checked("no_passed_position_check")
    doc["trials"][0]["first_hit_ms"] = clock
    with pytest.raises(ValueError):
        cards.build(manifest(tmp_path, doc), tmp_path, TODAY)


def test_abstentions_do_not_supply_times_even_when_they_pass(tmp_path):
    doc = checked("observed")
    doc["trials"].append(
        dict(doc["trials"][0], case_id="absent", intent="TARGET_ABSENT", first_correct=False, first_hit_ms=5)
    )
    doc["summary"]["openrouter:example"]["trials"] = 3
    measured = cards.build(manifest(tmp_path, doc), tmp_path, TODAY)["measured"]
    assert measured["passed"] == 3 and measured["timed_successes"] == 2 and measured["median_ms"] == 20.5


def test_speed_files_are_not_model_evidence(tmp_path):
    doc = dict(args=dict(runs=1), results=dict(click=[dict(run=1, ok=True, action_ms=1)]))
    with pytest.raises((ValueError, KeyError)):
        cards.build(manifest(tmp_path, doc), tmp_path, TODAY)


@pytest.mark.parametrize(
    ("mode", "expected"), [("builtin", 0), ("fixed", 0), ("moved", 1), ("repeat", 1), ("all_hits", 2), ("negative", 1)]
)
def test_legacy_fixed_hits_keep_accuracy_without_a_speed_claim(tmp_path, mode, expected):
    provider = "fake:fixed" if mode == "builtin" else "legacy:example"
    doc = click()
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
    meta = dict(manifest(tmp_path, doc), provider=provider)
    card = cards.build(meta, tmp_path, TODAY)
    assert card["measured"]["passed"] == 1 + int(mode == "all_hits")
    assert card["measured"]["timed_successes"] == expected
    assert ("legacy_fixed_point" in card["flags"]) == (expected == 0)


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
    ],
)
def test_legacy_grid_clicks_across_frame_sizes(tmp_path, mode, timed):
    doc = click()
    doc["summary"] = {"openrouter:example": {"trials": 2}}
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
    meta = dict(manifest(tmp_path, doc), coordinate_space="norm1000")
    card = cards.build(meta, tmp_path, TODAY)
    assert card["measured"]["passed"] == 1 + int(mode == "no_miss")
    assert card["measured"]["timed_successes"] == timed
    assert (card["measured"]["median_ms"] is None) == (timed == 0)
    assert ("legacy_fixed_point" in card["flags"]) == (timed == 0)
