"""`keysound import` / `keysound remove`: Mechvibes packs from a zip or a folder into config.user_packs_dir().
Downloads are untrusted: only config.json and the one audio file it names are read, with size caps,
and they are written under names chosen here, so nothing in the archive picks a path."""

from __future__ import annotations

import json
import math
import posixpath
import re
import shutil
import tempfile
import zipfile
import zlib
from pathlib import Path

from . import config
from .engine import PACKS_DIR, Pack
from .tone import SWITCHES

MAX_CONFIG_BYTES = 1 << 20
MAX_AUDIO_BYTES = 32 << 20
MAX_ENTRIES = 4096
MAX_SECONDS = 900
MAX_RATE = 192000
MAX_DECODED_BYTES = 256 << 20
MAX_KEYS = 512
MAX_SPAN_MS = 2000
AUDIO_TYPES = (".ogg", ".wav", ".flac", ".mp3")
REFERENCE = "mxBrown"
KEEP = ("id", "name", "author", "config_version", "definition_method", "definitions")


class PackError(ValueError):
    pass


def _too_big(name: str, limit: int) -> PackError:
    return PackError(f"{name} is larger than {limit >> 20} MB")


class _Zip:
    def __init__(self, path: Path):
        try:
            self.zf = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as e:
            raise PackError(f"{path} is not a readable zip file ({e})") from None
        infos = self.zf.infolist()
        if len(infos) > MAX_ENTRIES:
            self.zf.close()
            raise PackError(f"{path} has more than {MAX_ENTRIES} entries")
        self.files = {i.filename: i for i in infos if not i.is_dir()}

    def names(self) -> list[str]:
        return list(self.files)

    def read(self, name: str, limit: int) -> bytes:
        info = self.files.get(name)
        if info is None:
            raise PackError(f"{name} is not in the archive")
        if info.file_size > limit:
            raise _too_big(name, limit)
        try:
            with self.zf.open(info) as f:
                data = f.read(limit + 1)
        except (RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error, EOFError, OSError) as e:
            raise PackError(f"cannot read {name} from the archive: {e}") from None
        if len(data) > limit:
            raise _too_big(name, limit)
        return data

    def close(self) -> None:
        self.zf.close()


class _Dir:
    def __init__(self, path: Path):
        self.root = path.resolve()

    def names(self) -> list[str]:
        out = []
        for p in self.root.iterdir():
            if p.is_dir():
                out += [f"{p.name}/{q.name}" for q in p.iterdir() if q.is_file()]
            elif p.is_file():
                out.append(p.name)
        return out

    def read(self, name: str, limit: int) -> bytes:
        p = (self.root / name).resolve()
        if not p.is_relative_to(self.root) or not p.is_file():
            raise PackError(f"{name} is not a file inside {self.root}")
        with p.open("rb") as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            raise _too_big(name, limit)
        return data

    def close(self) -> None:
        pass


def _find_config(names: list[str]) -> str:
    found = [n for n in names if posixpath.basename(n) == "config.json" and n.count("/") <= 1
             and not n.startswith("__MACOSX/")]
    top = [n for n in found if "/" not in n]
    if len(top) == 1:
        return top[0]
    if not found:
        raise PackError("no config.json at the top level or one folder down; is this a Mechvibes pack?")
    if len(found) > 1:
        raise PackError(f"found {len(found)} packs (config.json files); import one at a time")
    return found[0]


def _span(t) -> bool:
    return (isinstance(t, list) and len(t) == 2
            and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in t)
            and 0 <= t[0] < t[1] <= t[0] + MAX_SPAN_MS)


def _check_config(cfg) -> None:
    if not isinstance(cfg, dict):
        raise PackError("config.json is not a JSON object")
    version = cfg.get("config_version")
    if str(version) != "2":
        what = "has no config_version (a Mechvibes 1 pack)" if version is None else f"is config_version {version!r}"
        raise PackError(f"the pack {what}; only Mechvibes version 2 packs are supported")
    method = cfg.get("definition_method")
    if method != "single":
        extra = " ('multi' packs, one audio file per key, are not)" if method == "multi" else ""
        raise PackError(f"definition_method {method!r}: only 'single' packs (one audio file with per-key timings) "
                        f"are supported{extra}")
    defs = cfg.get("definitions")
    if not isinstance(defs, dict) or not defs:
        raise PackError("config.json has no key definitions")
    if len(defs) > MAX_KEYS:
        raise PackError(f"config.json defines {len(defs)} keys; at most {MAX_KEYS} are accepted")
    for key, d in defs.items():
        timing = d.get("timing") if isinstance(d, dict) else None
        if not (isinstance(timing, list) and len(timing) <= 2 and all(_span(t) for t in timing)):
            raise PackError(f"key {key!r}: timing must be a list of up to two [start_ms, end_ms] pairs, "
                            f"each at most {MAX_SPAN_MS} ms long")
    if not (defs.get("KeyA") or {}).get("timing"):
        raise PackError("the pack has no sound for KeyA, which keysound plays for keys a pack lacks")


