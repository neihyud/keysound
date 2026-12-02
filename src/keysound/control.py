"""Line-delimited JSON over a Unix socket in $XDG_RUNTIME_DIR: one request line, one reply line.
`watch` keeps the connection open and gets a line on every state change."""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Iterator
from pathlib import Path

from . import config


class NotRunning(ConnectionError):
    pass


def sock_path() -> Path:
    return config.runtime_dir() / "keysound.sock"


def _connect(timeout: float) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path()))
    except OSError as e:
        s.close()
        raise NotRunning("keysound is not running") from e
    return s


def request(cmd: str, **args) -> dict:
    with _connect(5.0) as s:
        s.sendall((json.dumps({"cmd": cmd, **args}) + "\n").encode())
        f = s.makefile("rb")
        line = f.readline()
    if not line:
        raise NotRunning("daemon closed the connection")
    return json.loads(line)


def is_running() -> bool:
    try:
        request("ping")
        return True
    except (NotRunning, OSError, ValueError):
        return False


def watch(retry: float = 1.0) -> Iterator[dict]:
    """Yields the daemon state now and after every change; {"running": false} while it is down.
    Never ends, so a bar widget can stream it."""
    down_sent = False
    while True:
        try:
            with _connect(5.0) as s:
                s.settimeout(None)
                s.sendall(b'{"cmd": "watch"}\n')
                down_sent = False
                for line in s.makefile("rb"):
                    yield json.loads(line)
        except (NotRunning, OSError, ValueError):
            pass
        if not down_sent:
            yield {"running": False}
            down_sent = True
        time.sleep(retry)
