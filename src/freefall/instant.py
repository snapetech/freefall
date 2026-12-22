"""Instant commands: a small multilingual grammar matched before any model call.

    open <app or folder>       -> open "<name>"
    scroll up|down [N]         -> scroll X Y 0 DY   (N notches of 3 lines, default 3)
    scroll down a [full] page | page down | scroll up 2 pages | half a page
                               -> scroll X Y 0 DY   (a page is 85% of the frame height)
    next tab | previous tab    -> press control+tab | press control+shift+tab
    zoom in | zoom out         -> press cmd+= | press cmd+-   (ctrl on Windows and Linux)
    find | open the find bar | go back | go forward | reload | new tab | undo
    (and Spanish: buscar en esta página, atrás, adelante, recargar, nueva pestaña, deshacer;
     and Brazilian Portuguese: buscar na página, voltar, avançar, recarregar a página, nova aba, desfazer)
                               -> press cmd+f | cmd+[ | cmd+] | cmd+r | cmd+t | cmd+z
                                  (ctrl+f, alt+left, alt+right, ctrl+r, ctrl+t, ctrl+z off macOS)
                                  all but undo only in a known browser (is_browser)
    press <key chord>          -> press <chord>
    click | double click | right click   -> at the pointer
    type <text>                -> type "<text>"
    again | a little more      -> within 15 s of a scroll: the same scroll
                                  (a little more: half of it)
    another page | one more page -> the same scroll again within 15 s, else one page down

A match becomes ordinary command lines. The session runs them through the
safety gate and its mode (dry-run, background, drive) exactly like lines a
model wrote. Anything else, including a phrase that only looks like one of
these ("open the settings and turn on dark mode", "type a reply to Anna"),
returns None and goes to the model as before. No model, network or key is
needed for a match.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

from .act.keys import parse_combo
from .platforms import resolve_platform
from .commands import MAX_TYPE_CHARS, quote
from .commands import MAX_OPEN_CHARS as MAX_LINK_CHARS
from .open_links import instant_link, link_error

REPEAT_WINDOW_S = 15.0
NOTCH_PX = 120  # one scroll notch: 3 lines of 40 px in screenshot space
DEFAULT_NOTCHES = 3
MAX_NOTCHES = 30
MAX_OPEN_CHARS = 60
PAGE_FRACTION = 0.85  # a page: this much of the frame height, so a little context stays
MAX_PAGES = 10

# Words that make a phrase a task for the model rather than an instant command.
_TASKY = re.compile(
    r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b|[,;:!?]", re.I
)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
_OPEN_NAME = re.compile(r"^[\w .'&+~/-]+$")
_POLITE = re.compile(
    r"^(?:please\s+|hey\s+freefall[,\s]+|freefall[,\s]+|can you\s+|could you\s+|por\s+favor[,\s]+|pode\s+)+",
    re.I,
)
# Speech services often add a question mark to the polite form of a short
# command. Preserve it when it may be typed text, an address, or part of a key.
_CAN_YOU = re.compile(r"\b(?:can|could) you\s", re.I)
# "open up Chrome" is "open Chrome", and "open it up" is "open it". A capital
# Up may begin a name ("open Up Next"), so it stays.
_OPEN_UP = re.compile(r"^(open)\s+(?:(it)\s+up\b|(?-i:up)(?=\s))", re.I)
# For trailing words (also app, folder and key below), match only the last
# separator and strip the rest. On a miss, \s+ retries at every space in a run.
_PLEASE_SUFFIX = re.compile(r"\s(?:please|por\s+favor)[.!]*$", re.I)
_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    re.I,
)
_NUM = {"a": 1, "one": 1, "1": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_PAGE_SCROLL = re.compile(
    r"^(?:scroll|go|move)\s+(up|down)\s+(?:by\s+)?"
    r"(?:(half)\s+(?:a\s+|of\s+a\s+)?|(a|one|two|three|four|five|\d{1,2})\s+(?:full\s+|whole\s+|entire\s+)?)"
    r"(?:page|screen)s?$",
    re.I,
)
_PAGE_KEY = re.compile(r"^page\s+(up|down)$", re.I)
_ANOTHER_PAGE = re.compile(r"^(?:another|one\s+more|next)\s+(?:full\s+)?(?:page|screen)$|^another(?:\s+one)?$", re.I)
_TAB = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$", re.I)
# Exact Mandarin dictation only. Reuse the same platform and browser checks.
_ZH_COMMANDS = {
    "向下滚动": "scroll down",
    "向上滚动": "scroll up",
    "向下翻页": "page down",
    "向上翻页": "page up",
    "下一个标签页": "next tab",
    "上一个标签页": "previous tab",
    "放大": "zoom in",
    "缩小": "zoom out",
    "在本页查找": "find",
    "刷新页面": "reload",
    "新建标签页": "new tab",
    "撤销": "undo",
}
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
_CLICK = re.compile(r"^(?:(double|right)[\s-]+)?click(?:\s+(?:here|there|it|that))?$", re.I)
# Common app shortcuts, English and Spanish, by exact phrasing only: anything
# longer ("find Jev on this page", "go back to the inbox") goes to the model.
# Each is one key chord, so nothing is typed and no text field is involved.
_SHORTCUT_PHRASES = {
    "find": (
        r"find|find\s+(?:on|in)\s+(?:this\s+|the\s+)?page|(?:open|show)\s+(?:the\s+)?find(?:\s+bar)?"
        r"|search\s+(?:on\s+)?(?:this|the)\s+page"
        r"|abr[ea]\s+(?:la\s+)?barra\s+de\s+b[uú]squeda|buscar\s+en\s+(?:la|esta)\s+p[aá]gina"
        r"|(?:buscar|procurar)\s+n(?:a|esta)\s+p[aá]gina|(?:abrir\s+)?(?:a\s+)?barra\s+de\s+(?:busca|pesquisa)"
    ),
    "back": (
        r"(?:go\s+)?back|go\s+back\s+a\s+page|(?:ir\s+)?atr[aá]s|vuelve\s+atr[aá]s|volver(?:\s+atr[aá]s)?|regresar"
        r"|voltar(?:\s+(?:uma\s+)?p[aá]gina|\s+atr[aá]s)?|ir\s+para\s+tr[aá]s"
    ),
    "forward": (
        r"go\s+forward|(?:ir\s+)?adelante|avanzar|avan[cç]ar|ir\s+(?:para\s+(?:a\s+)?frente|adiante)"
    ),  # a bare "forward" could mean an email
    "reload": (
        r"(?:reload|refresh)(?:\s+(?:the|this)\s+page)?"
        r"|(?:recarga|recargar|actualiza|actualizar)(?:\s+(?:la|esta)\s+p[aá]gina)?"
        r"|(?:recarregar|atualizar)(?:\s+(?:a|esta)\s+p[aá]gina)?"
    ),
    "new_tab": (
        r"(?:open\s+)?(?:a\s+)?new\s+tab|(?:abr[ea]\s+)?(?:una\s+)?nueva\s+pesta[nñ]a"
        r"|(?:abrir\s+)?(?:uma\s+)?nova\s+aba"
    ),
    "undo": r"undo(?:\s+(?:that|it|this))?|deshac(?:er|e)(?:\s+eso)?|desfazer(?:\s+isso)?",
}
_SHORTCUT = re.compile("^(?:" + "|".join(f"(?P<{name}>{rx})" for name, rx in _SHORTCUT_PHRASES.items()) + ")$", re.I)
# These keys mean something else outside a browser: cmd+r is Run in Xcode and
# Reply in Mail, cmd+[ outdents in code editors, cmd+t opens the Fonts panel
# in Mail, cmd+f finds in the source, not on a page. They run locally only
# when the app input goes to is a known browser; anywhere else (or when the
# brain does not know the app) the phrase goes to the model. Undo is global.
BROWSER_ONLY = frozenset({"find", "back", "forward", "reload", "new_tab"})
# Browser app names as the clients report them (macOS localizedName, the
# Windows and Linux target's name), lowercased, without ".exe".
_BROWSER_NAMES = frozenset(
    {
        "chrome",
        "msedge",
        "edge",
        "arc",
        "orion",
        "zen",
        "zen browser",
        # Tor/Mullvad: exact names only, "Mullvad" alone is the VPN app.
        "tor browser",
        "torbrowser",
        "mullvad browser",
        "mullvadbrowser",
        "duckduckgo",
        "librewolf",
        "waterfox",
        "floorp",
        "vivaldi",
        "sigmaos",
        "dia",
        "comet",
        "thorium",
        "yandex",
        "whale",
        "naver whale",
        "epiphany",
        "gnome web",
        "konqueror",
    }
)
# Families with channels and editions: "Google Chrome Canary", "Firefox
# Developer Edition", "Safari Technology Preview", "Microsoft Edge Beta".
_BROWSER_FAMILY = re.compile(
    r"^(?:google\s+chrome|chromium|microsoft\s+edge|mozilla\s+firefox|firefox|safari|brave(?:\s+browser)?|opera)"
    r"(?:\s.*)?$"
)


def is_browser(app: str | None) -> bool:
    """True when `app` (a reported or target app name) is a known web browser."""
    if not isinstance(app, str):
        return False
    name = re.sub(r"\.exe$", "", app.strip().lower()).strip()
    return name in _BROWSER_NAMES or bool(_BROWSER_FAMILY.match(name))


def _shortcut_keys(name: str, platform: str | None) -> tuple[str, ...]:
    mac = resolve_platform(platform) == "macos"
    if name == "back":
        return ("cmd", "[") if mac else ("alt", "left")
    if name == "forward":
        return ("cmd", "]") if mac else ("alt", "right")
    key = {"find": "f", "reload": "r", "new_tab": "t", "undo": "z"}[name]
    return ("cmd" if mac else "control", key)


_REPEAT = re.compile(
    r"^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)"
    r"|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    re.I,
)
# Brazilian Portuguese (pt-BR) exact phrases mirroring the English grammar above.
_PT_NUM = {"uma": 1, "um": 1, "duas": 2, "dois": 2, "três": 3, "tres": 3, "quatro": 4, "cinco": 5}
_PT_ARTICLE = re.compile(r"^(o|a|os|as|um|uma|meu|minha|este|esta|esse|essa|novo|nova)\b", re.I)
_PT_TASKY = re.compile(
    r"\b(e|ent[aã]o|em|no|na|nos|nas|com|para|pra|de|do|da|por|sobre|at[eé]|se|que)\b|[,;:!?]",
    re.I,
)
_PT_SCROLL = re.compile(
    r"^(?:rolar|rola)\s+(?:para|pra)\s+(baixo|cima)"
    r"(?:\s+(?:por\s+)?(\d{1,3})(?:\s+(?:vezes|linhas))?|\s+(um\s+pouco|pouco|muito))?$",
    re.I,
)
_PT_PAGE = re.compile(
    r"^(?:(?:rolar|rola)\s+)?(?:(meia)\s+(?:p[aá]gina|tela)|"
    r"(?:(uma|duas|tr[eê]s|quatro|cinco|\d{1,2})\s+)?(?:p[aá]gina|tela)s?(?:\s+inteiras?)?)"
    r"\s+(?:para|pra)\s+(baixo|cima)$"
    r"|^(?:rolar|rola)\s+(?:para|pra)\s+(baixo|cima)\s+"
    r"(?:(meia)\s+(?:p[aá]gina|tela)|(uma|duas|tr[eê]s|quatro|cinco|\d{1,2})\s+(?:p[aá]gina|tela)s?(?:\s+inteira)?)$",
    re.I,
)
_PT_ANOTHER_PAGE = re.compile(r"^(?:outra|mais\s+uma)\s+(?:p[aá]gina|tela)(?:\s+inteira)?$", re.I)
_PT_TAB = re.compile(r"^(?:(?:ir|mudar)\s+para\s+)?(?:a\s+)?(pr[oó]xima\s+aba|aba\s+anterior)$", re.I)
_PT_ZOOM = re.compile(r"^(aumentar|diminuir|tirar)\s+(?:o\s+)?zoom$", re.I)
_PT_CLICK = re.compile(
    r"^(?:(clique\s+duplo|duplo\s+clique|clique\s+direito|clicar\s+com\s+(?:o\s+)?bot[aã]o\s+direito)"
    r"|(?:clicar|clique)(?:\s+(?:aqui|ali|nisso))?)$",
    re.I,
)
_PT_REPEAT = re.compile(
    r"^(de\s+novo|mais\s+uma\s+vez|continuar(?:\s+rolando)?)$|^(mais\s+um\s+pouco|um\s+pouco\s+mais)$",
    re.I,
)


class InstantError(ValueError):
    """A matched command that cannot run here; the message is for the user."""


@dataclass(frozen=True)
class Intent:
    kind: str  # open | scroll | press | click | type | repeat
    text: str = ""  # open: the name; type: the text
    keys: tuple[str, ...] = ()
    dx: int = 0
    dy: int = 0
    button: str = "left"
    count: int = 1
    scale: float = 1.0  # repeat: 1 = again, 0.5 = a little more
    pages: float = 0.0  # scroll: signed pages (down > 0); plan() turns it into pixels of the frame


def _quoted(s: str) -> str | None:
    s = s.strip()
    pairs = {'"': '"', "'": "'", "“": "”", "‘": "’"}
    if len(s) >= 2 and pairs.get(s[0]) == s[-1]:
        return s[1:-1]
    return None


def _task_between_quotes(body: str, mark: str) -> bool:
    # Ignore escapes and word apostrophes only for this check.
    body = re.sub(r"\\.", "", body)
    if mark == "“":
        body = body.replace("”", mark)
    elif mark == "'":
        body = re.sub(r"(?<=\w)'(?=\w)", "", body)

    # With the outer quotes removed, only the first and last marks can
    # separate two values. Searching every gap would split 'Say "yes" and "no"'.
    _, _, tail = body.partition(mark)
    gap, _, _ = tail.rpartition(mark)
    separators = " ,;:!?"
    return bool(gap and gap[0] in separators and gap.endswith(" ") and _TASKY.match(gap.lstrip(separators)))


def match(
    text: str,
    *,
    last_scroll: tuple[float, int, int] | None = None,
    now: float | None = None,
    platform: str | None = None,
    app: str | None = None,
) -> Intent | None:
    """The instant command `text` asks for, or None (send it to the model).

    `last_scroll` is (time, dx, dy) of the last scroll that ran in this
    session; "again" and "a little more" match only within 15 s of it.
    `platform` (session.create; None: the brain's own OS): zoom uses ctrl off macOS.
    `app` is the app input goes to (the target app, else the frontmost app
    the client reports; None: unknown). Find, back, forward, reload and new
    tab match only when it is a known browser (BROWSER_ONLY).
    """
    if not isinstance(text, str) or "\n" in text.strip() or len(text) > MAX_TYPE_CHARS + 16:
        return None
    # Do this before stripping sentence punctuation: a final dot or ! may
    # belong to the address. Keep multi-part requests on the planner path.
    request = text.strip()
    if polite := _POLITE.match(request):
        asked = _CAN_YOU.search(polite[0])
        request = request[polite.end() :]
        if asked and not re.match(r"(?:type|open)\b|press\b.*[\s+]\?$", request, re.I):
            request = request.removesuffix("?").rstrip()
    if please := _PLEASE_SUFFIX.search(request):
        request = request[: please.start()].rstrip().removesuffix(",")
    request = _OPEN_UP.sub(r"\1 \2", request)
    if match_open := re.fullmatch(r"(?:open|abrir)\s+(.+)", request, re.I):
        rest = match_open[1]
        quoted = _quoted(rest)
        if quoted is not None or not any(c.isspace() for c in rest):
            link = instant_link(quoted or rest)
            # A dictated sentence ends in a full stop: "Open Amazon.com."
            # Retry an unquoted bare name without one trailing period, and
            # keep the result only when it is an https link to a host with a
            # real TLD. Quoted addresses and anything with a path, query or
            # fragment keep the period, which may belong to the address.
            # App names win: "Notes." and "Safari.app." are no host, so they
            # stay app names below. The retry runs before accepting a
            # scheme-like reading ("example.org:8443." reads as a scheme).
            if (
                quoted is None
                and rest.endswith(".")
                and not any(c in rest for c in "/#?")
                and (link is None or not link.startswith("https://"))
            ):
                retry = instant_link(rest[:-1])
                if retry is not None and retry.startswith("https://"):
                    link = retry
            if link:
                return Intent("open", text=link)
    s = (request if "‘" in request else request.replace("’", "'")).rstrip(" .!").strip()
    s = _ZH_COMMANDS.get(s.removesuffix("。"), s)
    if not s:
        return None
    low = s.lower()
    # Split the verb on any whitespace run, not just a literal space: pasted
    # or dictated text may carry a tab or nonbreaking space after the verb
    # ("press\tcmd+t"), which must not send the command to the model (#422).
    verb_match = re.match(r"^(\S+)(?:\s+(.*))?$", s, re.S)
    if verb_match is None:
        return None
    verb = verb_match.group(1).lower()
    rest = (verb_match.group(2) or "").strip()

    # Quoted words are text to act on, never a shortcut ("search 'undo'").
    if not any(q in s for q in "\"'“”‘«»"):
        # Dictation and some keyboards send decomposed accents ("atra" plus a
        # combining acute), which the phrases below never match. Normalise
        # only this copy: the text that gets typed must stay as it was sent.
        m = _SHORTCUT.match(unicodedata.normalize("NFC", low).lstrip("¡¿").strip())
        if m and m.lastgroup:
            if m.lastgroup in BROWSER_ONLY and not is_browser(app):
                # Not here, and not as anything else either: "open the find
                # bar" must not become `open "find bar"`.
                return None
            return Intent("press", keys=_shortcut_keys(m.lastgroup, platform))

    if verb in {"type", "digitar", "digite"} and rest:
        q = _quoted(rest)
        if q is not None:
            if _task_between_quotes(q, rest[0]):
                return None
            body = q
        else:
            # Unquoted: literal text only when it does not read like a task
            # ("type a reply to Anna" goes to the model; quote it to type it).
            body = rest
            article, tasky = (_PT_ARTICLE, _PT_TASKY) if verb != "type" else (_ARTICLE, _TASKY)
            if article.match(body) or tasky.search(body):
                return None
        if not body or len(body) > MAX_TYPE_CHARS or "\n" in body or not body.isprintable():
            return None
        return Intent("type", text=body)

    if verb in {"open", "abrir"} and rest:
        if verb == "abrir":
            name = re.sub(r"^(?:o|a|meu|minha)\s+", "", rest, flags=re.I).strip()
            name = re.sub(r"\s(?:app|aplicativo)$", "", name, flags=re.I).strip()
            name = re.sub(r"\spasta$", "", name, flags=re.I).strip()
            article, tasky = _PT_ARTICLE, _PT_TASKY
            forbidden = {"aba", "janela", "nova aba", "uma nova aba", "isso", "isto"}
        else:
            name = re.sub(r"^(the|my)\s+", "", rest, flags=re.I).strip()
            name = re.sub(r"\s(app|application)$", "", name, flags=re.I).strip()
            name = re.sub(r"\sfolder$", "", name, flags=re.I).strip()
            article, tasky = _ARTICLE, _TASKY
            forbidden = {"tab", "window", "it", "this", "that", "up", "a new tab", "new tab"}
        if (
            not name
            or len(name) > MAX_OPEN_CHARS
            or len(name.split()) > 4
            or not _OPEN_NAME.match(name)
            or article.match(name)
            or tasky.search(name)
            or name.lower() in forbidden
        ):
            return None
        return Intent("open", text=name)

    m = _SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        notches = DEFAULT_NOTCHES
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= MAX_NOTCHES:
                return None
        elif m.group(3):
            word = m.group(3)
            notches = 8 if "lot" in word else DEFAULT_NOTCHES if word == "more" else 1
        return Intent("scroll", dy=sign * notches * NOTCH_PX)

    m = _PAGE_SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        if m.group(2):
            return Intent("scroll", pages=sign * 0.5)
        n = _NUM.get(m.group(3)) or int(m.group(3))
        if not 1 <= n <= MAX_PAGES:
            return None
        return Intent("scroll", pages=float(sign * n))

    m = _PAGE_KEY.match(low)
    if m:
        return Intent("scroll", pages=1.0 if m.group(1) == "down" else -1.0)

    if _ANOTHER_PAGE.match(low):
        if repeat := _repeat_intent(last_scroll, now):
            return repeat
        if low.startswith("another") and "page" not in low and "screen" not in low:
            return None  # a bare "another" means nothing without a scroll just before
        return Intent("scroll", pages=1.0)

    m = _TAB.match(low)
    if m:
        keys = ("control", "tab") if m.group(1) == "next" else ("control", "shift", "tab")
        return Intent("press", keys=keys)

    m = _ZOOM.match(low)
    if m:
        shortcut = "cmd" if resolve_platform(platform) == "macos" else "control"  # ctrl on Windows and Linux
        return Intent("press", keys=(shortcut, "=") if m.group(1) == "in" else (shortcut, "-"))

    if verb == "press" and rest:
        chord = re.sub(r"^(the\s+)", "", rest, flags=re.I)
        chord = re.sub(r"\s(key|keys)$", "", chord, flags=re.I).strip()
        words = chord.replace("+", " ").split()
        if not words or len(words) > 5:
            return None
        if "+" in chord:
            # parse_combo owns "+"-separated chords including the trailing-"++"
            # literal-plus syntax; the replace-roundtrip dropped a requested "+"
            # (typed "press cmd++" produced plain cmd).
            keys = parse_combo(chord)
        else:
            keys = parse_combo("+".join(words))
        if keys is None:
            return None
        return Intent("press", keys=tuple(keys))

    m = _CLICK.match(low)
    if m:
        modifier = m.group(1)
        if modifier == "double":
            return Intent("click", count=2)
        if modifier == "right":
            return Intent("click", button="right")
        return Intent("click")

    m = _REPEAT.match(low)
    if m:
        if repeat := _repeat_intent(last_scroll, now, scale=0.5 if m.group(2) else 1.0):
            return repeat
    return _match_pt(low, last_scroll=last_scroll, now=now, platform=platform)


def _repeat_intent(
    last_scroll: tuple[float, int, int] | None,
    now: float | None,
    scale: float = 1.0,
) -> Intent | None:
    """Return a repeat intent when `last_scroll` is within the repeat window."""
    if last_scroll is None or now is None:
        return None
    t, dx, dy = last_scroll
    if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
        return Intent("repeat", dx=dx, dy=dy, scale=scale)
    return None


def _match_pt(
    low: str,
    *,
    last_scroll: tuple[float, int, int] | None,
    now: float | None,
    platform: str | None,
) -> Intent | None:
    """Match exact Brazilian Portuguese (pt-BR) instant phrases."""
    m = _PT_SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "baixo" else -1
        notches = DEFAULT_NOTCHES
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= MAX_NOTCHES:
                return None
        elif m.group(3):
            notches = 8 if m.group(3) == "muito" else 1
        return Intent("scroll", dy=sign * notches * NOTCH_PX)

    m = _PT_PAGE.match(low)
    if m:
        half = m.group(1) or m.group(5)
        count = m.group(2) or m.group(6)
        direction = m.group(3) or m.group(4)
        sign = 1 if direction == "baixo" else -1
        if half:
            return Intent("scroll", pages=sign * 0.5)
        n = (_PT_NUM.get(count) or int(count)) if count else 1
        if not 1 <= n <= MAX_PAGES:
            return None
        return Intent("scroll", pages=float(sign * n))

    if _PT_ANOTHER_PAGE.match(low):
        return _repeat_intent(last_scroll, now) or Intent("scroll", pages=1.0)

    m = _PT_TAB.match(low)
    if m:
        keys = ("control", "tab") if m.group(1).startswith(("próxima", "proxima")) else ("control", "shift", "tab")
        return Intent("press", keys=keys)

    m = _PT_ZOOM.match(low)
    if m:
        shortcut = "cmd" if resolve_platform(platform) == "macos" else "control"
        return Intent("press", keys=(shortcut, "=") if m.group(1) == "aumentar" else (shortcut, "-"))

    m = _PT_CLICK.match(low)
    if m:
        special = m.group(1) or ""
        if "duplo" in special:
            return Intent("click", count=2)
        if "direito" in special:
            return Intent("click", button="right")
        return Intent("click")

    m = _PT_REPEAT.match(low)
    if m:
        return _repeat_intent(last_scroll, now, scale=0.5 if m.group(2) else 1.0)
    return None


def _scaled(v: int, k: float) -> int:
    """`v` times `k`, at least one 40 px line, same direction."""
    if not v:
        return 0
    return int(math.copysign(max(40, round(abs(v) * k)), v))


def plan(intent: Intent, width: int, height: int, pointer: tuple[int, int] | None = None) -> list[str]:
    """Command lines for `intent` on a frame of `width` x `height` pixels.

    `pointer` is the user's pointer in that frame's pixels, or None when it
    is unknown or outside the frame. Scrolls land at the pointer when known
    (the pointer then does not jump), else at the frame centre. A click
    needs the pointer.
    """
    if width <= 0 or height <= 0:
        raise InstantError("no screen frame yet")
    if pointer is not None and not (0 <= pointer[0] < width and 0 <= pointer[1] < height):
        pointer = None
    x, y = pointer if pointer is not None else (width // 2, height // 2)
    k = intent.kind
    if k == "scroll":
        dy = intent.dy
        if intent.pages:
            dy = int(math.copysign(max(NOTCH_PX, round(abs(intent.pages) * height * PAGE_FRACTION)), intent.pages))
        return [f"scroll {x} {y} {intent.dx} {dy}"]
    if k == "repeat":
        return [f"scroll {x} {y} {_scaled(intent.dx, intent.scale)} {_scaled(intent.dy, intent.scale)}"]
    if k == "press":
        return ["press " + "+".join(intent.keys)]
    if k == "type":
        return ["type " + quote(intent.text)]
    if k == "open":
        if error := link_error(intent.text):
            raise InstantError(error)
        if len(intent.text) > MAX_LINK_CHARS:
            raise InstantError(f"open address exceeds {MAX_LINK_CHARS} characters")
        return ["open " + quote(intent.text)]
    if k == "click":
        if pointer is None:
            raise InstantError(
                "Point at what to click, then hold the talk keys and say “click”: "
                "the pointer is not over the screen Freefall sees."
            )
        if intent.count == 2:
            return [f"double {x} {y}"]
        return [f"click {x} {y}" + (" right" if intent.button == "right" else "")]
    raise InstantError(f"unknown instant command {k!r}")


def _finite_number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def pointer_in_frame(gx: float, gy: float, frame, displays: dict) -> tuple[int, int] | None:
    """Global Quartz point -> pixels of `frame`, or None when outside it.

    A cropped frame (target-app capture) carries `region` [x, y, w, h] in
    global points; a whole-display frame maps through its display's origin
    and size from `session.create`.
    """
    if not (_finite_number(gx) and _finite_number(gy)):
        return None
    region = frame.meta.get("region")
    if isinstance(region, list) and len(region) == 4 and all(_finite_number(v) for v in region):
        ox, oy, w_pt, h_pt = region
    else:
        d = displays.get(frame.meta.get("display"))
        if not d:
            return None
        try:
            ox, oy = d["origin"][0], d["origin"][1]
            w_pt, h_pt = d["width_pt"], d["height_pt"]
        except (KeyError, IndexError, TypeError):
            return None
        if not all(_finite_number(v) for v in (ox, oy, w_pt, h_pt)):
            return None
        ox, oy, w_pt, h_pt = float(ox), float(oy), float(w_pt), float(h_pt)
    if not (w_pt > 0 and h_pt > 0):
        return None
    lx, ly = gx - ox, gy - oy
    if not (0 <= lx < w_pt and 0 <= ly < h_pt):
        return None
    return int(lx * frame.width / w_pt), int(ly * frame.height / h_pt)


if __name__ == "__main__":
    # Windows MSI preflight. This is the first turn, before any frame,
    # frontmost-app report or scroll history. Only classify, never execute.
    import sys

    request = sys.stdin.buffer.read().decode("utf-8")
    if match(request, platform="windows", app=sys.argv[1] or None) is not None:
        sys.stdout.buffer.write(b"instant")
