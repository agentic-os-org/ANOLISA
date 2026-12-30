# Hermes Agent 详细参考

本文档为 SKILL.md 的补充参考，包含更详细的配置说明和使用场景。

## 安装器详细行为

安装器自动完成以下工作：

1. 检测操作系统和架构（Linux/macOS/WSL2/Termux）
2. 安装 **uv**
3. 通过 uv 安装 **Python 3.11**
4. 安装 **Node.js v22**（浏览器自动化和 WhatsApp 桥接）
5. 安装 **ripgrep**（快速文件搜索）和 **ffmpeg**（音频转换）
6. 克隆 hermes-agent 仓库
7. 创建虚拟环境并安装依赖
8. 配置全局 `hermes` 命令
9. 引导 LLM Provider 配置

- 如果 `PATH` 通过相对目录（如 `./tools`）提供 `uv`，安装器会按启动时的工作目录保存其绝对路径。进入 Hermes 源码目录后，创建虚拟环境和安装依赖时仍使用同一个 `uv`。Termux 分支探测到的 `python`（含 `pkg install` 后）同样按启动时的工作目录保存绝对路径，进入源码目录后创建虚拟环境仍使用同一个解释器。
- **uv 下载管道校验**：`install_uv()` 在独立子 shell 中启用 `set -o pipefail` 执行 `curl -LsSf https://astral.sh/uv/install.sh | sh`，确保网络、TLS 或 HTTP 错误直接触发“Failed to install uv”及手动安装提示，避免空输出被 `sh` 吞掉后误报未找到 `uv`，且不改变后续步骤的 shell 选项。
- **pip 回退容错**：`uv pip install` 失败回退至 `pip` 时，可选的 `pip`/`setuptools`/`wheel` 自升级统一使用阿里云 PyPI 镜像；自升级失败（含 Termux 分支）仅打印告警并继续使用现有版本执行依赖安装，避免 `set -e` 在回退安装或错误提示前提前中止。
- **Node.js 可用性探测**：`check_node()` 会先校验 `PATH` 上的 `node --version` 正常退出且输出非空版本后再标记 `HAS_NODE=true`；遇到损坏的 `node` shim 或不可用的 `$HERMES_HOME/node/bin/node` 时不会污染 `PATH`，而是依次回退至健康的托管运行时或 `install_node()`（Termux 走 `pkg` 分支）。
- **Python 可用性探测**：`check_python()` 会先校验 `uv python find` 返回的候选路径为可执行普通文件且 `--version` 正常退出并输出非空版本后再直接复用；遇到损坏、空输出或非可执行路径时仅告警并回退至 `uv python install`，安装后再次探测（Termux 分支同样校验 `pkg install` 后的 `python` 版本 `>= 3.11` 与 `--version` 非空输出），失败时输出明确错误与手动安装提示并退出 `1`。
- **只读 shell 配置容错**：`setup_path()` 在追加 `~/.local/bin` 前检查配置可写性（`[ -e ] && [ ! -w ]`），目标不存在时再检查父目录（`[ ! -e ] && [ ! -w "$(dirname ...)" ]`），写入本身失败（磁盘满、只读挂载等）也只告警；只读的 `~/.bashrc`、`~/.profile`、`~/.zshrc` 或 fish 配置仅告警并跳过，继续尝试其它可写配置；全部不可写时给出 `Add manually:` 提示而不是因 `set -e` 中止，后续 `copy_config_templates`/`run_setup_wizard`/`maybe_start_gateway` 仍会执行，包括全新 Bash home 且家目录不可写的场景。
- **网关启动与 systemd 用户总线探测**：`maybe_start_gateway()` 在调用 `hermes gateway install` 前会先通过 `systemctl --user show-environment` 确认用户级 systemd 总线可达；在 Docker/容器、未启用 systemd 的 WSL2 或缺少用户总线的会话中（即使 `systemctl` 存在）自动回退至 `nohup hermes gateway` 后台启动，并校验进程存活（含僵尸进程判定），入口缺失/不可执行时仅告警并提示手动 `hermes gateway`，避免把「未启动」报告为 `Gateway started`。
- **Termux Node 探测与 root 构建工具**：`install_node()` 的 Termux 分支会 trim `node --version` 输出并要求非空版本（空白/CR 只告警，`HAS_NODE=false`）；Debian/Ubuntu 构建工具在 root 且无 `sudo` 时直接经 `apt-get` 安装，失败仅告警，既非 root 又无 `sudo` 时给出手动安装提示。
- **系统可选工具可用性探测**：`install_system_packages()` 会校验 `PATH` 上的 `rg --version` 与 `ffmpeg -version` 均正常退出且输出非空版本后再标记 `HAS_RIPGREP=true`/`HAS_FFMPEG=true`；遇到损坏或空输出 shim 时仅告警并继续触发包管理器安装（含 `cargo` 回退或手动安装提示），避免误报已安装或泄露错误输出。
- **配置模板路径类型校验**：`copy_config_templates()` 对 `~/.hermes/config.yaml`、`SOUL.md` 与 `.env` 采用一致校验——已存在的普通文件或指向普通文件的软链予以保留；悬空软链或指向目录的软链经 `umask 077` 暂存并以 `_replace_env_file` 原子替换（`0600`，不写入目标目录，若 `config.yaml` 缺少模板则拒绝目录软链）；实际目录、FIFO 等非普通路径直接报错返回非零并保留原路径内容。

