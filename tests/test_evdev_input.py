import pytest
from evdev import ecodes as ec

from handsfree.evdev_input import (
    ComboDetector,
    DoubleTapDetector,
    char_to_keystroke,
    parse_combo,
    parse_key_name,
)
from handsfree.utils import resolve_input_backend


def test_double_tap_fires_within_window():
    d = DoubleTapDetector(parse_key_name("ctrl_r"), 0.8)
    assert not d.feed(ec.KEY_RIGHTCTRL, 1, 0.0)
    assert not d.feed(ec.KEY_RIGHTCTRL, 0, 0.1)
    assert d.feed(ec.KEY_RIGHTCTRL, 1, 0.3)


def test_double_tap_outside_window_does_not_fire():
    d = DoubleTapDetector(parse_key_name("ctrl_r"), 0.8)
    d.feed(ec.KEY_RIGHTCTRL, 1, 0.0)
    d.feed(ec.KEY_RIGHTCTRL, 0, 0.1)
    assert not d.feed(ec.KEY_RIGHTCTRL, 1, 1.0)


def test_double_tap_ignores_autorepeat_and_held_key():
    d = DoubleTapDetector(parse_key_name("ctrl_r"), 0.8)
    d.feed(ec.KEY_RIGHTCTRL, 1, 0.0)
    assert not d.feed(ec.KEY_RIGHTCTRL, 2, 0.2)
    assert not d.feed(ec.KEY_RIGHTCTRL, 1, 0.3)  # still held, no release seen


def test_double_tap_cancelled_by_other_key():
    d = DoubleTapDetector(parse_key_name("ctrl_r"), 0.8)
    d.feed(ec.KEY_RIGHTCTRL, 1, 0.0)
    d.feed(ec.KEY_C, 1, 0.05)
    d.feed(ec.KEY_C, 0, 0.1)
    d.feed(ec.KEY_RIGHTCTRL, 0, 0.15)
    assert not d.feed(ec.KEY_RIGHTCTRL, 1, 0.3)


def test_combo_fires_once_until_release():
    c = ComboDetector(parse_combo("alt+f3"))
    assert not c.feed(ec.KEY_LEFTALT, 1, 0)
    assert c.feed(ec.KEY_F3, 1, 0)
    assert not c.feed(ec.KEY_F3, 2, 0)
    c.feed(ec.KEY_F3, 0, 0)
    assert c.feed(ec.KEY_F3, 1, 0)


def test_unknown_key_name_raises():
    with pytest.raises(ValueError):
        parse_key_name("nope")


@pytest.mark.parametrize(
    "char,expected",
    [
        ("a", ((), ec.KEY_A)),
        ("A", ((ec.KEY_LEFTSHIFT,), ec.KEY_A)),
        ("?", ((ec.KEY_LEFTSHIFT,), ec.KEY_SLASH)),
        ("ż", ((ec.KEY_RIGHTALT,), ec.KEY_Z)),
        ("Ź", ((ec.KEY_RIGHTALT, ec.KEY_LEFTSHIFT), ec.KEY_X)),
        ("€", None),
    ],
)
def test_char_to_keystroke(char, expected):
    assert char_to_keystroke(char) == expected


def test_resolve_input_backend(monkeypatch):
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    assert resolve_input_backend("auto") == "evdev"
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert resolve_input_backend("auto") == "x11"
    assert resolve_input_backend("evdev") == "evdev"
    with pytest.raises(ValueError):
        resolve_input_backend("bogus")
