import json
from dataclasses import replace

import numpy as np
import pytest

from keysound import config, output
from keysound.engine import (
    LIMIT,
    PACE_MAX_DB,
    PACKS_DIR,
    PEAK_CEILING,
    TARGET_LOUDNESS,
    Mixer,
    Pacer,
    Pack,
    Voicebank,
    _biquad,
    apply_biquads,
    demo_clip,
    normalize_gain,
    render,
)
from keysound.keymap import EVDEV_TO_CODE, code_for
from keysound.tone import CASES, SWITCHES, Build, Sculpt, Tone, slice_for, tone_for

SR = 48000


def test_wood_is_lower_and_darker_than_aluminum():
    wood, alu = tone_for(Build(case="wood"), "KeyA"), tone_for(Build(case="aluminum"), "KeyA")
    assert wood.rate < alu.rate and wood.high_shelf_db < alu.high_shelf_db


def test_full_foam_adds_lowpass_and_space_is_lower():
    assert tone_for(Build(foam="full"), "KeyA").low_pass_hz == 9000
    assert tone_for(Build(foam="none"), "KeyA").low_pass_hz == 18000
    assert tone_for(Build(), "Space").rate < tone_for(Build(), "KeyA").rate


def test_sculpt_pitch_is_two_semitones():
    flat = tone_for(Build(), "KeyA").rate
    up = tone_for(Build(sculpt=Sculpt(pitch=1)), "KeyA").rate
    assert up / flat == pytest.approx(2 ** (2 / 12))


def test_validated_clamps_and_rejects():
    b = Build(lube=9, volume=3, sculpt=Sculpt(pitch=-5)).validated()
    assert (b.lube, b.volume, b.sculpt.pitch) == (3, 2.0, -1.0)
    assert Build(volume=1.5).validated().volume == 1.5
    with pytest.raises(ValueError):
        Build(switch="nope").validated()


def test_slice_for_down_up_and_fallbacks():
    cfg = {"definitions": {"KeyA": {"timing": [[1000, 1080], [1080, 1160]]}, "KeyB": {"timing": [[2000, 2050]]}}}
    assert slice_for(cfg, "KeyA", True) == (1.0, pytest.approx(0.08))
    up = slice_for(cfg, "KeyA", False)
    assert up is not None and up[0] == pytest.approx(1.08)
    assert slice_for(cfg, "F24", True) == slice_for(cfg, "KeyA", True)
    assert slice_for(cfg, "KeyB", False) == (2.0, pytest.approx(0.05))


@pytest.mark.parametrize("switch", SWITCHES)
def test_every_mapped_key_has_a_sound_in_every_pack(switch):
    cfg = json.loads((PACKS_DIR / SWITCHES[switch][0] / "config.json").read_text())
    assert cfg["definition_method"] == "single"
    main_keys = [c for c in EVDEV_TO_CODE.values() if not c.startswith("Numpad") and c not in ("NumLock", "IntlBackslash")]
    missing = [c for c in main_keys if c not in cfg["definitions"]]
    assert not missing


def test_unknown_evdev_code_falls_back_to_keya():
    assert code_for(30) == "KeyA" and code_for(57) == "Space" and code_for(99999) == "KeyA"


def test_render_pitch_changes_length_and_damp_shortens_tail():
    x = np.random.default_rng(0).standard_normal(SR).astype(np.float32) * 0.1
    plain = render(x, SR, 0, 0.1, Tone())
    assert len(plain) == 4800
    assert len(render(x, SR, 0, 0.1, Tone(rate=2.0))) == 2400
    damped = render(x, SR, 0, 0.1, Tone(damp=1.0))
    tail = slice(-1000, -100)
    assert np.abs(damped[tail]).mean() < np.abs(plain[tail]).mean() * 0.2
    assert render(x, SR, 5.0, 0.1, Tone()).size == 0  # start past the end


def test_mixer_sums_voices_and_retires_them():
    m = Mixer(SR, blocksize=4)
    m.play(np.ones(6, np.float32) * 0.25, 1.0)
    m.play(np.ones(2, np.float32) * 0.5, 0.5)
    assert np.allclose(m.mix(4), [0.5, 0.5, 0.25, 0.25])
    assert np.allclose(m.mix(4), [0.25, 0.25, 0, 0])
    assert np.allclose(m.mix(4), 0) and not m._voices


