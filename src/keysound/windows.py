"""Windows input backend: global low-level keyboard and mouse hooks (SetWindowsHookExW with
WH_KEYBOARD_LL / WH_MOUSE_LL) on a dedicated thread with its own message loop. The hooks only
read the scan code, the extended and key-up flags, and which mouse button changed; they never
translate keys to characters, never block input and always pass events on (CallNextHookEx).
The hook thread only queues events and wakes the main loop, so it returns within microseconds.

SCAN_TO_CODE holds set-1 scan codes as Windows reports them, 0xE0xx for extended keys, taken from
the scan code table in Microsoft's "Keyboard Input Overview" (the same values as Chromium's
dom_code_data.inc). The table and the event decoding are pure, so they are tested on Linux too."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from functools import cache

from . import config
from .core import Core

log = logging.getLogger("keysound")

LLKHF_EXTENDED, LLKHF_UP = 0x01, 0x80
WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
MOUSE_MESSAGES = {
    WM_LBUTTONDOWN: ("left", True), WM_LBUTTONUP: ("left", False),
    WM_RBUTTONDOWN: ("right", True), WM_RBUTTONUP: ("right", False),
    WM_MBUTTONDOWN: ("middle", True), WM_MBUTTONUP: ("middle", False),
}
REPEAT_GAP = 1.2
KEYBOARD_ROW = {"name": "all keyboards (low-level hook)", "path": "WH_KEYBOARD_LL"}
MOUSE_ROW = {"name": "all mice (low-level hook)", "path": "WH_MOUSE_LL"}

SCAN_TO_CODE: dict[int, str] = {
    0x01: "Escape", 0x0C: "Minus", 0x0D: "Equal", 0x0E: "Backspace", 0x0F: "Tab",
    0x1A: "BracketLeft", 0x1B: "BracketRight", 0x1C: "Enter", 0x1D: "ControlLeft",
    0x27: "Semicolon", 0x28: "Quote", 0x29: "Backquote", 0x2A: "ShiftLeft", 0x2B: "Backslash",
    0x33: "Comma", 0x34: "Period", 0x35: "Slash", 0x36: "ShiftRight", 0x37: "NumpadMultiply",
    0x38: "AltLeft", 0x39: "Space", 0x3A: "CapsLock", 0x45: "Pause", 0x46: "ScrollLock",
    0x4A: "NumpadSubtract", 0x4E: "NumpadAdd", 0x53: "NumpadDecimal", 0x56: "IntlBackslash",
    0x57: "F11", 0x58: "F12",
    0xE01C: "NumpadEnter", 0xE01D: "ControlRight", 0xE035: "NumpadDivide", 0xE037: "PrintScreen",
    0xE038: "AltRight", 0xE045: "NumLock", 0xE047: "Home", 0xE048: "ArrowUp", 0xE049: "PageUp",
    0xE04B: "ArrowLeft", 0xE04D: "ArrowRight", 0xE04F: "End", 0xE050: "ArrowDown", 0xE051: "PageDown",
    0xE052: "Insert", 0xE053: "Delete", 0xE05B: "MetaLeft", 0xE05C: "MetaRight", 0xE05D: "ContextMenu",
}
SCAN_TO_CODE.update({0x02 + i: f"Digit{(i + 1) % 10}" for i in range(10)})
SCAN_TO_CODE.update({0x3B + i: f"F{i + 1}" for i in range(10)})
SCAN_TO_CODE.update({s: f"Key{c}" for row, first in (("QWERTYUIOP", 0x10), ("ASDFGHJKL", 0x1E), ("ZXCVBNM", 0x2C))
                     for s, c in enumerate(row, first)})
SCAN_TO_CODE.update({s: f"Numpad{d}" for d, s in enumerate((0x52, 0x4F, 0x50, 0x51, 0x4B, 0x4C, 0x4D, 0x47, 0x48, 0x49))})
FAKE_SHIFTS = frozenset({0xE02A, 0xE036})


def decode_key(scan: int, flags: int) -> tuple[int, bool, str] | None:
    """(identity, down, pack key name) for one KBDLLHOOKSTRUCT, or None for synthetic noise:
    the fake Ctrl that AltGr adds (scan code with bit 9 set) and NumLock's fake Shifts.
    Unknown keys still click: the pack falls back to its KeyA sound."""
    if scan > 0xFF:
        return None
    ident = (0xE000 if flags & LLKHF_EXTENDED else 0) | scan
    if ident in FAKE_SHIFTS:
        return None
    return ident, not flags & LLKHF_UP, SCAN_TO_CODE.get(ident, "KeyA")


def decode_mouse(message: int) -> tuple[str, bool, None] | None:
    """(identity, down, None) for a left/right/middle button message; None for anything else."""
    hit = MOUSE_MESSAGES.get(message)
    return None if hit is None else ("mouse-" + hit[0], hit[1], None)


@cache
def _api() -> tuple:
    assert sys.platform == "win32"
    from ctypes import wintypes

    lresult = ctypes.c_ssize_t
    hookproc = ctypes.WINFUNCTYPE(lresult, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    msg_p = ctypes.POINTER(wintypes.MSG)
    for fn, args, res in (
        (user32.SetWindowsHookExW, (ctypes.c_int, hookproc, wintypes.HINSTANCE, wintypes.DWORD), wintypes.HHOOK),
        (user32.CallNextHookEx, (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM), lresult),
        (user32.UnhookWindowsHookEx, (wintypes.HHOOK,), wintypes.BOOL),
        (user32.GetMessageW, (msg_p, wintypes.HWND, wintypes.UINT, wintypes.UINT), wintypes.BOOL),
        (user32.PeekMessageW, (msg_p, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT), wintypes.BOOL),
        (user32.PostThreadMessageW, (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM),
         wintypes.BOOL),
        (kernel32.GetModuleHandleW, (wintypes.LPCWSTR,), wintypes.HMODULE),
        (kernel32.GetCurrentThreadId, (), wintypes.DWORD),
    ):
        fn.argtypes, fn.restype = args, res
    return user32, kernel32, hookproc, KBDLLHOOKSTRUCT, wintypes.MSG, ctypes.get_last_error


class Hooks:
    """The hook thread. `push` receives ("key", scan, flags) or ("mouse", message) tuples on the
    hook thread; it must only queue them."""

    WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
    WM_QUIT, WM_USER, PM_NOREMOVE = 0x0012, 0x0400, 0

    def __init__(self, mouse: bool, push: Callable[[tuple], None]):
        self.want_mouse = mouse
        self.push = push
        self.keyboard = False
        self.mouse = False
        self._ready = threading.Event()
        self._thread_id = 0
        self._thread = threading.Thread(target=self._run, name="keysound-hooks", daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(5.0)

    def stop(self) -> None:
        if self._thread.is_alive() and self._thread_id:
            user32 = _api()[0]
            user32.PostThreadMessageW(self._thread_id, self.WM_QUIT, 0, 0)
            self._thread.join(2.0)

    def _run(self) -> None:
        user32, kernel32, hookproc, kbd, msg_t, last_error = _api()
        msg = msg_t()
        user32.PeekMessageW(ctypes.byref(msg), None, self.WM_USER, self.WM_USER, self.PM_NOREMOVE)
        self._thread_id = kernel32.GetCurrentThreadId()

        def on_key(n, wparam, lparam):
            if n == 0:
                k = ctypes.cast(lparam, ctypes.POINTER(kbd)).contents
                self.push(("key", k.scanCode, k.flags))
            return user32.CallNextHookEx(None, n, wparam, lparam)

        def on_mouse(n, wparam, lparam):
            if n == 0 and wparam in MOUSE_MESSAGES:
                self.push(("mouse", wparam))
            return user32.CallNextHookEx(None, n, wparam, lparam)

        procs = [(self.WH_KEYBOARD_LL, hookproc(on_key), "keyboard")]  # keep alive while hooked
        if self.want_mouse:
            procs.append((self.WH_MOUSE_LL, hookproc(on_mouse), "mouse"))
        module = kernel32.GetModuleHandleW(None)
        handles = []
        try:
            for kind, proc, what in procs:
                h = user32.SetWindowsHookExW(kind, proc, module, 0)
                if h:
                    handles.append(h)
                    setattr(self, what, True)
                else:
                    log.error("cannot hook the %s: SetWindowsHookExW error %d", what, last_error())
            self._ready.set()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) not in (0, -1):
                pass
        finally:
            for h in handles:
                user32.UnhookWindowsHookEx(h)
            self.keyboard = self.mouse = False
            self._ready.set()


class WinDaemon(Core):
    def __init__(self):
        super().__init__()
        self.events: deque[tuple] = deque()
        self.hooks: Hooks | None = None
        self.last_down: dict = {}

    def _push(self, ev: tuple) -> None:
        self.events.append((*ev, time.monotonic()))
        self.wake()

    def _hook(self) -> None:
        if self.hooks is not None:
            self.hooks.stop()
        self.held.clear()
        self.last_down.clear()
        self.events.clear()
        self.hooks = Hooks(self.settings.mouse, self._push)
        self.hooks.start()
        if not self.hooks.keyboard:
            log.warning("keyboard hook not installed; no key sounds")

    def start_input(self) -> None:
        self._hook()

    def reconfigure(self, old: config.Settings, new: config.Settings) -> None:
        if new.mouse != old.mouse:
            self._hook()

    def pump_input(self) -> None:
        """Hooks miss releases made on the secure desktop (Win+L, Ctrl+Alt+Del, UAC), so a key can
        stay in `held`. Autorepeat sends downs at most REPEAT_GAP apart (Windows' longest repeat
        delay is 1 s), so a down after a longer silence is a new press."""
        while self.events:
            ev = self.events.popleft()
            at = ev[-1]
            d = decode_key(ev[1], ev[2]) if ev[0] == "key" else decode_mouse(ev[1])
            if d is None or (d[2] is None and not self.settings.mouse):
                continue
            ident, down, _ = d
            if down:
                if ident in self.held and at - self.last_down.get(ident, at) > REPEAT_GAP:
                    self.held.discard(ident)
                self.last_down[ident] = at
            else:
                self.last_down.pop(ident, None)
            self.key_event(*d)

    def stop_input(self) -> None:
        if self.hooks is not None:
            self.hooks.stop()

    def input_state(self) -> dict:
        h = self.hooks
        return {
            "keyboards": [KEYBOARD_ROW["name"]] if h and h.keyboard else [],
            "mice": [MOUSE_ROW["name"]] if h and h.mouse else [],
            "ignored_keyboards": [],
        }

    def keyboard_rows(self) -> list[dict]:
        h = self.hooks
        on = self.settings.mouse
        return [{**KEYBOARD_ROW, "listening": bool(h and h.keyboard), "mouse": False},
                {**MOUSE_ROW, "listening": bool(on and h and h.mouse), "mouse": True, **({} if on else {"off": True})}]
