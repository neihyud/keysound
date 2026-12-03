"""~/.config/keysound/config.toml ↔ Settings."""

from __future__ import annotations

import os
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .tone import Build, Sculpt


@dataclass(frozen=True)
class Settings:
    build: Build = field(default_factory=Build)
    notify: bool = True
    only_headphones: bool = False
    headphone_sinks: tuple[str, ...] = ()  # sink names to treat as headphones (`keysound outputs`)
    ignore_keyboards: tuple[str, ...] = ()  # device-name globs to stay silent for (`keysound keyboards`)
    mouse: bool = False
    soften_fast: bool = True


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "keysound" / "config.toml"


def runtime_dir() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/keysound-{os.getuid()}")


def state_path() -> Path:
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
        build=Build(**known, sculpt=sculpt).validated(),
        notify=bool(d.get("notify", True)),
        only_headphones=bool(d.get("only_headphones", False)),
        headphone_sinks=_str_list(d, "headphone_sinks"),
        ignore_keyboards=_str_list(d, "ignore_keyboards"),
        mouse=bool(d.get("mouse", False)),
        soften_fast=bool(d.get("soften_fast", True)),
    )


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
    return from_dict(tomllib.loads(path.read_text()))


def save(s: Settings, path: Path | None = None) -> None:
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(to_toml(s))
    tmp.replace(path)
