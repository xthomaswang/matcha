"""End-to-end tests: a sandbox matchad and the real commands as subprocesses (slow; keep few)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

import pytest

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"  # matcha, matchad, and mrun, mbatch, ... (symlinks to matcha)
MATCHAD = BIN / "matchad"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _start_daemon(env: dict[str, str], py: str = sys.executable) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [py, "-I", str(MATCHAD)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    sock = Path(env["MATCHA_SOCK"])
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if sock.exists():
            chk = subprocess.run([py, "-I", str(BIN / "minfo"), "--json"], capture_output=True, text=True, env=env)
            if chk.returncode == 0:
                return proc
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"matchad exited early ({proc.returncode}): {out}")
        time.sleep(0.05)
    proc.kill()
    raise RuntimeError("timed out waiting for test matchad")


def sandbox_env(tmp_path: Path, sock_dir: str, **extra: str) -> dict[str, str]:
    """Environment for a sandbox daemon and its commands: nothing points at a real installation.

    The socket lives in a short /tmp directory: macOS limits unix socket paths to about 104 characters.
    """
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"agents": {"urgent_main": {"level": 1, "match": ["urgent"]}}, "owner_check": False}))
    e = {
        **os.environ,
        "MATCHA_CONFIG": str(cfg),
        "MATCHA_DB": str(tmp_path / "matcha.db"),
        "MATCHA_SOCK": str(Path(sock_dir) / "matcha.sock"),
        "MATCHA_LOG_DIR": str(tmp_path / "logs"),
        "GPU_LOCK": str(tmp_path / "gpu-lock"),
        "MATCHA_AUTOSTART": "0",
        **extra,
    }
    for k in ("GPU_HOLDER", "MATCHA_JOB_ID", "MATCHA_NOW", "GPU_NOW"):
        if k not in extra:
            e.pop(k, None)
    return e


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix="matchat-", dir="/tmp") as sdir:
        e = sandbox_env(tmp_path, sdir)
        proc = _start_daemon(e)
        try:
            yield e
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def run_matcha(
    env: dict[str, str], cmd: str, *args: str, py: str = sys.executable, timeout: float = 20, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run one of the commands in bin/ (`mrun`, ..., or `matcha`)."""
    return subprocess.run([py, "-I", str(BIN / cmd), *args], capture_output=True, text=True, env=env, timeout=timeout, cwd=cwd)


