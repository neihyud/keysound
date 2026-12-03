"""config.toml ↔ Settings, and where keysound keeps its files on each platform."""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .tone import MOUSE_GAIN, MOUSE_SOUND, MOUSE_SOUNDS, SWITCHES, Build, Sculpt

WINDOWS = sys.platform == "win32"


@dataclass(frozen=True)
class Settings:
    build: Build = field(default_factory=Build)
    notify: bool = True
    only_headphones: bool = False
    headphone_sinks: tuple[str, ...] = ()  # sink names to treat as headphones (`keysound outputs`)
    ignore_keyboards: tuple[str, ...] = ()  # device-name globs to stay silent for (`keysound keyboards`)
    mouse: bool = False
    soften_fast: bool = True
    mouse_sound: str = MOUSE_SOUND  # which key of the pack a mouse click plays
    mouse_volume: float = MOUSE_GAIN  # relative to the keyboard volume, 0..2
    mouse_switch: str = ""  # "" = the keyboard's switch

    def validated(self) -> Settings:
        if self.mouse_sound not in MOUSE_SOUNDS:
            raise ValueError(f"unknown mouse_sound {self.mouse_sound!r}; choose one of {', '.join(MOUSE_SOUNDS)}")
        if self.mouse_switch and self.mouse_switch not in SWITCHES:
            raise ValueError(f"unknown mouse_switch {self.mouse_switch!r}; choose one of {', '.join(SWITCHES)} "
                             "or '' for the keyboard's switch")
        return replace(self, build=self.build.validated(), mouse_volume=max(0.0, min(2.0, float(self.mouse_volume))))


def unsupported() -> tuple[str, ...]:
    """Settings this platform cannot honour."""
    return ("only_headphones", "headphone_sinks", "ignore_keyboards") if WINDOWS else ()


def _windows_dir(var: str, fallback: str) -> Path:
    return Path(os.environ.get(var) or str(Path.home() / "AppData" / fallback)) / "keysound"


def config_path() -> Path:
    if WINDOWS:
        return _windows_dir("APPDATA", "Roaming") / "config.toml"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "keysound" / "config.toml"


def runtime_dir() -> Path:
    if WINDOWS:
        return _windows_dir("LOCALAPPDATA", "Local")
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/keysound-{os.getuid()}")


def state_path() -> Path:
    if WINDOWS:
        return _windows_dir("LOCALAPPDATA", "Local") / "state.json"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "keysound" / "state.json"


def _str_list(d: dict, key: str) -> tuple[str, ...]:
    v = d.get(key, [])
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError(f"{key} must be a list of strings")
    return tuple(v)


def from_dict(d: dict) -> Settings:
    sculpt = Sculpt(**{k: float(v) for k, v in d.get("sculpt", {}).items() if k in Sculpt.__dataclass_fields__})
    known = {k: v for k, v in d.items() if k in Build.__dataclass_fields__ and k != "sculpt"}
    return Settings(
        build=Build(**known, sculpt=sculpt),
        notify=bool(d.get("notify", True)),
        only_headphones=bool(d.get("only_headphones", False)),
        headphone_sinks=_str_list(d, "headphone_sinks"),
        ignore_keyboards=_str_list(d, "ignore_keyboards"),
        mouse=bool(d.get("mouse", False)),
        soften_fast=bool(d.get("soften_fast", True)),
        mouse_sound=str(d.get("mouse_sound", MOUSE_SOUND)),
        mouse_volume=float(d.get("mouse_volume", MOUSE_GAIN)),
        mouse_switch=str(d.get("mouse_switch", "")),
    ).validated()


def _fmt(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_fmt(x) for x in v) + "]"
    return repr(v)


def to_toml(s: Settings) -> str:
    d = asdict(s.build)
    sculpt = d.pop("sculpt")
    lines = ["# keysound: `keysound list` shows the options. Save, then `keysound reload`.", ""]
    lines += [f"{k} = {_fmt(v)}" for k, v in d.items()]
    lines += [
        f"notify = {_fmt(s.notify)}",
        "",
        "# Play only while the default output is headphones (jack, Bluetooth or USB headset).",
        "# Unknown outputs count as speakers. `keysound outputs` shows how each sink is judged.",
        f"only_headphones = {_fmt(s.only_headphones)}",
        "# Extra sink names to treat as headphones, e.g. a virtual sink that ends in your earbuds.",
        f"headphone_sinks = {_fmt(s.headphone_sinks)}",
        "",
        "# Keyboards to stay silent for, as glob patterns on the device name (`keysound keyboards`).",
        f"ignore_keyboards = {_fmt(s.ignore_keyboards)}",
        "# Soft click on left/right/middle mouse button presses (mice obey ignore_keyboards too).",
        f"mouse = {_fmt(s.mouse)}",
        "# The click: which key of the pack it plays, its volume relative to the keys (0..2),",
        '# and a switch of its own ("" = the keyboard\'s switch).',
        f"mouse_sound = {_fmt(s.mouse_sound)}",
        f"mouse_volume = {_fmt(s.mouse_volume)}",
        f"mouse_switch = {_fmt(s.mouse_switch)}",
        "# Turn keystrokes down a few dB while typing fast, back to normal when typing slows.",
        f"soften_fast = {_fmt(s.soften_fast)}",
        "",
        "[sculpt]  # each -1..1",
    ]
    lines += [f"{k} = {_fmt(v)}" for k, v in sculpt.items()]
    return "\n".join(lines) + "\n"


def load(path: Path | None = None) -> Settings:
    """Writes the defaults on first run."""
    path = path or config_path()
    if not path.exists():
        save(Settings(), path)
    return from_dict(tomllib.loads(path.read_text(encoding="utf-8")))


def save(s: Settings, path: Path | None = None) -> None:
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(to_toml(s), encoding="utf-8")
    tmp.replace(path)
