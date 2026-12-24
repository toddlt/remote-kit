# Windows SSH 与人工认证

## 使用场景

在本机 Windows Terminal 中运行 Codex。目标须允许系统 OpenSSH 分配交互式 PTY，登录后提供 Bash、tty、hostname、whoami 和 base64。密码、OTP、密钥解锁、主机密钥确认或资产选择全程由用户在右侧面板完成。使用前核对主机指纹，遇到主机密钥变化先停止并核实。

1. 在仓库的 `mcp/remote-pty` 下运行 `uv sync --locked` 并重启 Codex。已有 OpenSSH 别名可以直接使用，端口、IdentityFile 和 ProxyJump 交由 `~/.ssh/config` 管理。
2. 对 Agent 说「用 SSH 连接 dev，登录后检查磁盘空间」。右侧 Windows Terminal 面板由本机独立进程启动。确认目标正确，按命令行提示完成登录。只在右侧输入密码和 OTP。
3. 确认已进入最终主机的 Bash 空闲提示符，当前行没有未提交的输入，再按 **Ctrl+]**。不要在密码提示、菜单、尚在执行的程序或嵌套登录过程中交接。
4. 面板切换至只读后，Agent 核对主机、用户、工作目录和 TTY，再继续原任务。登录仅建立连接，不扩大操作授权。交接后若需要新的凭据，停止自动操作，不要通过聊天或 MCP 输入秘密。
5. 要结束连接，请说「关闭这个 SSH 会话」。要保留时请说「保留这个 SSH 等下次接回」，并保持右侧宿主面板存活。**关闭宿主面板会断开 SSH**。这与可单独关闭的 Jupyter Observer 有区别。

登录等待上限为 10 分钟。按 `Ctrl+\` 取消登录，交接后同一快捷键会结束该 SSH 连接。主机密钥策略由系统 OpenSSH 与本机可信配置决定。面板会在最近活动的 Windows Terminal 窗口打开，多窗口时先确保当前窗口正确。

## 可选的本机连接配置

可以直接给出 OpenSSH 别名或 `user@host`。需要固定目标校验时，在本机 `~/.remote-kit/config.toml` 添加以下内容，不要将它提交到仓库。

```toml
[connections.dev]
type = "ssh"
host = "dev-linux"
auth = "interactive"
expected_host = "dev-linux.example.org"
expected_user = "developer"
```

`host` 对应本机 OpenSSH 目标，`expected_host` 与 `expected_user` 可选，分别精确匹配远端 hostname 和 whoami。通过堡垒机选择具体资产时，填最终主机的信息。别名与实际主机名可能不同，不配置期望值时需要核对返回的信息。SSH 连接配置与 VTraining 的 `~/.vtrainrc.json` 分开。

## 设计决策

```text
Codex ── stdio ── MCP                    Windows Terminal 右侧
                   │                       用户键盘与认证提示
                   │                               │
                   │                      独立 SSH 宿主进程
                   │                               │
                   └── 交接后建立本机命令通道 ── Session / Observer
                                                   │
                                             ConPTY + ssh.exe
                                                   │
                                              目标 Bash PTY
```

- 人工阶段只在面板和 ConPTY 间转发。MCP 不解析密码提示，不转发认证输入，不收集认证输出。登录期间可查询状态或取消。后台程序不得代替用户按交接键。
- 按键交接后先在宿主内部执行固定探测。只有在 Bash 帧校验、TTY 与配置检查通过后才允许执行命令。未完成或失败不向 Agent 传回认证内容。认证阶段发生错误时请查看右侧面板。
- 交接后复用现有 Bash 命令帧、输出缓冲、Observer 事件与策略。交接后的命令和输出可以被 Agent 读取。不要在命令中携带凭据。当前不支持自动向用户交回 sudo 等二次认证的输入权。
- 本机 MCP 与宿主属于同一受信任 Windows 用户。隔离针对工具协议及意外记录，不能防御有本机同账户任意代码执行权限的恶意程序。本机 SSH 配置及其中的代理命令也必须可信。
- 首版只覆盖 Windows Terminal。原生 SSH 会话无法从另一条普通 SSH 连接恢复。保留会话依赖原宿主、网络和远端超时策略，不能保证跨重启或断网恢复。后续可以将显示面板和宿主再拆开，另行适配 macOS PTY 与 Ghostty。

## MCP 工具和生命周期

以下为工具调用示意，日常只需与 Agent 对话。

| 工具 | 行为 |
| --- | --- |
| `ssh_connect(target="dev", policy="auto")` | 启动宿主，返回 session_id、目标和状态。不会替用户登录 |
| `ssh_status(session_id, wait_ms=5000)` | 在 waiting_auth 或 verifying 时最多等指定时间，单次上限 30 秒。交接后返回当前任务状态和交接时记录的主机、用户、目录、TTY |
| `ssh_list()` | 查看本机宿主，attached_here 表示当前 MCP 持有连接。ready 表示已完成认证交接，仍需查实际任务状态 |
| `ssh_resume(session_id)` | 接回已经分离的宿主，沿用同一个 SSH session_id。若另一进程仍持有连接，拒绝接管 |

后续调用 `exec_command`、`write_stdin`、`set_policy`、`observe`、`disconnect`、`close` 时使用返回的 session_id 和 profile，例如 `ssh:dev`。SSH 与 Jupyter 的 profile 列表和恢复工具分开。复用会话时请用 `pwd` 查看最新工作目录。`observe(enabled=false)` 只停止展示后续事件，不关闭面板。

认证阶段结束 MCP 会取消等待。已接入的宿主在本地命令通道断开时应用策略。auto 检查前台命令和上次 Bash 后台作业状态，空闲时回收。persistent 保留，ephemeral 结束。显式 disconnect 只释放控制权，close 结束宿主和 SSH 进程。断线后先核查远端状态，不能保证远端子进程全部终止。

宿主在 `~/.remote-kit/ssh/` 保存连接描述与 Windows DPAPI 保护的本机通信密钥。它用于命名管道双向认证，与 SSH 凭据无关。内部消息只传 JSON。登录前没有可执行命令的管道。异常关窗可能留下本地描述文件，列表会跳过已退出的进程。不要同步该目录。

## 测试边界

在 Windows 的 `mcp/remote-pty` 目录中运行以下命令。

```powershell
uv run --locked python -m unittest discover -v
uv run --locked --with asyncssh python smoke_ssh.py
```

单元测试覆盖目标校验、交接前拒绝写入、命名管道互斥、策略和跨 MCP 进程恢复。回环测试使用临时主机密钥、独立的 OpenSSH 配置和两次随机生成的不回显提示，服务端只模拟 Bash 帧响应，不执行输入。测试不会登录真实主机，不会修改用户的 known_hosts。

接入实际环境时，还需手动核验 Windows Terminal 焦点、Ctrl+]、企业认证和实际 Bash 提示符。可先测试 hostname、pwd 和一条无副作用的命令，再测试 disconnect 和 ssh_resume。ConPTY 可能改变换行与控制序列，首版不适合二进制文件传输或全屏程序。
