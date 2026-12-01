"""The .gpu-lock file: an O_EXCL lock file keyed by job id, also read by tools outside matcha.

Owns: reading, taking and releasing the lock; a job only ever releases its own lock.
Does not own: when the lock is taken (procs.py, for GPU and exclusive jobs).
"""
from __future__ import annotations

import os
from pathlib import Path

from . import config


def lock_path() -> Path:
    return config.path("gpu_lock")


def read_lock() -> dict[str, str] | None:
    p = lock_path()
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    out: dict[str, str] = {}
    for line in lines:
        k, sep, v = line.partition(":")
        if sep:
            out[k.strip().lower()] = v.strip()
    if not out and lines:
        out["holder"] = lines[0].strip() or "?"
    return out


def lock_holder() -> str | None:
    info = read_lock()
    return info.get("holder") if info else None


def acquire_lock(job_id: int, holder: str, purpose: str, limit_s: int) -> str | None:
    """Acquire .gpu-lock exclusively for `job_id`. Returns None on success, else reason."""
    p = lock_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    current = read_lock()
    if current is not None:
        if current.get("job_id") == str(job_id):
            return None
        return f"held by {current.get('holder', '?')!r}"
    try:
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        cur = read_lock()
        return f"just taken by {(cur or {}).get('holder', '?')!r}"
    eta_min = max(1, int(round(limit_s / 60))) if limit_s else 0
    now = config.now_dt()
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(
            f"holder: {holder}\n"
            f"job_id: {job_id}\n"
            f"purpose: {purpose}\n"
            f"start: {now:%Y-%m-%d %H:%M:%S %Z}\n"
            f"eta: {eta_min} min\n"
        )
    return None


def release_lock(job_id: int) -> bool:
    """Release .gpu-lock ONLY if its job_id matches `job_id`."""
    cur = read_lock()
    if cur is not None and cur.get("job_id") == str(job_id):
        try:
            lock_path().unlink()
            return True
        except OSError:
            return False
    return False
