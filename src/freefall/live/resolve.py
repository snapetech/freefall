"""Resolve a spoken target ("the search field", "the second result") to a point.

Order, cheapest first:
1. the accessibility tree from the client (zero model cost, a few ms);
2. a grounding model on the newest frame (configurable: Gemini computer use,
   any vision model through a provider spec, or a local MLX/LM Studio server
   through `openai-compatible:` / `lmstudio:`).

The live model never sends raw coordinates it is unsure of: it names the
target and this module finds it.
"""

from __future__ import annotations

import asyncio
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from ..capture.ring import FrameRing
from ..commands import GRID, NORM1000, Command, coordinate_space, grid_to_px, parse_line
from ..elements import ElementStore, ElementTable
from ..providers.base import Message
from ..types import Frame

TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}
BUTTON_ROLES = {
    "AXButton",
    "AXMenuButton",
    "AXPopUpButton",
    "AXLink",
    "AXCheckBox",
    "AXRadioButton",
    "AXTab",
    "AXMenuItem",
}
ROLE_WORDS: dict[str, set[str]] = {
    "field": TEXT_ROLES,
    "box": TEXT_ROLES,
    "input": TEXT_ROLES,
    "textbox": TEXT_ROLES,
    "searchbox": TEXT_ROLES,
    "bar": TEXT_ROLES,
    "button": BUTTON_ROLES,
    "link": {"AXLink"},
    "checkbox": {"AXCheckBox"},
    "tab": {"AXTab", "AXRadioButton"},
    "menu": {"AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXMenuBarItem"},
    "menuitem": {"AXMenuItem"},
    "cell": {"AXCell"},
    "row": {"AXRow"},
    "radio": {"AXRadioButton"},
    "combobox": {"AXComboBox"},
    "slider": {"AXSlider"},
    "text": {"AXStaticText"},
    "image": {"AXImage"},
}
# The Windows and Linux clients use these short role names where macOS uses
# AX names. Keep document and terminal out: neither is a control to click.
SHORT_ROLES = {
    "button": "AXButton",
    "field": "AXTextField",
    "link": "AXLink",
    "tab": "AXTab",
    "menuitem": "AXMenuItem",
    "cell": "AXCell",
    "row": "AXRow",
    "checkbox": "AXCheckBox",
    "radio": "AXRadioButton",
    "combobox": "AXComboBox",
    "slider": "AXSlider",
    "text": "AXStaticText",
    "image": "AXImage",
}
ORDINALS = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
    "fifth": 5,
    "5th": 5,
    "sixth": 6,
    "6th": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "last": -1,
}
STOP = {
    "the",
    "a",
    "an",
    "on",
    "in",
    "of",
    "to",
    "at",
    "for",
    "please",
    "that",
    "this",
    "it",
    "one",
    "item",
    "element",
    "named",
    "called",
    "labeled",
    "with",
    "list",
    "page",
    "screen",
    "window",
    "click",
    "open",
    "press",
    "tap",
}
SPATIAL_HINTS = {
    "left",
    "right",
    "top",
    "bottom",
    "upper",
    "lower",
    "sidebar",
    "header",
    "footer",
    "toolbar",
}
INTERACTIVE = (
    TEXT_ROLES | BUTTON_ROLES | {"AXCell", "AXRow", "AXMenuBarItem", "AXDisclosureTriangle", "AXImage", "AXStaticText"}
)


def words(text: str) -> list[str]:
    text = unicodedata.normalize("NFC", text.casefold())
    out = []
    start = 0
    for i, char in enumerate(text + " "):
        # Combining marks can continue a word, but cannot start one.
        if char.isalnum() or (not char.isascii() and i > start and unicodedata.category(char).startswith("M")):
            continue
        if i > start:
            word = text[start:i]
            out.append(word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word)
        start = i + 1
    return out


@dataclass
class Found:
    x: int
    y: int
    label: str
    via: str  # "ax" | "grounder:<name>"
    ms: float
    score: float = 1.0
    role: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y, "label": self.label, "via": self.via, "ms": round(self.ms, 1)}