## config.yaml 配置结构

Hermes 将配置分为两个文件：

### ~/.hermes/.env（密钥）

```env
OPENROUTER_API_KEY=sk-or-xxxxx
ANTHROPIC_API_KEY=sk-ant-xxxxx
OPENAI_API_KEY=sk-xxxxx
TELEGRAM_BOT_TOKEN=xxxxx
DISCORD_BOT_TOKEN=xxxxx
ELEVENLABS_API_KEY=xxxxx
```

### ~/.hermes/config.yaml（非密钥设置）

```yaml
model:
  provider: "alibaba"          # 使用的 Provider：alibaba / deepseek / zai / openrouter ...
  default: "qwen-plus"         # 默认模型（需满足 64K 上下文要求）

terminal:
  backend: local          # local | docker | ssh | daytona | singularity | modal

# MCP 服务器集成
mcp_servers:
  github:
    command: npx
    args: ["-y", "@modelcontextprotocol/server-github"]
    env:
      GITHUB_PERSONAL_ACCESS_TOKEN: "ghp_xxx"
  filesystem:
    command: npx
    args: ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/dir"]
```

### 配置管理 CLI

```bash
hermes config set model anthropic/claude-opus-4.6    # 设置模型
hermes config set terminal.backend docker             # 设置终端后端
hermes config set OPENROUTER_API_KEY sk-or-...        # 设置 API Key（自动写入 .env）
hermes config check                                    # 检查配置
hermes config migrate                                  # 迁移旧配置格式
```

## 终端后端详解

Hermes 支持 6 种终端后端，决定智能体在哪里执行命令：

| 后端 | 说明 | 适用场景 |
|------|------|---------|
| `local` | 直接在本机执行 | 开发、个人使用 |
| `docker` | Docker 容器隔离 | 安全沙箱 |
| `ssh` | 远程服务器执行 | 远程开发 |
| `daytona` | Serverless 持久化 | 闲时休眠，按需唤醒 |
| `singularity` | HPC 容器 | GPU 集群 |
| `modal` | Serverless GPU | GPU 推理、闲时近零成本 |

## 消息网关平台支持

完整的 15+ 平台列表：

