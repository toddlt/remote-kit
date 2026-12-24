# Remote Kit 的背景、架构与演进

本文面向要维护、移植或扩展 Remote Kit 的开发者。安装见 [README](../README.md)，工具参数、配置迁移和排障见[使用说明](usage.md)。

下图展示 Jupyter 路径。Windows SSH 的宿主进程、认证隔离和交接流程见 [SSH 设计](ssh.md)。

## 最初的问题

在 Windows 上排查一组 VTraining 推理容器时，开发者通常先选 Jupyter 环境，查看任务，进入 worker，激活 Python 环境，然后反复查看 XPU、修改启动参数、重启服务、跟踪日志。这些操作共享同一个工作目录和 Shell 状态。

最初的手动工具 `xterm.py` 能创建和接入 Jupyter 终端。Agent 做单次检查时，则要把 Bash 命令嵌入 VTraining 命令，再经本地 PowerShell 发送到一个临时 Jupyter 终端。每条命令都承担连接开销，跨层引号和标准输入重定向容易出错。临时终端结束后，工作目录、环境变量和前台进程的交互入口也一起消失。

Remote Kit 希望让人和 Agent 都能持续操作远程环境。Agent 通过 MCP 管理会话，开发者保留手动客户端，日常旁观无需另外登录。一个典型的请求是「用 lab 查运行中的容器，进入指定 worker，启动服务并持续看日志」。用户只描述目标，技能负责选择工具和检查结果。

## 当前能力与边界

| 环节 | 已实现 | 当前限制 |
| --- | --- | --- |
| 目标发现 | 按 profile 查询 VTraining 任务和 worker | 依赖 Jupyter 外层环境中的 VTraining CLI |
| 交互执行 | 独立 Bash PTY、增量输出、退出码、Ctrl+C、多行命令 | 依赖 Bash 提示符机制，未适配任意 Shell |
| 会话管理 | 同一 worker 可开多个 PTY，退出时按策略回收，跨进程恢复有记录的终端 | 原 session_id 失效，恢复依赖本机记录和 Jupyter 回放 |
| 实时旁观 | Windows Terminal 只读分屏、操作耗时和状态 | 仅显示加入后的命令和输出，无法重建全屏应用画面 |
| SSH | Windows OpenSSH、ConPTY、Ctrl+] 交接和重连 | 无需保持旁观面板打开，后台宿主和网络需存活，企业登录待实机验证 |
| 跨平台 | Python 实现和依赖锁文件，提供 macOS 安装步骤 | 目前实机验证覆盖 Windows，Ghostty、Relay、ttyd 接入仍在规划中 |

## 架构与职责

```mermaid
flowchart TD
    User[开发者] --> Codex
    Skill[remote-use 技能] -.操作规则.-> Codex
    Codex -->|MCP stdio| Server[server.py]
    Server --> Control[每个 profile 的管理会话]
    Server --> Worker[每个 worker 的独立会话]
    Control --> Session[session.py]
    Worker --> Session
    Session -->|PTY 接口| Transport[transport.py]
    Transport --> Client[xterm.py]
    Config[本机 .vtrainrc.json] --> Client
    Client -->|HTTP 和 WebSocket| Jupyter[Jupyter Terminal]
    Jupyter -->|list / show| Jobs[VTraining 任务清单]
    Jupyter -->|exec| Bash[worker Bash]
    Session -->|事件副本| Observer[observer.py]
    Observer -->|本机回环连接| Viewer[viewer.py 只读面板]
```

图中的 `session.py` 是共享实现。每个管理终端和 worker 都有独立实例、接收线程和输出缓冲。

