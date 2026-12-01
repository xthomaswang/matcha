"""matcha: a job queue for one Mac's GPU and CPU, shared by many coding agents.

Modules: cli (the commands), daemon (matchad lifecycle), server (RPC methods), procs (job processes),
sched (scheduling decisions, pure), db (SQLite state), lock (.gpu-lock file), protocol (socket client),
config (paths, settings and parsing of durations, cron and resources).
"""
from __future__ import annotations

VERSION = "2.0.0"
