# Using matcha

## Setup

The checkout uses `/usr/bin/python3` (3.9 or newer) and the Python standard library.
Follow the [quick start](../README.md#quick-start) to try it in one shell.
For a persistent install, run `uv tool install .` from the checkout. If another
program provides `matcha` or `minfo`, use `type -a matcha minfo` to check which one runs.

The first command starts the scheduler on demand. Defaults work without a config file.
To change paths or priorities, use the [example settings](../examples/config.example.json)
in `~/.config/matcha/config.json`. Omit `launchd_label` for on-demand startup.
To start at login, follow the [launchd template](../integrations/launchd/matchad.plist.in)
and set the matching label. Keep its `ProcessType` so jobs run at normal priority.

## Submit a job

```sh
mrun -A builder -c 4 -t 3m -J tests -- make -j4 test
mbatch -A trainer -G -t 20m -J train -- python train.py
mrun -A profiler --exclusive -t 2m -J timing -- ./benchmark.sh
```

An exclusive job holds both resources for the whole run, even when CPU usage
is low. Use `-G` for ordinary inference so tests can still run. With `-c N`, the
command gets `MATCHA_CPUS_PER_TASK=N` to size its worker pool. It can still use
more cores.

Give each agent a name with `-A`. Agent priorities run from P1 (highest) to P5,
with P3 as the default. P0 is reserved for the owner’s terminal.
Set `-t` from recent runtimes plus a little headroom. Jobs release resources when
they finish. A short job can run ahead of a reservation if its limit fits the gap.
See [scheduling](scheduling.md) for priority, preemption and wait reasons.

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

Run any command with `--help` for its flags. If a connection drops, check the
original job before resubmitting. It may still be running.

## Menu bar

Run `matcha web` and open [the dashboard](http://127.0.0.1:8765/).
The schedule is a timeline with a row per agent. Click a row to list its jobs, with
their place in the queue, CPU use and a cancel button. You can also inspect past runs
or change an agent’s priority for future submissions. Press Ctrl-C to stop the
dashboard. The scheduler keeps running.

For the optional menu bar app, leave the web server running and use a second
terminal in the checkout with Xcode installed.

```sh
./macos/build.sh
./macos/build/MatchaMenu
```

The read-only menu draws the same timeline as the dashboard. Running jobs are blue
on the GPU, green on the CPU and purple on both, solid up to now and lighter up to
their time limit. Gray blocks are queued jobs, placed as if every job ahead uses its
whole limit, so most start earlier. A job submitted later with a higher priority can
still delay them. Jobs on hold are listed below.

Hover over a block or a colored segment of the CPU bar to identify a job. In the CPU
bar, the lighter segment shows other CPU activity and gray is idle. When the machine
is too busy to take a new reading, the menu keeps the last one and shows its time.

For another port, use `matcha web --port 8766` and
`MATCHA_WEB_PORT=8766 ./macos/build/MatchaMenu`. Pass `--print` to the app
to check its connection without adding a menu bar item.

## Hardware readings

Both views share samples taken every five seconds. A job’s CPU use is
the CPU time of its processes and everything they started, including children in
process groups of their own and children that ended between samples. One core means
one fully busy core. A service that macOS records as started for one of these processes,
such as a virtual machine, counts too. An iOS simulator counts for the job with a command
that names its device ID, and shows outside the jobs when no job does.
Short jobs can finish between samples. Segment widths scale down if estimates exceed
host usage.

Available GPU, Neural Engine, memory and power readings depend on the Mac and
macOS version. The Neural Engine graph uses memory traffic when watts are unavailable.
The last ten minutes stay in memory. With `matcha web --usage-log DIR`, daily
JSONL files of counters stay on disk until you delete them.

## Local data and privacy

matcha coordinates cooperating processes under **one trusted macOS account**.
Programs started outside the queue can still use the hardware. Keep the
dashboard on localhost. Anyone with access to it can control queued jobs.

The scheduler (`matchad`) keeps its SQLite database and logs under
`~/.local/state/matcha/`. Jobs inherit the submitting shell’s environment.
matcha stores that environment in an owner-only file (mode `0600`) until the job
ends. Recurring schedules retain a copy until cancelled. Keep secrets out of
command arguments, job names and output, which can appear in history or logs.

## Development

Run `uv run --with pytest pytest` from the checkout. Tests use a separate queue
in a temporary directory. The [design notes](design.md) explain the scheduling choices.
