"""matchad: the scheduler daemon's lifecycle.

Owns: the single-instance guard on the database, startup (including removing leftover job environment files and
raising the open-file limit jobs inherit), the scheduler thread that runs a pass every 0.35 s or when woken, the
socket server thread, signal handling, shutdown.
Does not own: what a pass does (procs.py), the decisions inside it (sched.py), the RPC methods (server.py).
"""
from __future__ import annotations

import fcntl
import os
import resource
import signal
import socketserver
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from . import config, db, protocol
from .procs import JobControl, sweep_env_files
from .server import RpcServer, _UnixServer


def raise_open_file_limit() -> None:
    """Raise the open-file limit jobs inherit: launchd gives 256, agents' shells (and so jobs before) had far more."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    for want in (min(1048576, hard), min(10240, hard)):  # what agents' shells have, else macOS's OPEN_MAX
        if want <= soft:
            return
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
            return
        except (ValueError, OSError):  # macOS may refuse values above kern.maxfilesperproc
            pass


class MatchaDaemon(JobControl, RpcServer):
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._procs: dict[int, subprocess.Popen[bytes]] = {}
        self._guard_fh: Any = None
        self._server: _UnixServer | None = None

    def start(self) -> None:
        dbp = db.db_path()
        dbp.parent.mkdir(parents=True, exist_ok=True)
        lock_file = Path(str(dbp) + ".daemon.flock")
        self._guard_fh = open(lock_file, "a+", encoding="utf-8")
        try:
            fcntl.flock(self._guard_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"another {config.PROG}d already owns {dbp}") from None
        self._guard_fh.seek(0)
        self._guard_fh.truncate()
        self._guard_fh.write(f"{os.getpid()}\n")
        self._guard_fh.flush()

        db.init_db(dbp)
        log_dir = config.path("log_dir")
        log_dir.mkdir(parents=True, exist_ok=True)
        sweep_env_files()
        raise_open_file_limit()

        sp = protocol.sock_path()
        sp.parent.mkdir(parents=True, exist_ok=True)
        if sp.exists():
            try:
                sp.unlink()
            except OSError:
                pass

        daemon = self

        class _Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                daemon._handle_connection(self.request)

        self._server = _UnixServer(str(sp), _Handler)
        os.chmod(sp, 0o600)

        sched_thread = threading.Thread(target=self._scheduler_loop, name=f"{config.PROG}d-sched", daemon=True)
        sched_thread.start()

    def serve_forever(self) -> None:
        assert self._server is not None
        srv_thread = threading.Thread(target=self._server.serve_forever, name=f"{config.PROG}d-rpc", daemon=True)
        srv_thread.start()
        try:
            while not self._stop.is_set():
                self._stop.wait(timeout=0.5)
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except OSError:
                pass
            self._server = None
        sp = protocol.sock_path()
        if sp.exists():
            try:
                sp.unlink()
            except OSError:
                pass
        if self._guard_fh is not None:
            try:
                self._guard_fh.close()
            except OSError:
                pass
            self._guard_fh = None

    def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                print(f"[{config.PROG}d] scheduler tick error: {exc}", file=sys.stderr, flush=True)
            self._wake.wait(timeout=config.TICK_INTERVAL)
            self._wake.clear()

    def wake(self) -> None:
        self._wake.set()


def main() -> int:
    daemon = MatchaDaemon()

    def _handle_sig(_sig: int, _frame: Any) -> None:
        daemon._stop.set()
        daemon._wake.set()

    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, _handle_sig)

    try:
        daemon.start()
    except RuntimeError as exc:
        print(f"[{config.PROG}d] {exc}", file=sys.stderr)
        return 0
    except config.ConfigError as exc:
        print(f"[{config.PROG}d] {exc}", file=sys.stderr)
        return 1
    print(f"[{config.PROG}d] listening on {protocol.sock_path()} (db={db.db_path()}, pid={os.getpid()})", flush=True)
    daemon.serve_forever()
    return 0
