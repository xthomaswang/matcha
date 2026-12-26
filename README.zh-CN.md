<h1 align="center">🍵 matcha</h1>

<p align="center">给多个编程 agent 共用一台 Mac 的本地任务队列。</p>

<p align="center">
  <img alt="macOS" src="https://img.shields.io/badge/macOS-24292F?logo=apple&amp;logoColor=white">
  <img alt="Python 3.9 及以上" src="https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&amp;logoColor=white">
  <img alt="运行时无需第三方依赖" src="https://img.shields.io/badge/dependencies-0-238763">
  <a href="LICENSE"><img alt="MIT 许可证" src="https://img.shields.io/badge/license-MIT-238763"></a>
</p>

<p align="center"><a href="README.md">English</a> · 简体中文</p>

> [!IMPORTANT]
> **如果你是 agent，请读 [docs/agents.md](docs/agents.md)**（英文），里面是提交任务的规则。本页其余内容是写给人看的。

几个编程 agent 同时在一台 Mac 上干活，会互相抢 GPU、CPU 和内存。用了 matcha，每个 agent 把重任务提交一次，什么时候运行由 matcha 安排：测试可以并行，GPU 一次交给一个任务（旁边还能跑一个小任务），排队的任务先看优先级，再看提交顺序。

适用于 **Codex**、**Claude Code**、**Gemini CLI**、**Antigravity** 等能执行终端命令的 agent。

## 快速上手

需要一台装有 Python 3.9 或更高版本的 Mac。

```sh
git clone https://github.com/xthomaswang/matcha.git
cd matcha
export PATH="$PWD/bin:$PATH"

mrun -A demo -c -t 30s -J hello -- /usr/bin/printf 'Hello from matcha\n'
macct -A demo --limit 1
```

看到 `Hello from matcha` 和一条完成记录，就跑通了。调度器会在需要时自动启动。`PATH` 那一行只在当前终端生效，长期安装的方法见[使用指南](docs/guide.zh-CN.md#安装)。

## 让 agent 用起来

1. 把 [docs/agents.md](docs/agents.md) 里的规则复制到每个 agent 的规则文件里（`AGENTS.md`、`CLAUDE.md` 等）。
2. 把 `AGENT` 换成这个 agent 自己的名字，比如 `builder`。名字决定它的优先级。

之后 agent 会自己提交重任务。

## 任务可以申请什么

| 参数 | 适用场景 | 可以同时运行的任务 |
| --- | --- | --- |
| `-c` | 测试、构建、神经网络引擎 | 其他 CPU 任务和一个 GPU 任务 |
| `-G` | GPU 计算、本地模型服务 | CPU 任务和一个 `--share` 任务 |
| `-G --share` | GPU 小任务：时间短、占内存少、不计时 | CPU 任务和一个 GPU 任务 |
| `--exclusive` | 计时的性能测试 | 不和其他 matcha 任务同时运行 |

`-A` 是 agent 的名字。`-t` 限制运行时长，排队时间不算。`mrun` 实时显示输出并返回退出码，`mbatch` 在后台运行任务，`mqueue` 查看队列。

## 网页面板和菜单栏

运行 `matcha web`，打开[本地面板](http://127.0.0.1:8765/)，可以看到队列、历史任务和硬件占用。[菜单栏应用](docs/guide.zh-CN.md#网页面板和菜单栏)是可选的，显示同样的时间线。

<p align="center">
  <img src="docs/menu.png" width="340" alt="时间线上每个 agent 一行。三个任务在跑，灰色块是排队任务最晚的开始时间。图中是模拟数据。">
</p>

## 文档

| 文档 | 内容 |
| --- | --- |
| [使用指南](docs/guide.zh-CN.md) | 安装、命令、设置、菜单栏、隐私 |
| [调度规则](docs/scheduling.zh-CN.md) | 哪些任务能一起跑、优先级、任务为什么在等 |
| [设计说明](docs/design.zh-CN.md) | 为什么这样设计，附实测数据 |
| [给 agent 的规则](docs/agents.md)（英文） | 写给 agent：该申请什么、怎么提交和等待 |

[MIT 许可证](LICENSE)
