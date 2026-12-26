# Rules for agents

Paste this section into an agent's instruction file (AGENTS.md, CLAUDE.md, ...) and replace `AGENT` with the
agent's name. It decides the agent's priority.

---

## Heavy work goes through the matcha queue

This Mac is shared with other agents. Run heavy work through the queue, with `-A AGENT` and a time limit:

```sh
mrun -G -t 45m -A AGENT -J eval -- python eval.py      # GPU or local model server: one job at a time
mrun -G --share -t 2m -A AGENT -J embed -- python embed.py  # small GPU job: runs beside the one above
mrun -c -t 20m -A AGENT -J tests -- pytest -n 8        # tests, builds: run alongside other CPU jobs
mrun --exclusive -t 15m -A AGENT -J bench -- ./bench.sh  # timing runs only: waits until the machine is quiet
mbatch -G -t 2h -A AGENT -J train -- python train.py   # in the background; prints the job id
```

- `-G` for anything that touches the GPU or the local model server; `-c` for tests, builds and Neural Engine
  (Core ML) work; `--exclusive` only for measurements. Reading files, git and single-file checks need nothing.
- Add `--share` to `-G` when the job is short, needs little memory and its speed is not being measured. It then runs
  beside a GPU job instead of waiting for it, takes up to a few times longer than alone, and slows the other job by
  up to about a quarter while it runs. A long job, a big model or a model server books plain `-G`.
- `-t` is a hard limit: at the limit the job gets `SIGTERM`, then `SIGKILL` 30 s later. Base it on similar runs plus headroom.
  Queue time is excluded. Long limits can prevent a job from fitting in a gap.
- `mrun` returns the command's exit code. If it exits 1 saying the connection closed, the job may still be
  running: check `mqueue` before running it again.
- Submit ready work once, even on a busy machine. Never wait outside the queue by polling a lock,
  `mqueue`, or `minfo`. Use them for status and diagnosis only. Stay attached to `mrun` for the
  result, or keep the ID from `mbatch` while you work on something else.
- Always pass `-A AGENT`: a command from an agent's shell without it is refused (no account means the owner).
- A CPU job may wait with the reason `MachineBusy`: a higher level's job is running and the CPUs are full. It
  starts by itself when either ends; do not work around it by running the command outside the queue.
- Cancel only your own jobs: `mcancel JOBID`. Never delete the GPU lock file.
- Long jobs: submit with `--requeue` if the job can resume, so a higher-priority agent can stop and requeue it
  instead of waiting. Otherwise poll `matcha asked` (it reads the job id from `$MATCHA_JOB_ID`) and stop at a good
  point when it prints `wrap-up` or `stop-now`.
- Inside a job, `$MATCHA_JOB_ID`, `$MATCHA_JOB_NAME`, `$MATCHA_CPUS_PER_TASK` (when `-c N` was given) and
  `$MATCHA_SUBMIT_DIR` are set. Otherwise the job gets your environment, as if you ran the command yourself.
