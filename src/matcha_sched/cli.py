"""The commands: mrun, mbatch, malloc, mqueue, mcancel, macct, minfo, mcontrol, and the umbrella `matcha` verbs.

Owns: argument parsing per command, the table of spellings it refuses (with the one line each gets), turning
arguments into RPC requests, and all text/JSON output.
Does not own: any scheduling state; everything goes through the daemon over protocol.rpc.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import config, db, protocol

_SGR = {
    "bold": "1",
    "dim": "2",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "blue": "34",
    "magenta": "35",
    "cyan": "36",
}


def _color_on() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return bool(os.environ.get("FORCE_COLOR")) or (sys.stdout.isatty() and os.environ.get("TERM") != "dumb")


def c(text: str, *styles: str) -> str:
    if not _color_on() or not styles:
        return text
    return f"\033[{';'.join(_SGR[s] for s in styles)}m{text}\033[0m"


def _state_short(st: str) -> str:
    return {
        "RUNNING": "R",
        "PENDING": "PD",
        "SUSPENDED": "S",
        "COMPLETING": "CG",
        "SCHEDULED": "CRON",
        "COMPLETED": "CD",
        "FAILED": "F",
        "CANCELLED": "CA",
        "TIMEOUT": "TO",
        "PREEMPTED": "PR",
    }.get(st, st[:4])


def _c_state(st: str) -> str:
    short = _state_short(st)
    if st == "RUNNING":
        return c(short, "green", "bold")
    if st in ("PENDING", "SCHEDULED"):
        return c(short, "yellow")
    if st in ("SUSPENDED", "COMPLETING"):
        return c(short, "cyan", "bold")
    if st == "COMPLETED":
        return c(short, "green")
    return c(short, "red")


def _c_pri(p: int) -> str:
    styles = ("red", "bold") if p <= 1 else ("yellow",) if p <= 2 else ()
    return c(f"p{p}", *styles)


def _res_label(lanes: str) -> str:
    return "excl" if lanes == config.EXCLUSIVE else lanes


def _c_res(res: str) -> str:
    return c(res, "magenta" if res.strip() in ("gpu", config.SHARE) else "blue" if res.strip() == "cpu" else "cyan")


AGENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_", "CODEX_", "ANTIGRAVITY", "GEMINI_CLI")  # set in coding agents' shells
AGENT_PROCS = {"claude", "codex", "agy", "gemini"}  # coding agents that run commands as their child processes


def _ancestors() -> list[str]:
    """Executable names of this process's ancestors, nearest first ([] if `ps` fails)."""
    try:
        out = subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    procs: dict[int, tuple[int, str]] = {}
    for line in out.splitlines():
        f = line.split(None, 2)
        if len(f) == 3 and f[0].isdigit() and f[1].isdigit():
            procs[int(f[0])] = (int(f[1]), os.path.basename(f[2].strip()).lower())
    names, pid = [], os.getppid()
    while pid > 1 and pid in procs and len(names) < 64:
        pid, name = procs[pid]
        names.append(name)
    return names


def not_owner_terminal() -> str | None:
    """Why this command does not come from the owner's own terminal, or None if it does.

    Coding agents run commands without a terminal, mark their shell's environment, or are an ancestor process.
    """
    if not config.settings().get("owner_check", True):
        return None
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return "has no terminal"
    marks = sorted(k for k in os.environ if k.startswith(AGENT_ENV))
    if marks:
        return f"runs in a coding agent's shell (${marks[0]} is set)"
    agents = [n for n in _ancestors() if n in AGENT_PROCS]
    return f"runs under {agents[0]}" if agents else None


def _agent_of(args: argparse.Namespace) -> str:
    name = (getattr(args, "account", None) or os.environ.get("GPU_HOLDER") or "").strip()
    if name and name.lower() != config.USER:
        return name
    why = not_owner_terminal()
    if why:
        raise _fail(Path(sys.argv[0]).name, f"name yourself with -A AGENT (for example -A builder): "
                    f"`{config.USER}` (p{config.USER_LEVEL}) is the owner's own terminal, and this command {why}")
    return config.USER


def _resolve_lanes(args: argparse.Namespace) -> str:
    gpus = getattr(args, "gpus", None)
    if gpus is not None and gpus != 1:
        raise ValueError(f"--gpus={gpus}: this machine has one GPU; use -G")
    cpus = getattr(args, "cpus_per_task", None)
    if cpus is not None and cpus < 1:
        raise ValueError("--cpus-per-task must be a positive number")
    lanes = config.parse_lanes(
        getattr(args, "gpu", False) or gpus is not None,
        getattr(args, "cpu", False) or cpus is not None,
        getattr(args, "gres", None),
        getattr(args, "exclusive", False),
        getattr(args, "share", False),
    )
    if lanes == config.EXCLUSIVE:
        print(f"[{config.PROG}] --exclusive blocks both CPU and GPU jobs. "
              "Use it for timing only. For ordinary model runs use -G.", file=sys.stderr)
    return lanes


def _live_elapsed(j: dict[str, Any], now: float) -> float:
    el = float(j.get("elapsed_s") or 0.0)
    if j.get("state") in ("RUNNING", "COMPLETING") and j.get("started_at"):
        el += max(0.0, now - float(j["started_at"]))
    return el


