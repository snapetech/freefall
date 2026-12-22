"""The CLI takes whole flag names only (public #63 follow-up): before,
argparse read `--yes` as --yes-live and `--no-c` as --no-confirm, so a short
typed command could turn a new agent's checks off."""

import pytest

from freefall.cli import build_parser


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--text", "x", "--li"],
        ["run", "--text", "x", "--live", "--yes"],
        ["run", "--text", "x", "--no-c"],
        ["run", "--te", "x"],
        ["notes", "add", "Mail", "x", "--j"],
    ],
)
def test_a_flag_prefix_is_an_error(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(argv)
    assert exc.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


def test_whole_flags_still_parse():
    args = build_parser().parse_args(["run", "--text", "x", "--live", "--yes-live", "--no-confirm"])
    assert args.live and args.yes_live and args.text == "x"


@pytest.mark.parametrize(
    "argv, flag",
    [
        (["bench", "-n", "0"], "-n"),
        (["bench", "-n", "-2"], "-n"),
        (["bench", "--provider", "fake:demo", "--provider-n", "0"], "--provider-n"),
    ],
)
def test_capture_benchmark_rejects_empty_work_before_setup(monkeypatch, capsys, argv, flag):
    from freefall import cli

    def unexpected_config(_):
        pytest.fail("empty benchmarks must stop before configuration or capture")

    monkeypatch.setattr(cli, "_config_from_args", unexpected_config)
    assert cli.main(argv) == 2
    assert f"{flag} must be at least 1" in capsys.readouterr().err
