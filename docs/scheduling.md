# Scheduling

English · [简体中文](scheduling.zh-CN.md)

The exact rules: which jobs run together, who goes first, and what happens to a job from start to end. If you only want to
know why a job is not starting, go to [Why a job is waiting](#why-a-job-is-waiting).

## Job kinds and the conflict rule

Every job books exactly one of four kinds:

| Kind | Flag | Meant for |
|---|---|---|
| GPU | `-G` | anything that uses the GPU or a local model server |
| shared GPU | `-G --share` | small GPU jobs: short, little memory, not timed |
| CPU | `-c [N]` | tests, builds, CPU batch work, Neural Engine (Core ML) work |
| exclusive | `--exclusive` | timing runs that need a quiet machine |

There is one rule: **two jobs conflict if either is exclusive or both are GPU jobs.** Everything else runs side by side.
So any number of CPU jobs run together and next to one GPU job; a second GPU job waits; an exclusive job waits for
everything and blocks everything. The same rule decides starting, backfill, preemption and `matcha asked`.

The CLI prints a reminder on stderr for each `--exclusive` submission. The time limit and priority stay as requested. For
ordinary GPU evaluations, use `-G` so CPU work can continue.

### Small GPU jobs

A shared GPU job is the exception among GPU jobs: it runs beside one ordinary GPU job, but not beside another shared one
or beside the owner's (p0) GPU job.

Only the job itself knows that it is small, so nothing is shared unless `--share` is given; matcha checks no size. While
macOS reports memory pressure, a shared job does not start beside another GPU job and waits for the GPU like any other. A
GPU job cannot refuse company: book `--exclusive` when you measure its speed.

### When the CPUs are full

One exception keeps an important job's CPUs free: a CPU job waits while a job of a higher level runs and the CPUs are
full. Full means the 1-minute load average, plus one for each job started in the last minute (the load average has not
caught up with them yet), is above the number of cores. Jobs of the same level never hold each other back, and GPU and
exclusive jobs are not affected.

`-c N` is advisory: matcha does not count or reserve cores. N reaches the job as `MATCHA_CPUS_PER_TASK` so the job can
size its own worker pool.

### The GPU lock

A GPU or exclusive job holds the GPU lock file while it runs (`gpu_lock` in the config). The file names the holder and the
job id, and other tools on the machine can read it. If a process outside matcha holds the lock, GPU jobs wait until it is
released. A shared job waits for such a process too, but never takes the lock: it leaves it to the ordinary GPU job, so
the lock is free while only a shared job runs.

## Priorities

Pending jobs are considered in priority order, then in submission order. A job's priority is the level of its account
(`-A`, else `$GPU_HOLDER`):

| Level | Who | When a running job of a lower level is in the way |
|---|---|---|
| p0 | the owner, `user` | pauses it and starts at once |
| p1, p2 | agents | stops it if it was submitted with `--requeue`; otherwise asks it to finish early |
| p3, p4, p5 | agents; p3 unless configured | waits |

- **The owner.** A job submitted without an account is the owner's, and only the owner's own terminal may submit it. A
  command that has no terminal, runs in a shell that a coding agent marked (`CLAUDECODE`, `CLAUDE_CODE_*`, `CODEX_*`,
  `ANTIGRAVITY*`, `GEMINI_CLI*`) or runs under a `claude`, `codex`, `agy` or `gemini` process is refused unless it names an
  account other than `user`.
- **Agents.** Levels come from the config file's `agents`. Each `match` entry is a shell-style pattern (`*`, `?`, `[0-9]`)
  matched against the start of the account name, so `review` matches `review-bot`; the longest matching entry wins.
  `matcha levels set AGENT N` changes a level at run time and overrides the file. `matcha test` runs at p1.

### Preemption

- **p0** pauses conflicting running jobs with `SIGSTOP` and resumes them with `SIGCONT` when the owner's job ends. If
  another tool has taken the GPU lock, the paused job retries on subsequent passes. Pausing a process keeps its allocated
  memory.
- **p1 and p2** stop conflicting running jobs that were submitted with `--requeue`, but only when every conflicting job has
  a lower priority. Those jobs go back to the queue. Jobs without `--requeue` are not stopped; `matcha asked` tells them
  that someone is waiting (`wrap-up`), and it is up to them to finish early.
- **p3 to p5** never preempt.

`matcha asked [JOBID]` (or `-A ACCOUNT`) prints `stop-now` or `wrap-up` and a reason, or nothing when nobody is waiting. A
job can poll it to stop at a good point. It also warns when the job's hard limit is close or its soft limit has passed.

## Backfill and reservations

When the first job in line cannot start, it reserves the time its conflicting running jobs end at the latest (their time
limits). A later job that conflicts with that reservation starts only if its own time limit ends before the reserved time;
otherwise it waits. Jobs that do not conflict with the reservation are unaffected. This keeps an exclusive job from
waiting forever behind a stream of CPU jobs, and it still starts as soon as its blockers actually exit, not at their
limits. Shorter `-t` values backfill more often.

## Later and repeated runs

- `-b/--begin` delays a job.
- `-d afterok:ID` waits for another job to succeed (and is cancelled if it fails); `-d afterany:ID` waits for it to end
  either way.
- `--cron EXPR` (on `mbatch`) makes a recurring job. It starts a new run at each time and never runs two at once; with
  `-o`, every run appends to that file.

### The night window

There are two partitions. `default` runs whenever resources allow. `night` (`-p night`) runs only inside the night window
(`night_window` in the config; 00:00 to 11:00 unless set) and only on AC power or at 40% battery or more.

When the night partition has work, low-priority (p3 to p5) GPU jobs of the default partition stay out of the window: they
do not start inside it, and do not start before it if their time limit would reach into it. CPU jobs and p1/p2 jobs are
not affected, and an empty night partition holds nothing back.

## While a job runs

- **Directory.** A job starts in its `-D` directory (the one it was submitted from without `-D`). If that directory is gone
  by the time the job starts, the job does not run: it ends `FAILED` with reason `ChdirError:DIR`, and its log says so.
- **Booking.** A job holds its booking until its whole process group exits, even when the original command exits first. The
  time limit still applies to those children. Processes that detach into another session are outside this group.
- **Time limit.** `-t/--time` is required. At the limit matcha sends `SIGTERM` to the job's process group, waits `--grace`
  seconds (30 by default), then sends `SIGKILL`; the job ends as `TIMEOUT`. With `--soft-time` the limit only marks the job
  `OverTime` and `matcha asked` tells it to wrap up; nothing is killed.

### Cancel

`mcancel` removes pending jobs at once and stops running ones like a time limit does: `SIGTERM` to the process group,
`SIGKILL` after the grace period, state `CANCELLED`. A suspended job is resumed first so it can handle the signal.
Cancelling a cron job removes its schedule.

Use one selector per invocation. A list of job IDs counts as one selector. Mixing IDs, account, name, partition or `--all`
is rejected before any job is affected. The dashboard asks for confirmation and reports when the daemon accepts a
cancellation. A job still shutting down displays as stopping.

## Why a job is waiting

`mqueue` shows a reason for every waiting job. There is nothing to do about any of them: the job starts by itself when the
reason is gone.

| Reason | What it waits for |
|---|---|
| `Queued` | It was just submitted and has not been considered yet |
| `Resources` | A running job it conflicts with has to end |
| `BackfillReserved` | A job ahead of it has reserved the time, and its own limit does not fit before that |
| `MachineBusy` | A higher level's job is running and the CPUs are full |
| `MemoryTight` | A shared GPU job: macOS reports memory pressure, so it waits until the other GPU job ends or memory is free |
| `GpuLock:...` | Something outside matcha holds the GPU lock |
| `NightWindow` | A night job waits for the window to open; a GPU job of p3 to p5 stays clear of a window that has work |
| `BatteryLow` | A night job needs AC power or at least 40% battery |
| `BeginTime` | The time given with `--begin` |
| `Dependency` | The job given with `-d` has to end; if it was `afterok` and that job fails, this one is cancelled |
| `PreemptedBy:ID` | It gave way to job ID, and continues or starts again after it |

## Daemon restart

Jobs run in their own sessions, so stopping the daemon does not stop them (the launchd template sets
`AbandonProcessGroup` for the same reason). A new daemon adopts every job whose process group is still alive: it stays
`RUNNING`, keeps the GPU lock, and its time limit is still enforced.

The new daemon is not the job's parent and cannot wait for it, so every job runs under a small `/bin/sh` line that writes
the command's exit status to `job-ID.exit` in the log directory. When an adopted job ends, its state and exit code come
from that file, as for any other job. Only a job without the file (one started by a version without it) ends as `FAILED`
with reason `DaemonRestartLost`.

An `mrun` client attached to a running job loses its connection and exits with status 1, while the job keeps running
unattached; check `mqueue` before running it again.

Under launchd (its label in the config file), a command that runs while the daemon is down asks launchd to start it and
waits up to 15 s; it never starts a daemon of its own. The [launchd template](../integrations/launchd/matchad.plist.in)
says how to restart the daemon.
