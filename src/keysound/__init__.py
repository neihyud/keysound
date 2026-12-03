"""keysound: mechanical keyboard sounds for every app, on Linux (evdev) and Windows (low-level hooks)."""

from __future__ import annotations

import os

# One audio click needs no BLAS thread pool; without this numpy spins one up per core.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

import argparse
import io
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path

from . import config, control
from .tone import CASES, FOAMS, MOUSE_SOUNDS, SWITCHES, Sculpt

SETTABLE = ["switch", "case", "foam", "lube", "volume", "pitch", "brightness", "depth", "notify",
            "only_headphones", "headphone_sinks", "ignore_keyboards", "mouse",
            "soften_fast", "mouse_sound", "mouse_volume", "mouse_switch"]


def _err(msg: str, code: int = 1) -> int:
    print(msg, file=sys.stderr)
    return code


def _flag(value: str) -> bool:
    v = value.lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"expected on/off, got {value!r}")


def _volume(old: float, value: str) -> float:
    """"+0.05" / "-0.05" are relative, for scroll bindings."""
    return round(old + float(value) if value[:1] in "+-" else float(value), 2)


def _apply(st: config.Settings, key: str, value: str) -> config.Settings:
    b = st.build
    if key in ("pitch", "brightness", "depth"):
        b = replace(b, sculpt=replace(b.sculpt, **{key: float(value)}))
    elif key == "lube":
        b = replace(b, lube=int(value))
    elif key == "volume":
        b = replace(b, volume=_volume(b.volume, value))
    elif key == "mouse_volume":
        st = replace(st, mouse_volume=_volume(st.mouse_volume, value))
    elif key in ("mouse_sound", "mouse_switch"):
        st = replace(st, **{key: value})
    elif key in ("switch", "case", "foam"):
        b = replace(b, **{key: value})
    elif key in ("notify", "only_headphones", "mouse", "soften_fast"):
        st = replace(st, **{key: _flag(value)})
    elif key in ("headphone_sinks", "ignore_keyboards"):
        st = replace(st, **{key: tuple(x.strip() for x in value.split(",") if x.strip())})
    else:
        raise ValueError(f"unknown setting {key!r}")
    st = replace(st, build=b).validated()
    if key in config.unsupported() and getattr(st, key):
        raise ValueError(f"{key} is not supported on this platform")
    return st


def _save_and_apply(st: config.Settings, what: str) -> int:
    config.save(st)
    try:
        r = control.request("reload")
    except control.NotRunning:
        print(f"{what} (saved; daemon not running)")
        return 0
    if not r.get("ok"):
        return _err(f"saved, but the daemon rejected it: {r.get('error')}")
    print(what)
    return 0


def _describe(s: dict) -> str:
    if not s.get("running"):
        return "keysound is not running"
    if s["muted"]:
        state = "muted"
    elif not s["allowed"]:
        state = "silent (output is not headphones)"
    else:
        state = "playing"
    lines = [f"{state} · {s['switch']} · {s['case']} · {s['foam']} · lube {s['lube']} · volume {s['volume']:.2f}"]
    if s["only_headphones"] and s.get("output"):
        o = s["output"]
        lines.append(f"output: {o['sink']} → {'headphones' if o['headphones'] else 'speakers'} ({o['why']})")
    lines.append("keyboards: " + (", ".join(s["keyboards"]) or "none"))
    if "mouse" in s:
        click = ""
        if "mouse_sound" in s:
            click = f"{s['mouse_sound']} · volume {s['mouse_volume']:.2f} · {s['mouse_switch'] or 'same switch'} · "
        lines.append("mouse: " + ("on · " + click + (", ".join(s["mice"]) or "no mouse found") if s["mouse"] else "off"))
    if "soften_fast" in s:
        lines.append("soften fast typing: " + ("on" if s["soften_fast"] else "off"))
    if s.get("unsupported"):
        lines.append("not available on this platform (ignored): " + ", ".join(s["unsupported"]))
    return "\n".join(lines)


