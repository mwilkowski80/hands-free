# handsfree/utils.py
import logging
import os
import playsound
import threading
import platform
import subprocess

logger = logging.getLogger(__name__)

IS_LINUX = (platform.system().lower() == "linux")

def play_sound(sound_path):
    def worker():
        try:
            playsound.playsound(sound_path, block=True)
        except Exception as e:
            logger.warning(f"Unable to play sound {sound_path}: {e}")

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return t

def resolve_input_backend(configured):
    """
    Return "evdev" or "x11". "auto" picks evdev on Linux Wayland sessions,
    where X11-based global hotkeys (pynput) and xdotool no longer work.
    """
    choice = configured.strip().lower()
    if choice in ("evdev", "x11"):
        return choice
    if choice != "auto":
        raise ValueError(f"HF_INPUT_BACKEND must be auto, evdev or x11, got {configured!r}")
    if IS_LINUX and os.getenv("XDG_SESSION_TYPE", "").lower() == "wayland":
        return "evdev"
    return "x11"


class X11Typer:
    """Types text with xdotool (Linux/X11) or pyautogui (other platforms)."""

    def type(self, text):
        if IS_LINUX:
            try:
                logger.debug(f"Using xdotool to type text (length={len(text)}).")
                subprocess.run(["xdotool", "type", "--clearmodifiers", text], check=True)
                return
            except FileNotFoundError:
                logger.warning("xdotool not found! Falling back to pyautogui.")
            except subprocess.CalledProcessError as e:
                logger.warning(f"xdotool error: {e}")
                return
        import pyautogui
        logger.debug(f"Using pyautogui to type text (length={len(text)}).")
        pyautogui.typewrite(text)

    def close(self):
        pass


def create_typer(backend):
    if backend == "evdev":
        from .evdev_input import UinputTyper
        return UinputTyper()
    return X11Typer()


def type_text(typer, text):
    text = text or ""
    if not text.strip():
        return
    typer.type(text)
