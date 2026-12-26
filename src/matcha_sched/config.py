"""Settings and small parsers shared by the client and the daemon.

Owns: the program name, the config file and environment overrides, file locations, priority defaults and the
agents' levels from the config file, the job kinds
(stored `lanes` values), and parsing of durations, --begin times, cron expressions, resources and the night window.
Does not own: the conflict rule between job kinds (sched.py) or anything stateful.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any

PROG = "matcha"  # the umbrella command's name; the daemon is PROG + "d"


def env_name(key: str) -> str:
    """The environment variable for `key` (DB -> MATCHA_DB): the one place the program name meets the environment."""
    return f"{PROG.upper()}_{key}"


def env(key: str) -> str | None:
    return os.environ.get(env_name(key)) or None


# --- the optional config file: $MATCHA_CONFIG, else ~/.config/matcha/config.json. Environment variables override it. ---

STATE_DIR = Path.home() / ".local" / "state" / PROG
_PATHS: dict[str, tuple[str, Path]] = {  # setting -> (environment variable, default)
    "db": (env_name("DB"), STATE_DIR / f"{PROG}.db"),
    "socket": (env_name("SOCK"), STATE_DIR / f"{PROG}.sock"),
    "log_dir": (env_name("LOG_DIR"), STATE_DIR / "logs"),
    "gpu_lock": ("GPU_LOCK", STATE_DIR / "gpu-lock"),  # the lock file other GPU tools on the machine also honour
}
_KEYS = set(_PATHS) | {"night_window", "agents", "launchd_label", "model_server_port", "antigravity_guard", "owner_check"}
_loaded: dict[str, dict[str, Any]] = {}


class ConfigError(ValueError):
    """The config file cannot be read or has a setting matcha does not know."""


def config_path() -> Path:
    return Path(env("CONFIG") or (Path.home() / ".config" / PROG / "config.json")).expanduser()


def settings() -> dict[str, Any]:
    """The config file's contents ({} when there is none), read once per process and path."""
    p = config_path()
    key = str(p)
    if key not in _loaded:
        data: dict[str, Any] = {}
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ConfigError(f"{p}: {exc}") from None
            if not isinstance(data, dict):
                raise ConfigError(f"{p}: must hold a JSON object ({{\"setting\": value, ...}})")
            unknown = sorted(set(data) - _KEYS)
            if unknown:
                raise ConfigError(f"{p}: unknown setting(s) {unknown}; known: {sorted(_KEYS)}")
        _loaded[key] = data
    return _loaded[key]


def path(name: str) -> Path:
    """A file location (db, socket, log_dir, gpu_lock): its environment variable, else the config file, else the
    default under ~/.local/state."""
    var, default = _PATHS[name]
    raw = os.environ.get(var) or settings().get(name)
    return Path(raw).expanduser() if raw else default


def builtin_agents() -> dict[str, tuple[int, list[str]]]:
    """Agents and their priority levels from the config file: {name: (level, [name prefixes it matches])}."""
    return {
        str(name).lower(): (int(a["level"]), [str(m).lower() for m in a.get("match") or []])
        for name, a in (settings().get("agents") or {}).items()
    }


DEFAULT_LEVEL = 3
INTERRUPTS = 2
USER = "user"  # the owner, submitting from their own terminal; agents name themselves with -A
USER_LEVEL = 0  # the owner's jobs start at once and pause conflicting ones
TEST_LEVEL = 1  # `matcha test`
DEFAULT_GRACE_S = 30
TICK_INTERVAL = 0.35
AGENT_RE = r"[a-z0-9][a-z0-9_.-]{0,39}"

LANES: dict[str, set[str]] = {
    "gpu": {"gpu"},
    "share": {"gpu"},
    "cpu": {"cpu"},
    "both": {"gpu", "cpu"},
}

# Stored `lanes` value of an --exclusive (whole-machine) job. Rows written by the old -gc/--gres both
# carry the same value and are read as exclusive.
EXCLUSIVE = "both"
SHARE = "share"  # -G --share: a small GPU job that may run beside another one

GC_GONE = (
    "is gone: use -G for anything that touches the GPU or the local model server "
    "(CPU is shared now, there is nothing to book), or --exclusive for a timing run that needs a quiet machine"
)