| 平台 | 说明 |
|------|------|
| Telegram | 最完善支持 |
| Discord | 包含语音频道支持 |
| Slack | 工作团队 |
| WhatsApp | 需 Node.js |
| Signal | 安全通信 |
| Email | 邮件交互 |
| Matrix | 开源协议 |
| Mattermost | 自托管团队 |
| SMS | 短信 |
| DingTalk（钉钉） | 企业通信 |
| Feishu（飞书） | 企业通信 |
| WeCom（企微） | 企业微信 |
| BlueBubbles | iMessage 桥接 |
| Home Assistant | 智能家居 |

### 网关管理命令

```bash
hermes gateway setup     # 交互式配置（选择平台、填入 token）
hermes gateway start     # 启动网关进程
hermes gateway stop      # 停止网关
hermes gateway status    # 查看各平台连接状态
```

## Slash 命令参考

### CLI 和消息平台通用

| 命令 | 说明 |
|------|------|
| `/new` 或 `/reset` | 新建对话 |
| `/model [provider:model]` | 切换模型 |
| `/personality [name]` | 设置性格 |
| `/retry` | 重试上一轮 |
| `/undo` | 撤销上一轮 |
| `/compress` | 压缩上下文 |
| `/usage` | 查看 token 使用 |
| `/insights [--days N]` | 使用洞察 |
| `/skills` | 浏览技能 |
| `/tools` | 查看可用工具 |
| `/help` | 帮助 |
| `/save` | 保存对话 |
| `/voice on` | 开启语音模式 |

### CLI 专用

- **多行输入**: `Alt+Enter` 或 `Ctrl+J` 换行
- **中断**: 输入新消息按 Enter，或 `Ctrl+C`
- **语音录制**: `Ctrl+B`

## OpenClaw 迁移详情

### 迁移预设

| 预设 | 包含内容 |
|------|---------|
| `full`（默认） | 所有内容（包括密钥） |
| `user-data` | 用户数据（不含密钥） |

### 迁移选项

```bash
hermes claw migrate --help              # 查看所有选项
hermes claw migrate --dry-run           # 预览（不执行）
hermes claw migrate --overwrite         # 覆盖已有冲突
hermes claw migrate --workspace-target  # 包含 AGENTS.md 等工作区文件
```

### 迁移内容清单

- **SOUL.md** → 人格文件
- **MEMORY.md / USER.md** → 记忆条目
- **用户技能** → `~/.hermes/skills/openclaw-imports/`
- **命令白名单** → approval patterns
- **消息平台配置** → 平台 config、allowed users、工作目录
- **API 密钥** → Telegram, OpenRouter, OpenAI, Anthropic, ElevenLabs
- **TTS 资源** → 工作区音频文件
- **AGENTS.md** → 需 `--workspace-target` 参数

## 更新与维护

```bash
hermes update     # 更新到最新版本
hermes doctor     # 诊断环境问题
```

### 可选 Node.js 探测与降级

- 下载托管 Node.js 时，脚本从同一次成功获取的索引中优先选择 `.tar.xz`，没有匹配项时再选择 `.tar.gz`。若索引请求失败或临时目录创建失败，脚本会告警并继续后续安装。可检查网络以及 `TMPDIR` 是否存在、可写后重试。
- `install_node()` 解压托管的 `~/.hermes/node/` 后会先探测 `$HERMES_HOME/node/bin/node --version`；若提取出的二进制无法执行或仅输出空白版本，仅告警并将 `HAS_NODE` 置为 `false`，不创建 `~/.local/bin/{node,npm,npx}` 软链、不修改 `PATH`，且不中断 `install.sh` 后续阶段。
- `install_node_deps()` 仅在各发行版分支中的 `npx --yes playwright install ...` 实际以 `0` 退出时才输出 `Browser engine setup complete`；当 `npx` 缺失或安装失败（含 `macos`/`alpine` 等默认 `*` 分支）时，记录明确的 Playwright 安装失败告警且不误报浏览器引擎就绪。

## 相关链接

- 完整文档: https://hermes-agent.nousresearch.com/docs
- GitHub: https://github.com/NousResearch/hermes-agent
