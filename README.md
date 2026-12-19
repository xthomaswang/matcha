# matcha

A local job queue for coding agents sharing one Mac. Run tests in parallel, give one
job at a time the GPU, and keep the queue quiet for a benchmark.

**Submit work as soon as it’s ready.** Each agent submits once. matcha picks the next
eligible jobs by priority, then submission order. An agent can wait for output or
take a job ID and move on. There’s no need to poll a lock or check the queue first.

## Try it

You need macOS and Python 3.9 or newer. The checkout uses `/usr/bin/python3` and
the Python standard library. The first command that needs the scheduler starts it.

```sh
git clone https://github.com/xthomaswang/matcha.git
cd matcha
export PATH="$PWD/bin:$PATH"

mrun -A demo -c -t 30s -J hello -- /usr/bin/printf 'Hello from matcha\n'
macct -A demo --limit 1
```

This adds the commands to your current shell. For a persistent install, run
`uv tool install .` from the checkout. If you already have a command named
`matcha` or `minfo`, check which one your shell finds with `type -a matcha minfo`.

## Choose a resource

| Flag | Use it for | What can run alongside it |
| --- | --- | --- |
| `-c` | Tests, builds, CPU or Neural Engine work | Other CPU jobs and one GPU job |
| `-G` | GPU work or requests to a local model server | CPU jobs |
| `--exclusive` | Measurements that need a quiet machine | No other matcha job |

An exclusive job holds both resources for the whole run, even when CPU usage
is low. Use `-G` for ordinary inference so tests can still run. With `-c N`, the
command gets `MATCHA_CPUS_PER_TASK=N` to size its worker pool. It can still use
more cores.

```sh
mrun -A builder -c 4 -t 3m -J tests -- make -j4 test
mbatch -A trainer -G -t 20m -J train -- python train.py
mrun -A profiler --exclusive -t 2m -J timing -- ./benchmark.sh
```

- **Foreground** — `mrun` streams output and returns the command’s exit code.
- **Background** — `mbatch` prints a job ID. Follow it with `matcha logs ID -f`.
- **Priority** — Give each agent a name with `-A`. Agent priorities run from
  P1 (highest) to P5, with P3 as the default. P0 is reserved for the owner’s terminal.
- **Time limit** — Set `-t` from recent runtimes plus a little headroom. Queue
  time doesn’t count toward the limit. Jobs release resources when they finish. A short job can run
  ahead of a reservation if its limit fits the gap.

See [rules to paste into an agent’s instructions](docs/agents.md) and
[how scheduling works](docs/scheduling.md), including preemption and the
`MachineBusy` wait when higher-priority work is keeping the CPUs busy.

## See what’s running

Start `matcha web` and open [the local dashboard](http://127.0.0.1:8765/).
Check queue order, inspect past runs, cancel a job, or change an agent’s priority
for future submissions. Press Ctrl-C to stop the dashboard. The scheduler keeps running.

For the optional **menu bar app**, leave the web server running and use a second
terminal in the checkout with Xcode installed.

```sh
./macos/build.sh
./macos/build/MatchaMenu
```

<img src="docs/menu.png" width="432" alt="The menu bar shows a GPU job running, an available CPU and an exclusive benchmark waiting for the GPU.">

*Simulated jobs. The purple benchmark spans both rows because it needs both resources.*

The read-only menu shows running jobs on the left and queue positions on the
right. Hover over the day’s timeline or a colored segment of the CPU bar to
identify a job. The lighter segment shows other CPU activity. Gray is idle.

<details>
<summary>Hardware readings and connection options</summary>

Both views share samples taken every five seconds. Per-job CPU estimates sum
`ps` readings for the job’s process group. One core means one fully busy core.
Detached processes and separate servers are outside that group. Short jobs can
finish between samples. Segment widths scale down if estimates exceed host usage.

Available GPU, Neural Engine, memory and power readings depend on the Mac and
macOS version. The Neural Engine graph uses memory traffic when watts are unavailable.
The last ten minutes stay in memory. With `matcha web --usage-log DIR`, daily
JSONL files of counters stay on disk until you delete them.

For another port, use `matcha web --port 8766` and
`MATCHA_WEB_PORT=8766 ./macos/build/MatchaMenu`. Pass `--print` to the app
to check its connection without adding a menu bar item.

</details>

## Commands

| What you need | Command |
| --- | --- |
| See running and queued jobs | `mqueue` |
| Check a job after a disconnect | `mcontrol show job ID` |
| See finished jobs | `macct --since 24h` |
| Follow output | `matcha logs ID -f` |
| Cancel your job | `mcancel ID` |
| Inspect the daemon and GPU lock | `minfo` |
| View or change agent priorities | `matcha levels` or `matcha levels set AGENT N` |
| List all commands | `matcha` |

Run any command with `--help` for its flags. If a connection drops, check the
original job before resubmitting. It may still be running.

## Local setup and privacy

matcha coordinates cooperating processes under **one trusted macOS account**.
Programs started outside the queue can still use the hardware. Keep the
dashboard on localhost. Anyone with access to it can control queued jobs.

The scheduler (`matchad`) keeps its SQLite database and logs under
`~/.local/state/matcha/`. Jobs inherit the submitting shell’s environment.
matcha stores that environment in an owner-only file (mode `0600`) until the job
ends. Recurring schedules retain a copy until cancelled. Keep secrets out of
command arguments, job names and output, which can appear in history or logs.

- Set paths and priorities in `~/.config/matcha/config.json` using the
  [example settings](examples/config.example.json). Omit `launchd_label` for automatic startup on demand.
- To start at login, follow the [launchd template](integrations/launchd/matchad.plist.in)
  and set the matching label. Keep its `ProcessType` so jobs run at normal priority.
- Read the [design notes](docs/design.md) or run the tests with
  `uv run --with pytest pytest`. Tests use a separate queue in a temporary directory.

## License

[MIT](LICENSE)
