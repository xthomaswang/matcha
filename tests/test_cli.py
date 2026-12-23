"""The command line: Slurm spellings, the one-line answers for spellings matcha does not take, `mcontrol show job`."""
from __future__ import annotations

import argparse
import io
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from matcha_sched import cli, config  # noqa: E402

GONE = "is gone: use -G for anything that touches the GPU"


@pytest.mark.parametrize(
    "argv, lanes, cpus, command",
    [
        (["mrun", "-c", "-t", "20m", "--", "cmd"], "cpu", None, ["--", "cmd"]),
        (["mrun", "-c", "4", "-t", "20m", "--", "cmd"], "cpu", 4, ["--", "cmd"]),
        (["mrun", "-t", "1m", "-c", "python", "-u", "x.py"], "cpu", None, ["python", "-u", "x.py"]),
        (["mrun", "--cpus-per-task=3", "-t", "1m", "x"], "cpu", 3, ["x"]),
        (["mrun", "-G", "-t", "1m", "x"], "gpu", None, ["x"]),
        (["mrun", "-G", "1", "-t", "1m", "x"], "gpu", None, ["x"]),
        (["mrun", "--gpus=1", "-t", "1m", "x"], "gpu", None, ["x"]),
        (["mrun", "--gres=gpu:1", "-t", "1m", "x"], "gpu", None, ["x"]),
        (["mrun", "-G", "--exclusive", "-t", "1m", "x"], config.EXCLUSIVE, None, ["x"]),
        (["mrun", "-c", "--exclusive", "-t", "1m", "x"], config.EXCLUSIVE, None, ["x"]),
    ],
)
def test_resource_spellings(argv: list[str], lanes: str, cpus: int | None, command: list[str]) -> None:
    args = cli.parse_args(argv[0], argv[1:])
    assert cli._resolve_lanes(args) == lanes and args.cpus_per_task == cpus and args.command == command


