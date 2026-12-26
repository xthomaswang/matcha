<h1 align="center">🍵 matcha</h1>

<p align="center">A local job queue for coding agents sharing one Mac.</p>

<p align="center">
  <img alt="macOS" src="https://img.shields.io/badge/macOS-24292F?logo=apple&amp;logoColor=white">
  <img alt="Python 3.9+" src="https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&amp;logoColor=white">
  <img alt="Zero runtime dependencies" src="https://img.shields.io/badge/dependencies-0-238763">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-238763"></a>
</p>

<p align="center">English · <a href="README.zh-CN.md">简体中文</a></p>

Submit once. matcha runs tests in parallel, gives the GPU to one job at a time (a small one can run beside it),
and schedules waiting jobs by priority, then arrival time.

Works with **Codex**, **Claude Code**, **Gemini CLI**, **Antigravity** and other
agents that can run shell commands. [Add the agent instructions →](docs/agents.md)

## Quick start

```sh
git clone https://github.com/xthomaswang/matcha.git
cd matcha
export PATH="$PWD/bin:$PATH"

mrun -A demo -c -t 30s -J hello -- /usr/bin/printf 'Hello from matcha\n'
macct -A demo --limit 1
```

The scheduler starts on demand. `mrun` streams output and returns the exit code.
Use `mbatch` for a background job and `mqueue` to check progress.

| Flag | Use for | Runs alongside |
| --- | --- | --- |
| `-c` | Tests, builds, Neural Engine | Other CPU jobs and one GPU job |
| `-G` | GPU work, local model servers | CPU jobs and one `--share` job |
| `-G --share` | Small GPU jobs: short, little memory, not timed | CPU jobs and one GPU job |
| `--exclusive` | Timing benchmarks | No other matcha jobs |

Give each agent a name with `-A`. The `-t` limit excludes queue time.

## Dashboard & menu bar

Run `matcha web` and open [localhost](http://127.0.0.1:8765/) to see queue order,
job history and hardware usage. The optional [menu bar app](docs/guide.md#menu-bar)
shows what’s blocking each job. Hover over the CPU bar for per-job usage.

<p align="center">
  <img src="docs/menu.png" width="340" alt="A timeline with a row per agent. Three jobs run now, and gray blocks show the latest time each queued job can start. Simulated data.">
</p>

[Setup and commands](docs/guide.md) · [Scheduling](docs/scheduling.md) · [Design notes](docs/design.md) · [MIT license](LICENSE)
