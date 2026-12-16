"""Live should prefer the visible name over a tied prefix, phrase or identifier."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.live import Resolver, match_ax, resolve


def control(title, y=10, **fields):
    return dict(role="AXButton", x=20, y=y, w=80, h=20, title=title, **fields)


@pytest.mark.parametrize(
    "target,other,name",
    [
        ("Print", "Printer", "Print"),
        ("the SAVE button", "Save As", "Save"),
        ("C++", "C#", "C++"),
        ("保存 button", "保存文件", "保存"),
    ],
)
def test_complete_label_beats_a_higher_fuzzy_match(target, other, name):
    above = control(other)
    exact = control(name, 40)
    for rows in ([above, exact], [exact, above]):
        assert match_ax(target, rows)[0] is exact


def test_identifier_and_value_do_not_outrank_a_visible_name():
    above = control("Schedule", id="send", value="Send")
    exact = control("", 40, label="Send")
    assert match_ax("Send button", [above, exact]) == (exact, 1.0)


def test_match_still_respects_role_bounds_threshold_and_order():
    wrong_role = control("Search")
    empty = dict(control("Search"), role="AXTextField", w=0)
    fuzzy = dict(control("Search history"), role="AXTextField")
    exact = dict(control("", 40, placeholder="Search"), role="AXTextField")
    peer = dict(exact, x=5)
    lower = dict(exact, y=80)
    rows = [wrong_role, empty, fuzzy, lower, exact, peer]
    assert match_ax("Search field", rows)[0] is exact
    assert match_ax("Search field", rows, threshold=1.1) is None
    assert match_ax("Search field", rows[:3])[0] is fuzzy
    assert match_ax("first Search field", rows)[0] is fuzzy


def test_full_name_does_not_promote_a_weaker_static_caption():
    caption = dict(control("Print"), role="AXStaticText")
    button = control("Print document", 40)
    assert match_ax("Print", [caption, button]) == (button, 1.0)


def test_full_name_skips_tokenizing_unrelated_labels(monkeypatch):
    rows = [control(f"Document {i}", i) for i in range(100)]
    exact = control("Print", 110)
    labels = Mock(wraps=resolve.candidate_text)
    monkeypatch.setattr(resolve, "candidate_text", labels)
    assert match_ax("Print button", [*rows, exact])[0] is exact
    assert labels.call_count <= 1


def test_each_find_reads_the_current_labels_and_positions():
    async def run():
        above = control("Save As")
        exact = control("Save", 40)
        query = AsyncMock(side_effect=[[above, exact], [above, dict(exact, y=70)], []])
        resolver = Resolver(query, None, lambda: None)
        for y in (50, 80):
            found = await resolver.find("Save button", wait_s=0)
            assert found and found.y == y and found.via == "ax"
        assert await resolver.find("Save button", wait_s=0) is None
        assert query.await_count == 3

    asyncio.run(run())
