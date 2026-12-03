"""The Linux daemon: evdev input and the Unix control socket. Needs evdev and AF_UNIX, so Linux only."""

import json
import sys

import pytest

if sys.platform != "linux":
    pytest.skip("evdev backend and Unix control socket are Linux only", allow_module_level=True)

import socket
import threading

from evdev import ecodes as e

from keysound import config, control
from keysound import daemon as daemon_mod
from keysound.daemon import MOUSE_SOUND, Daemon, ignored, is_keyboard, is_mouse
from keysound.tone import CASES, SWITCHES

# ---- daemon control socket (real Daemon, no audio device, no keyboards) ----

def test_ignored_globs():
    assert ignored("libvirtualhid Keyboard", ("libvirtualhid*",))
    assert not ignored("Logitech USB Keyboard", ("libvirtualhid*",))
    assert not ignored("anything", ())


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    for var in ("XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(var, str(tmp_path / var))
    d = Daemon()
    d.listen()
    yield d
    assert d.server is not None
    d.server.close()


def _pump(d: Daemon, fn):
    """Run client call `fn` in a thread while the daemon's selector loop serves it."""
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
            if key.data is not None and key.data.__class__.__name__ == "Client":
                d.on_client(key.data)
            elif key.fileobj is d.server:
                d.accept()
        d.publish()
    t.join()
    if "e" in box:
        raise box["e"]
    return box["r"]


def test_status_toggle_and_persisted_mute(daemon):
    st = _pump(daemon, lambda: control.request("status"))
    assert st["running"] and st["playing"] and not st["muted"]
    r = _pump(daemon, lambda: control.request("toggle"))
    assert r["muted"] and not r["playing"]
    assert Daemon().engine.muted  # survives a restart


def test_unknown_command_and_bad_reload_keep_old_settings(daemon):
    assert not _pump(daemon, lambda: control.request("explode"))["ok"]
    config.config_path().write_text('switch = "nope"\n')
    r = _pump(daemon, lambda: control.request("reload"))
    assert not r["ok"] and "nope" in r["error"] and r["switch"] == "mxBrown"


def test_watch_streams_changes(daemon):
    def client():
        it = control.watch()
        first = next(it)
        control.request("mute")
        return first, next(it)

    first, second = _pump(daemon, client)
    assert not first["muted"] and second["muted"]


def test_second_daemon_refuses_to_start(daemon):
    from keysound.daemon import AlreadyRunning

    other = Daemon()
    with pytest.raises(AlreadyRunning):
        _pump(daemon, other.listen)


def test_state_carries_what_the_settings_panel_edits(daemon):
    from keysound import main

    assert _pump(daemon, lambda: main(["set", "ignore_keyboards", "libvirtualhid*"])) == 0
    assert _pump(daemon, lambda: main(["set", "brightness", "0.3"])) == 0
    daemon.skipped["/dev/input/event99"] = (0, "libvirtualhid Keyboard")
    daemon.skipped["/dev/input/event98"] = (0, "")  # not a keyboard: not listed
    st = _pump(daemon, lambda: control.request("status"))
    assert st["ignore_keyboards"] == ["libvirtualhid*"]
    assert st["ignored_keyboards"] == ["libvirtualhid Keyboard"]
    assert st["sculpt"]["brightness"] == 0.3 and st["notify"] is True and st["headphone_sinks"] == []


def test_list_json(capsys, tmp_path, monkeypatch):
    from keysound import main

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert main(["list", "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert [s["id"] for s in d["switch"]] == list(SWITCHES) and d["case"] == list(CASES)


# ---- mouse clicks ----

KEYBOARD_KEYS = [e.KEY_A, e.KEY_SPACE, e.KEY_ENTER]
MOUSE_CAPS = {e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE, e.BTN_SIDE], e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL]}
TOUCHPAD_CAPS = {e.EV_KEY: [e.BTN_LEFT, e.BTN_TOUCH, e.BTN_TOOL_FINGER], e.EV_ABS: [e.ABS_X, e.ABS_Y]}
PS2_TOUCHPAD_CAPS = {e.EV_KEY: [e.BTN_LEFT, e.BTN_TOOL_FINGER], e.EV_REL: [e.REL_X, e.REL_Y]}
COMBO_CAPS = {e.EV_KEY: KEYBOARD_KEYS + [e.BTN_LEFT, e.BTN_RIGHT], e.EV_REL: [e.REL_X, e.REL_Y]}


class FakeDev:
    def __init__(self, path, name, caps):
        self.path, self.name, self.caps = path, name, caps
        self.events = []
        self._a, self._b = socket.socketpair()

    def capabilities(self):
        return self.caps

    def fileno(self):
        return self._a.fileno()

    def read(self):
        out, self.events = self.events, []
        return out

    def close(self):
        self._a.close()
        self._b.close()


class Ev:
    def __init__(self, code, value, type=e.EV_KEY):
        self.type, self.code, self.value = type, code, value


@pytest.mark.parametrize("caps, kb, mouse", [
    (MOUSE_CAPS, False, True),
    (TOUCHPAD_CAPS, False, False),
    (PS2_TOUCHPAD_CAPS, False, False),
    ({e.EV_KEY: KEYBOARD_KEYS}, True, False),
    ({e.EV_KEY: [e.BTN_LEFT]}, False, False),  # buttons with no motion: not a mouse
    ({e.EV_KEY: [e.KEY_VOLUMEUP, e.KEY_POWER]}, False, False),
])
def test_device_classification(caps, kb, mouse):
    dev = FakeDev("/x", "x", caps)
    assert is_keyboard(dev) is kb and is_mouse(dev) is mouse
    dev.close()


@pytest.fixture
def devices(daemon, tmp_path, monkeypatch):
    devs = {}
    for name, caps in (("kbd", {e.EV_KEY: KEYBOARD_KEYS}), ("Logi Mouse", MOUSE_CAPS),
                       ("Touchpad", TOUCHPAD_CAPS), ("combo", COMBO_CAPS)):
        path = tmp_path / name.replace(" ", "_")
        path.touch()
        devs[name] = FakeDev(str(path), name, caps)
    monkeypatch.setattr(daemon_mod.evdev, "list_devices", lambda: [d.path for d in devs.values()])
    monkeypatch.setattr(daemon_mod.evdev, "InputDevice",
                        lambda p: next(FakeDev(d.path, d.name, d.caps) for d in devs.values() if d.path == p))
    played = []
    monkeypatch.setattr(daemon.engine, "key", lambda code, down, gain=1.0: played.append((code, down, gain)))
    daemon.rescan()
    return {d.name: d for d in daemon.devices.values()}, played


def _press(daemon, dev, *codes):
    dev.events = [Ev(c, v) for c in codes for v in (1, 0)]
    daemon.read(dev)


def test_mouse_is_off_by_default_and_listed(daemon, devices):
    listening, played = devices
    assert sorted(listening) == ["combo", "kbd"]
    st = _pump(daemon, lambda: control.request("status"))
    assert st["mouse"] is False and st["mice"] == [] and "Logi Mouse" not in st["ignored_keyboards"]
    rows = _pump(daemon, lambda: control.request("keyboards"))["keyboards"]
    assert {r["name"]: r.get("off", False) for r in rows} == {"kbd": False, "combo": False, "Logi Mouse": True}
    _press(daemon, listening["combo"], e.BTN_LEFT, e.KEY_A)
    assert [c for c, _, _ in played] == ["KeyA", "KeyA"]  # the key only, press and release


def test_mouse_on_clicks_once_softly_and_obeys_ignore(daemon, devices):
    from keysound import main

    listening, played = devices
    assert _pump(daemon, lambda: main(["set", "mouse", "on"])) == 0
    st = _pump(daemon, lambda: control.request("status"))
    assert st["mouse"] is True and st["mice"] == ["Logi Mouse"] and st["keyboards"] == ["combo", "kbd"]
    mouse = next(d for d in daemon.devices.values() if d.name == "Logi Mouse")
    _press(daemon, mouse, e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE, e.BTN_SIDE)
    assert played == [(MOUSE_SOUND, True, daemon_mod.MOUSE_GAIN)] * 3  # presses only, side button silent
    played.clear()
    _press(daemon, listening["combo"], e.BTN_LEFT)
    assert played == [(MOUSE_SOUND, True, daemon_mod.MOUSE_GAIN)]  # one device, one click

    assert _pump(daemon, lambda: main(["set", "ignore_keyboards", "Logi*"])) == 0
    st = _pump(daemon, lambda: control.request("status"))
    assert st["mice"] == [] and st["ignored_keyboards"] == ["Logi Mouse"]
    assert _pump(daemon, lambda: main(["set", "ignore_keyboards", ""])) == 0
    assert _pump(daemon, lambda: main(["set", "mouse", "off"])) == 0
    st = _pump(daemon, lambda: control.request("status"))
    assert st["mouse"] is False and st["mice"] == [] and not daemon.mice


def test_soften_fast_is_on_by_default_settable_and_reported(daemon):
    from keysound import _describe, main

    st = _pump(daemon, lambda: control.request("status"))
    assert st["soften_fast"] is True and daemon.engine.soften
    assert "soften fast typing: on" in _describe(st)
    assert _pump(daemon, lambda: main(["set", "soften_fast", "off"])) == 0
    st = _pump(daemon, lambda: control.request("status"))
    assert st["soften_fast"] is False and not daemon.engine.soften
    assert "soften_fast = false" in config.config_path().read_text()