def _try(switch: str | None, case: str | None, foam: str | None, force: bool) -> int:
    """Preview a build without saving it. Plays through its own short-lived stream."""
    from . import output
    from .engine import demo_clip

    st = config.load()
    b = st.build
    b = replace(b, switch=switch or b.switch, case=case or b.case, foam=foam or b.foam)
    try:
        b = b.validated()
    except ValueError as e:
        return _err(str(e), 2)
    if st.only_headphones and "only_headphones" not in config.unsupported() and not force:
        v = output.current(st.headphone_sinks)
        if not v.headphones:
            return _err(f"not playing: only_headphones is on and {v.sink} is not headphones ({v.why}). "
                        "Use --force to play anyway.")
    import sounddevice as sd

    clip = demo_clip(b)
    sd.play(clip, 48000, blocking=True)
    changed = b != st.build
    print(f"{b.switch} · {b.case} · {b.foam}" + ("   (preview only; keep it with `keysound set`)" if changed else ""))
    return 0


def _outputs() -> int:
    from . import output

    if "only_headphones" in config.unsupported():
        return _err("outputs: only_headphones is not available on this platform")
    st = config.load()
    try:
        default, sinks = output.list_sinks()
    except Exception as e:  # noqa: BLE001 - report any pactl failure to the user
        return _err(f"cannot query PipeWire: {e}")
    for sink in sinks:
        v = output.classify(sink, st.headphone_sinks)
        mark = "*" if sink.get("name") == default else " "
        print(f"{mark} {'headphones' if v.headphones else 'speakers  '}  {v.sink}\n"
              f"      {sink.get('description', '')} · {v.why}")
    print(f"\n* = default output. only_headphones = {'on' if st.only_headphones else 'off'}")
    print("Treat another sink as headphones: keysound set headphone_sinks NAME[,NAME…]")
    return 0


def _keyboards() -> int:
    try:
        r = control.request("keyboards")
    except control.NotRunning as e:
        return _err(str(e))
    for k in r["keyboards"]:
        state = "listening" if k["listening"] else "mouse off" if k.get("off") else "ignored  "
        print(f"{state}  {k['name']}{' [mouse]' if k.get('mouse') else ''}  ({k['path']})")
    print("\nSilence a keyboard or mouse: keysound set ignore_keyboards 'NAME-GLOB[,…]'   e.g. 'libvirtualhid*'")
    print("Mouse clicks: keysound set mouse on|off")
    return 0


def _import(path: str, name: str | None) -> int:
    from .userpacks import import_pack

    try:
        pid, warnings = import_pack(Path(path), name)
    except (ValueError, OSError) as e:
        return _err(f"import failed: {e}")
    for w in warnings:
        print(f"note: {w}", file=sys.stderr)
    print(f"imported as switch {pid!r}: keysound try {pid}   keysound set switch {pid}")
    return 0


def _remove(pid: str) -> int:
    from .userpacks import remove

    try:
        remove(pid)
    except (ValueError, OSError) as e:
        return _err(str(e))
    print(f"removed {pid}")
    return 0


