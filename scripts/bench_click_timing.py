"""Check timing eligibility for click-v1 providers and scripted speed clicks."""

from __future__ import annotations

import math
from collections import Counter


def _legacy_fixed_point(trials, field):
    """Only infer a problem from recorded clicks on distinct positive frames."""
    frames = set()
    points = set()
    missed = False
    for row in trials:
        point = row.get(field)
        if row.get("intent") != "click" or point is None:
            continue
        if not isinstance(point, list) or len(point) != 2 or any(type(x) is not int for x in point):
            raise ValueError("invalid first-click point")
        # A fixed grid point scales to different pixels on different frame sizes.
        space = row.get("space") if field == "point_model" else "pixels"
        if not isinstance(space, str) or not space:
            continue
        points.add((space, *point))
        frame = row.get("frame_sha256")
        if isinstance(frame, str) and frame:
            frames.add(frame)
            if row.get("first_correct") is False or ("first_correct" not in row and row.get("status") == "miss"):
                missed = True
    return missed and len(frames) > 1 and len(points) == 1


def click_timing(data, provider, trials):
    """A raw hit cannot override the selected provider's position check."""
    summaries = data["summary"]
    if not any("latency_status" in s or "position_checks" in s for s in summaries.values()):
        if provider == "fake:fixed" or any(_legacy_fixed_point(trials, field) for field in ("point_px", "point_model")):
            return "legacy_fixed_point"
        return None  # Historical timing alone cannot prove a position check passed.
    report = summaries[provider]
    checks = report.get("position_checks")
    if not isinstance(checks, dict):
        raise ValueError("missing position checks")
    groups, passed = checks.get("groups"), checks.get("passed")
    if type(groups) is not int or type(passed) is not int or not 0 <= passed <= groups:
        raise ValueError("invalid position counts")
    expected = "observed" if passed else "no_passed_position_check" if groups else "no_position_check"
    if report.get("latency_status") != expected:
        raise ValueError("inconsistent latency status")

    clicks = [r for r in trials if r["intent"] == "click"]
    hits = [r for r in clicks if r["status"] == "passed"]
    counts = dict(
        trials=len(trials),
        passed=sum(r["status"] == "passed" for r in trials),
        positives=len(clicks),
        first_hits=len(hits),
    )
    if any(k in report and (type(report[k]) is not int or report[k] != n) for k, n in counts.items()):
        raise ValueError("inconsistent click counts")

    def capacity(rows):
        # Each check needs at least two cases from one family in one repeat.
        return sum(n // 2 for n in Counter((r["family"], r["repeat"]) for r in rows).values())

    repeats = data.get("runs", 1)
    if (
        type(repeats) is not int
        or repeats < 1
        or groups % repeats
        or len({r["case_id"] for r in trials}) * repeats != len(trials)
        or any(type(r["repeat"]) is not int or not 1 <= r["repeat"] <= repeats for r in trials)
        or groups > capacity(clicks)
        or passed > capacity(hits)
    ):
        raise ValueError("impossible position counts")
    for r in hits:
        t = r.get("first_hit_ms")
        if r.get("first_correct") is not True or type(t) not in (int, float) or not math.isfinite(t) or t < 0:
            raise ValueError("invalid successful click latency")
    return None if passed else expected


def _button_side(acted):
    """Match one recorded left click to a bench_speed Search button box."""
    if not isinstance(acted, list) or len(acted) != 1 or not isinstance(acted[0], str):
        return None
    parts = acted[0].casefold().split()
    if len(parts) < 3 or parts[0] != "click" or parts[3:] not in ([], ["left"], ["x1"], ["left", "x1"]):
        return None
    if not all(s.isascii() and s.isdecimal() for s in parts[1:3]):
        return None
    try:
        x, y = map(int, parts[1:3])
    except ValueError:  # A numeric string can exceed Python's integer conversion limit.
        return None
    if 120 <= y < 168:
        if 48 <= x < 180:
            return "left"
        if 668 <= x < 800:
            return "right"
    return None


def speed_click_timing(runs, *, complete=True):
    """Return a reason to withhold the action clock, leaving all outcomes intact."""
    if not complete or len(runs) < 2 or not all(r.get("ok") is True and r.get("action_ms") is not None for r in runs):
        return "incomplete_click_series"
    if not any("acted" in r for r in runs):
        return None  # Historical clocks without commands are descriptive only.
    sides = {_button_side(r.get("acted")) for r in runs}
    return None if sides == {"left", "right"} else "unverified_click_positions"