def test_mixer_limits_softly_and_recovers():
    m = Mixer(SR, blocksize=256)
    t = np.arange(256 * 40) / SR
    loud = (np.sin(2 * np.pi * 440 * t) * 0.9).astype(np.float32)
    for _ in range(5):
        m.play(loud, 1.0)
    out = np.concatenate([m.mix(256) for _ in range(40)])
    assert np.abs(out).max() <= 1.0
    assert np.abs(out[256:]).max() <= LIMIT + 1e-6  # past the 1 ms attack the limiter alone holds the level
    assert np.allclose(out[512:], 5 * loud[512:] * LIMIT / 4.5, atol=0.01)  # scaled, not flattened
    m.play(np.full(256, 0.5, np.float32), 1.0)
    for _ in range(400):  # about 2 s
        quiet = m.mix(256)
        m.play(np.full(256, 0.5, np.float32), 1.0)
    assert np.allclose(quiet, 0.5, atol=1e-3)  # gain released back to unity


def _keystroke_levels(pack):
    w = int(0.01 * pack.sr)
    spans = {tuple(t[:2]) for d in pack.cfg["definitions"].values() for t in d["timing"]}
    loud, peaks = [], []
    for a, b in spans:
        c = pack.samples[int(a * pack.sr / 1000) : int(b * pack.sr / 1000)].astype(np.float64)
        e = np.concatenate(([0.0], np.cumsum(c * c)))
        loud.append(np.sqrt((e[w:] - e[:-w]).max() / w))
        peaks.append(np.abs(c).max())
    return np.median(loud), np.percentile(peaks, 99)


def test_packs_are_normalized_to_one_loudness_within_the_peak_ceiling():
    levels = {}
    for switch, (name, _) in SWITCHES.items():
        loud, peak = _keystroke_levels(Pack(name))
        assert peak <= PEAK_CEILING + 1e-6
        assert loud <= TARGET_LOUDNESS * 1.001
        levels[switch] = loud
    db = 20 * np.log10(np.array(list(levels.values())) / TARGET_LOUDNESS)
    assert db.min() > -2.0, levels  # only a peak-limited pack may fall short, and not by much


