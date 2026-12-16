import json
from decimal import Decimal

import pytest

from scripts import bench_cost as bench


def prices(**units):
    return {"currency": "demo", "models": {"example": dict(date="2026-01-01", source="synthetic", rates=units)}}


def task(name, verified, **units):
    return dict(id=name, verified=verified, calls=[dict(id="call", model="example", role="planner", usage=units)])


def test_failures_and_retries_count_towards_an_actual_success():
    a = task("a", False, input=20000)
    b = task("b", True, input=20000)
    b["calls"].append(dict(id="retry", model="example", role="retry", usage={"input": 10000}))
    d = bench.calculate([a, b], prices(input="1"))
    assert Decimal(d["total"]) == Decimal("0.05")
    assert d["total"] == d["cost_per_success"] and d["complete_calls"] == 3
    assert Decimal(d["known_by_role"]["retry"]) == Decimal("0.01")


def test_partial_amount_does_not_become_total():
    d = bench.calculate([task("a", True, input=1000)], prices(input="2", output="10"))
    assert d["known_subtotal"] == "0.002" and d["total"] is None and d["cost_per_success"] is None
    assert d["missing"][0]["missing_usage"] and not d["missing"][0]["missing_price"]


def test_unpriced_model_never_inherits_a_fallback():
    t = task("a", True, input=1000)
    t["calls"][0]["model"] = "other"
    d = bench.calculate([t], prices(input="2"))
    assert d["total"] is None and d["price_known"] == 0 and d["usage_known"] == 1


def test_units_and_cached_tokens():
    t = task("a", True, audio_ms=30000, input=1000, cached=500, requests=3)
    d = bench.calculate([t], prices(audio_ms=".03", input="2", cached="1", requests=".01"))
    assert Decimal(d["cost_per_success"]) == Decimal("0.0475")


@pytest.mark.parametrize("verdict", [False, None])
def test_zero_price_does_not_imply_a_success(verdict):
    d = bench.calculate([task("control", verdict, input=2000)], prices(input=0))
    assert d["total"] == "0" and d["cost_per_success"] is None


def test_explicit_shortcut_needs_no_pricing():
    t = dict(id="shortcut", verified=True, no_calls=True, calls=[])
    d = bench.calculate([t], prices(input=1))
    assert d["cost_per_call"] is None and d["cost_per_success"] == "0"
    t.pop("no_calls")
    with pytest.raises(ValueError):
        bench.calculate([t], prices(input=1))


def test_duplicate_final_usage_does_not_double_bill():
    t = task("a", True, input=100)
    t["calls"] *= 2
    with pytest.raises(ValueError, match="duplicate"):
        bench.calculate([t], prices(input=1))


@pytest.mark.parametrize("n", [-1, True, 1.2, "Infinity", "NaN"])
def test_bad_token_counts(n):
    with pytest.raises(ValueError):
        bench.calculate([task("a", True, input=n)], prices(input=1))


def test_reprice_without_editing_usage():
    t = task("a", True, requests=2)
    assert bench.calculate([t], prices(requests=2))["total"] == "4"
    assert bench.calculate([t], prices(requests=3))["total"] == "6"
    assert t == task("a", True, requests=2)


def test_legacy_log_keeps_missing_counts_unknown(tmp_path, capsys):
    path = tmp_path / "one.jsonl"
    path.write_text('{"type":"turn_done","input_tokens":1000,"text":"do not copy this"}\n')
    book = tmp_path / "prices"
    book.write_text(json.dumps(prices(input=1, output=2)))
    assert bench.main(["--planner-log", str(path), "--model", "example", "--prices", str(book)]) == 1
    text = capsys.readouterr().out
    assert "do not copy this" not in text
    d = json.loads(text)
    assert d["scope"] == "planner_only" and d["unknown_goals"] == 1 and d["total"] is None


def test_price_source_required():
    b = prices(input="1")
    b["models"]["example"]["source"] = ""
    with pytest.raises(ValueError):
        bench.calculate([task("a", True, input=1)], b)


def test_estimated_usage_is_not_an_observed_charge(tmp_path, capsys):
    a, b = task("a", False, input=20000), task("b", True, input=30000)
    a["calls"][0]["estimated"] = True
    path = tmp_path / "mixed.json"
    path.write_text(json.dumps(dict(prices=prices(input=1), tasks=[a, b])))
    assert bench.main(["--ledger", str(path)]) == 1
    r = json.loads(capsys.readouterr().out)
    assert r["estimated_calls"] == r["complete_calls"] == 1
    assert r["known_subtotal"] == "0.03" and r["estimated_by_role"] == {"planner": "0.02"}
    assert r["total"] is r["cost_per_call"] is r["cost_per_success"] is r["per_100_tasks"] is None
    assert r["projected_total"] == r["projected_per_success"] == "0.05"


def test_estimated_zero_rate_and_missing_count_do_not_imply_free_service():
    book = prices(requests=0)
    book["models"]["example"]["estimated"] = True
    a = task("a", True, requests=1)
    d = bench.calculate([a], book)
    assert d["total"] is None and d["projected_total"] == "0" and d["estimated_calls"] == 1
    a["calls"][0]["usage"]["requests"] = None
    incomplete = bench.calculate([a], book)
    assert incomplete["projected_total"] is incomplete["projected_per_success"] is None
    assert incomplete["missing"][0]["missing_usage"]


def test_estimated_price_and_usage_count_once_even_for_unknown_verdict():
    book = prices(requests=1)
    book["models"]["example"]["estimated"] = True
    a = task("a", None, requests=1)
    a["calls"][0]["estimated"] = True
    d = bench.calculate([a], book)
    assert d["estimated_calls"] == 1 and d["projected_total"] == "1"
    assert d["projected_per_success"] is None and d["task_rows"][0]["has_estimates"]


@pytest.mark.parametrize("value", [0, 1, "false", None])
def test_estimated_flag_requires_boolean(value):
    a = task("a", True, requests=1)
    a["calls"][0]["estimated"] = value
    with pytest.raises(ValueError, match="estimated"):
        bench.calculate([a], prices(requests=1))


def test_demo_crosses_six_workloads_and_four_conditions():
    d = bench.demo()
    result = bench.calculate(d["tasks"], d["prices"])
    assert (result["tasks"], result["verified"], result["calls"], result["complete_calls"]) == (24, 18, 28, 16)
    assert result["total"] is None and len(result["missing"]) >= 12
