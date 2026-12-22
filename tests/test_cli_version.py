"""Every subcommand reports the installed brain version with --version, so
launchers that always run a subcommand (freefall-brain.cmd -> serve, the
AppImage brain entry) can answer a version check without starting anything."""

import pytest

from freefall import __version__
from freefall.cli import build_parser


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--version"],
        ["doctor", "--version"],
        ["models", "--version"],
        ["replay", "--version"],
        ["bench", "--version"],
        ["serve", "--version"],
        ["speech-model", "--version"],
        ["mcp", "--version"],
        ["notes", "--version"],
        ["notes", "list", "--version"],
        ["update", "--version"],
        ["update", "check", "--version"],
    ],
)
def test_subcommands_report_the_version(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(argv)
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"freefall {__version__}"
