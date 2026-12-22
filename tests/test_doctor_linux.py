"""`freefall doctor` and `freefall serve` on a Linux brain: no macOS
permission checks or System Settings fixes; the Linux client captures and acts."""

import errno
from types import SimpleNamespace

import pytest

from freefall import cli, platforms
from freefall.cli import main


@pytest.fixture
def on_linux(monkeypatch):
    monkeypatch.setattr(platforms, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)


@pytest.fixture
def on_mac(monkeypatch):
    monkeypatch.setattr(platforms, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(cli.sys, "platform", "darwin")


def test_local_platform_names_linux(monkeypatch):
    for host, name in (("linux", "linux"), ("darwin", "macos"), ("win32", "windows")):
        monkeypatch.setattr(platforms, "sys", SimpleNamespace(platform=host))
        assert platforms.local_platform() == name
        assert platforms.resolve_platform(None) == name


def _doctor_without_macos_checks(monkeypatch):
    async def no_local(cfg):
        return []

    monkeypatch.setattr(cli, "_perm_checks_macos", lambda: pytest.fail("no macOS permission checks on Linux"))
    monkeypatch.setattr(cli, "app_selection", lambda *a, **k: pytest.fail("no Freefall.app lookup on Linux"))
    monkeypatch.setattr(cli, "_local_servers", no_local)
    monkeypatch.setattr(cli, "_port_open", lambda *a: False)
    monkeypatch.setattr(cli, "pointer_check", lambda cfg: ("off", None))
    monkeypatch.setattr(cli, "voice_check", lambda cfg: ("fake", None))
    monkeypatch.setattr(cli, "chatgpt_plan_check", lambda cfg: ("none", None))


def test_doctor_on_linux_skips_macos_permissions(on_linux, monkeypatch, capsys):
    for env in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    _doctor_without_macos_checks(monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "the Linux client captures and acts" in out and "make appimage-linux" in out
    for mac in ("Quartz", "Accessibility", "System Settings", "Freefall.app", "Permissions (granted"):
        assert mac not in out, mac
    assert "not running (start with freefall serve, or run the AppImage)" in " ".join(out.split())
    assert "No model is reachable" in out


def test_doctor_all_good_on_linux_points_to_serve_not_run(on_linux, monkeypatch, capsys):
    # `freefall run` captures with Quartz: on Linux the next step is the client.
    _doctor_without_macos_checks(monkeypatch)
    monkeypatch.setattr(cli, "doctor_fixes", lambda *a, **k: [])
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "All good. Start the brain with freefall serve and connect the Linux client" in out
    assert "freefall run" not in out


def test_doctor_all_good_on_a_mac_still_suggests_a_dry_run(on_mac, monkeypatch, capsys):
    _doctor_without_macos_checks(monkeypatch)
    monkeypatch.setattr(cli, "_perm_checks_macos", lambda: [])
    monkeypatch.setattr(cli, "app_selection", lambda *a, **k: (None, None))
    monkeypatch.setattr(cli, "doctor_fixes", lambda *a, **k: [])
    assert main(["doctor"]) == 0
    assert 'freefall run --text "open the Downloads folder"' in capsys.readouterr().out


def test_serve_busy_port_hint_uses_ss_on_linux(on_linux, monkeypatch, capsys):
    import freefall.server as server

    async def busy(*args, **kwargs):
        raise OSError(errno.EADDRINUSE, "address already in use")

    monkeypatch.setattr(server, "serve", busy)
    assert main(["serve", "--port", "8799", "--provider", "fake:demo"]) == 2
    err = capsys.readouterr().err
    assert "ss -ltnp 'sport = :8799'" in err and "lsof" not in err
