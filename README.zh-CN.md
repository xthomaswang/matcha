<h1 align="center">🍵 matcha</h1>

<p align="center">让多个编程助手在同一台 Mac 上共享 CPU 和 GPU 的本地任务队列。</p>

<p align="center">
  <img alt="macOS" src="https://img.shields.io/badge/macOS-24292F?logo=apple&amp;logoColor=white">
  <img alt="Python 3.9 及以上" src="https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&amp;logoColor=white">
  <img alt="运行时无需第三方依赖" src="https://img.shields.io/badge/dependencies-0-238763">
  <a href="LICENSE"><img alt="MIT 许可证" src="https://img.shields.io/badge/license-MIT-238763"></a>
</p>

<p align="center"><a href="README.md">English</a> · 简体中文</p>

任务准备好就提交一次。matcha 按优先级和提交顺序安排运行。多个测试可以并行，GPU 一次交给一个任务，旁边还可以跑一个小任务，助手不用守着锁等资源。

适用于 **Codex、Claude Code、Gemini CLI、Antigravity** 等能执行终端命令的助手。所有参与者共用一个可信的 macOS 账户。

## 快速上手

在装有 Python 3.9 或更高版本的 Mac 上，打开终端运行下面的命令。

```sh
git clone https://github.com/xthomaswang/matcha.git
cd matcha
export PATH="$PWD/bin:$PATH"

mrun -A demo -c -t 30s -J hello -- /usr/bin/printf 'Hello from matcha\n'
macct -A demo --limit 1
```

看到 `Hello from matcha` 和一条完成记录，就跑通了第一个任务。调度器会自动启动。上面的 `PATH` 只在当前终端生效，想长期使用可以在仓库目录执行 `uv tool install .`。

## 让助手提交任务

把下面这段放进 `AGENTS.md` 或 `CLAUDE.md`，给每个助手单独取一个名字，替换 `builder`。

> 任务准备好就用 `mrun -A builder -c -t 3m -- 命令` 提交一次。根据任务类型选择资源，按实际耗时留一点余量。需要结果就保持连接，后台任务改用 `mbatch` 并记下任务号。只用 `mqueue` 查状态，不在队列外等锁。

| 参数 | 适用场景 | 可以同时运行的任务 |
| --- | --- | --- |
| `-c` | 测试、构建、神经网络引擎任务 | 其他 CPU 任务和一个 GPU 任务 |
| `-G` | GPU 计算、调用本地模型服务 | CPU 任务和一个 `--share` 任务 |
| `-G --share` | GPU 小任务：时间短、占内存少、不计时 | CPU 任务和一个 GPU 任务 |
| `--exclusive` | 需要独占机器的计时测试 | 队列中的其他任务都要等 |

`-A` 指定助手名，`-t` 限制运行时长，排队不计时。`mrun` 实时返回输出和最终退出码。后台任务用 `matcha logs 任务号 -f` 跟踪输出。

## 网页面板和菜单栏

运行 `matcha web`，打开[本地面板](http://127.0.0.1:8765/)查看队列顺序、历史记录和硬件占用。按 Ctrl-C 关闭网页服务，任务会继续运行。

如果装了 Xcode，保持网页服务运行，在仓库目录另开一个终端启动菜单栏应用。

```sh
./macos/build.sh
./macos/build/MatchaMenu
```

<p align="center">
  <img src="docs/menu.png" width="340" alt="模拟任务示例。时间线上每个 agent 一行，三个任务在跑，灰色块是排队任务最晚的开始时间。">
</p>

竖线是现在。竖线右边的浅色部分是任务剩下的时限，灰色块是排队任务，按时限排在最晚的时间上，通常会更早开始。运行中的任务里，蓝色用 GPU，绿色用 CPU，紫色两个都用。鼠标移到色块上，可以看到是哪个任务。

[使用指南（英文）](docs/guide.md) · [调度规则（英文）](docs/scheduling.md) · [设计说明（英文）](docs/design.md) · [MIT 许可证](LICENSE)
