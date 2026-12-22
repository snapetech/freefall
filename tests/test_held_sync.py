from freefall.act.events import HeldState, OSEvent, release_all, sync_held
from freefall.act.keys import KEY_CODES


def test_release_all_survives_unknown_held_names():
    # A client report used to land raw names ("mouse_left") in held.keys and
    # release_all crashed on KEY_CODES["mouse_left"] (#2582): let the name go
    # with a key-less event instead.
    held = HeldState(keys=["mouse_left", "shift"])
    evs = release_all(held)
    assert held.keys == []
    assert [(e.kind, e.key) for e in evs] == [
        ("key_up", "shift"),
        ("key_up", "mouse_left"),
    ]
    assert evs[0].keycode == KEY_CODES["shift"]
    assert evs[1].keycode is None


def test_sync_held_routes_mouse_buttons_and_keys():
    held = sync_held(HeldState(keys=["a"], button="left"), ["ctrl", "s", "mouse_right"])
    # Bare aliases arrive at their canonical name ("ctrl" -> "control"), so
    # release_all can always resolve a keycode.
    assert held.keys == ["control", "s"]
    assert held.button == "right"


def test_sync_held_empty_report_clears_state():
    held = sync_held(HeldState(keys=["shift"], button="left"), [])
    assert held.keys == []
    assert held.button is None


def test_sync_held_mouse_button_name():
    held = sync_held(HeldState(), ["mouse_left"])
    assert held.button == "left"
    assert held.keys == []


def test_sync_held_normalizes_aliases_and_drops_unknown_names():
    # A client report can hold bare aliases ("ctrl") or names that are not keys
    # at all ("hyper"): store the canonical name, and skip what no backend
    # could release (review follow-up on #2600).
    held = sync_held(HeldState(), ["ctrl", "s", "hyper"])
    assert held.keys == ["control", "s"]
    assert [(e.kind, e.key, e.keycode) for e in release_all(held)] == [
        ("key_up", "s", KEY_CODES["s"]),
        ("key_up", "control", KEY_CODES["control"]),
    ]


def test_describe_key_up_without_keycode_says_none():
    # A key-less key_up used to raise TypeError in describe() (None formatted
    # as hex) when Brain.run printed a silent plan's events.
    assert OSEvent("key_up", key="mouse_left").describe() == "key_up(mouse_left=none)"
