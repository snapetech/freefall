"""Never drop --exclude-app by using or falling back to MSS capture."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from freefall.capture import backends


def _fake_mss_cls():
    class StubMSS:
        name = "mss"

    return StubMSS


def test_mss_refuses_excluded_apps_on_macos(monkeypatch):
    monkeypatch.setattr(backends, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(backends, "MSSBackend", _fake_mss_cls())

    with pytest.raises(backends.CaptureError, match="exclude-app"):
        backends.make_backend("mss", ["com.1password.1password"])


def test_auto_refuses_mss_fallback_when_apps_are_excluded(monkeypatch):
    monkeypatch.setattr(backends, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(backends, "MSSBackend", _fake_mss_cls())

    def broken_sck(_exclude=None):
        raise RuntimeError("ScreenCaptureKit unavailable")

    monkeypatch.setattr(backends, "SCKBackend", broken_sck)

    with pytest.raises(backends.CaptureError, match="exclude-app") as excinfo:
        backends.make_backend("auto", ["com.1password.1password"])
    assert "ScreenCaptureKit unavailable" in str(excinfo.value)


def test_mss_still_works_without_exclusions(monkeypatch):
    monkeypatch.setattr(backends, "sys", SimpleNamespace(platform="darwin"))
    stub_mss = _fake_mss_cls()
    monkeypatch.setattr(backends, "MSSBackend", stub_mss)
    monkeypatch.setattr(backends, "SCKBackend", lambda _exclude=None: (_ for _ in ()).throw(ImportError("no sck")))

    assert isinstance(backends.make_backend("auto"), stub_mss)
    assert isinstance(backends.make_backend("auto", []), stub_mss)
    assert isinstance(backends.make_backend("mss"), stub_mss)


def test_sck_still_receives_exclusions_when_available(monkeypatch):
    seen = []

    class StubSCK:
        name = "screencapturekit"

        def __init__(self, exclude=None):
            seen.append(exclude)

    monkeypatch.setattr(backends, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(backends, "SCKBackend", StubSCK)

    backend = backends.make_backend("auto", ["com.1password.1password"])
    assert isinstance(backend, StubSCK)
    assert seen == [["com.1password.1password"]]
