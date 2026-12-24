# Windows SSH 与人工认证

## 使用场景

在本机 Windows Terminal 中运行 Codex。目标须允许系统 OpenSSH 分配交互式 PTY，登录后提供 Bash、tty、hostname、whoami 和 base64。密码、OTP、密钥解锁、主机密钥确认或资产选择全程由用户在右侧面板完成。使用前核对主机指纹，遇到主机密钥变化先停止并核实。

1. 在仓库的 `mcp/remote-pty` 下运行 `uv sync --locked` 并重启 Codex。已有 OpenSSH 别名可以直接使用，端口、IdentityFile 和 ProxyJump 交由 `~/.ssh/config` 管理。
2. 对 Agent 说「用 SSH 连接 dev，登录后检查磁盘空间」。右侧 Windows Terminal 面板启动无窗口的 SSH 宿主。确认目标正确，按命令行提示完成登录。只在右侧输入密码和 OTP。
3. 默认自动交接，无需额外按键。登录成功并识别到空闲 Shell 提示符后，面板显示 `Checking remote Bash and target...`，验证通过即转入只读。面板空白时无需按键。不要在密码提示、菜单或程序运行期间交接。自动交接不发送清行控制键。仅在人工交接模式或手动重试时使用 Ctrl+E、Ctrl+U 清理未提交的输入。
4. 面板切换至只读后，Agent 核对主机、用户、工作目录和 TTY，再继续原任务。登录仅建立连接，不扩大操作授权。交接后若需要新的凭据，停止自动操作，不要通过聊天或 MCP 输入秘密。
5. 看到 **READ ONLY** 后，按 `q`、`Esc` 或直接关闭该面板都只会停止旁观。面板在前台命令结束并空闲 30 秒后自动收起。正在执行的前台命令即使没有输出也不会触发空闲计时。可以对 Agent 说「重新打开刚才的 SSH 旁观」，无需再次登录。
6. 要保留连接，请说「保留这个 SSH 等下次接回」。要结束连接，请明确说「关闭这个 SSH 会话」。关闭整个 Codex 窗口还会触发 MCP 的退出策略，和只关闭旁观面板是两件事。

登录等待上限为 10 分钟。按 `Ctrl+\` 或在交接前关闭登录面板会取消本次登录。验证期间请等到 READ ONLY 再关闭。主机密钥策略由系统 OpenSSH 与本机可信配置决定。面板会在最近活动的 Windows Terminal 窗口打开，多窗口时先确保当前窗口正确。

### 验证过程

识别提示符后，宿主先用独立的 printf 确认终端能收发，再分别检查 Bash、输入 TTY 和 base64。最后通过正式命令通道核实输出 TTY、主机、用户和目录。每步使用独立的随机标记，命令回显本身不会通过验证。SSH 使用分行的 Bash 命令组，并在解析前处理可能插入标记中的 ANSI CSI 控制序列。Jupyter 协议保持不变。

若验证失败，MCP 只报告阶段和固定原因，如终端没有响应、只有输入回显、响应不完整或命令通道未完成。仅凭缺失标记不能断定远端没有执行命令。不要重发或提供认证日志。

### 没有完成交接时

- 看到 `Checking remote Bash and target...` 表示已进入验证阶段。它不能证明已经进入最终目标的 Shell。OTP 提示由 OpenSSH 与服务端的认证流程决定。仅凭 VS Code 有连接，无法确认本次 SSH 是否复用连接或免于二次认证。
- `waiting_auth` 表示登录尚未确认，`authenticated` 表示OpenSSH 已认证，目标 Shell 仍待验证，`verifying` 表示正在验证。只有验证通过并返回 `idle` 才能执行新命令。
- `handoff_required` 会同步给 Agent 和面板。默认登录认证后 15 秒未匹配提示符会提示等待，仍会监听后续提示符。exec 模式下缺少 TTY 时无法交接，宿主记录不代表有可复用的终端。
- `handoff_paused` 表示验证未通过。Agent 停止轮询并报告固定原因。未收到探测标记无法判断 Bash 是否执行过命令。不要向空白面板反复发送按键。若已在最终主机的空闲 Bash 中解决问题，可按 Ctrl+] 手动重试。主机或用户不符时先核实目标。
- 出现 `Bash verified` 后，旁观面板初始化失败不会主动终止已验证的连接。让 Agent 用 `ssh_status` 查看状态，再按需调用 `observe`。如果 SSH 进程本身已退出，无法在原进程重试。

## 可选的本机连接配置

可以直接给出 OpenSSH 别名或 `user@host`。需要固定目标校验时，在本机 `~/.remote-kit/config.toml` 添加以下内容，不要将它提交到仓库。

```toml
[connections.dev]
type = "ssh"
host = "dev-linux"
auth = "interactive"
handoff = "auto"
expected_host = "dev-linux.example.org"
expected_user = "developer"
```

`host` 对应本机 OpenSSH 目标，`expected_host` 与 `expected_user` 可选，分别精确匹配远端 hostname 和 whoami。通过堡垒机选择具体资产时，填最终主机的信息。别名与实际主机名可能不同，不配置期望值时需要核对返回的信息。SSH 连接配置与 VTraining 的 `~/.vtrainrc.json` 分开。

### SSH 交接方式

**auto（默认）** 对所有别名使用普通 OpenSSH 交互登录，不附加远程命令。某些网关即使收到 `-tt`，也只为普通 Shell 分配 PTY。无需为这类网关单独配置别名。Windows OpenSSH 在认证后通过本地 LocalCommand 输出一次随机标记。宿主仅在标记之后识别常见的 `user@host:~$ `、`[user@host dir]# ` 等提示符，允许前置虚拟环境名。提示符稳定半秒且无新输入后，宿主才启动验证。认证前的提示符、单独的 $ 或 # 都不会触发自动验证。

