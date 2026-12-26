<h1 align="center">🍵 matcha</h1>

<p align="center">A local job queue for coding agents sharing one Mac.</p>

<p align="center">
  <img alt="macOS" src="https://img.shields.io/badge/macOS-24292F?logo=apple&amp;logoColor=white">
  <img alt="Python 3.9+" src="https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&amp;logoColor=white">
  <img alt="Zero runtime dependencies" src="https://img.shields.io/badge/dependencies-0-238763">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-238763"></a>
</p>

<p align="center">English · <a href="README.zh-CN.md">简体中文</a></p>

> [!IMPORTANT]
> **If you are an agent, read [docs/agents.md](docs/agents.md).** It has the rules for submitting jobs.
> The rest of this page is for people.

Coding agents that work on one Mac at the same time compete for its GPU, CPU and memory. With matcha each agent
submits its heavy work once, and matcha decides when it runs: tests run in parallel, the GPU goes to one job at a
time (a small one can run beside it), and waiting jobs start by priority, then arrival time.

Works with **Codex**, **Claude Code**, **Gemini CLI**, **Antigravity** and other agents that can run shell commands.

## Quick start

You need a Mac with Python 3.9 or newer.

```sh
git clone https://github.com/xthomaswang/matcha.git
cd matcha
export PATH="$PWD/bin:$PATH"

mrun -A demo -c -t 30s -J hello -- /usr/bin/printf 'Hello from matcha\n'
macct -A demo --limit 1
```

You should see `Hello from matcha` and one finished job. The scheduler starts on demand. The `PATH` line lasts for
this terminal only; the [guide](docs/guide.md#setup) has the permanent install.

## Set up your agents

1. Copy the rules in [docs/agents.md](docs/agents.md) into each agent's instruction file (`AGENTS.md`, `CLAUDE.md`, ...).
2. Replace `AGENT` with a name of its own, such as `builder`. The name decides the agent's priority.

From then on the agents submit their heavy work themselves.

## What a job can book

| Flag | Use for | Runs alongside |
| --- | --- | --- |
| `-c` | Tests, builds, Neural Engine | Other CPU jobs and one GPU job |
| `-G` | GPU work, local model servers | CPU jobs and one `--share` job |
| `-G --share` | Small GPU jobs: short, little memory, not timed | CPU jobs and one GPU job |
| `--exclusive` | Timing benchmarks | No other matcha jobs |

`-A` names the agent. `-t` limits the run time; time in the queue does not count. `mrun` streams the output and returns
the exit code, `mbatch` runs a job in the background, and `mqueue` shows the queue.

## Dashboard and menu bar

Run `matcha web` and open [localhost](http://127.0.0.1:8765/) to see the queue, past jobs and hardware use.
The optional [menu bar app](docs/guide.md#dashboard-and-menu-bar) shows the same timeline.

<p align="center">
  <img src="docs/menu.png" width="340" alt="A timeline with a row per agent. Three jobs run now, and gray blocks show the latest time each queued job can start. Simulated data.">
</p>

## Documentation

| Document | What it covers |
| --- | --- |
| [Guide](docs/guide.md) | Installing, commands, settings, menu bar, privacy |
| [Scheduling](docs/scheduling.md) | Which jobs run together, priorities, why a job is waiting |
| [Design notes](docs/design.md) | Why matcha works this way, with the measurements |
| [Rules for agents](docs/agents.md) | For agents: what to book, how to submit and wait |

[MIT license](LICENSE)
