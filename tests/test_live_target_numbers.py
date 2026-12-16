"""Numbered controls in Live need the requested number, even in a fuzzy name."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.live import Resolver, match_ax


def button(title, y):
    return dict(role="AXButton", title=title, x=40, y=y, w=80, h=20)


@pytest.mark.parametrize(("requested", "other"), [("12", "123"), ("123", "1234"), ("1234", "123")])
def test_number_prefix_cannot_beat_the_requested_control(requested, other):
    above = button(f"Invoice {other}", 10)
    exact = button(f"Invoice {requested}", 50)
    assert match_ax(f"Invoice {requested} button", [above, exact]) == (exact, 1.0)


def test_matching_words_cannot_compensate_for_a_missing_number():
    rows = [button("Report 13", 10), button("Report", 50)]
    assert match_ax("Report 12", rows) is None
    assert match_ax("Report 12 button", rows) is None
    assert match_ax("Report 12 of 13", rows) is None


def test_numbered_target_can_appear_on_a_later_query(monkeypatch):
    monkeypatch.setattr("freefall.live.resolve.AX_POLL_S", 0)
    other = button("Result 20", 10)
    exact = button("Result 2", 50)
    query = AsyncMock(side_effect=[[other], [other, exact]])
    resolver = Resolver(query, None, lambda: None)
    found = asyncio.run(resolver.find("Result 2"))
    assert found and (found.x, found.y) == (80, 60)
    assert query.await_count == 2


def test_text_prefixes_and_reading_order_still_work():
    a, b = button("Result 18", 10), button("Result 12", 50)
    assert match_ax("Resul 12", [a, b]) == (b, 1.0)
    assert match_ax("second result", [b, a]) == (b, 1.0)
