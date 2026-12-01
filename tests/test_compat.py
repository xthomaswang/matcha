"""Code outside this repository reaches the package through a symlink named `tm5lib` (relative imports make that work).

The names below are the ones those consumers use; keep them importable from the same modules.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "src" / "matcha_sched"
USED = {
    "config": ["AGENT_RE", "DEFAULT_LEVEL", "INTERRUPTS", "USER", "in_night_window", "lane_set", "now_dt"],
    "db": ["RUNNING_STATES", "agent_for", "agents_table", "connect", "default_level", "get_level_log", "init_db",
           "list_active_jobs", "list_history_jobs", "set_level", "stem"],
    "lock": ["lock_holder"],
    "protocol": ["rpc"],
}


def test_consumer_names_import_through_a_tm5lib_symlink(tmp_path: Path) -> None:
    (tmp_path / "tm5lib").symlink_to(PKG)
    py = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); from tm5lib import config, db, lock, protocol; "
        f"missing = [f'{{m}}.{{n}}' for m, names in {USED!r}.items() for n in names if not hasattr(globals()[m], n)]; "
        "print(missing); raise SystemExit(1 if missing else 0)"
    )
    r = subprocess.run([py, "-I", "-c", code, str(tmp_path)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr
