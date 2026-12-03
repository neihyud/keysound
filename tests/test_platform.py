import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from keysound import _describe, config, control, main, windows
from keysound.core import Client
from keysound.engine import PACKS_DIR, Engine
from keysound.tone import MOUSE_GAIN, MOUSE_SOUND, MOUSE_SOUNDS, SWITCHES, Build
from keysound.windows import LLKHF_EXTENDED, LLKHF_UP, SCAN_TO_CODE, decode_key, decode_mouse


def _pump(d, fn):
    box = {}

    def run():
        try:
            box["r"] = fn()
        except Exception as e:  # noqa: BLE001 - re-raised on the test thread
            box["e"] = e

    t = threading.Thread(target=run)
    t.start()
    while t.is_alive():
        for key, _ in d.sel.select(timeout=0.05):
            if isinstance(key.data, Client):
                d.on_client(key.data)
            elif key.fileobj is d.server:
                d.accept()
        d.publish()
    t.join()
    if "e" in box:
        raise box["e"]
    return box["r"]


# ---- Windows scan codes → pack key names ----

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="evdev key codes come from the evdev package")


@linux_only
def test_windows_table_covers_the_same_keys_as_linux():
    from keysound.keymap import EVDEV_TO_CODE

    assert set(SCAN_TO_CODE.values()) == set(EVDEV_TO_CODE.values())
    assert len(SCAN_TO_CODE) == len(EVDEV_TO_CODE)


@linux_only
def test_plain_scan_codes_match_evdev_codes():
    from keysound.keymap import EVDEV_TO_CODE

    # Set-1 make codes and evdev KEY_* agree for the main block; Pause is the one exception.
    for scan, code in SCAN_TO_CODE.items():
        if scan < 0x100 and scan != 0x45:
            assert EVDEV_TO_CODE[scan] == code, hex(scan)


@pytest.mark.parametrize("scan, flags, expected", [
    (0x1E, 0, (0x1E, True, "KeyA")),
    (0x1E, LLKHF_UP, (0x1E, False, "KeyA")),
    (0x1C, 0, (0x1C, True, "Enter")),
    (0x1C, LLKHF_EXTENDED, (0xE01C, True, "NumpadEnter")),
    (0x1D, LLKHF_EXTENDED | LLKHF_UP, (0xE01D, False, "ControlRight")),
    (0x38, LLKHF_EXTENDED, (0xE038, True, "AltRight")),
    (0x45, 0, (0x45, True, "Pause")),
    (0x45, LLKHF_EXTENDED, (0xE045, True, "NumLock")),
    (0x36, 0, (0x36, True, "ShiftRight")),
    (0x5B, LLKHF_EXTENDED, (0xE05B, True, "MetaLeft")),
    (0x48, 0, (0x48, True, "Numpad8")),
    (0x48, LLKHF_EXTENDED, (0xE048, True, "ArrowUp")),
    (0x0B, 0, (0x0B, True, "Digit0")),
    (0x44, 0, (0x44, True, "F10")),
    (0x64, 0, (0x64, True, "KeyA")),  # F13: unknown to the packs, still clicks
    (0x21D, 0, None),  # the fake Left Ctrl that AltGr sends
    (0x2A, LLKHF_EXTENDED, None),  # NumLock's fake Shift around arrows
])
def test_decode_key(scan, flags, expected):
    assert decode_key(scan, flags) == expected


def test_decode_mouse():
    assert decode_mouse(windows.WM_LBUTTONDOWN) == ("mouse-left", True, None)
    assert decode_mouse(windows.WM_RBUTTONUP) == ("mouse-right", False, None)
    assert decode_mouse(windows.WM_MBUTTONDOWN) == ("mouse-middle", True, None)
    assert decode_mouse(0x0200) is None  # WM_MOUSEMOVE
    assert decode_mouse(0x020B) is None  # WM_XBUTTONDOWN: side buttons stay silent


# ---- paths per platform ----

