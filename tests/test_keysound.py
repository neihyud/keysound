import json
from dataclasses import replace

import numpy as np
import pytest

from keysound import config, output
from keysound.engine import PACKS_DIR, Mixer, Voicebank, _biquad, apply_biquads, demo_clip, render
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
    assert (b.lube, b.volume, b.sculpt.pitch) == (3, 1.0, -1.0)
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


def test_mixer_clips():
    m = Mixer(SR)
    for _ in range(5):
        m.play(np.ones(8, np.float32), 1.0)
    assert m.mix(8).max() == 1.0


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
