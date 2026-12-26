"""The web API uses the same daemon methods as the CLI. No local queue or hardware required."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from matcha_sched.web import metrics, server


@pytest.fixture
def dashboard(monkeypatch: pytest.MonkeyPatch):
    calls = []
    job = {
        "id": 7, "agent": "new-account", "name": "Build", "priority": 3, "lanes": "both", "elapsed_s": 10,
        "state": "RUNNING", "started_at": 95, "time_limit_s": 60, "exit_code": None, "state_reason": None,
        "command": ["secret"], "cwd": "/private/work", "env_json": "private", "log_path": "private", "command_json": "private",
    }

    def rpc(method, params=None, **kwargs):
        calls.append((method, params))
        return {
            "queue": {"jobs": [job], "now": 100, "lock": None},
            "acct": {"jobs": [dict(job, id=6, state="FAILED", state_reason="ChdirError:/private/work")]},
            "levels": {"agents": {}, "default": 3},
            "set_level": {}, "cancel": {"cancelled": [job] if params == {"ids": [7]} else []},
        }[method]

    monkeypatch.setattr(server.protocol, "rpc", rpc)
    with server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as http:
        t = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": .05})
        t.start()

        def request(path, data=None, **headers):
            conn = HTTPConnection("127.0.0.1", http.server_port, timeout=3)
            h = {"Origin": f"http://127.0.0.1:{http.server_port}", "Content-Type": "application/json", **headers}
            try:
                conn.request("GET" if data is None else "POST", path, None if data is None else json.dumps(data), h)
                res = conn.getresponse()
                return res.status, res.read()
            finally:
                conn.close()

        try:
            yield request, calls
        finally:
            http.shutdown()
            t.join()


def test_dashboard_limits_browser_fields_and_handles_unavailable_daemon(dashboard, monkeypatch: pytest.MonkeyPatch):
    request, _ = dashboard
    assert b"matcha" in request("/")[1]
    status, body = request("/api")
    assert status == 200 and b"secret" not in body and b"private" not in body
    data = json.loads(body)
    assert data["jobs"][0]["elapsed"] == "00:15" and data["jobs"][0]["resource"] == "exclusive"
    assert data["recent"][0]["reason"] == "ChdirError"
    assert data["priorities"] == [{"name": "new-account", "level": 3, "match": ["new-account"]}]
    assert request("/api/missing")[0] == 404
    assert request("/api", Host="example.org")[0] == 403

    def offline(*args, **kwargs):
        raise ConnectionRefusedError

    monkeypatch.setattr(server.protocol, "rpc", offline)
    assert request("/api")[0] == 503


def test_dashboard_limits_mutations_to_local_single_jobs(dashboard):
    request, calls = dashboard
    assert request("/api/cancel", {"id": 7}, Origin="https://example.org")[0] == 403
    assert request("/api/cancel", {"all": True})[0] == 400
    assert request("/api/levels", {"agent": "new-account", "level": 0})[0] == 400
    assert calls == []
    status, body = request("/api/cancel", {"id": 7, "all": True})
    assert status == 200 and json.loads(body) == {"ok": True}
    assert calls[-1] == ("cancel", {"ids": [7]})
    assert request("/api/cancel", {"id": 8})[0] == 409
    change = {"agent": "new-account", "level": 2}
    assert request("/api/levels", change)[0] == 200 and calls[-1] == ("set_level", change)


def test_metrics_handle_missing_counters_and_expire_stale_samples(monkeypatch: pytest.MonkeyPatch):
    memory = "System-wide memory free percentage: 40%"
    monkeypatch.setattr(metrics, "run", lambda args: memory if args == ["memory_pressure"] else "")
    monkeypatch.setattr(metrics, "sample_power", lambda: dict(metrics.NO_POWER))
    monkeypatch.setattr(metrics, "sample_cpu", lambda: 25)
    assert metrics.cpu_pct_from_ticks((0, 0, 0, 0), (2, 1, 7, 0)) == 30
    s = metrics.sample()
    monkeypatch.setattr(metrics, "_history", [s])
    info = metrics.snapshot([])
    assert info["hist"] == [[25, None, None, None, 40]]
    s["at"] = time.time() - 900
    assert metrics.snapshot([]) is None


def test_recording_requires_an_explicit_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    stop = threading.Event()

    def once():
        stop.set()
        return {"cpu": 10, "use": [("omit", (1,), 1)], "ane_clients": [{"name": "omit"}]}

    monkeypatch.setattr(metrics, "_history", [])
    monkeypatch.setattr(metrics, "sample", once)
    monkeypatch.chdir(tmp_path)
    metrics.collect(stop, None)
    assert not list(tmp_path.iterdir()) and len(metrics._history) == 1
    stop.clear()
    metrics.collect(stop, tmp_path)
    assert json.loads(next(tmp_path.glob("usage-*.jsonl")).read_text()) == {"cpu": 10}


def test_schedule_preserves_daemon_order_and_distinguishes_blockers_from_holds():
    base = {"state": "PENDING", "lanes": "gpu", "priority": 3, "agent": "example", "elapsed_s": 0,
            "name": "job", "time_limit_s": 120, "submitted_at": 20, "state_reason": "Resources", "exit_code": None}
    jobs = [
        {**base, "id": 5, "priority": 1, "state_reason": "Dependency", "dependency": "afterok:2"},
        {**base, "id": 6, "priority": 2},
        {**base, "id": 1, "state": "RUNNING", "started_at": 30, "lanes": "cpu"},
        {**base, "id": 2, "state": "RUNNING", "started_at": 35},
        {**base, "id": 3},
        {**base, "id": 4, "lanes": "both"},
    ]
    rows = server._schedule(jobs, 90)
    assert [j.get("rank") for j in rows] == [None, 1, None, None, 2, 3]
    assert rows[0]["reason"] == "Dependency afterok:2"
    assert rows[1]["reason"] == "Waiting for #2" and rows[1]["age"] == "01:10"
    assert rows[-1]["reason"] == "Waiting for GPU + CPU · #1, #2"


def test_a_job_is_credited_with_children_that_left_its_process_group_and_ended(monkeypatch: pytest.MonkeyPatch):
    """Test runners and xcodebuild start workers in groups of their own, and most of them end between two samples."""
    monkeypatch.setattr(metrics, "sample_power", lambda: dict(metrics.NO_POWER))
    burn = "import time\nwhile time.process_time() < .5: pass"
    job = subprocess.Popen(
        [sys.executable, "-c", f"import subprocess, sys\nfor _ in sys.stdin: subprocess.run([sys.executable, '-c', {burn!r}], "
                               "start_new_session=True); print('done', flush=True)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        job.stdin.write("go\n"), job.stdin.flush(), job.stdout.readline()
        before = metrics.sample()
        job.stdin.write("go\n"), job.stdin.flush(), job.stdout.readline()
        after = metrics.sample()
        monkeypatch.setattr(metrics, "_history", [before, after])
        cores = metrics.snapshot([{"id": 1, "pgid": job.pid, "state": "RUNNING"}])["job_cores"][1]
        assert cores * (after["at"] - before["at"]) == pytest.approx(.5, abs=.15)  # the second child only
    finally:
        job.kill(), job.wait(), job.stdin.close(), job.stdout.close()


def test_cpu_use_follows_the_process_tree(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(metrics, "_cpu_seconds", lambda pid: None)  # take the times below

    def read(*rows, before):
        return metrics.parse_ps("\n".join(rows), before)

    daemon = "50 1 50 0:09.00 /usr/bin/matchad"
    old = read(daemon, "781 50 781 0:10.00 /bin/pytest run", "782 781 782 0:40.00 worker", "783 781 781 0:05.00 helper", "784 783 784 0:07.00 server",
               "60 1 60 100:00.00 /Applications/Some App", "61 60 60 0:01.00 child", "70 1 70 1-00:00:01.00 idle", before={})
    # 782 and 783 ended, so their 41 s and 5 s are in 781 now; 784 went to launchd; 785 is new
    now = read(daemon, "781 50 781 0:56.50 /bin/pytest run", "784 1 784 0:08.00 server", "785 781 785 0:02.00 worker",
               "60 1 60 100:01.00 /Applications/Some App", "61 60 60 0:03.00 child", "70 1 70 1-00:00:01.00 idle", before=old)
    assert now[784].groups == (784, 781, 50) and now[70].seconds == 86401
    use = metrics.cpu_use(old, now, 2)
    monkeypatch.setattr(metrics, "_history", [{
        "at": time.time(), "use": use, "ane_clients": [{"name": "server", "groups": now[784].groups}], "cpu": 10, "gpu": 0,
        "power_w": {"ane": None}, "ane_gbs": None, "total_w": 0, "memory_free_pct": 40}])
    jobs = [{"id": 1, "name": "tests", "pgid": 781, "state": "RUNNING"}, {"id": 2, "pgid": 60, "state": "SUSPENDED"},
            {"id": 3, "pgid": 556, "state": "RUNNING"}, {"id": 4, "pgid": 50, "state": "RUNNING"}]  # 4: only the nearest job counts
    data = metrics.snapshot(jobs)
    assert data["job_cores"] == {1: 2.25, 3: 0, 4: 0} and data["top"] == [] and "use" not in data
    assert data["ane_clients"] == [{"name": "server", "job": 1, "job_name": "tests"}]
    assert metrics.snapshot([])["top"] == [
        {"name": "matchad", "cores": 1.75}, {"name": "Some App", "cores": 1.5}, {"name": "server", "cores": .5}]


def test_a_failed_process_reading_keeps_the_last_one_and_the_next_covers_the_gap(monkeypatch: pytest.MonkeyPatch):
    """`ps` can time out on a very busy machine: the jobs' CPU use must not turn into nobody's."""
    texts, clock = iter(["7 1 7 0:01.00 job", "", "7 1 7 0:11.00 job"]), iter([0, 5, 10])
    monkeypatch.setattr(metrics, "_cpu_seconds", lambda pid: None)
    monkeypatch.setattr(metrics, "_processes", None)
    monkeypatch.setattr(metrics, "run", lambda cmd: next(texts))
    monkeypatch.setattr(metrics, "time", SimpleNamespace(monotonic=lambda: next(clock), time=time.time))
    use = [("job", (7,), 1.0)]
    assert [metrics.sample_processes()[0] for _ in range(3)] == [None, None, use]
    row = {"at": time.time() - 5, "use": use, "ane_clients": [], "cpu": 10, "gpu": 0, "power_w": {"ane": None},
           "ane_gbs": None, "total_w": 0, "memory_free_pct": 40}
    monkeypatch.setattr(metrics, "_history", [row, {**row, "at": time.time(), "use": None}])
    job = {"id": 1, "pgid": 7, "state": "RUNNING"}
    assert metrics.snapshot([job])["job_cores"] == {1: 1.0}
    row["at"] -= 60  # too old to stand for now
    assert metrics.snapshot([job])["job_cores"] == {}


def test_a_simulator_counts_for_the_job_that_names_its_device(monkeypatch: pytest.MonkeyPatch):
    """macOS starts it from launchd, so the process tree does not lead to the job."""
    ours, other = "A66AB707-1B09-4102-8429-C13BEA494C31", "8FA39271-EF02-4DA7-AA88-C4633222E6C3"
    boot = "launchd_sim /Users/me/Library/Developer/CoreSimulator/Devices/{}/data/var/run/launchd_bootstrap.plist"
    commands = {7: "/bin/sh test.sh", 8: f"xcodebuild test -destination id={ours}", 20: boot.format(ours), 21: "SpringBoard " + ours,
                30: boot.format(other), 31: "SpringBoard"}

    def reading(seconds, *pids):
        rows = {7: "7 50 7 {} sh", 8: "8 7 8 {} xcodebuild", 20: "20 1 20 {} launchd_sim", 21: "21 20 21 {} /x/SpringBoard",
                30: "30 1 30 {} launchd_sim", 31: "31 30 31 {} /x/SpringBoard"}
        used = {p: seconds + (2 if p == 7 and 8 not in pids else 0) for p in pids}  # 7 has the time of 8 once that ended
        texts = {"comm=": "\n".join(rows[p].format(f"0:{used[p]:05.2f}") for p in pids),
                 "command=": "\n".join(f"{p} {commands[p]}" for p in pids)}
        monkeypatch.setattr(metrics, "run", lambda cmd: next(t for column, t in texts.items() if cmd[-1].endswith(column)))
        use = metrics.sample_processes()[0]
        monkeypatch.setattr(metrics, "_history", [{
            "at": time.time(), "use": use, "ane_clients": [], "cpu": 10, "gpu": 0, "power_w": {"ane": None}, "ane_gbs": None,
            "total_w": 0, "memory_free_pct": 40}])
        data = metrics.snapshot([{"id": 1, "pgid": 7, "state": "RUNNING"}])
        return data["job_cores"], data["top"]

    clock = iter([0, 1, 2, 3])
    monkeypatch.setattr(metrics, "_cpu_seconds", lambda pid: None)
    monkeypatch.setattr(metrics, "_processes", None)
    monkeypatch.setattr(metrics, "time", SimpleNamespace(monotonic=lambda: next(clock), time=time.time))
    reading(1, 7, 8, 20, 21, 30, 31)
    outside = [{"name": "launchd_sim", "cores": 2.0}]  # the other device: no job names it
    assert reading(2, 7, 8, 20, 21, 30, 31) == ({1: 4.0}, outside)
    assert reading(3, 7, 20, 21, 30, 31) == ({1: 3.0}, outside)  # still the job's after the command that named it ended
    assert reading(4, 20, 21, 30, 31)[1] == [{"name": "launchd_sim", "cores": 4.0}]  # the job is over


def test_a_service_counts_for_the_program_that_asked_for_it(monkeypatch: pytest.MonkeyPatch):
    """macOS starts a virtual machine or a browser's page process from launchd, and records whom it works for."""
    asked = {90: 7, 96: 95, 97: 98, 95: 95}
    monkeypatch.setattr(metrics, "_cpu_seconds", lambda pid: None)
    monkeypatch.setattr(metrics, "_responsible", lambda pid: asked.get(pid, -1), raising=False)
    rows = ["7 50 7 0:{0}.00 host", "90 1 90 0:{0}.00 /x/VirtualMachine", "91 90 91 0:{0}.00 helper", "95 1 95 0:{0}.00 /x/Browser",
            "96 1 96 0:{0}.00 /x/WebContent", "97 1 97 0:{0}.00 one", "98 97 98 0:{0}.00 two", "99 1 99 0:{0}.00 alone"]
    old = metrics.parse_ps("\n".join(rows).format("01"), {})
    use = metrics.cpu_use(old, metrics.parse_ps("\n".join(rows).format("02"), old), 1)
    monkeypatch.setattr(metrics, "_history", [{
        "at": time.time(), "use": use, "ane_clients": [], "cpu": 10, "gpu": 0, "power_w": {"ane": None}, "ane_gbs": None,
        "total_w": 0, "memory_free_pct": 40}])
    data = metrics.snapshot([{"id": 1, "pgid": 7, "state": "RUNNING"}])
    assert data["job_cores"] == {1: 3.0}
    assert {a["name"]: a["cores"] for a in data["top"]} == {"Browser": 2.0, "one": 2.0, "alone": 1.0}


