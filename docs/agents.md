# Rules for agents

Paste this section into an agent's instruction file (AGENTS.md, CLAUDE.md, ...) and replace `AGENT` with the
agent's name. It decides the agent's priority.

---

## Heavy work goes through the matcha queue

This Mac is shared with other agents. Run heavy work through the queue, with `-A AGENT` and a time limit:

```sh
mrun -G -t 45m -A AGENT -J eval -- python eval.py      # GPU or local model server: one job at a time
mrun -c -t 20m -A AGENT -J tests -- pytest -n 8        # tests, builds: run alongside other CPU jobs
mrun --exclusive -t 15m -A AGENT -J bench -- ./bench.sh  # timing runs only: waits until the machine is quiet
mbatch -G -t 2h -A AGENT -J train -- python train.py   # in the background; prints the job id
```

- `-G` for anything that touches the GPU or the local model server; `-c` for tests, builds and Neural Engine
  (Core ML) work; `--exclusive` only for measurements. Reading files, git and single-file checks need nothing.
- `-t` is a hard limit: at the limit the job gets `SIGTERM`, then `SIGKILL` 30 s later. Pick a realistic value;
  shorter limits start sooner when the queue is busy.
- `mrun` returns the command's exit code. If it exits 1 saying the connection closed, the job may still be
  running: check `mqueue` before running it again.
- Look before you wait: `mqueue` shows what runs and what waits; `minfo` shows who holds the GPU lock.
- Cancel only your own jobs: `mcancel JOBID`. Never delete the GPU lock file.
- Long jobs: submit with `--requeue` if the job can resume, so a higher-priority agent can stop and requeue it
  instead of waiting. Otherwise poll `matcha asked` (it reads the job id from `$MATCHA_JOB_ID`) and stop at a good
  point when it prints `wrap-up` or `stop-now`.
- Inside a job, `$MATCHA_JOB_ID`, `$MATCHA_JOB_NAME`, `$MATCHA_CPUS_PER_TASK` (when `-c N` was given) and
  `$MATCHA_SUBMIT_DIR` are set. Otherwise the job gets your environment, as if you ran the command yourself.
