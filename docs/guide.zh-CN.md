# 使用指南

[English](guide.md) · 简体中文

怎么安装 matcha、提交任务和查看任务。具体规则见[调度规则](scheduling.zh-CN.md)；agent 有[自己的一页](agents.md)（英文）。

## 安装

matcha 需要 macOS 和 Python 3.9 或更高版本，不依赖其他软件包。`bin` 里的命令使用 `/usr/bin/python3`。

1. **试用**：按[快速上手](../README.zh-CN.md#快速上手)在一个终端里试一下。
2. **安装**：在仓库目录运行 `uv tool install .`。如果别的程序也有叫 `matcha` 或 `minfo` 的命令，用 `type -a matcha minfo` 看实际运行的是哪一个。
3. **登录时自动启动**（可选）：使用 [launchd 模板](../integrations/launchd/matchad.plist.in)。保留其中的 `ProcessType`，任务才会以正常优先级运行。不用 launchd 的话，第一条命令会启动调度器。

## 设置

没有配置文件也能用。想改默认值，就把需要的设置写进 `~/.config/matcha/config.json`，格式见[示例](../examples/config.example.json)。

| 设置 | 作用 |
| --- | --- |
| `agents` | 每个 agent 的优先级，以及它匹配哪些名字（见[优先级](scheduling.zh-CN.md#优先级)） |
| `night_window` | 夜间分区的运行时段，默认 00:00 到 11:00（见[夜间窗口](scheduling.zh-CN.md#夜间窗口)） |
| `gpu_lock` | GPU 锁文件的位置，这台 Mac 上的其他 GPU 工具也可以读它（见 [GPU 锁](scheduling.zh-CN.md#gpu-锁)） |
| `db`、`socket`、`log_dir` | 数据库、socket 和日志的位置 |
| `launchd_label` | 你的 launchd 服务的名字。调度器按需启动时不用写 |
| `model_server_port` | 本地模型服务的端口，写了以后 `minfo` 会显示它的状态 |
| `antigravity_guard` | 给 [Antigravity 钩子](../integrations/antigravity/matcha_guard.py)增加匹配规则。这个钩子会拒绝不经过队列的重任务 |

## 提交任务

```sh
mrun -A builder -c 4 -t 3m -J tests -- make -j4 test
mbatch -A trainer -G -t 20m -J train -- python train.py
mrun -A profiler --exclusive -t 2m -J timing -- ./benchmark.sh
```

- **申请什么**：CPU 任务用 `-c`，GPU 任务用 `-G`，GPU 小任务用 `-G --share`，计时用 `--exclusive`。独占任务即使只用一点 CPU，也会让其他所有任务都等着，所以普通推理请用 `-G`。
- **名字**：`-A` 写 agent 的名字，优先级由名字决定，从 p1（最高）到 p5，默认 p3。p0 留给机主自己的终端。
- **时限**：`-t` 参考最近的实际耗时，再留一点余量。任务一结束就让出资源；时限短，就有机会插到预留时段之前的空档里运行。
- **并行数**：写了 `-c N`，命令会拿到 `MATCHA_CPUS_PER_TASK=N`，可以据此决定开几个进程。它实际仍然可以用更多核心。

## 常用命令

| 想做什么 | 命令 |
| --- | --- |
| 查看正在运行和排队的任务 | `mqueue` |
| 断开连接后查看某个任务 | `mcontrol show job ID` |
| 查看已结束的任务 | `macct --since 24h` |
| 跟踪后台任务的输出 | `matcha logs ID -f` |
| 取消自己的任务 | `mcancel ID` |
| 查看调度器和 GPU 锁的状态 | `minfo` |
| 查看或修改 agent 的优先级 | `matcha levels` 或 `matcha levels set AGENT N` |
| 列出所有命令 | `matcha` |

任何命令加 `--help` 都能看到它的参数。连接断开后，先查原来的任务再决定要不要重新提交，它可能还在运行。

## 网页面板和菜单栏

运行 `matcha web`，打开[网页面板](http://127.0.0.1:8765/)。时间线上每个 agent 一行，点一行会列出它的任务，包括排在第几位、CPU 占用和取消按钮。还可以查看历史任务，或者修改某个 agent 以后提交的任务的优先级。按 Ctrl-C 关闭面板，调度器会继续运行。

菜单栏应用是可选的，只能看，不能操作。保持网页服务运行，装好 Xcode，在仓库目录另开一个终端：

```sh
./macos/build.sh
./macos/build/MatchaMenu
```

两边画的是同一条时间线：

- 正在运行的任务，用 GPU 的是蓝色，用 CPU 的是绿色，两个都用的是紫色。到现在为止的部分是实色，之后到时限为止的部分颜色较浅。
- 灰色块是排队的任务，位置按“前面每个任务都用满时限”来算，所以大多会更早开始。之后提交的更高优先级任务仍然可能让它们推迟。暂时不能运行的任务列在下面。
- 鼠标移到色块上，或移到 CPU 条的某一段上，可以看到是哪个任务。CPU 条里较浅的一段是队列之外的 CPU 占用，灰色是空闲。

机器太忙、读不到新数据时，菜单会保留上一次的读数，并显示读取时间。想换端口，用 `matcha web --port 8766` 和 `MATCHA_WEB_PORT=8766 ./macos/build/MatchaMenu`。给应用加上 `--print`，可以只检查连接，不在菜单栏里添加图标。

## 硬件读数

面板和菜单共用同一份采样，每 5 秒一次。

- **任务的 CPU 占用怎么算**：它的进程和这些进程启动的所有程序用掉的 CPU 时间，包括自成进程组的子进程，以及在两次采样之间就结束的子进程。macOS 记录为由这些进程启动的服务也算在内，比如虚拟机。iOS 模拟器算给命令里写了它的设备 ID 的任务；没有这样的任务时，显示在队列之外。1 个核心表示一个核心满载。
- **有哪些局限**：很短的任务可能在两次采样之间就结束了。估算值超过整机占用时，各段会按比例缩小。能读到哪些 GPU、神经网络引擎、内存和功耗数据，取决于 Mac 型号和 macOS 版本。读不到神经网络引擎的功耗时，图上改用它的内存流量。
- **保留多久**：最近 10 分钟的数据在内存里。用 `matcha web --usage-log DIR` 会把计数按天写成 JSONL 文件，一直留在磁盘上，直到你删除。

## 本地数据和隐私

matcha 协调的是**同一个可信 macOS 账户**下互相配合的程序。不经过队列启动的程序仍然可以使用硬件。面板只在本机开放，不要暴露到外面：能打开它的人就能控制队列里的任务。

调度器（`matchad`）的 SQLite 数据库和日志在 `~/.local/state/matcha/`。任务沿用提交它的终端的环境变量，matcha 把这些变量存在只有机主能读的文件里（权限 `0600`），任务结束就删除。定时任务会一直保留一份，直到取消。命令参数、任务名和输出会出现在历史或日志里，不要在里面写密钥。

## 开发

在仓库目录运行 `uv run --with pytest pytest`。测试使用临时目录里的独立队列。[设计说明](design.zh-CN.md)解释了调度上的取舍。
