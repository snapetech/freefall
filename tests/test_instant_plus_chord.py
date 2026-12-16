"""Instant's press path routed every chord through a '+'->' ' replace and re-joined
with "+".join(words), which silently dropped a requested literal plus: the shared
parse_combo owns the trailing-"++" syntax, so "press cmd++" must yield cmd+"."""

from freefall.instant import match


def test_press_cmd_plus_plus_types_the_literal_plus():
    intent = match("press cmd++", app="Safari", platform="macos")
    assert intent is not None and intent.keys == ("cmd", "+")


def test_space_separated_chords_still_parse():
    intent = match("press cmd shift t", app="Safari", platform="macos")
    assert intent is not None and intent.keys == ("cmd", "shift", "t")


def test_plus_separated_chords_still_parse():
    intent = match("press cmd+t", app="Safari", platform="macos")
    assert intent is not None and intent.keys == ("cmd", "t")
