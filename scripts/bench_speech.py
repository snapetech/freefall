"""Compare local or saved speech results against the same labeled recordings."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import re
import statistics
import unicodedata
import wave
from collections import Counter, defaultdict
from pathlib import Path

from freefall.audio import local_speech, voice
from freefall.audio.sources import read_wav
from freefall.audio.vad import EnergyVAD

PROMPTS = Path(__file__).resolve().parents[1] / "tests/fixtures/bench/speech-prompts.jsonl"


def units(text, lang):
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())
    return list("".join(words)) if lang == "zh" else words


def distance(a, b):
    """Levenshtein distance in the language's scoring units."""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        row = [i]
        for j, y in enumerate(b, 1):
            row.append(min(row[-1] + 1, prev[j] + 1, prev[j - 1] + (x != y)))
        prev = row
    return prev[-1]


def contains(tokens, phrase, lang):
    part = units(phrase, lang)
    return bool(part) and any(tokens[i : i + len(part)] == part for i in range(len(tokens) - len(part) + 1))


def rows(path):
    items = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            if not isinstance(r["id"], str) or not r["id"] or r["id"] in items:
                raise ValueError("missing or duplicate id")
            items[r["id"]] = r
    if not items:
        raise ValueError("empty JSONL file")
    return items


def value(x):
    if x is not None and (type(x) not in (int, float) or not math.isfinite(x) or x < 0):
        raise ValueError("invalid duration")
    return x


def score(ref, pred):
    lang = ref["language"]
    expected = units(ref["text"], lang)
    slots = ref["slots"]
    if not isinstance(slots, list) or any(not isinstance(g, list) for g in slots):
        raise ValueError("each slot must list the accepted alternatives")
    if (not expected and (not ref.get("silence") or slots)) or any(
        not any(contains(expected, s, lang) for s in group) for group in slots
    ):
        raise ValueError("check reference and required phrases")
    result = dict(id=ref["id"], language=lang, condition=ref.get("condition", "default"))
    if pred is None:
        return dict(result, status="missing")
    if ref["sha256"] != pred["sha256"]:
        raise ValueError("audio digest does not match the manifest")
    if pred.get("error"):
        return dict(result, status="transcription_error")
    actual = units(pred["text"], lang)
    if not expected:
        return dict(result, status="false_start" if actual else "silence")
    elapsed = value(pred.get("elapsed_ms"))
    duration = value(ref.get("duration_ms"))
    correct = sum(any(contains(actual, s, lang) for s in options) for options in slots)
    return dict(
        result,
        status="recognized" if actual else "empty",
        edits=distance(expected, actual),
        reference_units=len(expected),
        all_slots=(correct == len(slots)) if slots else None,
        missed_slots=len(slots) - correct,
        elapsed_ms=elapsed,
        real_time_factor=elapsed / duration if duration and elapsed is not None else None,
    )


def median(xs):
    valid = [x for x in xs if x is not None]
    return statistics.median(valid) if valid else None


def summarize(items):
    valid = [r for r in items if "edits" in r]
    n = sum(r["reference_units"] for r in valid)
    return dict(
        planned=len(items),
        observed=len(valid),
        status=Counter(r["status"] for r in items),
        reference_units=n,
        error_rate=sum(r["edits"] for r in valid) / n if n else None,
        slots_correct=sum(r["all_slots"] is True for r in valid),
        timed=sum(r["elapsed_ms"] is not None for r in valid),
        median_ms=median(r["elapsed_ms"] for r in valid),
        median_rtf=median(r["real_time_factor"] for r in valid),
    )


def evaluate(manifest, predictions):
    if predictions.keys() - manifest.keys():
        raise ValueError("predictions contain an unknown recording")
    trials = []
    groups = defaultdict(list)
    for key, r in manifest.items():
        row = score(r, predictions.get(key))
        trials.append(row)
        groups[(row["language"], row["condition"])].append(row)
    by_group = [
        dict(
            language=lang,
            condition=condition,
            unit="character" if lang == "zh" else "word",
            metric="observed-only CER" if lang == "zh" else "observed-only WER",
            slot_trials=sum(bool(manifest[r["id"]]["slots"]) for r in group),
            **summarize(group),
        )
        for (lang, condition), group in sorted(groups.items())
    ]
    return dict(groups=by_group, trials=trials)


