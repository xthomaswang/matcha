"""The RPC server: newline-delimited JSON over a unix socket, one request per connection.

Owns: validating a submission into a job row (the submitter's environment goes to the job's environment file,
never into the row), the RPC methods (submit, alloc, test, cancel, get_job, queue, acct,
info, levels, set_level, asked, ping) and the follow-run stream that mrun stays attached to.
Does not own: scheduling decisions (sched.py), job processes (procs.py), the wire format helpers (protocol.py).
"""
from __future__ import annotations

import base64
import json
import os
import select
import socket
import socketserver
import threading
import time
from pathlib import Path
from typing import Any

from . import config, db, lock, protocol, sched
from .procs import _parse_dependency, power_ok, save_env


class _UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = socket.SOMAXCONN  # socketserver's 5 refuses agents that submit at the same moment


class RpcServer:
    """Mixin of MatchaDaemon: the RPC methods. Expects self._lock, self.tick, self.wake and self.cancel_jobs."""

    _lock: threading.RLock

    def _job_from_params(self, conn: Any, p: dict[str, Any], mode: str) -> dict[str, Any]:
        now_d = config.now_dt()
        now = now_d.timestamp()
        agent = str(p.get("agent") or config.USER).strip()
        if mode == "test":
            priority = config.TEST_LEVEL
        else:
            priority = db.default_level(agent, conn)
        lanes = str(p.get("lanes") or "gpu")
        if lanes not in config.LANES:
            raise ValueError(f"invalid lanes: {lanes!r}")
        if lanes == config.EXCLUSIVE and not p.get("exclusive"):
            raise ValueError(f"-gc {config.GC_GONE}")
        partition = str(p.get("partition") or "default").lower()
        if partition not in config.PARTITIONS:
            raise ValueError(f"invalid partition {partition!r}; expected default or night")
        limit_s = int(p.get("time_limit_s") or 0)
        if mode != "test" and limit_s <= 0:
            raise ValueError("--time must be positive")
        grace_s = int(p.get("grace_s") or config.DEFAULT_GRACE_S)
        name = str(p.get("name") or "").strip()
        cmd = p.get("command")
        if mode in ("run", "submit"):
            if not cmd or not isinstance(cmd, list) or not all(isinstance(a, str) for a in cmd):
                raise ValueError("command is required (a list of strings)")
            if not name:
                name = Path(str(cmd[0])).name[:32]
        elif mode == "test":
            name = name or "user-test"
        else:
            name = name or "alloc"
        reason = str(p.get("reason") or name).strip()
        begin_at = float(p["begin_at"]) if p.get("begin_at") else None
        cron_expr = str(p.get("cron_expr") or "").strip() or None
        dep = str(p.get("dependency") or "").strip() or None
        if dep:
            _parse_dependency(dep)
        next_run_at = config.next_cron_time(cron_expr, now_d) if cron_expr else None
        state = "SCHEDULED" if cron_expr else "PENDING"
        for key, flag in (("cwd", "-D/--chdir"), ("output", "-o/--output")):
            if p.get(key) and not os.path.isabs(str(p[key])):  # the commands resolve them; an older one did not
                raise ValueError(f"{flag} {p[key]!r} reached {config.PROG}d as a relative path; update {config.PROG} or give an absolute path")
        log_dir = config.path("log_dir")
        log_path = str(p["output"]) if p.get("output") else None  # else job-ID.log, set once the id is known

        jid = db.insert_job(
            conn,
            name=name,
            reason=reason,
            agent=agent,
            priority=priority,
            partition=partition,
            lanes=lanes,
            mode=mode,
            command_json=json.dumps(cmd) if cmd else None,
            cwd=str(p.get("cwd") or Path.home()),
            env_json=json.dumps(p["env"]) if p.get("env") else None,
            log_path=log_path,
            state=state,
            state_reason="Scheduled" if cron_expr else "Queued",
            submitted_at=now,
            begin_at=begin_at,
            time_limit_s=limit_s,
            grace_s=grace_s,
            soft_time=1 if p.get("soft_time") else 0,
            requeue=1 if p.get("requeue") else 0,
            preempt_mode=str(p.get("preempt_mode") or "stop"),
            dependency=dep,
            cron_expr=cron_expr,
            next_run_at=next_run_at,
        )
        if mode in ("run", "submit") and not log_path and not cron_expr:
            lp = str(log_dir / f"job-{jid}.log")
            db.update_job(conn, jid, log_path=lp)
        db.record_event(conn, jid, "SUBMITTED", f"{mode} {lanes} p{priority} {agent}")
        job = db.get_job(conn, jid)
        assert job is not None
        if mode in ("run", "submit") and isinstance(p.get("environ"), dict):
            save_env(jid, json.dumps(p["environ"]))  # last, so a failure rolls the job back
        return job

    def _dispatch_rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "ping":
            return {"pid": os.getpid(), "now": config.now_ts()}

        if method in ("submit", "alloc", "test"):
            with self._lock:
                with db.connect() as conn:
                    job = self._job_from_params(conn, params, mode=method)
            self.tick()
            with db.connect() as conn:
                job = db.get_job(conn, job["id"]) or job
            return {"job": job}

        if method == "cancel":
            ids = [int(x) for x in (params.get("ids") or [])]
            res = self.cancel_jobs(
                job_ids=ids or None,
                name=params.get("name"),
                agent=params.get("agent"),
                partition=params.get("partition"),
                cancel_all=bool(params.get("all")),
            )
            # Wait briefly for COMPLETING jobs if requested
            if params.get("wait") and res:
                wait_ids = {j["id"] for j in res}
                deadline = time.monotonic() + float(params.get("wait_timeout") or protocol.CANCEL_WAIT)
                while time.monotonic() < deadline:
                    self.tick()
                    with db.connect() as conn:
                        still = [
                            j for j in (db.get_job(conn, x) for x in wait_ids)
                            if j and j["state"] in db.ACTIVE_STATES
                        ]
                    if not still:
                        break
                    time.sleep(0.1)
                with db.connect() as conn:
                    res = [db.get_job(conn, x) or {} for x in wait_ids]
            return {"cancelled": res}

        if method == "get_job":
            jid = int(params["id"])
            with db.connect() as conn:
                job = db.get_job(conn, jid)
            if not job:
                raise ValueError(f"job {jid} not found")
            return {"job": job}

        if method == "queue":
            part = params.get("partition")
            agent = params.get("agent")
            include_all = bool(params.get("all"))
            with self._lock, db.connect() as conn:
                jobs = db.list_active_jobs(conn)
                if not include_all:
                    jobs = [j for j in jobs if j["state"] in ("RUNNING", "SUSPENDED", "COMPLETING", "PENDING", "SCHEDULED")]
                if part:
                    jobs = [j for j in jobs if j["partition"] == part]
                if agent:
                    jobs = [j for j in jobs if j["agent"].lower() == agent.lower()]
                return {"jobs": jobs, "now": config.now_ts(), "lock": lock.read_lock()}

        if method == "acct":
            since_ts = None
            if params.get("since"):
                since_ts = config.now_ts() - config.parse_duration(str(params["since"]))
            with db.connect() as conn:
                rows = db.list_history_jobs(
                    conn,
                    limit=int(params.get("limit") or 30),
                    since_ts=since_ts,
                    before_id=params.get("before_id"),
                    agent=params.get("agent"),
                    state=params.get("state"),
                )
            return {"jobs": rows, "now": config.now_ts()}

        if method == "info":
            ref_dt = config.now_dt()
            in_night, w0, w1 = config.in_night_window(ref_dt)
            pwr_ok, pwr_desc = power_ok()
            with db.connect() as conn:
                active = db.list_active_jobs(conn)
            running = [j for j in active if j["state"] in db.RUNNING_STATES]
            pending = [j for j in active if j["state"] == "PENDING"]
            scheduled = [j for j in active if j["state"] == "SCHEDULED"]
            return {
                "daemon_pid": os.getpid(),
                "now": ref_dt.timestamp(),
                "lock": lock.read_lock(),
                "running": running,
                "pending_count": len(pending),
                "scheduled_count": len(scheduled),
                "night_window": {"active": in_night, "start": w0.isoformat(), "end": w1.isoformat()},
                "power": {"ok": pwr_ok, "detail": pwr_desc},
            }

        if method == "levels":
            with db.connect() as conn:
                return {"agents": db.agents_table(conn), "log": db.get_level_log(10), "default": config.DEFAULT_LEVEL}

        if method == "set_level":
            res = db.set_level(str(params["agent"]), int(params["level"]))
            self.wake()
            return res

        if method == "asked":
            with db.connect() as conn:
                active = db.list_active_jobs(conn)
                ref = config.now_dt()
                res = sched.asked(active, ref.timestamp(), params.get("id"), params.get("agent"), self._blocked(active, ref))
            return {"asked": list(res) if res else None}

        raise ValueError(f"unknown RPC method: {method!r}")

    def _handle_follow_run(self, sock: socket.socket, params: dict[str, Any], buf: bytearray) -> None:
        """`buf` holds what the client sent after the request line (a cancel may already be in it)."""
        with self._lock:
            with db.connect() as conn:
                job = self._job_from_params(conn, params, mode="run")
        jid = job["id"]
        self.tick()

        # One reader per attached client. Autocommit keeps no snapshot or read lock between polls.
        with db.connect(autocommit=True) as conn:
            self._stream_job(conn, sock, jid, buf)

    def _stream_job(self, conn: Any, sock: socket.socket, jid: int, buf: bytearray) -> None:
        """Send the job's status and log to its client until it ends, and take the client's cancel requests.

        `out` holds what the client has not taken yet. A client that reads slowly delays only its own output, never
        the job: nothing is added until `out` is empty, and its requests are still read meanwhile.
        """
        last_state = None
        last_reason = None
        offset = 0
        out = bytearray()
        finished = False  # the last message is in `out`
        sock.setblocking(False)
        poller = select.poll()

        try:
            while True:
                # 1. Wait for room to send, a request or a disconnect; a queued job needs fewer looks at its state
                poller.register(sock, select.POLLIN | (select.POLLOUT if out else 0))
                ready = poller.poll(1000 * (config.TICK_INTERVAL if last_state == "PENDING" else 0.05))
                events = ready[0][1] if ready else 0
                if events & ~select.POLLOUT:
                    chunk = sock.recv(4096)
                    if chunk == b"":
                        # Client died (e.g. SIGKILL): cancel job immediately!
                        self.cancel_jobs(job_ids=[jid], reason="ClientDisconnected")
                        return
                    buf.extend(chunk)
                while b"\n" in buf:
                    idx = buf.find(b"\n")
                    raw_line = bytes(buf[:idx])
                    del buf[: idx + 1]
                    if raw_line:
                        msg = json.loads(raw_line.decode("utf-8"))
                        if msg.get("action") == "cancel":
                            self.cancel_jobs(job_ids=[jid], reason="UserCancelled")
                if events & select.POLLOUT:
                    del out[: sock.send(out)]
                if out:
                    continue
                if finished:
                    return

                # 2. Queue what is new: the state, then the log up to its end, then the result
                cur = db.get_job(conn, jid)
                if cur is None:
                    out += protocol.encode_msg({"type": "error", "error": f"job {jid} vanished"})
                    finished = True
                    continue

                if (cur["state"], cur.get("state_reason")) != (last_state, last_reason):
                    last_state, last_reason = cur["state"], cur.get("state_reason")
                    out += protocol.encode_msg({"type": "status", "job": cur})

                data = b""
                if cur.get("log_path") and last_state != "PENDING":
                    try:
                        with open(cur["log_path"], "rb") as f:
                            f.seek(offset)
                            data = f.read(65536)
                    except OSError:
                        pass
                if data:
                    offset += len(data)
                    out += protocol.encode_msg({"type": "log", "data": base64.b64encode(data).decode("ascii")})
                elif last_state in db.TERMINAL_STATES:
                    out += protocol.encode_msg({"type": "done", "job": cur})
                    finished = True
        except OSError:
            self.cancel_jobs(job_ids=[jid], reason="ClientDisconnected")

    def _handle_connection(self, sock: socket.socket) -> None:
        buf = bytearray()
        try:
            req = protocol.recv_line(sock, buf)
            if req is None:
                return
            method = req.get("method")
            params = req.get("params") or {}
            if method == "follow_run":
                self._handle_follow_run(sock, params, buf)
                return
            result = self._dispatch_rpc(str(method), params)
            protocol.send_msg(sock, {"ok": True, "result": result})
        except Exception as exc:
            try:
                protocol.send_msg(sock, {"ok": False, "error": str(exc)})
            except OSError:
                pass
