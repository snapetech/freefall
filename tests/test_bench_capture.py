"""Offline checks for the capture timing report."""

from types import SimpleNamespace

import pytest

from freefall import cli
from freefall.capture import backends, displays, gate


def test_capture_bench_reports_the_median_of_even_samples(monkeypatch, capsys):
    timestamps = iter([0.00, 0.01, 0.02, 1.00, 1.03, 1.06])
    sizes = iter([1024, 5120])
    frame = SimpleNamespace(width=16, height=9)
    backend = SimpleNamespace(name="synthetic", grab=lambda *_args: frame)
    monkeypatch.setattr(cli.time, "perf_counter", lambda: next(timestamps))
    monkeypatch.setattr(displays, "pick_display", lambda _choice: object())
    monkeypatch.setattr(backends, "make_backend", lambda *_args: backend)
    monkeypatch.setattr(gate, "encode_jpeg", lambda *_args: bytes(next(sizes)))

    assert cli.main(["bench", "capture", "-n", "2"]) == 0
    out = capsys.readouterr().out
    assert "grab median 20.0 ms" in out
    assert "median 20.0 ms, 3 KB" in out


@pytest.mark.parametrize("count", ["0", "-1"])
def test_capture_bench_rejects_empty_samples_before_accessing_a_display(monkeypatch, capsys, count):
    def unexpected_display(_choice):
        pytest.fail("invalid sample count tried to select a real display")

    monkeypatch.setattr(displays, "pick_display", unexpected_display)

    assert cli.main(["bench", "capture", "-n", count]) == 2
    assert "-n must be at least 1" in capsys.readouterr().err
