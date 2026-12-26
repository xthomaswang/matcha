"""Scheduling decisions: which jobs conflict, which pending job may start now, who must give way.

Owns: the conflict rule, eligibility of a pending job (begin time, dependency, night window), the dispatch
order with backfill reservations, the choice of preemption victims, and the answer to `matcha asked`.
Does not own: the database, processes, signals, the GPU lock or the clock. Callers pass job rows (dicts as
stored in the database), the time, and callbacks for the few side effects a decision depends on; procs.py
reads the rows and carries out what these functions decide.
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Callable

from . import config

Job = dict[str, Any]
RUNNING_STATES = ("RUNNING", "SUSPENDED", "COMPLETING")


def conflicts(a: Job, b: Job) -> bool:
    """The one conflict rule: two jobs conflict iff either is exclusive or both need the GPU.

    A --share job and an ordinary GPU job may run side by side, unless the ordinary one is the owner's.
    """
    if config.EXCLUSIVE in (a["lanes"], b["lanes"]):
        return True
    if "gpu" not in config.LANES[a["lanes"]] or "gpu" not in config.LANES[b["lanes"]]:
        return False
    ordinary = [j for j in (a, b) if j["lanes"] != config.SHARE]
    return len(ordinary) != 1 or ordinary[0]["priority"] == config.USER_LEVEL


def night_has_work(active: list[Job], ref_dt: dt.datetime) -> bool:
    """Whether the night partition has work in (or scheduled for) the current or next night window."""
    _, _, w1 = config.in_night_window(ref_dt)
    return any(
        j["partition"] == "night"
        and (
            j["state"] in ("PENDING", "RUNNING", "SUSPENDED", "COMPLETING")
            or (j["state"] == "SCHEDULED" and (j.get("next_run_at") or 0) <= w1.timestamp())
        )
        for j in active
    )


def blocked_reason(j: Job, ref_dt: dt.datetime, night_work: bool, power_ok: Callable[[], bool]) -> str | None:
    """Why pending job `j` may not start now (BeginTime, Dependency, NightWindow, BatteryLow), or None if it may.

    `power_ok` is asked only for night-partition jobs inside the window.
    """
    now = ref_dt.timestamp()
    if j.get("begin_at") and float(j["begin_at"]) > now:
        return "BeginTime"
    if j.get("dependency") and j.get("state_reason") == "Dependency":
        return "Dependency"
    in_night, w0, _ = config.in_night_window(ref_dt)
    if j["partition"] == "night":
        if not in_night:
            return "NightWindow"
        if not power_ok():
            return "BatteryLow"
        return None
    # default partition: low-priority GPU work stays out of a night window that has work
    if j["priority"] > config.INTERRUPTS and "gpu" in config.lane_set(j["lanes"]) and night_work:
        if in_night:
            return "NightWindow"
        lim = int(j["time_limit_s"] or 0)
        if lim > 0 and (now + lim) > w0.timestamp():
            return "NightWindow"
    return None


def estimated_end(j: Job, now: float) -> float:
    """When a running job is expected to end at the latest: its stop deadline, else its time limit."""
    if j["state"] == "COMPLETING" and j.get("stop_deadline"):
        return float(j["stop_deadline"])
    if j["time_limit_s"] and j["started_at"]:
        rem = max(1.0, float(j["time_limit_s"]) - float(j["elapsed_s"] or 0.0) - max(0.0, now - float(j["started_at"])))
        return now + rem
    return now + 3600.0


def dispatch(
    active: list[Job],
    now: float,
    blocked: Callable[[Job], str | None],
    launch: Callable[[Job], bool],
    cpu_full: Callable[[int], bool] = lambda recent: False,
    memory_tight: Callable[[], bool] = lambda: False,
) -> dict[int, str]:
    """Walk pending jobs in priority order and start those that may run; return {job id: reason} for the rest.

    `active` is ordered by priority, then submission (as db.list_active_jobs returns it). A job that cannot
    start reserves its expected start; a later job that conflicts with a reservation starts only if its time
    limit ends before that start (backfill), so a pending exclusive job is not starved by a stream of CPU jobs.
    `launch(job)` starts a job and returns False if it could not (e.g. the GPU lock is held outside matcha).
    A CPU job waits (MachineBusy) while a job of a higher level runs and `cpu_full(recent)` says the CPUs are
    full; `recent` counts jobs started in the last minute, which the load average does not show yet.
    A --share job waits (MemoryTight) for the GPU to itself while `memory_tight()`: jobs that do not fit in memory
    together crash or slow each other down.
    """
    reasons: dict[int, str] = {}
    running_like = [j for j in active if j["state"] in RUNNING_STATES]
    est_end = {j["id"]: estimated_end(j, now) for j in running_like}

    def _blockers(candidate: Job) -> list[Job]:
        return [
            r for r in running_like
            if not (r["state"] == "SUSPENDED" and r.get("preempted_by") == candidate["id"])
            and conflicts(r, candidate)
        ]

    def _held(candidate: Job) -> str | None:
        if candidate["lanes"] == config.SHARE:
            beside = any("gpu" in config.LANES[r["lanes"]] for r in running_like)
            return "MemoryTight" if beside and not _blockers(candidate) and memory_tight() else None
        if candidate["lanes"] != "cpu":
            return None
        if not any(r["state"] == "RUNNING" and r["priority"] < candidate["priority"] for r in running_like):
            return None
        recent = sum(1 for r in running_like if r["state"] == "RUNNING" and r.get("started_at") and now - float(r["started_at"]) < 60)
        return "MachineBusy" if cpu_full(recent) else None

    # (job, reserved start) of pending jobs ahead in line that could not start yet
    reservations: list[tuple[Job, float]] = []
    for j in (j for j in active if j["state"] == "PENDING"):
        why = blocked(j) or _held(j)
        if why:
            reasons[j["id"]] = why
            continue

        blockers = _blockers(j)
        dur = max(1, int(j["time_limit_s"] or 3600))
        backfill_blocked = any(
            conflicts(ahead, j) and now + dur > start
            for ahead, start in reservations
        )

        if not blockers and not backfill_blocked:
            if launch(j):
                running_like.append({**j, "state": "RUNNING", "started_at": now})
                est_end[j["id"]] = now + dur
                continue
            reservations.append((j, now + 30.0))
            continue

        if not blockers and backfill_blocked:
            reasons[j["id"]] = "BackfillReserved"
            continue

        # Blocked by conflicting running job(s): reserve from the time the last of them is expected to end
        reservations.append((j, max(est_end[r["id"]] for r in blockers)))
        reasons[j["id"]] = "Resources"
    return reasons


def preemptions(active: list[Job], blocked: Callable[[Job], str | None]) -> list[tuple[str, Job, Job, str]]:
    """Which running jobs give way to which pending ones: [(action, victim, waiter, target state)].

    action is "suspend" (SIGSTOP until the p0 job ends) or "stop" (SIGTERM, then the victim goes to the target
    state: PENDING to be requeued, or PREEMPTED). A p0 job (the owner's) takes every conflicting job; p1/p2 stop
    conflicting --requeue jobs only when all of them have a lower priority.
    """
    out: list[tuple[str, Job, Job, str]] = []
    running = [j for j in active if j["state"] == "RUNNING"]
    for w in (j for j in active if j["state"] == "PENDING"):
        if blocked(w):
            continue
        victims = [r for r in running if conflicts(r, w)]
        if not victims:
            continue
        if w["priority"] == 0:
            # The owner's p0 job: preempt all overlapping RUNNING jobs immediately
            for v in victims:
                if v["priority"] == 0:
                    continue
                if w["preempt_mode"] == "stop":
                    out.append(("suspend", v, w, "SUSPENDED"))
                else:
                    out.append(("stop", v, w, "PENDING" if v["requeue"] else "PREEMPTED"))
                running = [r for r in running if r["id"] != v["id"]]
        elif w["priority"] <= config.INTERRUPTS:
            # p1 / p2 preempts requeueable lower-priority jobs
            if all(v["priority"] > w["priority"] for v in victims):
                for v in victims:
                    if v["requeue"] and v["state"] == "RUNNING":
                        out.append(("stop", v, w, "PENDING"))
                        running = [r for r in running if r["id"] != v["id"]]
    return out


def asked(active: list[Job], now: float, jid: int | None, agent: str | None, blocked: Callable[[Job], str | None]) -> tuple[str, str] | None:
    """`matcha asked`: (stop-now|wrap-up, why) if job `jid` (or `agent`'s running job) is asked to yield, else None."""
    mine_list = [
        j for j in active
        if j["state"] in ("RUNNING", "SUSPENDED")
        and ((jid is not None and j["id"] == jid) or (jid is None and agent and j["agent"].lower() == agent.lower()))
    ]
    if not mine_list:
        return None
    mine = mine_list[0]
    if mine["state"] == "SUSPENDED" and mine.get("preempted_by"):
        return ("stop-now", f"the owner's job {mine['preempted_by']}")
    for w in active:
        if w["state"] != "PENDING" or blocked(w):
            continue
        if not conflicts(w, mine):
            continue
        if w["priority"] < mine["priority"] and w["priority"] <= config.INTERRUPTS:
            word = "stop-now" if w["priority"] == 0 else "wrap-up"
            return (word, f"{w['agent']} (p{w['priority']}, job {w['id']}): {w['reason']}")
    if mine["time_limit_s"] and mine["started_at"]:
        elapsed = float(mine["elapsed_s"] or 0.0) + max(0.0, now - float(mine["started_at"]))
        rem = int(mine["time_limit_s"]) - elapsed
        if mine["soft_time"] and rem < 0:
            return ("wrap-up", f"{config.PROG}: {int(-rem // 60)}m over soft time limit; finish and exit")
        if not mine["soft_time"] and rem <= max(10, int(mine["grace_s"] or 30)):
            return ("wrap-up", f"{config.PROG}: {max(0, int(rem))}s left before hard time limit")
    return None
