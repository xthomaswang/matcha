"""Loopback dashboard for the browser and menu bar. Only matchad manages jobs."""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .. import config, db, protocol, sched
from . import metrics


def _job(j: dict[str, Any], now: float) -> dict[str, Any]:
    # Never forward the database row (argv, working directory, environment and log path).
    elapsed = j["elapsed_s"]
    if j["state"] in ("RUNNING", "COMPLETING") and j["started_at"]:
        elapsed += max(0, now - j["started_at"])
    out = {k: j[k] for k in ("id", "agent", "name", "priority", "state", "exit_code")}
    for key in ("submitted_at", "started_at", "ended_at", "begin_at", "next_run_at"):
        out[key] = j.get(key)
    reason = (j["state_reason"] or "").partition(":")[0]
    limit = config.fmt_duration(j["time_limit_s"]) if j["time_limit_s"] else "∞"
    return dict(out, resource="exclusive" if j["lanes"] == config.EXCLUSIVE else j["lanes"],
                reason=reason, elapsed=config.fmt_duration(elapsed),
                limit=limit + ("~" if j.get("soft_time") else ""))


def _schedule(jobs: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """Keep the daemon's priority/FIFO order. No prediction of future start times."""
    rows = []
    running = [j for j in jobs if j["state"] in sched.RUNNING_STATES]
    rank = 0
    for j in jobs:
        row = _job(j, now)
        reason = row["reason"]
        if j["state"] == "PENDING":
            row["age"] = config.fmt_duration(max(0, now - j["submitted_at"]))
            if reason not in ("Dependency", "BeginTime", "NightWindow", "BatteryLow"):
                rank += 1
                row["rank"] = rank
            if reason == "Resources":
                blockers = [r for r in running if r.get("preempted_by") != j["id"]
                            and sched.conflicts(r, j)]
                if blockers:
                    ids = ", ".join(f"#{r['id']}" for r in blockers)
                    if j["lanes"] == config.EXCLUSIVE:
                        busy = {lane for r in blockers for lane in config.lane_set(r["lanes"])}
                        resources = " + ".join(lane for lane in ("GPU", "CPU") if lane.lower() in busy)
                        row["reason"] = f"Waiting for {resources} · {ids}"
                    else:
                        row["reason"] = f"Waiting for {ids}"
            elif reason == "Dependency":
                row["reason"] = "Dependency " + (j.get("dependency") or "")
            else:
                row["reason"] = {
                    "MachineBusy": "CPU busy with higher priority work", "MemoryTight": "Memory nearly full", "BackfillReserved": "Earlier reservation",
                    "GpuLock": "External GPU lock", "BeginTime": "Delayed start", "NightWindow": "Night window",
                    "BatteryLow": "Low battery",
                }.get(reason, reason)
        rows.append(row)
    return rows


def history(today: bool, before: int | None) -> dict[str, Any]:
    now = dt.datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    page_size = 50
    params: dict[str, Any] = {"limit": page_size + 1}
    if today:
        params = {"since": f"{int(now.timestamp() - start.timestamp()) + 2}s", "limit": -1}
    elif before:
        params["before_id"] = before
    result = protocol.rpc("acct", params, autostart=False)
    jobs = result["jobs"]
    if today:
        jobs = [j for j in jobs if j["ended_at"] >= start.timestamp()]
    elif before and jobs and jobs[0]["id"] >= before:
        # A running daemon from before pagination ignores before_id. Bound the
        # extra rows by the gap in monotonically increasing IDs during upgrades.
        limit = jobs[0]["id"] - before + page_size + 2
        older = protocol.rpc("acct", {"limit": limit}, autostart=False)
        jobs = [j for j in older["jobs"] if j["id"] < before]
    more = not today and len(jobs) > page_size
    if more:
        jobs = jobs[:page_size]
    return {
        "jobs": [_job(j, result["now"]) for j in jobs],
        "before": jobs[-1]["id"] if more else None,
        "start": start.timestamp(), "end": (start + dt.timedelta(days=1)).timestamp(),
    }


def snapshot() -> dict[str, Any]:
    queue = protocol.rpc("queue", timeout=3, autostart=False)
    recent = protocol.rpc("acct", {"limit": 15}, timeout=3, autostart=False)["jobs"]
    levels = protocol.rpc("levels", timeout=3, autostart=False)
    agents = levels["agents"]
    # Include recently seen accounts even when they have no explicit priority rule.
    names = {j["agent"].lower() for j in queue["jobs"] + recent}
    choices = set(agents) | {n for n in names if not db.agent_for(n, agents)}
    priorities = []
    for name in sorted(choices):
        if name == config.USER or name.startswith("night") or not re.fullmatch(config.AGENT_RE, name):
            continue
        rule = agents.get(name, {})
        priorities.append({"name": name, "level": rule.get("level", levels["default"]),
                           "match": rule.get("match") or [db.stem(name)]})
    return {
        "jobs": _schedule(queue["jobs"], queue["now"]),
        "recent": [_job(j, queue["now"]) for j in recent],
        "holder": (queue["lock"] or {}).get("holder"),
        "priorities": priorities, "usage": metrics.snapshot(queue["jobs"]),
    }


class Handler(BaseHTTPRequestHandler):
    def _local(self) -> bool:
        port = self.server.server_port
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _send(self, status: int, data: Any) -> None:
        html = isinstance(data, bytes)
        body = data if html else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8" if html else "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        if not self._local():
            self.send_error(403)
        elif self.path in ("/", "/index.html"):
            self._send(200, Path(__file__).with_name("index.html").read_bytes())
        elif self.path in ("/api", "/api/today", "/api/all") or re.fullmatch(r"/api/all/[1-9][0-9]{0,17}", self.path):
            try:
                if self.path == "/api":
                    data = snapshot()
                else:
                    before = int(self.path.rsplit("/", 1)[-1]) if self.path.startswith("/api/all/") else None
                    data = history(self.path == "/api/today", before)
            except (OSError, protocol.DaemonError):
                self._send(503, {"error": "matchad unavailable"})
                return
            self._send(200, data)
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        if (not self._local() or self.headers.get("Origin") != "http://" + self.headers["Host"]
                or self.headers.get_content_type() != "application/json"):
            self.send_error(403)
            return
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 2048:
                raise ValueError
            body = json.loads(self.rfile.read(size))
            if self.path == "/api/cancel":
                jid = body["id"]
                if type(jid) is not int or jid <= 0:
                    raise ValueError
                result = protocol.rpc("cancel", {"ids": [jid]}, autostart=False)
                if not result["cancelled"]:
                    self._send(409, {"error": "Job is no longer active"})
                    return
            elif self.path == "/api/levels":
                name, level = body["agent"], body["level"]
                if not isinstance(name, str) or type(level) is not int or not 1 <= level <= 5:
                    raise ValueError
                protocol.rpc("set_level", {"agent": name, "level": level}, autostart=False)
            else:
                self.send_error(404)
                return
        except (ValueError, KeyError, TypeError):
            self._send(400, {"error": "Invalid request"})
        except (OSError, protocol.DaemonError):
            self._send(503, {"error": "Request failed. Refresh the queue to check its state."})
        else:
            self._send(200, {"ok": True})

    def log_message(self, *args: object) -> None:
        pass


def serve(port: int, log_dir: Path | None) -> None:
    if not 0 <= port <= 65535:
        raise OSError("port must be between 0 and 65535")
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        protocol.ensure_daemon()
        if log_dir:
            log_dir.mkdir(parents=True, exist_ok=True)
        stop = threading.Event()
        threading.Thread(target=metrics.collect, args=(stop, log_dir), daemon=True).start()
        print(f"matcha dashboard at http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        finally:
            stop.set()
