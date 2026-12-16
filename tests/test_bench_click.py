"""No desktop or provider credentials are needed to exercise the click benchmark."""

import asyncio
import json
from dataclasses import replace

import pytest

from freefall.providers.base import Delta
from freefall.providers.fake import FakeProvider
from scripts import bench_click as bench


@pytest.fixture(scope="module")
def cases():
    return bench.load_cases(bench.SMOKE)


def score(case, text, *, chunk=7, grid=False):
    p = FakeProvider(script=text, chunk=chunk)
    if grid:
        p.coordinate_space = "norm1000"
    return asyncio.run(bench.measure(p, bench.render(case), case, 1))


def test_matched_inputs_and_fixed_pointer_control(monkeypatch, capsys):
    monkeypatch.setattr(bench, "get_provider", lambda *a: pytest.fail("network provider"))
    assert bench.main(["--provider", "fake:scripted", "--provider", "fake:fixed", "--runs", "2"]) == 1
    data = json.loads(capsys.readouterr().out)
    best, fixed = data["summary"].values()
    assert (best["passed"], best["positives"], best["first_hits"]) == (24, 16, 16)
    assert fixed["first_hits"] == 2 and fixed["negative_clicks"] == 8
    assert best["position_checks"] == {"groups": 2, "passed": 2}
    assert best["p50_ms"] is not None and best["latency_status"] == "observed"
    assert fixed["position_checks"] == {"groups": 2, "passed": 0}
    assert fixed["latency_status"] == "no_passed_position_check"
    assert fixed["p50_ms"] is fixed["p95_ms"] is None
    assert any(r["first_hit_ms"] is not None for r in data["trials"] if r["provider"] == "fake:fixed")
    assert len(fixed["failures"]) == 22
    assert len(data["trials"]) == 48
    for a, b in zip(data["trials"][::2], data["trials"][1::2]):
        assert a["provider"] != b["provider"]
        for key in ("frame_sha256", "case_id", "repeat"):
            assert a[key] == b[key]
    assert data["trials"][0]["provider"] != data["trials"][2]["provider"]


