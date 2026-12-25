---
name: remote-use
description: 通过 remote-pty MCP 在 Windows 使用本地 ttyd 连接 SSH、relay、jump 等交互式命令，或按 Jupyter profile 查询 VTraining 任务和容器，连接、复用和共享远程终端。支持 v list、v show、v exec、worker 日志、xpu-smi 和 SGLang 调试。不适用于本地 Docker 或普通 Jupyter 笔记本。
---

## 连接方式

本技能只通过 `remote-pty` MCP 服务操作远程终端。按服务名发现工具，区分该服务的 `exec_command`、`write_stdin` 和同名本地工具。Windows 上的 SSH 和本地 CLI 走 ttyd，VTraining 走 Jupyter。

用户的手动终端客户端仅供本人使用。不要通过本地命令、脚本或直接请求 Jupyter API 代替 MCP，也不要读取或展示凭据。

如果工具没有加载，先重新检查可用工具。仍不可用时说明缺少的服务或工具，提示用户用 `/mcp` 查看状态，必要时重新启动 Codex。区分工具未加载、服务报错和远程命令失败。不要把查询失败解读为空列表。

## SSH 和本地 ttyd（Windows）

- 用户要求 SSH 或已配置的交互 CLI 时先调用 `ttyd_list()`。目标是 OpenSSH 别名、user@host 或可信本地配置名。已接入的会话用 `ttyd_status(session_id)`。已分离且 ready 的会话用 `ttyd_resume(session_id)`，若其他 MCP 持有租约，不要抢占。不要使用 Jupyter 的 attach、resume、list_profiles。
- 新连接只调用一次 `ttyd_connect(target, policy="auto")`。不要手动启动 ttyd 或打开浏览器。用户要求保留时选 persistent。提醒用户只在右侧面板处理指纹确认、口令和 OTP。不要索取登录内容、转发凭据或模拟交接键。普通 SSH 默认自动交接。菜单、特殊提示符和自定义 LocalCommand 用手动模式 handoff="manual"，配置的非 SSH CLI 默认手动。仅在手动模式且用户已到达最终空闲 Bash 时提示一次 Ctrl+]。
- 仅在 waiting_auth、authenticated、verifying 时用 `ttyd_status(session_id, wait_ms=30000)` 继续等待。两次长等待仍无进展就停止并简短报告。handoff_required、paused 或 failed 时只报告一次 reason 中的实际阶段与结果，禁止写入或自动重连。不要猜测目标不符，不要要求用户粘贴登录日志。human 表示用户拥有输入权，不要干预。
- 收到 idle 后核对 hostname、user、tty、cwd 和目标。延用返回的 session_id 和完整 profile（包括 ttyd: 前缀），按下文通用 Bash 规则执行。旁观面板自动打开，重新打开用 `observe`，明确要求增加面板才用 `ttyd_watch`。停止全部旁观用 `observe(enabled=false)`。旁观不建立新的远程连接。
- 用户要求自己输入时在空闲且无未读输出时用 `ttyd_takeover(session_id, profile)`。交还由用户在空闲 Bash 按 Ctrl+]，之后重新检查状态。不要打断前台命令。按用户意图 set_policy、disconnect 保留、close 结束。接回依赖旧 Broker 和上游连接仍存活，不能从进程记录推断终端可用。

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

## VTraining 的 Windows Terminal 自动旁观

在本机 Windows Terminal 中，默认对本次操作的主 worker 自动分屏。仅查任务或容器清单、用户要求不分屏、或环境不支持时跳过。连接、恢复或复用会话后，在第一条业务命令前调用 `observe(session_id, profile=P)`，已显示 `observing=true` 的会话直接复用。多个 worker 时按用户指定选择旁观目标，避免反复拆分窗口。用户关闭面板后不要在本次任务中自动重开。

面板仅展示连接后的命令和输出。用户可在面板按 q 或 Esc 退出，或要求调用 `observe(session_id, profile=P, enabled=false)` 停止旁观，不影响远程工作。不要在命令或输出中暴露秘密。面板启动失败时说明情况，继续独立工作。若用户明确要求等看到画面再操作，则先等用户确认。不要为旁观再建远程连接。

## 通用 Bash 执行规则

直接把 Bash 命令或多行脚本交给 `exec_command(session_id, command, profile=P)`。例如查看卡占用时传 `xpu-smi`。保留 `__mcp_*` 给服务使用。Jupyter 还需保留 `PROMPT_COMMAND`。限制日志范围，避免输出凭据。

- `status=running` 表示命令仍在执行。用 `write_stdin(session_id, chars="", profile=P)` 轮询，按需设置 `yield_time_ms`，最长等待 30 秒。等待返回后不要重复启动命令。
- 交互程序需要输入时用同一工具发送字符，回车用 `\r`，中断用 `\u0003`。仅在确实需要中断目标前台任务时发送。
- `more=true` 时继续读完输出，即使状态已经是 `idle`。检查最终 `exit_code` 和 `dropped_chars`，如有丢失应说明结果不完整。长服务保持前台运行，空闲时的后台输出不会被收集。
- `disconnected` 或传输异常时执行结果可能未知。先通过独立会话核查远程状态，再决定是否重试有副作用的操作。

## VTraining 的共享和结束

只读旁观无需手动加入。用户要求手动接管时，告知 profile、完整容器名和 `terminal_id`，停止写入并保留会话。

完成一次性任务后用 `close(session_id, profile=P)` 关闭自己新建且不再需要的空闲会话，先核对没有后台作业。保留用户已有会话和需要继续运行的任务。要分离时用 `disconnect(session_id, profile=P)`，记录并告知容器名及 `terminal_id`。

仅在确认原 MCP 终端已停在空闲 Bash 提示符时使用 `attach(container, terminal_id, profile=P)`，它会写入验证命令。恢复后使用新返回的 `session_id`。对前台任务或状态不明的终端，不要盲目接入。
