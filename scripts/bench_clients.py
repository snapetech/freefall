"""Check portable action intentions on synthetic layouts, then compare client readbacks."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from freefall import instant
from freefall.act.events import HeldState, plan_events
from freefall.act.mapping import Mapping
from freefall.commands import Command, parse_line
from freefall.platforms import PLATFORMS

INTENTS = (
    "find",
    "select_all",
    "replace",
    "period",
    "single",
    "double",
    "right",
    "scroll",
    "drag",
    "focus",
    "cancel",
    "readback",
)
LAYOUTS = {"main": Mapping(800, 600, 0, 0, 400, 300), "secondary": Mapping(800, 600, -1200, -120, 1200, 900)}
POINT = (200, 150)
END = (690, 480)


def plan(name, platform):
    mod = "cmd" if platform == "macos" else "control"
    requests = {
        "find": "Open the find bar",
        "select_all": f"Press {mod}+a",
        "period": "Press period",
        "single": "Click",
        "double": "Double click",
        "right": "Right click",
        "scroll": "Scroll down",
        "focus": "Press tab",
        "cancel": "Press Escape",
    }
    if name == "drag":
        return ["drag 200 150 690 480"]
    if name == "readback":
        return ["inspect 100 100 80 60"]
    if name == "replace":
        return [*plan("select_all", platform), 'type "New"']
    intent = instant.match(requests[name], platform=platform, app="Firefox")
    return instant.plan(intent, 800, 600, pointer=POINT) if intent else []


def check(name, platform, mapping, lines):
    """Exercise the shared planner without selecting or opening a native backend."""
    commands = [parse_line(s, width=mapping.shot_w, height=mapping.shot_h) for s in lines]
    if not lines or any(not isinstance(c, Command) for c in commands):
        return "invalid_command"
    if name == "readback":
        return (
            "passed"
            if len(commands) == 1
            and commands[0].verb == "inspect"
            and commands[0].args == {"x": 100, "y": 100, "w": 80, "h": 60}
            else "wrong_region"
        )
    held = HeldState()
    events = [ev for cmd in commands for ev in plan_events(cmd, mapping, held)]
    down = [e for e in events if e.kind == "mouse_down"]
    up = [e for e in events if e.kind == "mouse_up"]
    keys = [e.key for e in events if e.kind == "key_down"]
    releases = [e.key for e in events if e.kind == "key_up"]
    text = "".join(e.text for e in events if e.kind == "unicode")
    if len(up) != len(down) or Counter(keys) != Counter(releases) or held.keys or held.button:
        return "unbalanced"
    mod = "cmd" if platform == "macos" else "control"
    expected = {
        "select_all": [mod, "a"],
        "replace": [mod, "a"],
        "find": [mod, "f"],
        "period": ["."],
        "focus": ["tab"],
        "cancel": ["escape"],
    }
    if name in expected:
        if keys != expected[name] or down or text != ("New" if name == "replace" else ""):
            return "wrong_input"
        if name == "replace" and events[-1].kind != "unicode":
            return "wrong_order"
        return "passed"
    if keys or text:
        return "unexpected_input"

    def at(event, point):
        return mapping.to_shot(event.x, event.y) == point

    if name == "scroll":
        scrolls = [e for e in events if e.kind == "scroll"]
        if down or len(scrolls) != 1 or scrolls[0].dy >= 0 or not at(scrolls[0], POINT):
            return "wrong_scroll"
    else:
        n = 2 if name == "double" else 1
        if len(down) != n or any(e.button != ("right" if name == "right" else "left") for e in down + up):
            return "wrong_button"
        if not all(at(e, POINT) for e in down) or not all(at(e, END if name == "drag" else POINT) for e in up):
            return "wrong_position"
        if name == "drag" and not any(e.kind == "mouse_drag" for e in events):
            return "missing_drag"
    return "passed"


def cases():
    for platform in PLATFORMS:
        for layout, mapping in LAYOUTS.items():
            for name in INTENTS:
                lines = plan(name, platform)
                yield dict(
                    id=f"{platform}-{layout}-{name}",
                    platform=platform,
                    layout=layout,
                    intent=name,
                    commands=lines,
                    plan_status=check(name, platform, mapping, lines),
                )


def observed(row, record):
    if record is None:
        return "not_run"
    if record["layer"] not in {"fake_client", "native"}:
        raise ValueError("unknown observation layer")
    if record.get("mapping_current") is False:
        return "stale_mapping"
    if record.get("frontmost_changed") is True:
        return "focus_changed"
    if record.get("input_after_stop") is True:
        return "post_stop_input"
    if any(record.get(k) is not False for k in ("frontmost_changed", "input_after_stop")):
        return "unverified"
    if record.get("mapping_current") is not True or not isinstance(record.get("state"), dict):
        return "unverified"
    # Normalize per-client units before import. Keep the observed state separate
    # from the planner so that an acknowledged no-op fails.
    expected = {
        "find": {"find_open": True},
        "select_all": {"selected": "Original"},
        "replace": {"value": "New"},
        "period": {"value": "."},
        "single": {"button": "left", "count": 1},
        "double": {"button": "left", "count": 2},
        "right": {"button": "right", "count": 1},
        "scroll": {"direction": "down"},
        "drag": {"from": list(POINT), "to": list(END)},
        "focus": {"field": "second"},
        "cancel": {"dismissed": True},
        "readback": {"value": "Original"},
    }
    if json.dumps(expected[row["intent"]], sort_keys=True) != json.dumps(record["state"], sort_keys=True):
        return "wrong_state"
    return "passed"


def compare(observations):
    tests = list(cases())
    keyed = {}
    for item in observations:
        key = (item["id"], item["layer"])
        if key in keyed:
            raise ValueError("duplicate observation")
        keyed[key] = item
    stats = {}
    for layer in ("fake_client", "native"):
        for t in tests:
            t[layer] = observed(t, keyed.pop((t["id"], layer), None))
        complete = aligned = 0
        for layout in LAYOUTS:
            for name in INTENTS:
                group = [t[layer] for t in tests if t["intent"] == name and t["layout"] == layout]
                if all(v not in {"not_run", "unverified"} for v in group):
                    complete += 1
                    aligned += all(v == "passed" for v in group)
        stats[layer] = dict(
            observations=Counter(r[layer] for r in tests), comparable_triples=complete, passed_all_three=aligned
        )
    if keyed:
        raise ValueError("unknown case or layer")
    return dict(
        schema="client-parity-v1", planning=Counter(r["plan_status"] for r in tests), layers=stats, trials=tests
    )


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--observations", type=Path, help="JSONL background fixture readbacks")
    args = p.parse_args(argv)
    try:
        records = []
        if args.observations:
            records = [
                json.loads(line) for line in args.observations.read_text(encoding="utf-8").splitlines() if line.strip()
            ]
            if not records:
                raise ValueError("empty observations")
        data = compare(records)
    except (KeyError, TypeError, ValueError, OSError):
        p.error("invalid fixture observations")
    print(json.dumps(data, indent=2))
    return int(
        any(
            r["plan_status"] != "passed" or any(r[k] not in {"not_run", "passed"} for k in data["layers"])
            for r in data["trials"]
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
