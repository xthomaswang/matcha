# Design notes

English · [简体中文](design.zh-CN.md)

Why matcha works the way it does, with the measurements behind each choice. The rules themselves are in
[scheduling](scheduling.md).

## Why CPU work is not serialised

The first version had a CPU lane next to the GPU lane, and a CPU job waited for the CPU job before it. The
queue's own history showed what that cost. Measured on one machine (an Apple M5 Max) over 3.4 days up to
2026-12-01:

- 1867 of 1913 jobs were CPU-lane jobs.
- 81% of them finished within a minute.
- Together they ran for 20.2 hours and waited for 25.3 hours: they spent longer queueing than running.
- A training job that booked both lanes held the CPU lane for hours while using 1.6 cores.

Measurements on the same machine on 2026-12-01 (macOS 27.2 build 26B123, Xcode 27.2 build 27B52):

- macOS offers no way to pin a process to cores, so a lane could only ever mean "one job at a time", never
  "these cores".
- On a loaded machine, total CPU throughput against one process was 3.5x with 6 busy processes, 4.9x with 12,
  4.3x with 18 and 4.0x with 24: it stops growing around 12 and does not collapse beyond that.
- Five small trainings shared the GPU at 9 to 26% each. GPU work is where running side by side hurts, and that
  stays serialised.

So CPU jobs now run together, and only a job that needs a quiet machine asks for one (`--exclusive`). `-c N` is
kept as a hint for the job's worker count rather than a reservation matcha cannot enforce.

One case was left open: an important job that saturates the machine. On 2026-12-06 the owner's p1 jobs kept
the load average at 23.6 on 18 cores, and other agents' tests still started at once. A CPU job of a lower level
now waits while a higher level's job runs and the load average is above the core count (see
[scheduling](scheduling.md#when-the-cpus-are-full)). The load average costs one system call; the declared `-c N` is not used, because
in 703 CPU jobs since the switch only 9 gave one. In the five days of usage samples before the change, more than
12 busy processes were seen 2.6% of the time, almost all of it that evening, and the rule would have held back
none of the 2480 CPU jobs started in those days.

## Why a small GPU job may share

One GPU job at a time is right for jobs that fill the GPU or the memory, and wasteful for the rest. In the queue's
history from 2026-12-15 to 12-25, 528 of 1114 GPU jobs ran for less than 30 s. Together they ran for 1.1 hours and
waited for 16.9, 81% of that behind jobs of more than two minutes and 2% behind each other.

About half of that wait was not a reason to share: 41 jobs of less than 2 s that asked no model server, mostly steps
that prepare a run, waited for 8.5 hours, and `-c` would have been the right booking for them. Run again through the
scheduler, the same history saves 15 hours of waiting for results with `--share` on every job of less than 30 s,
about 6 of them beyond what `-c` on those 41 jobs saves alone.

Measured on 2026-12-25 on an M5 Max with 128 GB (macOS 27.2 build 26B123, Xcode 27.3 build 27C47), with memory to
spare: a 9B model working for 20 s, and four small jobs of 2 to 4 s submitted as it started, two rounds each way:

| Small jobs booked with | Mean time to a small result | The long job's work | Everything done |
|---|---|---|---|
| `-G` | 30.6 s | 20.6 s | 35.4 s |
| `-G --share` | 18.6 s | 26.3 s | 28.2 s |

So the long job pays: about half a second for each second of small work. That is why sharing has to be asked for, and
why only one job at a time may do it: in another run, three small jobs at once cost the long job more per second of
small work than one after another did (0.33 s against 0.14 to 0.27 s beside a job that keeps the GPU full). The
memory check exists because equal jobs that did not fit in memory together crashed (8 of 16), and macOS reported
memory pressure in every round where that happened.

## What a job inherits

A job gets its environment from the shell that submitted it, and its priority and open-file limit from the daemon.

Jobs used to start in the daemon's environment. Under launchd that is a bare one, so jobs lost `PATH` entries
(nvm's node, conda), `HF_HOME` and activated virtualenvs: a job failed with `npm: command not found`, and a test
that passed when run directly failed inside a job. Now a job gets the environment it was submitted from. A job
submitted from inside another job does not inherit the outer job's variables (`MATCHA_JOB_ID`,
`MATCHA_CPUS_PER_TASK`, ...); it gets only its own.

That environment can hold tokens, so it stays out of the database, the queue output and the event log. It is kept
in `job-ID.env` beside the job's log, readable only by its owner (mode 0600), and deleted when the job ends. A
cron job keeps one for its schedule, and each run gets its own copy. A job whose file is missing (submitted by an
older version) falls back to the daemon's environment. Files left behind by a daemon that stopped at the wrong
moment are removed when the daemon starts.

The daemon is set up to match a program started from an agent's shell, as it was before it ran under launchd. By
default launchd runs it at a lowered priority, and every job inherits that: on the same machine (macOS 27.2 build
26B123, Xcode 27.2 build 27B52) at a load average of about 26, a single-thread loop took 2.0 to 2.2 s that way and
about 1.0 s from an agent's shell. The launchd template sets `ProcessType` to `Interactive`, which gives back the
shell's priority. launchd also allows only 256 open files, where agents' shells allow 1048576, so the daemon
raises its own limit when it starts (to 1048576, or to 10240 if macOS refuses that).

## What was not built

- **Memory booking** (`--mem`): macOS compresses and swaps memory and has no per-process limit to enforce.
- **Core counting**: see above; there is no pinning, and throughput holds up with many jobs at once.
- **More than one GPU, nodes, tasks, arrays**: one machine, one GPU, one task per job. A loop of `mbatch` calls
  replaces an array.
- **Flags inside a script**: flags go on the command line; one place to look.
- **Fairshare**: priority is the agent's configured level, which is what the owner of the machine wants to say.
- **Users**: everything runs as one user; accounts are agent names, and `user` is the owner at their own terminal.
- **A Neural Engine lane**: Neural Engine work books `-c` and runs beside a GPU job. On an M5 Max, continuous
  embedding on the Neural Engine slowed a 27B model decoding on the GPU by about 10%; the same work on the GPU
  slowed it by 54–68%. macOS also shows which processes use the Neural Engine, not how much each one uses.

## Known warts

- A daemon restart disconnects `mrun` clients; their jobs keep running and are adopted (see [scheduling](scheduling.md#daemon-restart)).
- A job is started under `/bin/sh` (to record its exit status), so a stopped job's exit code is the shell's
  (143 after `SIGTERM`), not the command's own, and a command that cannot be started ends with exit code 127.
- `malloc` shares its name with the C library function. There is no shell command of that name, but searching
  for it finds the wrong thing.
- `minfo` is also a command of the `mtools` package (Homebrew `mtools`), and Homebrew's unrelated `matcha`
  formula installs a `matcha` command. Whichever comes first on `PATH` wins.