def candidate_name_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "label", "placeholder", "id"))


def candidate_text(c: dict) -> str:
    return " ".join(str(c.get(k) or "") for k in ("title", "label", "placeholder", "id", "value"))


def role_of(c: dict) -> str:
    role = c.get("role", "")
    return SHORT_ROLES.get(role, role)


def named_in(target: str, c: dict) -> int:
    """Rank how closely a request names a control, ignoring surrounding spaces."""
    name = next((str(c.get(k)) for k in ("title", "label", "placeholder") if c.get(k)), "")
    said = " ".join(unicodedata.normalize("NFC", name.casefold()).split())
    asked = " ".join(unicodedata.normalize("NFC", target.casefold()).split()).removeprefix("the ")
    if said and said == asked:
        return 3
    if said and f" {said} " in f" {asked} ":
        return 2
    return int(bool(words(name)) and set(words(name)) <= set(words(target)))


def fits(toks: list[str], c: dict) -> bool:
    """Require each word of a short-role control request to fit that control."""
    kind = c.get("role", "")
    if kind not in SHORT_ROLES:
        return True
    name = words(candidate_text(c))
    return all(
        w in STOP
        or w in ORDINALS
        or SHORT_ROLES[kind] in ROLE_WORDS.get(w, ())
        or (len(w) > 2 and kind.startswith(w))
        or any(x.startswith(w) for x in name)
        for w in toks
    )


def describe(c: dict) -> str:
    name = next((c[k] for k in ("title", "label", "placeholder", "id") if c.get(k)), "")
    return f"{c.get('role', '')} '{name}'".strip()


def _word_hit(w: str, name_words: set[str], value_words: set[str]) -> float:
    """Score a target word, preferring the control name over its current value."""
    if w in name_words:
        return 1.0
    if len(w) >= 3 and any(x.startswith(w) for x in name_words):
        return 1.0
    if w in value_words:
        return 0.75
    if len(w) >= 3 and any(x.startswith(w) for x in value_words):
        return 0.6
    return 0.0


def score_candidate(target_words: list[str], roles: set[str] | None, c: dict) -> float:
    name_words = set(words(candidate_name_text(c)))
    value_words = set(words(str(c.get("value") or "")))
    if not target_words:
        s = 0.6 if roles else 0.0
    else:
        hit = 0.0
        for w in target_words:
            if w.isdecimal() and w not in name_words and w not in value_words:
                # "Invoice 12" must not select "Invoice 123" or another invoice by name alone.
                return 0.0
            hit += _word_hit(w, name_words, value_words)
        s = hit / len(target_words)
    role = role_of(c)
    if roles:
        s = s + 0.3 if role in roles else s * 0.5
    if role == "AXStaticText":
        s *= 0.8
    elif role not in INTERACTIVE:
        s *= 0.6
    if c.get("w", 1) <= 0 or c.get("h", 1) <= 0:
        s = 0.0
    return min(s, 1.0)


def _name_tightness(target_words: list[str], c: dict) -> float:
    if not target_words:
        return 0.0
    name_words = set(words(candidate_name_text(c)))
    if not name_words:
        return 0.0
    exact = sum(1 for w in target_words if w in name_words)
    return exact / max(len(name_words), len(target_words))


def _spatial_rank(hints: set[str], c: dict) -> tuple[float, float]:
    x = float(c.get("x", 0))
    y = float(c.get("y", 0))
    primary = 0.0
    if "left" in hints or "sidebar" in hints:
        primary -= x
    elif "right" in hints:
        primary += x
    if "bottom" in hints or "lower" in hints or "footer" in hints:
        secondary = y
    else:
        secondary = -y
    return primary, secondary