def test_day_and_history_pages_hide_command_arguments(dashboard, monkeypatch: pytest.MonkeyPatch):
    request, _ = dashboard
    start = server.dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def acct(method, params, **kwargs):
        assert method == "acct"
        records = [{"id": i, "state": "COMPLETED", "state_reason": None, "agent": "a", "name": "x", "priority": 1,
                    "started_at": start - 200, "ended_at": start - 15 if i == 1 else start + 1, "elapsed_s": 201,
                    "exit_code": 0, "time_limit_s": 700, "lanes": "cpu", "command_json": "private"}
                   for i in range(params.get("before_id", 53) - 1, 0, -1)]
        return {"jobs": records, "now": time.time()}

    monkeypatch.setattr(server.protocol, "rpc", acct)
    day = json.loads(request("/api/today")[1])
    assert day["start"] == start and len(day["jobs"]) == 51 and day["before"] is None
    first = json.loads(request("/api/all")[1])
    second = json.loads(request(f"/api/all/{first['before']}")[1])
    assert len(first["jobs"]) == 50 and [j["id"] for j in second["jobs"]] == [2, 1]
    assert second["before"] is None and "private" not in json.dumps(first)
    assert request("/api/all/-1")[0] == 404

    def previous_daemon(method, params, **kwargs):
        jobs = acct(method, {})["jobs"]
        return {"jobs": jobs[:params["limit"]], "now": time.time()}

    monkeypatch.setattr(server.protocol, "rpc", previous_daemon)
    assert json.loads(request(f"/api/all/{first['before']}")[1]) == second


