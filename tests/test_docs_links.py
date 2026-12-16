"""Check the static GitHub Pages tree without fetching URLs."""

import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

DOCS = Path(__file__).resolve().parents[1] / "docs"
SITE = urlsplit("https://walidboulanouar.github.io/freefall/")


class Page(HTMLParser):
    def __init__(self, html: str):
        super().__init__()
        self.links: list[str] = []
        self.ids: set[str] = set()
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key in ("href", "src") and value:
                self.links.append(value)
            if key == "id" and value:
                self.ids.add(value)


def broken_links(root: Path) -> list[str]:
    # Match case even when the checkout is on a case-insensitive filesystem.
    files = {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}
    pages = {name: Page(p.read_text(encoding="utf-8")) for name, p in files.items() if name.endswith(".html")}
    links = {name: page.links for name, page in pages.items()}
    sitemap = ET.parse(root / "sitemap.xml")
    links["sitemap.xml"] = [loc.text.strip() for loc in sitemap.iterfind(".//{*}loc") if loc.text]
    text = (root / "llms.txt").read_text(encoding="utf-8")
    links["llms.txt"] = re.findall(r"\]\(([^)\s]+)\)", text)

    errors = []
    for source, urls in links.items():
        base = urljoin(SITE.geturl(), source)
        for url in urls:
            target = urlsplit(urljoin(base, url))
            if target.hostname != SITE.hostname:
                continue
            path = unquote(target.path)
            if not path.startswith(SITE.path):
                errors.append(f"{source} -> {url} (outside {SITE.path})")
                continue
            name = path.removeprefix(SITE.path)
            # Pages serves a directory only when it has an index.
            if not name or name.endswith("/"):
                name += "index.html"
            elif name not in files and f"{name}/index.html" in files:
                name += "/index.html"
            if name not in files:
                errors.append(f"{source} -> {url} (missing {name})")
            elif target.fragment and name in pages and unquote(target.fragment) not in pages[name].ids:
                errors.append(f"{source} -> {url} (missing anchor in {name})")
    return sorted(errors)


def test_published_links():
    errors = broken_links(DOCS)
    assert not errors, "\n".join(errors)


def test_broken_links(tmp_path):
    (tmp_path / "index.html").write_text('<h2 id="install">Install</h2>')
    notes = tmp_path / "release-notes"
    notes.mkdir()
    (notes / "v1.md").touch()
    (tmp_path / "sitemap.xml").write_text(f"<urlset><url><loc>{SITE.geturl()}release-notes/</loc></url></urlset>")
    (tmp_path / "llms.txt").write_text("[Install](./#install) [Old](./#old)")
    guide = tmp_path / "guide"
    guide.mkdir()
    (guide / "index.html").write_text(
        '<a href="../#install">Install</a><a href="https://example.org/">External</a>'
        '<img src="../missing.png"><a href="../release-notes/v1.md?raw=1">Notes</a>'
    )

    assert broken_links(tmp_path) == [
        "guide/index.html -> ../missing.png (missing missing.png)",
        "llms.txt -> ./#old (missing anchor in index.html)",
        f"sitemap.xml -> {SITE.geturl()}release-notes/ (missing release-notes/index.html)",
    ]
