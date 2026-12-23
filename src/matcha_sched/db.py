"""The SQLite (WAL) state store: jobs, agent priority levels, the level change log and an event log.

Owns: the schema, connections, job row helpers, and agent levels (config file agents, overridden by the
`levels` table).
Does not own: what a state transition means (procs.py) or which job runs (sched.py).
"""
from __future__ import annotations

import contextlib
import fnmatch
import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import config

ACTIVE_STATES = ("PENDING", "RUNNING", "SUSPENDED", "COMPLETING", "SCHEDULED")
RUNNING_STATES = ("RUNNING", "SUSPENDED", "COMPLETING")
TERMINAL_STATES = ("COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "PREEMPTED")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    reason          TEXT NOT NULL DEFAULT '',
    agent           TEXT NOT NULL,
    priority        INTEGER NOT NULL,
    partition       TEXT NOT NULL DEFAULT 'default',
    lanes           TEXT NOT NULL,
    mode            TEXT NOT NULL,
    command_json    TEXT,
    cwd             TEXT,
    env_json        TEXT,
    log_path        TEXT,
    state           TEXT NOT NULL,
    state_reason    TEXT,
    stop_target     TEXT,
    stop_deadline   REAL,
    pgid            INTEGER,
    exit_code       INTEGER,
    submitted_at    REAL NOT NULL,
    begin_at        REAL,
    started_at      REAL,
    ended_at        REAL,
    elapsed_s       REAL NOT NULL DEFAULT 0.0,
    time_limit_s    INTEGER NOT NULL,
    grace_s         INTEGER NOT NULL DEFAULT 30,
    soft_time       INTEGER NOT NULL DEFAULT 0,
    requeue         INTEGER NOT NULL DEFAULT 0,
    preempt_mode    TEXT NOT NULL DEFAULT 'stop',
    preempted_by    INTEGER,
    dependency      TEXT,
    cron_expr       TEXT,
    next_run_at     REAL,
    parent_id       INTEGER,
    took_lock       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state);
CREATE INDEX IF NOT EXISTS idx_jobs_ended ON jobs(ended_at);

