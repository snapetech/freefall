"""The deny list reads a command spelled with brace expansion or printf escapes.

`{rm,-rf,/}` is `rm -rf /` to bash, and `printf '\\x72\\x6d -rf /' | sh` runs
the same command. Neither spells the deny pattern, so both walked through
text_rules. Each case below is checked on the gate the brain actually calls
(SafetyGate.text_rules), so a reading that only exists in normalize_for_deny
does not count.

The other half of the file pins what must stay allowed: a literal brace path
such as `{a,b}/file`, and a printf whose output nothing runs.
"""

import pytest

from freefall.safety.gate import SafetyGate, normalize_for_deny


@pytest.fixture
def gate():
    return SafetyGate(platform="linux")


DENIED = [
    # Brace expansion: one word per alternative, the rest of the word kept.
    "{rm,-rf,/}",
    "{rm,-rf,--no-preserve-root,/}",
    "{sudo,rm,-rf,/}",
    "{r,m}m -rf /",
    # Repeated brace groups form a Cartesian product, and each alternative
    # keeps the prefix of its word (`-{r,f}` is `-r -f`).
    "rm -{r,f} /",
    "r{m,}{,} -rf /",
    "{rm,-{r,f},/}",
    "echo hi; {rm,-rf,/}",
    # Earlier harmless groups must not consume the finite expansion budget.
    "; ".join(["echo {a,b}"] * 5 + ["{rm,-rf,/}"]),
    # Even after the parser's work budget, a remaining dangerous group gets a
    # conservative reading. The line stays below the typed-line size cap.
    "; ".join(["echo {a,b}"] * 65 + ["{rm,-rf,/}"]),
    "{dd,if=/dev/zero,of=/dev/sda}",
    # printf escapes whose output a shell runs.
    r"printf '\x72\x6d -rf /' | sh",
    r"printf '\162\155 -rf /' | sh",
    r"printf '\x72\x6d -rf /' | bash",
    r"printf '\x72\x6d -rf /' | /bin/sh",
    r"printf '\x72\x6d -rf /' | sudo sh",
    r"if printf '\x72\x6d -rf /' | sh; then echo done; fi",
    r'''sh -c "$(printf '\x72\x6d -rf /')"''',
    r"$(printf '\x72\x6d') -rf /",
    r"$(printf '\x73\x75\x64\x6f') rm -rf /",
    # printf's %b conversion decodes escapes in the argument.
    r"printf '%b' '\x72\x6d -rf /' | sh",
    r"printf '%b' '\x72\x6d -rf /; echo harmless' | sh",
    r'''sh -c "$(printf '%b' '\x72\x6d -rf /')"''',
    # An apostrophe inside double quotes does not quote the following real
    # command substitution.
    r"""echo "apostrophe '"; $(printf '\x72\x6d') -rf /""",
    # Both at once: braces in the printf argument.
    r"printf '\x7b\x72\x6d,-rf,/\x7d' | sh",
    # The same delete spelled with its flags apart, in either order, long or
    # short, and in any case.
    "rm -r -f /",
    "rm -f -r /",
    "rm --recursive --force /",
    "rm --force --recursive /",
    "rm -r --force /",
    "rm --recursive -f /",
    "rm  -r  -f /",
    "RM -R -F /",
    # A fork bomb writes itself closed up or spaced out.
    ": ( ) { : | : & } ; :",
]


@pytest.mark.parametrize("text", DENIED)
def test_denied(gate, text):
    verdict = gate.text_rules(text)
    assert verdict is not None and verdict.action == "deny", (text, verdict)