@pytest.mark.parametrize(
    "argv, says",
    [
        (["mrun", "-gc", "-t", "1m", "x"], GONE),
        (["mrun", "-cg", "-t", "1m", "x"], GONE),
        (["mrun", "-g", "-c", "-t", "1m", "x"], GONE),
        (["mrun", "-G", "-c", "-t", "1m", "x"], GONE),
        (["mrun", "--gres", "both", "-t", "1m", "x"], GONE),
        (["mrun", "-g", "-t", "1m", "x"], "-g is now -G"),
        (["mrun", "--gpu", "-t", "1m", "x"], "--gpu is now -G"),
        (["mrun", "--cpu", "-t", "1m", "x"], "--cpu is now -c"),
        (["mrun", "--gres", "cpu", "-t", "1m", "x"], "--gres cpu is now -c"),
        (["mrun", "-c", "--as", "me", "-t", "1m", "x"], "--as is now -A/--account"),
        (["mqueue", "-u", "me"], "not users: use -A"),
        (["mrun", "-c", "--name", "n", "-t", "1m", "x"], "--name is now -J/--job-name"),
        (["mrun", "-c", "--cwd", "/tmp", "-t", "1m", "x"], "--cwd is now -D/--chdir"),
        (["mbatch", "-c", "--reason", "r", "-t", "1m", "x"], "--reason is now --comment"),
        (["mcancel", "-J", "n"], "-n/--name"),
        (["macct", "-n", "5"], "--limit N"),
        (["mrun", "-c", "--mem", "4G", "-t", "1m", "x"], "memory is not booked"),
        (["mrun", "-c", "-n", "4", "-t", "1m", "x"], "one task per job"),
        (["mrun", "-c", "-N", "1", "-t", "1m", "x"], "one machine"),
        (["mbatch", "-c", "--array", "1-3", "-t", "1m", "x"], "no job arrays"),
        (["mrun", "-G", "2", "-t", "1m", "x"], "one GPU"),
        (["mrun", "-c", "--export=ALL", "-t", "1m", "x"], "always gets the submitter's environment"),
        (["mbatch", "-c", "--export", "VAR=1", "-t", "1m", "x"], "always gets the submitter's environment"),
        (["matcha", "test", "-gc"], GONE),
        (["matcha", "mqueue"], "mqueue is a command of its own: run `mqueue ...`"),
        (["matcha", "queue"], "mqueue is a command of its own: run `mqueue ...`"),
    ],
)
def test_spellings_matcha_does_not_take_get_one_line(
    argv: list[str], says: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MATCHA_AUTOSTART", "0")  # an accepted spelling would fail to reach this (absent) daemon
    monkeypatch.setenv("MATCHA_CONFIG", str(tmp_path / "no-config.json"))
    monkeypatch.setenv("MATCHA_SOCK", str(tmp_path / "none.sock"))
    try:
        rc = cli.main(argv[1:], prog=argv[0])
    except SystemExit as exc:
        rc = exc.code
    err = capsys.readouterr().err
    assert rc == 2 and says in err and len(err.strip().splitlines()) == 1, err


def test_wrap_runs_through_the_shell() -> None:
    args = cli.parse_args("mbatch", ["-A", "builder", "-c", "-t", "1m", "--wrap", "echo hi | wc -c"])
    assert args.wrap == "echo hi | wc -c" and args.command == []
    cmd = ["/bin/sh", "-c", args.wrap]
    assert cli._build_submit_params(args, cmd=cmd)["command"] == ["/bin/sh", "-c", "echo hi | wc -c"]


def test_relative_chdir_and_output_resolve_as_in_slurm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", "/home/me")
    here = os.getcwd()

    def paths(*flags: str) -> tuple[str, str | None]:
        p = cli._build_submit_params(cli.parse_args("mbatch", ["-A", "builder", "-c", "-t", "1m", *flags, "x"]))
        assert p["env"]["MATCHA_SUBMIT_DIR"] == here
        return p["cwd"], p["output"]

    assert paths() == (here, None)
    assert paths("-o", "out.log") == (here, f"{here}/out.log")
    assert paths("-D", "sub", "-o", "runs/x.log") == (f"{here}/sub", f"{here}/sub/runs/x.log")  # -o is from -D
    assert paths("-D", "/abs", "-o", "~/x.log") == ("/abs", "/home/me/x.log")
    assert paths("-D", "~/w", "-o", "../o.log") == ("/home/me/w", "/home/me/o.log")


def test_a_missing_chdir_is_refused_at_submission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MATCHA_AUTOSTART", "0")  # an accepted submission would fail to reach this (absent) daemon
    monkeypatch.setenv("MATCHA_CONFIG", str(tmp_path / "no-config.json"))
    monkeypatch.setenv("MATCHA_SOCK", str(tmp_path / "none.sock"))
    for prog in ("mrun", "mbatch"):
        assert cli.main(["-A", "builder", "-c", "-t", "1m", "-D", "does-not-exist", "--", "true"], prog=prog) == 2
        err = capsys.readouterr().err
        assert err == f"{prog}: -D/--chdir '{os.getcwd()}/does-not-exist' is not an existing directory\n"


def test_mcontrol_show_job_is_key_value() -> None:
    args = cli.parse_args("mcontrol", ["show", "job", "7"])
    assert args.fn is cli.cmd_scontrol and args.id == 7
    job = {
        "id": 7, "name": "eval", "agent": "someone", "priority": 3, "partition": "default", "lanes": "both",
        "state": "COMPLETED", "state_reason": None, "exit_code": 0, "elapsed_s": 65.0, "time_limit_s": 1200,
        "soft_time": False, "requeue": False, "submitted_at": 1.7e9, "begin_at": None, "started_at": 1.7e9,
        "ended_at": 1.7e9 + 65, "dependency": None, "reason": "nightly eval", "command": ["python", "eval.py", "--n", "a b"],
        "cwd": "/work", "log_path": "/logs/job-7.log",
    }
    out = cli._show_job(job, 1.7e9 + 100)
    pairs = dict(tok.split("=", 1) for line in out.splitlines() for tok in line.split() if "=" in tok and not line.lstrip().startswith("Command="))
    assert pairs["JobId"] == "7" and pairs["JobState"] == "COMPLETED" and pairs["Resource"] == "excl"
    assert pairs["Account"] == "someone" and pairs["ExitCode"] == "0" and pairs["TimeLimit"] == "20:00"
    assert pairs["WorkDir"] == "/work" and pairs["StdOut"] == "/logs/job-7.log"
    assert "   Command=python eval.py --n 'a b'" in out.splitlines()


class _Term(io.StringIO):
    def __init__(self, tty: bool) -> None:
        super().__init__()
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


def test_only_the_owners_own_terminal_is_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "settings", lambda: {})
    monkeypatch.delenv("GPU_HOLDER", raising=False)
    for k in [k for k in os.environ if k.startswith(cli.AGENT_ENV)]:
        monkeypatch.delenv(k)
    monkeypatch.setattr(sys, "stdin", _Term(True))
    monkeypatch.setattr(sys, "stderr", _Term(True))
    monkeypatch.setattr(cli, "_ancestors", lambda: ["-zsh", "login", "terminal"])
    assert cli.not_owner_terminal() is None
    assert cli._agent_of(argparse.Namespace(account=None)) == config.USER

    monkeypatch.setattr(cli, "_ancestors", lambda: ["zsh", "claude", "-zsh", "terminal"])
    assert cli.not_owner_terminal() == "runs under claude"
    monkeypatch.setattr(cli, "_ancestors", lambda: ["-zsh", "terminal"])
    monkeypatch.setenv("CODEX_SANDBOX", "seatbelt")
    assert "CODEX_SANDBOX" in (cli.not_owner_terminal() or "")
    monkeypatch.delenv("CODEX_SANDBOX")
    monkeypatch.setattr(sys, "stdin", _Term(False))
    assert cli.not_owner_terminal() == "has no terminal"

    for account in (None, "user", "USER"):
        with pytest.raises(SystemExit):
            cli._agent_of(argparse.Namespace(account=account))
    assert "-A AGENT" in sys.stderr.getvalue()
    assert cli._agent_of(argparse.Namespace(account="worker_main")) == "worker_main"
    monkeypatch.setenv("GPU_HOLDER", "worker_main")
    assert cli._agent_of(argparse.Namespace(account=None)) == "worker_main"


@pytest.mark.parametrize("prog", ["mrun", "mbatch", "malloc"])
def test_exclusive_reminder_does_not_change_the_booking(prog: str, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["-A", "research", "-t", "2h"]
    for flag in ("-G", "-c", "--exclusive"):
        params = cli._build_submit_params(cli.parse_args(prog, [*args, flag]))
        assert params["time_limit_s"] == 7200
        output = capsys.readouterr()
        assert not output.out
        if flag == "--exclusive":
            assert params["exclusive"] and output.err.count("--exclusive") == 1
            assert "CPU" in output.err and "GPU" in output.err and "-G" in output.err
        else:
            assert not output.err
