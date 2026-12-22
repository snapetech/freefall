"""The brain's first log line says which Python runs it (cli.interpreter_line)."""

from pathlib import Path

from freefall.cli import interpreter_line


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


def test_the_windows_msi_python_is_reported_as_bundled(tmp_path):
    install = tmp_path / "Program Files" / "Freefall"
    prefix = install / "brain" / "python"
    _touch(prefix / "python.exe")
    _touch(prefix.parent / "manifest.json")
    _touch(install / "bin" / "freefall-windows.exe")
    _touch(install / "freefall-brain.cmd")
    line = interpreter_line(str(prefix / "python.exe"), str(prefix), str(prefix))
    assert "bundled in the Freefall Windows install" in line
    assert "not bundled" not in line


def test_a_venv_inside_a_windows_install_is_not_misreported_as_bundled(tmp_path):
    install = tmp_path / "Program Files" / "Freefall"
    prefix = install / "brain" / "python"
    _touch(prefix / "python.exe")
    _touch(install / "bin" / "freefall-windows.exe")
    _touch(install / "freefall-brain.cmd")
    line = interpreter_line(str(prefix / "python.exe"), str(prefix), "C:/Python")
    assert f"venv {prefix}" in line


def test_a_brain_python_folder_without_the_windows_client_is_not_bundled(tmp_path):
    prefix = tmp_path / "brain" / "python"
    _touch(prefix / "python.exe")
    line = interpreter_line(str(prefix / "python.exe"), str(prefix), str(prefix))
    assert line.endswith("not bundled)")


def test_the_mac_app_brain_is_still_reported_as_bundled(tmp_path):
    prefix = tmp_path / "Freefall.app" / "Contents" / "Resources" / "brain" / "python"
    _touch(prefix / "bin" / "python3")
    _touch(prefix.parent / "manifest.json")
    line = interpreter_line(str(prefix / "bin" / "python3"), str(prefix), str(prefix))
    assert "bundled in Freefall.app" in line


def test_a_venv_is_named(tmp_path):
    line = interpreter_line("/x/.venv/bin/python", str(tmp_path / ".venv"), "/usr")
    assert f"venv {tmp_path / '.venv'}" in line
