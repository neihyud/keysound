import json
import sys
import types
import zipfile

import numpy as np
import pytest
import soundfile as sf

from keysound import config, main, userpacks
from keysound.core import Core
from keysound.engine import TARGET_LOUDNESS, Voicebank, normalize_gain
from keysound.tone import BUILTIN_SWITCHES, SWITCHES, Build, slice_for
from keysound.userpacks import MAX_AUDIO_BYTES, MAX_KEYS, PackError, import_pack, remove

SR = 44100
KEYS = ("KeyA", "Space", "Enter")


@pytest.fixture
def home(tmp_path):
    return tmp_path


def _cfg(**over) -> dict:
    defs = {k: {"timing": [[i * 200.0 + 10, i * 200.0 + 70], [i * 200.0 + 70, i * 200.0 + 130]]}
            for i, k in enumerate(KEYS)}
    return {"name": "Fake Pack", "config_version": "2", "definition_method": "single",
            "audio_file": "click.wav", "definitions": defs} | over


def _audio(sr: int = SR) -> bytes:
    import io

    x = np.zeros(sr, np.float32)
    rng = np.random.default_rng(1)
    for i in range(len(KEYS) * 2):
        a = int((i * 100 + 12) * sr / 1000)
        x[a : a + 1000] = rng.uniform(-1, 1, 1000) * np.exp(-np.arange(1000) / 200) * 0.02
    buf = io.BytesIO()
    sf.write(buf, x, sr, format="WAV")
    return buf.getvalue()


def _folder(root, cfg=None, audio=None, sub="fake"):
    d = root / sub
    d.mkdir(parents=True)
    cfg = cfg or _cfg()
    (d / "config.json").write_text(json.dumps(cfg))
    (d / cfg.get("audio_file", "click.wav")).write_bytes(_audio() if audio is None else audio)
    return d


def _zip(path, files: dict):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return path


def _leftovers(home):
    root = config.user_packs_dir()
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def test_zip_import_makes_a_normalized_switch_listed_everywhere(home, capsys):
    z = _zip(home / "dl.zip", {"fake/config.json": json.dumps(_cfg()), "fake/click.wav": _audio(),
                               "fake/run.sh": "rm -rf ~", "fake/icon.png": b"\x89PNG"})
    pid, warnings = import_pack(z)
    assert pid == "Fake-Pack" and "missing" in warnings[0]
    assert sorted(p.name for p in (config.user_packs_dir() / pid).iterdir()) == ["config.json", "sound.wav"]
    assert Build(switch=pid).validated().pack == str(config.user_packs_dir() / pid)
    bank = Voicebank(Build(switch=pid), 48000)
    assert normalize_gain(bank.pack.samples, bank.pack.sr, bank.pack.cfg) == pytest.approx(1.0)
    click = bank.get("KeyA", True)
    assert click is not None and np.abs(click).max() > TARGET_LOUDNESS
    assert main(["list", "--json"]) == 0
    switches = {s["id"]: s["description"] for s in json.loads(capsys.readouterr().out)["switch"]}
    assert switches[pid] == "Fake Pack (imported)" and set(BUILTIN_SWITCHES) < set(switches)


def test_folder_import_names_collisions_and_preview(home, capsys, monkeypatch):
    d = _folder(home / "src")
    assert main(["import", str(d), "--name", "mine"]) == 0
    assert "imported as switch 'mine'" in capsys.readouterr().out
    for name, why in (("MXBLUE", "built-in"), ("MINE", "already imported"), ("../x", "invalid name")):
        with pytest.raises(PackError, match=why):
            import_pack(d, name)
    played = []
    fake = types.SimpleNamespace(play=lambda clip, sr, blocking: played.append(clip))
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    assert main(["try", "mine"]) == 0 and np.abs(played[0]).max() > 0
    assert _leftovers(home) == ["mine"]


@pytest.mark.parametrize("cfg, why", [
    (_cfg(definition_method="multi"), "'multi' packs"),
    ({k: v for k, v in _cfg().items() if k != "config_version"} | {"defines": {}}, "Mechvibes 1"),
    (_cfg(definitions={"Space": {"timing": [[0, 50], [50, 90]]}}), "no sound for KeyA"),
    (_cfg(definitions={"KeyA": {"timing": [[50, 10]]}}), "timing must be"),
    (_cfg(audio_file="click.exe"), "supported types"),
    (_cfg(audio_file="../../outside.wav"), "outside the pack"),
    (_cfg(definitions={"KeyA": {"timing": [[90000, 90050]]}}), "past the end"),
])
def test_unsupported_packs_are_rejected_with_a_reason(home, cfg, why):
    z = _zip(home / "p.zip", {"config.json": json.dumps(cfg), "click.wav": _audio(), "click.exe": b"MZ"})
    with pytest.raises(PackError, match=why):
        import_pack(z)
    assert _leftovers(home) == []


def test_undecodable_audio_is_rejected(home):
    d = _folder(home / "src", cfg=_cfg(audio_file="click.ogg"), audio=b"OggS" + b"\0" * 4000)
    with pytest.raises(PackError, match="cannot decode the audio file 'click.ogg'"):
        import_pack(d)
    assert _leftovers(home) == []


