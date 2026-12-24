# remote-pty

SSH 登录请查看 [Windows SSH 使用说明](ssh.md)。下文的 profile、终端编号和恢复规则适用于 Jupyter。

本机 Codex 通过 stdio 启动 server.py。xterm.py 是原客户端的独立副本，复用本机 Jupyter 配置。只读旁观启动时会短暂监听本机回环端口。具有工具访问权的客户端能以当前平台账号在容器里执行任意 Shell 命令。仅供受信任的客户端使用，不要在命令里传入密钥，命令和输出可能保留在历史或终端回放中。

## 配置与迁移

所有平台统一使用 `~/.vtrainrc.json`。文件根对象的 `active` 指向默认名称，`profiles` 按名称保存各自的 `url` 和 `token`。旧版只有 `url` 和 `token` 的单环境文件仍可读取，名称为 `default`。更新配置时先在同一目录写入临时文件，再原子替换。请避免两个进程同时编辑。

在 `mcp/remote-pty` 目录中，手动执行 `uv run xterm.py config add lab` 新建、`uv run xterm.py config set lab` 更新、`uv run xterm.py use lab` 切换默认值。临时指定用 `--profile lab`。MCP 的 `list_profiles()` 仅返回名称和默认值。显式指定已保存名称时使用该配置。省略时，若进程设置了 `JUPYTER_URL` 或 `JUPYTER_TOKEN`，MCP 默认来源显示为 `<environment>`，否则使用文件中的 `active`。

旧版用户先停止修改配置，确认新路径不存在，再把对应的旧文件移动到主目录并重命名为 `.vtrainrc.json`。新客户端只读写新路径，不自动合并两份文件。若两处已有文件，先核对各自的 profile，避免覆盖。

