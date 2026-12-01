#!/usr/bin/python3 -I
"""PreToolUse hook for Antigravity: enforces matcha scheduling for heavy GPU/CPU/server commands.

Machine-specific patterns (your own server scripts, GPU entry points) come from the optional
"antigravity_guard" section of the matcha config file: {"model_servers": [regex, ...], "gpu_python": [regex, ...]}.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
try:
    from matcha_sched import config

    PROG = config.PROG
    EXTRA = config.settings().get("antigravity_guard") or {}
except Exception:  # a hook must not break the agent: without the package or a readable config, use the defaults
    PROG, EXTRA = "matcha", {}

MODEL_SERVERS = [r"\bomlx\s+serve\b", r"\bmlx_lm\.server\b", r"\bllama-server\b", *EXTRA.get("model_servers", [])]
GPU_PYTHON = [r"--device\s+mps\b", r"\btrain\.py\b", r"\beval\.py\b", *EXTRA.get("gpu_python", [])]
COMMANDS = (PROG, "mrun", "mbatch", "malloc", "mqueue", "mcancel", "macct", "minfo", "mcontrol")


def _allow() -> int:
    print(json.dumps({"decision": "allow"}))
    return 0


def _deny(reason: str) -> int:
    print(json.dumps({"decision": "deny", "reason": reason}))
    return 0


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return _allow()

    tool = payload.get("toolCall") or {}
    if tool.get("name") != "run_command":
        return _allow()
    cmd = str((tool.get("args") or {}).get("CommandLine") or "").strip()
    if not cmd:
        return _allow()

    if re.search(r"(?:^|[;&|\s/(])(?:/[^\s]*/)?(?:" + "|".join(COMMANDS) + r")(?:\s|$)", cmd):
        return _allow()

    if re.search(r"\b(?:rm|unlink)\b[^\n]*\.gpu-lock\b", cmd):
        return _deny(
            "Do not delete .gpu-lock directly. Inspect with `minfo` and cancel your own job via `mcancel <JOBID>`."
        )

    if re.search("(?:" + "|".join(MODEL_SERVERS) + ")", cmd):
        return _deny(
            f"Model servers must be scheduled through {PROG}: `mbatch -G -t 2h -A antigravity -J server -- <command>` (run `{PROG}` for an overview)."
        )

    if re.search(r"\b(?:python[\d.]*|uv\s+run)\b", cmd) and re.search("(?:" + "|".join(GPU_PYTHON) + ")", cmd):
        return _deny(
            f"GPU/MPS training or eval must run through {PROG}: `mrun -G -t 45m -A antigravity -J eval -- <command>`."
        )

    if re.search(r"\bpytest\b", cmd):
        has_parallel = bool(re.search(r"(?:^|\s)(?:-n\s*\S+|--numprocesses\b)", cmd))
        has_single_file = bool(re.search(r"\btest_[A-Za-z0-9_]+\.py(?:::\S+)?", cmd))
        if has_parallel or not has_single_file:
            return _deny(
                f"Parallel or broad pytest runs must run through {PROG} as CPU jobs: `mrun -c -t 20m -A antigravity -J pytest -- <command>`."
            )

    if re.search(r"\b(?:xcodebuild|cargo\s+build\s+--release|cmake\s+--build)\b", cmd):
        return _deny(
            f"Heavy native builds must run through {PROG} as CPU jobs: `mrun -c -t 30m -A antigravity -J build -- <command>`."
        )

    return _allow()


if __name__ == "__main__":
    raise SystemExit(main())
