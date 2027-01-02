---
name: install-hermes
description: One-click installation and configuration of Hermes Agent by Nous Research. Handles installing Hermes from scratch, adding LLM providers (OpenRouter, Anthropic, OpenAI, z.ai/GLM, Kimi, DeepSeek, Alibaba Qwen, Ollama, etc.), setting up messaging platforms (Telegram, Discord, Slack, DingTalk, Feishu/Lark, Weixin, WeCom), installing Hermes Workspace web UI, and migrating from OpenClaw. Use when the user asks about installing Hermes, setting up a provider, configuring a messaging platform, adding a bot, or any Hermes setup task.
---

# Hermes Agent 一键安装与配置
**操作系统**: Linux / macOS / WSL2 / Android(Termux)。不支持原生 Windows。

## 意图识别与行动映射

当用户表达以下意图时，按对应工作流执行：

| 用户说 | 对应工作流 |
|--------|-----------|
| "安装 Hermes" / "从零开始" | [工作流 1: 全新安装](#工作流-1-全新安装) |
| "安装 [Provider 名]" / "配置 [模型名]" / "接入 [供应商]" | [工作流 2: 添加 Provider](#工作流-2-添加-provider) |
| "接入 [平台名]" / "配置 [Telegram/钉钉/飞书/微信]" / "安装 Bot" | [工作流 3: 添加消息平台](#工作流-3-添加消息平台) |
| "安装 Workspace" / "Web UI" / "可视化界面" | [工作流 4: 安装 Hermes Workspace](#工作流-4-安装-hermes-workspace-web-ui) |
| "从 OpenClaw 迁移" | [工作流 5: OpenClaw 迁移](#工作流-5-从-openclaw-迁移) |
| "检查配置" / "出问题" / "不能用" | [工作流 6: 诊断与修复](#工作流-6-诊断与修复) |

---

## 工作流 1: 全新安装

### 前提检查

```bash
git --version   # 必须可用
```

`install.sh` 要求 `git --version` 以状态码 0 退出，且标准输出首行符合 `git version <版本号>` 格式。版本号至少包含两段用点分隔的数字，不设最低版本要求。

- `git version 2.43.0`、候选版 `2.48.0.rc1` 和带发行版后缀的 `2.45.1.windows.1` 均可通过。git-describe 构建如 `2.43.0.rc2.123.gabcdef`、`2.43.0.rc2.123.gabcdef.dirty` 和 `2.43.0.rc2.dirty` 也可通过。对于 `git version 2.39.5 (Apple Git-154)`，脚本只记录 `2.39.5`。
- 如果首行是 `git version unavailable` 或 `developer tools missing`，即使后续行包含版本号，检查也会失败。除 Termux 外，脚本会给出对应平台的安装指引并中止。macOS 缺少 Xcode Command Line Tools 时可运行 `xcode-select --install`。
- 在 Termux 上，首次检查失败后脚本会尝试执行 `pkg install -y git`。安装成功后会按同一规则复查。安装或复查失败时，脚本会显示 `pkg install git` 提示并中止。

### 执行安装

```bash
bash ./scripts/install.sh
source ~/.bashrc   # 或 source ~/.zshrc
hermes doctor      # 验证
```

> **安装过程说明**：
> - 脚本默认**最小安装**（跳过 daytona/playwright/WhatsApp 等重型组件），安装速度快
> - 需要完整功能（浏览器工具、WhatsApp 等）时加 `--full` 参数
> - 脚本默认**跳过**交互式配置向导，安装完后运行 `hermes setup` 再配置
> - 如需安装时直接配置，加 `--with-setup` 参数
> - CI/自动化场景直接运行即可，不会出现任何交互阻塞
> - **安装完成后会自动安装 tokenless 插件**（token 用量追踪和响应压缩），无需额外操作
> - Linux 发行版检测以逐行只读方式安全解析 `/etc/os-release` 中的 `ID=`（不通过 dot-source 执行文件）；当文件缺失、不可读或缺少有效 `ID=` 时自动回退为 `unknown`
> - 初始化 `~/.hermes/.env`、`config.yaml` 与 `SOUL.md` 时均校验目标为普通文件：悬空软链或指向目录的软链会以 `0600` 原子替换而不写入链接目标；若目标为实际目录或 FIFO 等非普通文件则报错中止并保留原路径不变；`--no-venv` 时这些文件由所选 Python 写入，不会调用安装目录中残留的 `venv/bin/python`
> - 首次初始化时，如果其他进程已经写入配置文件，安装器会保留该文件并停止。请核对报错中的路径后再运行安装命令，已有普通文件会被保留。
> - 自带技能同步失败时，安装器仅在数据目录下的 `skills/` 为空或只有 `.bundled_manifest` 时尝试复制。安装器先在临时目录中复制全部技能。若复制失败，请排除空间或权限问题后重试。若无法列出目标目录，或复制期间新增了个人文件，安装器会跳过移入。技能按项移入，若中途收到 `Could not copy bundled skills` 警告，请核对已移入的文件，保留个人修改。
> - 安装脚本会把 `~/.local/bin` 写入实际使用的 shell 配置：Bash 缺少 `~/.bashrc` 时会自动创建（交互式终端可直接找到 `hermes`），并同步更新登录配置（`~/.bash_profile`/`~/.bash_login`/`~/.profile`）；Zsh 在 `ZDOTDIR` 为绝对路径时更新 `$ZDOTDIR/.zshrc`（目录或文件缺失时自动创建）与 `$ZDOTDIR/.zprofile`，否则使用 `~/.zshrc` 与 `~/.zprofile`；目标路径不是普通文件（目录、FIFO 等）时跳过并告警。安装结束提示的 `source ...` 命令指向实际更新的配置文件（含空格或特殊字符的路径会自动加引号以便直接执行）；若 `~/.local/bin` 已在 `PATH` 中则直接提示可用
> - 执行安装前会先校验 `HOME`（当 `HOME` 未设置、为空、非绝对路径、不是目录或解析为 `/` 时直接报错退出，不产生副作用；`-h`/`--help` 仍可正常输出帮助）；`--hermes-home`、`--dir` 以及 `HERMES_HOME` / `HERMES_INSTALL_DIR` 解析为 `/` 时同样在写入前报错退出
> - Linux 包管理器按发行版家族识别：Ubuntu/Debian 衍生版（Linux Mint、Pop!_OS、Kali、Raspbian 等）使用 apt，Fedora/RHEL 衍生版（Anolis OS、Alibaba Cloud Linux、Rocky Linux、AlmaLinux、CentOS 等）使用 dnf，Arch 衍生版（Manjaro、EndeavourOS 等）使用 pacman；ripgrep/ffmpeg 自动安装、构建工具检查、Playwright 依赖指引与手动安装提示均按对应家族输出

**安装参数说明**：

| 参数 | 说明 |
|------|------|
| （无参数） | 最小安装，仅核心包，速度最快（**推荐新手**） |
| `--full` | 安装所有 extras（daytona、playwright、WhatsApp 等） |
| `--with-setup` | 安装完后启动配置向导 |
| `--skip-tokenless` | 跳过 tokenless 插件自动安装 |
| `--no-venv` | 不创建虚拟环境直接安装；安装后依次在 `PATH`、所选 Python 同级/`sysconfig` scripts 目录及 `~/.local/bin`（Termux 为 `$PREFIX/bin`）中定位 `hermes` 并补齐软链与 `PATH` |

更新已有仓库时，安装脚本会尝试恢复暂存区和工作区各自的修改。如果恢复失败，脚本会停止并保留自动创建的 Git stash。请先用 `git status` 检查冲突，再按提示处理。若选择稍后恢复，请使用脚本输出的 `git stash apply --index` 命令和对应的提交哈希。

### Tokenless 适配器位置

安装脚本依次检查以下目录，使用第一个包含 `manifest.json` 的目录：

1. 环境变量 `ANOLISA_TOKENLESS_ADAPTER_DIR`。可以是相对路径，以启动脚本时的目录为准
2. `/usr/share/anolisa/adapters/tokenless`
3. `~/.local/share/anolisa/adapters/tokenless`
4. 脚本所在源码树的 `src/tokenless/adapters/tokenless`。通过管道运行脚本时不检查这一项

都找不到时，脚本提示 `tokenless adapter not found` 并跳过插件，不影响 Hermes 安装。

### 首次配置

```bash
hermes model       # 选择 Provider 和模型
hermes             # 启动首次对话验证
```

---

## 工作流 2: 添加 Provider

> 用户意图："我要安装 OpenRouter"、"接入 DeepSeek"、"用 Claude"、"配置 Kimi" 等。

### Step 1: 确定 Provider 类型

从以下速查表识别用户指定的 Provider：

| Provider | 环境变量名 | 交互式命令 | 详细配置参考 |
|----------|-----------|-----------|-------------|
| Alibaba / 通义千问 | `DASHSCOPE_API_KEY` | `hermes model` | [model.md](references/model.md) |
| DeepSeek | `DEEPSEEK_API_KEY` | `hermes model` | [model.md](references/model.md) |
| z.ai / 智谱 GLM | `GLM_API_KEY` | `hermes model` | [model.md](references/model.md) |
| Kimi / Moonshot 中国版 | `KIMI_CN_API_KEY` | `hermes model` | [model.md](references/model.md) |
| MiniMax 中国 | `MINIMAX_CN_API_KEY` | `hermes model` | [model.md](references/model.md) |
| Ollama (本地) | 无需密钥 | `hermes model` | [model.md](references/model.md) |

### Step 2: 收集必要信息

向用户询问 Provider 所需的凭证：

- **API Key 类型**: 绝大多数 Provider 只需要一个 API Key
- **OAuth 类型**（Nous Portal / Codex / GitHub Copilot / Anthropic / Google Gemini）: 终端会显示扫码或浏览器链接，用户按提示完成授权
- **本地模型**（Ollama）: 确认 Ollama 已运行且模型已加载

### Step 3: 一键配置

**推荐方式 — 交互式向导**：

```bash
hermes model
# 按提示选择 Provider → 粘贴 API Key / 扫码授权 → 选择模型
```

**脚本方式 — 已知 API Key 时**：

```bash
hermes config set <ENV_VAR_NAME> <api-key-value>
hermes config set model <provider>/<model-id>
```

例如配置 DeepSeek：

```bash
hermes config set DEEPSEEK_API_KEY sk-xxx
hermes config set model deepseek/deepseek-chat
```

### Step 4: 验证

```bash
hermes doctor
hermes          # 启动对话，确认 banner 显示正确模型
```

> **模型最低要求**: 64K token 上下文窗口。不足 64K 的模型会在启动时被拒绝。
> **辅助模型**: 即使主模型已配置，部分工具（视觉、网页摘要）默认使用 OpenRouter 上的 Gemini Flash。建议同时配置 `OPENROUTER_API_KEY` 以解锁完整工具能力。

---

## 工作流 3: 添加消息平台

> 用户意图："接入钉钉"、"配置飞书 Bot"、"微信机器人"、"Telegram Bot" 等。

### Step 1: 确定平台

| 平台 | 凭证要求 | 连接方式 | 详细配置参考 |
|------|---------|---------|-------------|
| 钉钉 | Client ID + Client Secret + User ID | Stream Mode (WebSocket) | [cn-messaging-platforms.md](references/cn-messaging-platforms.md) |
| 飞书 / Lark | App ID + App Secret | WebSocket / Webhook | [cn-messaging-platforms.md](references/cn-messaging-platforms.md) |
| 微信 | 扫码登录（无手动密钥） | 长轮询 | [cn-messaging-platforms.md](references/cn-messaging-platforms.md) |
| 企业微信 | Bot ID + Secret（或扫码） | WebSocket | [cn-messaging-platforms.md](references/cn-messaging-platforms.md) |
| Telegram | Bot Token | HTTP 长轮询 | `hermes gateway setup` |
| Discord | Bot Token | WebSocket Gateway | `hermes gateway setup` |
| Slack | Bot Token + Signing Secret | HTTP 事件 | `hermes gateway setup` |
| WhatsApp | 无需密钥（扫码） | WhatsApp Web 桥接 | `hermes gateway setup` |
| Signal | 无需密钥 | Signal 桥接 | `hermes gateway setup` |

> 安装脚本的网关启动检测会识别钉钉（`DINGTALK_CLIENT_ID`/`DINGTALK_CLIENT_SECRET`）、飞书（`FEISHU_APP_ID`/`FEISHU_APP_SECRET`）和企微（`WECOM_BOT_ID`/`WECOM_SECRET`）凭据，与 Telegram/Discord/Slack/WhatsApp 一样提示启动网关。

### Step 2: 收集凭证

**中国平台凭证收集清单**：

| 平台 | 需要用户提供 | 获取方式 |
|------|-------------|---------|
| 钉钉 | Client ID, Client Secret, 允许的用户 ID | [钉钉开发者后台](https://open-dev.dingtalk.com/) |
| 飞书 | App ID, App Secret | [飞书开放平台](https://open.feishu.cn/) |
| 微信 | 无需凭证，扫码即可 | 微信手机 App 扫码 |
| 企微 | Bot ID, Secret（或扫码） | 企微管理后台 |

### Step 3: 一键配置

**交互式配置（推荐）**：

```bash
hermes gateway setup
# 选择平台 → 按提示输入凭证 / 扫码 → 完成
```

对于中国平台，交互式向导支持**扫码自动创建应用**（飞书、企微）或**扫码授权**（钉钉）。

**手动配置**（已知凭证时）：

编辑 `~/.hermes/.env`，写入对应环境变量：

```bash
# 钉钉
DINGTALK_CLIENT_ID=your-app-key
DINGTALK_CLIENT_SECRET=your-app-secret
DINGTALK_ALLOWED_USERS=user-id-1

# 飞书
FEISHU_APP_ID=cli_xxx
FEISHU_APP_SECRET=secret_xxx
FEISHU_CONNECTION_MODE=websocket
FEISHU_ALLOWED_USERS=ou_xxx

# 企微
WECOM_BOT_ID=your-bot-id
WECOM_SECRET=your-secret
```

### Step 4: 启动与验证

```bash
hermes gateway          # 启动网关
hermes gateway status   # 检查各平台状态
```

向 Bot 发送一条测试消息验证连通性。

---

## 工作流 4: 安装 Hermes Workspace (Web UI)

> 用户意图："安装可视化界面"、"Web UI"、"Workspace"、"Web 控制台"。

Hermes Workspace 是一个基于 Web 的可视化管理界面，支持聊天、记忆浏览、技能管理、终端操作。

### 前提

- Node.js 22+（`node --version`）
- Hermes Agent 已安装且 gateway 可访问

### 一键安装

```bash
git clone https://github.com/outsourc-e/hermes-workspace.git
cd hermes-workspace
pnpm install
cp .env.example .env
```

### 连接到现有 Hermes

```bash
# 编辑 .env
echo 'HERMES_API_URL=http://127.0.0.1:8642' >> .env
echo 'HERMES_DASHBOARD_URL=http://127.0.0.1:9119' >> .env

# 启动
pnpm dev    # http://localhost:3000
```

### Docker 一键启动（含 Agent + Workspace）

```bash
git clone https://github.com/outsourc-e/hermes-workspace.git
cd hermes-workspace
cp .env.example .env
# 编辑 .env，至少添加一个 Provider API Key
docker compose up
# 打开 http://localhost:3000
```

### 验证

```bash
curl http://127.0.0.1:8642/health         # gateway 健康
curl http://127.0.0.1:9119/api/status     # dashboard 状态
```

---

## 工作流 5: 从 OpenClaw 迁移

> 用户意图："从 OpenClaw 迁移"、"导入 OpenClaw 数据"。

### 自动检测

首次运行 `hermes setup` 时，若检测到 `~/.openclaw` 会自动提示迁移。

### 手动迁移

```bash
hermes claw migrate --dry-run    # 预览
hermes claw migrate              # 执行迁移
```

### 迁移内容

SOUL.md、记忆、技能、命令白名单、平台配置、API 密钥、TTS 资源、AGENTS.md。

---

## 工作流 6: 诊断与修复

当用户说"出问题了"、"不能用"、"报错"时，按此顺序执行：

```bash
hermes doctor          # 1. 诊断环境和配置
hermes model           # 2. 重选/修复 Provider
hermes setup           # 3. 完整设置向导
hermes sessions list   # 4. 检查会话
hermes --continue      # 5. 恢复会话
hermes gateway status  # 6. 检查网关
```

### 常见问题速查

| 症状 | 原因 | 修复 |
|------|------|------|
| `hermes: command not found` | Shell 未重载 | `source ~/.bashrc` |
| 空白/错误回复 | Provider 认证错误 | `hermes model` 重配 |
| 自定义端点乱码 | 错误的 base URL | 独立客户端验证端点 |
| 网关启动但无消息 | Bot token/allowlist 不完整 | `hermes gateway setup` |
| `--continue` 无旧会话 | Profile 不匹配 | `hermes sessions list` 检查 |
| Alibaba 401 错误 | 使用了国际版端点 | 设置 `DASHSCOPE_BASE_URL`，见坑位 #8 |
| `Unknown TERMINAL_ENV 'auto'` | terminal.backend 未显式设置 | `hermes config set terminal.backend local` |
| 钉钉 `Unauthorized user` | ALLOWED_USERS 填了工号而非真实 ID | 从网关日志获取 `sender_id`，见坑位 #9 |

---

## 安装踩坑速查

### 坑 1：Python 依赖安装超时（pip 回溯卡死）

**内置脚本**：
- 默认改用 `uv pip install`
- `install_uv()` 会校验 `PATH`、`~/.local/bin/uv` 与 `~/.cargo/bin/uv` 的 `--version` 退出码及非空版本输出；遇到损坏、空输出或非可执行路径时自动回退到下一个候选位置或官方安装脚本，并在安装后再次校验可用性
- `install_node()` 的 Termux `pkg` 分支会像托管运行时一样 trim `node --version` 的首行/CR/首尾空白并要求非空版本；只有空白或换行输出的损坏 shim 只告警并保持 `HAS_NODE=false`，不创建软链、不修改 `PATH`
- 网关启动在安装 systemd 用户服务前先探测 `systemctl --user show-environment` 是否可达；在容器、WSL2（未启用 systemd）或无用户级 systemd 总线的会话中即使存在 `systemctl` 二进制也会自动回退为 `nohup` 后台启动，并校验进程存活（含僵尸进程判定），若进程立即退出（例如入口脚本缺失或不可执行），只告警并提示 `hermes gateway`，不再打印 `Gateway started`
- Debian/Ubuntu 的构建工具（build-essential、python3-dev、libffi-dev）安装：以 root 运行（常见于无 `sudo` 的容器/CI）时直接调用 `apt-get`，失败仅告警；非 root 且 `sudo` 需要密码时，仅在交互式终端或存在可用控制终端（如 `curl ... | bash` 时通过 `/dev/tty` 读取确认与密码）才调用 `sudo apt-get`，无终端的非交互场景自动跳过并打印手动 `sudo apt-get` 命令；既非 root 又无 `sudo` 时输出手动安装提示；依赖安装失败的提示不再固定要求 `sudo apt install`
- 默认最小安装（不含重型 extras），需要完整功能时加 `--full`：
- `setup_path()` 追加 PATH 前检查 shell 配置可写性（`[ -e ] && [ ! -w ]`），不存在时再检查父目录可写性，写入仍失败（磁盘满等）只告警：只读配置、不可写目录下的缺失配置和失败写入都会跳过并继续处理其它可写配置，不再因 `set -e` 中断后续配置、向导与网关步骤；全部未能更新时打印 `Add manually:` 提示；安装结束的 reload 提示会列出实际更新的配置文件；判断配置是否已有 `~/.local/bin` 时会解析实际生效的顶层 `PATH=`/`PATH+=` 赋值，注释、引号内文本、函数体、heredoc、子 shell 与命令替换中的文本不会阻止追加，`~/.local/bin-custom` 或 `/opt/home/...` 等相似路径也不算已有条目，并支持 `$HOME`、`${HOME}`、`~` 与字面 `/home/<user>`、`/Users/<user>`、`/root` 路径
  ```bash
  bash install.sh --full
  ```
- `setup_path()` 创建 `~/.local/bin` 或 `hermes` 软链前检查占用与权限：`~/.local/bin` 不是目录（普通文件、悬空软链）或不可写、`~/.local/bin/hermes` 是真实目录时只告警并跳过链接，不再因 `set -e` 中断后续配置、向导与网关步骤，也不会在目录内创建嵌套软链并误报成功；`install_node()` 无法创建 `~/.local/bin` 时同样告警并继续使用托管 Node.js 目录

### 坑 2：Python venv 重复安装（已内置优化）

复用环境和创建命令链接时，`venv/bin/hermes` 必须指向可执行的普通文件。若原环境的这个位置被目录或命名管道占用，安装器会停止，保留原环境和已有命令链接。请检查并移走占用项后重试。

如果需要重建环境，脚本只会删除包含普通文件 `pyvenv.cfg` 的 `venv` 目录，且两者都不能是符号链接。如果依赖检查失败且路径不符合这些条件，安装会停止。请先检查并移走占用该路径的内容，或用 `--dir` 选择其他安装目录。

默认最小安装会复用通过检查的 venv。脚本用 Python 隔离模式检查 `import hermes_cli` 和 `pip check`，避免源码目录或 `PYTHONPATH` 掩盖损坏的安装。若只在源码目录内能运行，请在安装目录执行 `venv/bin/python -I -c "import hermes_cli"` 复查。

更新仓库时，如果 `pyproject.toml` 发生变化，脚本会在原环境中重新安装依赖。Termux 还会检查 `constraints-termux.txt` 的变化。若依赖声明已更新，但拉取分支、恢复本地修改或安装依赖时出错，解决问题后重新运行脚本即可补装。Termux 上 `.[termux]` 安装失败而回退核心包时，脚本保留待重试标记且不记录依赖输入，重新运行会重试完整依赖。依赖声明未变且没有待重试的安装时，会跳过依赖安装。

自动恢复的本地依赖修改也会参与检查。成功安装后，脚本在 `venv/.hermes-deps-inputs` 中记录依赖文件的 Git 对象 ID。下次运行时，保持相同的本地修改会复用环境，修改或撤销这些内容会重新安装依赖。`--no-venv` 不读写该记录。

非 Termux 环境下显式指定 `--full` 时，脚本会复用健康的 venv，但仍尝试安装 `.[all]`。安装失败时仍按原流程回退，可能只安装核心包。

### npm 默认源超时（已内置优化）

**默认最小安装会完全跳过 Node.js 依赖**，npm 超时问题在默认模式下不存在。

若使用 `--full` 安装浏览器工具时遇到 npm 超时：脚本已自动设置 npmmirror 镜像，所有 `npm install` 均使用 `--registry=https://registry.npmmirror.com`。

若遇到 `ENOTEMPTY` 报错（上次安装中断留有残留），清理后重试：
```bash
rm -rf ~/.hermes/hermes-agent/node_modules
npm install --registry=https://registry.npmmirror.com --prefix ~/.hermes/hermes-agent
```

### 坑 4：Playwright 下载超时（已内置优化）

脚本已设置 `PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright`，并统一改为 `npx --yes playwright install chromium` 跳过交互确认。

手动重试：
```bash
export PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright
cd ~/.hermes/hermes-agent && npx --yes playwright install chromium
```

### 坑 5：WhatsApp Bridge GitHub 依赖卡死（已内置 timeout）

部分依赖直接从 GitHub 拉取，脚本已加 `timeout 120`。

需要 WhatsApp 时，等 GitHub 可访问后手动安装：
```bash
cd ~/.hermes/hermes-agent/scripts/whatsapp-bridge && npm install
```

### 坑 6：安装结束弹出交互向导（已默认跳过）

脚本默认 `RUN_SETUP=false`，全程无交互阻塞。需要向导时显式开启：
```bash
bash install.sh --with-setup
```

### 坑 7：terminal.backend 报错

`config.yaml` 默认值 `auto` 会触发报错 `Unknown TERMINAL_ENV 'auto'`。

修复（安装后必做）：
```bash
hermes config set terminal.backend local
```

### 坑 8：通义千问（Alibaba/DashScope）完整配置步骤

Hermes 默认调用**国际版**端点 `dashscope-intl.aliyuncs.com`，中国区 Key 会出现 401。且 provider 必须显式设为 `alibaba`（不能用 `custom`），API Key 必须写入 `.env` 而非 `config.yaml`。

**Step 1：在 `~/.hermes/.env` 中添加**：
```bash
DASHSCOPE_API_KEY=sk-xxxxxxxxxxxx
DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
```

**Step 2：在 `~/.hermes/config.yaml` 中设置**：
```yaml
model:
  provider: "alibaba"
  default: "qwen-plus"  # qwen-max 只有 32K 上下文，不满足 Hermes 64K 最低要求！
                        # qwen-plus / qwen-turbo / qwen-long 均有 131K+ 上下文，可正常使用
```

**Step 3：验证**：
```bash
hermes doctor   # 应显示 ✓ Alibaba/DashScope
hermes          # 启动对话验证
```

> **常见错误**：
> - 使用 `provider: custom` 会报 "not a recognised provider"（虽然 doctor 不报错，但行为异常）
> - 把 `api_key` 写在 `config.yaml` 的 `model:` 块下无效，必须通过 `DASHSCOPE_API_KEY` 环境变量
> - **`qwen-max` 不可用**：上下文窗口仅 32K，低于 Hermes 64K 最低要求，启动时报错
> - 推荐使用 `qwen-plus`（131K）、`qwen-turbo`（131K）或 `qwen-long`（10M）

### 坑 9：钉钉 ALLOWED_USERS 填工号无效

`DINGTALK_ALLOWED_USERS` 需要的是钉钉系统内的 **User ID**（格式如 `$:LWCP_v1:$xxxx`），与员工工号不同。

**获取方法**：
1. 暂不设置 `DINGTALK_ALLOWED_USERS`，启动网关
2. 从钉钉给 Bot 发一条消息
3. 在日志中找到：
   ```
   WARNING gateway.run: Unauthorized user: $:LWCP_v1:$MJqzUSC2... (姓名) on dingtalk
   ```
4. 把这个 ID 填入 `~/.hermes/.env`：
   ```bash
   DINGTALK_ALLOWED_USERS=$:LWCP_v1:$MJqzUSC2TvsmFU4Pp/Q2osUNJaBYAh1P
   ```
5. 重启网关：`hermes gateway stop && hermes gateway run &`

---

## 配置文件速查

| 文件 | 用途 | 典型内容 |
|------|------|---------|
| `~/.hermes/.env` | 密钥和 Token | API Key、Bot Token |
| `~/.hermes/config.yaml` | 非密钥配置 | 模型、终端后端、平台设置 |
| `~/.hermes/auth.json` | OAuth 凭证 | 自动刷新 token |

> 通过 `--hermes-home <PATH>` 指定自定义数据目录时，若未单独传入 `--dir` 或 `HERMES_INSTALL_DIR`，源码默认检出至 `<PATH>/hermes-agent`，且安装过程中的子命令（技能同步、配置向导、网关及插件脚本）均继承解析后的 `HERMES_HOME`。
> `--dir`、`--hermes-home` 以及 `HERMES_HOME` / `HERMES_INSTALL_DIR` 中以 `~` 或 `~/` 开头的值会按 `$HOME` 展开（例如 `--dir "~/hermes"` 安装到 `$HOME/hermes`）；其他相对路径仍相对当前工作目录解析。

安装脚本退出后，当前终端仍沿用原来的环境。若安装时指定了 `--hermes-home "$HOME/team data"`，上表中的配置文件就位于 `$HOME/team data/config.yaml`。编辑时请复制安装摘要中的完整命令，保留开头的 `HERMES_HOME` 赋值，例如 `HERMES_HOME="$HOME/team data" hermes config edit`。

### 常用 CLI 命令

| 命令 | 说明 |
|------|------|
| `hermes` | 启动对话 |
| `hermes --tui` | 现代 TUI 界面 |
| `hermes model` | 选择/配置 Provider |
| `hermes setup` | 完整设置向导 |
| `hermes doctor` | 诊断问题 |
| `hermes update` | 更新到最新版本 |
| `hermes gateway` | 消息网关管理 |
| `hermes config set` | 设置配置项 |
| `hermes tools` | 配置工具 |
| `hermes skills` | 浏览/安装技能 |
| `hermes claw migrate` | 从 OpenClaw 迁移 |

---

## 参考文档

- **Provider 详细配置**（含国产模型 z.ai/GLM、Kimi、DeepSeek、Alibaba Qwen、MiniMax 及国际 Provider）: [references/model.md](references/model.md)
- **中国消息平台接入**（钉钉 Stream Mode、飞书 WebSocket/Webhook、微信 iLink Bot、企微 AI Bot）: [references/cn-messaging-platforms.md](references/cn-messaging-platforms.md)
- **通用配置参考**（终端后端、MCP、技能、语音等）: [references/quickstart-reference.md](references/quickstart-reference.md)
- **官方文档**: https://hermes-agent.nousresearch.com/docs
- **GitHub**: https://github.com/NousResearch/hermes-agent