def _pack_id(name: str | None, cfg: dict, src: Path, root: Path) -> str:
    if name is not None:
        if not config.PACK_ID.fullmatch(name):
            raise PackError(f"invalid name {name!r}: 1-32 letters, digits, '-' or '_', starting with a letter or digit")
        pid = name
    else:
        guesses = [cfg["name"]] if isinstance(cfg.get("name"), str) else []
        slugs = [re.sub(r"[^A-Za-z0-9_-]+", "-", g).strip("-_")[:32].strip("-_") for g in [*guesses, src.stem]]
        pid = next((s for s in slugs if config.PACK_ID.fullmatch(s)), "")
        if not pid:
            raise PackError("cannot make a switch name from this pack; pass one with --name")
    if config.is_builtin(pid):
        raise PackError(f"{pid!r} is a built-in switch; choose another name with --name")
    if root.is_dir() and any(p.name.lower() == pid.lower() for p in root.iterdir()):
        raise PackError(f"{pid!r} is already imported; `keysound remove {pid}` first or choose another --name")
    return pid


def _check_audio(path: Path, audio: str, defs: dict) -> list[str]:
    import soundfile as sf

    try:
        info = sf.info(path)
        if info.frames / info.samplerate > MAX_SECONDS or not 1 <= info.channels <= 8:
            raise PackError(f"{audio}: longer than {MAX_SECONDS // 60} minutes or an odd channel count")
        if info.samplerate > MAX_RATE or info.frames * info.channels * 4 > MAX_DECODED_BYTES:
            raise PackError(f"{audio}: sample rate above {MAX_RATE} Hz or over {MAX_DECODED_BYTES >> 20} MB "
                            "once decoded")
        pack = Pack(path.parent.name, path.parent.parent)
    except (RuntimeError, sf.SoundFileError, ZeroDivisionError) as e:
        raise PackError(f"cannot decode the audio file {audio!r}: {e}") from None
    end_ms = len(pack.samples) / pack.sr * 1000
    if defs["KeyA"]["timing"][0][0] >= end_ms:
        raise PackError(f"timings point past the end of the audio file ({end_ms / 1000:.1f} s long)")
    past = sorted(k for k, d in defs.items() if any(t[0] >= end_ms for t in d["timing"]))
    return [f"{len(past)} key(s) point past the end of the audio and stay silent: {', '.join(past[:5])}"] if past else []


def import_pack(src: Path, name: str | None = None) -> tuple[str, list[str]]:
    """Validate and install one pack; returns the new switch id and warnings for the user."""
    if src.is_dir():
        source = _Dir(src)
    elif src.is_file():
        source = _Zip(src)
    else:
        raise PackError(f"{src}: no such file or folder")
    try:
        cfg_name = _find_config(source.names())
        try:
            cfg = json.loads(source.read(cfg_name, MAX_CONFIG_BYTES))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise PackError(f"config.json is not valid JSON: {e}") from None
        _check_config(cfg)
        cfg["definitions"] = {k: d for k, d in cfg["definitions"].items() if d["timing"]}
        audio = cfg.get("audio_file")
        ext = posixpath.splitext(audio)[1].lower() if isinstance(audio, str) else ""
        if ext not in AUDIO_TYPES:
            raise PackError(f"audio_file {audio!r}: supported types are {', '.join(AUDIO_TYPES)}")
        rel = posixpath.normpath(posixpath.join(posixpath.dirname(cfg_name), audio))
        if rel == ".." or rel.startswith(("../", "/")):
            raise PackError(f"audio_file {audio!r} points outside the pack")
        data = source.read(rel, MAX_AUDIO_BYTES)
    finally:
        source.close()

    root = config.user_packs_dir()
    pid = _pack_id(name, cfg, src, root)
    root.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".import-", dir=root))
    try:
        (stage / f"sound{ext}").write_bytes(data)
        kept = {k: cfg[k] for k in KEEP if k in cfg} | {"audio_file": f"sound{ext}"}
        (stage / "config.json").write_text(json.dumps(kept, indent=1) + "\n", encoding="utf-8")
        warnings = _check_audio(stage / f"sound{ext}", audio, cfg["definitions"])
        stage.rename(root / pid)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    ref = json.loads((PACKS_DIR / SWITCHES[REFERENCE][0] / "config.json").read_text(encoding="utf-8"))["definitions"]
    missing = sorted(k for k in ref if not (cfg["definitions"].get(k) or {}).get("timing"))
    if missing:
        warnings.insert(0, f"{len(missing)} of the {len(ref)} keys the built-in packs have are missing and play "
                           f"the KeyA sound: {', '.join(missing[:5])}{', ...' if len(missing) > 5 else ''}")
    config.register_user_packs()
    return pid, warnings


def remove(pid: str) -> None:
    st = config.load()
    if config.is_builtin(pid):
        raise PackError(f"{pid!r} is a built-in switch; only imported packs can be removed")
    if pid not in SWITCHES:
        raise PackError(f"no imported pack {pid!r}; `keysound list` marks imported switches")
    if pid in (st.build.switch, st.mouse_switch):
        raise PackError(f"{pid!r} is in use; pick another first, e.g. `keysound set switch {REFERENCE}`")
    shutil.rmtree(config.user_packs_dir() / pid)
    config.register_user_packs()
