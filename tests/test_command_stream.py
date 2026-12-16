"""Chunk boundaries must not change what the planner dispatches or rejects."""

from copy import copy

import pytest

from freefall.commands import MAX_TYPE_CHARS, Command, LineParser, Rejected


def test_every_split_emits_only_the_complete_lines():
    reply = '```python\r\nHere is the plan.\n\n- click(4, 5)\r\nwait 10001\nsay "a\\n\\"b\\"\u2028c"\n```\ndone "ok"'
    expected = [
        Command("click", {"x": 4, "y": 5, "button": "left", "count": 1}, "click 4, 5", 0),
        Rejected("wait 10001", "wait must be 0-10000 ms", 1),
        Command("say", {"text": 'a\n"b"\u2028c'}, 'say "a\\n\\"b\\"\u2028c"', 2),
    ]
    for i in range(len(reply) + 1):
        parser = LineParser(80, 60)
        first = reply[:i]
        complete, _, tail = first.rpartition("\n")
        n = sum(marker in complete for marker in ("click(", "wait ", "say "))
        assert parser.feed(first) == expected[:n]
        assert parser.buffer == tail and parser.count == n
        assert parser.feed("") == []
        assert parser.feed(reply[i:]) == expected[n:]
        assert parser.prose == ["Here is the plan."] and not parser.in_fence
        assert parser.buffer == 'done "ok"'
        assert parser.flush() == [Command("done", {"text": "ok"}, 'done "ok"', 3)]
        assert parser.flush() == [] and parser.buffer == ""


def test_fragmented_type_does_not_add_the_entire_prefix_to_each_chunk():
    prefixes = []

    class Chunk(str):
        def __radd__(self, prefix):
            prefixes.append(len(prefix))
            return prefix + str(self)

    text = "x" * MAX_TYPE_CHARS
    line = f'type "{text}"'
    reply = line + "\n"
    parser = LineParser()
    out = []
    for i in range(0, len(reply), 5):
        out.extend(parser.feed(Chunk(reply[i : i + 5])))
    assert out == [Command("type", {"text": text}, line)]
    assert sum(prefixes) <= len(line)


def test_only_an_odd_run_of_backslashes_escapes_a_closing_quote():
    for quote in ('"', "'"):
        for count in range(8):
            line = "type " + quote + "a" + "\\" * count + quote
            parser = LineParser()
            for char in line:
                assert parser.feed(char) == []
            if count % 2:
                assert parser.flush() == [Rejected(line, "unterminated quoted string")]
            else:
                assert parser.flush() == [Command("type", {"text": "a" + "\\" * (count // 2)}, line)]


def test_escapes_are_decoded_once_and_unknown_pairs_stay_literal():
    line = r'type "one\\n\q \t\"two\"\nthree"'
    parser = LineParser()
    assert parser.feed(line + "\n") == [Command("type", {"text": 'one\\n\\q \t"two"\nthree'}, line)]


def test_copy_does_not_share_pending_text():
    parser = LineParser(buffer='say "a')
    other = copy(parser)
    assert other.feed("b") == []
    assert parser.buffer == 'say "a'
    assert parser.feed('"\n') == [Command("say", {"text": "a"}, 'say "a"')]
    assert other.feed('"\n') == [Command("say", {"text": "ab"}, 'say "ab"')]


def test_rejections_keep_their_full_line_reason_and_index_across_fragments():
    parser = LineParser(80, 60, buffer="wait 0\ncl", count=4)
    assert parser.feed("") == [Command("wait", {"ms": 0}, "wait 0", 4)]
    assert parser.buffer == "cl"
    over = 'type "' + "x" * (MAX_TYPE_CHARS + 1) + '"'
    assert parser.feed("ick 80 0\n" + over[:-1]) == [Rejected("click 80 0", "point 80,0 outside screenshot", 5)]
    assert parser.feed('"\npress tab\ntype "cut\\') == [
        Rejected(over, f"type text longer than {MAX_TYPE_CHARS} chars", 6),
        Command("press", {"keys": ["tab"]}, "press tab", 7),
    ]
    assert parser.feed('"') == []
    assert parser.flush() == [Rejected('type "cut\\"', "unterminated quoted string", 8)]
    parser.buffer = "say "
    assert parser.feed('"ready"\n') == [Command("say", {"text": "ready"}, 'say "ready"', 9)]


def test_failed_element_lookup_leaves_the_rest_of_the_batch_unread():
    class MissingTable:
        def get(self, n):
            raise RuntimeError("table unavailable")

    parser = LineParser(elements=MissingTable())
    with pytest.raises(RuntimeError, match="table unavailable"):
        parser.feed("press #1\nwait 0\ndone")
    assert parser.buffer == "wait 0\ndone"
    assert parser.feed("") == [Command("wait", {"ms": 0}, "wait 0")]
    assert parser.flush() == [Command("done", {"text": ""}, "done", 1)]
