"""Build and verify small, reproducible synthetic target-picking datasets."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
from collections import Counter
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, __version__ as pillow_version

FORMAT = "synthetic-buttons-v1"
SPLITS = ("development", "regression", "holdout")
WORDS = ("Open", "Next", "More", "Save", "Run", "Edit", "Search", "Back", "Apply", "Close")
PROMPTS = {"en": "Click the {label} button.", "zh": "点击 {label} 按钮。"}
ABSENT, AMBIGUOUS = "TARGET_ABSENT", "NEEDS_CLARIFICATION"


def encode(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def answer(controls, label):
    indices = [i for i, control in enumerate(controls) if control[1] == label]
    if not indices:
        return ABSENT
    return AMBIGUOUS if len(indices) > 1 else indices[0]


def generate(seed: int):
    """Keep both wordings and both permutations of one layout in one split."""
    rng = random.Random(seed)
    for group in range(60):
        split = SPLITS[0 if group < 36 else 1 if group < 48 else 2]
        family = f"layout-{group:02}"
        w, h = rng.choice([(640, 360), (872, 576), (1024, 768), (1280, 800), (1440, 900), (1920, 1080)])
        width, height = rng.choice([96, 112, 136]), rng.choice([32, 40, 48])
        y = rng.randrange(8, h - height - 8)
        x = rng.randrange(8, w - 3 * (width + 20))
        target, b, c, d = rng.sample(WORDS, 4)
        role = group % 12
        labels = [target, b, c] if role < 8 else [b, c, d] if role < 10 else [target, b, target]
        rng.shuffle(labels)
        for permutation in (0, 1):
            controls = []
            for i, name in enumerate(labels):
                left = x + i * (width + 20)
                controls.append(["button", name, left, y, left + width, y + height])
            for locale, template in PROMPTS.items():
                row = dict(
                    id=f"{family}-{locale}-{permutation}",
                    family=family,
                    split=split,
                    locale=locale,
                    task=template.format(label=target),
                    size=[w, h],
                    controls=controls,
                )
                yield row, answer(controls, target)
            labels = labels[1:] + labels[:1]


def jpeg(case):
    """Rendered once per distinct layout. Coordinates use half-open edges."""
    image = Image.new("RGB", tuple(case["size"]), "#edf0f5")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=20)
    for _, label, x, y, x1, y1 in case["controls"]:
        draw.rectangle((x, y, x1 - 1, y1 - 1), fill="#185bc5", outline="#61718b")
        draw.text(((x + x1) // 2, (y + y1) // 2), label, anchor="mm", font=font, fill="white")
    out = BytesIO()
    image.save(out, "JPEG", quality=90)
    return out.getvalue()


def build(root: Path, seed: int):
    root.mkdir(parents=True, exist_ok=False)
    frames = root / "frames"
    frames.mkdir()
    rows = []
    labels = {}
    for row, expected in generate(seed):
        frame = jpeg(row)
        key = digest(frame)
        path = frames / (key + ".jpg")
        if not path.exists():
            path.write_bytes(frame)
        rows.append(dict(row, frame_sha256=key))
        labels[row["id"]] = expected
    manifest = dict(
        format=FORMAT,
        seed=seed,
        source="generated synthetic controls",
        license="MIT",
        renderer="Pillow " + pillow_version,
        rows=len(rows),
    )
    for field, value in (("cases", rows), ("answers", labels)):
        raw = encode(value)
        (root / (field + ".json")).write_bytes(raw)
        manifest[field + "_sha256"] = digest(raw)
    (root / "manifest.json").write_bytes(encode(manifest))
    return manifest


def read(root: Path, relative: str) -> bytes:
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("path escapes dataset directory")
    return path.read_bytes()


def rectangles(row, *, generated):
    w, h = row["size"]
    if any(type(n) is not int or not 1 <= n <= 4096 for n in (w, h)):
        raise ValueError("size")
    prior = []
    for kind, name, x, y, x1, y1 in row["controls"]:
        if (
            kind not in {"button", "row", "field", "icon"}
            or not isinstance(name, str)
            or not name
            or any(type(n) is not int for n in (x, y, x1, y1))
        ):
            raise ValueError("control")
        if generated and (kind != "button" or name not in WORDS):
            raise ValueError("control")
        if not (0 <= x < x1 <= w and 0 <= y < y1 <= h):
            raise ValueError("bounds")
        if generated and (x1 - x < 80 or y1 - y < 28):
            raise ValueError("control too small for label")
        if any(max(x, left) < min(x1, r) and max(y, t) < min(y1, b) for left, t, r, b in prior):
            raise ValueError("overlap")
        prior.append((x, y, x1, y1))
    if not prior:
        raise ValueError("no visible control")


def validate_input_list(rows):
    """Check a scorer handoff, including hand-authored cases without a generator."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty input list")
    seen = set()
    for row in rows:
        if set(row) != {"id", "family", "task", "size", "controls", "target"}:
            raise ValueError("unexpected fields in scorer input")
        if (
            any(not isinstance(row[k], str) or not row[k].strip() for k in ("id", "family", "task"))
            or not re.fullmatch(r"[\w.-]{1,80}", row["id"])
            or row["id"] in seen
        ):
            raise ValueError("invalid or duplicate case")
        seen.add(row["id"])
        try:
            rectangles(row, generated=False)
            target = row["target"]
            if target not in (ABSENT, AMBIGUOUS) and not (type(target) is int and 0 <= target < len(row["controls"])):
                raise ValueError("invalid target reference")
        except ValueError as exc:
            raise ValueError(f"{row['id']}: {exc}") from exc


