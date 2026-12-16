"""Which input backend a live run gets on each platform.

Live input is injected by the Python brain only on macOS (Quartz) and Windows
(SendInput). Everywhere else `live_backend` used to fall through to the macOS
backend and die with `ModuleNotFoundError: No module named 'Quartz'`; a Linux
client injects input in the Rust client, so a local live run must say that
plainly instead.
"""

from __future__ import annotations

import pytest

from freefall.act import backend


def test_live_input_on_linux_is_refused_with_a_clear_error(monkeypatch):
    monkeypatch.setattr(backend.sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="live input injection is not supported on linux"):
        backend.make_input_backend(live=True)


def test_live_input_on_macos_still_uses_quartz(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(backend.sys, "platform", "darwin")
    monkeypatch.setattr("freefall.act.quartz.QuartzBackend", lambda: sentinel)
    assert backend.make_input_backend(live=True) is sentinel


def test_live_input_on_windows_uses_the_windows_backend(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(backend.sys, "platform", "win32")
    monkeypatch.setattr("freefall.act.windows.WindowsBackend", lambda: sentinel)
    assert backend.make_input_backend(live=True) is sentinel


def test_dry_run_still_injects_nothing_on_linux(monkeypatch):
    monkeypatch.setattr(backend.sys, "platform", "linux")
    assert backend.make_input_backend(live=False).name == "dry-run"