def _full_name_matches(target: str, roles: set[str] | None, candidates: list[dict]) -> list[dict]:
    """Shortlist controls whose visible name already earns the maximum score."""
    text = target.strip().lower()
    names = {text}
    parts = text.rsplit(maxsplit=1)
    if parts and parts[-1] in ROLE_WORDS:
        if len(parts) == 1 or parts[0] == "the":
            return []  # A role alone, e.g. "the button".
        names.add(parts[0])
    if text.startswith("the "):
        names |= {name.removeprefix("the ").lstrip() for name in names}

    matches = []
    top = None
    for c in candidates:
        y = c.get("y", 0)
        if not isinstance(y, (int, float)) or (top is not None and y >= top):
            continue  # A later tie can win only if it's higher on the screen.
        role = role_of(c)
        if role not in (roles or INTERACTIVE) or role == "AXStaticText":
            continue
        label = c.get("title") or c.get("label") or c.get("placeholder")
        if not isinstance(label, str) or label.strip().lower() not in names:
            continue
        if c.get("w", 1) > 0 and c.get("h", 1) > 0:
            matches.append(c)
            top = y
    return matches


def match_ax(target: str, candidates: list[dict], threshold: float = 0.5) -> tuple[dict, float] | None:
    """Best AX candidate for a description, with ordinals ("second result")."""
    toks = words(target.replace("check box", "checkbox"))
    candidates = [c for c in candidates if fits(toks, c)]
    ordinal = next((ORDINALS[t] for t in toks if t in ORDINALS), None)
    roles: set[str] | None = None
    for t in toks:
        if t in ROLE_WORDS:
            roles = (roles or set()) | ROLE_WORDS[t]
    raw_content = [t for t in toks if t not in STOP and t not in ORDINALS and t not in ROLE_WORDS]
    hints = {t for t in raw_content if t in SPATIAL_HINTS}
    core_content = [t for t in raw_content if t not in SPATIAL_HINTS]
    # Keep a spatial word as literal content when it is the whole target (for example, "Top").
    content = core_content if core_content else raw_content
    if not core_content:
        hints = set()

    def score_all(target: list[str]) -> list[tuple[float, dict]]:
        out = [(score_candidate(target, roles, c), c) for c in candidates]
        return [(s, c) for s, c in out if s > 0]

    scored = score_all(content)
    if hints and (not scored or max(s for s, _ in scored) < threshold):
        scored = score_all(raw_content)
        content = raw_content
        hints = set()
    if not scored:
        return None
    best = max(s for s, _ in scored)
    if best < threshold:
        return None
    if ordinal is None:
        # Prefer a control named by the request, then its match score. Preserve
        # overlay and spatial hints to resolve the remaining candidates.
        def primary_rank(sc: tuple[float, dict]) -> tuple:
            s, c = sc
            named = named_in(target, c)
            called = named == 3 and s >= threshold and role_of(c) != "AXStaticText"
            return (
                called,
                round(s, 4),
                named,
                bool(c.get("layer")),
                round(_name_tightness(content, c), 4),
            )

        rank = max(primary_rank(sc) for sc in scored)
        top = [sc for sc in scored if primary_rank(sc) == rank]
        if roles and len(top) > 1 and top[0][1].get("role") in SHORT_ROLES:
            return None  # Two same-kind controls (often a page button and a window button).
        if not content and top[0][1].get("role") in SHORT_ROLES and not named_in(target, top[0][1]):
            return None  # A role alone must not choose an unnamed window control.
        s, c = max(top, key=lambda sc: (_spatial_rank(hints, sc[1]), -sc[1].get("y", 0)))
        return c, s
    # Ordinals: among good matches, keep the most common role (rows of
    # results rather than the heading that also says "results"), then count
    # in reading order.
    group = [(s, c) for s, c in scored if s >= best - 0.15]
    counts: dict[str, int] = {}
    for _, c in group:
        counts[role_of(c)] = counts.get(role_of(c), 0) + 1
    role = max(counts, key=lambda r: (counts[r], r in INTERACTIVE and r != "AXStaticText"))
    group = sorted(
        (c for _, c in group if role_of(c) == role), key=lambda c: (round(c.get("y", 0) / 8), c.get("x", 0))
    )
    if not group:
        return None
    i = len(group) - 1 if ordinal == -1 else ordinal - 1
    if i >= len(group) or (not content and group[i].get("role") == "button"):
        return None
    return group[i], best


