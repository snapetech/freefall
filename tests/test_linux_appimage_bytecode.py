"""The AppImage ships the brain's byte-code. Its files are read-only, so a brain
without it would be compiled again at every start. The build script's own
command runs here on a small stand-in for the bundled Python."""

import importlib.util
import marshal
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/build-appimage.sh"


@pytest.mark.skipif(sys.platform == "win32", reason="build-appimage.sh is a Linux build script")
def test_the_brain_in_the_image_is_compiled_without_build_paths(tmp_path):
    step = SCRIPT.read_text(encoding="utf-8").split('echo "4/6', 1)[1].split('echo "5/6', 1)[0]
    command = step[step.index("# No microphone package") :]  # what follows the pip install
    python = tmp_path / "python/bin/python3"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    module = tmp_path / "python/lib/python3.12/site-packages/freefall/__init__.py"
    module.parent.mkdir(parents=True)
    module.write_text("def start():\n    return 1\n")
    old = module.parent / "__pycache__"
    old.mkdir()
    (old / "stale.pyc").write_bytes(b"stale")

    bash = shutil.which("bash")
    subprocess.run(
        [bash, "-euo", "pipefail", "-c", command], env={"APPDIR": str(tmp_path), "PATH": "/usr/bin:/bin"}, check=True
    )

    cached = Path(importlib.util.cache_from_source(str(module)))
    assert [p.name for p in cached.parent.iterdir()] == [cached.name]
    data = cached.read_bytes()
    assert data[:4] == importlib.util.MAGIC_NUMBER
    assert int.from_bytes(data[4:8], "little") == 0b01  # by hash, not checked: file times do not matter
    assert str(tmp_path).encode() not in data
    assert marshal.loads(data[16:]).co_filename == "/lib/python3.12/site-packages/freefall/__init__.py"