| 源文件 | 维护职责 |
| --- | --- |
| [SKILL.md](../skills/remote-use/SKILL.md) | 目标选择、会话复用、何时分屏、何时结束。用户只查清单时无需进入 worker |
| [server.py](../mcp/remote-pty/server.py) | MCP 工具、profile 解析、管理终端缓存、worker 注册表和生命周期 |
| [lifecycle.py](../mcp/remote-pty/lifecycle.py) | 退出策略、原子写入恢复记录和跨进程文件锁 |
| [session.py](../mcp/remote-pty/session.py) | PTY 协议、Bash 命令边界、输入和轮询、缓冲、心跳及事件发布 |
| [transport.py](../mcp/remote-pty/transport.py) | Jupyter 终端创建和接入、WebSocket 帧、进入 VTraining worker |
| [xterm.py](../mcp/remote-pty/xterm.py) | 配置读写、Jupyter HTTP 和 WebSocket 客户端，也提供手动 CLI |
| [observer.py](../mcp/remote-pty/observer.py) 与 [viewer.py](../mcp/remote-pty/viewer.py) | 本地事件分发、启动 Windows Terminal、显示只读文本 |

### 一次操作如何流转

1. **选环境。** 技能通过 `list_profiles` 获取可用名称，后续操作始终传同一个 profile 并校验响应。曾经只在调用层写了名称，底层仍使用默认配置，又跨环境共用一个管理终端。这会把另一个环境的任务误报给用户。现在查询按 profile 分开缓存，名称不存在就报错。
2. **查目标。** `list_jobs` 和 `list_containers` 复用该环境的外层管理终端。任务与 worker 分别有状态，统计时以 worker 行为准。已有目标时先通过 `list_sessions` 检查可复用的会话。
3. **进容器。** `connect` 创建 Jupyter 终端，外层 Shell 用 `exec vtraining exec` 进入指定 worker。成功后外层 Shell 已被替换，worker 退出不会自动回到可执行命令的管理节点。连接时探测 Bash、TTY、主机、目录、用户和 Conda 环境。主机可能承载多个容器，不能仅按主机名选目标。
4. **看操作。** Windows 上技能对主 worker 调用 `observe`。这个动作由技能决定，直接使用 MCP 的调用方可以跳过。观察失败不会销毁远程会话。
5. **运行和继续。** `exec_command` 在当前 Bash 中执行，使用随机帧标记和 `PROMPT_COMMAND` 读取退出码。较长命令和多行脚本分块编码传输。命令等待窗口结束时可能仍在运行，继续用 `write_stdin` 读取或输入。分页读取不会重复执行。每个 PTY 同一时刻只跑一个前台命令。服务占用前台时另开 PTY 做检查。
6. **结束或保留。** `close` 结束远程终端，`disconnect` 只断开本地连接。正常退出 MCP 时并行清理管理终端和 worker，默认只回收已知空闲且没有 Bash 作业的 worker。详见[退出与恢复](usage.md#退出与恢复)。网络异常时命令可能还在运行，先核实状态再决定是否重试。

### 哪个 ID 可以复用

| 标识 | 有效范围 | 用途 |
| --- | --- | --- |
| profile | 当前机器的配置文件 | 选择 Jupyter 服务和凭据，同名配置在不同机器上可能指向不同环境 |
| container | 目标平台中的完整 worker 名称 | 确认要进入的容器，相同容器可有多条 Shell 会话 |
| session_id | 当前 MCP 进程 | 执行、轮询、旁观和关闭，服务重启后不可沿用 |
| terminal_id | 对应 Jupyter 服务的终端生命周期 | 配合原 profile 和容器名恢复。不同服务可能分配相同编号 |
| record_id | 本机的一条恢复记录 | 区分终端编号复用前后的记录，恢复或清理前核对 |

每次发送命令前，MCP 将随机帧标记写入本地记录。恢复时按 profile 和编号加锁，校验记录和服务地址摘要，再从回放匹配该命令的开始或结束帧。`resume` 不需要向前台进程发送输入，也不重跑命令。没有匹配帧时保留原记录并拒绝恢复。文件锁只协调同一台机器上的 MCP，手动客户端和其他机器仍需协调输入权。

MCP 的 `attach` 会写入探测命令，并校验之前设置的 worker 标记。只有已知停在空闲 Bash 提示符的 MCP 终端适合这样恢复。前台程序仍在运行时，探测文本会成为程序输入。可由开发者通过手动客户端先查看现场，接管前约定谁负责输入。

### 为什么独立做 Observer

Jupyter 可以让多个客户端连接同一个终端，但第二个客户端也能写入，还会看到内部命令包装。普通 SSH 新建的 Shell 通常分配独立 PTY，连接复用也不会自动共享 Shell。ttyd 是否共享进程取决于部署方式。WebSocket 只提供传输，不能据此判断是否可恢复会话。

Observer 订阅本地解析后的事件。它无需第二条远程连接，也不会消费 Agent 等待读取的输出。面板仅能接收命令、输出、输入提示和结束事件。独立的有限队列使慢面板可以丢弃显示内容，Agent 的输出缓冲也有独立上限。排查缺失内容时分别检查面板提示和 MCP 的 `dropped_chars`。

当前启动器选择最近活动的 Windows Terminal 窗口，多个窗口并存时可能选错。一次性票据只用于建立本机观察流。查看器会过滤终端控制字符，不提供机密信息脱敏。命令、终端回显和日志都可能包含敏感内容。不要在共享屏幕中运行会打印凭据的命令。

## 后续路线

以下是候选工作，优先级可随实际使用调整。每一项都可以独立验证。

| 顺序 | 工作 | 完成时应能验证 |
| --- | --- | --- |
| 1 | macOS Ghostty 启动器，再评估 WezTerm | 本机右侧分屏显示同一事件流，焦点返回原面板，关闭旁观不打断任务 |
| 2 | Windows SSH 实机验证与 macOS PTY 移植 | 在授权目标上保留目录、交互输入和退出码，连接断开后准确报告会话状态 |
| 3 | 按需接入 Relay、JumpServer 和现有 ttyd 服务 | 复用平台支持的登录、MFA 和审计流程，确认最终目标后才执行命令 |
| 4 | 多 Shell、全屏查看与人工接管 | 正确处理终端尺寸、屏幕状态、控制权交接，任一时刻只允许一个写入方 |
| 5 | 按实际需求引入独立守护进程 | 重启 Agent 后能找到原会话，并验证本地访问控制、超时回收与故障恢复 |

### 分屏应在哪台机器启动

当 Codex、MCP 和查看器运行在 Mac 上时，未来即使目标是 Linux，分屏也只需要适配 Mac。[Ghostty 的 AppleScript 接口](https://ghostty.org/docs/features/applescript) 从 1.3.0 起支持创建右侧分屏。实现时需要验证自动化权限、活动窗口选择和路径转义。若先 SSH 到 Linux 再启动 Codex，则观察流和启动器也在 Linux 一侧。要控制 Mac 窗口，需要另行设计经过授权的本地桥接。Linux 桌面端暂缓，后续可考虑 WezTerm 等提供控制接口的终端。

### 如何选择下一种连接方式

- 有标准 SSH 网关时优先使用平台支持的 SSH 入口。处理主机密钥校验、认证与目标验证。普通 SSH 断开后不会保证保留原 Shell，有恢复要求时评估 tmux。
- 依赖专用 CLI 时，先用 Windows ConPTY 或 Unix PTY 托管原客户端。登录菜单、MFA 和 Bash 是不同阶段，进入可验证的 Shell 后再启用命令帧协议。
- 已经部署 ttyd 时才考虑实现对应的 WebSocket 适配器。仅为旁观无需再部署 ttyd。平台只提供网页时先确认其支持的接入接口和授权方式。

目前 `PTY` 接口约定了 `name`、`send`、`read`、`ping`、`detach` 和 `terminate`。扩展时还需把服务层的 Jupyter 终端编号、profile 绑定和 VTraining 身份探测从通用逻辑分开。对不支持恢复的后端，明确返回能力限制。未来若要支持 Zsh 或 PowerShell，应先拆出 Bash 命令边界检测。

## 如何验证改动

本地开发优先跑[离线测试](../README.md#开发与同步)。涉及连接时，在获授权的测试 worker 上运行 `smoke.py`。重点验证不同 profile 不串用、两个 PTY 互不影响、前台程序可中断、分离后只恢复目标终端。修改分屏启动器时另做真实桌面测试，覆盖多窗口、重复打开、主动关闭面板和远端断线。不要将真实 profile 文件、主机清单或终端日志附到公开的测试记录中。
