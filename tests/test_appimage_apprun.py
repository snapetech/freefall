"""The Linux AppImage entry point, run with stand-ins for the brain and client."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

APPRUN = Path(__file__).parents[1] / "clients" / "linux" / "packaging" / "AppRun"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="AppRun is a Linux shell script")


@pytest.fixture
def appdir(tmp_path):
    shutil.copy(APPRUN, tmp_path / "AppRun")
    log = tmp_path / "called"
    # The stand-in Python also answers "is the brain listening?" with yes.
    for name in ("python/bin/python3", "usr/bin/freefall-linux"):
        stub = tmp_path / name
        stub.parent.mkdir(parents=True)
        stub.write_text(f'#!/bin/sh\necho "{stub.name} $*" >> "{log}"\n')
        stub.chmod(0o755)
    return tmp_path


def run(appdir, *args):
    # No notify-send on PATH, so a test run never shows a real notification.
    bin_dir = appdir / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in ("sh", "dirname", "readlink", "basename", "cat"):
        link = bin_dir / tool
        if not link.exists():
            link.symlink_to(shutil.which(tool))
    env = dict(os.environ, PATH=str(bin_dir), APPIMAGE="/x/Freefall-linux-x86_64.AppImage")
    return subprocess.run(
        ["sh", str(appdir / "AppRun"), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_no_arguments_prints_usage_without_starting_anything(appdir):
    done = run(appdir)
    assert done.returncode == 0
    assert "has no window yet" in done.stdout
    assert "./Freefall-linux-x86_64.AppImage --text" in done.stdout
    assert not (appdir / "called").exists()


def test_client_flags_still_reach_the_client(appdir):
    done = run(appdir, "--text", "hello")
    assert done.returncode == 0, done.stderr
    assert "freefall-linux --text hello" in (appdir / "called").read_text()
