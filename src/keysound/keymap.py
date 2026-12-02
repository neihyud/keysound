"""Linux evdev key codes → the KeyboardEvent.code names Mechvibes packs use."""

from __future__ import annotations

from evdev import ecodes

_SPECIAL = {
    "KEY_ESC": "Escape", "KEY_GRAVE": "Backquote", "KEY_MINUS": "Minus", "KEY_EQUAL": "Equal",
    "KEY_BACKSPACE": "Backspace", "KEY_TAB": "Tab", "KEY_LEFTBRACE": "BracketLeft",
    "KEY_RIGHTBRACE": "BracketRight", "KEY_BACKSLASH": "Backslash", "KEY_CAPSLOCK": "CapsLock",
    "KEY_SEMICOLON": "Semicolon", "KEY_APOSTROPHE": "Quote", "KEY_ENTER": "Enter",
    "KEY_LEFTSHIFT": "ShiftLeft", "KEY_RIGHTSHIFT": "ShiftRight", "KEY_COMMA": "Comma",
    "KEY_DOT": "Period", "KEY_SLASH": "Slash", "KEY_LEFTCTRL": "ControlLeft",
    "KEY_RIGHTCTRL": "ControlRight", "KEY_LEFTMETA": "MetaLeft", "KEY_RIGHTMETA": "MetaRight",
    "KEY_LEFTALT": "AltLeft", "KEY_RIGHTALT": "AltRight", "KEY_COMPOSE": "ContextMenu",
    "KEY_SPACE": "Space", "KEY_SYSRQ": "PrintScreen", "KEY_SCROLLLOCK": "ScrollLock",
    "KEY_PAUSE": "Pause", "KEY_INSERT": "Insert", "KEY_HOME": "Home", "KEY_PAGEUP": "PageUp",
    "KEY_DELETE": "Delete", "KEY_END": "End", "KEY_PAGEDOWN": "PageDown", "KEY_UP": "ArrowUp",
    "KEY_DOWN": "ArrowDown", "KEY_LEFT": "ArrowLeft", "KEY_RIGHT": "ArrowRight",
    "KEY_NUMLOCK": "NumLock", "KEY_KPSLASH": "NumpadDivide", "KEY_KPASTERISK": "NumpadMultiply",
    "KEY_KPMINUS": "NumpadSubtract", "KEY_KPPLUS": "NumpadAdd", "KEY_KPENTER": "NumpadEnter",
    "KEY_KPDOT": "NumpadDecimal", "KEY_102ND": "IntlBackslash",
}


def _build() -> dict[int, str]:
    out: dict[int, str] = {}
    for name, code in _SPECIAL.items():
        out[ecodes.ecodes[name]] = code
    for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        out[ecodes.ecodes[f"KEY_{c}"]] = f"Key{c}"
    for d in range(10):
        out[ecodes.ecodes[f"KEY_{d}"]] = f"Digit{d}"
        out[ecodes.ecodes[f"KEY_KP{d}"]] = f"Numpad{d}"
    for f in range(1, 13):
        out[ecodes.ecodes[f"KEY_F{f}"]] = f"F{f}"
    return out


EVDEV_TO_CODE = _build()


def code_for(evdev_code: int) -> str:
    """Unknown keys still click: the pack falls back to its KeyA sound."""
    return EVDEV_TO_CODE.get(evdev_code, "KeyA")