def main(argv: list[str] | None = None) -> int:
    config.register_user_packs()
    p = argparse.ArgumentParser(prog="keysound", description="Mechanical keyboard sounds for every app.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the daemon in the foreground (systemd or a Windows startup entry uses this)")
    s = sub.add_parser("status", help="what the daemon is doing right now")
    s.add_argument("--json", action="store_true")
    sub.add_parser("watch", help="print the state as a JSON line now and on every change (for bars)")
    for name, what in (("toggle", "mute / unmute"), ("mute", "mute"), ("unmute", "unmute"),
                       ("reload", "re-read the config file"), ("stop", "stop the daemon")):
        sub.add_parser(name, help=what)
    lst = sub.add_parser("list", help="available switches, cases and foams")
    lst.add_argument("--json", action="store_true")
    sub.add_parser("outputs", help="audio outputs and whether each counts as headphones")
    sub.add_parser("keyboards", help="keyboards and mice the daemon listens to or ignores")
    t = sub.add_parser("try", help="preview a switch without saving, e.g. `keysound try topre --case wood`")
    t.add_argument("switch", nargs="?", choices=list(SWITCHES))
    t.add_argument("--case", choices=CASES)
    t.add_argument("--foam", choices=FOAMS)
    t.add_argument("--force", action="store_true", help="play even if only_headphones would block it")
    s = sub.add_parser("set", help="change one setting and apply it, e.g. `keysound set switch mxBlue`")
    s.add_argument("key", choices=SETTABLE)
    s.add_argument("value")
    i = sub.add_parser("import", help="add a Mechvibes pack (zip or folder) as a new switch")
    i.add_argument("path")
    i.add_argument("--name", help="switch name (default: from the pack's name)")
    r = sub.add_parser("remove", help="delete a pack added with `keysound import`")
    r.add_argument("switch")
    c = sub.add_parser("cycle", help="move to the next switch (for a bar click or key binding)")
    c.add_argument("what", choices=["switch"])
    c.add_argument("--back", action="store_true")
    a = p.parse_args(argv)
    if config.WINDOWS and isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")  # a redirected stdout uses the ANSI code page

    if a.cmd == "run":
        log_file = None
        if sys.stderr is None:  # pythonw on Windows has no console
            log_file = config.runtime_dir() / "keysound.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s" if log_file else
                            "%(levelname)s %(message)s", filename=log_file, encoding="utf-8")
        from .core import AlreadyRunning

        if config.WINDOWS:
            from .windows import WinDaemon as Daemon
        else:
            from .daemon import Daemon
        try:
            Daemon().run()
        except AlreadyRunning as e:
            return _err(str(e))
        return 0
    if a.cmd == "status":
        try:
            st = control.request("status")
        except control.NotRunning:
            st = {"running": False}
        print(json.dumps(st) if a.json else _describe(st))
        return 0 if st.get("running") else 3
    if a.cmd == "watch":
        try:
            for st in control.watch():
                print(json.dumps(st), flush=True)
        except (KeyboardInterrupt, BrokenPipeError):
            pass
        return 0
    if a.cmd in ("toggle", "mute", "unmute", "reload", "stop"):
        try:
            r = control.request(a.cmd)
        except control.NotRunning as e:
            return _err(str(e))
        if not r.get("ok"):
            return _err(r.get("error") or "failed")
        if a.cmd != "stop":
            print(_describe(r))
        return 0
    if a.cmd == "list":
        cur = config.load().build
        if a.json:
            print(json.dumps({"switch": [{"id": k, "description": d} for k, (_, d) in SWITCHES.items()],
                              "case": list(CASES), "foam": list(FOAMS), "mouse_sound": list(MOUSE_SOUNDS)}))
            return 0
        print("switch:")
        for k, (_, desc) in SWITCHES.items():
            print(f"  {'*' if k == cur.switch else ' '} {k:<8} {desc}")
        print(f"case:   {', '.join(CASES)}\nfoam:   {', '.join(FOAMS)}")
        print(f"mouse_sound: {', '.join(MOUSE_SOUNDS)}   mouse_volume: 0..2   mouse_switch: a switch, or ''")
        print(f"lube: 0..3   volume: 0..2   {', '.join(Sculpt.__dataclass_fields__)}: -1..1")
        print("Preview without saving: keysound try SWITCH [--case CASE] [--foam FOAM]")
        print("Add a Mechvibes pack: keysound import FILE.zip|FOLDER [--name NAME]; delete it: keysound remove NAME")
        return 0
    if a.cmd == "outputs":
        return _outputs()
    if a.cmd == "keyboards":
        return _keyboards()
    if a.cmd == "try":
        return _try(a.switch, a.case, a.foam, a.force)
    if a.cmd == "set":
        try:
            st = _apply(config.load(), a.key, a.value)
        except ValueError as e:
            return _err(str(e), 2)
        return _save_and_apply(st, f"{a.key} = {a.value}")
    if a.cmd == "import":
        return _import(a.path, a.name)
    if a.cmd == "remove":
        return _remove(a.switch)
    if a.cmd == "cycle":
        st = config.load()
        ids = list(SWITCHES)
        nxt = ids[(ids.index(st.build.switch) + (-1 if a.back else 1)) % len(ids)]
        return _save_and_apply(replace(st, build=replace(st.build, switch=nxt)), f"switch = {nxt}")
    return 2