def _print_queue(res: dict[str, Any], as_json: bool = False, show_header: bool = False) -> None:
    jobs = res.get("jobs") or []
    now = float(res.get("now") or config.now_ts())
    lk = res.get("lock")
    if as_json:
        print(json.dumps({"now": now, "lock": lk, "jobs": jobs}, indent=2))
        return
    if show_header:
        live = [j for j in jobs if j["state"] in ("RUNNING", "COMPLETING")]
        excl_h = [j["agent"] for j in live if j["lanes"] == config.EXCLUSIVE]
        gpu_h = [j["agent"] for j in live if j["lanes"] in ("gpu", config.SHARE)]
        n_cpu = sum(1 for j in live if j["lanes"] == "cpu")
        ref_dt = config.ts_to_dt(now) or config.now_dt()
        lk_str = lk.get("holder") if lk else "free"
        if excl_h:
            lane_str = f"{c('exclusive', 'cyan')}: {c(', '.join(excl_h), 'yellow')} (nothing else starts)"
        else:
            lane_str = f"{c('gpu', 'magenta')}: {c(', '.join(gpu_h) or 'free', 'yellow' if gpu_h else 'green')}"
        print(
            f"{c(f'{ref_dt:%Y-%m-%d %H:%M}', 'bold')}  {lane_str}  |  "
            f"{c('cpu', 'blue')}: {n_cpu} running  |  "
            f".gpu-lock: {c(lk_str, 'yellow' if lk else 'green')}"
        )
    if not jobs:
        print(c("  (queue empty)", "dim"))
        return
    print(f"{'JOBID':>6}  {'PART':<7} {'RES':<5} {'PRI':<3} {'ST':<4} {'ACCOUNT':<16} {'NAME':<20} {'TIME':>8}  {'LIMIT':>8}  {'REASON'}")
    for j in jobs:
        el = config.fmt_duration(_live_elapsed(j, now)) if j["state"] in ("RUNNING", "SUSPENDED", "COMPLETING") else "00:00"
        lim = config.fmt_duration(j["time_limit_s"]) if j.get("time_limit_s") else "UNLIM"
        if j.get("soft_time") and j.get("time_limit_s"):
            lim += "~"
        reason = j.get("state_reason") or j.get("reason") or ""
        if j["state"] == "PENDING":
            age = config.fmt_duration(max(0, now - j["submitted_at"]))
            reason = f"{reason} (submitted {age} ago)"
        if j["state"] == "SCHEDULED" and j.get("next_run_at"):
            ndt = config.ts_to_dt(j["next_run_at"])
            reason = f"cron:{j['cron_expr']} next:{ndt:%m-%d %H:%M}" if ndt else f"cron:{j['cron_expr']}"
        res_col = _c_res(f"{_res_label(j['lanes']):<5}")
        st_col = _c_state(f"{_state_short(j['state']):<4}")
        print(
            f"{j['id']:>6}  {j['partition']:<7} {res_col} {_c_pri(j['priority'])} "
            f"{st_col} {j['agent'][:16]:<16} {j['name'][:20]:<20} "
            f"{el:>8}  {lim:>8}  {reason}"
        )


def cmd_queue(args: argparse.Namespace) -> int:
    res = protocol.rpc(
        "queue",
        {
            "all": getattr(args, "all", False),
            "partition": getattr(args, "partition", None),
            "agent": getattr(args, "account", None),
        },
    )
    _print_queue(res, as_json=getattr(args, "json", False), show_header=getattr(args, "_header", False))
    return 0


def _resolve_script(cmd: list[str], cwd: str) -> list[str]:
    """`srun job.sh` / `sbatch job.sh`: a first word that is not on PATH but is a file in the working directory."""
    first = cmd[0]
    path = Path(cwd) / first
    if "/" in first or shutil.which(first) or not path.is_file():
        return cmd
    if os.access(path, os.X_OK):
        return [str(path), *cmd[1:]]
    with open(path, encoding="utf-8", errors="replace") as f:
        line = f.readline().strip()
    if not line.startswith("#!"):
        raise ValueError(f"{first} is not executable and has no #! line; chmod +x it or use --wrap 'sh {first}'")
    return [*shlex.split(line[2:]), str(path), *cmd[1:]]


def _abspath(path: str, base: str) -> str:
    """`path` as Slurm reads a -D or -o value: `~` expanded, a relative path taken from `base`."""
    return os.path.normpath(os.path.join(base, os.path.expanduser(path)))


def _build_submit_params(args: argparse.Namespace, cmd: list[str] | None = None) -> dict[str, Any]:
    lanes = _resolve_lanes(args)
    limit_s = config.parse_duration(args.time) if args.time else 0
    begin_at = config.parse_begin(args.begin) if getattr(args, "begin", None) else None
    submit_dir = os.getcwd()
    # The daemon runs elsewhere (in / under launchd): -D is taken from here, -o from the job's working directory.
    cwd = _abspath(args.chdir, submit_dir) if getattr(args, "chdir", None) else submit_dir
    output = getattr(args, "output", None)
    env = {config.env_name("SUBMIT_DIR"): submit_dir}
    if getattr(args, "cpus_per_task", None):
        env[config.env_name("CPUS_PER_TASK")] = str(args.cpus_per_task)
    out: dict[str, Any] = {
        "lanes": lanes,
        "exclusive": lanes == config.EXCLUSIVE,
        "time_limit_s": limit_s,
        "grace_s": int(getattr(args, "grace", config.DEFAULT_GRACE_S)),
        "soft_time": bool(getattr(args, "soft_time", False)),
        "requeue": bool(getattr(args, "requeue", False)),
        "partition": getattr(args, "partition", "default"),
        "agent": _agent_of(args),
        "name": getattr(args, "job_name", None) or "",
        "reason": getattr(args, "comment", None) or "",
        "cwd": cwd,
        "env": env,
        "begin_at": begin_at,
        "dependency": getattr(args, "dependency", None),
        "cron_expr": getattr(args, "cron", None),
        "output": _abspath(output, cwd) if output else None,
    }
    if cmd is not None:
        if not os.path.isdir(cwd):  # only -D can name a missing one; the job would not run
            raise ValueError(f"-D/--chdir {cwd!r} is not an existing directory")
        out["command"] = _resolve_script(cmd, cwd)
        out["environ"] = dict(os.environ)  # the job runs in this environment (never stored in the database)
    return out


