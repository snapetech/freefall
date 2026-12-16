"""Windows low-level input hooks: parsing logic + hook install/stop smoke test.

No user input is synthesized; the hook is installed and immediately removed.
"""

from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")


def test_keyboard_event_filtering():
    from freefall._win32 import OUR_TAG
    from freefall.act.interrupt_win import WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, KBDLLHOOKSTRUCT, key_event

    info = KBDLLHOOKSTRUCT(0x1B, 1, 0, 0, 0)
    assert key_event(WM_KEYDOWN, info) == ("key_down", 0x1B, False)
    assert key_event(WM_SYSKEYDOWN, info) == ("key_down", 0x1B, False)
    assert key_event(WM_KEYUP, info) is None
    info.dwExtraInfo = OUR_TAG
    assert key_event(WM_KEYDOWN, info) == ("key_down", 0x1B, True)


def test_mouse_event_filtering():
    from ctypes import wintypes

    from freefall._win32 import OUR_TAG
    from freefall.act import interrupt_win as I

    info = I.MSLLHOOKSTRUCT(wintypes.POINT(10, 20), 0, 0, 0, 0)
    assert I.mouse_event(I.WM_MOUSEMOVE, info) == ("mouse_move", False)
    assert I.mouse_event(I.WM_LBUTTONDOWN, info) == ("mouse_down", False)
    assert I.mouse_event(I.WM_RBUTTONDOWN, info) == ("mouse_down", False)
    assert I.mouse_event(I.WM_MBUTTONDOWN, info) == ("mouse_down", False)
    assert I.mouse_event(I.WM_XBUTTONDOWN, info) == ("mouse_down", False)
    assert I.mouse_event(I.WM_MOUSEWHEEL, info) == ("scroll", False)
    assert I.mouse_event(I.WM_MOUSEHWHEEL, info) == ("scroll", False)
    assert I.mouse_event(0x0202, info) is None  # button up: not part of the tap
    info.dwExtraInfo = OUR_TAG
    assert I.mouse_event(I.WM_MOUSEMOVE, info) == ("mouse_move", True)


def test_esc_keycode_is_windows_vk_escape():
    from freefall.act.interrupt import ESC_KEYCODE, UserInputMonitor
    from freefall.safety.killswitch import KillSwitch

    assert ESC_KEYCODE == 0x1B
    ks = KillSwitch()
    mon = UserInputMonitor(ks)
    mon.handle("key_down", ESC_KEYCODE, tagged=False, now=0.0)
    assert not ks.stopped
    mon.handle("key_down", ESC_KEYCODE, tagged=False, now=0.5)
    assert ks.stopped


@pytest.mark.parametrize("requested", [False, True], ids=["unexpected-quit", "normal-stop"])
def test_hook_message_loop_exit(monkeypatch, requested):
    from freefall.act import interrupt_win as win
    from freefall.act.interrupt import UserInputMonitor
    from freefall.safety.killswitch import KillSwitch

    quit_message = threading.Event()
    removed = []

    def get_message(*_):
        if not quit_message.wait(5):
            raise TimeoutError("missing fake WM_QUIT")
        return 0

    def post_message(thread_id, message, *_):
        assert (thread_id, message) == (42, win.WM_QUIT)
        quit_message.set()
        return True

    user32 = SimpleNamespace(
        PeekMessageW=lambda *_: 0,
        SetWindowsHookExW=lambda kind, *_: kind,
        UnhookWindowsHookEx=removed.append,
        GetMessageW=get_message,
        PostThreadMessageW=post_message,
    )
    kernel32 = SimpleNamespace(GetModuleHandleW=lambda _: 1, GetCurrentThreadId=lambda: 42)
    monkeypatch.setattr(win, "_api", lambda: (user32, kernel32))

    ks = KillSwitch()
    mon = UserInputMonitor(ks).start()
    try:
        assert mon.error is None
        if requested:
            mon.stop()
        else:
            quit_message.set()
        mon._thread.join(timeout=2)
        assert not mon._thread.is_alive()
        assert sorted(removed) == [win.WH_KEYBOARD_LL, win.WH_MOUSE_LL]
        if requested:
            assert mon.error is None
            assert not ks.stopped
        else:
            assert ks.stopped
            assert ks.reason == mon.error
            assert "stopped unexpectedly" in mon.error
    finally:
        quit_message.set()
        mon.stop()


def test_hooks_install_and_stop_cleanly():
    from freefall.act.interrupt import UserInputMonitor
    from freefall.safety.killswitch import KillSwitch

    mon = UserInputMonitor(KillSwitch()).start()
    try:
        assert mon.error is None
    finally:
        mon.stop()
    assert not mon._thread.is_alive()
