"""A dictated host that is internationalized or on this computer opens.

`open` turns a bare name into a link only when its top-level domain is real.
Two kinds of host fell through that rule: a name written the way it is spelled
("münchen.de", whose root-zone form is punycode), and a server on this computer
("localhost:3000"), which a dev server serves over http rather than https.
Both now open, and everything that was an app or folder name before stays one.
"""

import pytest

from freefall.open_links import instant_link, link_error

OPENED = [
    # An internationalized name, opened in the form the root zone holds.
    ("münchen.de", "https://xn--mnchen-3ya.de"),
    ("Bücher.de", "https://xn--bcher-kva.de"),
    ("münchen.de/path", "https://xn--mnchen-3ya.de/path"),
    ("münchen.de:8080/x", "https://xn--mnchen-3ya.de:8080/x"),
    ("münchen.de/path?q=1", "https://xn--mnchen-3ya.de/path?q=1"),
    # A server on this computer, over http.
    ("localhost", "http://localhost"),
    ("localhost:3000", "http://localhost:3000"),
    ("localhost:3000/app", "http://localhost:3000/app"),
    ("127.0.0.1", "http://127.0.0.1"),
    ("127.0.0.1:8080", "http://127.0.0.1:8080"),
    ("[::1]:8000", "http://[::1]:8000"),
    # UTS #46 without the transitional mapping: faß is its own letter, so
    # this is a different name from fass.example.org (jiangjiangshishi123's
    # review of #2743).
    ("faß.example.org", "https://xn--fa-hia.example.org"),
    ("straße.de", "https://xn--strae-oqa.de"),
    # Unchanged: an ordinary host keeps its port and path.
    ("example.com:8080/x", "https://example.com:8080/x"),
    ("xn--mnchen-3ya.de", "https://xn--mnchen-3ya.de"),
]


@pytest.mark.parametrize("name,link", OPENED)
def test_a_host_that_opens(name, link):
    assert instant_link(name) == link
    # The gate that every `open` command goes through accepts it.
    assert link_error(link) is None


STILL_A_NAME = [
    # No real top-level domain: an app or a folder, as before.
    "Notes",
    "Safari.app",
    "budget.csv",
    "com.apple.Safari",
    "münchen",
    "münchen.local",
    # A host name that merely starts like the loopback one.
    "localhostish.com",
    # Not a loopback address, so the ordinary https rule applies.
    "127.0.0.1.example.com",
    # An invalid IPv4 literal is not treated as a loopback address.
    "127.999.0.1",
    # A port that is not a number is not a host:port.
    "localhost:abc",
    # A name in another script that ends in a file suffix is a file the
    # person named, not a host, while the ASCII form still opens.
    "预算.zip",
    "剪辑.mov",
    "résumé.pdf",
]


REFUSED = [
    # An empty port keeps its delimiter, so the URL check refuses it as it
    # did before this change rather than opening it with the port dropped.
    "example.org:",
    "example.org:/notes",
    "localhost:",
]


@pytest.mark.parametrize("name", REFUSED)
def test_an_empty_port_is_still_refused(name):
    link = instant_link(name)
    assert link is not None
    assert link_error(link) is not None


def test_an_ascii_file_suffix_still_opens_as_it_did():
    """Only a name spelled in another script is read as a file: budget.zip
    opened as a link before this change and still does."""
    assert instant_link("budget.zip") == "https://budget.zip"


@pytest.mark.parametrize("name", STILL_A_NAME)
def test_still_a_name(name):
    link = instant_link(name)
    assert link is None or not link.startswith(("http://127", "http://localhost", "http://[::1]"))