PARTITIONS = ("default", "night")


def _parse_hhmm(val: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        h, m = val.strip().split(":", 1)
        return int(h), int(m)
    except (ValueError, AttributeError):
        return default


def night_bounds() -> tuple[tuple[int, int], tuple[int, int]]:
    window = settings().get("night_window") or {}
    start = _parse_hhmm(env("NIGHT_START") or window.get("start") or "00:00", (0, 0))
    end = _parse_hhmm(env("NIGHT_END") or window.get("end") or "11:00", (11, 0))
    return start, end


def now_dt() -> dt.datetime:
    fixed = env("NOW") or os.environ.get("GPU_NOW")
    if fixed:
        if fixed.endswith("Z"):
            fixed = fixed[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(fixed)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
        return parsed
    return dt.datetime.now().astimezone()


def now_ts() -> float:
    return now_dt().timestamp()


def ts_to_dt(ts: float | None, tz: dt.tzinfo | None = None) -> dt.datetime | None:
    if ts is None:
        return None
    tz = tz or now_dt().tzinfo
    return dt.datetime.fromtimestamp(ts, tz=tz)


def parse_duration(text: str, allow_zero: bool = False) -> int:
    """Parse Slurm/human duration into integer seconds.

    Supports: 30s, 15m, 2h, 1h30m, 1d, 90 (minutes), HH:MM:SS, MM:SS.
    """
    raw = str(text).strip().lower()
    if not raw:
        raise ValueError("empty duration")
    if ":" in raw:
        parts = raw.split(":")
        if len(parts) == 2:
            m, s = int(parts[0]), int(parts[1])
            sec = m * 60 + s
        elif len(parts) == 3:
            h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
            sec = h * 3600 + m * 60 + s
        else:
            raise ValueError(f"invalid duration: {text!r}")
    elif re.fullmatch(r"\d+(?:\.\d+)?", raw):
        sec = int(round(float(raw) * 60))
    else:
        tokens = re.findall(r"(\d+(?:\.\d+)?)([dhms])", raw)
        if not tokens or "".join(f"{v}{u}" for v, u in tokens) != raw:
            raise ValueError(f"invalid duration: {text!r}")
        mult = {"d": 86400, "h": 3600, "m": 60, "s": 1}
        sec = int(round(sum(float(v) * mult[u] for v, u in tokens)))
    if sec < 0 or (sec == 0 and not allow_zero):
        raise ValueError("duration must be positive")
    return sec


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


def parse_begin(text: str, ref: dt.datetime | None = None) -> float:
    """Parse --begin time: +30m, +2h, HH:MM, or ISO datetime."""
    ref = ref or now_dt()
    raw = text.strip()
    if raw.startswith("+"):
        return ref.timestamp() + parse_duration(raw[1:])
    if len(raw) == 5 and raw[2] == ":":
        h, m = int(raw[:2]), int(raw[3:])
        target = ref.replace(hour=h, minute=m, second=0, microsecond=0)
        if target < ref - dt.timedelta(seconds=5):
            target += dt.timedelta(days=1)
        return target.timestamp()
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    parsed = dt.datetime.fromisoformat(iso)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ref.tzinfo)
    return parsed.timestamp()


def parse_lanes(gpu: bool, cpu: bool, gres: str | None, exclusive: bool = False, share: bool = False) -> str:
    """Resolve -G/--gpus [--share], -c/--cpus-per-task, --exclusive, --gres gpu[:1] into 'gpu' | SHARE | 'cpu' | EXCLUSIVE."""
    want_g = bool(gpu)
    want_c = bool(cpu)
    gres_both = False
    if gres:
        for tok in re.split(r"[,+]", gres.strip().lower()):
            tok = tok.strip()
            if not tok:
                continue
            if tok in ("gpu", "gpu:1"):
                want_g = True
            elif tok.startswith("gpu:"):
                raise ValueError(f"--gres {tok}: this machine has one GPU; use -G")
            elif tok == "cpu":
                raise ValueError("--gres cpu is now -c")
            elif tok == "both":
                gres_both = True
            else:
                raise ValueError(f"unknown --gres {tok!r}; expected gpu or gpu:1")
    if share and (exclusive or want_c or gres_both or not want_g):
        raise ValueError("--share goes with -G: a small GPU job that may run beside another GPU job")
    if exclusive:
        return EXCLUSIVE
    if gres_both or (want_g and want_c):
        what = f"--gres {gres.strip()}" if gres and not (gpu or cpu) else "-gc"
        raise ValueError(f"{what} {GC_GONE}")
    if want_g:
        return SHARE if share else "gpu"
    if want_c:
        return "cpu"
    raise ValueError("specify what to book: -c (CPU), -G (GPU), or --exclusive")


def lane_set(lanes: str) -> set[str]:
    return set(LANES[lanes])


def _expand_cron_field(field: str, lo: int, hi: int, is_dow: bool = False) -> set[int]:
    out: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty cron field")
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
            if step <= 0:
                raise ValueError("cron step must be positive")
        else:
            base, step = part, 1
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = int(a), int(b)
        else:
            val = int(base)
            if is_dow and val == 7:
                val = 0
            if not lo <= val <= hi:
                raise ValueError(f"cron value {val} out of range {lo}..{hi}")
            out.add(val)
            continue
        if not (lo <= start <= end <= hi):
            raise ValueError(f"cron range {start}-{end} out of range {lo}..{hi}")
        for v in range(start, end + 1, step):
            out.add(0 if (is_dow and v == 7) else v)
    return out


_CRON_MACROS = {
    "@nightly": "0 0 * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}


def next_cron_time(expr: str, after: dt.datetime | None = None) -> float:
    """Return unix timestamp of next matching minute strictly after `after`."""
    after = after or now_dt()
    norm = _CRON_MACROS.get(expr.strip().lower(), expr.strip())
    fields = norm.split()
    if len(fields) != 5:
        raise ValueError(f"cron expression must have 5 fields (or @nightly/@daily/@hourly): {expr!r}")
    mins = _expand_cron_field(fields[0], 0, 59)
    hours = _expand_cron_field(fields[1], 0, 23)
    doms = _expand_cron_field(fields[2], 1, 31)
    mons = _expand_cron_field(fields[3], 1, 12)
    dows = _expand_cron_field(fields[4], 0, 7, is_dow=True)
    dom_star = fields[2].strip() == "*"
    dow_star = fields[4].strip() == "*"

    cur = after.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    limit = cur + dt.timedelta(days=366)
    while cur < limit:
        if cur.month not in mons:
            # jump to 1st of next month
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
            continue
        py_dow = (cur.weekday() + 1) % 7  # 0 = Sunday .. 6 = Saturday
        dom_ok = cur.day in doms
        dow_ok = py_dow in dows
        day_ok = (dom_ok and dow_ok) if (dom_star or dow_star) else (dom_ok or dow_ok)
        if not day_ok:
            cur = (cur + dt.timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in hours:
            cur = (cur + dt.timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute not in mins:
            cur = cur + dt.timedelta(minutes=1)
            continue
        return cur.timestamp()
    raise ValueError(f"no cron occurrence within 1 year for {expr!r}")


def in_night_window(ref: dt.datetime | None = None) -> tuple[bool, dt.datetime, dt.datetime]:
    """Return (is_inside, window_start, window_end) for the relevant night window."""
    ref = ref or now_dt()
    (sh, sm), (eh, em) = night_bounds()
    start_t = dt.time(sh, sm)
    end_t = dt.time(eh, em)
    today = ref.date()
    if start_t < end_t:
        w0 = dt.datetime.combine(today, start_t, ref.tzinfo)
        w1 = dt.datetime.combine(today, end_t, ref.tzinfo)
        if ref >= w1:
            w0 += dt.timedelta(days=1)
            w1 += dt.timedelta(days=1)
        return (w0 <= ref < w1), w0, w1
    # Overnight window (e.g. 22:00 - 06:00)
    w0_today = dt.datetime.combine(today, start_t, ref.tzinfo)
    w1_today = dt.datetime.combine(today, end_t, ref.tzinfo)
    if ref < w1_today:
        return True, w0_today - dt.timedelta(days=1), w1_today
    if ref >= w0_today:
        return True, w0_today, w1_today + dt.timedelta(days=1)
    return False, w0_today, w1_today + dt.timedelta(days=1)
