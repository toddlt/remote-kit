---
name: remote-use
description: 通过 remote-pty MCP 在 Windows 分屏中连接 SSH（人工认证、自动交接），或按 Jupyter profile 查询 VTraining 任务和容器，连接、复用和共享远程终端。支持 v list、v show、v exec、worker 日志、xpu-smi 和 SGLang 调试。不适用于本地 Docker 或普通 Jupyter 笔记本。
---

## 连接方式

本技能只通过 `remote-pty` MCP 服务操作远程终端。按服务名发现工具，区分该服务的 `exec_command`、`write_stdin` 和同名本地工具。SSH 与 VTraining 的目标选择和恢复工具独立。

用户的手动终端客户端仅供本人使用。不要通过本地命令、脚本或直接请求 Jupyter API 代替 MCP，也不要读取或展示凭据。

如果工具没有加载，先重新检查可用工具。仍不可用时说明缺少的服务或工具，提示用户用 `/mcp` 查看状态，必要时重新启动 Codex。区分工具未加载、服务报错和远程命令失败。不要把查询失败解读为空列表。

## SSH 登录（Windows Terminal）

正常连接只让用户在右侧面板按需完成认证。提前提醒一次即可，等待期间无需播报中间状态、询问面板内容或让用户回来确认。交接失败只说明一次工具返回的具体原因，停止轮询。不要索取登录日志，不要要求用户反复按键、清空输入或启动 Bash。空白面板不能证明 Shell 就绪。旁观失败先核实 SSH 状态，禁止自动重连。

- 用户要求 SSH 时先用 `ssh_list()` 核对已有宿主。当前进程已接入用 `ssh_status(session_id)`。需要继续已分离的已认证连接时用 `ssh_resume(session_id)`。不要用 Jupyter 的 profile、attach 或 resume 工具接入 SSH。
- 新连接只调用一次 `ssh_connect(target, policy="auto")`。目标是本机连接名、OpenSSH 别名或 user@host。用户要求保留时用 persistent。默认登录后自动交接，仅在登录提示出现时让用户在右侧自行处理，无需额外按键。所有目标默认使用普通 SSH 交互登录，不追加远程命令。禁止远程命令或 exec 无 TTY 时仍用默认 auto。仅需人工选择资产、特殊提示符或已有自定义 LocalCommand 时按需使用 handoff="manual"，让用户到最终主机的空闲 Bash 提示符按 Ctrl+]。仅明确需要且目标支持远程命令 PTY 时用 handoff="exec"。不要索取、记录、转发密码或 OTP，也不要模拟交接键。
- 默认 ssh_connect 内部等待最多 30 秒，就绪或遇到问题立即返回。仅在返回 waiting_auth（登录未确认）、authenticated（SSH 认证成功，尚未验证 Shell）或 verifying（正在验证）时使用 `ssh_status(session_id, wait_ms=30000)` 继续等待。连续两次长等待后仍无变化时停止调用并简短报告。只在用户反馈有进展后再查。
- handoff_required 表示未收到就绪信号或缺少 TTY，handoff_paused 表示验证失败。按 reason 区分终端收发、Bash、TTY、依赖和命令通道。已进入验证时不要误报为未收到 Shell 就绪信号。两者都禁止执行命令。会话记录存在不能证明底层 SSH 仍可用，不要声称连接已保留。旧宿主不会加载新版交接逻辑。不要主动发送探测或模拟按键。只有明确使用 manual 模式且已到达空闲 Bash 时才提示一次 Ctrl+]。用户明确要求取消才 close。收到 idle 后先核对 hostname、user、tty 和初始 cwd，目标明确就直接继续原任务。再次要求密码或 OTP 时停止自动输入。
- 用返回的 session_id 和完整 profile（含 ssh: 前缀）按下文 Bash 规则执行命令。交接后原面板自动转为只读，按 q、Esc 或关闭面板仅停止旁观。空闲 30 秒自动收起。用户要求重新旁观时调用 `observe(session_id, profile=P, enabled=true)`，要求收起时用 enabled=false，P 为本次 SSH 返回的 profile。不要因此重复登录、分离或结束会话。分离时用 disconnect，明确结束才 close。不要承诺跨断网或重启恢复。

## VTraining 的 profile 选择

用 `list_profiles()` 查看可用名称和默认值。用户指定的名称优先，连续操作沿用已核实的目标，新任务未指定时用默认值。不要修改全局默认值。下文 P 表示选定的名称。所有工具调用除 `list_profiles()` 外都要显式传入同一个 `profile` 参数，包括查询、连接、执行、轮询、恢复和关闭。

例如用户指定 lab 时，先用 `list_jobs(profile="lab")`，再对每个运行中任务用 `list_containers(job=任务名, profile="lab")`。逐次核对响应中的 `profile`，报告结果时注明生效名称。若名称不存在、返回不匹配或缺失，停止该目标的操作，不得改查默认环境。若缺少 `list_profiles` 或参数定义没有 `profile`，提示重新启动 Codex 加载新版服务。

