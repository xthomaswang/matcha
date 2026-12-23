"""The web API uses the same daemon methods as the CLI. No local queue or hardware required."""
from __future__ import annotations

import json
import sys
import threading
import time
from http.client import HTTPConnection
from pathlib import Path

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
        return {"cpu": 10, "top": [{"name": "omit"}], "ane_clients": [{"name": "omit"}]}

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


def test_cpu_totals_use_all_processes_and_hide_unrelated_groups(monkeypatch: pytest.MonkeyPatch):
    top, groups = metrics.parse_ps("781 120.5 /bin/worker\n722 80 /bin/test runner\n781 4.5 child\n998 3 other")
    assert groups == {781: 1.25, 722: 0.8, 998: 0.03}
    assert len(top) == 2
    sample = {"at": time.time(), "groups": groups, "ane_clients": [], "cpu": 10, "gpu": 0,
              "power_w": {"ane": None}, "ane_gbs": None, "total_w": 0, "memory_free_pct": 40}
    monkeypatch.setattr(metrics, "_history", [sample])
    jobs = [{"id": 1, "pgid": 781, "state": "RUNNING"}, {"id": 2, "pgid": 722, "state": "RUNNING"},
            {"id": 3, "pgid": 998, "state": "SUSPENDED"}, {"id": 4, "pgid": 556, "state": "RUNNING"}]
    data = metrics.snapshot(jobs)
    assert data["job_cores"] == {1: 1.25, 2: 0.8} and "groups" not in data
    assert metrics.snapshot(jobs) == data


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
