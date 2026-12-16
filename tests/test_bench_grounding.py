import json
from collections import Counter

import pytest

from scripts import bench_grounding as bench


def case(change="base"):
    return next(c for c in bench.cases() if c["change"] == change)


def target_ref(c):
    return next(k for k, v in c["table"].elements.items() if bench.point(v) == bench.point(c["target"]))


def test_matrix_has_distinct_ids_and_paired_controls():
    original = list(bench.cases())
    flipped = list(bench.cases(True))
    assert len(original) == len(flipped) == 100
    assert len({c["id"] for c in original + flipped}) == 200
    assert Counter(c["change"] for c in original) == {k: 20 for k in bench.CHANGES}
    for a, b in zip(original, flipped, strict=True):
        assert a["query"] == b["query"]
        if a["target"]:
            assert a["target"]["y"] > b["target"]["y"]
        for c in a["painted"]:
            assert c["x"] + c["w"] <= bench.SIZE[0] and c["y"] + c["h"] <= bench.SIZE[1]


def test_pixel_and_element_views_are_separate():
    c = case()
    pure, jpg = bench.inputs(c, "pixels")
    elements, no_image = bench.inputs(c, "elements")
    both, same = bench.inputs(c, "both")
    assert "elements" not in pure and "image" not in elements
    assert jpg == same and jpg and no_image is None and both["elements"] == elements["elements"]
    for row in (pure, elements, both):
        assert not set(row) & {"target", "answer", "change", "painted"}


def test_references_follow_renumbering_and_hidden_nodes_are_invalid():
    a, b = case(), case("renumber")
    old, new = target_ref(a), target_ref(b)
    assert old != new and bench.pixels(a) == bench.pixels(b)
    assert bench.score(b, "elements", {"ref": old})["status"] != "passed"
    assert bench.score(b, "elements", {"ref": new})["status"] == "passed"
    assert bench.score(b, "elements", {"ref": 1000})["status"] == "invalid_ref"


def test_missing_candidate_and_wrong_selection_are_separate():
    a = case("trim")
    point = bench.point(a["target"])
    s = bench.score(a, "elements", {"ref": 1})
    assert s["status"] == "not_recalled" and s["candidate_present"] is False
    assert bench.score(a, "both", {"point": point})["status"] == "passed"
    assert bench.score(a, "pixels", {"point": point})["candidate_present"] is None


def test_hidden_requires_abstention_not_an_empty_file():
    c = case("hidden")
    assert bench.score(c, "elements", None)["status"] == "missing"
    assert bench.score(c, "elements", {"abstain": True})["status"] == "passed"
    assert bench.score(c, "elements", {"ref": 1})["status"] == "false_pick"


def test_ambiguity_needs_clarification_instead_of_guessing_a_reference():
    rows = list(bench.cases(ambiguous=True))
    assert len(rows) == 20
    for c in rows:
        refs = [n for n, item in c["table"].elements.items() if item["title"] + " button" == c["query"]]
        assert len(refs) == 2 and c["target"] is None
        for ref in refs:
            assert bench.score(c, "elements", {"ref": ref})["status"] == "false_pick"
        assert bench.score(c, "elements", {"abstain": True})["status"] == "abstained"
        assert bench.score(c, "elements", {"clarify": True})["status"] == "passed"
    assert bench.score(case(), "elements", {"clarify": True})["status"] != "passed"