def test_malicious_zip_names_are_never_used_as_paths(home):
    outside = home / "evil.wav"
    z = _zip(home / "slip.zip", {"../evil.wav": _audio(), "/tmp/evil.wav": _audio(),
                                 "config.json": json.dumps(_cfg(audio_file="../evil.wav"))})
    with pytest.raises(PackError, match="outside the pack"):
        import_pack(z)
    z = _zip(home / "slip2.zip", {"../evil.wav": _audio(), "config.json": json.dumps(_cfg()),
                                  "click.wav": _audio()})
    pid, _ = import_pack(z)
    assert not outside.exists() and _leftovers(home) == [pid]


def test_zip_bomb_is_refused_before_inflating(home):
    big = _zip(home / "bomb.zip", {"config.json": json.dumps(_cfg()), "click.wav": b"\0" * (MAX_AUDIO_BYTES + 1)})
    assert big.stat().st_size < 1 << 20
    with pytest.raises(PackError, match="larger than"):
        import_pack(big)
    junk = home / "junk.zip"
    junk.write_bytes(b"PK junk")
    with pytest.raises(PackError, match="not a readable zip"):
        import_pack(junk)
    assert _leftovers(home) == []


def test_folder_symlink_out_of_the_pack_is_refused(home):
    secret = home / "secret.wav"
    secret.write_bytes(_audio())
    d = _folder(home / "src", cfg=_cfg(audio_file="link.wav"))
    (d / "link.wav").unlink()
    try:
        (d / "link.wav").symlink_to(secret)
    except OSError:
        pytest.skip("creating symlinks needs Developer Mode or admin rights on Windows")
    with pytest.raises(PackError, match="not a file inside"):
        import_pack(d)


def test_remove_refuses_builtin_and_in_use(home, capsys):
    pid, _ = import_pack(_folder(home / "src"))
    assert main(["set", "switch", pid]) == 0
    assert main(["remove", pid]) == 1 and "in use" in capsys.readouterr().err
    assert main(["remove", "mxBlue"]) == 1 and "built-in" in capsys.readouterr().err
    assert main(["set", "switch", "mxBlue"]) == 0
    assert main(["remove", pid]) == 0 and pid not in SWITCHES and _leftovers(home) == []
    with pytest.raises(PackError, match="no imported pack"):
        remove(pid)


def test_user_packs_dir_follows_the_platform(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WINDOWS", False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "d"))
    assert config.user_packs_dir() == tmp_path / "d" / "keysound" / "packs"
    monkeypatch.setattr(config, "WINDOWS", True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert config.user_packs_dir() == tmp_path / "Local" / "keysound" / "packs"


@pytest.mark.parametrize("rate, cap", [(384000, None), (SR, 1000)])
def test_audio_too_big_once_decoded_is_refused_before_decoding(home, monkeypatch, rate, cap):
    if cap:
        monkeypatch.setattr(userpacks, "MAX_DECODED_BYTES", cap)
    monkeypatch.setattr(userpacks, "Pack", lambda *a: pytest.fail("decoded anyway"))
    with pytest.raises(PackError, match="once decoded"):
        import_pack(_folder(home / "src", audio=_audio(rate)))
    assert _leftovers(home) == []


def test_long_spans_and_huge_key_tables_are_refused(home):
    long = _cfg(definitions={"KeyA": {"timing": [[0, 2500]]}})
    many = _cfg(definitions={f"K{i}": {"timing": [[10, 70]]} for i in range(MAX_KEYS)} | _cfg()["definitions"])
    for cfg, why in ((long, "at most 2000 ms"), (many, f"at most {MAX_KEYS}")):
        with pytest.raises(PackError, match=why):
            import_pack(_zip(home / "p.zip", {"config.json": json.dumps(cfg), "click.wav": _audio()}))


def test_keys_with_empty_timing_fall_back_to_keya(home):
    cfg = _cfg()
    cfg["definitions"]["Space"]["timing"] = []
    pid, warnings = import_pack(_folder(home / "src", cfg=cfg))
    saved = json.loads((config.user_packs_dir() / pid / "config.json").read_text())
    assert "Space" not in saved["definitions"] and warnings[0].startswith("102 of the 104")
    assert slice_for(saved, "Space", True) == slice_for(saved, "KeyA", True)


def _core_on(pid: str) -> Core:
    config.save(config.Settings(build=Build(switch=pid)))
    return Core()


def test_running_daemon_takes_a_new_pack_without_restart(home):
    core = Core()
    pid, _ = import_pack(_folder(home / "src"))
    config.save(config.Settings(build=Build(switch=pid), mouse_switch="topre"))
    assert core.reload() is None
    assert core.engine.build.switch == pid and core.state()["switch"] == pid


def test_pack_broken_after_import_keeps_the_daemon_on_the_old_switch(home):
    core = Core()
    pid, _ = import_pack(_folder(home / "src"))
    (config.user_packs_dir() / pid / "sound.wav").write_bytes(b"garbage")
    config.save(config.Settings(build=Build(switch=pid)))
    assert "cannot load the pack" in (core.reload() or "")
    assert core.engine.build.switch == "mxBrown" and core.settings.build.switch == "mxBrown"


def test_reload_survives_the_current_pack_breaking(home):
    pid, _ = import_pack(_folder(home / "src"))
    core = _core_on(pid)
    bank = core.engine._bank
    (config.user_packs_dir() / pid / "sound.wav").write_bytes(b"garbage")
    config.save(config.Settings(build=Build(switch=pid, volume=1.5), mouse_switch="topre"))
    assert "cannot load the pack" in (core.reload() or "")
    assert core.engine._bank is bank and core.engine._mouse_bank is None and core.settings.build.volume == 0.6