def test_linux_paths_follow_xdg(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WINDOWS", False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "r"))
    assert config.config_path() == tmp_path / "c" / "keysound" / "config.toml"
    assert config.state_path() == tmp_path / "s" / "keysound" / "state.json"
    assert control.sock_path() == tmp_path / "r" / "keysound.sock"
    assert config.unsupported() == ()


def test_windows_paths_use_appdata(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WINDOWS", True)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert config.config_path() == tmp_path / "Roaming" / "keysound" / "config.toml"
    assert config.state_path() == tmp_path / "Local" / "keysound" / "state.json"
    assert control.endpoint_path() == tmp_path / "Local" / "keysound" / "control.json"
    monkeypatch.delenv("APPDATA")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert config.config_path() == tmp_path / "home" / "AppData" / "Roaming" / "keysound" / "config.toml"
    assert "only_headphones" in config.unsupported()


def test_package_imports_without_evdev(tmp_path):
    code = ("import sys; sys.modules['evdev'] = None\n"
            "import keysound, keysound.core, keysound.control, keysound.windows, keysound.engine\n"
            "sys.exit(keysound.main(['list', '--json']))")
    r = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True, timeout=60,
                       env={**os.environ, "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
                            "APPDATA": str(tmp_path), "LOCALAPPDATA": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["mouse_sound"] == list(MOUSE_SOUNDS)


# ---- the Windows daemon, simulated on Linux (fake hooks, TCP control channel) ----

class FakeHooks:
    def __init__(self, mouse, push):
        self.want_mouse, self.push = mouse, push
        self.keyboard = self.mouse = False
        self.stopped = False

    def start(self):
        self.keyboard, self.mouse = True, self.want_mouse

    def stop(self):
        self.stopped = True


@pytest.fixture
def win(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WINDOWS", True)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(windows, "Hooks", FakeHooks)
    d = windows.WinDaemon()
    played = []
    monkeypatch.setattr(d.engine, "key", lambda code, down, gain=1.0: played.append((code, down, gain)))
    d.listen()
    d.start_input()
    yield d, played
    d.stop_input()
    assert d.server is not None
    d.server.close()
    control.unserve()


def test_windows_control_channel_is_localhost_tcp_with_a_token(win):
    d, _ = win
    assert d.server.family == socket.AF_INET and d.server.getsockname()[0] == "127.0.0.1"
    ep = json.loads(control.endpoint_path().read_text())
    assert ep["port"] == d.server.getsockname()[1] and len(ep["token"]) == 32 and ep["token"] == d.token

    st = _pump(d, lambda: control.request("status"))
    assert st["running"] and st["keyboards"] == [windows.KEYBOARD_ROW["name"]] and st["mice"] == []
    assert st["unsupported"] == ["only_headphones", "headphone_sinks", "ignore_keyboards"]

    def raw(line: bytes) -> dict:
        with socket.create_connection(("127.0.0.1", ep["port"]), timeout=5) as s:
            s.sendall(line)
            return json.loads(s.makefile("rb").readline())

    assert _pump(d, lambda: raw(b'{"cmd": "stop"}\n')) == {"ok": False, "error": "not authorized"}
    assert _pump(d, lambda: raw(b'{"cmd": "stop", "token": "nope"}\n'))["ok"] is False
    assert d.running
    r = _pump(d, lambda: control.request("toggle"))
    assert r["muted"]


def test_windows_second_daemon_refuses_and_stale_endpoint_means_not_running(win, monkeypatch):
    from keysound.core import AlreadyRunning

    d, _ = win
    with pytest.raises(AlreadyRunning):
        _pump(d, windows.WinDaemon().listen)
    control.endpoint_path().write_text('{"port": 1, "token": "x"}')
    assert not control.is_running()


def test_windows_watch_streams_changes(win):
    d, _ = win

    def client():
        it = control.watch()
        first = next(it)
        control.request("mute")
        return first, next(it)

    first, second = _pump(d, client)
    assert not first["muted"] and second["muted"]


def test_windows_keys_play_with_repeat_and_fake_keys_filtered(win):
    d, played = win
    up = LLKHF_UP
    for ev in [("key", 0x1E, 0), ("key", 0x1E, 0), ("key", 0x1E, up),  # autorepeat: one press
               ("key", 0x21D, 0), ("key", 0x38, LLKHF_EXTENDED), ("key", 0x38, LLKHF_EXTENDED | up),
               ("key", 0x30, up),  # release without press: silent
               ("mouse", windows.WM_LBUTTONDOWN)]:  # mouse is off
        d._push(ev)
    d.pump_input()
    assert played == [("KeyA", True, 1.0), ("KeyA", False, 1.0), ("AltRight", True, 1.0), ("AltRight", False, 1.0)]


def test_windows_key_stuck_by_a_lost_release_clicks_again_after_a_pause(win):
    d, played = win
    win_key, l_key = (0x5B, LLKHF_EXTENDED), (0x26, 0)
    t = 100.0
    for at in (t, t + 0.5, t + 0.53, t + 0.56):  # Win+L: press and autorepeat, then the lock screen
        d.events.extend([("key", *win_key, at), ("key", *l_key, at)])
    d.events.extend([("key", 0x1E, 0, t + 1.0 + i * 0.03) for i in range(40)])  # held A: one long repeat
    d.pump_input()
    assert played == [("MetaLeft", True, 1.0), ("KeyL", True, 1.0), ("KeyA", True, 1.0)]
    played.clear()
    t += 30  # unlocked: the releases happened on the secure desktop
    d.events.extend([("key", *win_key, t), ("key", win_key[0], win_key[1] | LLKHF_UP, t + 0.1),
                     ("key", *l_key, t + 0.2)])
    d.pump_input()
    assert played == [("MetaLeft", True, 1.0), ("MetaLeft", False, 1.0), ("KeyL", True, 1.0)]


def test_is_running_needs_an_ok_reply(win):
    d, _ = win
    assert _pump(d, control.is_running)
    ep = json.loads(control.endpoint_path().read_text())
    control.endpoint_path().write_text(json.dumps({"port": ep["port"], "token": "wrong"}))
    assert not _pump(d, control.is_running)  # someone answers, but not to us


def test_windows_mouse_toggle_rehooks_and_clicks_on_press_only(win):
    d, played = win
    rows = _pump(d, lambda: control.request("keyboards"))["keyboards"]
    assert [r.get("off", False) for r in rows if r["mouse"]] == [True]
    old = d.hooks
    assert _pump(d, lambda: main(["set", "mouse", "on"])) == 0
    assert old.stopped and d.hooks is not old and d.hooks.mouse
    st = _pump(d, lambda: control.request("status"))
    assert st["mice"] == [windows.MOUSE_ROW["name"]]
    for m in (windows.WM_LBUTTONDOWN, windows.WM_LBUTTONUP, windows.WM_RBUTTONDOWN, windows.WM_RBUTTONUP):
        d._push(("mouse", m))
    d.pump_input()
    assert played == [(MOUSE_SOUND, True, MOUSE_GAIN)] * 2


def test_windows_rejects_unsupported_settings_and_status_says_so(win):
    d, _ = win
    assert _pump(d, lambda: main(["set", "only_headphones", "on"])) == 2
    assert _pump(d, lambda: main(["set", "ignore_keyboards", "x*"])) == 2
    assert _pump(d, lambda: main(["set", "only_headphones", "off"])) == 0
    assert main(["outputs"]) == 1
    cfg = config.config_path().read_text().replace("only_headphones = false", "only_headphones = true")
    config.config_path().write_text(cfg)
    st = _pump(d, lambda: control.request("reload"))
    assert st["only_headphones"] and st["allowed"] and st["playing"]  # ignored, not silent
    assert "not available on this platform (ignored): only_headphones" in _describe(st)


# ---- choosing the mouse click sound ----

def test_mouse_sound_defaults_keep_the_old_click(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('switch = "mxBlue"\nmouse = true\n')
    st = config.load(path)
    assert (st.mouse_sound, st.mouse_volume, st.mouse_switch) == (MOUSE_SOUND, MOUSE_GAIN, "") == ("KeyA", 0.6, "")
    config.save(st, path)
    assert config.load(path) == st
    text = path.read_text()
    assert 'mouse_sound = "KeyA"' in text and "mouse_volume = 0.6" in text and 'mouse_switch = ""' in text


@pytest.mark.parametrize("switch", SWITCHES)
def test_every_mouse_sound_exists_in_every_pack(switch):
    cfg = json.loads((PACKS_DIR / SWITCHES[switch][0] / "config.json").read_text())
    assert all(k in cfg["definitions"] for k in MOUSE_SOUNDS)


def test_mouse_settings_are_validated(tmp_path, monkeypatch):
    from keysound import _apply

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    st = config.load()
    assert _apply(st, "mouse_sound", "Space").mouse_sound == "Space"
    assert _apply(st, "mouse_switch", "topre").mouse_switch == "topre"
    assert _apply(_apply(st, "mouse_switch", "topre"), "mouse_switch", "").mouse_switch == ""
    assert _apply(st, "mouse_volume", "1.2").mouse_volume == 1.2
    assert _apply(st, "mouse_volume", "+0.1").mouse_volume == 0.7
    assert _apply(st, "mouse_volume", "9").mouse_volume == 2.0
    for key, bad in (("mouse_sound", "KeyQ"), ("mouse_switch", "nope"), ("mouse_volume", "loud")):
        with pytest.raises(ValueError):
            _apply(st, key, bad)
    assert main(["set", "mouse_sound", "F5"]) == 2
    path = config.config_path()
    path.write_text('mouse_sound = "nope"\n')
    with pytest.raises(ValueError):
        config.load(path)


def test_engine_click_uses_its_own_switch_only_when_set(monkeypatch):
    eng = Engine(Build(switch="mxBrown"))
    calls = []
    monkeypatch.setattr(eng, "key", lambda code, down, gain=1.0: calls.append((code, down, gain)))
    eng.click("Space", 0.5)
    assert calls == [("Space", True, 0.5)]
    eng.set_mouse_switch("mxBrown")  # same as the keyboard: no second bank
    assert eng._mouse_bank is None
    eng.set_mouse_switch("topre")
    assert eng._mouse_bank is not None and eng._mouse_bank.build.switch == "topre"
    played = []
    monkeypatch.setattr(eng.mixer, "play", lambda s, g: played.append(g))
    eng.click("Space", 0.5)
    assert calls == [("Space", True, 0.5)] and len(played) == 1  # played from the mouse bank
    eng.set_mouse_switch("")
    assert eng._mouse_bank is None


def test_mouse_click_settings_apply_on_reload_and_show_in_status(win):
    d, played = win
    assert _pump(d, lambda: main(["set", "mouse", "on"])) == 0
    assert _pump(d, lambda: main(["set", "mouse_sound", "Enter"])) == 0
    assert _pump(d, lambda: main(["set", "mouse_volume", "0.3"])) == 0
    d._push(("mouse", windows.WM_LBUTTONDOWN))
    d.pump_input()
    assert played == [("Enter", True, 0.3)]
    assert _pump(d, lambda: main(["set", "mouse_switch", "topre"])) == 0
    assert d.engine._mouse_bank is not None and d.engine._mouse_bank.build.switch == "topre"
    st = _pump(d, lambda: control.request("status"))
    assert (st["mouse_sound"], st["mouse_volume"], st["mouse_switch"]) == ("Enter", 0.3, "topre")
    assert "mouse: on · Enter · volume 0.30 · topre · " in _describe(st)
    assert _pump(d, lambda: main(["set", "switch", "topre"])) == 0
    assert d.engine._mouse_bank is None  # same switch as the keyboard now


def test_list_offers_mouse_sounds(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert main(["list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["mouse_sound"] == list(MOUSE_SOUNDS)
