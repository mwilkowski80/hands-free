# handsfree/evdev_input.py
"""
Kernel-level (evdev / uinput) keyboard backend for Linux.

Needed on Wayland sessions (e.g. Ubuntu 26.04, which ships GNOME as
Wayland-only): the compositor does not let X11 clients (pynput, xdotool)
see global key presses or inject keystrokes into native Wayland windows.

- Listening reads /dev/input/event* directly (requires read access to
  keyboard devices, see contrib/70-handsfree-input.rules).
- Typing goes through a virtual keyboard created via /dev/uinput.
"""
import errno
import logging
import os
import selectors
import threading
import time

import evdev
from evdev import ecodes as ec

logger = logging.getLogger(__name__)

HF_VIRTUAL_KEYBOARD_NAME = "handsfree-virtual-keyboard"
HF_RESCAN_INTERVAL_S = 3.0

# Key names accepted in DOUBLE_PRESS_KEY / KEYBOARD_SHORTCUT, mapped to the
# set of evdev codes that satisfy them (e.g. "ctrl" = either Ctrl key).
KEY_NAME_TO_CODES = {
    "alt": {ec.KEY_LEFTALT, ec.KEY_RIGHTALT},
    "alt_l": {ec.KEY_LEFTALT},
    "alt_r": {ec.KEY_RIGHTALT},
    "alt_gr": {ec.KEY_RIGHTALT},
    "ctrl": {ec.KEY_LEFTCTRL, ec.KEY_RIGHTCTRL},
    "ctrl_l": {ec.KEY_LEFTCTRL},
    "ctrl_r": {ec.KEY_RIGHTCTRL},
    "shift": {ec.KEY_LEFTSHIFT, ec.KEY_RIGHTSHIFT},
    "shift_l": {ec.KEY_LEFTSHIFT},
    "shift_r": {ec.KEY_RIGHTSHIFT},
    "cmd": {ec.KEY_LEFTMETA, ec.KEY_RIGHTMETA},
    "windows": {ec.KEY_LEFTMETA, ec.KEY_RIGHTMETA},
    "win": {ec.KEY_LEFTMETA, ec.KEY_RIGHTMETA},
    "super": {ec.KEY_LEFTMETA, ec.KEY_RIGHTMETA},
    "esc": {ec.KEY_ESC},
    "tab": {ec.KEY_TAB},
    "space": {ec.KEY_SPACE},
    "enter": {ec.KEY_ENTER, ec.KEY_KPENTER},
    "home": {ec.KEY_HOME},
    "end": {ec.KEY_END},
    "page_up": {ec.KEY_PAGEUP},
    "page_down": {ec.KEY_PAGEDOWN},
    "pause": {ec.KEY_PAUSE},
    "scroll_lock": {ec.KEY_SCROLLLOCK},
    "caps_lock": {ec.KEY_CAPSLOCK},
}
for _i in range(1, 13):
    KEY_NAME_TO_CODES[f"f{_i}"] = {getattr(ec, f"KEY_F{_i}")}
for _c in "abcdefghijklmnopqrstuvwxyz":
    KEY_NAME_TO_CODES[_c] = {getattr(ec, f"KEY_{_c.upper()}")}
for _d in "0123456789":
    KEY_NAME_TO_CODES[_d] = {getattr(ec, f"KEY_{_d}")}


def parse_key_name(name):
    """Return the frozenset of evdev codes for a single key name."""
    key = name.strip().lower()
    if key not in KEY_NAME_TO_CODES:
        raise ValueError(f"Unknown key name: {name!r}")
    return frozenset(KEY_NAME_TO_CODES[key])


def parse_combo(shortcut):
    """Parse 'ctrl+alt+f5' into a tuple of code groups (one group per key)."""
    return tuple(parse_key_name(part) for part in shortcut.split("+"))


class DoubleTapDetector:
    """
    Pure state machine: feed (code, value) key events, get True on a
    double tap of `codes` within `window_s`. Pressing any other key in
    between cancels the pending first tap (so Ctrl+C, Ctrl+V does not count).
    """

    def __init__(self, codes, window_s):
        self.codes = codes
        self.window = window_s
        self._last_press_time = None
        self._is_held = False

    def feed(self, code, value, now):
        if value == 2:  # autorepeat
            return False
        if code not in self.codes:
            if value == 1:
                self._last_press_time = None
            return False
        if value == 0:
            self._is_held = False
            return False
        if self._is_held:
            return False
        self._is_held = True
        if self._last_press_time is not None and (now - self._last_press_time) <= self.window:
            self._last_press_time = None
            return True
        self._last_press_time = now
        return False


