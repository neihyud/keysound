"""Reads every keyboard via evdev and plays the build. Never grabs devices, never logs keys.

One thread, one selector: keyboards, the control socket, `pactl subscribe` and a signal
wake-up pipe all feed the same loop; the audio callback runs on PortAudio's thread."""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import selectors
import shutil
import signal
import socket
import subprocess
import time
from dataclasses import asdict

import evdev
from evdev import ecodes

from . import config, control, output
from .engine import Engine
from .keymap import code_for

log = logging.getLogger("keysound")
RESCAN_SECONDS = 3.0
MOUSE_BUTTONS = frozenset({ecodes.BTN_LEFT, ecodes.BTN_RIGHT, ecodes.BTN_MIDDLE})
MOUSE_SOUND = "KeyA"
MOUSE_GAIN = 0.6
_WAKE, _SERVER = object(), object()  # selector tags; compared with `is`


class AlreadyRunning(RuntimeError):
    pass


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


def notify(enabled: bool, text: str) -> None:
    if enabled and shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "keysound", "-t", "1500", "keysound", text],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def load_muted() -> bool:
    try:
        return bool(json.loads(config.state_path().read_text()).get("muted", False))
    except (OSError, ValueError, AttributeError):
        return False


def save_muted(muted: bool) -> None:
    path = config.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"muted": muted}) + "\n")


class Client:
    def __init__(self, conn: socket.socket):
        self.conn = conn
        self.buf = b""
        self.watching = False