def cmd_submit(args: argparse.Namespace) -> int:
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if args.wrap is not None:
        if cmd:
            print("mbatch: give either --wrap or a command, not both", file=sys.stderr)
            return 2
        cmd = ["/bin/sh", "-c", args.wrap]
        args.job_name = args.job_name or "wrap"  # sbatch's name for --wrap jobs
    if not cmd:
        print("mbatch: missing command (usage: mbatch -c|-G|--exclusive -t DUR [--wrap CMD | -- COMMAND ...])", file=sys.stderr)
        return 2
    try:
        params = _build_submit_params(args, cmd=cmd)
    except ValueError as exc:
        print(f"mbatch: {exc}", file=sys.stderr)
        return 2
    res = protocol.rpc("submit", params)
    job = res["job"]
    print(f"Submitted batch job {job['id']} ({_res_label(job['lanes'])}, p{job['priority']}, {job['state']})")
    if job.get("log_path"):
        print(f"  log: {job['log_path']}", file=sys.stderr)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("mrun: missing command (usage: mrun -c|-G|--exclusive -t DUR -- COMMAND ...)", file=sys.stderr)
        return 2
    try:
        params = _build_submit_params(args, cmd=cmd)
    except ValueError as exc:
        print(f"mrun: {exc}", file=sys.stderr)
        return 2

    cancel_ev = threading.Event()
    prev_handlers: dict[int, Any] = {}

    def _on_sig(_sig: int, _frame: Any) -> None:
        cancel_ev.set()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        prev_handlers[sig] = signal.signal(sig, _on_sig)

    noted_queue = False

    def _on_status(msg: dict[str, Any]) -> None:
        nonlocal noted_queue
        j = msg["job"]
        st = j["state"]
        if st == "PENDING" and not noted_queue:
            print(f"[{config.PROG}] job {j['id']} queued (p{j['priority']}, {_res_label(j['lanes'])}, {j.get('state_reason') or 'waiting'})", file=sys.stderr, flush=True)
            noted_queue = True
        elif st == "RUNNING" and noted_queue:
            wait = max(0, j["started_at"] - j["submitted_at"])
            detail = "" if j["elapsed_s"] else f" after {config.fmt_duration(wait)} in queue"
            print(f"[{config.PROG}] job {j['id']} started{detail}", file=sys.stderr, flush=True)
            noted_queue = False
        elif st == "SUSPENDED":
            print(f"[{config.PROG}] job {j['id']} suspended ({j.get('state_reason')})", file=sys.stderr, flush=True)

    def _on_log(data: bytes) -> None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    try:
        final = protocol.stream_run(params, _on_log, _on_status, cancel_ev)
    finally:
        for sig, h in prev_handlers.items():
            signal.signal(sig, h)

    st = final["state"]
    rc = final.get("exit_code")
    if st == "TIMEOUT":
        print(f"[{config.PROG}] job {final['id']} TIMEOUT (killed after {config.fmt_duration(final['time_limit_s'])})", file=sys.stderr)
        return 124
    if st == "CANCELLED":
        print(f"[{config.PROG}] job {final['id']} CANCELLED ({final.get('state_reason') or ''})", file=sys.stderr)
        return 130
    if st == "PREEMPTED":
        print(f"[{config.PROG}] job {final['id']} PREEMPTED ({final.get('state_reason') or ''})", file=sys.stderr)
        return 143
    return int(rc) if rc is not None else (0 if st == "COMPLETED" else 1)


def cmd_alloc(args: argparse.Namespace) -> int:
    try:
        params = _build_submit_params(args, cmd=None)
    except ValueError as exc:
        print(f"malloc: {exc}", file=sys.stderr)
        return 2
    res = protocol.rpc("alloc", params)
    job = res["job"]
    jid = job["id"]
    if job["state"] == "PENDING":
        print(f"[{config.PROG}] alloc {jid} queued (p{job['priority']}, {_res_label(job['lanes'])}, {job.get('state_reason')})", file=sys.stderr, flush=True)
    try:
        while job["state"] == "PENDING":
            time.sleep(0.25)
            job = protocol.rpc("get_job", {"id": jid})["job"]
    except KeyboardInterrupt:
        protocol.rpc("cancel", {"ids": [jid], "wait": True})
        return 130
    if job["state"] != "RUNNING":
        print(f"malloc: job {jid} ended in state {job['state']} ({job.get('state_reason')})", file=sys.stderr)
        return 1
    lim = config.fmt_duration(job["time_limit_s"])
    print(f"{jid} allocated ({_res_label(job['lanes'])}, p{job['priority']}, {job['agent']}, limit {lim}; release with `mcancel {jid}`)")
    return 0