提示符识别是启发式判断，不能验证主机身份。宿主会独立验证 Bash、TTY、依赖、主机、用户和目录。可通过 expected_host 和 expected_user 限制目标。默认模式会覆盖本机 SSH 的 LocalCommand，用于发送固定的本地 echo 标记。已有自定义 LocalCommand、登录菜单可能显示类似 Shell 的文字、或目标提示符不受支持时，请选 manual。普通登录保留目标自己的 Shell 初始化环境。

**exec（显式选择）** 使用 OpenSSH 的远程命令核对交互 TTY，再启动交互 Bash。通过 Bash 进程替换提供临时 --rcfile，按顺序加载 /etc/profile 和首个可读的 ~/.bash_profile、~/.bash_login、~/.profile。随后清除 PROMPT_COMMAND 并直接输出本次连接的随机就绪标记，避免启动脚本重设提示符钩子导致交接失效。该方式依赖 Bash 进程替换，未设置 login_shell 标志，依赖该标志的初始化逻辑可能与普通登录不同。只有收到匹配的标记或用户明确手动交接，工具才发送验证命令。密码提示、欢迎语和普通提示符均不会触发探测。

**manual（人工交接）** 对于堡垒机菜单或需要手动选择 Shell 的目标，使用 `ssh_connect(target="dev", handoff="manual")` 或在连接配置中设置 `handoff = "manual"`。手动模式不追加远程启动命令。交接策略与控制退出行为的 policy 独立。

## 设计决策

```text
Windows Terminal 登录面板  ←→  匿名管道（仅认证期间）
                                      │
Codex ── MCP ── 命名管道 ──→ 后台 SSH Host ── ConPTY ── ssh.exe
                             Session  │
                             Observer └──→ 只读面板（可随时关闭或重新打开）
```

- `ssh_pane.py` 创建无窗口子进程 `ssh_host.py`，通过继承的匿名管道传递键盘输入与登录提示。MCP 不解析密码提示，不转发认证输入，不收集认证输出。登录期间可查询状态或取消。后台程序不得代替用户按交接键。
- 触发交接后先在宿主内部执行固定探测。只有在 Bash 帧校验、TTY 与配置检查通过后才允许执行命令。未完成或失败不向 Agent 传回认证内容。认证阶段发生错误时请查看右侧面板。
- 交接后关闭匿名管道，原面板通过一次性票据订阅只读事件流。重新旁观时复用同一个后台宿主与命令缓冲，仅展示加入后的事件。交接后的命令和输出可以被 Agent 读取。不要在命令中携带凭据。当前不支持自动向用户交回 sudo 等二次认证的输入权。
- 本机 MCP 与宿主属于同一受信任 Windows 用户。隔离针对工具协议及意外记录，不能防御有本机同账户任意代码执行权限的恶意程序。本机 SSH 配置及其中的代理命令也必须可信。
- 首版只覆盖 Windows Terminal。原生 SSH 会话无法从另一条普通 SSH 连接恢复。保留会话依赖原宿主、网络和远端超时策略，不能保证跨重启或断网恢复。macOS PTY 与 Ghostty 仍待适配。