def recording(base, r):
    file = (base / r["wav"]).resolve()
    if not file.is_relative_to(base.resolve()) or hashlib.sha256(file.read_bytes()).hexdigest() != r["sha256"]:
        raise ValueError("unexpected audio path or digest")
    pcm, rate = read_wav(file)
    if not pcm or not rate:
        raise ValueError("empty recording")
    length = 1000 * len(pcm) / 2 / rate
    if r.get("duration_ms") is not None and abs(value(r["duration_ms"]) - length) > 1000 / rate:
        raise ValueError("duration disagrees with samples")
    return pcm, rate


def replay_boundaries(
    pcm: bytes, hz: int, chunk_ms: int, vad: EnergyVAD, *, legacy_rounding: bool = False
) -> tuple[list[float], list[float]]:
    """Use identical packets and trailing silence. A forced flush would hide a missing end."""
    padded = pcm + bytes(hz * 2 * 3)
    # wav_chunks and mic_chunks take whole samples. The original --endpoint
    # rounded fractional packets, so keep its archived timings reproducible.
    samples = round(hz * chunk_ms / 1000) if legacy_rounding else hz * chunk_ms // 1000
    step = max(1, samples) * 2
    starts, ends = [], []
    for i in range(0, len(padded), step):
        for e in vad.feed(padded[i : i + step], emit_speech=False):
            if e.kind == "start":
                starts.append(round(e.t * 1000, 3))
            elif e.kind == "end":
                ends.append(round(e.t * 1000, 3))
    return starts, ends


def endpoints(base, manifest, chunk_ms):
    """A separate input segmentation check, not a speech recognition score."""
    out = []
    for r in manifest.values():
        pcm, hz = recording(base, r)
        _, ends = replay_boundaries(pcm, hz, chunk_ms, EnergyVAD(rate=hz), legacy_rounding=True)
        label = value(r.get("last_voiced_ms"))
        gap = ends[0] - label if ends and label is not None else None
        out.append(
            dict(
                id=r["id"],
                ends_ms=ends,
                first_end_minus_voiced_ms=gap,
                cut_off=gap < 0 if gap is not None else None,
                no_end=not ends,
            )
        )
    return out


