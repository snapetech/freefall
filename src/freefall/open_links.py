"""URL rules for open. No DNS, network calls or application lookup."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import unquote, urlsplit

import idna

from .tlds import TLDS

SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
# A Windows drive path is a folder, not a URL scheme ("C:\Users" is not scheme "C").
_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
# Never infer a web address from an absolute path or an application suffix.
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.I | re.ASCII)
REFUSED = "open_scheme_refused: use an HTTP or HTTPS link or a mailto draft"
INVALID = "open_invalid_url: check the address and encode spaces as %20"
# A name spelled in another script that ends in one of these is a file the
# person named, not a host. Keep the existing ASCII suffix rules unchanged.
_SCRIPTED_FILE_SUFFIXES = (
    ".zip",
    ".mov",
    ".mp4",
    ".mkv",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".tar",
    ".gz",
    ".rar",
    ".7z",
    ".wav",
    ".mp3",
    ".csv",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".log",
    ".txt",
    ".pdf",
    ".docx",
    ".xlsx",
)


def _loopback_host(host: str) -> bool:
    """Whether a hostname is localhost or a valid IP loopback literal."""
    name = host.strip("[]").lower().rstrip(".")
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def instant_link(name: str) -> str | None:
    """Recognize explicit schemes even when invalid, so the planner never retries them.

    A bare name becomes an https link only when it parses as a host whose
    top-level domain is real (IANA root zone): "budget.csv" or "Notes" stay
    names for the client to resolve as an app or folder.
    """
    host = re.split(r"[/#?]", name, maxsplit=1)[0]
    if host.startswith("[") and "]" in host:
        # An IPv6 literal keeps its colons inside the brackets: [::1]:8000.
        close = host.index("]")
        domain, port = host[: close + 1], host[close + 1 :].removeprefix(":")
    else:
        domain, _, port = host.partition(":")
    ascii_domain = domain
    if not domain.isascii():
        try:
            ascii_domain = idna.encode(domain, uts46=True, transitional=False).decode("ascii")
        except (idna.IDNAError, UnicodeError):
            ascii_domain = ""
        if ascii_domain and domain.lower().endswith(_SCRIPTED_FILE_SUFFIXES):
            ascii_domain = ""
    rest = name[len(host) :]
    # Preserve an empty port so link_error refuses it instead of silently
    # opening the host with the delimiter dropped.
    ascii_host = ascii_domain + (f":{port}" if port or host.endswith(":") else "")
    if ascii_domain and _loopback_host(ascii_domain) and (not port or port.isdecimal()):
        return "http://" + name
    # Preserve bundle identifiers and common local names such as Notes.app.
    local = domain.lower().startswith(("com.", "org.", "net.", "io.")) and domain.count(".") >= 2
    local |= domain.lower().endswith((".app", ".exe", ".txt", ".md", ".pdf", ".docx", ".xlsx"))
    real = ascii_domain.rpartition(".")[2].lower() in TLDS
    if not local and real and _DOMAIN.fullmatch(ascii_domain) and (not port or port.isdecimal()):
        return "https://" + ascii_host + rest
    if SCHEME.match(name):
        return name
    return None


def link_error(name: str) -> str | None:
    """Plain app and folder names are resolved by the client as before."""
    name = name.strip()
    if _DRIVE_PATH.match(name):
        return None
    if not SCHEME.match(name):
        return None
    if name.partition(":")[0].lower() not in {"http", "https", "mailto"}:
        return REFUSED
    if re.search(r'[\s\\"<>]|%(?![0-9a-fA-F]{2})', name) or not unquote(name).isprintable():
        return INVALID
    try:
        url = urlsplit(name)
        if url.scheme == "mailto":
            # Only ordinary draft fields. Never allow arbitrary mail-client options.
            if name[7:].startswith("//") or "#" in name or not re.fullmatch(r"[^@/:,;?&%]+@[\w.-]+", url.path):
                return INVALID
            if url.query and any(
                field.partition("=")[0].lower() not in {"subject", "body"} or "=" not in field
                for field in url.query.split("&")
            ):
                return INVALID
        elif not url.hostname or "@" in url.netloc or "%" in url.netloc or url.port == 0 or url.netloc.endswith(":"):
            return INVALID
    except ValueError:
        return INVALID
    return None