## MCP 工具和生命周期

以下为工具调用示意，日常只需与 Agent 对话。

| 工具 | 行为 |
| --- | --- |
| `ssh_connect(target="dev", policy="auto")` | 启动后默认最多等 30 秒，就绪或异常提前返回。wait_ms=0 立即返回 |
| `ssh_status(session_id, wait_ms=30000)` | 在 waiting_auth、authenticated 或 verifying 时最多等指定时间，单次上限 30 秒。交接后返回当前任务状态和交接时记录的主机、用户、目录、TTY |
| `ssh_list()` | 查看本机宿主，attached_here 表示当前 MCP 持有连接。ready 表示已完成认证交接，仍需查实际任务状态 |
| `ssh_resume(session_id)` | 接回已经分离的宿主，沿用同一个 SSH session_id。若另一进程仍持有连接，拒绝接管 |

后续调用 `exec_command`、`write_stdin`、`set_policy`、`observe`、`disconnect`、`close` 时使用返回的 session_id 和 profile，例如 `ssh:dev`。SSH 与 Jupyter 的 profile 列表和恢复工具分开。复用会话时请用 `pwd` 查看最新工作目录。`observe(session_id, profile="ssh:dev", enabled=false)` 收起面板。传 `enabled=true` 可重新打开。已分离时先 `ssh_resume`。

认证阶段结束 MCP 会取消等待。已接入的宿主在本地命令通道断开时应用策略。auto 检查前台命令和上次 Bash 后台作业状态，空闲时回收。persistent 保留，ephemeral 结束。显式 disconnect 释放控制权并收起旁观，close 结束宿主和 SSH 进程。交接成功后若 120 秒内没有任何 MCP 接入，宿主会自行退出，避免遗留无人接管的连接。断线后先核查远端状态，不能保证远端子进程全部终止。

宿主在 `~/.remote-kit/ssh/` 保存连接描述与 Windows DPAPI 保护的本机通信密钥。它用于命名管道双向认证，与 SSH 凭据无关。内部消息只传 JSON。登录前没有可执行命令的管道。宿主异常退出可能留下本地描述文件，列表会跳过已退出的进程。不要同步该目录。

## 测试边界

在 Windows 的 `mcp/remote-pty` 目录中运行以下命令。

```powershell
uv run --locked python -m unittest discover -v
uv run --locked --with asyncssh python smoke_ssh.py
# 重建连接并组合不同终端宽度、提示符、分片与连续命令
uv run --locked --with asyncssh python smoke_ssh.py --loop 20
# 额外打开真实 Windows Terminal 分屏，约需 40 秒
uv run --locked --with asyncssh python smoke_ssh.py --panes
```

单元测试覆盖目标校验、交接前拒绝写入、命名管道互斥、策略和跨 MCP 进程恢复。回环测试使用临时主机密钥、独立的 OpenSSH 配置和两次随机生成的不回显提示，服务端先验证支持 exec 的情况，再模拟仅对普通 Shell 分配 PTY 的网关，先复现 exec 无 TTY，再用同一个网关验证默认交接。本机 Git Bash 在隔离启动配置下实际执行验证和测试命令。需要安装 Git for Windows。测试不会登录真实主机，不会修改用户的 known_hosts。可选的 `--panes` 使用本机测试专用输入，依次验证面板自动收起、后台执行、分离恢复、重新旁观和手动停止，不需要输入凭据。

接入实际环境时，还需手动核验 Windows Terminal 焦点、Ctrl+]、企业认证和实际 Bash 提示符。可先测试 hostname、pwd 和一条无副作用的命令，再测试 disconnect 和 ssh_resume。ConPTY 可能改变换行与控制序列，首版不适合二进制文件传输或全屏程序。
