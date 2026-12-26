# Guide

English · [简体中文](guide.zh-CN.md)

How to install matcha, submit jobs and watch them. For the exact rules see [scheduling](scheduling.md); agents have
[their own page](agents.md).

## Setup

matcha needs macOS and Python 3.9 or newer, and no other packages. The commands in `bin` use `/usr/bin/python3`.

1. **Try it** in one shell with the [quick start](../README.md#quick-start).
2. **Install it** with `uv tool install .` from the checkout. If another program provides `matcha` or `minfo`,
   `type -a matcha minfo` shows which one runs.
3. **Start it at login** if you like, with the [launchd template](../integrations/launchd/matchad.plist.in). Keep its
   `ProcessType`, so jobs run at normal priority. Without launchd, the first command starts the scheduler.

## Settings

The defaults work without a config file. To change them, put the settings you need in `~/.config/matcha/config.json`;
the [example](../examples/config.example.json) shows the format.

| Setting | What it does |
| --- | --- |
| `agents` | Priority level of each agent and the names it matches ([priorities](scheduling.md#priorities)) |
| `night_window` | When the night partition runs, 00:00 to 11:00 unless set ([night window](scheduling.md#the-night-window)) |
| `gpu_lock` | The lock file that other GPU tools on the Mac can read ([GPU lock](scheduling.md#the-gpu-lock)) |
| `db`, `socket`, `log_dir` | Where the database, the socket and the logs are |
| `launchd_label` | The label of your launchd service. Leave it out if the scheduler starts on demand |
| `model_server_port` | Port of a local model server that `minfo` should report on |
| `antigravity_guard` | Extra patterns for the [Antigravity hook](../integrations/antigravity/matcha_guard.py), which refuses heavy commands outside the queue |

## Submit a job

```sh
mrun -A builder -c 4 -t 3m -J tests -- make -j4 test
mbatch -A trainer -G -t 20m -J train -- python train.py
mrun -A profiler --exclusive -t 2m -J timing -- ./benchmark.sh
```

- **What it books.** `-c` for CPU work, `-G` for the GPU, `-G --share` for a small GPU job, `--exclusive` for timing.
  An exclusive job keeps every other job waiting, even when it uses little CPU, so use `-G` for ordinary inference.
- **Its name.** `-A` names the agent and so sets the priority, from p1 (highest) to p5, with p3 as the default. p0 is
  reserved for the owner's terminal.
- **Its limit.** Set `-t` from recent runtimes plus a little headroom. A job releases its booking when it finishes, and a
  short limit lets it run in a gap ahead of a reservation.
- **Its workers.** With `-c N` the command gets `MATCHA_CPUS_PER_TASK=N` to size its worker pool. It can still use more
  cores.

## Commands

| What you need | Command |
| --- | --- |
| See running and queued jobs | `mqueue` |
| Check a job after a disconnect | `mcontrol show job ID` |
| See finished jobs | `macct --since 24h` |
| Follow background output | `matcha logs ID -f` |
| Cancel your job | `mcancel ID` |
| Inspect the daemon and GPU lock | `minfo` |
| View or change agent priorities | `matcha levels` or `matcha levels set AGENT N` |
| List all commands | `matcha` |

Run any command with `--help` for its flags. If a connection drops, check the original job before resubmitting. It may
still be running.

## Dashboard and menu bar

Run `matcha web` and open [the dashboard](http://127.0.0.1:8765/). The schedule is a timeline with a row per agent.
Click a row to list its jobs, with their place in the queue, CPU use and a cancel button. You can also inspect past runs
or change an agent's priority for future submissions. Press Ctrl-C to stop the dashboard. The scheduler keeps running.

The menu bar app is optional and read-only. Leave the web server running and, with Xcode installed, use a second terminal
in the checkout:

```sh
./macos/build.sh
./macos/build/MatchaMenu
```

Both draw the same timeline:

- Running jobs are blue on the GPU, green on the CPU and purple on both, solid up to now and lighter up to their time
  limit.
- Gray blocks are queued jobs, placed as if every job ahead uses its whole limit, so most start earlier. A job submitted
  later with a higher priority can still delay them. Jobs on hold are listed below.
- Hover over a block or a colored segment of the CPU bar to identify a job. In the CPU bar, the lighter segment shows
  other CPU activity and gray is idle.

When the machine is too busy to take a new reading, the menu keeps the last one and shows its time. For another port, use
`matcha web --port 8766` and `MATCHA_WEB_PORT=8766 ./macos/build/MatchaMenu`. Pass `--print` to the app to check its
connection without adding a menu bar item.

## Hardware readings

The dashboard and the menu share samples taken every five seconds.

- **What counts as a job's CPU use.** The CPU time of its processes and everything they started, including children in
  process groups of their own and children that ended between samples. A service that macOS records as started for one of
  these processes, such as a virtual machine, counts too. An iOS simulator counts for the job with a command that names
  its device ID, and shows outside the jobs when no job does. One core means one fully busy core.
- **Limits.** Short jobs can finish between samples. Segment widths scale down if estimates exceed host usage. Available
  GPU, Neural Engine, memory and power readings depend on the Mac and macOS version. The Neural Engine graph uses memory
  traffic when watts are unavailable.
- **How long they are kept.** The last ten minutes stay in memory. With `matcha web --usage-log DIR`, daily JSONL files of
  counters stay on disk until you delete them.

## Local data and privacy

matcha coordinates cooperating processes under **one trusted macOS account**. Programs started outside the queue can
still use the hardware. Keep the dashboard on localhost: anyone with access to it can control queued jobs.

The scheduler (`matchad`) keeps its SQLite database and logs under `~/.local/state/matcha/`. A job inherits the
submitting shell's environment, which matcha stores in an owner-only file (mode `0600`) until the job ends. Recurring
schedules retain a copy until cancelled. Keep secrets out of command arguments, job names and output, which can appear in
history or logs.

## Development

Run `uv run --with pytest pytest` from the checkout. Tests use a separate queue in a temporary directory. The
[design notes](design.md) explain the scheduling choices.
