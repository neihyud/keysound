"""The platform-independent half of the daemon: settings, engine, the control socket, mute state,
the output policy and the main loop. Input backends subclass Core (daemon.Daemon on Linux,
windows.WinDaemon on Windows) and fill in the input hooks at the bottom."""

from __future__ import annotations

import json
import logging
import selectors
import shutil
import signal
import socket
import subprocess
from dataclasses import asdict

from . import config, control, output
from .engine import Engine

log = logging.getLogger("keysound")
_WAKE, _SERVER = object(), object()  # selector tags; compared with `is`


class AlreadyRunning(RuntimeError):
    pass


def notify(enabled: bool, text: str) -> None:
    if enabled and shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "keysound", "-t", "1500", "keysound", text],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def load_muted() -> bool:
    try:
        return bool(json.loads(config.state_path().read_text(encoding="utf-8")).get("muted", False))
    except (OSError, ValueError, AttributeError):
        return False


def save_muted(muted: bool) -> None:
    path = config.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"muted": muted}) + "\n", encoding="utf-8")


class Client:
    def __init__(self, conn: socket.socket):
        self.conn = conn
        self.buf = b""
        self.watching = False


class Core:
    def __init__(self):
        self.settings = config.load()
        self.engine = Engine(self.settings.build)
        self.engine.set_mouse_switch(self.settings.mouse_switch)
        self.engine.muted = load_muted()
        self.engine.soften = self.settings.soften_fast
        self.sel = selectors.DefaultSelector()
        self.held: set = set()
        self.running = True
        self.output_stale = True
        self.verdict: output.Verdict | None = None
        self.clients: list[Client] = []
        self._last_state: dict | None = None
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._signals: list[int] = []
        self.server: socket.socket | None = None
        self.token: str | None = None

    # ---- state & control socket ----
    def state(self) -> dict:
        b = self.settings.build
        v = self.verdict
        st = {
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
            "mouse_sound": self.settings.mouse_sound,
            "mouse_volume": self.settings.mouse_volume,
            "mouse_switch": self.settings.mouse_switch,
            "soften_fast": self.settings.soften_fast,
            **self.input_state(),
            "audio_reopens": self.engine.mixer.reopens,
        }
        if config.unsupported():
            st["unsupported"] = list(config.unsupported())
        return st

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
        config.runtime_dir().mkdir(parents=True, exist_ok=True)
        if control.is_running():
            raise AlreadyRunning(f"another keysound answers on {control.address()}")
        self.server, self.token = control.serve()
        self.sel.register(self.server, selectors.EVENT_READ, _SERVER)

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
            if control.authorized(req, self.token):
                reply = self.handle(req, c)
            else:
                reply = {"ok": False, "error": "not authorized"}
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
            return {"ok": True, "keyboards": sorted(self.keyboard_rows(), key=lambda r: r["path"])}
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
        old = self.settings
        try:
            if new.build != old.build:
                self.engine.set_build(new.build)
            if new.mouse_switch != old.mouse_switch or new.build != old.build:
                self.engine.set_mouse_switch(new.mouse_switch)
        except Exception as e:  # noqa: BLE001 - an imported pack that no longer loads; keep playing the old one
            log.error("reload failed: %s", e)
            self.engine.set_build(old.build)
            self.engine.set_mouse_switch(old.mouse_switch)
            return f"cannot load the pack: {e}"
        if new.build.switch != old.build.switch:
            notify(new.notify, f"Switch: {new.build.switch}")
        self.engine.soften = new.soften_fast
        self.settings = new
        self.output_stale = True
        self.verdict = None
        log.info("reloaded: %s", new)
        self.reconfigure(old, new)
        return None

    # ---- input ----
    def key_event(self, ident, down: bool, sound: str | None) -> None:
        """One press/release from any backend; sound None means a mouse click.
        Held keys are tracked so autorepeat and a release without a press stay silent."""
        if down:
            if ident in self.held:
                return
            self.held.add(ident)
        elif ident in self.held:
            self.held.discard(ident)
        else:
            return
        if sound is None:
            if down:
                self.engine.click(self.settings.mouse_sound, self.settings.mouse_volume)
        else:
            self.engine.key(sound, down)

    # ---- audio output policy ----
    def check_output(self) -> None:
        if not self.output_stale:
            return
        self.output_stale = False
        if not self.settings.only_headphones or "only_headphones" in config.unsupported():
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
            elif sig == getattr(signal, "SIGHUP", None):  # systemctl --user reload keysound
                self.reload()

    def wake(self) -> None:
        """Make the main loop run a pass now; safe from any thread."""
        try:
            self._wake_w.send(b"\0")
        except OSError:  # buffer full: a pass is already due
            pass

    # ---- main loop ----
    def run(self) -> None:
        self.listen()
        signal.set_wakeup_fd(self._wake_w.fileno(), warn_on_full_buffer=False)
        for name in ("SIGTERM", "SIGINT", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), self._on_signal)
        self.sel.register(self._wake_r, selectors.EVENT_READ, _WAKE)
        self.engine.mixer.start()
        log.info("build: %s%s", self.engine.build, " (muted)" if self.engine.muted else "")
        self.start_input()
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
                    else:
                        self.on_ready(d)
                self.handle_signals()
                self.pump_input()
                self.check_output()
                self.engine.mixer.tick()
                self.every_pass()
                self.publish()
        finally:
            self.engine.mixer.stop()
            self.stop_input()
            for c in list(self.clients):
                self.close_client(c)
            if self.server is not None:
                self.server.close()
                control.unserve()

    # ---- input backend hooks ----
    def input_state(self) -> dict:
        """keyboards, mice and ignored_keyboards for state()."""
        return {"keyboards": [], "mice": [], "ignored_keyboards": []}

    def keyboard_rows(self) -> list[dict]:
        return []

    def reconfigure(self, old: config.Settings, new: config.Settings) -> None:
        """Called after a successful reload, with self.settings already set to new."""

    def start_input(self) -> None:
        pass

    def on_ready(self, data) -> None:
        """A selector key registered by the backend is readable."""

    def pump_input(self) -> None:
        """Once per loop pass, before the output check."""

    def every_pass(self) -> None:
        pass

    def stop_input(self) -> None:
        pass