class ProviderGrounder:
    """Ask a vision model for one `click X Y` line on the newest frame.

    Works with `gemini-computer-use:<model>` (native computer-use actions on
    a 0-999 grid, mapped back to frame pixels by the adapter), any provider
    that takes images, and local servers (MLX via `mlx_vlm.server` or LM
    Studio) through `openai-compatible:` / `lmstudio:` specs.
    """

    def __init__(self, spec: str, config):
        from ..providers import get_provider

        self.spec = spec
        self.provider = get_provider(spec, config)
        self.name = spec
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    async def locate(self, target: str, frame: Frame) -> tuple[int, int] | None:
        grid = coordinate_space(self.provider) == NORM1000  # e.g. Gemini models point on a 0-1000 grid
        units = (
            f"on a 0-{GRID} grid (0 0 top-left, {GRID} {GRID} bottom-right)"
            if grid
            else f"in screenshot pixels (the screenshot is {frame.width}x{frame.height})"
        )
        prompt = (
            f"Click the center of: {target}.\n"
            f'Reply with exactly one line `click X Y` {units}, or `say "not found"` if it is not visible.'
        )
        msgs = [
            Message("system", "You are a GUI grounding model. Output one command line only."),
            Message("user", prompt),
        ]
        text = ""
        self.calls += 1
        async for chunk in self.provider.stream(msgs, images=[frame], max_tokens=200):
            text += chunk
        t = getattr(self.provider, "timing", None)
        self.input_tokens += getattr(t, "input_tokens", 0) or 0
        self.output_tokens += getattr(t, "output_tokens", 0) or 0
        # Only a single click identifies the target. A scroll anchor can be
        # the centre of the screen even when the target is nowhere in sight.
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            return None
        width, height = (GRID + 1, GRID + 1) if grid else (frame.width, frame.height)
        parsed = [parse_line(line, width=width, height=height) for line in lines]
        if any(not isinstance(cmd, Command) for cmd in parsed):
            return None
        clicks = [cmd for cmd in parsed if cmd.verb == "click"]
        if len(clicks) != 1 or any(cmd.verb not in {"click", "say"} for cmd in parsed):
            return None
        if any("not found" in str(cmd.args.get("text", "")).casefold() for cmd in parsed if cmd.verb == "say"):
            return None
        cmd = clicks[0]
        if not isinstance(cmd, Command) or cmd.verb != "click":
            return None
        if cmd.args["button"] != "left" or cmd.args["count"] != 1:
            return None
        x, y = cmd.args["x"], cmd.args["y"]
        if grid:
            return grid_to_px(x, frame.width), grid_to_px(y, frame.height)
        return x, y


AxQuery = Callable[[], Awaitable[list[dict] | None]]
AX_POLL_S = 0.25


