"""Gemini typing flags must be JSON booleans before any input is emitted."""

from __future__ import annotations

import pytest

from freefall.commands import Command, parse_line
from freefall.providers.gemini_computer_use import action_to_lines


@pytest.mark.parametrize("action", ["type", "type_text_at"])
@pytest.mark.parametrize("flag", ["clear_before_typing", "press_enter"])
@pytest.mark.parametrize("value", ["false", 1, None])
def test_invalid_typing_flag_rejects_entire_action(action, flag, value):
    args = {"x": 250, "y": 500, "text": "draft", flag: value}
    lines = action_to_lines(action, args, width=1280, height=800)

    assert len(lines) == 1
    command = parse_line(lines[0], width=1280, height=800)
    assert isinstance(command, Command)
    assert command.verb == "say"
    assert flag in command.args["text"]


def test_false_typing_flags_leave_draft_unsubmitted():
    args = {"x": 250, "y": 500, "text": "draft", "clear_before_typing": False, "press_enter": False}
    assert action_to_lines("type_text_at", args, width=1280, height=800) == ["click 320 400", 'type "draft"']