class ComboDetector:
    """Pure state machine: True once when all key groups of the combo are held."""

    def __init__(self, groups):
        self.groups = groups
        self._pressed = set()
        self._fired = False

    def feed(self, code, value, now):
        if value == 0:
            self._pressed.discard(code)
            self._fired = False
            return False
        if value == 2:
            return False
        self._pressed.add(code)
        if self._fired:
            return False
        if all(self._pressed & group for group in self.groups):
            self._fired = True
            return True
        return False


def _is_keyboard(device):
    if device.name == HF_VIRTUAL_KEYBOARD_NAME:
        return False
    keys = device.capabilities().get(ec.EV_KEY, [])
    # Real keyboards have at least some modifiers or letters.
    return ec.KEY_LEFTCTRL in keys or ec.KEY_RIGHTCTRL in keys or ec.KEY_A in keys


def check_keyboard_access():
    """Fail fast with a clear message if no keyboard device is readable."""
    nodes = [os.path.join("/dev/input", n) for n in os.listdir("/dev/input") if n.startswith("event")]
    readable = [n for n in nodes if os.access(n, os.R_OK)]
    if not readable:
        raise PermissionError(
            "No /dev/input/event* device is readable by this user, so global "
            "hotkeys cannot be detected on Wayland. Install the udev rule: "
            "sudo cp contrib/70-handsfree-input.rules /etc/udev/rules.d/ && "
            "sudo udevadm control --reload && sudo udevadm trigger "
            "(or add yourself to the 'input' group and log in again)."
        )
    keyboards = []
    for path in readable:
        dev = evdev.InputDevice(path)
        if _is_keyboard(dev):
            keyboards.append(f"{dev.path} ({dev.name})")
        dev.close()
    if not keyboards:
        raise RuntimeError("Readable input devices found, but none of them is a keyboard.")
    logger.info("Keyboards visible to evdev backend: %s", ", ".join(keyboards))


class EvdevKeyListener:
    """
    Reads key events from all keyboards and passes them to `detector`;
    calls `on_activate` whenever the detector fires. Rescans devices
    periodically so reconnecting Bluetooth keyboards keep working.
    """

    def __init__(self, detector, on_activate, description):
        self.detector = detector
        self.on_activate = on_activate
        self.description = description
        self._selector = selectors.DefaultSelector()
        self._devices = {}  # path -> InputDevice
        self._stop = threading.Event()

    def _rescan(self):
        for path in evdev.list_devices():
            if path in self._devices:
                continue
            try:
                dev = evdev.InputDevice(path)
            except OSError as e:
                logger.debug("Cannot open %s: %s: %s", path, type(e).__name__, e)
                continue
            if not _is_keyboard(dev):
                dev.close()
                continue
            self._devices[path] = dev
            self._selector.register(dev, selectors.EVENT_READ)
            logger.info("Listening on keyboard %s (%s).", path, dev.name)

    def _drop(self, dev):
        logger.info("Keyboard %s (%s) disconnected.", dev.path, dev.name)
        self._selector.unregister(dev)
        self._devices.pop(dev.path, None)
        dev.close()

    def start(self):
        logger.debug("Starting evdev listener: %s.", self.description)
        self._rescan()
        last_scan = time.monotonic()
        while not self._stop.is_set():
            if time.monotonic() - last_scan >= HF_RESCAN_INTERVAL_S:
                self._rescan()
                last_scan = time.monotonic()
            for sel_key, _ in self._selector.select(timeout=0.5):
                dev = sel_key.fileobj
                try:
                    events = list(dev.read())
                except OSError as e:
                    if e.errno in (errno.ENODEV, errno.EIO):
                        self._drop(dev)
                        continue
                    raise
                for event in events:
                    if event.type != ec.EV_KEY:
                        continue
                    if self.detector.feed(event.code, event.value, time.monotonic()):
                        logger.debug("Trigger detected: %s.", self.description)
                        self.on_activate()

    def stop(self):
        logger.debug("Stopping evdev listener.")
        self._stop.set()


# --- Typing via uinput -----------------------------------------------------