class Resolver:
    """Tiers: AX fuzzy match (free, ms) -> a choice question over the numbered
    AX table (Decisions API, text only) -> pixel grounder on the frame."""

    def __init__(
        self,
        ax_query: AxQuery | None,
        grounder: ProviderGrounder | None,
        frame: Callable[[], Frame | None],
        chooser=None,
        max_choices: int = 40,
        *,
        elements: ElementStore | None = None,
        ring: FrameRing | None = None,
    ):
        self.ax_query = ax_query
        self.elements = elements
        self.ring = ring  # a changed frame wakes a pending AX retry
        self.grounder = grounder
        self.frame = frame
        self.chooser = chooser  # a Decider; None disables the choice tier
        self.max_choices = max_choices
        self.stats = {"ax": 0, "ax_choice": 0, "grounder": 0, "miss": 0}

    def _found(self, c: dict, via: str, t0: float, score: float) -> Found:
        return Found(
            int(c["x"] + c["w"] / 2),
            int(c["y"] + c["h"] / 2),
            describe(c),
            via,
            (time.perf_counter() - t0) * 1000,
            score,
            c.get("role", ""),
        )

    async def _choose(self, target: str, cands: list[dict]) -> dict | None:
        from ..decide.base import Question

        usable = [c for c in cands if c.get("w", 0) > 0 and c.get("h", 0) > 0][: self.max_choices]
        if not usable:
            return None
        # Reading order, numbered, so "second" and "below X" are answerable.
        usable.sort(key=lambda c: (round(c.get("y", 0) / 8), c.get("x", 0)))
        options = [
            f"{i + 1}. {describe(c)}" + (f" = {c['value'][:40]!r}" if c.get("value") else "")
            for i, c in enumerate(usable)
        ]
        no_match = "none of these"
        options.append(no_match)
        q = Question(
            name="target",
            kind="choice",
            instructions=f"Elements of the app on screen, in reading order (top to bottom). Which one does the user mean by: {target!r}?",
            options=options,
        )
        try:
            async with asyncio.timeout(6):
                answers = await self.chooser.decide([q])
        except Exception:
            return None
        a = answers[0] if answers else None
        if a is None or not a.choice or a.choice == no_match:
            return None
        # With one unrelated element the local decider ties it with "none of these" at 0.5.
        probabilities = a.probabilities or {}
        p = probabilities.get(a.choice, a.confidence)
        if p is not None and (p < 0.4 or p <= probabilities.get(no_match, 0.0)):
            return None
        return usable[options.index(a.choice)] if a.choice in options else None

    async def _matching_table(self, target: str, previous: ElementTable | None) -> None:
        while True:
            previous = await self.elements.next_table(previous)
            if match_ax(target, list(previous.elements.values())):
                return

    async def _wait_for_retry(self, target: str, previous: ElementTable | None, delay: float, seq: int) -> None:
        """Wait up to `delay` for a reason to query AX again: a pushed table
        that matches (never act on its coordinates) or a changed screen frame
        after `seq` (public #71: the control usually appears with the frame,
        so the retry runs then instead of at the end of a fixed delay)."""
        waits = []
        if self.elements is not None:
            waits.append(self._matching_table(target, previous))
        if self.ring is not None:
            waits.append(self.ring.wait_for(lambda f: f.seq > seq and f.changed, timeout=delay))
        if not waits:
            await asyncio.sleep(delay)
            return
        tasks = [asyncio.ensure_future(w) for w in waits]
        try:
            # The table can be truncated or the client may not push one: the delay still bounds the wait.
            await asyncio.wait(tasks, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def find(self, target: str, *, wait_s: float = 1.5) -> Found | None:
        """AX first (retrying briefly: the element may be about to appear),
        then the grounder."""
        t0 = time.perf_counter()
        deadline = t0 + wait_s
        cands: list[dict] | None = None
        while self.ax_query is not None:
            # A table can arrive while the client is answering ax.query.
            previous = self.elements.latest if self.elements is not None else None
            seq = self.ring.seq if self.ring is not None else 0  # a frame during the query wakes the retry
            cands = await self.ax_query()
            if cands is None:  # client cannot answer AX queries
                break
            m = match_ax(target, cands)
            if m:
                c, s = m
                self.stats["ax"] += 1
                return self._found(c, "ax", t0, s)
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            await self._wait_for_retry(target, previous, min(AX_POLL_S, remaining), seq)
        if cands and self.chooser is not None:
            c = await self._choose(target, cands)
            if c is not None:
                self.stats["ax_choice"] += 1
                return self._found(c, "ax+choice", t0, 0.8)
        frame = self.frame()
        if self.grounder is not None and frame is not None:
            try:
                async with asyncio.timeout(15):
                    pt = await self.grounder.locate(target, frame)
            except Exception:
                pt = None
            if pt:
                self.stats["grounder"] += 1
                return Found(
                    pt[0], pt[1], target, f"grounder:{self.grounder.name}", (time.perf_counter() - t0) * 1000, 0.7
                )
        self.stats["miss"] += 1
        return None