class Daemon:
    def __init__(self):
        self.settings = config.load()
        self.engine = Engine(self.settings.build)
        self.engine.muted = load_muted()
        self.engine.soften = self.settings.soften_fast
        self.sel = selectors.DefaultSelector()
        self.devices: dict[str, evdev.InputDevice] = {}  # path → keyboard we listen to
        self.skipped: dict[str, tuple[int, str]] = {}  # path → (ctime, name): not a keyboard, or ignored
        self.mice: set[str] = set()  # paths in self.devices that are a mouse and not a keyboard
        self.off_mice: dict[str, str] = {}  # path → name: mice skipped while `mouse` is off
        self.held: set[int] = set()
        self.running = True
        self.watcher = output.Watcher()
        self.watcher_started = False
        self.output_stale = True
        self.verdict: output.Verdict | None = None
        self.clients: list[Client] = []
        self._last_state: dict | None = None
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._signals: list[int] = []
        self.server: socket.socket | None = None

    # ---- state & control socket ----
    def state(self) -> dict:
        b = self.settings.build
        v = self.verdict
        return {
            "running": True,
            "muted": self.engine.muted,
            "allowed": self.engine.allowed,
            "playing": not self.engine.muted and self.engine.allowed,
            "only_headphones": self.settings.only_headphones,
            "output": {"sink": v.sink, "headphones": v.headphones, "why": v.why} if v else None,
            "switch": b.switch, "case": b.case, "foam": b.foam, "lube": b.lube, "volume": b.volume,
            "sculpt": asdict(b.sculpt),
            "notify": self.settings.notify,
            "headphone_sinks": list(self.settings.headphone_sinks),
            "ignore_keyboards": list(self.settings.ignore_keyboards),
            "mouse": self.settings.mouse,
            "soften_fast": self.settings.soften_fast,
            "keyboards": sorted(d.name for p, d in self.devices.items() if p not in self.mice),
            "mice": sorted(self.devices[p].name for p in self.mice),
            "ignored_keyboards": sorted({n for _, n in self.skipped.values() if n}),
            "audio_reopens": self.engine.mixer.reopens,
        }

    def publish(self) -> None:
        st = self.state()
        if st == self._last_state:
            return
        self._last_state = st
        line = (json.dumps(st) + "\n").encode()
        for c in [c for c in self.clients if c.watching]:
            self.send(c, line)

    def send(self, c: Client, data: bytes) -> None:
        try:
            c.conn.sendall(data)
        except OSError:  # gone, or too slow to drain a few hundred bytes
            self.close_client(c)

    def close_client(self, c: Client) -> None:
        if c in self.clients:
            self.clients.remove(c)
        try:
            self.sel.unregister(c.conn)
        except (KeyError, ValueError):
            pass
        c.conn.close()

    def listen(self) -> None:
        path = control.sock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if control.is_running():
            raise AlreadyRunning(f"another keysound answers on {path}")
        path.unlink(missing_ok=True)  # stale socket from a crash
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(path))
        os.chmod(path, 0o600)
        srv.listen(8)
        srv.setblocking(False)
        self.server = srv
        self.sel.register(srv, selectors.EVENT_READ, _SERVER)

    def accept(self) -> None:
        assert self.server is not None
        try:
            conn, _ = self.server.accept()
        except BlockingIOError:
            return
        conn.setblocking(False)
        c = Client(conn)
        self.clients.append(c)
        self.sel.register(conn, selectors.EVENT_READ, c)

    def on_client(self, c: Client) -> None:
        try:
            data = c.conn.recv(4096)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self.close_client(c)
            return
        if c.watching:
            return  # watchers only listen
        c.buf += data
        if b"\n" not in c.buf:
            if len(c.buf) > 65536:
                self.close_client(c)
            return
        line = c.buf.split(b"\n", 1)[0]
        try:
            req = json.loads(line)
            reply = self.handle(req, c)
        except (ValueError, AttributeError, TypeError) as e:
            reply = {"ok": False, "error": f"bad request: {e}"}
        if c.watching:
            self.send(c, (json.dumps(self.state()) + "\n").encode())
            return
        self.send(c, (json.dumps(reply) + "\n").encode())
        self.close_client(c)

    def handle(self, req: dict, c: Client) -> dict:
        cmd = req.get("cmd")
        if cmd == "ping":
            return {"ok": True}
        if cmd == "status":
            return {"ok": True, **self.state()}
        if cmd == "watch":
            c.watching = True
            return {}
        if cmd in ("toggle", "mute", "unmute"):
            muted = not self.engine.muted if cmd == "toggle" else cmd == "mute"
            self.set_muted(muted)
            return {"ok": True, **self.state()}
        if cmd == "stop":
            self.running = False
            return {"ok": True}
        if cmd == "reload":
            err = self.reload()
            return {"ok": err is None, "error": err, **self.state()}
        if cmd == "keyboards":
            rows = [{"name": d.name, "path": p, "listening": True, "mouse": p in self.mice}
                    for p, d in self.devices.items()]
            rows += [{"name": n, "path": p, "listening": False, "mouse": False}
                     for p, (_, n) in self.skipped.items() if n]
            rows += [{"name": n, "path": p, "listening": False, "mouse": True, "off": True}
                     for p, n in self.off_mice.items()]
            return {"ok": True, "keyboards": sorted(rows, key=lambda r: r["path"])}
        return {"ok": False, "error": f"unknown command {cmd!r}"}

    def set_muted(self, muted: bool) -> None:
        if muted == self.engine.muted:
            return
        self.engine.muted = muted
        save_muted(muted)
        log.info("muted" if muted else "unmuted")
        text = "Muted" if muted else "Sound on"
        if not muted and not self.engine.allowed:
            text += " (but silent: output is not headphones)"
        notify(self.settings.notify, text)

    def reload(self) -> str | None:
        try:
            new = config.load()
        except (OSError, ValueError, TypeError) as e:  # keep the old settings on a bad config
            log.error("reload failed: %s", e)
            notify(self.settings.notify, f"Config error: {e}")
            return str(e)
        if new.build != self.settings.build:
            self.engine.set_build(new.build)
            if new.build.switch != self.settings.build.switch:
                notify(new.notify, f"Switch: {new.build.switch}")
        if new.ignore_keyboards != self.settings.ignore_keyboards:
            for dev in list(self.devices.values()):
                if ignored(dev.name, new.ignore_keyboards):
                    self.drop(dev, why="now ignoring")
            self.skipped.clear()  # re-evaluate on the next rescan
        if new.mouse != self.settings.mouse:
            if not new.mouse:
                for path in list(self.mice):
                    self.drop(self.devices[path], why="mouse off:")
            self.skipped.clear()
            self.off_mice.clear()
        self.engine.soften = new.soften_fast
        self.settings = new
        self.output_stale = True
        self.verdict = None
        log.info("reloaded: %s", new)
        self.rescan()
        return None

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
            down = ev.value == 1
            # Track held keys so a release without a press (e.g. after resume) stays silent.
            if down:
                if ev.code in self.held:
                    continue
                self.held.add(ev.code)
            elif ev.code in self.held:
                self.held.discard(ev.code)
            else:
                continue
            if click:
                if down:
                    self.engine.key(MOUSE_SOUND, True, MOUSE_GAIN)
            else:
                self.engine.key(code_for(ev.code), down)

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

    def check_output(self) -> None:
        if not self.output_stale:
            return
        self.output_stale = False
        if not self.settings.only_headphones:
            self.engine.allowed = True
            self.verdict = None
            return
        v = output.current(self.settings.headphone_sinks)
        before = self.verdict
        self.verdict = v
        self.engine.allowed = v.headphones
        if before is None or before.headphones != v.headphones:
            log.info("output %s: %s (%s)", v.sink, "headphones" if v.headphones else "not headphones", v.why)
            if before is not None or not v.headphones:
                notify(self.settings.notify, "Headphones: sound on" if v.headphones else "No headphones: silent")

    # ---- signals ----
    def _on_signal(self, signum, _frame):
        self._signals.append(signum)

    def handle_signals(self) -> None:
        while self._signals:
            sig = self._signals.pop(0)
            if sig in (signal.SIGTERM, signal.SIGINT):
                self.running = False
            elif sig == signal.SIGHUP:  # systemctl --user reload keysound
                self.reload()

    # ---- main loop ----
    def run(self) -> None:
        self.listen()
        signal.set_wakeup_fd(self._wake_w.fileno(), warn_on_full_buffer=False)
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, self._on_signal)
        self.sel.register(self._wake_r, selectors.EVENT_READ, _WAKE)
        self.engine.mixer.start()
        log.info("build: %s%s", self.engine.build, " (muted)" if self.engine.muted else "")
        self.watch_output()
        self.rescan()
        if not self.devices:
            log.warning("no keyboard readable yet; is this user in the 'input' group?")
        last_scan = time.monotonic()
        try:
            while self.running:
                for key, _ in self.sel.select(timeout=1.0):
                    d = key.data
                    if d is _WAKE:
                        try:
                            self._wake_r.recv(64)
                        except BlockingIOError:
                            pass
                    elif d is _SERVER:
                        self.accept()
                    elif isinstance(d, Client):
                        self.on_client(d)
                    elif d is self.watcher:
                        changed = self.watcher.drain()
                        if changed is None:  # pactl exited, e.g. PipeWire restarted
                            self.unwatch_output()
                        elif changed:
                            self.output_stale = True
                    else:
                        self.read(d)
                self.handle_signals()
                self.check_output()
                self.engine.mixer.tick()
                if time.monotonic() - last_scan >= RESCAN_SECONDS:
                    self.rescan()
                    self.watch_output()
                    last_scan = time.monotonic()
                self.publish()
        finally:
            self.engine.mixer.stop()
            self.unwatch_output()
            for c in list(self.clients):
                self.close_client(c)
            for dev in list(self.devices.values()):
                dev.close()
            if self.server is not None:
                self.server.close()
                control.sock_path().unlink(missing_ok=True)