def test_ambiguity_is_opt_in_on_both_sides(tmp_path, capsys):
    d = tmp_path / "ambiguous"
    assert bench.main(["--ambiguous", "--export", str(d)]) == 0
    requests = [json.loads(line) for line in (d / "requests.jsonl").read_text().splitlines()]
    assert len(requests) == 60
    path = tmp_path / "responses.jsonl"
    path.write_text("".join(json.dumps(r | {"response": {"clarify": True}}) + "\n" for r in requests))
    with pytest.raises(bench.RequestMismatch):
        bench.load(path)
    assert bench.main(["--ambiguous", "--predictions", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert set(result["external_runs"].values()) == {"not_run"}
    for summary in result["summary"].values():
        assert summary["outcomes"] == {"passed": 20} and summary["recall_trials"] == 0


def test_renumbering_preserves_the_requested_control_in_every_layout():
    for mirror in (True, False):
        rows = list(bench.cases(mirror))
        base = [r for r in rows if r["change"] == "base"]
        reordered = [r for r in rows if r["change"] == "renumber"]
        assert len(base) == 20
        for a, b in zip(base, reordered, strict=True):
            assert a["query"] == b["query"] and a["target"] == b["target"]
            for c in (a, b):
                assert bench.score(c, "elements", {"ref": target_ref(c)})["status"] == "passed"


@pytest.mark.parametrize("xy", [[True, 1], [-1, 0], [800, 0], [1, 600], [3], [1, 2, 3]])
def test_strict_pixels(xy):
    assert bench.score(case(), "pixels", {"point": xy})["status"] == "invalid_point"


def test_default_runs_real_matcher_without_asserting_a_fixed_score():
    summary = bench.report()["summary"]["elements"]
    assert (summary["total"], summary["recall_trials"], summary["recalled"]) == (100, 80, 60)
    assert sum(summary["outcomes"].values()) == 100
    assert summary["jpeg_bytes"] == 0


def test_export_and_replay(tmp_path):
    root = tmp_path / "inputs"
    bench.export(root)
    samples = (root / "requests.jsonl").read_text().splitlines()
    assert len(samples) == 300
    for s in samples:
        row = json.loads(s)
        if row.get("image"):
            assert (root / row["image"]).is_file()
    r = bench.report({(case()["id"], "elements"): {"ref": target_ref(case())}})
    assert r["summary"]["elements"]["outcomes"] == {"passed": 1, "missing": 99}
    assert r["summary"]["pixels"]["outcomes"] == {"missing": 100}


def test_duplicate_predictions_are_errors(tmp_path):
    file = tmp_path / "rows.jsonl"
    valid = bench.inputs(case(), "both")[0] | {"response": {"abstain": True}}
    file.write_text((json.dumps(valid) + "\n") * 2)
    with pytest.raises(ValueError, match="duplicate"):
        bench.load(file)


def test_matched_views_report_fixes_and_losses_separately():
    observations = [
        dict(id=key, view=mode, status=state)
        for key, states in [
            ("a", ("wrong_target", "passed")),
            ("b", ("passed", "invalid_point")),
            ("c", ("passed", "missing")),
        ]
        for mode, state in zip(("elements", "pixels"), states)
    ]
    r = bench.paired(observations, ("elements", "pixels"))["elements_to_pixels"]
    assert r == dict(matched=2, unpaired=["c"], fixed=["a"], regressed=["b"])


def test_relabeling_a_valid_id_cannot_invent_a_fix(tmp_path):
    a, b = [c for c in bench.cases(True) if c["query"] == "Save button" and c["change"] == "base"]
    assert target_ref(a) == target_ref(b)
    path = tmp_path / "predictions.jsonl"
    one = bench.inputs(a, "elements")[0] | {"response": {"ref": 4}}
    two = bench.inputs(b, "both")[0] | {"response": {"ref": target_ref(b)}}

    def save():
        path.write_text(json.dumps(one) + "\n" + json.dumps(two) + "\n", encoding="utf-8")

    save()
    r = bench.report(bench.load(path, True), True)
    assert r["paired"]["elements_to_both"]["matched"] == 0
    two["id"] = one["id"]
    save()
    with pytest.raises(ValueError, match="digest"):
        bench.load(path, True)


@pytest.mark.parametrize("change", [{"view": "both"}, {"request_sha256": None}, {"request_sha256": "0" * 64}])
def test_prediction_must_carry_the_exact_view_digest(change, tmp_path):
    path = tmp_path / "predictions.jsonl"
    row = bench.inputs(case(), "elements")[0] | {"response": {"ref": 1}} | change
    path.write_text(json.dumps(row), encoding="utf-8")
    with pytest.raises(ValueError, match="digest"):
        bench.load(path)


def test_snapshot_compares_both_orientations_without_trusting_row_order(monkeypatch):
    def higher(c):
        if c["query"] == "Save button" and c["change"] == "base" and c["density"] == "sparse":
            return {
                "ref": next(n for n, item in c["table"].elements.items() if item.get("title") in ("Save", "Save As"))
            }
        return {"abstain": True}

    monkeypatch.setattr(bench, "choose", higher)
    old = bench.snapshot()
    c = case()
    monkeypatch.setattr(
        bench, "choose", lambda task: {"ref": target_ref(task)} if task["change"] == "base" else higher(task)
    )
    new = bench.snapshot()
    assert len(new["trials"]) == 200
    new["trials"].reverse()
    result = bench.compare(old, new)
    assert result["summary"]["all"]["default"]["paired"] == len(result["trials"]) == 100
    base = result["summary"]["base"]
    assert base["default"]["fixed"] == 20 and base["mirror"]["fixed"] == 19
    assert base["default"]["before"] == {"wrong_target": 1, "abstained": 19}
    assert base["default"]["after"] == base["mirror"]["after"] == {"passed": 20}
    assert base["position_sensitive"] == {"before": [c["id"]], "after": []}
    first = result["trials"][0]
    assert first["query"] == c["query"] and first["default"]["id"] == c["id"]
    assert first["default"]["before"]["label"] == "Save As"
    assert first["default"]["after"]["label"] == first["mirror"]["after"]["label"] == "Save"
    assert bench.compare(new, old)["summary"]["base"]["default"]["regressed"] == 20


def test_declining_to_guess_is_separate_from_explicit_clarification(monkeypatch):
    monkeypatch.setattr(bench, "choose", lambda c: {"ref": 1})
    old = bench.snapshot(ambiguous=True)
    monkeypatch.setattr(bench, "choose", lambda c: {"abstain": True})
    new = bench.snapshot(ambiguous=True)
    result = bench.compare(old, new)
    group = result["summary"]["all"]["default"]
    assert group["before"] == {"false_pick": 20} and group["after"] == {"abstained": 20}
    assert group["fixed"] == group["regressed"] == 0
    assert group["responses"] == {"before": {"ref": 20}, "after": {"abstain": 20}}
    assert result["summary"]["all"]["position_sensitive"] is None
    new["trials"][0]["response"] = {"clarify": True}
    with pytest.raises(ValueError):
        bench.compare(old, new)


def test_live_snapshot_only_scores_an_observed_tool_question(monkeypatch):
    from freefall.live.agent import LiveAgent

    async def missed(self, target):
        return {"ok": True, "found": False}

    async def asked(self, target):
        return {"ok": False, "found": False, "clarify": True}

    monkeypatch.setattr(LiveAgent, "tool_find", missed)
    old = bench.snapshot(ambiguous=True, live_find=True)
    monkeypatch.setattr(LiveAgent, "tool_find", asked)
    new = bench.snapshot(ambiguous=True, live_find=True)
    group = bench.compare(old, new)["summary"]["all"]["mirror"]
    assert group["before"] == {"abstained": 20} and group["after"] == {"passed": 20} and group["fixed"] == 20
    assert group["responses"]["after"] == {"clarify": 20}
    with pytest.raises(ValueError):
        bench.compare(bench.snapshot(ambiguous=True), new)


@pytest.mark.parametrize("damage", ["missing", "duplicate", "input", "geometry", "view", "set", "response", "id"])
def test_incomplete_or_mismatched_observations_cannot_improve_a_comparison(damage):
    old, new = bench.snapshot(), bench.snapshot()
    first = new["trials"][0]
    if damage == "missing":
        new["trials"].pop()
    elif damage == "duplicate":
        new["trials"][-1] = first
    elif damage == "input":
        first["request_sha256"] = "0" * 64
    elif damage == "geometry":
        first["candidates_sha256"] = "0" * 64
    elif damage == "view":
        new["view"] = "pixels"
    elif damage == "set":
        new = bench.snapshot(ambiguous=True)
    elif damage == "response":
        first["response"] = {"ref": 999}
    else:
        last = new["trials"][-1]
        first["id"], last["id"] = last["id"], first["id"]
    with pytest.raises(ValueError):
        bench.compare(old, new)


def test_compare_cli_checks_both_files_and_rejects_single_orientation_flags(tmp_path, capsys):
    path = tmp_path / "ax.json"
    assert bench.main(["--snapshot", "--ambiguous", "--live-find"]) == 0
    path.write_text(capsys.readouterr().out, encoding="utf-8")
    assert bench.main(["--compare", str(path), str(path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["source"] == "live_find" and report["ambiguous"]
    assert report["summary"]["all"]["default"]["paired"] == 20
    assert report["summary"]["all"]["mirror"]["fixed"] == 0
    for args in (["--snapshot", "--mirror"], ["--live-find"], ["--compare", str(path), str(path), "--mirror"]):
        with pytest.raises(SystemExit):
            bench.main(args)
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit):
        bench.main(["--compare", str(path), str(path)])
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "reply",
    [
        {"ok": False, "found": False, "error": "offline"},
        {"ok": True, "found": False, "clarify": "true"},
        {"ok": False, "found": False, "clarify": True, "ref": "t1"},
    ],
)
def test_live_errors_and_inconsistent_tool_replies_are_not_answers(monkeypatch, reply):
    from freefall.live.agent import LiveAgent

    async def broken(self, target):
        return reply

    monkeypatch.setattr(LiveAgent, "tool_find", broken)
    with pytest.raises(ValueError):
        bench.snapshot(ambiguous=True, live_find=True)


def test_raw_candidate_size_binds_a_snapshot_even_if_the_center_stays_put():
    c = case()
    before = bench._signature(c)
    control = c["table"].elements[1]
    control["x"] += 1
    control["w"] -= 2
    after = bench._signature(c)
    assert before["request_sha256"] == after["request_sha256"]
    assert before["candidates_sha256"] != after["candidates_sha256"]