def popen_matcha(env: dict[str, str], cmd: str, *args: str, py: str = sys.executable) -> subprocess.Popen[str]:
    return subprocess.Popen([py, "-I", str(BIN / cmd), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)


def submit_id(env: dict[str, str], *args: str, cwd: Path | None = None) -> int:
    res = run_matcha(env, "mbatch", *args, cwd=cwd)
    assert res.returncode == 0, res.stderr
    m = re.search(r"Submitted batch job (\d+)", res.stdout)
    assert m, res.stdout
    return int(m.group(1))


def wait_until(condition: Callable[[], object], what: str, timeout: float = 15.0) -> None:
    """Wait for something another process does. A fixed sleep instead fails when the machine is busy."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"not within {timeout}s: {what}"
        time.sleep(0.05)


def written(path: Path) -> str:
    """The file's text, empty while it does not exist yet."""
    try:
        return path.read_text()
    except FileNotFoundError:
        return ""


def wait_unlocked(env: dict[str, str]) -> None:
    wait_until(lambda: not Path(env["GPU_LOCK"]).exists(), "the GPU lock is released")


def wait_for_file(path: Path) -> str:
    """Code for a job that runs until the test creates `path`."""
    return f"import os, sys, time\nwhile not os.path.exists({str(path)!r}): time.sleep(0.05)\n"


def wait_job(env: dict[str, str], jid: int, states: set[str], timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        q = json.loads(run_matcha(env, "mqueue", "--json").stdout)["jobs"]
        for j in q:
            if j["id"] == jid and j["state"] in states:
                return j
        a = json.loads(run_matcha(env, "macct", "--limit", "50", "--json").stdout)
        for j in a:
            if j["id"] == jid and j["state"] in states:
                return j
        time.sleep(0.1)
    raise AssertionError(f"job {jid} did not reach {states} within {timeout}s")


def test_cli_validation_and_help(env: dict[str, str], tmp_path: Path) -> None:
    assert run_matcha(env, "matcha").returncode == 0 and "mrun" in run_matcha(env, "matcha").stdout
    for cmd in ("mrun", "mbatch", "malloc", "mqueue", "mcancel", "macct", "minfo", "mcontrol"):
        assert run_matcha(env, cmd, "--help").returncode == 0
    for verb in ("test", "logs", "levels", "asked", "web"):
        assert run_matcha(env, "matcha", verb, "--help").returncode == 0

    # missing resource flag -> exit 2
    bad = run_matcha(env, "mrun", "-t", "1m", "--", "echo", "hi")
    assert bad.returncode == 2 and "specify what to book" in bad.stderr

    # -G, -c, --exclusive, -G --exclusive
    assert run_matcha(env, "mrun", "-c", "-t", "10s", "--", sys.executable, "-c", "print('cpu-ok')").returncode == 0
    assert run_matcha(env, "mrun", "-G", "-t", "10s", "--", sys.executable, "-c", "print('gpu-ok')").returncode == 0
    assert run_matcha(env, "mrun", "--exclusive", "-t", "10s", "--", sys.executable, "-c", "print('excl-ok')").returncode == 0
    assert run_matcha(env, "mrun", "-G", "--exclusive", "-t", "00:10", "--", sys.executable, "-c", "import os; assert os.environ['MATCHA_TIME_LIMIT']=='10'").returncode == 0

    # the environment a job gets: the submitter's (here from inside job 999, with its own PATH and a variable the
    # daemon does not have), plus Slurm's names under MATCHA_, never SLURM_*
    workdir = str(tmp_path.resolve())
    sub = {**env, "PATH": f"/submitter/bin:{env['PATH']}", "ONLY_SUBMITTER": "yes", "MATCHA_JOB_ID": "999", "MATCHA_CPUS_PER_TASK": "4"}
    check = (
        "import os; e = os.environ; "
        "assert (e['MATCHA_JOB_NAME'], e['MATCHA_JOB_ACCOUNT'], e['MATCHA_JOB_PARTITION'], e['MATCHA_CPUS_PER_TASK']) == ('envchk', 'someone', 'default', '3'); "
        f"assert e['MATCHA_SUBMIT_DIR'] == {os.getcwd()!r} and e['PWD'] == os.getcwd() == {workdir!r}; "
        "assert e['MATCHA_JOB_ID'] not in ('', '999') and e['GPU_HOLDER'] == 'someone'; "
        "assert e['PATH'].startswith('/submitter/bin:') and e['ONLY_SUBMITTER'] == 'yes'; "
        "assert not [k for k in e if k.startswith('SLURM_')] and 'MATCHA_PARTITION' not in e"
    )
    assert run_matcha(sub, "mrun", "-c", "3", "-t", "10s", "-J", "envchk", "-A", "someone", "-D", workdir, "--", sys.executable, "-c", check).returncode == 0
    inner = "import os; e = os.environ; assert 'MATCHA_CPUS_PER_TASK' not in e and e['MATCHA_JOB_ID'] != '999'"
    assert run_matcha(sub, "mrun", "-c", "-t", "10s", "--", sys.executable, "-c", inner).returncode == 0


def test_run_streams_exit_code_and_fast_wakeup(env: dict[str, str]) -> None:
    p1 = popen_matcha(env, "mrun", "-G", "-t", "1m", "-A", "agent_a", "--", sys.executable, "-c", "import time; time.sleep(0.8)")
    lock = Path(env["GPU_LOCK"])
    wait_until(lambda: "job_id:" in written(lock), "the first job has the GPU lock")
    assert written(lock).startswith("holder: agent_a\n")

    t0 = time.monotonic()
    p2 = run_matcha(env, "mrun", "-G", "-t", "1m", "-A", "worker_main", "--", sys.executable, "-c", "import sys; print('hello'); sys.exit(7)")
    dt_wait = time.monotonic() - t0
    assert p2.returncode == 7
    assert "hello" in p2.stdout
    assert dt_wait < 5.0  # daemon wakes immediately, not 30s polling
    assert p1.wait(timeout=5) == 0
    wait_unlocked(env)


def test_hard_walltime_kills_process_group(env: dict[str, str], tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time; "
        f"gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(str(gc.pid)); "
        "time.sleep(60)"
    )
    res = run_matcha(env, "mrun", "-G", "-t", "2s", "--grace", "1", "-J", "walltime-test", "--", sys.executable, "-c", script, timeout=15)
    assert res.returncode == 124
    gc_pid = int(pid_file.read_text().strip())
    wait_until(lambda: not _pid_alive(gc_pid), "the job's own child is killed")
    wait_unlocked(env)
    acct = json.loads(run_matcha(env, "macct", "-s", "TIMEOUT", "--json").stdout)
    assert any(j["name"] == "walltime-test" and j["state"] == "TIMEOUT" for j in acct)


def test_cancel_and_client_sigkill_kill_entire_pgid(env: dict[str, str], tmp_path: Path) -> None:
    # 1. Explicit `matcha cancel` kills child + grandchild and drops lock
    gc1 = tmp_path / "gc1.pid"
    script1 = (
        "import subprocess, sys, time; "
        f"gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(gc1)!r}, 'w').write(str(gc.pid)); "
        "time.sleep(60)"
    )
    jid = submit_id(env, "-G", "-t", "5m", "-J", "cancel-pg", "--", sys.executable, "-c", script1)
    wait_until(lambda: written(gc1), "the first job started its child")
    pid1 = int(gc1.read_text())
    assert Path(env["GPU_LOCK"]).exists()

    cn = run_matcha(env, "mcancel", str(jid))
    assert cn.returncode == 0
    assert not _pid_alive(pid1)
    assert not Path(env["GPU_LOCK"]).exists()

    # 2. SIGKILLing foreground `matcha run` client cancels job and kills grandchild
    gc2 = tmp_path / "gc2.pid"
    script2 = (
        "import subprocess, sys, time; "
        f"gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(gc2)!r}, 'w').write(str(gc.pid)); "
        "time.sleep(60)"
    )
    p = popen_matcha(env, "mrun", "-G", "-t", "5m", "-J", "sigkill-client", "--", sys.executable, "-c", script2)
    wait_until(lambda: written(gc2), "the second job started its child")
    pid2 = int(gc2.read_text())
    p.kill()
    p.wait()
    wait_until(lambda: not _pid_alive(pid2), "the second job's child is killed")
    wait_unlocked(env)


def test_submit_logs_and_acct(env: dict[str, str], tmp_path: Path) -> None:
    # relative -D and -o as in Slurm: -D from where mbatch ran, -o from the job's working directory
    submit = tmp_path.resolve() / "submit"
    (submit / "sub").mkdir(parents=True)
    script = "import os; print('batch-line-1', os.getcwd())"
    jid = submit_id(env, "-c", "-t", "1m", "-J", "batch-hi", "-A", "agent_a", "-D", "sub", "-o", "out.log", "--", sys.executable, "-c", script, cwd=submit)
    done = wait_job(env, jid, {"COMPLETED"})
    assert done["exit_code"] == 0 and done["log_path"] == str(submit / "sub" / "out.log")
    assert (submit / "sub" / "out.log").read_text() == f"batch-line-1 {submit / 'sub'}\n"
    logs = run_matcha(env, "matcha", "logs", str(jid))
    assert logs.returncode == 0 and "batch-line-1" in logs.stdout
    acct = run_matcha(env, "macct", "--limit", "5")
    assert "batch-hi" in acct.stdout and "COMPLETED" in acct.stdout


def test_submitter_environment_stays_in_a_private_file(env: dict[str, str], tmp_path: Path) -> None:
    secret = "s3cret-marker-" + "x" * 300_000  # also a request line of ~300 KB
    sub = {**env, "SOME_TOKEN": secret}
    logs = Path(env["MATCHA_LOG_DIR"])
    go = tmp_path / "go"
    check = (
        "import hashlib, os, time\n"
        f"assert hashlib.sha256(os.environ['SOME_TOKEN'].encode()).hexdigest() == {hashlib.sha256(secret.encode()).hexdigest()!r}\n"
        f"while not os.path.exists({str(go)!r}): time.sleep(0.05)\n"
    )
    waiting = submit_id(sub, "-c", "-t", "1m", "-b", "+1h", "--", "true")
    running = submit_id(sub, "-c", "-t", "1m", "--", sys.executable, "-c", check)
    wait_job(env, running, {"RUNNING"})
    for jid in (waiting, running):
        assert (logs / f"job-{jid}.env").stat().st_mode & 0o777 == 0o600

    shown = run_matcha(env, "mqueue", "--json").stdout + run_matcha(env, "mcontrol", "show", "job", str(running)).stdout
    assert run_matcha(env, "mcancel", str(waiting)).returncode == 0
    go.write_text("x")
    assert wait_job(env, running, {"COMPLETED", "FAILED"})["state"] == "COMPLETED"
    shown += run_matcha(env, "macct", "--json").stdout
    assert not list(logs.glob("*.env"))
    stored = b"".join(p.read_bytes() for p in tmp_path.glob("matcha.db*"))
    assert b"s3cret-marker" not in stored and "s3cret-marker" not in shown


def test_priority_and_preemption(env: dict[str, str], tmp_path: Path) -> None:
    # 1. the owner's p0 job SIGSTOPs a running p3 job, which resumes when it ends
    marker, gate = tmp_path / "resumed.txt", tmp_path / "owner-done"
    p3_script = wait_for_file(gate) + f"open({str(marker)!r}, 'w').write('done')"
    jid = submit_id(env, "-G", "-t", "1m", "-J", "p3-work", "-A", "worker_main", "--", sys.executable, "-c", p3_script)
    wait_job(env, jid, {"RUNNING"})
    assert Path(env["GPU_LOCK"]).exists()

    owner = submit_id(env, "-G", "-t", "1m", "-J", "owner", "--", sys.executable, "-c", wait_for_file(gate))  # no -A: the owner
    wait_job(env, jid, {"SUSPENDED"})
    assert wait_job(env, owner, {"RUNNING"})["priority"] == 0
    gate.write_text("x")
    wait_job(env, owner, {"COMPLETED"})
    wait_job(env, jid, {"COMPLETED"})
    assert marker.read_text() == "done"

    t_res = run_matcha(env, "matcha", "test", "-c", "-t", "30s", "-A", "tester_main")
    assert t_res.returncode == 0 and "p1" in t_res.stdout, t_res.stdout + t_res.stderr
    assert run_matcha(env, "mcancel", t_res.stdout.split()[0]).returncode == 0

    # 2. p1 preempts a --requeue p3 job, runs first, then p3 runs again
    flag = tmp_path / "p3_runs.txt"
    rq_script = (
        "import signal, sys, time; "
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); "
        f"open({str(flag)!r}, 'a').write('run\\n'); "
        f"open({str(flag)!r}).read().count('run') > 1 or time.sleep(50); "  # the first run lasts until it is preempted
        f"open({str(flag)!r}, 'a').write('end\\n')"
    )
    rq_id = submit_id(env, "-G", "-t", "1m", "--requeue", "-J", "requeue-p3", "-A", "worker_main", "--", sys.executable, "-c", rq_script)
    wait_until(lambda: written(flag), "the p3 job is running")

    p1_id = submit_id(env, "-G", "-t", "1m", "-J", "p1-urgent", "-A", "urgent_main", "--", sys.executable, "-c", "import time; time.sleep(0.3)")
    wait_job(env, p1_id, {"COMPLETED"})
    wait_job(env, rq_id, {"COMPLETED"})
    lines = flag.read_text().splitlines()
    assert lines.count("run") >= 2 and lines[-1] == "end"


def test_daemon_restart_keeps_a_running_submit_job(tmp_path: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="matchar-", dir="/tmp") as sdir:
        e = sandbox_env(tmp_path, sdir)
        go = tmp_path / "go"
        wait = wait_for_file(go)
        proc = _start_daemon(e)
        try:
            jid = submit_id(e, "-G", "-t", "1m", "-J", "survivor", "--", sys.executable, "-c", wait + "print('survived')")
            bad = submit_id(e, "-c", "-t", "1m", "-J", "fails", "--", sys.executable, "-c", wait + "sys.exit(3)")
            pgid = wait_job(e, jid, {"RUNNING"})["pgid"]
            wait_job(e, bad, {"RUNNING"})
            proc.terminate()
            proc.wait(timeout=5)
            assert _pid_alive(pgid)  # the job outlives the daemon
            proc = _start_daemon(e)
            assert wait_job(e, jid, {"RUNNING"})["pgid"] == pgid  # adopted, still holding the GPU lock
            assert Path(e["GPU_LOCK"]).exists()
            go.write_text("x")
            done = wait_job(e, jid, {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "PREEMPTED"})
            assert (done["state"], done["exit_code"]) == ("COMPLETED", 0)  # read from the job's exit file
            failed = wait_job(e, bad, {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "PREEMPTED"})
            assert (failed["state"], failed["state_reason"], failed["exit_code"]) == ("FAILED", "ExitCode:3", 3)
            assert not Path(e["GPU_LOCK"]).exists() and not list(Path(e["MATCHA_LOG_DIR"]).glob("*.exit"))
            assert "survived" in run_matcha(e, "matcha", "logs", str(jid)).stdout
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def test_dependencies_and_lock_ownership(env: dict[str, str], tmp_path: Path) -> None:
    # Parents still run when their children are submitted, so the children first wait with reason Dependency.
    go_ok, go_fail = tmp_path / "go-ok", tmp_path / "go-fail"
    # 1. afterok starts the child once the parent succeeded
    p = submit_id(env, "-c", "-t", "30s", "-J", "parent-ok", "--", sys.executable, "-c", wait_for_file(go_ok))
    c_ok = submit_id(env, "-c", "-t", "30s", "-d", f"afterok:{p}", "-J", "child-ok", "--", sys.executable, "-c", "print('child')")
    go_ok.touch()
    wait_job(env, c_ok, {"COMPLETED"})

    # 2. afterok cancels the child when the parent fails; afterany starts it anyway
    fail = wait_for_file(go_fail) + "sys.exit(1)"
    pf = submit_id(env, "-c", "-t", "30s", "-J", "parent-fail", "--", sys.executable, "-c", fail)
    c_cancel = submit_id(env, "-c", "-t", "30s", "-d", f"afterok:{pf}", "-J", "child-cancel", "--", sys.executable, "-c", "print('never')")
    c_any = submit_id(env, "-c", "-t", "30s", "-d", f"afterany:{pf}", "-J", "child-any", "--", sys.executable, "-c", "print('any')")
    go_fail.touch()
    res = wait_job(env, c_cancel, {"CANCELLED"})
    assert res["state_reason"] == "DependencyNeverSatisfied"
    wait_job(env, c_any, {"COMPLETED"})

    # 3. job_id keyed .gpu-lock prevents cross-job release
    sys.path.insert(0, str(ROOT / "src"))
    from matcha_sched import lock as matcha_lock

    old_lock = os.environ.get("GPU_LOCK")
    os.environ["GPU_LOCK"] = env["GPU_LOCK"]
    try:
        assert matcha_lock.acquire_lock(101, "same_agent", "job1", 60) is None
        assert matcha_lock.acquire_lock(102, "same_agent", "job2", 60) is not None
        assert not matcha_lock.release_lock(102)
        assert Path(env["GPU_LOCK"]).exists()
        assert matcha_lock.release_lock(101)
        assert not Path(env["GPU_LOCK"]).exists()
    finally:
        if old_lock is None:
            os.environ.pop("GPU_LOCK", None)
        else:
            os.environ["GPU_LOCK"] = old_lock


def test_empty_night_window_does_not_block_near_midnight(tmp_path: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="matchan-", dir="/tmp") as sdir:
        e = sandbox_env(tmp_path, sdir, MATCHA_NOW="2026-11-27T23:30:00-05:00")
        proc = _start_daemon(e)
        try:
            res = run_matcha(e, "mrun", "-G", "-t", "1h", "-A", "worker_main", "--", sys.executable, "-c", "print('midnight-ok')")
            assert res.returncode == 0 and "midnight-ok" in res.stdout
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def test_python39_compatibility(tmp_path: Path) -> None:
    py39 = "/usr/bin/python3"
    if not Path(py39).exists():
        pytest.skip("/usr/bin/python3 not present")
    with tempfile.TemporaryDirectory(prefix="matchap39-", dir="/tmp") as sdir:
        e = sandbox_env(tmp_path, sdir)
        proc = _start_daemon(e, py=py39)
        try:
            r = run_matcha(e, "mrun", "-c", "-t", "15s", "-A", "agent_a", "--", py39, "-c", "print('py39-ok')", py=py39)
            assert r.returncode == 0 and "py39-ok" in r.stdout
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def test_normal_exit_keeps_booking_until_background_process_finishes(env: dict[str, str], tmp_path: Path) -> None:
    marker = tmp_path / "release"
    child = wait_for_file(marker)
    parent = f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', {child!r}]); sys.exit(7)"
    jid = submit_id(env, "-A", "job-a", "-G", "-t", "20s", "--", sys.executable, "-c", parent)
    try:
        exit_file = tmp_path / "logs" / f"job-{jid}.exit"
        wait_until(lambda: written(exit_file).strip(), "the job's main process ended")
        assert written(exit_file).strip() == "7"
        second = submit_id(env, "-A", "job-b", "-G", "-t", "10s", "--", "true")
        assert wait_job(env, second, {"PENDING", "COMPLETED"})["state"] == "PENDING"
        assert "holder: job-a" in Path(env["GPU_LOCK"]).read_text()
        assert run_matcha(env, "mcancel", "-A", "job-b", str(jid)).returncode == 2
    finally:
        marker.touch()
    assert wait_job(env, jid, {"FAILED"})["exit_code"] == 7
    wait_job(env, second, {"COMPLETED"})


def test_submit_immediately_streams_result_after_higher_priority_job(env: dict[str, str], tmp_path: Path) -> None:
    gate = tmp_path / "finish"
    blocker = submit_id(env, "-G", "-t", "15s", "-A", "first", "--", sys.executable, "-c", wait_for_file(gate))
    normal = popen_matcha(env, "mrun", "-G", "-t", "10s", "-A", "normal", "--", sys.executable, "-c",
                          "import sys; print('output'); sys.exit(4)")
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            queue = json.loads(run_matcha(env, "mqueue", "--json").stdout)["jobs"]
            if any(j["agent"] == "normal" and j["state"] == "PENDING" for j in queue):
                break
        else:
            pytest.fail("foreground job was never queued")
        urgent = submit_id(env, "-G", "-t", "15s", "-A", "urgent", "--", "true")
        queue = json.loads(run_matcha(env, "mqueue", "--json").stdout)["jobs"]
        assert [j["id"] for j in queue if j["state"] == "PENDING"] == [urgent, queue[-1]["id"]]
        assert queue[-1]["agent"] == "normal"
    finally:
        gate.touch()
    out, err = normal.communicate(timeout=10)
    assert normal.returncode == 4 and "output" in out and "in queue" in err
    history = json.loads(run_matcha(env, "macct", "--json").stdout)
    times = {j["id"]: j for j in history}
    assert times[blocker]["ended_at"] <= times[urgent]["started_at"]
    assert times[urgent]["ended_at"] <= times[queue[-1]["id"]]["started_at"]


def test_a_client_that_reads_slowly_gets_all_output_and_the_job_finishes(env: dict[str, str]) -> None:
    script = "import sys, time; sys.stdout.write('x' * 400_000); sys.stdout.flush(); time.sleep(.6); print('end'); sys.exit(7)"
    clients = [popen_matcha(env, "mrun", "-c", "-t", "20s", "-J", f"slow-{i}", "--", sys.executable, "-c", script) for i in range(2)]
    results = []
    for client, pause in zip(clients, (.2, 1.5)):  # stops reading while the job runs; until after it has ended
        out = client.stdout.read(1)
        time.sleep(pause)
        out += client.stdout.read()
        results.append((len(out), out[-4:], client.wait(timeout=10), client.stderr.read()))
    assert results == [(400_004, "end\n", 7, "")] * 2
    history = json.loads(run_matcha(env, "macct", "--json").stdout)
    assert [(j["state"], j["exit_code"]) for j in history] == [("FAILED", 7)] * 2


def test_an_interrupt_reaches_the_job_while_its_output_is_not_being_read(env: dict[str, str]) -> None:
    script = "import sys, time; sys.stdout.write('x' * 400_000); sys.stdout.flush(); time.sleep(60)"
    client = popen_matcha(env, "mrun", "-c", "-t", "2m", "--", sys.executable, "-c", script)
    client.stdout.read(1)
    time.sleep(.5)
    jid = json.loads(run_matcha(env, "mqueue", "--json").stdout)["jobs"][0]["id"]
    client.send_signal(signal.SIGINT)
    assert wait_job(env, jid, {"CANCELLED"})["state_reason"] == "UserCancelled"  # nothing was read meanwhile
    assert len(client.stdout.read()) == 399_999
    assert client.wait(timeout=10) == 130


def test_commands_that_connect_at_the_same_moment_are_all_answered(env: dict[str, str]) -> None:
    together = threading.Barrier(32)
    answers: list[bytes] = []

    def ping() -> None:
        with socket.socket(socket.AF_UNIX) as s:
            together.wait()
            try:
                s.connect(env["MATCHA_SOCK"])
                s.sendall(b'{"method":"ping"}\n')
                answers.append(s.recv(4096)[:10])
            except OSError as exc:
                answers.append(repr(exc).encode())

    threads = [threading.Thread(target=ping) for _ in range(32)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert answers == [b'{"ok":true'] * 32
