"""Line-delimited JSON between the CLI and the daemon: one request line, one reply line.
`watch` keeps the connection open and gets a line on every state change.

Linux: a Unix socket in $XDG_RUNTIME_DIR (mode 0600). Windows: TCP on 127.0.0.1 with an
ephemeral port; the port and a random token live in %LOCALAPPDATA%\\keysound\\control.json,
and every request must carry the token, so other local users cannot drive the daemon."""

from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from . import config


class NotRunning(ConnectionError):
    pass


def sock_path() -> Path:
    return config.runtime_dir() / "keysound.sock"


def endpoint_path() -> Path:
    return config.runtime_dir() / "control.json"


def address() -> str:
    return str(endpoint_path() if config.WINDOWS else sock_path())


def _endpoint() -> tuple[int, str]:
    try:
        d = json.loads(endpoint_path().read_text(encoding="utf-8"))
        return int(d["port"]), str(d["token"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise NotRunning("keysound is not running") from e


def _connect(timeout: float) -> tuple[socket.socket, str | None]:
    token = None
    if config.WINDOWS:
        port, token = _endpoint()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        target: str | tuple[str, int] = ("127.0.0.1", port)
    else:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        target = str(sock_path())
    s.settimeout(timeout)
    try:
        s.connect(target)
    except OSError as e:
        s.close()
        raise NotRunning("keysound is not running") from e
    return s, token


def _line(req: dict, token: str | None) -> bytes:
    return (json.dumps(req if token is None else {**req, "token": token}) + "\n").encode()


def serve() -> tuple[socket.socket, str | None]:
    """A listening, non-blocking server socket and the token clients must send (None on Linux)."""
    if not config.WINDOWS:
        path = sock_path()
        path.unlink(missing_ok=True)  # stale socket from a crash
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(path))
        os.chmod(path, 0o600)
        srv.listen(8)
        srv.setblocking(False)
        return srv, None
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform == "win32":
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.setblocking(False)
    token = secrets.token_hex(16)
    path = endpoint_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"port": srv.getsockname()[1], "token": token}), encoding="utf-8")
    tmp.replace(path)
    return srv, token


def unserve() -> None:
    (endpoint_path() if config.WINDOWS else sock_path()).unlink(missing_ok=True)


def authorized(req: dict, token: str | None) -> bool:
    return token is None or hmac.compare_digest(str(req.get("token", "")), token)


def request(cmd: str, **args) -> dict:
    s, token = _connect(5.0)
    with s:
        s.sendall(_line({"cmd": cmd, **args}, token))
        f = s.makefile("rb")
        line = f.readline()
    if not line:
        raise NotRunning("daemon closed the connection")
    return json.loads(line)


def is_running() -> bool:
    try:
        return request("ping").get("ok") is True
    except (NotRunning, OSError, ValueError, AttributeError):
        return False


def watch(retry: float = 1.0) -> Iterator[dict]:
    """Yields the daemon state now and after every change; {"running": false} while it is down.
    Never ends, so a bar widget can stream it."""
    down_sent = False
    while True:
        try:
            s, token = _connect(5.0)
            with s:
                s.settimeout(None)
                s.sendall(_line({"cmd": "watch"}, token))
                down_sent = False
                for line in s.makefile("rb"):
                    yield json.loads(line)
        except (NotRunning, OSError, ValueError):
            pass
        if not down_sent:
            yield {"running": False}
            down_sent = True
        time.sleep(retry)