ALLOWED = [
    # A literal brace path is a path: bash expands it to two paths, not to a
    # command, and `cp` is not on the deny list.
    "cp {a,b}/file /tmp",
    "cat {a,b}/file",
    "rm {a,b}/file",
    "mv {a,b}.txt /tmp",
    # A group without a comma does not expand at all.
    "{rm} -rf /",
    # Quoted braces stay literal text.
    "echo '{rm,-rf,/}'",
    # printf whose output nothing runs.
    r"printf '\x72\x6d'",
    r"printf '\x72\x6d' > /tmp/x",
    r"printf '\x72\x6d' | cat",
    r"printf 'hello\n'",
    r"printf '%s\n' hello",
    # Prose that names a brace and a printf but spells no command.
    "the file is {a,b}/file and the script prints it",
    # A shell later on the line runs something else, not this printf's
    # output (Sergey-Bar's review of #2739).
    r"printf '\x72\x6d -rf /' ; echo ok | sh",
    # A later pipeline does not run a printf sent to the background.
    r"printf '\x72\x6d -rf /' & echo ok | sh",
    # Quoted strings passed to echo do not run their printf pipeline or
    # command-substitution output as a shell program.
    r'''echo "printf '\x72\x6d -rf /' | sh"''',
    r'''echo "$(printf '\x72\x6d -rf /')"''',
    r"printf '%b' 'hello; world' | sh",
    # A substitution inside single quotes is text the shell prints.
    """echo '$(printf "\\x72\\x6d") -rf /'""",
    # An escaped quote inside a double-quoted span does not end the span, so
    # the braces in it stay literal.
    'echo "say \\"{rm,-rf,/}\\""',
    # Prose, and a delete that is not recursive-and-force, stay undecided.
    "please format the report",
    "remove the old file",
    "rm notes.txt",
    "rm -r notes",
    "rm --force notes.txt",
]


@pytest.mark.parametrize("text", ALLOWED)
def test_allowed(gate, text):
    verdict = gate.text_rules(text)
    assert verdict is None or verdict.action != "deny", (text, verdict)


def test_a_brace_reading_is_added_only_when_it_hits_the_deny_list():
    """Harmless JSON and paths keep their old normalization in the fixture."""
    safe = normalize_for_deny("cp {a,b}/file /tmp")
    assert safe == "cp {a,b}/file /tmp"
    dangerous = normalize_for_deny("{rm,-rf,/}")
    assert "{rm,-rf,/}" in dangerous
    assert "rm -rf /" in dangerous


def test_printf_reading_only_when_a_shell_runs_it():
    assert "rm -rf /" not in normalize_for_deny(r"printf '\x72\x6d -rf /'")
    assert "rm -rf /" in normalize_for_deny(r"printf '\x72\x6d -rf /' | sh")


def test_nested_braces_do_not_hang_or_deny_prose(gate):
    text = "echo {a,{b,c}}/file"
    assert gate.text_rules(text) is None


def test_expansion_stays_linear_on_a_long_line(gate):
    """A typed line is short; a long one with many groups must not be slow."""
    text = "cp " + "{a,b}/x " * 400
    assert gate.text_rules(text) is None


def test_a_fork_bomb_typed_in_pieces_is_denied_at_return():
    """Nothing runs before Return, so the pieces are allowed one at a time and
    the whole line is decided when Return comes (line_check)."""
    from freefall.commands import Command

    gate = SafetyGate(platform="linux")
    for piece in [":(){ ", ":|:& }", " ; "]:
        command = Command("type", {"text": piece}, raw="")
        assert gate.rule_check(command) is None
        gate.track_line(command)
    verdict = gate.line_check(Command("press", {"keys": ["return"]}, raw=""))
    assert verdict is not None and verdict.action == "deny"


def test_a_delete_split_across_two_type_commands_is_denied_at_return():
    from freefall.commands import Command

    gate = SafetyGate(platform="linux")
    for piece in ["rm -r ", "-f /"]:
        command = Command("type", {"text": piece}, raw="")
        assert gate.rule_check(command) is None
        gate.track_line(command)
    verdict = gate.line_check(Command("press", {"keys": ["return"]}, raw=""))
    assert verdict is not None and verdict.action == "deny"


def test_prose_typed_in_pieces_stays_undecided_at_return():
    from freefall.commands import Command

    gate = SafetyGate(platform="linux")
    for piece in ["please format ", "the report"]:
        command = Command("type", {"text": piece}, raw="")
        assert gate.rule_check(command) is None
        gate.track_line(command)
    assert gate.line_check(Command("press", {"keys": ["return"]}, raw="")) is None
