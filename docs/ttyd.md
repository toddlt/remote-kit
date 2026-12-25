# 本地 ttyd 与共享终端

Windows 上运行 Codex、Windows Terminal、OpenSSH 和 ttyd。目标需要交互式 Bash、base64、hostname、whoami、pwd 和 tty。无需在远端安装服务。已通过本机回环验证，企业堡垒机、relay 和 jump 仍需分别验证。

## 使用

安装 README 中的 MCP 和技能。安装 ttyd 后，在新终端用 `Get-Command ttyd.exe` 确认 PATH 已生效。MCP 只从进程继承的 PATH 查找 ttyd.exe。在仓库运行 `uv sync --locked --project mcp/remote-pty`，重启 Codex。只用 ttyd 不需要 Jupyter 凭据。

1. 说「用 SSH 连接 dev，检查磁盘空间」。使用本机 OpenSSH 别名。Remote Kit 自己启动 ttyd，Windows 下显式指定工作目录。不要额外启动 ttyd 或在浏览器里登录。
2. 在右侧面板核对主机指纹，按需输入密码、OTP。默认使用普通 SSH Shell 请求。OpenSSH 的本地 LocalCommand 在认证后打印本次随机标记，随后识别常见的 user@host:~$ 或 [user@host dir]# 提示符。稳定半秒后逐项核对终端收发、Bash、输入 TTY、base64、主机、用户和目录，最后走正式命令通道检查输出 TTY。提示符识别有局限，遇到菜单、特殊提示符或自定义 LocalCommand 应选手动交接。
3. 提示 READ ONLY 后，Agent 获得输入权。旁观显示命令、输出及退出状态，可按 q 或 Esc 关闭。空闲 30 秒自动收起。说「重新打开旁观」或「再开一个旁观面板」。多个旁观者各有独立队列，较慢的面板可能跳过输出。
4. 说「让我接管」。只在 Agent 空闲且没有未读输出时接管，旧旁观会收起。人工面板和 Agent 使用同一个 PTY。人工期间的原始输入输出不发给 MCP 和旁观者。结束后在原目标空闲 Bash 提示符按 Ctrl+]，验证通过后面板重新变为只读。关闭人工接管面板会暂停 Agent 输入，可以重新请求接管。关闭初次认证面板会取消本次连接。
5. 说「分离并保留连接」或「关闭连接」。正常退出 MCP 时，auto 回收 Agent 空闲且没有已知后台作业的会话，persistent 保留已交接的连接，ephemeral 结束连接。初次登录尚未完成时退出 MCP 会取消登录。关闭旁观面板与关闭连接相互独立。

## 人工接管时的行编辑

从已验证的空闲 Bash 接管时，Broker 会发送一次 Ctrl+L 请求重绘提示符，不会提交命令。可以继续使用 Ctrl+L 或 clear 清屏，Backspace 退格，方向键移动，Delete 向前删除。具体按键绑定由目标 Shell 决定。

面板自动将当前行列数经 ttyd 同步到 PTY，拖动分隔条后也会更新。交还时恢复 Agent 使用的 160 列、40 行，再验证目标。旧 Broker 不会热更新，已有会话保留原行为。

## 可选配置

在本机 `~/.remote-kit/config.toml` 中定义可信的本地程序和参数。不要在参数中放口令或令牌。没有配置时直接使用 OpenSSH 别名，无需按目标创建配置。

```toml
[connections.lab]
type = "ttyd"
command = ["ssh", "dev"]
expected_user = "alice"
# expected_host = "dev.example.org"

[connections.relay]
type = "ttyd"
command = ["relay"]
handoff = "manual"

[connections.jump]
type = "ttyd"
command = ["jump"]
handoff = "manual"
```

简单的 ssh 别名支持 auto。其他本地命令默认 manual，用户完成选机和认证后在最终空闲 Bash 按 Ctrl+]。工具不会代替用户选择资产。expected_user 和 expected_host 精确匹配 whoami 和 hostname 的结果。在本地信任域内保护配置文件，配置中的程序以当前用户权限运行。

## 与 Jupyter 的区别

Jupyter 服务端管理具名终端，客户端可以通过终端编号接回。ttyd 默认按连接创建子进程，Remote Kit 为每个会话启动一个独立 Broker，并保持一条上游 WebSocket。Agent、人工面板和旁观均通过 Broker 工作。下游面板可以关闭，已分离的 Broker 可以被新 MCP 接回。只有原 Broker、ttyd、SSH 和网络仍然存活时才可恢复。上游断线时不会自动登录或重发命令。

每个 Broker 只允许一个 MCP 持有写入租约。人工面板使用带一次性认证密钥的本地命名管道，控制权交还只能由面板触发。只读面板使用单向事件流，没有键盘写入接口。人工输入阶段没有录制或回放。登录和只读面板使用过滤后的文本。接管面板保留常用 VT 控制序列，过滤剪贴板、窗口操作和终端查询，不承诺完整的全屏应用兼容性。终端回显由 CLI 控制，避免分享登录面板截图。

ttyd 使用随机回环端口、临时认证凭据、来源检查和单客户端限制。MCP 控制通道使用命名管道，密钥通过 Windows DPAPI 保护。临时 ttyd 凭据和面板票据可能对同账户进程可见。该方案要求信任本机账户与程序。不要对外开放端口。Jupyter 使用原有传输与生命周期。

## MCP 工具

- `ttyd_list()` 查看本地 Broker。`ready` 表示已建立控制通道，实际控制权需查询状态。attached_here 仅表示当前 MCP 是否持有该连接。
- `ttyd_connect(target, policy="auto", wait_ms=30000)` 打开新连接，`ttyd_status(session_id, wait_ms=30000)` 等待。已分离的 ready 会话用 `ttyd_resume(session_id)` 接回。
- `exec_command`、`write_stdin`、`set_policy`、`observe`、`disconnect`、`close` 使用 session_id 及完整的 ttyd: 前缀 profile。观察新增面板使用 `ttyd_watch`，停止全部旁观使用 `observe(enabled=false)`。人工接管用 `ttyd_takeover`。
- 认证后仅支持 Bash 命令协议。ttyd 在命令内直接返回退出状态，不改写 PROMPT_COMMAND。执行期间会临时设置 INT trap 以处理 Ctrl+C，正常完成后恢复原设置。请保留 __mcp_* 变量。若命令异常中断导致状态未知，避免重复执行有副作用的命令。

验证失败时，reason 标明出错步骤，并区分终端断开、输入回显、起始标记缺失、结束标记缺失、非零退出码和目标比对失败。服务不把失败检查的原始终端内容交给 MCP。收到超时只表示未能确认结果，不能推断命令没有执行。

## 本地验证

在 mcp/remote-pty 目录中执行。回环测试额外需要 Git for Windows。临时 AsyncSSH 服务仅监听本机并使用临时主机密钥与随机双重认证。pywinpty 仅用于模拟服务端的 Git Bash。生产路径由 ttyd 持有 PTY。

```powershell
uv run --locked python -m unittest discover -q
uv run --locked --with asyncssh --with pywinpty python smoke_ttyd.py
uv run --locked --with asyncssh --with pywinpty python smoke_ttyd.py --readonly
uv run --locked --with asyncssh --with pywinpty python smoke_ttyd.py --panes
```

第三条在模拟目标中将 PROMPT_COMMAND 设为只读。最后一条会打开临时测试面板，不需要输入任何凭据。
