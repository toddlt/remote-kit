# Remote Kit

让 Codex 在远程容器里复用同一个交互式 Bash，会话内保留工作目录和环境变量。Windows Terminal 可以在右侧打开只读面板，实时查看命令、输出和退出码。

默认退出策略为 `auto`。正常结束 MCP 时回收空闲的 worker 终端，保留仍有工作的终端。可以直接说「保留这个会话，下次继续」或「看看上次留下的会话」。详见[退出与恢复](docs/usage.md#退出与恢复)。

- [remote-use 技能](skills/remote-use/SKILL.md) 负责选择 profile、管理会话和调用工具。
- [remote-pty MCP](mcp/remote-pty/) 通过 stdio 提供任务发现、容器连接、命令执行、交互输入和旁观工具。
- [使用与架构说明](docs/usage.md) 介绍会话生命周期、输出限制和扩展接口。
- [项目背景、架构决策与路线图](docs/design.md) 说明为何采用持久 PTY，如何隔离 profile，以及未来如何接入 Ghostty 和其他终端。
- [Windows SSH 人工登录](docs/ssh.md) 介绍分屏认证、自动交接、宿主生命周期和本地验证。

目前支持通过 Jupyter Terminal 访问 VTraining worker，以及通过 Windows Terminal 和系统 OpenSSH 连接交互式 Bash。SSH 已通过本机回环测试，真实企业登录流程需要单独验证。macOS 可以按下方步骤安装和开发，尚未实机验证。Ghostty 分屏和 macOS SSH 后端仍待实现。

## 本地安装

需要 Git、[uv](https://docs.astral.sh/uv/)、Codex CLI 和 Python 3.12 或更高版本。uv 可以管理 Python。以下命令假定克隆目录为 `~/remote-kit`，使用默认的 Codex 技能目录。如果已有同名技能，先确认它是否已指向仓库，避免覆盖本地修改。注册前可用 `codex mcp get remote-pty` 检查同名服务。

### Windows PowerShell

```powershell
Set-Location "$HOME/remote-kit"
$root = (Get-Location).Path
$service = Join-Path $root "mcp/remote-pty"
uv sync --locked --project $service
New-Item -ItemType Directory -Force -Path "$HOME/.codex/skills" | Out-Null
New-Item -ItemType Junction -Path "$HOME/.codex/skills/remote-use" -Target "$root/skills/remote-use"
codex mcp add remote-pty -- "$service/.venv/Scripts/python.exe" "$service/server.py"
```

### macOS

```sh
cd "$HOME/remote-kit" || exit 1
service="$PWD/mcp/remote-pty"
uv sync --locked --project "$service"
mkdir -p "$HOME/.codex/skills"
ln -s "$PWD/skills/remote-use" "$HOME/.codex/skills/"
codex mcp add remote-pty -- "$service/.venv/bin/python" "$service/server.py"
```

### SSH 快速开始（Windows）

本机已配置 OpenSSH 别名时，重启 Codex 后直接说「用 SSH 连接 dev，登录后检查磁盘空间」。所有目标默认使用普通 SSH 交互登录，无需为只支持交互式终端的网关另写配置。只在右侧面板按需处理登录提示，识别常见 Bash 提示符并通过验证后自动交接。连接工具默认最多等待 30 秒，验证通过就立即返回。面板空白时无需按键，交接异常会同步给 Agent。看到 READ ONLY 后可按 q 或 Esc 关闭面板，后台 SSH 仍可使用。命令结束后面板空闲 30 秒会自动收起，随时可以说「重新打开 SSH 旁观」。只用 SSH 时可跳过 Jupyter 配置。

### 每台机器单独配置 Jupyter

手动客户端和 MCP 共用当前用户主目录下的 `~/.vtrainrc.json`，Windows 对应 `$HOME\.vtrainrc.json`。升级旧版时请先看[配置迁移说明](docs/usage.md#配置与迁移)。已有新文件时直接使用。首次使用时，在仓库根目录运行以下命令，按隐藏提示输入 Jupyter 地址和令牌。请将 `lab` 换成自己的 profile 名称。

```sh
cd mcp/remote-pty
uv run --locked xterm.py config add lab
codex mcp get remote-pty
```

重新启动 Codex，用 `/mcp` 查看服务。可以直接输入「用 lab 这个 profile 列出正在运行的 VTraining 容器」，也可在提示词中显式指定 `$remote-use`。

文件包含明文凭据，应限制本地访问。不要把配置、真实会话输出或访问令牌提交到 Git。克隆仓库不会同步登录信息。

## 开发与同步

直接修改仓库源码和技能。拉取变更后，在仓库根目录运行以下命令同步依赖并离线验证。已运行的 MCP 进程需要重启才能加载新代码。

```sh
git pull --ff-only
cd mcp/remote-pty
uv sync --locked
uv run --locked python -m unittest discover -v
```

测试不需要远程账号，也不会打开分屏。需要真实容器时，参考[在线测试说明](docs/usage.md#本机维护)。不要在两台机器间复制虚拟环境，每台机器通过 `uv.lock` 单独安装。
