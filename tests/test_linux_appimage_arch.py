"""Check native AppImage input selection offline, stopping before compilation."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="The AppImage builder uses Bash")
BUILD = Path(__file__).resolve().parents[1] / "clients/linux/packaging/build-appimage.sh"

# Source the builder with its own $0. The first build command reports the
# selected inputs instead of running Cargo. No hardware or downloads needed.
PROBE = r"""
uname() {
  case "$1" in
    -m) echo "$TEST_ARCH" ;;
    -s) echo "$TEST_OS" ;;
  esac
}
cargo() {
  printf '%s\n' "$image" "$PYTHON" "$TOOL" "$RUNTIME"
  exit 0
}
curl() { exit 1; }
source "$0"
"""


def probe(system, arch):
    return subprocess.run(
        ["bash", "-c", PROBE, BUILD],
        env={**os.environ, "TEST_OS": system, "TEST_ARCH": arch},
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_native_appimage_inputs(arch):
    result = probe("Linux", arch)
    assert result.returncode == 0, result.stderr
    image, *inputs = result.stdout.splitlines()[-4:]
    assert Path(image).name == f"Freefall-{arch}.AppImage"
    for spec in inputs:
        filename, url, digest = spec.split("|")
        assert arch in filename and arch in url.rsplit("/", 1)[1]
        assert re.fullmatch("[0-9a-f]{64}", digest)


@pytest.mark.parametrize(("system", "arch"), [("Linux", "riscv64"), ("Darwin", "x86_64")])
def test_unsupported_host_stops_before_build(system, arch):
    result = probe(system, arch)
    assert result.returncode == 2
    assert "needs Linux" in result.stderr
