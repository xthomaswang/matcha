"""Process control: starting, watching, stopping and finalising job processes, one scheduling pass at a time.

Owns: the JobControl mixin of the daemon (launch with the GPU lock and the job environment, reaping, hard
walltimes, SIGTERM/SIGKILL stops, SIGSTOP/SIGCONT for p0 jobs, cron children, dependencies, adopting jobs
after a daemon restart), the per-job files beside the log (exit status, the submitter's environment) and
applying the decisions of sched.py to the database.
Does not own: the decisions themselves (sched.py), the RPC server (server.py), daemon lifecycle (daemon.py).
"""
from __future__ import annotations

import ctypes
import datetime as dt
import fnmatch
import json
import os
import re
import signal
import subprocess
import threading
from pathlib import Path
from typing import Any

from . import config, db, lock, sched


def pgid_alive(pgid: int | None) -> bool:
    if not pgid or pgid <= 0:
        return False
    try:
        os.killpg(int(pgid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def killpg_safe(pgid: int | None, sig: int) -> bool:
    if not pgid or pgid <= 0:
        return False
    try:
        os.killpg(int(pgid), sig)
        return True
    except (ProcessLookupError, OSError):
        return False


def power_ok() -> tuple[bool, str]:
    """Return (ok, detail) for night-partition power policy (AC or >= 40% battery)."""
    pfile = config.env("POWER_FILE") or os.environ.get("NIGHT_POWER_FILE")
    if pfile:
        try:
            text = Path(pfile).read_text(encoding="utf-8").strip()
            parts = text.split()
            pct = int(parts[0])
            src = parts[1].lower() if len(parts) > 1 else "batt"
            ok = (src == "ac") or (pct >= 40)
            return ok, f"{pct}% {src}"
        except (OSError, ValueError, IndexError):
            return True, "unknown"
    try:
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"(\d+)%", out)
        pct = int(m.group(1)) if m else 100
        src = "ac" if "AC Power" in out else "batt"
        return (src == "ac" or pct >= 40), f"{pct}% {src}"
    except (OSError, subprocess.TimeoutExpired):
        return True, "unknown"


def cpu_full(recent: int) -> bool:
    """Whether the CPUs are full: the 1-minute load average, plus `recent` jobs too new to show in it, exceeds the cores."""
    return os.getloadavg()[0] + recent > (os.cpu_count() or 1)


def memory_tight() -> bool:
    """Whether macOS reports memory pressure (its level: 1 normal, 2 warning, 4 critical). Unreadable counts as tight."""
    level, size = ctypes.c_int(), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
    failed = ctypes.CDLL(None).sysctlbyname(
        b"kern.memorystatus_vm_pressure_level", ctypes.byref(level), ctypes.byref(size), None, ctypes.c_size_t(0))
    return failed != 0 or level.value != 1


def _parse_dependency(dep: str | None) -> tuple[str, list[int]] | None:
    if not dep:
        return None
    raw = dep.strip()
    if ":" in raw:
        kind, rest = raw.split(":", 1)
        kind = kind.strip().lower()
    else:
        kind, rest = "afterok", raw
    if kind not in ("afterok", "afterany"):
        raise ValueError(f"unsupported dependency type {kind!r}; use afterok:<id> or afterany:<id>")
    ids = [int(tok.strip()) for tok in rest.split(",") if tok.strip()]
    if not ids:
        raise ValueError(f"no job ids in dependency {dep!r}")
    return kind, ids


# Jobs run under this shell line, which records the command's exit status in a file: a daemon that is not the
# job's parent (it restarted while the job ran) cannot read the status any other way.
_RECORD_EXIT = 'f=$1; shift; "$@"; s=$?; echo "$s" > "$f"; exit "$s"'


def exit_file(job_id: int) -> Path:
    return config.path("log_dir") / f"job-{job_id}.exit"


def env_file(job_id: int) -> Path:
    """The submitter's environment for this job (JSON), kept only while the job waits or runs: it may hold secrets,
    so it never goes into the database."""
    return config.path("log_dir") / f"job-{job_id}.env"


def save_env(job_id: int, text: str) -> None:
    """Write a job's environment file, readable by its owner only from the moment it exists."""
    path = env_file(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        _unlink(path)
        raise


def sweep_env_files() -> None:
    """Delete the environment files of jobs that are no longer active: left behind when a daemon stopped between
    writing or removing one and saving the job's state."""
    with db.connect() as conn:
        active = {j["id"] for j in db.list_active_jobs(conn)}
    for path in config.path("log_dir").glob("job-*.env"):
        m = re.fullmatch(r"job-(\d+)\.env", path.name)
        if m and int(m.group(1)) not in active:
            _unlink(path)


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _read_exit(job_id: int) -> int | None:
    try:
        return int(exit_file(job_id).read_text().strip())
    except (OSError, ValueError):
        return None


# Variables that describe one job. A job submitted from inside another job inherits the outer job's values with
# the submitter's environment; they are removed before the inner job's own are set.
_JOB_VARS = tuple(
    config.env_name(k)
    for k in ("JOB_ID", "JOB_NAME", "JOB_ACCOUNT", "JOB_PARTITION", "SUBMIT_DIR", "CPUS_PER_TASK", "TIME_LIMIT")
)


def _base_environ(job_id: int) -> dict[str, str]:
    """The environment the job was submitted from (the daemon's own for a job without a readable file: submitted
    by an older version, or the file was lost), without the job variables of an outer job."""
    try:
        saved = json.loads(env_file(job_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = None
    env = {str(k): str(v) for k, v in saved.items()} if isinstance(saved, dict) else os.environ.copy()
    for k in _JOB_VARS:
        env.pop(k, None)
    return env


class JobControl:
    """Mixin of MatchaDaemon: everything that touches job processes. Expects self._lock, self._procs, self.wake."""

    _lock: threading.RLock
    _procs: dict[int, subprocess.Popen[bytes]]

    def tick(self) -> None:
        with self._lock:
            ref_dt = config.now_dt()
            now = ref_dt.timestamp()
            with db.connect(autocommit=True) as conn:  # starting and stopping processes cannot be rolled back
                # The lock serializes job changes. Refresh only when an earlier phase wrote to SQLite.
                active = db.list_active_jobs(conn)
                for phase, clock in (
                    (self._reap_finished, now),
                    (self._resume_preempted, now),
                    (self._enforce_walltimes, now),
                    (self._spawn_cron_jobs, ref_dt),
                    (self._resolve_dependencies, now),
                    (self._handle_preemption, ref_dt),
                ):
                    if not active:
                        return
                    changes = conn.total_changes
                    phase(conn, clock, active)
                    if conn.total_changes != changes:
                        active = db.list_active_jobs(conn)
                self._dispatch_with_backfill(conn, ref_dt, active)

    # --- scheduler phases ---

    def _finalize_job(
        self,
        conn: Any,
        j: dict[str, Any],
        now: float,
        rc: int | None,
        default_state: str | None = None,
        reason: str | None = None,
    ) -> None:
        _unlink(exit_file(j["id"]))
        elapsed = j["elapsed_s"]
        if j["started_at"] and j["state"] != "SUSPENDED":
            elapsed += max(0.0, now - float(j["started_at"]))
        if j["state"] == "COMPLETING" and j.get("stop_target") == "PENDING":
            db.update_job(
                conn,
                j["id"],
                state="PENDING",
                started_at=None,
                ended_at=None,
                pgid=None,
                exit_code=None,
                stop_target=None,
                stop_deadline=None,
                elapsed_s=elapsed,
                state_reason=j.get("state_reason") or "Requeued",
                took_lock=0,
            )
            if j["took_lock"]:
                lock.release_lock(j["id"])
            db.record_event(conn, j["id"], "REQUEUED", j.get("state_reason") or "")
            return

        _unlink(env_file(j["id"]))  # the job has ended (requeued jobs keep theirs above)
        if default_state:
            final_state = default_state
            final_reason = reason if reason is not None else j.get("state_reason")
        elif j["state"] == "COMPLETING":
            final_state = j.get("stop_target") or "CANCELLED"
            final_reason = j.get("state_reason")
        else:
            final_state = "COMPLETED" if rc == 0 else "FAILED"
            final_reason = None if rc == 0 else f"ExitCode:{rc}"

        exit_out = rc
        if rc is not None and rc < 0:
            exit_out = 128 - rc
        if final_state == "TIMEOUT" and exit_out is None:
            exit_out = 124
        elif final_state == "CANCELLED" and exit_out is None:
            exit_out = 130

        db.update_job(
            conn,
            j["id"],
            state=final_state,
            state_reason=final_reason,
            ended_at=now,
            elapsed_s=elapsed,
            exit_code=exit_out,
            pgid=None,
            stop_target=None,
            stop_deadline=None,
            took_lock=0,
        )
        if j["took_lock"]:
            lock.release_lock(j["id"])
        db.record_event(conn, j["id"], final_state, final_reason or "")

    def _resume_preempted(self, conn: Any, now: float, active: list[sched.Job]) -> None:
        # Retry each pass: another tool may still have the lock when the owner finishes.
        active_ids = {j["id"] for j in active}
        for v in active:
            ended_id = v.get("preempted_by")
            if v["state"] == "SUSPENDED" and ended_id not in active_ids:
                if v["took_lock"] and "gpu" in config.lane_set(v["lanes"]):
                    err = lock.acquire_lock(v["id"], v["agent"], v["name"], v["time_limit_s"])
                    if err is not None:
                        if v["state_reason"] != f"WaitLock:{err}":
                            db.update_job(conn, v["id"], state_reason=f"WaitLock:{err}")
                        continue
                if v["pgid"]:
                    killpg_safe(v["pgid"], signal.SIGCONT)
                db.update_job(
                    conn,
                    v["id"],
                    state="RUNNING",
                    started_at=now,
                    preempted_by=None,
                    state_reason=None,
                )
                db.record_event(conn, v["id"], "RESUMED", f"job {ended_id} ended")

    def _begin_stop(self, conn: Any, j: dict[str, Any], now: float, target_state: str, reason: str) -> None:
        if j["mode"] in ("alloc", "test") or not j["pgid"]:
            self._finalize_job(conn, j, now, rc=None, default_state=target_state, reason=reason)
            return
        if j["state"] == "COMPLETING":
            return
        if j["state"] == "SUSPENDED":
            killpg_safe(j["pgid"], signal.SIGCONT)
        killpg_safe(j["pgid"], signal.SIGTERM)
        deadline = now + max(1, int(j.get("grace_s") or config.DEFAULT_GRACE_S))
        db.update_job(
            conn,
            j["id"],
            state="COMPLETING",
            state_reason=reason,
            stop_target=target_state,
            stop_deadline=deadline,
            preempted_by=None,
        )
        db.record_event(conn, j["id"], "COMPLETING", f"{target_state}: {reason}")

    def _reap_finished(self, conn: Any, now: float, active: list[sched.Job]) -> None:
        for j in active:
            if j["state"] not in db.RUNNING_STATES:
                continue
            if j["mode"] not in ("run", "submit"):
                continue
            jid = j["id"]
            proc = self._procs.get(jid)
            pgid = j["pgid"]
            if proc is not None:
                rc = proc.poll()
                if rc is None:
                    continue
                # The wrapper can exit before background children. Keep the booking and
                # enforce the same deadline until the entire process group has exited.
                if pgid_alive(pgid):
                    continue
                self._procs.pop(jid, None)
                self._finalize_job(conn, j, now, rc=rc)
            elif not pgid_alive(pgid):
                # Started by an earlier daemon (this one restarted while it ran): its status is in its exit file.
                if j["state"] == "COMPLETING":
                    self._finalize_job(conn, j, now, rc=None, default_state=j.get("stop_target") or "FAILED", reason=j.get("state_reason"))
                elif (rc := _read_exit(jid)) is not None:
                    self._finalize_job(conn, j, now, rc=rc)
                else:
                    self._finalize_job(conn, j, now, rc=None, default_state="FAILED", reason="DaemonRestartLost")

    def _enforce_walltimes(self, conn: Any, now: float, active: list[sched.Job]) -> None:
        for j in active:
            if j["state"] == "COMPLETING":
                deadline = j.get("stop_deadline")
                if deadline is not None and now >= float(deadline):
                    killpg_safe(j["pgid"], signal.SIGKILL)
                continue
            if j["state"] != "RUNNING":
                continue
            limit = int(j["time_limit_s"] or 0)
            if limit <= 0:
                continue
            elapsed = float(j["elapsed_s"] or 0.0) + (max(0.0, now - float(j["started_at"])) if j["started_at"] else 0.0)
            if elapsed >= limit:
                if j["soft_time"]:
                    if j.get("state_reason") != "OverTime":
                        db.update_job(conn, j["id"], state_reason="OverTime")
                else:
                    self._begin_stop(conn, j, now, target_state="TIMEOUT", reason="TimeLimit")

    def _spawn_cron_jobs(self, conn: Any, ref_dt: dt.datetime, active: list[sched.Job]) -> None:
        now = ref_dt.timestamp()
        busy_parents = {
            j["parent_id"]
            for j in active
            if j.get("parent_id") is not None and j["state"] in ("PENDING", "RUNNING", "SUSPENDED", "COMPLETING")
        }
        for tmpl in active:
            if tmpl["state"] != "SCHEDULED" or not tmpl.get("cron_expr"):
                continue
            next_at = tmpl.get("next_run_at")
            if next_at is None or now < float(next_at):
                continue
            if tmpl["id"] not in busy_parents:
                run_id = db.insert_job(
                    conn,
                    name=tmpl["name"],
                    reason=tmpl["reason"],
                    agent=tmpl["agent"],
                    priority=tmpl["priority"],
                    partition=tmpl["partition"],
                    lanes=tmpl["lanes"],
                    mode="submit",
                    command_json=tmpl["command_json"],
                    cwd=tmpl["cwd"],
                    env_json=tmpl["env_json"],
                    log_path=tmpl["log_path"],  # the template's -o, else job-ID.log once the run starts
                    state="PENDING",
                    state_reason="CronTriggered",
                    submitted_at=now,
                    time_limit_s=tmpl["time_limit_s"],
                    grace_s=tmpl["grace_s"],
                    soft_time=1 if tmpl["soft_time"] else 0,
                    requeue=1 if tmpl["requeue"] else 0,
                    preempt_mode=tmpl["preempt_mode"],
                    parent_id=tmpl["id"],
                )
                # Each run gets its own copy of the template's environment, so it ends with the run and a run
                # still waiting when the cron job is cancelled keeps it.
                try:
                    save_env(run_id, env_file(tmpl["id"]).read_text(encoding="utf-8"))
                except OSError:
                    pass
            try:
                nxt = config.next_cron_time(tmpl["cron_expr"], ref_dt)
            except ValueError as err:  # no matching time within a year: a 29 February schedule after it ran
                self._finalize_job(conn, tmpl, now, rc=None, default_state="FAILED", reason=f"CronError:{err}")
                continue
            db.update_job(conn, tmpl["id"], next_run_at=nxt)

    def _resolve_dependencies(self, conn: Any, now: float, active: list[sched.Job]) -> None:
        """Mark pending jobs whose dependency is unmet (reason Dependency), clear the mark once it is met, and
        cancel those whose dependency can never be met."""
        for j in active:
            if j["state"] != "PENDING":
                continue
            dep = j.get("dependency")
            if not dep:
                continue
            try:
                parsed = _parse_dependency(dep)
            except ValueError as err:
                self._finalize_job(conn, j, now, rc=None, default_state="CANCELLED", reason=str(err))
                continue
            assert parsed is not None
            kind, pids = parsed
            parents = [db.get_job(conn, pid) for pid in pids]
            if any(p is None for p in parents):
                self._finalize_job(conn, j, now, rc=None, default_state="CANCELLED", reason="DependencyNotFound")
                continue
            assert all(p is not None for p in parents)
            if kind == "afterok" and any(p["state"] in ("FAILED", "CANCELLED", "TIMEOUT", "PREEMPTED") for p in parents if p is not None):
                self._finalize_job(conn, j, now, rc=None, default_state="CANCELLED", reason="DependencyNeverSatisfied")
                continue
            if kind == "afterok":
                ok = all(p is not None and p["state"] == "COMPLETED" for p in parents)
            else:
                ok = all(p is not None and p["state"] in db.TERMINAL_STATES for p in parents)
            if not ok:
                if j.get("state_reason") != "Dependency":
                    db.update_job(conn, j["id"], state_reason="Dependency")
            elif j.get("state_reason") == "Dependency":
                db.update_job(conn, j["id"], state_reason=None)

    def _blocked(self, active: list[dict[str, Any]], ref_dt: dt.datetime) -> Any:
        night_work = sched.night_has_work(active, ref_dt)
        return lambda j: sched.blocked_reason(j, ref_dt, night_work, lambda: power_ok()[0])

    def _handle_preemption(self, conn: Any, ref_dt: dt.datetime, active: list[sched.Job]) -> None:
        now = ref_dt.timestamp()
        for action, v, w, target in sched.preemptions(active, self._blocked(active, ref_dt)):
            if action == "suspend":
                if v["pgid"]:
                    killpg_safe(v["pgid"], signal.SIGSTOP)
                elapsed = float(v["elapsed_s"] or 0.0) + (max(0.0, now - float(v["started_at"])) if v["started_at"] else 0.0)
                if v["took_lock"]:
                    lock.release_lock(v["id"])
                db.update_job(
                    conn,
                    v["id"],
                    state="SUSPENDED",
                    elapsed_s=elapsed,
                    preempted_by=w["id"],
                    state_reason=f"PreemptedBy:{w['id']}",
                )
                db.record_event(conn, v["id"], "SUSPENDED", f"PreemptedBy:{w['id']}")
            else:
                self._begin_stop(conn, v, now, target_state=target, reason=f"PreemptedBy:{w['id']}")

    def _fail_launch(self, conn: Any, j: dict[str, Any], now: float, need_lock: bool, rc: int, reason: str) -> None:
        """End a job that could not be started, letting go of the GPU lock taken for it."""
        if need_lock:
            lock.release_lock(j["id"])
        self._finalize_job(conn, j, now, rc=rc, default_state="FAILED", reason=reason)

    def _launch_job(self, conn: Any, j: dict[str, Any], now: float) -> bool:
        L = config.lane_set(j["lanes"])
        need_lock = ("gpu" in L) and (j["mode"] != "test") and j["lanes"] != config.SHARE
        if j["lanes"] == config.SHARE:  # leaves the lock to the GPU job beside it, but respects another tool's
            cur = lock.read_lock()
            holder = db.get_job(conn, int(cur["job_id"])) if cur and cur.get("job_id", "").isdigit() else None
            if cur and not (holder and holder["state"] in db.RUNNING_STATES):
                db.update_job(conn, j["id"], state_reason=f"GpuLock:held by {cur.get('holder', '?')!r}")
                return False
        if need_lock:
            err = lock.acquire_lock(j["id"], j["agent"], j["name"], int(j["time_limit_s"] or 0))
            if err is not None:
                db.update_job(conn, j["id"], state_reason=f"GpuLock:{err}")
                return False

        if j["mode"] in ("alloc", "test"):
            db.update_job(
                conn,
                j["id"],
                state="RUNNING",
                started_at=now,
                state_reason=None,
                took_lock=1 if need_lock else 0,
            )
            db.record_event(conn, j["id"], "RUNNING", j["mode"])
            return True

        cmd = j.get("command") or []
        if not cmd:
            self._fail_launch(conn, j, now, need_lock, rc=2, reason="EmptyCommand")
            return False

        log_dir = config.path("log_dir")
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = j.get("log_path") or str(log_dir / f"job-{j['id']}.log")

        cwd = j.get("cwd") or str(Path.home())
        if not os.path.isdir(cwd):  # False, not an error, for a directory this daemon may not look into
            try:  # no mkdir: the log may lie under the missing directory, which must not come back
                with open(log_path, "ab") as lf:
                    lf.write(f"[{config.PROG}d] working directory {cwd} is missing: not running {cmd!r}\n".encode("utf-8", errors="replace"))
            except (OSError, ValueError):
                pass
            self._fail_launch(conn, j, now, need_lock, rc=127, reason=f"ChdirError:{cwd}")
            return False

        env = _base_environ(j["id"])
        if j.get("env_json"):
            try:
                extra_env = json.loads(j["env_json"])
                if isinstance(extra_env, dict):
                    env.update({str(k): str(v) for k, v in extra_env.items()})
            except ValueError:
                pass
        env["GPU_HOLDER"] = j["agent"]
        env[config.env_name("JOB_ID")] = str(j["id"])
        env[config.env_name("JOB_NAME")] = j["name"]
        env[config.env_name("JOB_ACCOUNT")] = j["agent"]
        env[config.env_name("JOB_PARTITION")] = j["partition"]
        if j["time_limit_s"]:
            env[config.env_name("TIME_LIMIT")] = str(j["time_limit_s"])
        env["PWD"] = cwd

        try:  # a bad -o path fails this job only and the pass goes on (ValueError: a NUL byte in the path)
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            lf = open(log_path, "ab", buffering=0)
        except (OSError, ValueError) as exc:
            self._fail_launch(conn, j, now, need_lock, rc=127, reason=f"LogOpenError:{exc}")
            return False

        _unlink(exit_file(j["id"]))
        try:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", _RECORD_EXIT, "sh", str(exit_file(j["id"])), *cmd],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        except (OSError, ValueError) as exc:  # ValueError: a NUL byte in the command or its environment
            lf.write(f"[{config.PROG}d] failed to exec {cmd!r}: {exc}\n".encode("utf-8", errors="replace"))
            lf.close()
            self._fail_launch(conn, j, now, need_lock, rc=127, reason=f"ExecError:{exc}")
            return False
        lf.close()

        self._procs[j["id"]] = proc
        db.update_job(
            conn,
            j["id"],
            state="RUNNING",
            started_at=now,
            pgid=proc.pid,
            log_path=log_path,
            state_reason=None,
            took_lock=1 if need_lock else 0,
        )
        db.record_event(conn, j["id"], "RUNNING", f"pgid={proc.pid}")
        return True

    def _dispatch_with_backfill(self, conn: Any, ref_dt: dt.datetime, active: list[sched.Job]) -> None:
        now = ref_dt.timestamp()
        reasons = sched.dispatch(active, now, self._blocked(active, ref_dt), lambda j: self._launch_job(conn, j, now), cpu_full, memory_tight)
        for j in active:
            why = reasons.get(j["id"])
            if why is not None and why != j.get("state_reason"):
                db.update_job(conn, j["id"], state_reason=why)

    def cancel_jobs(
        self,
        job_ids: list[int] | None = None,
        name: str | None = None,
        agent: str | None = None,
        partition: str | None = None,
        cancel_all: bool = False,
        reason: str = "UserCancelled",
    ) -> list[dict[str, Any]]:
        if sum(map(bool, (job_ids, name, agent, partition, cancel_all))) != 1:
            raise ValueError("choose exactly one cancel selector: job IDs, name, account, partition or all")
        cancelled: list[dict[str, Any]] = []
        with self._lock:
            now = config.now_ts()
            with db.connect(autocommit=True) as conn:  # signals sent and files removed cannot be rolled back
                for j in db.list_active_jobs(conn):
                    if job_ids and j["id"] not in job_ids:
                        continue
                    if name and not fnmatch.fnmatchcase(j["name"], name):
                        continue
                    if agent and j["agent"].lower() != agent.lower():
                        continue
                    if partition and j["partition"] != partition:
                        continue
                    if j["state"] in ("PENDING", "SCHEDULED"):
                        self._finalize_job(conn, j, now, rc=None, default_state="CANCELLED", reason=reason)
                    elif j["state"] in ("RUNNING", "SUSPENDED"):
                        self._begin_stop(conn, j, now, target_state="CANCELLED", reason=reason)
                    elif j["state"] == "COMPLETING":
                        db.update_job(conn, j["id"], stop_target="CANCELLED", state_reason=reason)
                    updated = db.get_job(conn, j["id"])
                    if updated:
                        cancelled.append(updated)
        self.wake()
        return cancelled
