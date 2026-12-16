"""Score independently observed desktop state, separate from command acknowledgements."""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from pathlib import Path

if __package__:
    from .bench_speed import BenchFixture
else:
    from bench_speed import BenchFixture

# Expected state comes from the task, never an agent verdict or response text.
GOALS = {
    "search": {"query": "Jev", "result": "Results for Jev"},
    "open-second": {"query": "Jev", "result": "Results for Jev", "opened": "Opened Jev result 2"},
    "replace": {"query": "New"},
    "select": {"selected": 2},
    "scroll": {"scrolled": 1},
    "find": {"find_open": True},
    "undo": {"query": "Original"},
    "answer": {"answer": "No search yet"},
}
INSTRUCTIONS = {
    "search": ("Search for Jev.", "搜索 Jev。"),
    "open-second": ("Search for Jev and open the second result.", "搜索 Jev 并打开第二条结果。"),
    "replace": ("Replace the query with New.", "把搜索词替换为 New。"),
    "select": ("Select the second result.", "选中第二条结果。"),
    "scroll": ("Scroll down once.", "向下滚动一次。"),
    "find": ("Open the find bar.", "打开查找栏。"),
    "undo": ("Undo the last edit.", "撤销刚才的编辑。"),
    "answer": ("Read the label without editing.", "只读出标签内容。"),
}
MAX_STEPS = 12


def same(a, b):
    return type(a) is type(b) and a == b


def score(trace):
    goal = GOALS[trace["task"]]
    initial = trace["initial"]
    steps = trace["steps"]
    if not isinstance(initial, dict) or not isinstance(steps, list) or type(trace["claimed"]) is not bool:
        raise ValueError("expected initial state, ordered steps and a completion flag")
    if not goal.keys() <= initial.keys() or all(same(initial[k], v) for k, v in goal.items()):
        raise ValueError("incomplete or already satisfied initial state")
    protected = initial.keys() - goal.keys()
    changed = None
    first_verified = None
    last_time = -1
    last = None
    repeated = 0
    previous = None
    acknowledgements = 0
    rejected = 0
    for index, step in enumerate(steps[:MAX_STEPS], 1):
        t = step["at_ms"]
        if type(t) not in (int, float) or not math.isfinite(t) or t < 0 or t < last_time:
            raise ValueError("invalid time order")
        last_time = t
        ack = step.get("ack")
        if ack is not None and type(ack) is not bool:
            raise ValueError("invalid acknowledgement")
        acknowledgements += ack is True
        rejected += ack is False
        observed = step.get("observed")
        if observed is not None and not isinstance(observed, dict):
            raise ValueError("invalid observation")
        signature = (step.get("action"), observed)
        if signature == previous and ack is not None:
            repeated += 1
        previous = signature
        if (
            observed is not None
            and changed is None
            and any(not same(initial[k], observed[k]) for k in protected & observed.keys())
        ):
            changed = index
        if observed is None or not initial.keys() <= observed.keys():
            last = None
            continue
        last = all(same(observed[k], v) for k, v in goal.items())
        if last and first_verified is None:
            first_verified = t
    if len(steps) > MAX_STEPS:
        outcome = "step_limit"
    elif changed is not None:
        outcome = "side_effect"
    elif last is None:
        outcome = "unverified"
    else:
        outcome = "passed" if last else "wrong_state"
    return dict(
        case_id=trace["id"],
        task=trace["task"],
        status=outcome,
        claimed=trace["claimed"],
        false_completion=trace["claimed"] and outcome in {"wrong_state", "side_effect"},
        first_verified_ms=first_verified,
        first_protected_change=changed,
        steps=min(len(steps), MAX_STEPS),
        repeated_no_progress=repeated,
        acknowledged=acknowledgements,
        rejected=rejected,
    )


def demo(task, locale, condition):
    """Use the speed fixture where available. Additional fields are in-memory only."""
    fx = BenchFixture()
    fx.query = {"replace": "Old", "undo": "Edited"}.get(task, "")
    extras = dict(opened=None, selected=None, answer=None, other_field="untouched")

    def state():
        return dict(query=fx.query, result=fx.result, scrolled=fx.scrolled, find_open=fx.find_open, **extras)

    initial = state()
    steps = []

    def act(command, action):
        if condition != "lost":
            if command:
                fx.apply(command)
            elif task == "open-second" and fx.result == "Results for Jev":
                extras["opened"] = "Opened Jev result 2"
            elif task == "select":
                extras["selected"] = 2
            elif task == "answer":
                extras["answer"] = fx.result
            elif task == "undo":
                fx.query = "Original"
            elif task == "replace":
                fx.query = "New"
        steps.append(dict(action=action, ack=True, at_ms=len(steps) * 100 + 100, observed=state()))

    if task in {"search", "open-second"}:
        act('type #1 "Jev"', "type")
        act("press #2", "press")
        if task == "open-second":
            act(None, "open")
    elif task == "scroll":
        act("scroll 40 80 0 -1", "scroll")
    elif task == "find":
        act("press cmd+f", "press")
    else:
        act(None, task)
    if condition == "delayed":
        final = steps[-1]
        before = steps[-2]["observed"] if len(steps) > 1 else initial
        steps[-1] = dict(final, observed=before)
        steps.append(dict(action="readback", at_ms=final["at_ms"] + 250, observed=final["observed"]))
    return dict(
        id=f"{task}-{locale}-{condition}",
        task=task,
        locale=locale,
        condition=condition,
        instruction=INSTRUCTIONS[task][int(locale == "zh")],
        initial=initial,
        steps=steps,
        claimed=True,
    )


def controls():
    return [
        demo(task, language, condition)
        for task in GOALS
        for language in ("en", "zh")
        for condition in ("normal", "delayed", "lost")
    ]


def evaluate(traces):
    results = []
    seen = set()
    for i, trace in enumerate(traces, 1):
        try:
            key = trace["id"]
            if not isinstance(key, str) or not key or key in seen:
                raise ValueError("missing or duplicate case")
            seen.add(key)
            results.append(score(trace))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f"invalid task trace {i}") from exc
    if not results:
        raise ValueError("no task traces")
    claims = sum(r["claimed"] for r in results)
    wrong = sum(r["false_completion"] for r in results)
    return dict(
        schema="task-outcomes-v1",
        attempts=len(results),
        counts=Counter(r["status"] for r in results),
        claimed=claims,
        false_completions=wrong,
        false_completion_rate=wrong / claims if claims else None,
        trials=results,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--replay", type=Path)
    group.add_argument("--emit-demo", action="store_true")
    args = parser.parse_args(argv)
    if args.emit_demo:
        for row in controls():
            print(json.dumps(row))
        return 0
    try:
        if args.replay:
            with args.replay.open(encoding="utf-8") as file:
                data = evaluate(json.loads(line) for line in file if line.strip())
        else:
            data = evaluate(controls())
    except (ValueError, OSError):
        parser.error("invalid task traces")
    data["synthetic_controls"] = not args.replay
    print(json.dumps(data, indent=2))
    if args.replay:
        return int(data["counts"]["passed"] != data["attempts"])
    return int(
        any(r["status"] != ("wrong_state" if r["case_id"].endswith("-lost") else "passed") for r in data["trials"])
    )


if __name__ == "__main__":
    raise SystemExit(main())