会话匹配必须同时核对 profile 和完整容器名。不同 profile 的终端编号可以相同，旁观、分离和恢复时同时记录并告知 profile、容器名和终端编号。

## 选择 VTraining 目标并复用会话

- 查任务用 `list_jobs(profile=P)`。查运行中的容器时，对相关运行中任务调用 `list_containers(job, profile=P)`，按 worker 状态筛选。只查清单无需进入容器。
- 容器内操作先看 `list_sessions(profile=P)`，复用目标匹配、空闲且没有未读输出的会话。它只列出当前 MCP 进程管理的会话。任务名、完整容器名、会话 ID 和终端 ID 各有不同用途。
- 新建连接用 `connect(container, profile=P)`，传完整运行中容器名。目标有歧义时先查清单，仍无法确定就询问用户。核对返回的容器、主机、工作目录和环境。后续调用使用 `session_id`。同一容器需要同时运行服务和检查日志时另开一个会话。
- Shell 会保留目录和环境变量。连续调试时复用，切换任务时核对当前状态。不要打断其他工作或读取无关会话的输出。

## VTraining 的退出策略与跨进程恢复

- 新会话默认 `policy="auto"`。正常退出 MCP 时回收空闲终端，保留运行中或上次命令结束时 Bash 仍有后台作业的终端。用户明确要求临时会话随退出销毁才使用 `ephemeral`，它也会终止前台工作。
- 服务、人工接管、跨天调试或指定保留的环境使用 `persistent`。已有会话可调用 `set_policy(session_id, policy="persistent", profile=P)`，无需重连。切勿用 `close` 覆盖用户的保留意图。
- 用户要求继续上次工作时先查当前会话，再用 `list_saved(profile=P)` 查本机未占用的记录。核对容器和编号，按 `resume(container, terminal_id, record_id, profile=P)` 恢复。记录不是实时状态。核对新 session_id、status 和 unread_chars，使用空输入轮询回放，可能重复或缺失部分输出。不要重跑原命令。
- 恢复失败时先核实状态，不要对未知终端写入或删除。仅对确认已失效或明确要求移除的记录用 `forget_saved(terminal_id, record_id, profile=P)`，只清本地记录。要关闭保留的远程会话，先验证恢复成功再按用户意图调用 `close`。

## VTraining 的Windows Terminal 自动旁观

在本机 Windows Terminal 中，默认对本次操作的主 worker 自动分屏。仅查任务或容器清单、用户要求不分屏、或环境不支持时跳过。连接、恢复或复用会话后，在第一条业务命令前调用 `observe(session_id, profile=P)`，已显示 `observing=true` 的会话直接复用。多个 worker 时按用户指定选择旁观目标，避免反复拆分窗口。用户关闭面板后不要在本次任务中自动重开。

面板仅展示连接后的命令和输出。用户可在面板按 q 或 Esc 退出，或要求调用 `observe(session_id, profile=P, enabled=false)` 停止旁观，不影响远程工作。不要在命令或输出中暴露秘密。面板启动失败时说明情况，继续独立工作。若用户明确要求等看到画面再操作，则先等用户确认。不要为旁观再建远程连接。

## 通用 Bash 执行规则

直接把 Bash 命令或多行脚本交给 `exec_command(session_id, command, profile=P)`。例如查看卡占用时传 `xpu-smi`。保留 `PROMPT_COMMAND` 和 `__mcp_*` 给服务使用。限制日志范围，避免输出凭据。

- `status=running` 表示命令仍在执行。用 `write_stdin(session_id, chars="", profile=P)` 轮询，按需设置 `yield_time_ms`，最长等待 30 秒。等待返回后不要重复启动命令。
- 交互程序需要输入时用同一工具发送字符，回车用 `\r`，中断用 `\u0003`。仅在确实需要中断目标前台任务时发送。
- `more=true` 时继续读完输出，即使状态已经是 `idle`。检查最终 `exit_code` 和 `dropped_chars`，如有丢失应说明结果不完整。长服务保持前台运行，空闲时的后台输出不会被收集。
- `disconnected` 或传输异常时执行结果可能未知。先通过独立会话核查远程状态，再决定是否重试有副作用的操作。

## VTraining 的共享和结束

只读旁观无需手动加入。用户要求手动接管时，告知 profile、完整容器名和 `terminal_id`，停止写入并保留会话。

完成一次性任务后用 `close(session_id, profile=P)` 关闭自己新建且不再需要的空闲会话，先核对没有后台作业。保留用户已有会话和需要继续运行的任务。要分离时用 `disconnect(session_id, profile=P)`，记录并告知容器名及 `terminal_id`。

仅在确认原 MCP 终端已停在空闲 Bash 提示符时使用 `attach(container, terminal_id, profile=P)`，它会写入验证命令。恢复后使用新返回的 `session_id`。对前台任务或状态不明的终端，不要盲目接入。