@pytest.mark.parametrize(("lane", "expected"), [("cpu", "CPU"), ("gpu", "GPU"), ("both", "GPU + CPU")])
def test_exclusive_wait_names_the_busy_resource(lane, expected):
    base = {"lanes": "both", "priority": 3, "agent": "batch", "elapsed_s": 0, "name": "example",
            "time_limit_s": 120, "submitted_at": 20, "state_reason": "Resources", "exit_code": None}
    rows = server._schedule([
        {**base, "id": 12, "state": "COMPLETING", "started_at": 23, "lanes": lane},
        {**base, "id": 13, "state": "PENDING"},
        {**base, "id": 14, "state": "PENDING", "state_reason": "GpuLock:held by another tool"},
    ], 80)
    assert rows[1]["reason"] == f"Waiting for {expected} · #12"
    assert rows[2]["reason"] == "External GPU lock"


def test_a_queued_job_names_only_the_jobs_it_waits_for():
    base = {"priority": 3, "agent": "batch", "elapsed_s": 0, "name": "example", "exit_code": None, "time_limit_s": 60,
            "started_at": 23, "submitted_at": 20, "state_reason": None}
    rows = server._schedule([
        {**base, "id": 1, "state": "RUNNING", "lanes": "gpu"},
        {**base, "id": 2, "state": "RUNNING", "lanes": "share"},
        {**base, "id": 3, "state": "PENDING", "lanes": "share", "state_reason": "Resources"},
        {**base, "id": 4, "state": "PENDING", "lanes": "gpu", "state_reason": "Resources"},
    ], 30)
    assert [r["resource"] for r in rows] == ["gpu", "share", "share", "gpu"]
    assert [r["reason"] for r in rows[2:]] == ["Waiting for #2", "Waiting for #1"]
