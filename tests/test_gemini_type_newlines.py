"""Gemini Computer Use must keep one line break for a CRLF across type commands."""

import pytest

from freefall.commands import MAX_TYPE_CHARS, Command, parse_line
from freefall.providers.gemini_computer_use import action_to_lines


@pytest.mark.parametrize("action", ["type", "type_text_at"])
@pytest.mark.parametrize("tail", ["\r\n", "\r\nnext", "\r\n\nnext", "\r", "\n", "\r\r\nnext"])
def test_line_break_at_type_boundary(action, tail):
    text = "文" * (MAX_TYPE_CHARS - 1) + tail
    args = {"text": text, "press_enter": True}
    if action == "type_text_at":
        args.update(x=500, y=250)
    lines = action_to_lines(action, args, width=1280, height=800)
    if action == "type_text_at":
        assert lines.pop(0) == "click 640 200"
    assert lines.pop() == "press return"
    parts = []
    for line in lines:
        cmd = parse_line(line)
        assert isinstance(cmd, Command) and cmd.verb == "type"
        assert 0 < len(cmd.args["text"]) <= MAX_TYPE_CHARS
        parts.append(cmd.args["text"])
    assert "".join(parts) == text.replace("\r\n", "\n").replace("\r", "\n")


def test_crlf_at_two_boundaries_keeps_the_other_chunks_in_place():
    first = "a" * (MAX_TYPE_CHARS - 1)
    second = "b" * (MAX_TYPE_CHARS - 2)
    text = first + "\r\n" + second + "\r\nend"
    lines = action_to_lines("type", {"text": text}, width=1280, height=800)
    assert lines == [f'type "{first}\\n"', f'type "{second}\\n"', 'type "end"']