def cmd_test(args: argparse.Namespace) -> int:
    if not (args.gpu or args.gpus or args.cpu or args.cpus_per_task or args.gres or args.exclusive):
        args.gpu = True
    try:
        lanes = _resolve_lanes(args)
        limit_s = config.parse_duration(args.time) if args.time else 0
    except ValueError as exc:
        print(f"{config.PROG} test: {exc}", file=sys.stderr)
        return 2
    res = protocol.rpc(
        "test",
        {
            "lanes": lanes,
            "exclusive": lanes == config.EXCLUSIVE,
            "time_limit_s": limit_s,
            "agent": _agent_of(args),
            "name": args.job_name or "user-test",
            "reason": args.comment or "user interactive test",
        },
    )
    job = res["job"]
    jid = job["id"]
    deadline = time.monotonic() + 35.0
    while job["state"] == "PENDING" and time.monotonic() < deadline:
        time.sleep(0.1)
        job = protocol.rpc("get_job", {"id": jid})["job"]
    lim = config.fmt_duration(limit_s) if limit_s else "until `mcancel`"
    state = "active" if job["state"] == "RUNNING" else f"queued ({job.get('state_reason') or 'waiting'})"
    print(f"{jid} test {state} ({_res_label(lanes)}, p{job['priority']}, limit={lim}; end with `mcancel {jid}`)")
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    if sum(map(bool, (args.ids, args.name, args.account, args.partition, args.all))) != 1:
        print("mcancel: choose exactly one of JOBID(s), -n NAME, -A ACCOUNT, -p PARTITION, or --all", file=sys.stderr)
        return 2
    res = protocol.rpc(
        "cancel",
        {
            "ids": args.ids,
            "name": args.name,
            "agent": args.account,
            "partition": args.partition,
            "all": args.all,
            "wait": True,
        },
    )
    cancelled = res.get("cancelled") or []
    if not cancelled:
        print("mcancel: no matching active jobs", file=sys.stderr)
        return 1
    for j in cancelled:
        status = "stopping" if j["state"] == "COMPLETING" else "cancelled"
        print(f"{status} {j['id']} ({j['name']}, {j['state']})")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    res = protocol.rpc("get_job", {"id": args.id})
    job = res["job"]
    lp = job.get("log_path")
    if not lp:
        print(f"job {args.id} ({job['mode']}) has no log file", file=sys.stderr)
        return 1
    p = Path(lp)
    if not p.exists():
        print(f"log not created yet: {lp}", file=sys.stderr)
        return 1
    if not args.follow:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        if args.lines:
            lines = lines[-args.lines :]
        for line in lines:
            print(line)
        return 0
    with open(p, "rb") as f:
        if args.lines:
            tail = p.read_text(encoding="utf-8", errors="replace").splitlines()[-args.lines :]
            for line in tail:
                print(line)
            f.seek(0, os.SEEK_END)
        try:
            while True:
                chunk = f.read(65536)
                if chunk:
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
                    continue
                cur = protocol.rpc("get_job", {"id": args.id})["job"]
                if cur["state"] in db.TERMINAL_STATES:
                    rest = f.read()
                    if rest:
                        sys.stdout.buffer.write(rest)
                        sys.stdout.buffer.flush()
                    return 0
                time.sleep(0.15)
        except KeyboardInterrupt:
            return 0


def cmd_acct(args: argparse.Namespace) -> int:
    if args.jobs:
        try:
            ids = [int(x) for x in args.jobs.split(",") if x.strip()]
        except ValueError:
            print(f"macct: -j takes job ids separated by commas, not {args.jobs!r}", file=sys.stderr)
            return 2
        jobs = []
        for jid in ids:
            try:
                jobs.append(protocol.rpc("get_job", {"id": jid})["job"])
            except protocol.DaemonError:
                continue
        jobs = [
            j for j in jobs
            if (not args.account or j["agent"].lower() == args.account.lower())
            and (not args.state or j["state"] == args.state.upper())
        ]
    else:
        res = protocol.rpc(
            "acct",
            {
                "limit": args.limit,
                "since": args.since,
                "agent": args.account,
                "state": args.state,
            },
        )
        jobs = res.get("jobs") or []
    if args.json:
        print(json.dumps(jobs, indent=2))
        return 0
    if not jobs:
        print(c("  (no completed jobs)", "dim"))
        return 0
    print(f"{'JOBID':>6}  {'RES':<5} {'STATE':<10} {'EXIT':>4}  {'ELAPSED':>8}  {'LIMIT':>8}  {'ACCOUNT':<16} {'NAME':<20} {'LOG'}")
    for j in jobs:
        ex = "-" if j.get("exit_code") is None else str(j["exit_code"])
        el = config.fmt_duration(j.get("elapsed_s"))
        lim = config.fmt_duration(j.get("time_limit_s")) if j.get("time_limit_s") else "UNLIM"
        lp = j.get("log_path") or "-"
        res_col = _c_res(f"{_res_label(j['lanes']):<5}")
        print(
            f"{j['id']:>6}  {res_col} {j['state']:<10} {ex:>4}  "
            f"{el:>8}  {lim:>8}  {j['agent'][:16]:<16} {j['name'][:20]:<20} {lp}"
        )
    return 0


