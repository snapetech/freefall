"""Generate a local model evidence card without changing the tested-model list."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
from collections import Counter
from datetime import date
from pathlib import Path

from freefall.catalog import tested_ids

if __package__:
    from .bench_click_timing import click_timing
else:
    from bench_click_timing import click_timing

UNKNOWN = {"unknown", "unresolved", "latest", "default", ""}
FIELDS = ("provider", "revision", "gateway", "role", "client", "device", "checkout", "coordinate_space", "policy")
SIDE_REPORTS = {"adapter": "provider-contract-v1", "tools": "tool-traces-v1", "share": "benchmark-summary-v1"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(root, ref):
    path = (root / ref["file"]).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("report must be within the evidence directory")
    raw = path.read_bytes()
    if sha(raw) != ref["sha256"]:
        raise ValueError("report digest mismatch")
    return json.loads(raw)


def interval(k, n):
    """Wilson bound for one observation per independent case, not repeated trials."""
    if not n:
        return None
    z = 1.96
    p = k / n
    d = 1 + z * z / n
    center = (p + z * z / (2 * n)) / d
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(max(0, center - margin), 6), round(min(1, center + margin), 6)]


def measurements(data, meta):
    spec = meta["provider"]
    withheld = None
    if data.get("schema") == "click-v1":
        if meta["role"] != "planner":
            raise ValueError("click evidence requires a planner")
        trials = [r for r in data["trials"] if r["provider"] == spec]
        planned = data["summary"][spec]["trials"]
        withheld = click_timing(data, spec, trials)
        if any(type(r["scripted"]) is not bool or r["space"] != meta["coordinate_space"] for r in trials):
            raise ValueError("wrong coordinate space or missing source")
        keys = [(r["case_id"], r["repeat"]) for r in trials]
        if any(type(i) is not int or i < 1 or i > data["runs"] for _, i in keys):
            raise ValueError("invalid repetition")
        scripted = any(r["scripted"] for r in trials)
        results = [(r["status"] == "passed", r.get("first_hit_ms"), r["family"]) for r in trials]
        failures = Counter(r["status"] for r in trials if r["status"] != "passed")
        if set(failures) - {
            "unsupported",
            "timeout",
            "provider_error",
            "miss",
            "invalid",
            "empty",
            "incomplete",
            "diverged",
        }:
            raise ValueError("unrecognized outcome")
        missing = sum(r["status"] == "unsupported" for r in trials)
        if data["suite_sha256"] != meta["dataset_sha256"] or data["prompt_sha256"] != meta["prompt_sha256"]:
            raise ValueError("dataset or prompt binding mismatch")
        clock = "first_hit_ms"
    else:
        mode, client = meta["role"], meta["client"]
        trials = [r for r in data["runs"] if r["mode"] == mode and r.get("client", "headless") == client]
        groups = [r for r in data["summary"] if r["mode"] == mode and r.get("client", "headless") == client]
        if len(groups) != 1:
            raise ValueError("select one client and role")
        planned = groups[0]["runs"]
        keys = [r["run"] for r in trials]
        if any(type(i) is not int or i < 1 or i > planned for i in keys):
            raise ValueError("invalid trial number")
        scripted = meta["source"] != "model"
        clock = "end_to_verified_ms"
        results = [(r["ok"], r.get(clock), "fixture-search") for r in trials]
        missing = sum(bool(r.get("guard_tripped")) for r in trials)
        failures = Counter("unverified" for r in trials if not r["ok"])
    if type(planned) is not int or planned < len(trials) or not trials or len(keys) != len(set(keys)):
        raise ValueError("empty or repeated observations")
    timed = []
    for trial, (ok, t, _) in zip(trials, results, strict=True):
        if type(ok) is not bool or t is not None and (type(t) not in (float, int) or not math.isfinite(t)):
            raise ValueError("invalid measurement")
        if clock == "first_hit_ms" and (
            withheld or trial.get("intent", "click") != "click" or trial.get("first_correct", True) is not True
        ):
            continue
        if ok and t is not None:
            timed.append(t)
    n = len(results)
    k = sum(ok for ok, _, _ in results)
    groups = Counter(group for _, _, group in results)
    measured = dict(
        planned=planned,
        failures=failures,
        observed=n,
        passed=k,
        observed_success_rate=k / n,
        planned_completion_rate=k / planned,
        clock=clock,
        timed_successes=len(timed),
        median_ms=statistics.median(timed) if timed else None,
        families=len(groups),
        wilson95=interval(k, n) if n == planned == len(groups) and not missing and n >= 20 else None,
        incomplete=planned != n or missing > 0,
        scripted=scripted,
    )
    if withheld:
        measured["timing_withheld"] = withheld
    return measured


def build(meta, root, as_of, previous=None):
    data = read(root, meta["report"])
    identity = {f: meta.get(f, "unknown") for f in FIELDS}
    if not all(isinstance(x, str) and x.isprintable() and len(x) <= 128 for x in identity.values()):
        raise ValueError("expected short metadata labels")
    vendor, sep, model = identity["provider"].partition(":")
    if (
        not sep
        or not vendor
        or not model
        or meta["source"] not in {"model", "control"}
        or not re.fullmatch(r"[a-z0-9-]+:[A-Za-z0-9/_:.+-]+", identity["provider"])
    ):
        raise ValueError("invalid source or provider")
    for field in ("prompt_sha256", "dataset_sha256"):
        if not re.fullmatch("[a-f0-9]{64}", meta[field]):
            raise ValueError("missing provenance digest")
        identity[field] = meta[field]
    identity["source"] = meta["source"]
    run_date = date.fromisoformat(meta["recorded_on"])
    if run_date > as_of:
        raise ValueError("observation in the future")
    flags = []
    if meta.get("expires_on") and date.fromisoformat(meta["expires_on"]) < as_of:
        flags.append("expired")
    if any(x.lower() in UNKNOWN for x in identity.values()) or not re.fullmatch("[a-f0-9]{40}", identity["checkout"]):
        flags.append("incomplete_identity")
    evidence = measurements(data, meta)
    if evidence["scripted"] or vendor == "fake" or meta["source"] == "control":
        flags.append("control_only")
    if evidence["incomplete"]:
        flags.append("incomplete_run")
    if not evidence["timed_successes"]:
        flags.append("no_timed_success")
    if evidence.get("timing_withheld"):
        flags.append(evidence["timing_withheld"])
    if data.get("schema") != "click-v1":
        flags.append("provider_from_manifest_only")
    if evidence["passed"] < evidence["observed"]:
        flags.append("review_failures")
    conditions = {}
    if data.get("schema") == "click-v1":
        conditions = {k: data.get(k) for k in ("timeout_s", "warmup", "seed", "runs")}
        for k, v in conditions.items():
            if v is not None and (type(v) not in ((bool,) if k == "warmup" else (int, float)) or not math.isfinite(v)):
                raise ValueError("invalid experimental conditions")
        identity["conditions_sha256"] = sha(json.dumps(conditions, sort_keys=True).encode())
    fingerprint = sha(json.dumps(identity, sort_keys=True).encode())
    extra = {}
    for role, ref in meta.get("supporting", {}).items():
        report = read(root, ref)
        if role not in SIDE_REPORTS or report.get("schema") != SIDE_REPORTS[role]:
            raise ValueError("unknown supporting format")
        extra[role] = dict(sha256=ref["sha256"], scope="context_only")
    card = dict(
        schema="model-evidence-v1",
        identity=identity,
        identity_sha256=fingerprint,
        recorded_on=meta["recorded_on"],
        as_of=as_of.isoformat(),
        expires_on=meta.get("expires_on"),
        report_sha256=meta["report"]["sha256"],
        measured=evidence,
        replay_settings=conditions,
        coverage={name: extra.get(name, {}).get("scope", "untested") for name in SIDE_REPORTS},
        flags=flags,
        supporting=extra,
        decision="manual_review_required",
        listed_in_catalog=model in tested_ids(vendor),
    )
    if previous is not None:
        matches = (
            previous.get("schema") == "model-evidence-v1"
            and previous.get("identity_sha256") == fingerprint
            and previous.get("identity") == identity
        )
        card["prior_identity_matches"] = matches
        if matches:
            prior = previous["measured"]
            if (
                not prior["incomplete"]
                and not evidence["incomplete"]
                and prior["planned"] == evidence["planned"]
                and prior["clock"] == evidence["clock"]
            ):
                card["descriptive_change_pp"] = round(
                    100 * (evidence["passed"] - prior["passed"]) / evidence["planned"], 3
                )
    return card


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest", type=Path)
    p.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    p.add_argument("--previous", type=Path)
    args = p.parse_args(argv)
    try:
        meta = json.loads(args.manifest.read_text(encoding="utf-8"))
        prev = json.loads(args.previous.read_text(encoding="utf-8")) if args.previous else None
        card = build(meta, args.manifest.parent, args.as_of, prev)
    except (ValueError, TypeError, OSError, KeyError, AttributeError, OverflowError):
        p.error("invalid manifest, settings or evidence file")
    print(json.dumps(card, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