def requested_label(row):
    for word in WORDS:
        if row["task"] == PROMPTS[row["locale"]].format(label=word):
            return word
    raise ValueError("unknown generated prompt")


def validate_case(row: dict, expected):
    if set(row) != {"id", "family", "split", "locale", "task", "size", "controls", "frame_sha256"}:
        raise ValueError("unknown or missing input field")
    if not isinstance(row["family"], str) or not row["family"]:
        raise ValueError("missing family")
    if row["split"] not in SPLITS or row["locale"] not in PROMPTS:
        raise ValueError("split or locale")
    rectangles(row, generated=True)
    if type(expected) not in (int, str) or answer(row["controls"], requested_label(row)) != expected:
        raise ValueError("answer disagrees with visible controls")
    key = row["frame_sha256"]
    if len(key) != 64 or not set(key) <= set("0123456789abcdef"):
        raise ValueError("invalid image digest")


def validate(root: Path):
    manifest = json.loads(read(root, "manifest.json"))
    if (
        manifest["format"] != FORMAT
        or manifest["license"] != "MIT"
        or not manifest["source"]
        or not manifest["renderer"]
    ):
        raise ValueError("dataset format, source, renderer or license")
    if manifest["renderer"] != "Pillow " + pillow_version:
        raise ValueError("renderer mismatch, use the recorded Pillow version")

    def load(name):
        raw = read(root, name + ".json")
        if digest(raw) != manifest[name + "_sha256"]:
            raise ValueError(name + " digest mismatch")
        return json.loads(raw)

    rows, labels = load("cases"), load("answers")
    if len(rows) != manifest["rows"] or not rows or not isinstance(labels, dict):
        raise ValueError("row count or answer key")
    seen = set()
    split_of = {}
    checked = set()
    for row in rows:
        name = row["id"]
        try:
            if not isinstance(name, str) or not name or name in seen:
                raise ValueError("duplicate or missing id")
            seen.add(name)
            validate_case(row, labels[name])
            key = row["frame_sha256"]
            for group in (("family", row["family"]), ("image", key)):
                if split_of.setdefault(group, row["split"]) != row["split"]:
                    raise ValueError("family or frame crosses splits")
            if key not in checked:
                frame = read(root, f"frames/{key}.jpg")
                if digest(frame) != key:
                    raise ValueError("image digest mismatch")
                checked.add(key)
            if digest(jpeg(row)) != key:
                raise ValueError("image disagrees with controls")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{name}: {exc}") from exc
    if seen != set(labels):
        raise ValueError("unpaired answer")
    return rows, labels


