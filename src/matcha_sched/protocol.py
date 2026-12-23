"""The client side of the daemon socket: newline-delimited JSON requests, the mrun stream, daemon autostart.

Owns: the wire format helpers (also used by server.py), rpc(), stream_run(), ensure_daemon().
Does not own: the RPC methods themselves (server.py).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import config

CANCEL_WAIT = 35.0


class DaemonError(RuntimeError):
    """Raised when matchad returns an RPC error or cannot be reached."""


def sock_path() -> Path:
    return config.path("socket")


def encode_msg(obj: dict[str, Any]) -> bytes:
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")


def send_msg(sock: socket.socket, obj: dict[str, Any]) -> None:
    sock.sendall(encode_msg(obj))


def recv_line(sock: socket.socket, buf: bytearray) -> dict[str, Any] | None:
    while True:
        idx = buf.find(b"\n")
        if idx != -1:
            line = bytes(buf[:idx])
            del buf[: idx + 1]
            if not line:
                continue
            return json.loads(line.decode("utf-8"))
        chunk = sock.recv(65536)
        if not chunk:
            return None
        buf.extend(chunk)


def _connect(timeout: float) -> socket.socket:
    sp = sock_path()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(sp))
    return s


def _answers(timeout: float = 0.5) -> bool:
    """Whether a daemon accepts connections on the socket."""
    try:
        _connect(timeout).close()
        return True
    except OSError:
        return False


def _start_through_launchd(label: str, timeout: float) -> None:
    """Ask launchd to start the daemon and wait up to `timeout` seconds for its socket; never start one here.

    The kickstart is repeated while it fails: the service may be unloaded for a moment during a reload.
    """
    target = f"gui/{os.getuid()}/{label}"
    kickstart = ["/bin/launchctl", "kickstart", target]
    deadline = time.monotonic() + timeout
    kicked = False
    while time.monotonic() < deadline:
        if not kicked:
            try:  # kickstart itself may wait out launchd's restart delay (about 6 s seen)
                kicked = subprocess.run(kickstart, capture_output=True, timeout=max(0.1, deadline - time.monotonic())).returncode == 0
            except subprocess.TimeoutExpired:
                pass
        if _answers():
            return
        time.sleep(0.25)
    raise DaemonError(f"launchd did not start {config.PROG}d ({label}) within {timeout:g} s; look at `launchctl print {target}`")


def ensure_daemon(timeout: float = 15.0) -> None:
    """Connect to the daemon, or have it started unless MATCHA_AUTOSTART=0, waiting up to `timeout` seconds.

    When the config names a launchd label whose plist is installed, only launchd starts it. A daemon started here
    would hold the database while launchd's copy exits and is restarted every 10 s, and would run every job under
    this shell's restrictions (a sandbox, say). 15 s covers launchd's delay of up to 10 s before it restarts a
    daemon that exited. A socket redirected through the environment (a test or sandbox daemon) is never launchd's.
    """
    sp = sock_path()
    if _answers(1.0):
        return

    label = config.settings().get("launchd_label")
    launchd_starts_it = bool(label) and not os.environ.get(config.env_name("SOCK")) and (
        Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    ).exists()

    if config.env("AUTOSTART") == "0":
        how = f"launchctl kickstart gui/{os.getuid()}/{label}" if launchd_starts_it else f"{config.PROG}d"
        raise DaemonError(f"{config.PROG}d is not running at {sp} (start it with `{how}`)")

    if launchd_starts_it:
        _start_through_launchd(str(label), timeout)
        return

    # Start the daemon from this same package, whether it runs from a checkout or an installed copy.
    pkg = Path(__file__).resolve().parent
    start_daemon = f"import sys; sys.path.insert(0, {str(pkg.parent)!r}); from {pkg.name}.daemon import main; raise SystemExit(main())"
    log_dir = config.path("log_dir")
    log_dir.mkdir(parents=True, exist_ok=True)
    daemon_log = log_dir.parent / f"{config.PROG}d.out"
    with open(daemon_log, "ab") as lf:
        subprocess.Popen(
            [sys.executable, "-I", "-c", start_daemon],
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _answers():
            return
        time.sleep(0.05)
    raise DaemonError(f"timed out starting {config.PROG}d at {sp}")


def rpc(method: str, params: dict[str, Any] | None = None, timeout: float = 15.0, autostart: bool = True) -> dict[str, Any]:
    if autostart:
        ensure_daemon()
    if method == "cancel" and params and params.get("wait"):
        timeout = max(timeout, float(params.get("wait_timeout") or CANCEL_WAIT) + 5)
    s = _connect(timeout)
    try:
        send_msg(s, {"method": method, "params": params or {}})
        buf = bytearray()
        resp = recv_line(s, buf)
        if resp is None:
            raise DaemonError(f"{config.PROG}d closed connection unexpectedly")
        if not resp.get("ok"):
            raise DaemonError(resp.get("error") or f"unknown {config.PROG}d error")
        return resp.get("result") or {}
    finally:
        s.close()


def stream_run(
    params: dict[str, Any],
    on_log: Callable[[bytes], None],
    on_status: Callable[[dict[str, Any]], None],
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Submit a foreground `run` job and stream logs/status until terminal state."""
    ensure_daemon()
    s = _connect(None)
    buf = bytearray()
    sent_cancel = False
    stop_watcher = threading.Event()

    def _watch_cancel() -> None:
        nonlocal sent_cancel
        while not stop_watcher.is_set():
            if cancel_event.wait(timeout=0.05) and not sent_cancel:
                sent_cancel = True
                try:
                    send_msg(s, {"action": "cancel"})
                except OSError:
                    pass
                return

    watcher = threading.Thread(target=_watch_cancel, daemon=True)
    try:
        send_msg(s, {"method": "follow_run", "params": params})
        watcher.start()  # only now: a cancel sent while a large request is still being written would land inside it
        while True:
            msg = recv_line(s, buf)
            if msg is None:
                raise DaemonError(f"{config.PROG}d connection closed while job was running")
            kind = msg.get("type")
            if kind == "error":
                raise DaemonError(msg.get("error") or "run failed")
            if kind == "status":
                on_status(msg)
            elif kind == "log":
                raw = base64.b64decode(msg["data"])
                if raw:
                    on_log(raw)
            elif kind == "done":
                return msg["job"]
    finally:
        stop_watcher.set()
        try:
            s.close()
        except OSError:
            pass
