"""Real Win32 calls, no fakes: ctypes bindings, the hook thread, injected keys, the daemon's main
loop with the TCP control channel. Needs Windows but no keyboard, mouse or audio device."""

import contextlib
import ctypes
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

if sys.platform != "win32":
    pytest.skip("real Win32 API", allow_module_level=True)

from ctypes import wintypes

from keysound import config, control, main, windows
from keysound.windows import LLKHF_UP, Hooks, WinDaemon

KEYEVENTF_KEYUP, KEYEVENTF_SCANCODE = 0x0002, 0x0008
SCAN_F24 = 0x76  # no app reacts to it; unknown to the packs, so it plays KeyA


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def _send_scan(scan: int, up: bool) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT
    inp = INPUT(type=1, ki=KEYBDINPUT(wScan=scan, dwFlags=KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0)))
    assert user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) == 1, ctypes.get_last_error()


def _wait(cond, timeout=5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_win32_bindings_load_with_their_signatures():
    user32, kernel32, hookproc, kbd, msg, _ = windows._api()
    for fn in (user32.SetWindowsHookExW, user32.CallNextHookEx, user32.UnhookWindowsHookEx, user32.GetMessageW,
               user32.PeekMessageW, user32.PostThreadMessageW, kernel32.GetModuleHandleW):
        assert fn.argtypes and fn.restype is not None, fn.__name__
    assert user32.SetWindowsHookExW.argtypes[1] is hookproc
    assert ctypes.sizeof(kbd) == 16 + ctypes.sizeof(ctypes.c_void_p)
    assert ctypes.sizeof(msg) == (48 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
    assert kernel32.GetCurrentThreadId() == threading.get_native_id()
    assert kernel32.GetModuleHandleW(None)


def test_hooks_install_and_unhook_cleanly():
    h = Hooks(True, lambda ev: None)
    h.start()
    assert h.keyboard and h.mouse
    h.stop()
    assert not h._thread.is_alive() and not h.keyboard and not h.mouse


def test_injected_key_reaches_the_keyboard_hook():
    got = []
    h = Hooks(False, got.append)
    h.start()
    try:
        assert h.keyboard and not h.mouse
        _send_scan(SCAN_F24, False)
        _send_scan(SCAN_F24, True)
        assert _wait(lambda: len([e for e in got if e[1] == SCAN_F24]) >= 2), got
    finally:
        h.stop()
    mine = [e for e in got if e[1] == SCAN_F24]
    assert [e[0] for e in mine] == ["key", "key"]
    assert not mine[0][2] & LLKHF_UP and mine[1][2] & LLKHF_UP


def test_appdata_paths_on_real_windows(monkeypatch):
    assert config.WINDOWS and config.unsupported()
    assert config.config_path() == Path(os.environ["APPDATA"]) / "keysound" / "config.toml"
    assert control.address() == str(Path(os.environ["LOCALAPPDATA"]) / "keysound" / "control.json")
    monkeypatch.delenv("APPDATA")
    assert config.config_path() == Path.home() / "AppData" / "Roaming" / "keysound" / "config.toml"
    assert Path.home().is_absolute()


class FakeStream:
    active = False

    def start(self):
        self.active = True

    def stop(self):
        self.active = False

    def close(self):
        pass


def test_daemon_main_loop_serves_cli_and_plays_injected_keys():
    """WinDaemon.run() as `keysound run` does it, only the audio stream is fake (no sound card)."""
    d = WinDaemon()
    d.engine.mixer._open = lambda reinit: FakeStream()
    played = []
    d.engine.key = lambda code, down, gain=1.0: played.append((code, down))
    box = {}

    def cli():
        try:
            assert _wait(control.is_running), "daemon never answered"
            assert _wait(lambda: d.hooks is not None and d.hooks.keyboard)
            box["status"] = control.request("status")
            _send_scan(SCAN_F24, False)
            _send_scan(SCAN_F24, True)
            assert _wait(lambda: ("KeyA", False) in played), played
            box["mouse"] = main(["set", "mouse", "on"])
            box["rows"] = control.request("keyboards")["keyboards"]
        except BaseException as e:  # noqa: BLE001 - re-raised on the test thread
            box["e"] = e
        finally:
            with contextlib.suppress(control.NotRunning):
                control.request("stop")

    handlers = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    t = threading.Thread(target=cli)
    t.start()
    try:
        d.run()
    finally:
        signal.set_wakeup_fd(-1)
        for s, h in handlers.items():
            signal.signal(s, h)
        t.join(10)
    if "e" in box:
        raise box["e"]
    st = box["status"]
    assert st["running"] and st["keyboards"] == [windows.KEYBOARD_ROW["name"]] and st["mice"] == []
    assert ("KeyA", True) in played and ("KeyA", False) in played
    assert box["mouse"] == 0 and [r["listening"] for r in box["rows"]] == [True, True]
    assert not control.endpoint_path().exists() and not d.hooks._thread.is_alive()
