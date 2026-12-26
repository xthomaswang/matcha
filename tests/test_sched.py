"""Scheduling decisions for the three job kinds (gpu, cpu, exclusive), in-process.

The daemon's tick runs against a sandbox database with `alloc` jobs (no process: a job "exits" when it is
cancelled) and a clock fixed through MATCHA_NOW, so no daemon or socket is involved. A few checks that need a
fresh process or the real command line start one.
"""
from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from matcha_sched import config, daemon, db, lock, procs  # noqa: E402

T0 = "2026-12-01T12:00:00+00:00"  # outside the night window


def at(minutes: int) -> str:
    return f"2026-12-01T12:{minutes:02d}:00+00:00"


@pytest.fixture
def d(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> daemon.MatchaDaemon:
    monkeypatch.setenv("MATCHA_CONFIG", str(tmp_path / "no-config.json"))
    monkeypatch.setenv("MATCHA_DB", str(tmp_path / "matcha.db"))
    monkeypatch.setenv("MATCHA_SOCK", str(tmp_path / "none.sock"))
    monkeypatch.setenv("MATCHA_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("GPU_LOCK", str(tmp_path / "gpu-lock"))
    monkeypatch.setenv("MATCHA_AUTOSTART", "0")
    monkeypatch.setenv("MATCHA_NOW", T0)
    monkeypatch.setattr(procs, "cpu_full", lambda recent: False)  # not this machine's load average
    monkeypatch.setattr(procs, "memory_tight", lambda: False, raising=False)  # nor its memory
    db.init_db()
    return daemon.MatchaDaemon()


def book(d: daemon.MatchaDaemon, lanes: str, limit: str = "20m", agent: str = "someone") -> int:
    with db.connect() as conn:
        job = d._job_from_params(
            conn,
            {"lanes": lanes, "exclusive": lanes == config.EXCLUSIVE, "time_limit_s": config.parse_duration(limit), "agent": agent},
            mode="alloc",
        )
    d.tick()
    return int(job["id"])


def end(d: daemon.MatchaDaemon, jid: int) -> None:
    d.cancel_jobs(job_ids=[jid])
    d.tick()


def st(jid: int) -> tuple[str, str | None]:
    with db.connect() as conn:
        j = db.get_job(conn, jid)
    assert j is not None
    return j["state"], j.get("state_reason")


EXCL = config.EXCLUSIVE


def test_two_cpu_jobs_run_at_once(d: daemon.MatchaDaemon) -> None:
    a, b = book(d, "cpu"), book(d, "cpu")
    assert st(a)[0] == st(b)[0] == "RUNNING"


def test_cpu_and_gpu_do_not_wait_for_each_other(d: daemon.MatchaDaemon) -> None:
    g = book(d, "gpu")
    c = book(d, "cpu")
    assert st(g)[0] == st(c)[0] == "RUNNING"
    end(d, g)
    g2 = book(d, "gpu")  # a GPU job starts while a CPU job runs
    assert st(g2)[0] == "RUNNING"


def test_a_lower_level_cpu_job_waits_while_a_higher_level_job_runs_and_the_cpus_are_full(
    d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []
    full = [True]
    monkeypatch.setattr(procs, "cpu_full", lambda recent: asked.append(recent) is None and full[0])
    db.set_level("urgent_main", 1)
    hi = book(d, "gpu", agent="urgent_main")
    lo = book(d, "cpu")
    same = book(d, "cpu", agent="urgent_main")  # the same level does not wait
    assert st(hi)[0] == st(same)[0] == "RUNNING"
    assert st(lo) == ("PENDING", "MachineBusy")
    assert asked and asked[0] == 1  # the p1 job started this minute counts on top of the load average
    full[0] = False
    d.tick()
    assert st(lo)[0] == "RUNNING"


def test_a_full_machine_holds_no_cpu_job_without_a_higher_level_job(d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(procs, "cpu_full", lambda recent: True)
    a, b = book(d, "cpu"), book(d, "cpu")
    assert st(a)[0] == st(b)[0] == "RUNNING"


def test_the_owner_is_p0_and_matcha_test_is_p1(d: daemon.MatchaDaemon) -> None:
    owner = book(d, "cpu", agent="user")
    with db.connect() as conn:
        t = d._job_from_params(conn, {"lanes": "cpu", "time_limit_s": 0, "agent": "tester_main"}, mode="test")
        assert db.get_job(conn, owner)["priority"] == config.USER_LEVEL == 0
    assert t["priority"] == config.TEST_LEVEL == 1 and t["agent"] == "tester_main"


def test_a_second_gpu_job_waits(d: daemon.MatchaDaemon) -> None:
    g1, g2 = book(d, "gpu"), book(d, "gpu")
    assert st(g1)[0] == "RUNNING" and st(g2) == ("PENDING", "Resources")
    end(d, g1)
    assert st(g2)[0] == "RUNNING"


def test_a_shared_gpu_job_runs_beside_one_gpu_job(d: daemon.MatchaDaemon) -> None:
    g, s = book(d, "gpu"), book(d, "share")
    assert st(g)[0] == st(s)[0] == "RUNNING"
    assert (lock.read_lock() or {}).get("job_id") == str(g)
    s2, g2 = book(d, "share"), book(d, "gpu")  # one of each kind at a time
    assert st(s2) == st(g2) == ("PENDING", "Resources")
    end(d, s)
    assert st(s2)[0] == "RUNNING" and st(g2)[0] == "PENDING"
    assert (lock.read_lock() or {}).get("job_id") == str(g)  # a shared job never held it
    end(d, g)
    assert st(g2)[0] == "RUNNING"


def test_a_gpu_job_starts_beside_a_shared_one_and_takes_the_lock(d: daemon.MatchaDaemon) -> None:
    s = book(d, "share")
    assert st(s)[0] == "RUNNING" and lock.read_lock() is None
    g = book(d, "gpu")
    assert st(g)[0] == "RUNNING" and (lock.read_lock() or {}).get("job_id") == str(g)


def test_a_shared_job_queues_for_the_gpu_while_memory_is_tight(d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    tight = [True]
    monkeypatch.setattr(procs, "memory_tight", lambda: tight[0])
    g, s = book(d, "gpu"), book(d, "share")
    assert st(g)[0] == "RUNNING" and st(s) == ("PENDING", "MemoryTight")
    tight[0] = False
    d.tick()
    assert st(s)[0] == "RUNNING"
    end(d, s)
    end(d, g)
    tight[0] = True
    assert st(book(d, "share"))[0] == "RUNNING"  # with the GPU to itself it starts like any other GPU job


def test_a_shared_job_never_runs_beside_the_owners_gpu_job(d: daemon.MatchaDaemon) -> None:
    s = book(d, "share")
    owner = book(d, "gpu", agent="user")
    d.tick()
    assert st(owner)[0] == "RUNNING" and st(s) == ("SUSPENDED", f"PreemptedBy:{owner}")
    s2 = book(d, "share")
    assert st(s2) == ("PENDING", "Resources")
    end(d, owner)
    assert st(s)[0] == "RUNNING" and st(s2)[0] == "PENDING"


def test_exclusive_waits_for_a_shared_job_and_holds_later_ones_back(d: daemon.MatchaDaemon) -> None:
    s = book(d, "share")
    x = book(d, EXCL)
    assert st(x) == ("PENDING", "Resources")
    end(d, s)
    assert st(x)[0] == "RUNNING"
    assert st(book(d, "share")) == ("PENDING", "Resources")


def test_a_shared_job_waits_while_another_tool_holds_the_gpu_lock(d: daemon.MatchaDaemon) -> None:
    lock.lock_path().write_text("holder: another tool\n")  # it cannot say whether it minds company
    s = book(d, "share")
    assert st(s)[0] == "PENDING" and (st(s)[1] or "").startswith("GpuLock:")
    lock.lock_path().unlink()
    d.tick()
    assert st(s)[0] == "RUNNING"


def test_low_priority_shared_jobs_stay_out_of_a_night_window_with_work(d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    with db.connect() as conn:
        d._job_from_params(conn, {"lanes": "gpu", "time_limit_s": 60, "agent": "a", "partition": "night"}, mode="alloc")
    night = config.in_night_window(config.now_dt())[1].timestamp() + 60
    monkeypatch.setattr(procs, "power_ok", lambda: (False, "battery"))  # the night job itself may not start
    monkeypatch.setenv("MATCHA_NOW", config.ts_to_dt(night).isoformat())
    assert st(book(d, "share")) == ("PENDING", "NightWindow")


def test_exclusive_waits_for_everything_and_blocks_everything(d: daemon.MatchaDaemon) -> None:
    c, g = book(d, "cpu"), book(d, "gpu")
    x = book(d, EXCL)
    assert st(x) == ("PENDING", "Resources")
    end(d, c)
    assert st(x)[0] == "PENDING"
    end(d, g)
    assert st(x)[0] == "RUNNING"
    assert (lock.read_lock() or {}).get("job_id") == str(x)  # it holds the GPU lock too
    c2, g2 = book(d, "cpu", "1m"), book(d, "gpu", "1m")
    assert st(c2) == ("PENDING", "Resources") and st(g2) == ("PENDING", "Resources")
    end(d, x)
    assert st(c2)[0] == st(g2)[0] == "RUNNING"


def test_exclusive_is_not_starved_by_later_cpu_jobs(d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    c1 = book(d, "cpu")  # 20 min limit, real runs are much shorter
    monkeypatch.setenv("MATCHA_NOW", at(1))
    x = book(d, EXCL, "30m")
    monkeypatch.setenv("MATCHA_NOW", at(2))
    c2 = book(d, "cpu")  # would not end before x's reserved start
    assert st(x) == ("PENDING", "Resources") and st(c2) == ("PENDING", "BackfillReserved")
    end(d, c1)  # x starts when c1 actually exits, not at c1's limit
    assert st(x)[0] == "RUNNING" and st(c2)[0] == "PENDING"
    end(d, x)
    assert st(c2)[0] == "RUNNING"


def test_priority_still_decides_who_is_ahead_of_an_exclusive_job(d: daemon.MatchaDaemon) -> None:
    db.set_level("urgent_main", 2)
    c1 = book(d, "cpu")
    x = book(d, EXCL)
    hi = book(d, "cpu", agent="urgent_main")  # p2 is ahead of the p3 exclusive job, so it is not held back
    assert st(x)[0] == "PENDING" and st(hi)[0] == "RUNNING"
    end(d, c1)
    assert st(x)[0] == "PENDING"
    end(d, hi)
    assert st(x)[0] == "RUNNING"


def test_a_short_job_backfills_before_a_reservation(d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    book(d, "cpu")  # running until at most 12:20
    x = book(d, EXCL)
    monkeypatch.setenv("MATCHA_NOW", at(1))
    short = book(d, "cpu", "5m")  # ends by 12:06, before x could start
    assert st(x)[0] == "PENDING" and st(short)[0] == "RUNNING"


def test_an_old_both_row_reads_as_exclusive(d: daemon.MatchaDaemon) -> None:
    now = config.now_ts()
    with db.connect() as conn:  # a row as the previous version wrote it for -gc
        old = db.insert_job(
            conn, name="train", reason="train", agent="someone", priority=3, partition="default", lanes="both",
            mode="alloc", state="RUNNING", submitted_at=now, started_at=now, time_limit_s=7200,
        )
    c = book(d, "cpu")
    assert st(c) == ("PENDING", "Resources")
    end(d, old)
    assert st(c)[0] == "RUNNING"


def test_cron_runs_keep_their_own_copy_of_the_environment(d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    with db.connect() as conn:  # a night cron job: its run waits (outside the night window), so nothing is started
        tmpl = d._job_from_params(
            conn,
            {"lanes": "cpu", "time_limit_s": 60, "partition": "night", "cron_expr": "* * * * *", "command": ["true"],
             "environ": {"SOME_TOKEN": "t"}, "output": "/tmp/cron-x.log"},
            mode="submit",
        )["id"]
    monkeypatch.setenv("MATCHA_NOW", at(1))
    d.tick()
    with db.connect() as conn:
        run = next(j for j in db.list_active_jobs(conn) if j.get("parent_id") == tmpl)
    assert run["log_path"] == "/tmp/cron-x.log"  # each run writes to the template's -o
    run = run["id"]
    assert procs.env_file(run).read_text() == procs.env_file(tmpl).read_text()
    end(d, tmpl)  # cancelling the cron job removes its file; the waiting run keeps its own until it ends
    assert not procs.env_file(tmpl).exists() and st(run)[0] == "PENDING" and procs.env_file(run).exists()
    end(d, run)
    assert not procs.env_file(run).exists()


def test_startup_sweep_removes_only_files_of_ended_jobs(d: daemon.MatchaDaemon) -> None:
    with db.connect() as conn:  # night: stays pending at T0
        waiting = d._job_from_params(
            conn, {"lanes": "cpu", "time_limit_s": 60, "partition": "night", "command": ["true"], "environ": {"A": "1"}}, mode="submit"
        )["id"]
    procs.save_env(99999, "{}")  # no such job: left by a daemon that stopped at the wrong moment
    other = config.path("log_dir") / "job-notes.env"  # not a job's file: left alone
    other.write_text("x")
    procs.sweep_env_files()
    assert not procs.env_file(99999).exists() and procs.env_file(waiting).exists() and other.exists()


def test_startup_raises_the_open_file_limit_but_never_lowers_it() -> None:
    # in a fresh process, so the test runner keeps its own limit; 256 is what launchd starts the daemon with
    code = (
        "import resource, sys; sys.path.insert(0, sys.argv[1]); from matcha_sched import daemon\n"
        "N = resource.RLIMIT_NOFILE; hard = resource.getrlimit(N)[1]\n"
        "for start in (256, min(hard, 2_000_000)):\n"
        "    try:\n"
        "        resource.setrlimit(N, (start, hard))\n"
        "    except (ValueError, OSError):  # an older macOS refuses so high a limit: nothing to check\n"
        "        continue\n"
        "    daemon.raise_open_file_limit(); soft = resource.getrlimit(N)[0]\n"
        "    assert max(start, 10240) <= soft <= hard, (start, soft, hard)\n"
    )
    r = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT / "src")], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr


def test_gc_and_gres_both_are_rejected(d: daemon.MatchaDaemon, tmp_path: Path) -> None:
    for gpu, cpu, gres in ((True, True, None), (False, False, "both"), (True, False, "both")):
        with pytest.raises(ValueError, match="is gone: use -G for anything that touches the GPU .* or --exclusive"):
            config.parse_lanes(gpu, cpu, gres)
    with pytest.raises(ValueError, match=r"^--gres both is gone"):
        config.parse_lanes(False, False, "both")
    assert config.parse_lanes(False, False, None, exclusive=True) == EXCL
    assert config.parse_lanes(True, False, None, exclusive=True) == EXCL
    assert config.parse_lanes(False, True, None, exclusive=True) == EXCL
    with db.connect() as conn, pytest.raises(ValueError, match="-gc is gone"):  # an older client sending 'both'
        d._job_from_params(conn, {"lanes": "both", "time_limit_s": 60}, mode="alloc")

    env = {"PATH": "/usr/bin:/bin", "MATCHA_AUTOSTART": "0", "MATCHA_SOCK": str(tmp_path / "none.sock"), "MATCHA_DB": str(tmp_path / "x.db"),
           "MATCHA_CONFIG": str(tmp_path / "no-config.json")}
    for flags in (["-gc"], ["--gres", "both"]):
        r = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "mrun"), *flags, "-t", "1m", "--", "true"],
                           capture_output=True, text=True, env=env, timeout=20)
        assert r.returncode == 2 and "is gone: use -G for anything that touches the GPU" in r.stderr


def test_relative_paths_are_refused_at_submission(d: daemon.MatchaDaemon) -> None:
    for key in ("cwd", "output"):  # as an older client sent -D and -o, unresolved
        with db.connect() as conn, pytest.raises(ValueError, match="relative path"):
            d._job_from_params(conn, {"lanes": "cpu", "time_limit_s": 60, "command": ["true"], key: "runs/x.log"}, mode="submit")


def test_a_job_whose_log_cannot_be_created_fails_alone(d: daemon.MatchaDaemon, tmp_path: Path) -> None:
    afile = tmp_path / "afile"
    afile.write_text("")
    with db.connect() as conn:  # its log's directory would be under a file
        bad = d._job_from_params(
            conn, {"lanes": "gpu", "time_limit_s": 60, "command": ["true"], "output": str(afile / "runs" / "x.log")}, mode="submit"
        )["id"]
    behind = book(d, "gpu")  # book() runs a pass
    assert st(bad)[0] == "FAILED" and str(st(bad)[1]).startswith("LogOpenError:")
    d.tick()
    assert st(behind)[0] == "RUNNING" and (lock.read_lock() or {}).get("job_id") == str(behind)  # the lock was let go


def test_a_cron_job_without_a_next_time_fails_alone(d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MATCHA_NOW", "2028-01-15T12:00:00+00:00")
    with db.connect() as conn:  # night partition: its run waits at noon, so nothing is started
        tmpl = d._job_from_params(
            conn, {"lanes": "cpu", "time_limit_s": 60, "partition": "night", "cron_expr": "0 12 29 2 *", "command": ["true"]},
            mode="submit",
        )["id"]
    monkeypatch.setenv("MATCHA_NOW", "2028-02-29T12:00:30+00:00")  # it runs; the next 29 February is 4 years away
    c = book(d, "cpu")
    assert st(tmpl)[0] == "FAILED" and str(st(tmpl)[1]).startswith("CronError:") and st(c)[0] == "RUNNING"


def test_a_pass_that_raises_keeps_what_it_already_did(d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    with db.connect() as conn:
        jid = d._job_from_params(conn, {"lanes": "cpu", "time_limit_s": 60, "command": ["sleep", "30"]}, mode="submit")["id"]
    launch_then_fail = d._dispatch_with_backfill

    def dispatch_then_raise(*args: object) -> None:
        launch_then_fail(*args)
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(d, "_dispatch_with_backfill", dispatch_then_raise)
        with pytest.raises(OSError):
            d.tick()
    try:
        assert st(jid)[0] == "RUNNING"  # not back to PENDING, to be started a second time
    finally:
        procs.killpg_safe(d._procs[jid].pid, signal.SIGKILL)


def test_a_job_whose_directory_is_gone_does_not_run(d: daemon.MatchaDaemon, tmp_path: Path) -> None:
    gone, marker = tmp_path / "gone", tmp_path / "ran"
    gone.mkdir()
    with db.connect() as conn:  # night: it waits at noon, while the directory is removed
        jid = d._job_from_params(
            conn, {"lanes": "gpu", "time_limit_s": 60, "partition": "night", "cwd": str(gone), "command": ["touch", str(marker)]}, mode="submit"
        )["id"]
    gone.rmdir()
    with db.connect() as conn:
        db.update_job(conn, jid, partition="default")
    d.tick()
    assert st(jid) == ("FAILED", f"ChdirError:{gone}") and not marker.exists() and lock.read_lock() is None
    with db.connect() as conn:
        log = db.get_job(conn, jid)["log_path"]  # type: ignore[index]
    assert f"working directory {gone} is missing" in Path(log).read_text()


def test_resume_retries_when_an_external_tool_temporarily_holds_the_lock(d: daemon.MatchaDaemon) -> None:
    worker = book(d, "gpu")
    owner = book(d, "gpu", agent="user")
    assert st(worker)[0] == "SUSPENDED"
    d.cancel_jobs(job_ids=[owner])
    assert lock.acquire_lock(876, "another tool", "busy", 30) is None
    d.tick()
    assert st(worker)[0] == "SUSPENDED" and lock.lock_holder() == "another tool"
    lock.release_lock(876)
    d.tick()
    assert st(worker)[0] == "RUNNING" and lock.lock_holder() == "someone"


def test_only_an_eligible_waiter_asks_a_job_to_yield(d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = book(d, "gpu")
    db.set_level("urgent", 2)
    with db.connect() as conn:
        d._job_from_params(conn, {"agent": "urgent", "lanes": "gpu", "time_limit_s": 60, "begin_at": config.now_ts() + 60}, "alloc")
    d.tick()
    assert d._dispatch_rpc("asked", {"id": worker})["asked"] is None
    monkeypatch.setenv("MATCHA_NOW", at(1))
    assert d._dispatch_rpc("asked", {"id": worker})["asked"][0] == "wrap-up"


def test_cancel_rejects_mixed_selectors_before_acting(d: daemon.MatchaDaemon) -> None:
    a = book(d, "cpu", agent="a")
    b = book(d, "cpu", agent="b")
    for params in ({"ids": [a], "agent": "b"}, {"all": True, "ids": [a]}, {"name": "*", "partition": "default"}):
        with pytest.raises(ValueError, match="exactly one"):
            d._dispatch_rpc("cancel", params)
        assert st(a)[0] == st(b)[0] == "RUNNING"
    d.cancel_jobs(job_ids=[a, b])
    assert st(a)[0] == st(b)[0] == "CANCELLED"


def test_cancel_by_account_keeps_other_jobs(d: daemon.MatchaDaemon) -> None:
    a = book(d, "cpu", agent="builder")
    b = book(d, "cpu", agent="builder-two")
    assert [j["id"] for j in d.cancel_jobs(agent="BUILDER")] == [a]
    assert st(b)[0] == "RUNNING"


def test_history_cursor_stays_stable_as_new_jobs_finish(d: daemon.MatchaDaemon) -> None:
    def finish():
        jid = book(d, "cpu")
        end(d, jid)
        return jid

    first, second, third = finish(), finish(), finish()
    assert [j["id"] for j in d._dispatch_rpc("acct", {"limit": 2})["jobs"]] == [third, second]
    finish()
    page = d._dispatch_rpc("acct", {"limit": 2, "before_id": second})
    assert [j["id"] for j in page["jobs"]] == [first]


def test_tick_reuses_read_only_rows_but_refreshes_after_a_timeout(
    d: daemon.MatchaDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = book(d, EXCL, "2m")
    waiting = book(d, "cpu")
    scans = 0
    read = db.list_active_jobs

    def counted(conn):
        nonlocal scans
        scans += 1
        return read(conn)

    monkeypatch.setattr(db, "list_active_jobs", counted)
    d.tick()
    assert scans == 1 and st(waiting)[0] == "PENDING"

    monkeypatch.setenv("MATCHA_NOW", at(3))
    d.tick()
    assert st(running)[0] == "TIMEOUT"
    assert st(waiting)[0] == "RUNNING"  # fresh state, same pass


def test_queued_client_reuses_its_reader_and_can_still_disconnect(d: daemon.MatchaDaemon) -> None:
    import socket
    import threading
    import time
    from unittest.mock import patch

    book(d, EXCL)
    ours, client = socket.socketpair()
    params = {"lanes": "cpu", "time_limit_s": 30, "agent": "builder", "command": ["true"]}
    with patch.object(db, "connect", wraps=db.connect) as connect, patch.object(db, "get_job", wraps=db.get_job) as look:
        stream = threading.Thread(target=d._handle_follow_run, args=(ours, params, bytearray()), daemon=True)
        stream.start()
        assert b'"PENDING"' in client.recv(65536)
        connects, looks = connect.call_count, look.call_count
        time.sleep(3 * config.TICK_INTERVAL)
        assert connect.call_count == connects
        assert 1 <= look.call_count - looks <= 4  # one per TICK_INTERVAL, not one per 50 ms
        client.close()  # disconnected while still pending
        stream.join(timeout=5)
    ours.close()
    assert not stream.is_alive()
    assert d._dispatch_rpc("acct", {"agent": "builder"})["jobs"][0]["state"] == "CANCELLED"