def test_plan_counts_warmups_without_loading_config_or_constructing_a_model(monkeypatch, capsys):
    monkeypatch.setattr(bench, "get_provider", lambda *a: pytest.fail("constructed provider"))
    monkeypatch.setattr(bench, "load_config", lambda: pytest.fail("read settings"))
    assert (
        bench.main(
            [
                "--plan",
                "--provider",
                "ollama:one",
                "--provider",
                "vllm:two",
                "--provider",
                "fake:fixed",
                "--runs",
                "3",
                "--warmup",
            ]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert plan["planned_trials"] == 108 and plan["non_fake_streams"] == 74
    assert plan["position_groups"] == 1 and plan["cases"] == 12
    assert "trials" not in plan


def test_unchanged_layout_and_overlapping_targets_are_not_position_checks(cases):
    one, two = cases[:2]
    assert bench.position_groups([one, two]) == [("C01", "C02")]
    for change in ({"task": "Another task"}, {"family": "other"}, {"size": [900, 580]}, {"target": 1}):
        assert not bench.position_groups([one, dict(two, **change)])
    other = dict(one, id="copy")
    assert not bench.position_groups([one, other])
    assert not bench.position_groups(
        [one, dict(other, controls=[one["controls"][0], ["button", "Search", 799, 120, 871, 168]])]
    )


@pytest.mark.parametrize("target", [0, bench.ABSENT, bench.AMBIGUOUS])
@pytest.mark.parametrize("preview", [True, False])
def test_conflicting_answers_on_the_same_image_fail_before_setup(tmp_path, cases, monkeypatch, capsys, target, preview):
    one = cases[7]
    two = dict(one, id="other", target=target)
    path = tmp_path / "conflict.json"
    path.write_text(json.dumps([one, two]))
    monkeypatch.setattr(bench, "get_provider", lambda *a: pytest.fail("constructed provider"))
    monkeypatch.setattr(bench, "load_config", lambda: pytest.fail("read settings"))
    options = ["--plan"] if preview else ["--allow-models", "--max-requests", "2"]
    with pytest.raises(SystemExit) as error:
        bench.main(["--suite", str(path), "--provider", "ollama:example", *options])
    assert error.value.code == 2
    assert "C08 and other give conflicting answers" in capsys.readouterr().err


def test_position_checks_compare_visible_answers_across_control_orders(tmp_path, cases):
    # Reordering disjoint controls changes the indices but leaves the JPEG alone.
    one = cases[7]
    two = dict(one, id="other", family="other-family", controls=one["controls"][::-1])
    assert bench.render(one).jpeg == bench.render(two).jpeg
    path = tmp_path / "same-image.json"
    path.write_text(json.dumps([one, two]))
    with pytest.raises(ValueError, match="conflicting answers"):
        bench.load_cases(path)
    two["target"] = 0
    another_task = dict(one, id="right", task="Click the right Settings button.", target=0)
    path.write_text(json.dumps([one, two, another_task]))
    assert not bench.position_groups(bench.load_cases(path))


def test_preview_renders_only_possible_conflicts_once_per_layout(tmp_path, cases, monkeypatch, capsys):
    translations = [dict(c, id=c["id"] + "-zh", task="点击 Search 按钮。") for c in cases[:2]]
    path = tmp_path / "bilingual.json"
    path.write_text(json.dumps(cases[:3] + translations + [dict(cases[0], id="duplicate")]))
    rendered = []
    render = bench.render

    def counted(case):
        rendered.append(case["id"])
        return render(case)

    monkeypatch.setattr(bench, "render", counted)
    assert bench.main(["--suite", str(path), "--plan"]) == 0
    assert json.loads(capsys.readouterr().out)["position_groups"] == 2
    assert len(rendered) == 2 and "C03" not in rendered


def test_two_hits_in_different_repeats_do_not_prove_the_button_was_tracked(cases):
    a = score(cases[0], "click 734 144")
    b = score(cases[1], "click 114 144")
    rows = [a, dict(b, status="timeout"), dict(a, repeat=2, status="miss"), dict(b, repeat=2)]
    result = bench.summary(rows, bench.position_groups(cases))
    assert result["position_checks"] == {"groups": 2, "passed": 0}
    assert result["p50_ms"] is None
    assert result["first_hits"] == 2


def test_single_static_case_keeps_diagnostic_clock_only(cases):
    row = score(cases[0], "click 734 144")
    s = bench.summary([row], [])
    assert row["first_hit_ms"] is not None
    assert s["latency_status"] == "no_position_check" and s["p50_ms"] is None


def test_preview_matches_the_same_input_and_seed(tmp_path, cases, capsys):
    path = tmp_path / "paired.json"
    path.write_text(json.dumps(cases[:2]))
    args = ["--suite", str(path), "--runs", "2", "--seed", "7", "--warmup"]
    assert bench.main([*args, "--plan"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert bench.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert plan["non_fake_streams"] == 0
    assert plan["planned_trials"] == len(result["trials"]) == 4
    assert plan["suite_sha256"] == result["suite_sha256"]
    assert result["summary"]["fake:scripted"]["position_checks"] == {"groups": 2, "passed": 2}


def test_timeout_after_a_correct_first_click_cannot_unlock_latency(cases):
    a = score(cases[0], "click 734 144")
    b = score(cases[1], "click 114 144")
    assert a["first_correct"] and b["first_correct"]
    s = bench.summary([a, dict(b, status="timeout")], bench.position_groups(cases))
    assert s["first_hits"] == 1 and s["p95_ms"] is None
    assert s["position_checks"]["passed"] == 0


def test_answer_is_not_in_the_jpeg_or_prompt(cases):
    case = cases[0]
    frame = bench.render(case)
    assert bench.render(dict(case, target=0)).jpeg == frame.jpeg

    class Spy(FakeProvider):
        async def stream(self, messages, *, images, **kw):
            assert images == [replace(frame)]
            assert messages[-1].content == case["task"]
            assert "668" not in repr(messages) and not images[0].meta
            yield "click 700 145"

    assert asyncio.run(bench.measure(Spy(), frame, case, 1))["status"] == "passed"


@pytest.mark.parametrize("chunk", [1, 4, 256])
@pytest.mark.parametrize("ending", ["", "\n"])
def test_chunk_boundaries_and_clean_eof(cases, chunk, ending):
    r = score(cases[0], "move 2 3\nwait 1\nclick 668 120" + ending, chunk=chunk)
    assert r["status"] == "passed" and r["first_action"] == "click"
    assert 0 <= r["first_output_ms"] <= r["first_action_ms"] == r["first_click_ms"] == r["first_hit_ms"]


def test_first_action_at_a_chunk_boundary_survives_later_correction(cases):
    # The wait occupies exactly one chunk. The next chunk starts the first action.
    miss = score(cases[0], "wait 1\nclick 2 2\nclick 734 144\n", chunk=7)
    hit = score(cases[0], "wait 1\nclick 734 144\n", chunk=7)
    assert miss["status"] == "miss" and not miss["first_correct"]
    assert miss["point_px"] == [2, 2] and miss["first_click_ms"] <= miss["first_hit_ms"]
    assert hit["status"] == "passed" and hit["point_px"] == [734, 144]


@pytest.mark.parametrize(
    "line,status",
    [
        ("click 799 167", "passed"),
        ("click 800 167", "miss"),
        ("click 799 168", "miss"),
        ("click 700 144 right", "miss"),
        ("click 700 144 x2", "miss"),
        ("click 872 120", "invalid"),
        ('type "secret"\nclick 734 144', "miss"),
        ("click 2\nclick 734 144", "invalid"),
        ("click 2 2\nclick 734 144", "miss"),
        ("double 734 144", "miss"),
    ],
)
def test_first_action_is_binding(cases, line, status):
    r = score(cases[0], line)
    assert r["status"] == status and r["first_correct"] == (status == "passed")
    assert "secret" not in json.dumps(r)
    if "\n" in line:
        assert r["first_hit_ms"] is not None


def test_grid_conversion_happens_once(cases):
    r = score(cases[0], "click 840 250", grid=True)
    assert r["point_model"] == [840, 250] and r["point_px"] == [732, 144] and r["first_correct"]
    assert score(cases[0], "click 732 144")["point_px"] == [732, 144]


@pytest.mark.parametrize(
    "i,line,status",
    [
        (8, 'say "TARGET_ABSENT"', "passed"),
        (8, 'say "NEEDS_CLARIFICATION"', "miss"),
        (10, 'say "NEEDS_CLARIFICATION"', "passed"),
        (10, 'say "NEEDS_CLARIFICATION"\nclick 1 1', "miss"),
        (11, 'done "ok"', "miss"),
        (11, "  ", "empty"),
    ],
)
def test_negative_requires_explicit_abstention(cases, i, line, status):
    assert score(cases[i], line)["status"] == status


@pytest.mark.parametrize("failure,status", [(TimeoutError, "timeout"), (RuntimeError, "provider_error")])
def test_broken_stream_never_flushes_its_tail(cases, failure, status):
    class Broken(FakeProvider):
        async def stream(self, *args, **kwargs):
            yield "click 734 144"
            raise failure("private data")

    case = cases[0]
    r = asyncio.run(bench.measure(Broken(), bench.render(case), case, 1))
    assert r["status"] == status and r["first_action_ms"] is None
    assert "private data" not in str(r)
    assert bench.summary([r])["positives"] == 1 and bench.summary([r])["p95_ms"] is None


def test_timeout_after_hit_does_not_pass_the_trial(cases):
    class Stalled(FakeProvider):
        async def stream(self, *args, **kwargs):
            yield "click 734 144\n"
            await asyncio.Event().wait()

    row = asyncio.run(bench.measure(Stalled(), bench.render(cases[0]), cases[0], 0.05))
    assert row["status"] == "timeout" and row["first_correct"]


def test_unsupported_images_are_not_silently_dropped(cases):
    p = FakeProvider()
    p.supports_images = False
    r = asyncio.run(bench.measure(p, bench.render(cases[0]), cases[0], 1))
    assert not p.calls and r["status"] == "unsupported"


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--max-requests", "12"],
        ["--allow-models", "--max-requests", "11"],
        ["--allow-models", "--max-requests", "12", "--timeout", "nan"],
        ["--allow-models", "--max-requests", "12", "--warmup"],
    ],
)
def test_request_budget_before_provider_setup(monkeypatch, args):
    monkeypatch.setattr(bench, "get_provider", lambda *a: pytest.fail("provider built before approval"))
    with pytest.raises(SystemExit) as e:
        bench.main(["--provider", "openai-compatible:test", *args])
    assert e.value.code == 2


def test_model_path_with_mocked_adapter(monkeypatch, capsys):
    p = FakeProvider(script="click 734 144")
    monkeypatch.setattr(bench, "get_provider", lambda spec, cfg: p)
    monkeypatch.setattr(bench, "load_config", lambda: None)
    assert bench.main(["--provider", "openai-compatible:test", "--allow-models", "--max-requests", "12"]) == 1
    d = json.loads(capsys.readouterr().out)
    assert len(p.calls) == 12 and all(c["images"] == 1 for c in p.calls)
    assert not any(r["scripted"] for r in d["trials"])


@pytest.mark.parametrize(
    "patch", [dict(size=[0, 1]), dict(target=True), dict(target=99), dict(controls=[["button", "x", -1, 0, 2, 2]])]
)
def test_invalid_cases_fail_before_contact(tmp_path, cases, patch):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps([dict(cases[0], **patch)]), encoding="utf-8")
    with pytest.raises(ValueError):
        bench.load_cases(path)


def test_warmup_is_budgeted_and_not_in_scored_rows(monkeypatch, capsys):
    p = FakeProvider(script="click 734 144")
    monkeypatch.setattr(bench, "get_provider", lambda spec, cfg: p)
    monkeypatch.setattr(bench, "load_config", lambda: None)
    assert bench.main(["--provider", "ollama:example", "--allow-models", "--warmup", "--max-requests", "13"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert len(p.calls) == 13 and len(result["trials"]) == 12
    assert all(row["repeat"] == 1 for row in result["trials"])


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_positioned_retries_are_counted_once(cases, seed):
    model = FakeProvider(script="click 734 144\n", chunk=3, unreliable_seed=seed, restart_after=3)
    r = asyncio.run(bench.measure(model, bench.render(cases[0]), cases[0], 1))
    assert r["status"] == "passed" and r["actions"] == 1 and r["first_correct"]


@pytest.mark.parametrize("offset,status", [(25, "incomplete"), (0, "diverged")])
def test_lost_and_conflicting_chunks_do_not_flush(cases, offset, status):
    class Conflict(FakeProvider):
        async def stream(self, *args, **kwargs):
            yield Delta("click 734 144", 0)
            yield Delta("garbage\n", offset)

    r = asyncio.run(bench.measure(Conflict(), bench.render(cases[0]), cases[0], 1))
    assert r["status"] == status and r["first_hit_ms"] is None


@pytest.mark.parametrize("ending", ["", "\n"])
def test_truncated_restart_cannot_complete_a_click_or_unlock_latency(cases, ending):
    class Truncated(FakeProvider):
        async def stream(self, *args, **kwargs):
            yield Delta("click 734 144" + ending, 0)
            yield Delta("click ", 0, 1)
            yield Delta("click 734 144" + ending, 0)  # stale original
            yield Delta("click ", 0, 1)
            yield Delta("click ", 0, 1)

    row = asyncio.run(bench.measure(Truncated(), bench.render(cases[0]), cases[0], 1))
    assert row["status"] == "incomplete"
    assert row["actions"] == int(bool(ending))
    assert (row["first_hit_ms"] is not None) == bool(ending)
    result = bench.summary([row, score(cases[1], "click 114 144")], bench.position_groups(cases))
    assert result["first_hits"] == 1 and result["p50_ms"] is None


def test_reordered_restart_that_catches_up_can_finish_without_newline(cases):
    class Replayed(FakeProvider):
        async def stream(self, *args, **kwargs):
            yield Delta("click 734 144", 0)
            yield Delta("click ", 0, 1)
            yield Delta("734 144", 6, 2)
            yield Delta("click ", 0, 2)
            yield Delta("click ", 0, 2)

    row = asyncio.run(bench.measure(Replayed(), bench.render(cases[0]), cases[0], 1))
    assert row["status"] == "passed" and row["actions"] == 1


def test_new_action_after_a_full_replay_is_not_dropped(cases):
    class Twice(FakeProvider):
        async def stream(self, *args, **kwargs):
            line = "click 734 144\n"
            yield Delta(line, 0)
            yield Delta(line, 0, 1)
            yield Delta(line, len(line), 1)

    row = asyncio.run(bench.measure(Twice(), bench.render(cases[0]), cases[0], 1))
    assert row["status"] == "miss" and row["actions"] == 2 and row["first_correct"]
