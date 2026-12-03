"""Linux input backend: reads every keyboard (and mouse, if enabled) via evdev. Never grabs
devices, never logs keys.

One thread, one selector: keyboards, the control socket, `pactl subscribe` and a signal
wake-up pipe all feed the same loop (core.Core.run); the audio callback runs on PortAudio's thread."""

from __future__ import annotations

import fnmatch
import logging
import os
import selectors
import time

import evdev
from evdev import ecodes

from . import config, output
from .core import AlreadyRunning, Core, notify
from .keymap import code_for
from .tone import MOUSE_GAIN, MOUSE_SOUND

__all__ = ["MOUSE_GAIN", "MOUSE_SOUND", "AlreadyRunning", "Daemon", "ignored", "is_keyboard", "is_mouse", "notify"]

log = logging.getLogger("keysound")
RESCAN_SECONDS = 3.0
MOUSE_BUTTONS = frozenset({ecodes.BTN_LEFT, ecodes.BTN_RIGHT, ecodes.BTN_MIDDLE})


def is_keyboard(dev: evdev.InputDevice) -> bool:
    keys = dev.capabilities().get(ecodes.EV_KEY, [])
    return ecodes.KEY_A in keys and ecodes.KEY_SPACE in keys


def is_mouse(dev: evdev.InputDevice) -> bool:
    caps = dev.capabilities()
    keys, rel = caps.get(ecodes.EV_KEY, []), caps.get(ecodes.EV_REL, [])
    return (ecodes.BTN_LEFT in keys and ecodes.REL_X in rel and ecodes.REL_Y in rel
            and ecodes.BTN_TOUCH not in keys and ecodes.BTN_TOOL_FINGER not in keys)


def ignored(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


class Daemon(Core):
    def __init__(self):
        super().__init__()
        self.devices: dict[str, evdev.InputDevice] = {}  # path → keyboard we listen to
        self.skipped: dict[str, tuple[int, str]] = {}  # path → (ctime, name): not a keyboard, or ignored
        self.mice: set[str] = set()  # paths in self.devices that are a mouse and not a keyboard
        self.off_mice: dict[str, str] = {}  # path → name: mice skipped while `mouse` is off
        self.watcher = output.Watcher()
        self.watcher_started = False
        self.last_scan = 0.0

    def input_state(self) -> dict:
        return {
            "keyboards": sorted(d.name for p, d in self.devices.items() if p not in self.mice),
            "mice": sorted(self.devices[p].name for p in self.mice),
            "ignored_keyboards": sorted({n for _, n in self.skipped.values() if n}),
        }

    def keyboard_rows(self) -> list[dict]:
        rows = [{"name": d.name, "path": p, "listening": True, "mouse": p in self.mice}
                for p, d in self.devices.items()]
        rows += [{"name": n, "path": p, "listening": False, "mouse": False}
                 for p, (_, n) in self.skipped.items() if n]
        rows += [{"name": n, "path": p, "listening": False, "mouse": True, "off": True}
                 for p, n in self.off_mice.items()]
        return rows

    def reconfigure(self, old: config.Settings, new: config.Settings) -> None:
        if new.ignore_keyboards != old.ignore_keyboards:
            for dev in list(self.devices.values()):
                if ignored(dev.name, new.ignore_keyboards):
                    self.drop(dev, why="now ignoring")
            self.skipped.clear()  # re-evaluate on the next rescan
        if new.mouse != old.mouse:
            if not new.mouse:
                for path in list(self.mice):
                    self.drop(self.devices[path], why="mouse off:")
            self.skipped.clear()
            self.off_mice.clear()
        self.rescan()

    def start_input(self) -> None:
        self.watch_output()
        self.rescan()
        if not self.devices:
            log.warning("no keyboard readable yet; is this user in the 'input' group?")
        self.last_scan = time.monotonic()

    def on_ready(self, data) -> None:
        if data is self.watcher:
            changed = self.watcher.drain()
            if changed is None:  # pactl exited, e.g. PipeWire restarted
                self.unwatch_output()
            elif changed:
                self.output_stale = True
        else:
            self.read(data)

    def every_pass(self) -> None:
        if time.monotonic() - self.last_scan >= RESCAN_SECONDS:
            self.rescan()
            self.watch_output()
            self.last_scan = time.monotonic()

    def stop_input(self) -> None:
        self.unwatch_output()
        for dev in list(self.devices.values()):
            dev.close()

    # ---- keyboards ----
    def rescan(self) -> None:
        present = set(evdev.list_devices())
        for path in list(self.skipped):
            if path not in present:
                del self.skipped[path]
                self.off_mice.pop(path, None)
        for path in present:
            if path in self.devices:
                continue
            try:
                ctime = os.stat(path).st_ctime_ns
            except OSError:
                continue
            if path in self.skipped and self.skipped[path][0] == ctime:
                continue  # same device node as last time; don't reopen it every few seconds
            try:
                dev = evdev.InputDevice(path)
            except OSError:
                continue
            kb = is_keyboard(dev)
            mouse = not kb and is_mouse(dev)
            off = mouse and not self.settings.mouse
            wanted = (kb or mouse) and not off
            if wanted and not ignored(dev.name, self.settings.ignore_keyboards):
                self.devices[path] = dev
                if mouse:
                    self.mice.add(path)
                self.sel.register(dev, selectors.EVENT_READ, dev)
                log.info("listening on %s (%s)", dev.name, path)
            else:
                # Keep ignored devices' names so `keysound keyboards` can list them.
                if wanted:
                    log.info("ignoring %s (%s)", dev.name, path)
                elif off:
                    self.off_mice[path] = dev.name
                self.skipped[path] = (ctime, dev.name if wanted else "")
                dev.close()

    def drop(self, dev: evdev.InputDevice, why: str = "lost") -> None:
        log.info("%s %s (%s)", why, dev.name, dev.path)
        self.devices = {p: d for p, d in self.devices.items() if d is not dev}
        self.mice &= self.devices.keys()
        try:
            self.sel.unregister(dev)
        except (KeyError, ValueError):
            pass
        try:
            dev.close()
        except OSError:
            pass

    def read(self, dev: evdev.InputDevice) -> None:
        try:
            events = list(dev.read())
        except BlockingIOError:
            return
        except OSError:  # unplugged
            self.drop(dev)
            return
        for ev in events:
            if ev.type != ecodes.EV_KEY or ev.value == 2:  # 2 = autorepeat
                continue
            click = ev.code in MOUSE_BUTTONS
            if click and not self.settings.mouse:
                continue
            if not click and (dev.path in self.mice or ecodes.BTN_MOUSE <= ev.code < ecodes.BTN_JOYSTICK):
                continue
            self.key_event(ev.code, ev.value == 1, None if click else code_for(ev.code))

    # ---- audio output policy ----
    def watch_output(self) -> None:
        """(Re)start `pactl subscribe`. Called at startup and on every rescan, so a PipeWire
        restart is picked up within RESCAN_SECONDS without spinning on a dead pipe."""
        if self.watcher.alive():
            return
        self.unwatch_output()
        fd = self.watcher.start()
        if fd is None:
            return
        self.sel.register(fd, selectors.EVENT_READ, self.watcher)
        if self.watcher_started:
            # pactl died before, so PipeWire most likely restarted and took our stream with it.
            self.engine.mixer.reopen("audio server restarted")
        self.watcher_started = True

    def unwatch_output(self) -> None:
        fd = self.watcher.fileno()
        if fd is not None:
            try:
                self.sel.unregister(fd)
            except (KeyError, ValueError):
                pass
        self.watcher.stop()
        self.output_stale = True
