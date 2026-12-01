# matcha: Mac Agent Task Coordinator and Hardware Allocator

A job queue for one Mac shared by many coding agents.

macOS shares CPU time between processes well on its own. What it cannot do is protect a timing run
from everything else on the machine, keep two GPU jobs from running at once, or decide which of several
waiting agents goes first. matcha does those three things and nothing more:

- **GPU jobs** run one at a time and hold a lock file that other tools can honour.
- **CPU jobs** (tests, builds) all run at once. They only wait for an exclusive run.
- **Exclusive jobs** get the whole machine: they start when nothing else runs, and nothing starts while they run.

A daemon (`matchad`) keeps the queue in SQLite, starts each job in its own process group, enforces hard time
limits, and orders waiting jobs by the priority level of the agent that submitted them.

It needs macOS and Python 3.9 or newer (`/usr/bin/python3` is enough). It has no dependencies.

## Install

From a checkout, link the commands into a directory on your `PATH`:

```sh
git clone <this repository> ~/src/matcha
for f in ~/src/matcha/bin/*; do ln -sf "$f" ~/.local/bin/; done
```

Or install it as a tool: `uv tool install ~/src/matcha` (gives the same commands).

Name clashes: Homebrew has an unrelated formula `matcha` (an RSS digest tool) that installs a command of the same
name, and Homebrew's `mtools` ships a `minfo`; whichever comes first on `PATH` wins. `malloc` shares its name
with the C library function; there is no shell command of that name, but searching for it finds the wrong thing.

The daemon starts on first use. To keep it running across logins, install the launchd agent from
`integrations/launchd/matchad.plist.in` (instructions inside the file; keep its `ProcessType`, or jobs run at a
lowered priority) and put its label in the config file. From then on only launchd starts the daemon: a command
that finds it down asks launchd and waits up to 15 s. The same file says how to restart it or apply a changed plist.

Configuration is optional: copy `examples/config.example.json` to `~/.config/matcha/config.json` and edit it.
Without it, state lives in `~/.local/state/matcha/` and every agent has the default priority level.

## Quick start

```sh
mrun -c -t 20m -J tests -- pytest -n 8            # CPU job in the foreground; returns pytest's exit code
mrun -G -t 2h -A trainer_main -- python train.py  # GPU job; waits for the GPU if another GPU job runs
mbatch --exclusive -t 30m -J bench bench.sh       # timing run in the background; prints its job id
mqueue                                            # what runs and what waits
matcha logs 42 -f                                 # follow job 42's output
mcancel 42                                        # stop it (SIGTERM, then SIGKILL after 30 s)
```

## What to book

| Work | Flag | Waits for |
|---|---|---|
| Anything that touches the GPU or a local model server: training, eval, inference | `-G` | the running GPU job, an exclusive job |
| Tests, builds, CPU batch work | `-c` (or `-c N`: N is passed to the job as `MATCHA_CPUS_PER_TASK`) | an exclusive job only |
| Core ML or Neural Engine work: exporting, compiling or running a model on the Neural Engine | `-c` | an exclusive job only |
| Timing or benchmark runs that need a quiet machine | `--exclusive` | everything |
| Reading files, git, single-file checks | nothing: run it directly | |

Exactly one of `-G`, `-c`, `--exclusive` is required. Nothing stops an unbooked process from using the GPU, so the
caller has to say what a job is. `-t/--time` is required too and is a hard limit.

Neural Engine work runs beside a GPU job, so it books `-c`; a timing run on the Neural Engine books `--exclusive`.
A model server that uses the Neural Engine for part of its work is still `-G`.

## Commands

| Command | Does |
|---|---|
| `mrun` | run a command in the foreground through the queue; streams output, returns its exit code |
| `mbatch` | submit a background job (script, `-- command`, or `--wrap "cmd"`); prints the job id |
| `malloc` | wait for and hold a booking without a command; release with `mcancel` |
| `mqueue` | running, pending, suspended and cron jobs |
| `mcancel` | cancel jobs by id, `-n` name glob, `-A` account, `-p` partition, or `--all` |
| `macct` | finished jobs (`-j`, `-s`, `-A`, `--since`, `--limit`) |
| `minfo` | daemon, `.gpu-lock`, power, night window |
| `mcontrol show job ID` | one job as `Key=Value` |
| `matcha test` | your own interactive test at priority 0: starts now, pauses conflicting jobs |
| `matcha logs ID [-f]` | print or follow a job's log |
| `matcha levels [set AGENT N]` | list or set agents' priority levels |
| `matcha asked [ID]` | for cooperative jobs: has anyone asked this job to yield? |
| `matcha` | an overview of all commands |

Every command has `--help`. `mqueue` and `macct` show states as short codes: `PD` pending, `R` running, `S` suspended,
`CG` completing, `CD` completed, `F` failed, `CA` cancelled, `TO` timed out, `PR` preempted; cron jobs show `CRON`.

Job flags (`mrun`, `mbatch`, `malloc`): `-c [N]`, `-G`, `--gres=gpu[:1]`, `--exclusive`, `-t/--time`,
`-J/--job-name`, `-A/--account`, `-p/--partition`, `-d/--dependency afterok:ID`, `-b/--begin`, `-D/--chdir`,
`--comment`, `--requeue`, `--soft-time`, `--grace SEC`; on `mbatch` also `-o/--output`, `--wrap`, `--cron`.
A relative `-D` is taken from the directory the command runs in (it must exist), and a relative `-o` from the job's
working directory (`-D` if given).

The `m` commands are one program: a symlink with one of those names runs as that command.

A flag matcha does not take fails with exit code 2 and one line saying what to use instead.

A job runs in the environment of the shell that submitted it (`PATH`, an activated virtualenv, direnv variables,
tokens), so `mrun X` behaves like running `X` directly. That environment may hold secrets, so it is never written
to the database: it is kept in a private file (mode 0600) beside the job's log while the job waits or runs, and
deleted when the job ends. matcha adds `MATCHA_JOB_ID`, `MATCHA_JOB_NAME`, `MATCHA_JOB_ACCOUNT`,
`MATCHA_JOB_PARTITION`, `MATCHA_SUBMIT_DIR`, `MATCHA_TIME_LIMIT` (in seconds) and, with `-c N`,
`MATCHA_CPUS_PER_TASK`.

## More

- [docs/scheduling.md](docs/scheduling.md): job kinds, the conflict rule, priorities and preemption, partitions,
  backfill, and what happens on timeout, cancel and daemon restart.
- [docs/design.md](docs/design.md): why CPU work is not serialised, what a job inherits (environment, priority), and
  what was deliberately left out.
- [docs/agents.md](docs/agents.md): the short rules to paste into an agent's instruction file.
- `integrations/antigravity/`: a hook that sends heavy commands of the Antigravity agent through matcha.

Run the tests with `uv run --with pytest pytest`. They start their own daemon in a temporary directory.

## License

MIT: see [LICENSE](LICENSE).