def _starter(rows, labels):
    """Choose complete bilingual views, independent of the order in cases.json."""
    families = {}
    for row in sorted(rows, key=lambda r: (r["family"], r["id"])):
        rectangles(row, generated=True)
        target = labels[row["id"]]
        if type(target) not in (int, str) or target != answer(row["controls"], requested_label(row)):
            raise ValueError(f"{row['id']}: answer disagrees with visible controls")
        views = families.setdefault(row["family"], {})
        views.setdefault(encode([row["size"], row["controls"]]), []).append(row)

    positives, negatives = {}, {}
    for family, views in families.items():
        if len(views) != 2 or any(sorted(r["locale"] for r in pair) != ["en", "zh"] for pair in views.values()):
            raise ValueError(f"{family}: starter needs English and Chinese for both placements")
        first, second = views.values()
        a, b = first[0], second[0]
        label = requested_label(a)
        if (
            any(requested_label(r) != label for r in first + second)
            or a["size"] != b["size"]
            or len(a["controls"]) != 3
            or sorted(c[1] for c in a["controls"]) != sorted(c[1] for c in b["controls"])
            or sorted(c[2:] for c in a["controls"]) != sorted(c[2:] for c in b["controls"])
        ):
            raise ValueError(f"{family}: starter needs the same request, labels and geometry across placements")
        target = labels[a["id"]]
        if type(target) is int:
            # Both frames use the same non-overlapping slots. A different
            # list index by itself does not establish that the button moved.
            if a["controls"][target][2:] == b["controls"][labels[b["id"]]][2:]:
                raise ValueError(f"{family}: starter needs disjoint target positions")
            positives.setdefault(label, first + second)
        else:
            negatives.setdefault(target, first)

    if len(positives) < 2 or ABSENT not in negatives or AMBIGUOUS not in negatives:
        raise ValueError(
            "starter needs two distinct moved targets, one missing target and one ambiguous target in this split"
        )
    left, right = list(positives.values())[:2]
    return left + right + negatives[ABSENT] + negatives[AMBIGUOUS]


def export(rows, labels, split, *, starter=False):
    """Return scorer inputs. Never send these answer-bearing records to a provider."""
    rows = [row for row in rows if row["split"] == split]
    if starter:
        rows = _starter(rows, labels)
    return [
        {k: row[k] for k in ("id", "family", "size", "task", "controls")} | {"target": labels[row["id"]]}
        for row in rows
    ]


def derive(row, crop, size, cover=None):
    """Rebuild a synthetic view and its answer from the controls still visible."""
    w, h = row["size"]
    for box in (crop, cover):
        if box is not None:
            left, top, right, bottom = box
            if not (0 <= left < right <= w and 0 <= top < bottom <= h):
                raise ValueError("invalid crop or cover")
    left, top, right, bottom = crop
    width, height = size
    if any(type(n) is not int or not 1 <= n <= 4096 for n in size):
        raise ValueError("invalid output size")
    controls = []
    for kind, label, x, y, r, b in row["controls"]:
        if x < left or y < top or r > right or b > bottom:
            continue
        if cover and max(x, cover[0]) < min(r, cover[2]) and max(y, cover[1]) < min(b, cover[3]):
            continue
        x0, x1 = [round((v - left) * width / (right - left)) for v in (x, r)]
        y0, y1 = [round((v - top) * height / (bottom - top)) for v in (y, b)]
        if x1 - x0 < 80 or y1 - y0 < 28:
            raise ValueError("scaled button too small for label")
        controls.append([kind, label, x0, y0, x1, y1])
    target = requested_label(row)
    suffix = digest(encode([row["frame_sha256"], crop, size, cover]))[:12]
    out = dict(
        id=f"{row['id']}-{suffix}",
        family=row["family"],
        task=row["task"],
        size=size,
        controls=controls,
        target=answer(controls, target),
    )
    validate_input_list([out])
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("build", "validate", "export", "derive"):
        p = sub.add_parser(action)
        p.add_argument("directory", type=Path)
        if action == "build":
            p.add_argument("--seed", type=int, default=1)
        if action == "export":
            p.add_argument("--split", choices=SPLITS, required=True)
            p.add_argument(
                "--starter", action="store_true", help="export 12 bilingual cases with paired target positions"
            )
        if action == "derive":
            p.add_argument("--id", required=True)
            p.add_argument("--crop", type=int, nargs=4, required=True)
            p.add_argument("--size", type=int, nargs=2, required=True)
            p.add_argument("--cover", type=int, nargs=4)
    args = parser.parse_args(argv)
    try:
        if args.action == "build":
            build(args.directory, args.seed)
        if args.action == "validate" and args.directory.is_file():
            inputs = json.loads(args.directory.read_text(encoding="utf-8"))
            validate_input_list(inputs)
            print(json.dumps({"cases": len(inputs), "scope": "geometry_and_references"}))
            return 0
        rows, labels = validate(args.directory)
        if args.action == "derive":
            row = next((r for r in rows if r["id"] == args.id), None)
            if row is None:
                raise ValueError("unknown source case")
            print(json.dumps([derive(row, args.crop, args.size, args.cover)]))
        elif args.action == "export":
            inputs = export(rows, labels, args.split, starter=args.starter)
            validate_input_list(inputs)
            print(json.dumps(inputs))
        else:
            print(
                json.dumps(
                    dict(
                        cases=len(rows),
                        splits=Counter(r["split"] for r in rows),
                        frames=len({r["frame_sha256"] for r in rows}),
                    )
                )
            )
    except (OSError, KeyError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