def endpoint_inputs(path: Path | None):
    if path is not None:
        for ref in rows(path).values():
            yield ref, *recording(path.parent, ref)
        return

    hz = 24_000
    tone = (b"\x00\x10" * 60 + b"\x00\xf0" * 60) * 96  # 480 ms at 200 Hz

    def pair(gap_ms: int) -> bytes:
        return tone + bytes(hz * gap_ms // 1000 * 2) + tone

    for name, lang, pcm, count in (
        ("single-en", "en", tone, 1),
        ("single-zh", "zh", tone, 1),
        ("pause-zh", "zh", pair(560), 1),
        ("two-zh", "zh", pair(720), 2),
        ("silence", "zh", bytes(len(tone)), 0),
    ):
        label = len(pcm) * 500 / hz if count else None
        yield dict(id=name, language=lang, last_voiced_ms=label, expected_utterances=count, silence=not count), pcm, hz


def endpoint_result(pcm, hz, chunk_ms, vad, expected, label):
    starts, ends = replay_boundaries(pcm, hz, chunk_ms, vad)
    # A genuine second request naturally has an end before the last voiced sample.
    boundary = ends[expected - 1] if expected and len(ends) >= expected else None
    return dict(
        starts_ms=starts,
        ends_ms=ends,
        triggered=bool(starts),
        no_end=not ends,
        count_ok=len(starts) == len(ends) == expected,
        cut_off=boundary < label if boundary is not None and label is not None else None,
    )


def compare_endpoints(path: Path | None) -> dict:
    """Run the raw detector and, if available, the installed continuous voice policy."""
    factory = getattr(voice, "make_voice_vad", None)
    cases, trials = {}, []
    for ref, pcm, hz in endpoint_inputs(path):
        lang = ref["language"]
        silence = ref.get("silence", False)
        expected = ref.get("expected_utterances", 0 if silence else 1)
        label = value(ref.get("last_voiced_ms"))
        if type(silence) is not bool or type(expected) is not int or expected < 0 or (expected == 0) != silence:
            raise ValueError("check expected utterance count")
        if not isinstance(lang, str) or (label is not None and label > (len(pcm) + 2) * 500 / hz):
            raise ValueError("check language or last voiced label")
        chunks = {}
        for ms in (20, 30, 40):
            raw = endpoint_result(pcm, hz, ms, EnergyVAD(rate=hz), expected, label)
            chosen = changed = delta = None
            if factory is not None:
                vad = factory(rate=hz, stt_language=lang)
                chosen = endpoint_result(pcm, hz, ms, vad, expected, label)
                changed = raw != chosen
                if raw["ends_ms"] and chosen["ends_ms"]:
                    delta = round(chosen["ends_ms"][-1] - raw["ends_ms"][-1], 3)
            trial = dict(energy=raw, voice=chosen, boundaries_changed=changed, last_end_delta_ms=delta)
            chunks[str(ms)] = trial
            trials.append(trial)
        cases[ref["id"]] = dict(language=lang, expected_utterances=expected, last_voiced_ms=label, chunks=chunks)

    def counts(key):
        return dict(
            triggered=sum(t[key]["triggered"] for t in trials),
            count_mismatches=sum(not t[key]["count_ok"] for t in trials),
            cut_off=sum(t[key]["cut_off"] is True for t in trials),
        )

    return dict(
        schema="speech-endpoints-v1",
        controls=path is None,
        voice_policy="available" if factory is not None else "unsupported",
        cases=cases,
        summary=dict(
            recordings=len(cases),
            trials=len(trials),
            energy=counts("energy"),
            voice=counts("voice") if factory is not None else None,
            changed=sum(t["boundaries_changed"] for t in trials) if factory is not None else None,
        ),
    )


class InitializationError(RuntimeError):
    """A single backend could not start. Other results are still usable."""


async def recognize(spec, base, manifest):
    try:
        if local_speech.problem(spec) is not None:
            return None
        stt = local_speech.LocalTranscription(spec)
        await stt.warm()
    except Exception:
        # Avoid exposing model paths and keep input errors outside this boundary.
        raise InitializationError from None
    results = {}
    for key, r in manifest.items():
        pcm, rate = recording(base, r)
        stt.language_hint = r["language"]
        try:
            text = await stt.transcribe(pcm, rate)
            results[key] = dict(text=text, sha256=r["sha256"], elapsed_ms=stt.last_ms)
        except Exception:
            results[key] = dict(error=True, sha256=r["sha256"])
    return results


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", type=Path, help="reference JSONL with audio digests")
    p.add_argument("--results", action="append", type=Path, default=[], help="saved transcripts, one file per backend")
    p.add_argument("--local", action="append", choices=local_speech.MODELS, default=[], help="installed models only")
    p.add_argument("--endpoint", type=int, choices=(20, 30, 40), help="also replay WAVs at this chunk size in ms")
    p.add_argument(
        "--compare-endpoints", action="store_true", help="compare raw and continuous voice boundaries offline"
    )
    args = p.parse_args(argv)
    if args.compare_endpoints:
        if args.results or args.local or args.endpoint:
            p.error("--compare-endpoints accepts only an optional --manifest")
        try:
            comparison = compare_endpoints(args.manifest)
        except (OSError, KeyError, ValueError, TypeError, AttributeError, wave.Error, EOFError):
            p.error("invalid reference or WAV data")
        print(json.dumps(comparison, indent=2))
        return 0
    if bool(args.manifest) != bool(args.results or args.local or args.endpoint):
        p.error("use --manifest with --results, --local or --endpoint")
    out = dict(schema="speech-v1", controls=not args.manifest, backends={})
    try:
        manifest = rows(args.manifest or PROMPTS)
        if not args.manifest:
            for r in manifest.values():
                r["sha256"] = "synthetic"
            out["backends"]["answer_key"] = evaluate(manifest, manifest)
        else:
            base = args.manifest.parent
            if not all(re.fullmatch("[0-9a-f]{64}", r["sha256"]) for r in manifest.values()):
                raise ValueError("invalid audio SHA-256")
            if len(set(args.local)) != len(args.local):
                raise ValueError("duplicate local model")
            for path in args.results:
                if path.stem in out["backends"] or path.stem in args.local:
                    raise ValueError("use unique result names")
                out["backends"][path.stem] = evaluate(manifest, rows(path))
            for spec in args.local:
                try:
                    result = asyncio.run(recognize(spec, base, manifest))
                except InitializationError:
                    out["backends"][spec] = {"status": "initialization_error"}
                    continue
                out["backends"][spec] = (
                    evaluate(manifest, result) if result is not None else {"status": "not_installed"}
                )
            if args.endpoint:
                out["chunk_ms"] = args.endpoint
                out["endpoints"] = endpoints(base, manifest, args.endpoint)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, wave.Error, EOFError):
        p.error("invalid reference, transcript or WAV data")
    print(json.dumps(out, indent=2))
    return int(
        any(
            b.get("status") in {"not_installed", "initialization_error"}
            or any(r["status"] in {"missing", "transcription_error"} for r in b.get("trials", []))
            for b in out["backends"].values()
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