def test_normalize_gain_scales_up_quiet_and_caps_at_peak():
    cfg = {"definitions": {"KeyA": {"timing": [[0, 50], [50, 100]]}}}
    quiet = np.full(SR // 10, 0.01, np.float32)
    assert normalize_gain(quiet, SR, cfg) == pytest.approx(TARGET_LOUDNESS / 0.01)
    spiky = np.full(SR // 10, 0.002, np.float32)
    spiky[100] = spiky[3000] = 0.2  # crest too high to reach the target loudness
    assert normalize_gain(spiky, SR, cfg) == pytest.approx(PEAK_CEILING / 0.2)
    assert normalize_gain(np.zeros(SR // 10, np.float32), SR, cfg) == 1.0


def test_voicebank_renders_real_pack():
    bank = Voicebank(Build(), SR)
    for code in ("KeyA", "Space", "Enter"):
        down, up = bank.get(code, True), bank.get(code, False)
        assert down is not None and 0.01 * SR < len(down) < 0.5 * SR
        assert up is not None and len(up) > 0
        assert np.isfinite(down).all() and np.abs(down).max() > 1e-3


def test_config_round_trip(tmp_path):
    path = tmp_path / "config.toml"
    st = config.Settings(
        build=replace(Build(switch="topre", case="wood", lube=2), sculpt=Sculpt(depth=0.5)),
        notify=False, only_headphones=True, headphone_sinks=("sink-sunshine-stereo", 'we"ird'),
    )
    config.save(st, path)
    assert config.load(path) == st


def test_config_written_on_first_load(tmp_path):
    path = tmp_path / "k" / "config.toml"
    assert config.load(path) == config.Settings()
    assert path.exists()


def test_old_config_without_new_keys_still_loads(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('switch = "mxBlue"\nnotify = false\n')
    st = config.load(path)
    assert st.build.switch == "mxBlue" and not st.notify and not st.only_headphones


def test_bad_headphone_sinks_rejected():
    with pytest.raises(ValueError):
        config.from_dict({"headphone_sinks": "sink-a"})


def _direct_form(x, b, a):
    y = np.zeros_like(x)
    x1 = x2 = y1 = y2 = 0.0
    for i, v in enumerate(x):
        y[i] = b[0] * v + b[1] * x1 + b[2] * x2 - a[1] * y1 - a[2] * y2
        x2, x1, y2, y1 = x1, v, y1, y[i]
    return y


def test_fft_biquads_match_direct_form_iir():
    x = np.random.default_rng(1).standard_normal(3000)
    filters = [_biquad("lowshelf", 250, SR, 4.5), _biquad("highshelf", 3500, SR, -6), _biquad("lowpass", 9000, SR)]
    ref = x
    for b, a in filters:
        ref = _direct_form(ref, b, a)
    assert np.max(np.abs(apply_biquads(x, filters) - ref)) < 1e-6


def test_render_resamples_44k_source_to_48k():
    x = np.zeros(44100)
    assert len(render(x, 44100, 0, 0.1, Tone(), out_sr=48000)) == 4800


class _FakeStream:
    def __init__(self, fail_start=False):
        self.active = False
        self.closed = False
        self.fail_start = fail_start

    def stop(self):
        self.active = False

    def start(self):
        if self.fail_start:
            raise RuntimeError("device gone")
        self.active = True

    def close(self):
        self.closed = True


def _fake_mixer(*streams):
    opened = []
    pool = list(streams)

    def open_stream(reinit):
        if not pool:
            raise RuntimeError("no device")
        opened.append((pool[0], reinit))
        return pool.pop(0)

    m = Mixer(SR, open_stream=open_stream)
    return m, opened


def test_mixer_pauses_when_idle_and_resumes_on_play():
    first = _FakeStream()
    m, _ = _fake_mixer(first)
    m.start()
    m.play(np.ones(4, np.float32), 1.0)
    m.tick(after=0)
    assert first.active  # a voice is still queued
    m.callback(np.zeros((8, 2), np.float32), 8, None, None)
    m.tick(after=0)
    assert not first.active
    m.play(np.ones(4, np.float32), 1.0)
    assert first.active


def test_mixer_reopens_a_stalled_stream():
    first, second = _FakeStream(), _FakeStream()
    m, _ = _fake_mixer(first, second)
    m.start()
    m.tick(stall=0.0)  # no callback since start → stalled
    assert first.closed and second.active and m.reopens == 1


def test_mixer_reopens_when_restart_fails_and_retries_later():
    first = _FakeStream()
    m, opened = _fake_mixer(first)
    m.start()
    first.stop()
    first.fail_start = True
    m.play(np.ones(4, np.float32), 1.0)  # restart fails, reopen fails (pool empty)
    assert m._stream is None and m.reopens == 1
    assert [r for _, r in opened] == [False]
    m._open = lambda reinit: _FakeStream()
    m.tick()  # retried from the daemon loop
    assert m._stream is not None and m._stream.active and m.reopens == 2


def test_play_without_stream_only_queues():
    m = Mixer(SR)  # must not open a real audio device
    m.play(np.ones(4, np.float32), 1.0)
    assert m._stream is None and len(m._pending) == 1


def test_demo_clip_is_audible_and_bounded():
    clip = demo_clip(Build(), SR)
    assert 1.5 * SR < len(clip) < 5 * SR
    assert np.abs(clip).max() > 0.01 and np.abs(clip).max() <= 1.0


def _sink(name="s", active=None, ports=(), **props):
    return {"name": name, "active_port": active, "ports": list(ports),
            "properties": {k.replace("_", ".", 1): v for k, v in props.items()}}


JACK_PORTS = [
    {"name": "analog-output-lineout", "type": "Line", "availability": "not available"},
    {"name": "analog-output-headphones", "type": "Headphones", "availability": "available"},
]


@pytest.mark.parametrize(("sink", "expected"), [
    (_sink(active="analog-output-headphones", ports=JACK_PORTS, device_form_factor="internal"), True),
    (_sink(active="analog-output-headphones",
           ports=[{**JACK_PORTS[1], "availability": "not available"}]), False),  # jack unplugged
    (_sink(active="analog-output-speaker",
           ports=[{"name": "analog-output-speaker", "type": "Speaker", "availability": "unknown"}]), False),
    (_sink(active="hdmi-output-0", ports=[{"name": "hdmi-output-0", "type": "HDMI", "availability": "available"}]), False),
    (_sink(device_bus="bluetooth", device_form_factor="headset"), True),
    (_sink(device_bus="bluetooth", device_form_factor="speaker"), False),
    (_sink(device_bus="bluetooth"), False),  # unknown counts as speakers
    (_sink(name="sink-sunshine-stereo"), False),
])
def test_classify(sink, expected):
    assert output.classify(sink).headphones is expected


def test_classify_extra_sink_names():
    assert output.classify(_sink(name="sink-sunshine-stereo"), ("sink-sunshine-stereo",)).headphones


def test_current_is_silent_when_pactl_fails(monkeypatch):
    def boom(*_):
        raise OSError("no pactl")
    monkeypatch.setattr(output, "_pactl", boom)
    assert output.current().headphones is False


def test_watcher_flags_only_relevant_events(tmp_path):
    w = output.Watcher()
    script = tmp_path / "fake.sh"
    script.write_text("#!/bin/sh\necho \"Event 'change' on sink-input #12\"\nsleep 0.2\n"
                      "echo \"Event 'change' on sink #56\"\nsleep 5\n")
    script.chmod(0o755)
    import subprocess
    import time
    w.proc = subprocess.Popen([str(script)], stdout=subprocess.PIPE)
    import os
    fd = w.fileno()
    assert fd is not None
    os.set_blocking(fd, False)
    time.sleep(0.1)
    assert w.drain() is False  # sink-input only
    time.sleep(0.3)
    assert w.drain() is True
    w.stop()
    assert w.fileno() is None


# ---- daemon control socket (real Daemon, no audio device, no keyboards) ----

import threading

from keysound import control
from keysound.daemon import Daemon, ignored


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

import socket

from evdev import ecodes as e

from keysound import daemon as daemon_mod
from keysound.daemon import MOUSE_SOUND, is_keyboard, is_mouse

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


# ---- softening while typing fast ----

FLOOR = 10 ** (-PACE_MAX_DB / 20)


def _type(p: Pacer, rate: float, seconds: float, start: float = 0.0) -> list[float]:
    n = int(rate * seconds)
    return [p.press(start + i / rate) for i in range(n)]


def test_slow_typing_and_short_bursts_keep_full_level():
    assert set(_type(Pacer(), 3, 10)) == {1.0}
    assert set(_type(Pacer(), 30, 0.1)) == {1.0}  # three fast keys from rest


def test_fast_typing_softens_smoothly_down_to_the_floor():
    p = Pacer()
    gains = _type(p, 20, 10)
    assert gains[-1] < 0.75 and min(gains) >= FLOOR - 1e-9
    assert (np.diff(gains) <= 0).all()
    steps = np.abs(np.diff(20 * np.log10(gains)))
    assert steps.max() < 0.5  # dB per keystroke: a glide, not pumping
    medium = _type(Pacer(), 8, 10)[-1]
    assert gains[-1] < medium < 1.0


def test_level_recovers_when_typing_slows():
    p = Pacer()
    _type(p, 16, 5)
    assert p.gain(5.0) < 0.8
    assert 0.8 < p.gain(5.5) < 1.0
    assert p.gain(7.0) == 1.0
    assert _type(p, 3, 5, start=7.0)[-1] == 1.0


def test_engine_softens_only_when_enabled(monkeypatch):
    from keysound import engine as engine_mod

    eng = engine_mod.Engine(Build())
    played = []
    monkeypatch.setattr(eng.mixer, "play", lambda s, g: played.append(g))
    monkeypatch.setattr(engine_mod.random, "uniform", lambda a, b: 0.0)
    clock = iter(np.arange(0, 10, 1 / 20))
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: next(clock))
    for _ in range(150):
        eng.key("KeyA", True)
    assert played[0] == pytest.approx(eng.build.volume) and played[-1] < 0.75 * eng.build.volume
    eng.soften = False
    played.clear()
    eng.key("KeyA", True)
    assert played == [pytest.approx(eng.build.volume)]


def test_soften_fast_is_on_by_default_settable_and_reported(daemon):
    from keysound import _describe, main

    st = _pump(daemon, lambda: control.request("status"))
    assert st["soften_fast"] is True and daemon.engine.soften
    assert "soften fast typing: on" in _describe(st)
    assert _pump(daemon, lambda: main(["set", "soften_fast", "off"])) == 0
    st = _pump(daemon, lambda: control.request("status"))
    assert st["soften_fast"] is False and not daemon.engine.soften
    assert "soften_fast = false" in config.config_path().read_text()
