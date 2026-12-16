"""Account for all benchmark calls, including retries and unsuccessful tasks.

Prices are explicit local inputs. A missing unit price or usage counter
keeps the total and cost per success unknown. No network or model calls.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from freefall.telemetry import iter_run

# Counts are raw tokens, milliseconds of audio, or individual requests.
SCALE = {
    "input": 1_000_000,
    "output": 1_000_000,
    "cached": 1_000_000,
    "image": 1_000_000,
    "audio_ms": 60_000,
    "requests": 1,
}


def number(x):
    if type(x) not in (int, float, Decimal, str):
        raise ValueError("invalid quantity")
    v = Decimal(str(x))
    if not v.is_finite() or v < 0:
        raise ValueError("expected nonnegative quantity")
    return v


def money(value):
    return format(value, "f") if value is not None else None


def estimated(record):
    flag = record.get("estimated", False)
    if type(flag) is not bool:
        raise ValueError("estimated must be a boolean")
    return flag


def planner_task(path, model):
    """Only planner tokens are present in old turn logs. Never read a folder."""
    calls = []
    for row in iter_run(path):
        if row["type"] == "turn_done":
            calls.append(
                dict(
                    id=str(len(calls) + 1),
                    role="planner",
                    model=model,
                    usage=dict(input=row.get("input_tokens"), output=row.get("output_tokens")),
                )
            )
    if not calls:
        raise ValueError("no planner usage rows")
    return dict(id="planner-only", verified=None, calls=calls)


def calculate(tasks, book):
    currency = book["currency"]
    if not isinstance(currency, str) or not currency:
        raise ValueError("missing currency")
    prices = {}
    sources = {}
    for name, record in book["models"].items():
        if not record["source"] or not record["date"]:
            raise ValueError("missing price provenance")
        date.fromisoformat(record["date"])
        for unit, price in record["rates"].items():
            if unit not in SCALE:
                raise ValueError("unknown price unit")
            prices[name, unit] = number(price)
        sources[name] = dict(source=record["source"], date=record["date"], estimated=estimated(record))
    tasks_seen = set()
    calls_seen = set()
    parts = defaultdict(Decimal)
    projections = defaultdict(Decimal)
    estimated_calls = 0
    costs = []
    missing = []
    successes = 0
    unknown_goals = 0
    fully_priced = 0
    measured = 0
    price_known = 0
    planned_units = 0
    for task in tasks:
        tid = task["id"]
        if not isinstance(tid, str) or not tid or tid in tasks_seen:
            raise ValueError("invalid or duplicate task")
        tasks_seen.add(tid)
        verified = task["verified"]
        if verified is not None and type(verified) is not bool:
            raise ValueError("invalid task verdict")
        successes += verified is True
        unknown_goals += verified is None
        if not task["calls"] and task.get("no_calls") is not True:
            raise ValueError("declare no_calls explicitly for a local shortcut")
        cost = Decimal(0)
        estimate = Decimal(0)
        includes_estimates = False
        gap = len(missing)
        for c in task["calls"]:
            call = c["id"]
            if not isinstance(call, str) or not call or (tid, call) in calls_seen:
                raise ValueError("invalid or duplicate final call usage")
            calls_seen.add((tid, call))
            role, model, usage = c["role"], c["model"], c["usage"]
            if not role or not model or not isinstance(usage, dict) or not usage:
                raise ValueError("expected a final usage record")
            projected = estimated(c) or sources.get(model, {}).get("estimated", False)
            includes_estimates |= projected
            estimated_calls += projected
            expected = {unit for name, unit in prices if name == model}
            valid = True
            for unit in sorted(expected | usage.keys()):
                if unit not in SCALE:
                    raise ValueError("unknown usage unit")
                planned_units += 1
                raw = usage.get(unit)
                qty = None if raw is None else number(raw)
                if qty is not None and unit != "audio_ms" and qty != int(qty):
                    raise ValueError("counts must be integers")
                rate = prices.get((model, unit))
                measured += qty is not None
                price_known += rate is not None
                if qty is None or rate is None:
                    missing.append(
                        dict(
                            task=tid,
                            call=call,
                            model=model,
                            unit=unit,
                            missing_usage=qty is None,
                            missing_price=rate is None,
                        )
                    )
                    valid = False
                    continue
                amount = qty * rate / SCALE[unit]
                if projected:
                    projections[role] += amount
                    estimate += amount
                else:
                    parts[role] += amount
                    cost += amount
            fully_priced += valid and not projected
        costs.append(
            dict(
                id=tid,
                verified=verified,
                known_subtotal=money(cost),
                estimated_subtotal=money(estimate),
                has_estimates=includes_estimates,
                complete=len(missing) == gap and not includes_estimates,
            )
        )
    if not costs:
        raise ValueError("empty benchmark")
    known = sum(parts.values(), Decimal(0))
    projected_cost = sum(projections.values(), Decimal(0))
    combined = known + projected_cost if estimated_calls and not missing else None
    complete = None if missing or estimated_calls else known
    per_success = complete / successes if complete is not None and successes and not unknown_goals else None
    return dict(
        schema="task-cost-v1",
        currency=currency,
        sources=sources,
        tasks=len(costs),
        verified=successes,
        unknown_goals=unknown_goals,
        calls=len(calls_seen),
        complete_calls=fully_priced,
        estimated_calls=estimated_calls,
        estimated_subtotal=money(projected_cost),
        projected_total=money(combined),
        projected_per_success=money(
            combined / successes if combined is not None and successes and not unknown_goals else None
        ),
        usage_known=measured,
        price_known=price_known,
        planned_units=planned_units,
        known_subtotal=money(known),
        total=money(complete),
        cost_per_success=money(per_success),
        cost_per_call=money(complete / len(calls_seen)) if complete is not None and calls_seen else None,
        per_100_tasks=money(complete * 100 / len(costs)) if complete is not None else None,
        known_by_role={k: money(v) for k, v in sorted(parts.items())},
        estimated_by_role={k: money(v) for k, v in sorted(projections.items())},
        missing=missing,
        task_rows=costs,
    )


def demo():
    # Fictional prices, chosen for easy independent arithmetic.
    prices = {
        "text": {"input": "2", "output": "4"},
        "images": {"image": "1"},
        "speech": {"audio_ms": "0.03"},
        "decision": {"requests": "0.001"},
        "tool": {"requests": "0.01"},
    }
    book = dict(
        currency="demo",
        models={
            name: dict(source="synthetic fixture", date="2026-01-01", rates=rates) for name, rates in prices.items()
        },
    )
    tasks = []
    for name, usage in [
        ("text", {"input": 1000, "output": 10}),
        ("images", {"image": 2100}),
        ("speech", {"audio_ms": 30000}),
        ("decision", {"requests": 1}),
        ("tool", {"requests": 2}),
        ("retry", {"input": 500, "output": 3}),
    ]:
        for variant in ("complete", "no-usage", "no-price", "failed"):
            terminal = dict(id="1", role=name, model="text" if name == "retry" else name, usage=usage.copy())
            if variant == "no-usage":
                terminal["usage"][next(iter(usage))] = None
            if variant == "no-price":
                terminal["model"] = "unknown"
            calls = [terminal]
            if name == "retry":
                calls.append(dict(id="2", role="planner", model="text", usage=dict(input=600, output=20)))
            tasks.append(dict(id=name + "-" + variant, verified=variant != "failed", calls=calls))
    return dict(prices=book, tasks=tasks)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--ledger", type=Path, help="JSON with prices and tasks")
    mode.add_argument("--emit-demo", action="store_true")
    mode.add_argument("--planner-log", type=Path, help="single local JSONL file, planner tokens only")
    p.add_argument("--model")
    p.add_argument("--prices", type=Path, help="price JSON for --planner-log")
    args = p.parse_args(argv)
    if bool(args.planner_log) != bool(args.model and args.prices) or (
        not args.planner_log and (args.model or args.prices)
    ):
        p.error("use --planner-log, --model and --prices together")
    if args.emit_demo:
        print(json.dumps(demo(), indent=2))
        return 0
    try:
        if args.planner_log:
            d = dict(
                prices=json.loads(args.prices.read_text(encoding="utf-8"), parse_float=Decimal),
                tasks=[planner_task(args.planner_log, args.model)],
            )
        elif args.ledger:
            d = json.loads(args.ledger.read_text(encoding="utf-8"), parse_float=Decimal)
        else:
            d = demo()
        result = calculate(d["tasks"], d["prices"])
        result["scope"] = "planner_only" if args.planner_log else "ledger" if args.ledger else "synthetic"
    except (ValueError, TypeError, KeyError, InvalidOperation, AttributeError, OSError, OverflowError):
        p.error("invalid ledger, price book or planner log")
    print(json.dumps(result, indent=2))
    return int(result["total"] is None and result["scope"] != "synthetic")


if __name__ == "__main__":
    raise SystemExit(main())