| 平台 | 旧路径 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\jupyter-shell\config.json` |
| macOS | `~/Library/Application Support/jupyter-shell/config.json` |
| Linux | `$XDG_CONFIG_HOME/jupyter-shell/config.json`，未设置时为 `~/.config/jupyter-shell/config.json` |

独立保存的手动脚本也要更新到使用新路径的版本。迁移后重新启动 Codex，通过 `list_profiles()` 核对名称和默认项。配置只在本机保存，macOS 和 Linux 上可用 `chmod 600 ~/.vtrainrc.json` 限制访问。切换默认值不会改变已打开的会话。若更改了同名 profile 的目标地址或凭据，重启服务并重新连接，避免继续使用缓存的管理终端。

## 使用

以下命令从仓库的 `mcp/remote-pty` 目录运行。示例中的 `lab` 为本机 profile 名称，请替换成自己的值。

用 `list_profiles()` 查看已保存的名称和当前默认值。其余工具接受可选的 `profile` 参数。例如先调用 `list_jobs(profile="lab")`，再调用 `list_containers(job=任务名, profile="lab")`。选择只作用于当次调用，按名称隔离管理终端，不修改本机默认值。未指定时新连接和查询使用默认配置，`list_sessions()` 展示所有当前会话，已有会话继续使用创建时的配置。传入不匹配的名称会拒绝会话操作。恢复终端时必须使用原 profile 和终端编号。

1. 用 list_jobs 和 list_containers(job) 查找运行中的 worker。两个工具共用一个管理终端。
2. connect(container) 打开独立 PTY，核对返回的 hostname、tty、cwd 和 conda_env。list_sessions 仅列本进程管理的 worker。
3. exec_command(session_id, command) 在同一个 Bash 中执行，支持多行和 heredoc。默认等待 1 秒，最多等待 30 秒。超时返回 running，远程命令继续执行。
4. write_stdin(session_id) 轮询。传 chars 可以向前台程序发送原始字符，回车用 CR，中断用 Ctrl+C。每次读取最多 131072 字符。more 为真时继续读取。每个会话缓存最新 262144 字符，dropped_chars 表示未读内容被覆盖的字符数。标准输出和错误共用 PTY，保留 ANSI 控制符。
5. idle 时检查 exit_code。长服务保持前台运行，另开会话调试。空闲时的后台输出不会收集。disconnected 表示连接已丢失，先检查远程状态，避免重复执行。
6. close 结束当前终端。disconnect 保留终端，记下 profile、terminal_id 和容器名。正常退出 MCP 时管理终端会关闭，worker 按策略处理。远程平台可能回收空闲终端。
7. attach(container, terminal_id) 会发送探测命令，只用于本人创建且确认停在 Bash 提示符的 MCP 终端。前台任务仍在运行或状态不明时，先用原客户端查看。多人连接约定同一时间只由一人输入。

```powershell
uv run xterm.py attach TERMINAL_ID --profile lab
```

## 退出与恢复

创建时使用 `connect(container, profile="lab", policy="auto")`。当前会话可以通过 `set_policy(session_id, policy="persistent", profile="lab")` 更改退出行为。只在 MCP 正常收到退出信号并完成清理时生效，结束单轮对话不会触发清理。

| 策略 | 正常退出时的行为 |
| --- | --- |
| `auto`（默认） | 关闭空闲且没有已知 Bash 作业的终端。前台命令仍运行或上次返回提示符时 `jobs -p` 非空则分离保留 |
| `persistent` | 即使空闲也保留。适合保留环境、人工接管和服务调试 |
| `ephemeral` | 关闭仍连接的终端，包括正在运行的前台工作。仅用于可中断的临时任务 |

后台作业状态在命令结束时采样，不检测已脱离 Bash 的进程或人工在另一个客户端输入的命令。对重要任务请显式设置 `persistent`。已断线的终端不按旧编号自动删除。显式 `close` 和 `disconnect` 优先于退出策略。保留终端不能阻止平台主动回收，也不会让本地 MCP 常驻。

1. 用 `list_sessions(profile="lab")` 查看当前进程的会话。用 `list_saved(profile="lab")` 查本机其他未被占用的记录。后者不连接远程，`last_state` 仅供参考，异常退出后可能显示 `unknown`。
2. 选定记录，调用 `resume(container, terminal_id, record_id, profile="lab")`。工具不发 Shell 输入，只在 Jupyter 回放中匹配原命令标记。返回新的 session_id，沿用原策略，也可以显式指定新策略。用 `write_stdin` 空输入读完回放，注意内容可能重复或不完整。
3. 若日志过多导致标记被挤出回放、平台已回收或地址已变，恢复可能失败。不要按编号直接删除。确认原终端已停在空闲 Bash 后才考虑 `attach`。已恢复且确定不再需要的终端可用 `close` 结束。
4. 失效的记录可用 `forget_saved(terminal_id, record_id, profile="lab")` 移除。该操作不会连接或终止远程终端。

记录位于 `~/.remote-kit/sessions/`，按 profile 和终端编号隔离。本机进程通过文件锁避免重复接管。记录包含容器名、主机、策略、时间、服务地址摘要和恢复标记，不存储令牌、命令或日志。不要上传该目录。升级前的会话没有恢复记录。强制终止进程、机器断电或清理超时可能留下远端终端，不能保证 `ephemeral` 一定回收。

## Windows Terminal 只读旁观

在 worker 连接成功后调用 `observe(session_id, profile="lab")`，使用会话实际的 profile。工具在最近活动的 Windows Terminal 窗口右侧打开 42% 宽的面板，尝试将焦点切回左侧。多窗口时先激活目标窗口。每个会话最多一个活动观察流。重复调用可复用，`list_sessions` 返回 `observing`。技能默认对主 worker 开启，单独调用 MCP 的 connect 不会自动打开面板。

在右侧按 q 或 Esc 关闭，或调用 `observe(session_id, profile="lab", enabled=false)` 停止数据流。正常结束后保留画面 30 秒。旁观结束不影响远程 PTY。只显示加入后的命令、实时输出、退出码和耗时。没有历史回放、交互控制或全屏终端重建。命令和远程回显可能包含敏感信息，屏幕共享前请留意。

session.py 在解析命令边界后发布事件。observer.py 通过一次性随机票据验证本机回环连接，使用独立的有限队列。慢客户端可能丢失显示内容，面板会给出提示。viewer.py 仅接收事件，过滤终端控制字符，不加载远程配置。运行 `uv run python -m unittest test_observer` 可离线测试。未来可替换 launch_windows 以适配其他本地终端，当前未实现 macOS 或 Linux 启动器。

## 本机维护

在仓库的 `mcp/remote-pty` 目录运行 `uv sync --locked` 恢复环境。用 `codex mcp get remote-pty` 核对注册，`codex mcp remove remote-pty` 取消注册。重新注册可在仓库的 `mcp/remote-pty` 目录运行以下命令。

```powershell
codex mcp add remote-pty -- "$PWD\.venv\Scripts\python.exe" "$PWD\server.py"
```

`uv run smoke.py WORKER_NAME PROFILE` 使用真实的 MCP stdio 客户端和两个新 worker PTY 测试隔离、交互、中断、分页、中文、多行命令和重新连接。只对有权限的运行中 worker 执行。

`uv run smoke_lifecycle.py WORKER_NAME PROFILE` 用两个 MCP 进程和四个独立测试终端验证退出策略、目录保留和前台任务恢复。升级后先执行 `uv sync --locked` 安装文件锁依赖。

## 扩展

- transport.py 负责 Jupyter API、WebSocket 和进入 VTraining worker。首次进入等待以 # 或 $ 结束的提示符。
- session.py 定义 PTY 协议和 Bash 命令边界。依赖 Bash、base64 和可用的 PROMPT_COMMAND。保留 __mcp_* 变量及函数名。命令上限 64 KiB。输入输出是文本流，没有全屏终端画面重建。
- server.py 提供工具、会话注册和生命周期。添加 SSH 时实现 PTY 的 send、read、ping、detach、terminate 和 name，新增 SSH 连接入口并复用 Session。SSH 需独立处理主机密钥校验、认证与目标验证。普通 SSH 断开后不保证 Shell 留存，可用 tmux 实现重连。VTraining 任务查询仅适用于该平台。
