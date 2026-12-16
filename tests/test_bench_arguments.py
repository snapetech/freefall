"""Live benchmark arguments are checked before preparing an audio fixture."""

import asyncio

import pytest

from freefall import bench_live
from freefall.cli import build_parser
from freefall.config import Config


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--runs", "0"),
        ("--runs", "-1"),
        ("--modes", " , "),
        ("--modes", "planner,typo"),
        ("--modes", "planner,planner"),
        ("--timeout", "0"),
        ("--timeout", "nan"),
        ("--pause", "-1"),
        ("--pause", "inf"),
    ],
)
def test_invalid_live_benchmark_arguments_are_rejected_early(monkeypatch, tmp_path, capsys, flag, value):
    client = tmp_path / "client"
    fixture = tmp_path / "FixtureApp.app"
    client.touch()
    fixture.mkdir()
    out_dir = tmp_path / "results"
    args = build_parser().parse_args(
        [
            "bench",
            "live",
            "--freefall",
            str(client),
            "--fixture",
            str(fixture),
            "--out-dir",
            str(out_dir),
            flag,
            value,
        ]
    )

    def unexpected_audio(*_args):
        pytest.fail("invalid arguments reached audio preparation")

    monkeypatch.setattr(bench_live, "make_wav", unexpected_audio)

    assert asyncio.run(bench_live.bench_live(args, Config())) == 2
    assert flag in capsys.readouterr().err
    assert not out_dir.exists()


def test_live_benchmark_reports_platform_requirement_on_linux(monkeypatch, capsys):
    from freefall import cli

    monkeypatch.setattr(cli.sys, "platform", "linux")
    assert cli.main(["bench", "live"]) == 2
    assert "requires the macOS app" in capsys.readouterr().err
