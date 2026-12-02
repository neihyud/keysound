"""Is the default audio output a pair of headphones? Asks PipeWire (pulse API) via `pactl`."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass

log = logging.getLogger("keysound")

HEAD_FORM_FACTORS = {"headphone", "headset", "handset", "hands-free"}
HEAD_PORT_TYPES = {"headphones", "headset", "handset"}


@dataclass(frozen=True)
class Verdict:
    headphones: bool
    sink: str
    why: str


def classify(sink: dict, extra: list[str] | tuple[str, ...] = ()) -> Verdict:
    """Decide from one entry of `pactl -f json list sinks`. Unknown means speakers: playing
    out loud by mistake in public is worse than staying silent by mistake."""
    name = sink.get("name", "?")
    props = sink.get("properties") or {}
    if name in extra:
        return Verdict(True, name, "listed in headphone_sinks")
    ff = (props.get("device.form_factor") or "").lower()
    if ff in HEAD_FORM_FACTORS:
        return Verdict(True, name, f"form factor {ff}")
    active = sink.get("active_port")
    port = next((p for p in sink.get("ports") or [] if p.get("name") == active), None)
    if port:
        ptype = (port.get("type") or "").lower()
        looks_head = ptype in HEAD_PORT_TYPES or any(w in (active or "").lower() for w in ("headphone", "headset"))
        if looks_head and port.get("availability") != "not available":
            return Verdict(True, name, f"port {active}")
        if looks_head:
            return Verdict(False, name, f"port {active} is unplugged")
        return Verdict(False, name, f"port {active} ({ptype or 'unknown type'})")
    return Verdict(False, name, f"no port or form factor info{f' ({ff})' if ff else ''}")


def _pactl(*args: str) -> str:
    return subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=3, check=True).stdout


def list_sinks() -> tuple[str, list[dict]]:
    """(default sink name, all sinks)."""
    return _pactl("get-default-sink").strip(), json.loads(_pactl("-f", "json", "list", "sinks"))


def current(extra: list[str] | tuple[str, ...] = ()) -> Verdict:
    try:
        default, sinks = list_sinks()
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as e:
        return Verdict(False, "?", f"cannot query PipeWire: {e}")
    sink = next((s for s in sinks if s.get("name") == default), None)
    if sink is None:
        return Verdict(False, default, "default sink not found")
    return classify(sink, extra)


class Watcher:
    """`pactl subscribe` as a pipe the daemon's selector can wait on. Any sink, card or server
    (default-sink) event marks the verdict stale; the daemon re-checks once per loop pass."""

    def __init__(self):
        self.proc: subprocess.Popen | None = None

    def start(self) -> int | None:
        if not shutil.which("pactl"):
            log.warning("pactl not found; cannot watch audio output changes")
            return None
        self.proc = subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert self.proc.stdout is not None
        os.set_blocking(self.proc.stdout.fileno(), False)
        return self.proc.stdout.fileno()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def fileno(self) -> int | None:
        return self.proc.stdout.fileno() if self.proc is not None and self.proc.stdout is not None else None

    def drain(self) -> bool | None:
        """Read what's buffered; True if any of it may change the verdict, None once pactl exited."""
        fd = self.fileno()
        if fd is None:
            return None
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return False
        if not data:
            return None
        text = data.decode(errors="replace")
        return any(f"on {kind} " in text for kind in ("sink", "card", "server"))

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            if self.proc.stdout is not None:
                self.proc.stdout.close()
            self.proc = None