CREATE TABLE IF NOT EXISTS levels (
    agent           TEXT PRIMARY KEY,
    level           INTEGER NOT NULL,
    match_json      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS level_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    at              TEXT NOT NULL,
    agent           TEXT NOT NULL,
    from_level      INTEGER NOT NULL,
    to_level        INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL NOT NULL,
    job_id          INTEGER,
    kind            TEXT NOT NULL,
    detail          TEXT
);
"""


def db_path() -> Path:
    return config.path("db")


def init_db(path: Path | None = None) -> None:
    p = path or db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextlib.contextmanager
def connect(path: Path | None = None, autocommit: bool = False) -> Iterator[sqlite3.Connection]:
    """A connection whose writes are committed together when the block ends, or undone if it raises.

    With `autocommit` every write is committed at once: for a scheduling pass or a cancel, whose effects on
    processes and files cannot be undone, so the database must not forget them.
    """
    p = path or db_path()
    if not p.exists():
        init_db(p)
    conn = sqlite3.connect(str(p), timeout=10.0, isolation_level=None if autocommit else "DEFERRED")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    for k in ("soft_time", "requeue", "took_lock"):
        if k in d:
            d[k] = bool(d[k])
    if d.get("command_json"):
        d["command"] = json.loads(d["command_json"])
    else:
        d["command"] = None
    return d


def stem(agent: str) -> str:
    agent = agent.lower()
    return agent[:-5] if agent.endswith("_main") and len(agent) > 5 else agent


def agents_table(conn: sqlite3.Connection | None = None) -> dict[str, dict[str, Any]]:
    table = {name: {"level": lv, "match": list(match)} for name, (lv, match) in config.builtin_agents().items()}

    def _load(c: sqlite3.Connection) -> None:
        for row in c.execute("SELECT agent, level, match_json FROM levels"):
            name = str(row["agent"]).lower()
            match = json.loads(row["match_json"]) if row["match_json"] else []
            table[name] = {
                "level": int(row["level"]),
                "match": match or table.get(name, {}).get("match") or [stem(name)],
            }

    if conn is not None:
        _load(conn)
    else:
        with connect() as c:
            _load(c)
    return table


def agent_for(holder: str | None, agents: dict[str, dict[str, Any]] | None = None) -> str | None:
    name = (holder or "").lower()
    if not name:
        return None
    agents = agents if agents is not None else agents_table()
    hits = [
        (len(pat), agent)
        for agent, a in agents.items()
        for pat in a["match"]
        if fnmatch.fnmatchcase(name, pat + "*")
    ]
    return max(hits)[1] if hits else None


def default_level(holder: str | None, conn: sqlite3.Connection | None = None) -> int:
    if (holder or "").strip().lower() == config.USER:
        return config.USER_LEVEL
    agents = agents_table(conn)
    agent = agent_for(holder, agents)
    return int(agents[agent]["level"]) if agent else config.DEFAULT_LEVEL


def set_level(agent: str, lv: int) -> dict[str, Any]:
    agent = agent.strip().lower()
    if not re.fullmatch(config.AGENT_RE, agent) or agent == config.USER or agent.startswith("night"):
        raise ValueError("agent name must be 1-40 chars [a-z0-9_.-], not 'user' or 'night*'")
    if isinstance(lv, bool) or not isinstance(lv, int) or not 1 <= lv <= 5:
        raise ValueError("level must be an integer 1..5")
    with connect() as c:
        table = agents_table(c)
        known = table.get(agent)
        old = known["level"] if known else default_level(agent, c)
        match = known["match"] if known else [stem(agent)]
        c.execute(
            "INSERT INTO levels(agent, level, match_json) VALUES (?, ?, ?) "
            "ON CONFLICT(agent) DO UPDATE SET level=excluded.level, match_json=excluded.match_json",
            (agent, lv, json.dumps(match)),
        )
        if old != lv:
            c.execute(
                "INSERT INTO level_log(at, agent, from_level, to_level) VALUES (?, ?, ?, ?)",
                (config.now_dt().isoformat(timespec="seconds"), agent, old, lv),
            )
    return {"agent": agent, "level": lv, "from": old}


def get_level_log(limit: int = 10) -> list[dict[str, Any]]:
    with connect() as c:
        rows = c.execute(
            "SELECT at, agent, from_level AS \"from\", to_level AS \"to\" FROM level_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def insert_job(conn: sqlite3.Connection, **fields: Any) -> int:
    cols = list(fields.keys())
    placeholders = ", ".join("?" for _ in cols)
    cur = conn.execute(
        f"INSERT INTO jobs({', '.join(cols)}) VALUES ({placeholders})",
        [fields[k] for k in cols],
    )
    return int(cur.lastrowid)


def update_job(conn: sqlite3.Connection, job_id: int, **fields: Any) -> None:
    if not fields:
        return
    assigns = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE jobs SET {assigns} WHERE id = ?", [*fields.values(), job_id])


def get_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _row_to_dict(row)


def list_active_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    placeholders = ", ".join("?" for _ in ACTIVE_STATES)
    rows = conn.execute(
        f"SELECT * FROM jobs WHERE state IN ({placeholders}) ORDER BY priority ASC, submitted_at ASC, id ASC",
        ACTIVE_STATES,
    ).fetchall()
    return [_row_to_dict(r) for r in rows if r is not None]


def list_history_jobs(
    conn: sqlite3.Connection,
    limit: int = 30,
    since_ts: float | None = None,
    agent: str | None = None,
    state: str | None = None,
    before_id: int | None = None,
) -> list[dict[str, Any]]:
    clauses = [f"state IN ({', '.join('?' for _ in TERMINAL_STATES)})"]
    params: list[Any] = list(TERMINAL_STATES)
    if before_id is not None:
        clauses.append("id < ?")
        params.append(before_id)
    if since_ts is not None:
        clauses.append("ended_at >= ?")
        params.append(since_ts)
    if agent:
        clauses.append("LOWER(agent) = ?")
        params.append(agent.lower())
    if state:
        clauses.append("UPPER(state) = ?")
        params.append(state.upper())
    params.append(limit)
    rows = conn.execute(
        f"SELECT * FROM jobs WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_row_to_dict(r) for r in rows if r is not None]


def record_event(conn: sqlite3.Connection, job_id: int | None, kind: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO events(ts, job_id, kind, detail) VALUES (?, ?, ?, ?)",
        (config.now_ts(), job_id, kind, detail),
    )
    conn.execute("DELETE FROM events WHERE id <= (SELECT COALESCE(MAX(id), 0) - 5000 FROM events)")