_US_PLAIN = {
    **{c: getattr(ec, f"KEY_{c.upper()}") for c in "abcdefghijklmnopqrstuvwxyz"},
    **{d: getattr(ec, f"KEY_{d}") for d in "0123456789"},
    " ": ec.KEY_SPACE, "\n": ec.KEY_ENTER, "\t": ec.KEY_TAB,
    "-": ec.KEY_MINUS, "=": ec.KEY_EQUAL, "[": ec.KEY_LEFTBRACE,
    "]": ec.KEY_RIGHTBRACE, "\\": ec.KEY_BACKSLASH, ";": ec.KEY_SEMICOLON,
    "'": ec.KEY_APOSTROPHE, "`": ec.KEY_GRAVE, ",": ec.KEY_COMMA,
    ".": ec.KEY_DOT, "/": ec.KEY_SLASH,
}
_US_SHIFTED = {
    **{c.upper(): getattr(ec, f"KEY_{c.upper()}") for c in "abcdefghijklmnopqrstuvwxyz"},
    "!": ec.KEY_1, "@": ec.KEY_2, "#": ec.KEY_3, "$": ec.KEY_4, "%": ec.KEY_5,
    "^": ec.KEY_6, "&": ec.KEY_7, "*": ec.KEY_8, "(": ec.KEY_9, ")": ec.KEY_0,
    "_": ec.KEY_MINUS, "+": ec.KEY_EQUAL, "{": ec.KEY_LEFTBRACE,
    "}": ec.KEY_RIGHTBRACE, "|": ec.KEY_BACKSLASH, ":": ec.KEY_SEMICOLON,
    '"': ec.KEY_APOSTROPHE, "~": ec.KEY_GRAVE, "<": ec.KEY_COMMA,
    ">": ec.KEY_DOT, "?": ec.KEY_SLASH,
}
# Polish (programmer's) layout: diacritics are AltGr + base letter.
_PL_ALTGR = {
    "ą": ec.KEY_A, "ć": ec.KEY_C, "ę": ec.KEY_E, "ł": ec.KEY_L, "ń": ec.KEY_N,
    "ó": ec.KEY_O, "ś": ec.KEY_S, "ź": ec.KEY_X, "ż": ec.KEY_Z,
}


def char_to_keystroke(char):
    """
    Map a character to (modifiers, keycode) for the 'pl' / 'us' XKB layout,
    or None if it has no direct key (caller uses the Unicode fallback).
    """
    if char in _US_PLAIN:
        return ((), _US_PLAIN[char])
    if char in _US_SHIFTED:
        return ((ec.KEY_LEFTSHIFT,), _US_SHIFTED[char])
    if char in _PL_ALTGR:
        return ((ec.KEY_RIGHTALT,), _PL_ALTGR[char])
    if char.lower() in _PL_ALTGR:
        return ((ec.KEY_RIGHTALT, ec.KEY_LEFTSHIFT), _PL_ALTGR[char.lower()])
    return None


_HEX_KEYS = {
    **{d: getattr(ec, f"KEY_{d}") for d in "0123456789"},
    **{c: getattr(ec, f"KEY_{c.upper()}") for c in "abcdef"},
}


class UinputTyper:
    """Types text through a virtual uinput keyboard (works on Wayland)."""

    def __init__(self, key_delay_s=0.004):
        self.key_delay = key_delay_s
        keys = set(_US_PLAIN.values()) | set(_US_SHIFTED.values()) | set(_PL_ALTGR.values())
        keys |= {ec.KEY_LEFTSHIFT, ec.KEY_RIGHTALT, ec.KEY_LEFTCTRL, ec.KEY_U}
        try:
            self._ui = evdev.UInput({ec.EV_KEY: sorted(keys)}, name=HF_VIRTUAL_KEYBOARD_NAME)
        except OSError as e:
            raise PermissionError(
                f"Cannot open /dev/uinput ({type(e).__name__}: {e}); typing on Wayland "
                "needs write access to it. Install contrib/70-handsfree-input.rules."
            ) from e
        # Give the compositor time to pick up the new device.
        time.sleep(0.3)

    def _tap(self, modifiers, code):
        for mod in modifiers:
            self._ui.write(ec.EV_KEY, mod, 1)
        self._ui.write(ec.EV_KEY, code, 1)
        self._ui.syn()
        time.sleep(self.key_delay)
        self._ui.write(ec.EV_KEY, code, 0)
        for mod in reversed(modifiers):
            self._ui.write(ec.EV_KEY, mod, 0)
        self._ui.syn()
        time.sleep(self.key_delay)

    def _type_unicode(self, char):
        # GTK / IBus Unicode entry: Ctrl+Shift+U, hex code point, Space.
        self._tap((ec.KEY_LEFTCTRL, ec.KEY_LEFTSHIFT), ec.KEY_U)
        for digit in f"{ord(char):x}":
            self._tap((), _HEX_KEYS[digit])
        self._tap((), ec.KEY_SPACE)

    def type(self, text):
        logger.debug("Typing via uinput (length=%d).", len(text))
        for char in text:
            stroke = char_to_keystroke(char)
            if stroke is None:
                logger.debug("No direct key for %r, using Unicode input.", char)
                self._type_unicode(char)
            else:
                self._tap(*stroke)

    def close(self):
        self._ui.close()
