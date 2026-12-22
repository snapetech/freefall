"""A secret that straddles the scan limit is scrubbed, not half kept.

`redact` looks at the first `MAX_SCAN` characters and drops the rest, so a key
that starts inside that window and ends past it was cut in half: half a key is
not a match, so the half inside the window went to the log as plain text
(GHSA-63v5-4m2x-25qh). The window is a little longer than the limit now and the
result is cut after scrubbing, so the key is read whole and nothing past the
limit is kept.
"""

import pytest

from freefall.redact import MAX_SCAN, MARK, redact, scrub_long_tokens

SLACK = "xoxb-" + "1234567890" * 3
MODEL = "sk-proj-" + "A" * 40


def _at_the_limit(secret: str, offset: int) -> str:
    """Text where `secret` starts `offset` characters before the limit, so it
    ends past it. A space before it keeps the shapes' own leading boundary
    out of the way: this is about the cut, not about what is glued to what."""
    return "y" * (MAX_SCAN - offset - 1) + " " + secret


def _kept(out: str, secret: str) -> int:
    """The longest prefix of `secret` the output still holds, from four
    characters up: one or two characters of a key turn up in ordinary text
    ("a" is in "[redacted]"), and what matters is that no real part of it
    survives."""
    return max((k for k in range(4, len(secret) + 1) if secret[:k] in out), default=0)


@pytest.mark.parametrize("offset", [1, 5, 10, 20, 30, len(SLACK) - 1])
def test_a_slack_key_ending_past_the_limit_is_not_half_kept(offset):
    out = redact(_at_the_limit(SLACK, offset))
    assert _kept(out, SLACK) == 0, offset


@pytest.mark.parametrize("offset", [3, 10, 20, len(MODEL) - 1])
def test_a_model_key_ending_past_the_limit_is_not_half_kept(offset):
    out = redact(_at_the_limit(MODEL, offset))
    assert _kept(out, MODEL) == 0, offset


@pytest.mark.parametrize("offset", [4, 12])
def test_a_configured_value_ending_past_the_limit_is_not_half_kept(offset, monkeypatch):
    secret = "s3cr3t-" + "V4lue" * 6
    monkeypatch.setattr("freefall.redact.configured_secrets", lambda: [secret])
    out = redact(_at_the_limit(secret, offset))
    assert _kept(out, secret) == 0, offset


def test_a_long_key_ending_past_the_limit_is_not_half_kept():
    run = "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7cF0hL2n9R4tY6uI8oP0aS2dF4gH6jK8l"  # 52 random-looking characters
    out = scrub_long_tokens(_at_the_limit(run, 10))
    assert _kept(out, run) == 0


def test_the_result_is_never_longer_than_the_limit():
    out = redact("x" * MAX_SCAN + "tail")
    assert len(out) == MAX_SCAN
    assert "tail" not in out
    assert not out.endswith("[redact"), "a replacement was cut in half"


def test_an_ordinary_log_line_at_the_limit_is_untouched():
    line = "request failed after 30s: connection reset by peer, retrying in 2s " * 1200
    out = redact(line[:MAX_SCAN])
    assert out == line[:MAX_SCAN]


def test_a_key_inside_the_limit_is_scrubbed_and_the_text_around_it_is_kept():
    out = redact(f"before {SLACK} after")
    assert out == f"before {MARK} after"
