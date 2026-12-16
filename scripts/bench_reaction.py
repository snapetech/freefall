"""Read FixtureApp reaction trials or replay changes of the displayed target.

This is an offline reader. It never opens a window or posts an input event.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import Counter, defaultdict
from pathlib import Path


def nat(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a non-negative integer")
    return value


def score(sample):
    """Compute intervals within the fixture's clock. Do not use frame arrival time."""
    shown = sample.get("visibleAtNs")
    end = sample.get("hitAtNs")
    misses = nat(sample["misses"])
    outcome = sample["outcome"]
    if outcome not in {"hit", "timeout", "cancelled", "withheld"}:
        raise ValueError("invalid trial outcome")
    if (outcome == "hit") != (end is not None) or (shown is None and end is not None):
        raise ValueError("inconsistent hit timestamps")
    if shown is not None:
        nat(shown)
    elapsed = None
    if end is not None:
        elapsed = (nat(end) - shown) / 1_000_000
        if elapsed < 0:
            raise ValueError("activation before appearance")
    phases = None
    if "brainMarks" in sample:
        marks = sample["brainMarks"]
        if marks["clock"] != "session":
            raise ValueError("unknown session clock")
        points = [marks[k] for k in ("frame_t", "decided_t", "posted_t", "acked_t")]
        if any(type(x) not in (float, int) or not math.isfinite(x) for x in points) or points != sorted(points):
            raise ValueError("invalid session timing")
        phases = dict(
            zip(
                ("frame_to_decided", "decided_to_posted", "posted_to_ack"),
                (round((b - a) * 1000, 3) for a, b in zip(points, points[1:])),
                strict=True,
            )
        )
    slot = nat(sample["slot"])
    seq = nat(sample["trial"])
    stale = None
    changes = sample.get("changes", [])
    attempts = sample.get("attempts")
    current = sample.get("targetId")
    tracked = current is not None
    if tracked and (not isinstance(current, str) or not current):
        raise ValueError("invalid initial targetId")
    if sample.get("variant") == "replaced" and (not tracked or not changes):
        raise ValueError("replacement needs distinct targetId values")
    if changes and attempts is None:
        raise ValueError("changing targets require observed attempts")
    if attempts is not None:
        if shown is None:
            raise ValueError("missing appearance")
        stale = 0
        previous = shown
        events = []
        for group, kind in ((changes, "change"), (attempts, "attempt")):
            for event in group:
                t = nat(event["atNs"])
                value = event["slot"]
                identity = event.get("targetId")
                if value is not None and tracked and (not isinstance(identity, str) or not identity):
                    raise ValueError("missing event targetId")
                if identity is not None and (not tracked or value is None):
                    raise ValueError("unexpected event targetId")
                events.append((t, kind, nat(value) if value is not None else None, identity))
        old = set()
        accepted = None
        missed = 0
        for t, kind, value, identity in sorted(events, key=lambda event: event[0]):
            if t <= previous or accepted is not None:
                raise ValueError("ambiguous event order")
            previous = t
            if kind == "change":
                if (value, identity) == (slot, current):
                    raise ValueError("a same-slot replacement needs a new targetId")
                old.add((slot, current))
                slot, current = value, identity
            elif slot is not None and (value, identity) == (slot, current):
                accepted = t
            else:
                missed += 1
                stale += int(value is not None and (value, identity) in old)
        if accepted != end or missed != misses:
            raise ValueError("attempts do not match the fixture result")
    if outcome == "withheld" and (not changes or slot is not None or misses):
        raise ValueError("withheld needs a vanished target and no attempt")
    return dict(
        trial=seq,
        slot=sample["slot"],
        brain_ms=phases,
        delay_ms=nat(sample["delayMs"]),
        signal=sample.get("signal", "fixture"),
        change=sample.get("variant", "stationary"),
        outcome=outcome,
        first_hit=outcome == "hit" and not misses,
        recovered=outcome == "hit" and misses > 0,
        misses=misses,
        stale_attempts=stale,
        appearance_to_hit_ms=elapsed,
        unobserved=shown is None,
    )


def summary(rows):
    values = sorted(r["appearance_to_hit_ms"] for r in rows if r["appearance_to_hit_ms"] is not None)
    stale = [r["stale_attempts"] for r in rows if r["stale_attempts"] is not None]
    return dict(
        trials=len(rows),
        outcomes=Counter(r["outcome"] for r in rows),
        first_hits=sum(r["first_hit"] for r in rows),
        recoveries=sum(r["recovered"] for r in rows),
        misses=sum(r["misses"] for r in rows),
        unobserved=sum(r["unobserved"] for r in rows),
        trials_with_attempt_log=len(stale),
        stale_attempts=sum(stale) if stale else None,
        hit_count=len(values),
        median_ms=statistics.median(values) if values else None,
        p95_nearest_rank_ms=values[math.ceil(0.95 * len(values)) - 1] if values else None,
    )


