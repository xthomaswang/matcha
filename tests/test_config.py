"""The config file: defaults without it, its values, environment variables over it, typos rejected, and a launchd
label that leaves starting the daemon to launchd."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from matcha_sched import config, db, protocol  # noqa: E402


def test_defaults_file_and_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("MATCHA_DB", "MATCHA_SOCK", "MATCHA_LOG_DIR", "GPU_LOCK", "MATCHA_NIGHT_START", "MATCHA_NIGHT_END"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("MATCHA_CONFIG", str(tmp_path / "absent.json"))
    state = Path.home() / ".local" / "state" / "matcha"
    assert config.path("db") == state / "matcha.db" and config.path("socket") == state / "matcha.sock"
    assert config.builtin_agents() == {}
    monkeypatch.setenv("MATCHA_DB", str(tmp_path / "t.db"))
    assert db.default_level("anyone_main") == config.DEFAULT_LEVEL  # no file: everyone is the default level

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({
        "socket": "~/s.sock", "gpu_lock": str(tmp_path / "lock"), "night_window": {"start": "01:00", "end": "07:00"},
        "agents": {"Release_Main": {"level": 1, "match": ["release"]}},
    }))
    monkeypatch.setenv("MATCHA_CONFIG", str(cfg))
    assert config.path("socket") == Path.home() / "s.sock" and config.path("gpu_lock") == tmp_path / "lock"
    assert config.night_bounds() == ((1, 0), (7, 0))
    assert db.default_level("release-bot") == 1
    monkeypatch.setenv("GPU_LOCK", "/elsewhere/lock")  # the environment wins over the file
    monkeypatch.setenv("MATCHA_NIGHT_END", "06:30")
    assert config.path("gpu_lock") == Path("/elsewhere/lock") and config.night_bounds() == ((1, 0), (6, 30))

    bad = tmp_path / "bad.json"
    for data, says in (({"sock": "/x"}, "unknown setting"), (["db"], "must hold a JSON object")):
        bad.write_text(json.dumps(data))
        monkeypatch.setenv("MATCHA_CONFIG", str(bad))
        config._loaded.clear()
        with pytest.raises(config.ConfigError, match=says):
            config.settings()


def test_with_a_launchd_label_only_launchd_starts_the_daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    label = "test.matchad"
    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / f"{label}.plist").write_text("")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MATCHA_SOCK", raising=False)  # set, it would mean a test or sandbox daemon
    monkeypatch.delenv("MATCHA_AUTOSTART", raising=False)
    kickstart = ["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{label}"]
    kicks: list[list[str]] = []
    up_on = [0]  # the kickstart after which the daemon answers (0: none)

    with tempfile.TemporaryDirectory(prefix="matchal-", dir="/tmp") as sdir, socket.socket(socket.AF_UNIX) as daemon:
        sock = Path(sdir) / "matcha.sock"  # short: macOS limits unix socket paths to about 104 characters
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"launchd_label": label, "socket": str(sock)}))
        monkeypatch.setenv("MATCHA_CONFIG", str(cfg))

        def launchctl(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[bytes]:
            kicks.append(argv)
            if len(kicks) == up_on[0]:
                daemon.bind(str(sock))
                daemon.listen()
            return subprocess.CompletedProcess(argv, 0 if len(kicks) == up_on[0] else 113)  # 113: service not loaded

        monkeypatch.setattr(subprocess, "run", launchctl)
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("a command started a daemon itself"))

        with pytest.raises(protocol.DaemonError, match=rf"\({label}\).*`launchctl print gui/{os.getuid()}/{label}`"):
            protocol.ensure_daemon(timeout=0.5)
        assert len(kicks) > 1 and all(k == kickstart for k in kicks)  # asked again while it failed

        kicks.clear()
        up_on[0] = 2  # unloaded for a moment (a reload), then launchd starts it
        protocol.ensure_daemon(timeout=5)
        assert kicks == [kickstart, kickstart]


def test_the_autostart_hint_names_launchd_when_launchd_starts_the_daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"launchd_label": "test.matchad", "socket": str(tmp_path / "s")}))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MATCHA_CONFIG", str(cfg))
    monkeypatch.setenv("MATCHA_AUTOSTART", "0")
    monkeypatch.delenv("MATCHA_SOCK", raising=False)
    with pytest.raises(protocol.DaemonError, match="start it with `matchad`"):  # no plist installed
        protocol.ensure_daemon()
    (tmp_path / "Library" / "LaunchAgents" / "test.matchad.plist").write_text("")
    with pytest.raises(protocol.DaemonError, match=rf"start it with `launchctl kickstart gui/{os.getuid()}/test.matchad`"):
        protocol.ensure_daemon()


def test_cancel_socket_outlasts_daemon_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def connect(timeout):
        seen.append(timeout)
        raise ConnectionRefusedError

    monkeypatch.setattr(protocol, "_connect", connect)
    for wait in (False, True):
        with pytest.raises(ConnectionRefusedError):
            protocol.rpc("cancel", {"ids": [42], "wait": wait}, autostart=False)
    assert seen[0] == 15 and seen[1] > protocol.CANCEL_WAIT


def test_share_goes_with_the_gpu_flag() -> None:
    assert config.parse_lanes(True, False, None, share=True) == "share"
    assert config.parse_lanes(False, False, "gpu:1", share=True) == "share"
    for gpu, cpu, exclusive in ((False, True, False), (False, False, False), (True, False, True)):
        with pytest.raises(ValueError, match="--share"):
            config.parse_lanes(gpu, cpu, None, exclusive, share=True)
