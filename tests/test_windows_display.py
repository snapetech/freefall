"""Windows display/capture/doctor selection. Skipped on other platforms."""

from __future__ import annotations

import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")


def test_display_number_from_device_name():
    from freefall.capture.displays_win import _display_number

    assert _display_number(r"\\.\DISPLAY1", 9) == 1
    assert _display_number(r"\\.\DISPLAY12", 9) == 12
    assert _display_number("", 4) == 4


def test_windows_displays_and_cursor_are_physical_pixels():
    import ctypes
    from unittest.mock import patch

    from freefall.capture import displays, displays_win
    from freefall.types import DisplayGeometry

    detected = displays.list_displays()
    assert detected, "expected at least one Windows display"
    assert detected[0].is_main
    assert all(d.width_pt > 0 and d.height_pt > 0 and d.scale == 1.0 for d in detected)

    # Exercise both monitors even on a runner with one display and no access
    # to the input desktop. Windows reports signed physical pixels.
    main = DisplayGeometry(3, 0, 0, 1920, 1080, 1)
    left = DisplayGeometry(7, -1280, 0, 1280, 960, 1, is_main=False)

    def get_cursor_pos(ptr):
        point = ctypes.cast(ptr, ctypes.POINTER(displays_win.wintypes.POINT)).contents
        point.x, point.y = x, y
        return True

    with (
        patch.object(displays, "list_displays", return_value=[main, left]),
        patch.object(displays_win.user32, "GetCursorPos", get_cursor_pos),
    ):
        for x, y, expected in ((350, 240, main), (-400, 90, left)):
            assert displays.cursor_position() == (x, y)
            assert displays.pick_display(0) is expected


def test_cursor_access_denied_does_not_select_a_fallback_display(monkeypatch):
    import ctypes

    from freefall.capture import displays, displays_win
    from freefall.types import DisplayGeometry

    def denied(ptr):
        ctypes.set_last_error(5)
        return False

    main = DisplayGeometry(1, 0, 0, 1280, 720, 1)
    monkeypatch.setattr(displays, "list_displays", lambda: [main])
    monkeypatch.setattr(displays_win.user32, "GetCursorPos", denied)
    previous = ctypes.get_last_error()
    try:
        with pytest.raises(OSError, match="GetCursorPos") as error:
            displays.pick_display(0)
        assert error.value.errno == 5
        assert displays.pick_display(1) is main
    finally:
        ctypes.set_last_error(previous)


def test_windows_capture_backend_selection():
    from freefall.capture import backends

    assert isinstance(backends.make_backend("auto"), backends.MSSBackend)
    assert isinstance(backends.make_backend("mss"), backends.MSSBackend)
    with pytest.raises(backends.CaptureError, match="macOS-only"):
        backends.make_backend("sck")


def test_windows_doctor_permission_rows_need_no_macos_fixes():
    from freefall.cli import _perm_checks_windows

    rows = _perm_checks_windows()
    names = [name for name, _status, _why in rows]
    assert names == ["Screen capture", "Input injection", "Microphone"]
    assert all(status not in {"MISSING", "DENIED"} for _name, status, _why in rows)