def read(records):
    info = None
    finished = False
    rows = []
    signatures = []
    for item in records:
        if finished or item.get("guard_tripped"):
            raise ValueError("record after summary or fixture privacy stop")
        for flag in ("controlledWindow", "permissionsGranted"):
            if flag in item and item[flag] is not True:
                raise ValueError("no controlled window or fixture permission")
        event = item["event"]
        if event == "start" and not info:
            if "scale" in item:
                scale = item["scale"]
                if type(scale) not in (float, int) or not math.isfinite(scale) or scale <= 0:
                    raise ValueError("invalid display scale")
            if "overlay" in item and type(item["overlay"]) is not bool:
                raise ValueError("invalid overlay state")
            info = item
            continue
        if not info:
            raise ValueError("expected start")
        if event == "summary":
            if item["trials"] != len(rows):
                raise ValueError("summary count mismatch")
            finished = True
            continue
        if event != "trial" or item.get("clock", "fixture") != "fixture":
            raise ValueError("expected fixture-clock trial")
        r = score(item)
        if r["trial"] != len(rows) + 1:
            raise ValueError("missing, duplicate or unordered trial")
        rows.append(r)
        signatures.append(
            (
                r["trial"],
                r["signal"],
                r["change"],
                r["slot"],
                r["delay_ms"],
                item.get("targetId"),
                [(e["atNs"] - item["visibleAtNs"], e["slot"], e.get("targetId")) for e in item.get("changes", [])],
            )
        )
    if not rows or not info or len(rows) > nat(info["plannedTrials"]):
        raise ValueError("empty or overfull run")
    groups = defaultdict(list)
    for r in rows:
        groups[r["signal"] + "/" + r["change"]].append(r)
    report = dict(
        source=info.get("source", "fixture-log"),
        seed=info["seed"],
        client=info.get("client"),
        device=info.get("device"),
        mode=info.get("mode"),
        model=info.get("model"),
        scale=info.get("scale"),
        overlay=info.get("overlay"),
        controlled_window=info.get("controlledWindow"),
        permissions_granted=info.get("permissionsGranted"),
        planned=info["plannedTrials"],
        complete=finished and len(rows) == info["plannedTrials"],
        summary=summary(rows),
        by_condition={k: summary(g) for k, g in groups.items()},
        trials=rows,
    )
    return report, signatures


def pair(left, right):
    a, x = left
    b, y = right
    if not a["complete"] or not b["complete"] or x != y or (a["seed"], a["source"]) != (b["seed"], b["source"]):
        raise ValueError("only complete runs with matching stimuli can be paired")
    context = ("mode", "device", "scale", "controlled_window", "permissions_granted")
    if any(a[k] != b[k] for k in context) or (
        a["model"] != b["model"] and (a["client"], a["overlay"]) != (b["client"], b["overlay"])
    ):
        raise ValueError("keep the same fixture context, vary only the client setup or the model")
    diffs = [
        j["appearance_to_hit_ms"] - i["appearance_to_hit_ms"]
        for i, j in zip(a["trials"], b["trials"], strict=True)
        if i["outcome"] == j["outcome"] == "hit"
    ]
    return dict(
        left=a,
        right=b,
        missing_context=[
            k for k in (*context, "client", "model", "overlay") if a[k] in (None, "") or b[k] in (None, "")
        ],
        paired_hits=len(diffs),
        median_right_minus_left_ms=statistics.median(diffs) if diffs else None,
    )


def demo(seed):
    """Two signals × three planned delays × four changes × four positions."""
    rng = random.Random(seed)
    yield dict(event="start", source="synthetic", seed=str(seed), plannedTrials=96)
    i = 0
    for signal in ("ax", "pixel"):
        for delay in (100, 500, 1200):
            for variant in ("stationary", "moved", "vanished", "replaced"):
                for pos in rng.sample(range(6), 4):
                    i += 1
                    t = i * 4_000_000_000
                    hit = t + 300_000_000
                    changes = []
                    attempts = []
                    slot = pos
                    outcome = "hit"
                    identity = {}
                    if variant == "replaced":
                        identity["targetId"] = "old"
                        changes.append(dict(atNs=t + 100_000_000, slot=pos, targetId="new"))
                        attempts.append(dict(atNs=t + 200_000_000, slot=pos, targetId="old"))
                    elif variant != "stationary":
                        slot = None if variant == "vanished" else (pos + 1) % 6
                        changes.append(dict(atNs=t + 100_000_000, slot=slot))
                    if variant == "moved":
                        attempts.append(dict(atNs=t + 200_000_000, slot=pos))
                    if variant == "vanished":
                        hit = None
                        outcome = "withheld"
                    else:
                        attempts.append(dict(atNs=hit, slot=slot, **({"targetId": "new"} if identity else {})))
                    yield dict(
                        event="trial",
                        trial=i,
                        signal=signal,
                        variant=variant,
                        slot=pos,
                        delayMs=delay,
                        visibleAtNs=t,
                        hitAtNs=hit,
                        outcome=outcome,
                        misses=int(variant in ("moved", "replaced")),
                        **identity,
                        changes=changes,
                        attempts=attempts,
                    )
    yield dict(event="summary", trials=i)


def load(path):
    with path.open(encoding="utf-8") as f:
        return read(json.loads(line) for line in f if line.strip())


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("log", type=Path, nargs="?")
    p.add_argument("--compare", type=Path)
    p.add_argument("--emit-demo", type=int, metavar="SEED", help="write synthetic JSONL instead of a report")
    args = p.parse_args(argv)
    if args.emit_demo is not None:
        if args.log or args.compare:
            p.error("demo generation does not read logs")
        for event in demo(args.emit_demo):
            print(json.dumps(event))
        return 0
    if args.compare and not args.log:
        p.error("supply two logs to compare")
    try:
        result = load(args.log) if args.log else read(demo(1))
        print(json.dumps(pair(result, load(args.compare)) if args.compare else result[0], indent=2))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        p.error(str(exc) if type(exc) is ValueError else "invalid reaction log")
    return 0 if result[0]["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