def _model_server(port: int) -> str:
    try:
        out = subprocess.run(["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=2).stdout.split()
        return f"up (pid {out[0]})" if out else "down"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def cmd_info(args: argparse.Namespace) -> int:
    res = protocol.rpc("info")
    port = config.settings().get("model_server_port")  # optional: a local model server worth showing here
    server = _model_server(int(port)) if port else None
    if args.json:
        if port:
            res[f"server_{port}"] = server
        print(json.dumps(res, indent=2))
        return 0
    lk = res.get("lock")
    nw = res.get("night_window") or {}
    pwr = res.get("power") or {}
    print(f"{config.PROG}d: pid {res.get('daemon_pid')} | power: {pwr.get('detail', '?')}" + (f" | :{port}: {server}" if port else ""))
    print(f".gpu-lock: {lk['holder']} (job {lk.get('job_id', '?')})" if lk else ".gpu-lock: free")
    print(
        f"night partition: {'ACTIVE' if nw.get('active') else 'idle'} ({nw.get('start', '')[:16]} -> {nw.get('end', '')[:16]}) | "
        f"running: {len(res.get('running') or [])} | pending: {res.get('pending_count', 0)} | cron: {res.get('scheduled_count', 0)}"
    )
    for j in res.get("running") or []:
        el = config.fmt_duration(_live_elapsed(j, float(res["now"])))
        print(f"  running {j['id']}  {_res_label(j['lanes']):<5} p{j['priority']}  {j['agent']}: {j['name']} ({el})")
    return 0


def cmd_levels(args: argparse.Namespace) -> int:
    if args.subcmd == "set":
        res = protocol.rpc("set_level", {"agent": args.agent, "level": args.level})
        print(f"{res['agent']}: p{res['from']} -> p{res['level']}")
        return 0
    res = protocol.rpc("levels")
    agents = res.get("agents") or {}
    for name, info in sorted(agents.items(), key=lambda kv: (kv[1]["level"], kv[0])):
        pats = ", ".join(m + "*" for m in info["match"])
        print(f"p{info['level']}  {name:<16} names: {pats}")
    print(f"p{res.get('default', 3)}  every other name")
    print(f"p{config.USER_LEVEL}  {config.USER:<16} the owner's own terminal (agents always pass -A); `{config.PROG} test` runs at p{config.TEST_LEVEL}")
    return 0


def cmd_asked(args: argparse.Namespace) -> int:
    job_env = config.env("JOB_ID")
    jid = int(args.id) if args.id else (int(job_env) if job_env else None)
    agent = args.account or os.environ.get("GPU_HOLDER")
    if jid is None and not agent:
        print(f"{config.PROG} asked: pass JOBID or -A ACCOUNT (or run inside a job, which has ${config.env_name('JOB_ID')})", file=sys.stderr)
        return 2
    res = protocol.rpc("asked", {"id": jid, "agent": agent})
    asked = res.get("asked")
    if not asked:
        return 1
    print(f"{asked[0]} {asked[1]}")
    return 0


def _show_job(j: dict[str, Any], now: float) -> str:
    """One job in `scontrol show job` style: Key=Value pairs, a few per line."""
    def ts(v: Any) -> str:
        d = config.ts_to_dt(v)
        return f"{d:%Y-%m-%dT%H:%M:%S}" if d else "None"

    lim = config.fmt_duration(j["time_limit_s"]) if j.get("time_limit_s") else "UNLIMITED"
    cmd = " ".join(shlex.quote(a) for a in j["command"]) if j.get("command") else "None"
    rows = [
        [f"JobId={j['id']}", f"JobName={j['name']}"],
        [f"Account={j['agent']}", f"Priority={j['priority']}", f"Partition={j['partition']}", f"Resource={_res_label(j['lanes'])}"],
        [f"JobState={j['state']}", f"Reason={j.get('state_reason') or 'None'}", f"ExitCode={'None' if j.get('exit_code') is None else j['exit_code']}"],
        [f"RunTime={config.fmt_duration(_live_elapsed(j, now))}", f"TimeLimit={lim}{'~' if j.get('soft_time') else ''}", f"Requeue={int(bool(j.get('requeue')))}"],
        [f"SubmitTime={ts(j.get('submitted_at'))}", f"EligibleTime={ts(j.get('begin_at'))}", f"StartTime={ts(j.get('started_at'))}", f"EndTime={ts(j.get('ended_at'))}"],
        [f"Dependency={j.get('dependency') or 'None'}", f"Comment={j.get('reason') or 'None'}"],
        [f"Command={cmd}"],
        [f"WorkDir={j.get('cwd') or 'None'}"],
        [f"StdOut={j.get('log_path') or 'None'}"],
    ]
    return "\n".join(("" if i == 0 else "   ") + " ".join(r) for i, r in enumerate(rows))


def cmd_scontrol(args: argparse.Namespace) -> int:
    job = protocol.rpc("get_job", {"id": args.id})["job"]
    print(_show_job(job, config.now_ts()))
    return 0


def _add_resource_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "-c", dest="cpu", action="store_true",
        help="-c [N], --cpus-per-task[=N]: CPU job (tests, builds, CPU batches); runs alongside everything except an "
        "--exclusive run. matcha does not count or reserve cores; N is only passed to the job as " + config.env_name("CPUS_PER_TASK") + " so a "
        "script can size its thread pool",
    )
    p.add_argument("--cpus-per-task", dest="cpus_per_task", type=int, metavar="N", help=argparse.SUPPRESS)
    p.add_argument(
        "-G", dest="gpu", action="store_true",
        help="-G [1], --gpus[=1]: GPU job, for anything that touches the GPU or the local model server; one at a time, takes .gpu-lock",
    )
    p.add_argument("--share", action="store_true", help="with -G: a small job that may run beside another GPU job (one at a time) instead of waiting for it")
    p.add_argument("--gpus", type=int, metavar="N", help=argparse.SUPPRESS)
    p.add_argument("--gres", metavar="gpu[:1]", help="same as -G")
    p.add_argument("--exclusive", action="store_true", help="whole machine for a timing/benchmark run: starts when nothing else runs, nothing else starts while it runs")


def _add_common_job_flags(p: argparse.ArgumentParser, time_required: bool = True) -> None:
    _add_resource_flags(p)
    p.add_argument("-t", "--time", required=time_required, metavar="DUR", help="HARD walltime limit (30s, 15m, 2h, 90=min, 1:30:00); killed on expiry unless --soft-time")
    p.add_argument("-J", "--job-name", dest="job_name", metavar="NAME", help="short job name shown in mqueue/macct")
    p.add_argument("--comment", metavar="TEXT", help="one-line description of what this job does")
    p.add_argument("-A", "--account", metavar="AGENT", help="agent name; decides the priority level (default: $GPU_HOLDER; required in an agent's shell)")
    p.add_argument("-p", "--partition", default="default", choices=config.PARTITIONS, help="default (run now) or night (night window only)")
    p.add_argument("-d", "--dependency", metavar="DEP", help="wait for job(s): afterok:<id>[,<id>] or afterany:<id>")
    p.add_argument("-b", "--begin", metavar="TIME", help="defer start until +30m, HH:MM, or ISO timestamp")
    p.add_argument("--soft-time", action="store_true", help=f"do not kill at --time; warn via `{config.PROG} asked` instead")
    p.add_argument("--requeue", action="store_true", help="resumable job: requeue back to PENDING if preempted by p1/p2")
    p.add_argument("--grace", type=int, default=config.DEFAULT_GRACE_S, metavar="SEC", help="seconds between SIGTERM and SIGKILL on cancel/timeout (default: 30)")
    p.add_argument("-D", "--chdir", metavar="DIR", help="working directory for the command (default: the current one)")


WHAT_TO_BOOK = (
    "What to book (exactly one is required):\n"
    "  -G               GPU work: training, eval, anything that touches the GPU or the local\n"
    "                   model server. One GPU job at a time; takes .gpu-lock. Does not block CPU jobs.\n"
    "  -G --share       a small GPU job (short, little memory, not timed): runs beside a GPU job instead\n"
    "                   of waiting for it. One at a time; queues as usual while memory is nearly full.\n"
    "  -c [N]           CPU work: tests, builds, CPU batches. Any number run at once; waits only for\n"
    "                   an --exclusive run, or (MachineBusy) while a higher level's job runs and the\n"
    "                   CPUs are full. N is a hint passed as " + config.env_name("CPUS_PER_TASK") + ".\n"
    "                   Neural Engine (Core ML) work books -c too; time it with --exclusive.\n"
    "  --exclusive      timing/benchmark runs that need a quiet machine: starts when nothing else\n"
    "                   runs; nothing else starts while it runs.\n"
    "  (nothing)        reading files, git, single-file checks: run them directly, not through a queue.\n\n"
    "Submit once, even when busy. matcha queues the job automatically. Queue time does not count.\n"
    "Walltime (-t / --time) is a HARD limit: at the limit the job's process group gets\n"
    "SIGTERM, then SIGKILL after --grace (30s), and the job ends as TIMEOUT. --soft-time warns instead.\n"
)

M_COMMANDS = ("mrun", "mbatch", "malloc", "mqueue", "mcancel", "macct", "minfo", "mcontrol")
_UMBRELLA_VERBS = ("test", "logs", "levels", "asked")
_RAW = argparse.RawDescriptionHelpFormatter


def _m_parser(prog: str) -> argparse.ArgumentParser:
    """The parser of one m-command (its --help shows only its own options)."""
    if prog == "mrun":
        p = argparse.ArgumentParser(prog=prog, formatter_class=_RAW, description=(
            "Run a command in the foreground through the queue; streams its output and returns its exit code.\n\n"
            + WHAT_TO_BOOK + "\nExamples:\n"
            "  mrun -G -t 45m -J eval -A antigravity -- python eval.py\n"
            "  mrun -G -t 2h --requeue -- python train.py\n"
            "  mrun -c 8 -t 20m -J pytest -- pytest -n 8\n"
            "  mrun --exclusive -t 30m -J bench -- ./bench.sh\n"
        ))
        _add_common_job_flags(p)
        p.add_argument("command", nargs=argparse.REMAINDER, help="[--] COMMAND [ARGS...]")
        p.set_defaults(fn=cmd_run)
    elif prog == "mbatch":
        p = argparse.ArgumentParser(prog=prog, formatter_class=_RAW, description=(
            "Submit a background batch job; prints its JobID. Output goes to a log file (`"
            + config.PROG + " logs JOBID`).\n\n" + WHAT_TO_BOOK + "\nExamples:\n"
            "  mbatch -G -t 1h -p night -J bench job.sh\n"
            "  mbatch -c -t 10m --wrap 'make -j8 && make test'\n"
            "  mbatch -G -t 45m -p night --cron @nightly -- ./nightly.sh\n"
        ))
        _add_common_job_flags(p)
        p.add_argument("--cron", metavar="EXPR", help="recurring schedule: 5-field cron or @nightly/@daily/@hourly")
        p.add_argument("-o", "--output", metavar="PATH", help="log file path, relative to the job's working directory (default: <log dir>/job-<id>.log)")
        p.add_argument("--wrap", metavar="CMD", help="run CMD through /bin/sh instead of a script or command")
        p.add_argument("command", nargs=argparse.REMAINDER, help="[--] SCRIPT|COMMAND [ARGS...]")
        p.set_defaults(fn=cmd_submit)
    elif prog == "malloc":
        p = argparse.ArgumentParser(prog=prog, formatter_class=_RAW, description=(
            "Wait for and hold a booking without a command; release it with `mcancel JOBID`.\n\n" + WHAT_TO_BOOK
        ))
        _add_common_job_flags(p)
        p.set_defaults(fn=cmd_alloc)
    elif prog == "mqueue":
        p = argparse.ArgumentParser(prog=prog, description="Show running, pending, suspended and cron jobs.")
        p.add_argument("-a", "--all", action="store_true", help="include all active states")
        p.add_argument("-p", "--partition", choices=config.PARTITIONS, help="filter by partition")
        p.add_argument("-A", "--account", metavar="AGENT", help="filter by account (agent)")
        p.add_argument("--json", action="store_true", help="JSON output")
        p.set_defaults(fn=cmd_queue, _header=True)
    elif prog == "mcancel":
        p = argparse.ArgumentParser(prog=prog, description="Cancel pending, running, suspended or cron job(s); kills the whole process group.")
        p.add_argument("ids", nargs="*", type=int, metavar="JOBID", help="job ID(s) to cancel")
        p.add_argument("-n", "--name", metavar="GLOB", help="cancel jobs matching name glob")
        p.add_argument("-A", "--account", metavar="AGENT", help="cancel jobs of this account (agent)")
        p.add_argument("-p", "--partition", choices=config.PARTITIONS, help="cancel jobs in partition")
        p.add_argument("--all", action="store_true", help="cancel all active jobs")
        p.set_defaults(fn=cmd_cancel)
    elif prog == "macct":
        p = argparse.ArgumentParser(prog=prog, description="Show finished, failed, cancelled and timed-out jobs.")
        p.add_argument("--limit", type=int, default=20, metavar="N", help="max rows (default: 20)")
        p.add_argument("--since", metavar="DUR", help="only jobs ended within DUR (e.g. 24h, 7d)")
        p.add_argument("-A", "--account", metavar="AGENT", help="filter by account (agent)")
        p.add_argument("-s", "--state", metavar="STATE", help="filter by state (COMPLETED, FAILED, CANCELLED, TIMEOUT)")
        p.add_argument("-j", "--jobs", metavar="ID[,ID]", help="only these jobs (any state)")
        p.add_argument("--json", action="store_true", help="JSON output")
        p.set_defaults(fn=cmd_acct)
    elif prog == "minfo":
        p = argparse.ArgumentParser(prog=prog, description="Show the daemon, .gpu-lock, power and night-window status.")
        p.add_argument("--json", action="store_true", help="JSON output")
        p.set_defaults(fn=cmd_info)
    elif prog == "mcontrol":
        p = argparse.ArgumentParser(prog=prog, description="`mcontrol show job JOBID`: one job's details as Key=Value.")
        p.add_argument("verb", choices=("show",), help="show")
        p.add_argument("entity", choices=("job",), help="job")
        p.add_argument("id", type=int, metavar="JOBID", help="job ID")
        p.set_defaults(fn=cmd_scontrol)
    else:
        raise ValueError(f"unknown command {prog!r}")
    return p


def cmd_web(args: argparse.Namespace) -> int:
    from .web.server import serve

    try:
        serve(args.port, args.usage_log)
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print(f"matcha web: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_overview(_args: argparse.Namespace) -> int:
    print(_umbrella_parser().description)
    return 0


def _umbrella_parser() -> argparse.ArgumentParser:
    """`matcha` itself: additional tools (web, test, logs, levels, asked)."""
    desc = (
        f"{config.PROG} — a job queue for one Mac's GPU and CPU.\n\n"
        "Commands:\n"
        "  mrun      run a command in the foreground through the queue\n"
        "  mbatch    submit a background batch job -> JobID\n"
        "  malloc    wait for and hold a booking without a command\n"
        "  mqueue    show the queue\n"
        "  mcancel   cancel jobs\n"
        "  macct     finished jobs\n"
        "  minfo     daemon, .gpu-lock, power, night window\n"
        "  mcontrol  `mcontrol show job JOBID`\n\n"
        f"More, as `{config.PROG} <verb>`:\n"
        f"  {config.PROG} web      local dashboard and menu bar data on 127.0.0.1:8765\n"
        f"  {config.PROG} test     hold the GPU (or -c / --exclusive) at p1 for a manual test, until `mcancel`\n"
        f"  {config.PROG} logs     print or follow a job's log\n"
        f"  {config.PROG} levels   list or set agents' priority levels\n"
        f"  {config.PROG} asked    for cooperative jobs: has anyone asked me to yield?\n\n"
        + WHAT_TO_BOOK + "\nEach command has --help."
    )
    ap = argparse.ArgumentParser(prog=config.PROG, description=desc, formatter_class=_RAW)
    ap.set_defaults(fn=cmd_overview)
    sub = ap.add_subparsers(dest="cmd", metavar="<verb>")

    web = sub.add_parser("web", help="serve the dashboard on localhost")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--usage-log", type=Path, metavar="DIR", help="also record hardware samples in daily JSONL files")
    web.set_defaults(fn=cmd_web)

    ts = sub.add_parser("test", help=f"hold the GPU (or -c / --exclusive) at p{config.TEST_LEVEL} for a manual test, until `mcancel`")
    _add_resource_flags(ts)
    ts.add_argument("-t", "--time", metavar="DUR", help="optional hard limit (default: until `mcancel`)")
    ts.add_argument("-A", "--account", metavar="AGENT", help="agent name (default: $GPU_HOLDER; required in an agent's shell)")
    ts.add_argument("-J", "--job-name", dest="job_name", metavar="NAME", help="label")
    ts.add_argument("--comment", metavar="TEXT", help="what you are testing")
    ts.set_defaults(fn=cmd_test)

    lg = sub.add_parser("logs", help="print or follow a job's output log")
    lg.add_argument("id", type=int, metavar="JOBID", help="job ID")
    lg.add_argument("-f", "--follow", action="store_true", help="stream until job completes")
    lg.add_argument("-n", "--lines", type=int, default=0, metavar="N", help="show last N lines")
    lg.set_defaults(fn=cmd_logs)

    lv = sub.add_parser("levels", help="list or set agent priority levels (p1-p5)")
    lv_sub = lv.add_subparsers(dest="subcmd")
    lv_set = lv_sub.add_parser("set", help="set an agent's priority level (1=highest .. 5=lowest)")
    lv_set.add_argument("agent", help="agent name")
    lv_set.add_argument("level", type=int, choices=(1, 2, 3, 4, 5), help="priority level 1..5")
    lv.set_defaults(fn=cmd_levels, subcmd=None)

    ak = sub.add_parser("asked", help="for cooperative scripts: exit 0 and print stop-now/wrap-up when asked to yield")
    ak.add_argument("id", nargs="?", type=int, metavar="JOBID", help=f"job ID (defaults to ${config.env_name('JOB_ID')})")
    ak.add_argument("-A", "--account", metavar="AGENT", help="agent name (defaults to $GPU_HOLDER)")
    ak.set_defaults(fn=cmd_asked)

    ap.set_defaults(subparsers=sub.choices)
    return ap


# --- spellings matcha does not take: one line each, exit 2 (tokens before `--` and before the command only) ---

_JOB_CMDS = ("mrun", "mbatch", "malloc", "test")
_ACCOUNT_CMDS = ("mrun", "mbatch", "malloc", "mqueue", "mcancel", "macct", "asked")
_REJECT: list[tuple[tuple[str, ...], tuple[str, ...], str]] = [
    (_ACCOUNT_CMDS, ("--as",), "--as is now -A/--account (the agent name that sets the priority level)"),
    (_ACCOUNT_CMDS, ("-u", "--user"), "there are accounts (agent names), not users: use -A"),
    (_JOB_CMDS, ("-g", "--gpu"), "{flag} is now -G (anything that touches the GPU or the local model server)"),
    (_JOB_CMDS, ("--cpu",), "--cpu is now -c"),
    (_JOB_CMDS, ("--name",), "--name is now -J/--job-name"),
    (_JOB_CMDS, ("--cwd",), "--cwd is now -D/--chdir"),
    (_JOB_CMDS, ("--reason",), "--reason is now --comment"),
    (("mcancel",), ("-J", "--job-name"), "mcancel takes the job name as -n/--name"),
    (("macct",), ("-n",), "macct takes the row count as --limit N"),
    (_JOB_CMDS, ("--mem", "--mem-per-cpu", "--mem-per-gpu"), "{flag}: memory is not booked; there is one machine and macOS shares its memory"),
    (_JOB_CMDS, ("-n", "--ntasks"), "{flag}: one task per job and cores are not counted; start workers inside the job (-c N passes a thread-count hint)"),
    (_JOB_CMDS, ("-N", "--nodes", "-w", "--nodelist"), "{flag}: there is one machine"),
    (_JOB_CMDS, ("--array",), "--array: no job arrays; submit one job per item"),
    (_JOB_CMDS, ("--export",), "--export: a job always gets the submitter's environment; set extra variables in the command (env VAR=1 cmd)"),
]


def _fail(cmd: str, msg: str) -> SystemExit:
    print(f"{cmd}: {msg}", file=sys.stderr)
    return SystemExit(2)


def _check_argv(cmd: str, argv: list[str], parser: argparse.ArgumentParser) -> list[str]:
    """Reject removed and unsupported spellings with one line each; spell `-c N` / `-G N` the way argparse takes them.

    `cmd` is the m-command or umbrella verb, `argv` its arguments, `parser` its parser.
    """
    who = cmd if cmd in M_COMMANDS else f"{config.PROG} {cmd}"
    takes_value = {o for a in parser._actions if a.nargs != 0 for o in a.option_strings}
    stops_at_command = cmd in ("mrun", "mbatch")
    out: list[str] = []
    hints: list[str] = []
    kinds: set[str] = set()
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--" or (stops_at_command and not tok.startswith("-")):
            out.extend(argv[i:])
            break
        flag, _, val = tok.partition("=") if tok.startswith("--") else (tok, "", "")
        for cmds, flags, msg in _REJECT:
            if cmd in cmds and flag in flags:
                hints.append(msg.format(flag=flag))
        if cmd in _JOB_CMDS:
            m = re.fullmatch(r"(-c|-G)(\d+)", tok)
            if m:
                flag, val = m.group(1), m.group(2)
            if flag in ("-c", "--cpus-per-task", "-G", "--gpus") and not val and i + 1 < len(argv) and argv[i + 1].isdigit():
                i += 1
                val = argv[i]
            if flag in ("-c", "--cpus-per-task", "-G", "--gpus"):
                kind = "c" if flag in ("-c", "--cpus-per-task") else "g"
                kinds.add(kind)
                out.append("-c" if kind == "c" else "-G")
                if val:
                    out.append(f"--{'cpus-per-task' if kind == 'c' else 'gpus'}={val}")
                i += 1
                continue
            if flag in ("-g", "--gpu"):
                kinds.add("g")
            elif flag == "--cpu":
                kinds.add("c")
            elif flag == "--exclusive":
                kinds.add("x")
            elif re.fullmatch(r"-[gGc]{2,}", tok) and "c" in tok and re.search("[gG]", tok):
                kinds.add("gc")
            elif flag == "--gres":
                spec = val or (argv[i + 1] if i + 1 < len(argv) else "")
                toks = set(re.split(r"[,+]", spec.lower()))
                if "both" in toks or ("cpu" in toks and any(t.startswith("gpu") for t in toks)):
                    kinds.add("gc")
                elif "cpu" in toks:
                    hints.append("--gres cpu is now -c")
        out.append(tok)
        if flag in takes_value and not val and i + 1 < len(argv):
            i += 1
            out.append(argv[i])
        i += 1
    if "x" not in kinds and ("gc" in kinds or {"g", "c"} <= kinds):
        raise _fail(who, f"-gc {config.GC_GONE}")
    if hints:
        raise _fail(who, hints[0])
    return out


def parse_args(prog: str, argv: list[str]) -> argparse.Namespace:
    """Parse `argv` for the m-command `prog`, or for the umbrella command when `prog` is anything else."""
    if prog in M_COMMANDS:
        p = _m_parser(prog)
        return p.parse_args(_check_argv(prog, argv, p))
    ap = _umbrella_parser()
    subs = ap.get_default("subparsers")
    if argv and argv[0] in subs:
        return ap.parse_args([argv[0], *_check_argv(argv[0], argv[1:], subs[argv[0]])])
    if argv:  # `matcha mqueue` or `matcha queue`: the command is its own program, not a verb of matcha
        name = argv[0] if argv[0] in M_COMMANDS else f"m{argv[0]}"
        if name in M_COMMANDS:
            raise _fail(config.PROG, f"{name} is a command of its own: run `{name} ...`")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None, prog: str | None = None) -> int:
    """Entry point of every command; without `prog`, the command is the name this program was invoked as."""
    prog = prog or Path(sys.argv[0]).name
    args = parse_args(prog, list(sys.argv[1:] if argv is None else argv))
    try:
        return int(args.fn(args))
    except (protocol.DaemonError, config.ConfigError) as exc:
        print(f"{prog if prog in M_COMMANDS else config.PROG}: {exc}", file=sys.stderr)
        return 1


def _entry(prog: str) -> Any:
    def run() -> int:
        return main(prog=prog)
    return run


# console-script entry points (pyproject.toml); a checkout uses bin/ symlinks and the invoked name instead
mrun, mbatch, malloc, mqueue = _entry("mrun"), _entry("mbatch"), _entry("malloc"), _entry("mqueue")
mcancel, macct, minfo, mcontrol = _entry("mcancel"), _entry("macct"), _entry("minfo"), _entry("mcontrol")
