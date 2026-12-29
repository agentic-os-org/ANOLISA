# Agent Sec Core

[English](README.md)

**面向 AI Agent 的 OS 级安全内核。** 为 Agent 负载提供纵深防御：提示词注入检测、
代码扫描、PII 检测、Skill 完整性追踪、沙箱隔离，以及本地安全事件
存储。安全扫描本地运行，无 Token 消耗；可选的 Intent 提案和 Skill Score 评测使用云模型，可能产生费用。
适用于 [ANOLISA](../../README_zh.md) 等 AI Agent
运行平台，以及下文列出的六个 Agent 宿主。

[![AARM Aligned](https://img.shields.io/badge/AARM-Aligned-blue.svg)](https://aarm.dev/builders/agentseccore-anolisa)

**AgentSecCore (ANOLISA)** 已登记于 [AARM Builder Registry](https://aarm.dev/builders/agentseccore-anolisa)，当前状态为 **Aligned**。

AgentSecCore 的相关安全控制已纳入 [ANOLISA OWASP Agentic Top 10 控制映射](../../docs/user-guide/zh/agent-sec-core/owasp-agentic-top10.md)。

Rust V2 支持 `agent-sec-cli sandbox run --permissions permissions.json -- command`，
按明确的文件和网络权限在本地执行，无需 daemon。`--permissions` 接受原有 OS permission JSON
或 Cedar 源码；Cedar 会转换为进程树共用的粗粒度权限。`PermissionInput` 和 Cosh sandbox Hook
使用相同输入生成每次 PDP 权限申请。权限格式、运行要求与隔离边界见
[Sandbox 指南](../../docs/user-guide/zh/agent-sec-core/sandbox.md)。应用可通过
`asc-pep-runtime::PepRuntime` 接入策略授权，daemon 默认启用授权并读取 PAP 管理的
Cedar 策略；适用策略集为空时拒绝请求。Policy 更新成功后，后续授权请求使用新版本。
Cosh 通过 `AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1` 接入这条流程，使用原生审批界面和
已安装的默认权限模板。所有已接入的 `shell` / `run_shell_command` 调用，包括普通
Python 脚本和含 `sudo` 的原始命令，均经过授权。开关默认关闭；配置、权限边界和失败
处理见 Sandbox 指南。
设置 `AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE=command`，可按每次原始命令和 cwd 生成权限
申请。候选不更新 PAP；澄清、生成失败和转换失败均阻断执行。

## 背景

随着 AI Agent 逐步获得操作系统级别的执行能力（文件读写、网络访问、进程管理等），传统应用安全边界已不再适用。Agent Sec Core 从 **OS 层面** 为 Agent 构建纵深防御体系，确保 Agent 在受控、可审计、最小权限的环境中运行。

## 核心原则

1. **最小权限** — Agent 仅获得完成任务所需的最小系统权限。
2. **显式授权** — 敏感操作必须经过用户明确确认，禁止静默提权。
3. **零信任** — Skill 间互不信任，每次操作独立鉴权。
4. **纵深防御** — 执行前预防 → 运行时检测 → 内核级隔离，任一层失守不影响其他层。
5. **安全优先于执行** — 当安全与功能冲突时，安全优先；存疑时按高风险处理。

## 能力总览

| 模块 | 说明 | CLI 入口 |
|------|------|----------|
| **Prompt Scanner** | 提示词注入 / 越狱检测：规则引擎（L1）+ ML 分类器（L2），以及多轮意图检测（L4） | `agent-sec-cli scan-prompt` |
| **Code Scanner** | 对 bash / python 代码做静态危险操作分析 | `agent-sec-cli scan-code` |
| **PII Checker** | 个人数据与凭证检测，支持脱敏输出 | `agent-sec-cli scan-pii` |
| **Skill Ledger** | 基于 Ed25519 签名的 Skill 完整性账本，仅追加版本链 | `agent-sec-cli skill-ledger` |
| **Observability** | Agent 生命周期事件记录、会话复盘报告、交互式审查 TUI | `agent-sec-cli observability` |
| **Security Events** | 本地 JSONL + SQLite 事件存储，支持查询与聚合 | `agent-sec-cli events` |
| **Sandbox** | 按明确文件和网络权限隔离命令（bubblewrap + seccomp） | `agent-sec-cli sandbox run` |

V2 源码构建会将 `agent-sec-daemon` 作为 host-level
`agent-sec-core.service` systemd unit 安装。V2 迁移会通过 Rust 实现保留 hook 使用的
CLI 命令与集成 capability surface。

## 可选 Skill 安全评测

`agent-sec-cli skillsec score plan/run` 提供 Rust 原生规划和评分。基础 `sec-core` 安装保持轻量，需要 Harbor 动态执行时显式安装匹配的 `sec-core-skill-score` 组件；小型可选构建包不含预构建镜像；显式安装时构建两个镜像、记录其身份，并获取锁定的第三方依赖。单机 Linux 与 SkillEval FC 复用同一 CLI、worker 和 ASC 网络侧车。共享模型服务通过密钥引用配置，已有本地扫描器默认行为保持不变。详见[安装、接口与验证指南](../../docs/user-guide/zh/agent-sec-core/skill-score.md)。

共享模型配置也支持显式选择 `anthropic-compatible` 代理。ASC 在评分和 Agent 执行时使用代理地址及不透明凭据；身份归属和计量由调用平台与代理负责，已有百炼配置仍可使用。

运行时安装器要求宿主机提供 Python 3.10 或更高版本。激活和评分需要访问本机系统 Docker 套接字。要将业务依赖装入工作镜像，可将 `ANOLISA_SKILL_SCORE_BASE_IMAGE` 设为固定的基础镜像引用，并按需通过 `ANOLISA_SKILL_SCORE_BASE_RECIPE` 指定其 JSON 配方路径。构建记录会保存所选基础镜像的身份。

镜像构建器没有 Docker 时，可通过 `ANOLISA_SKILL_SCORE_STAGE_ONLY=1` 预置 worker 文件，并放入导出的、与版本绑定的镜像归档。Docker 启动后，仍由 `agent-sec-cli skillsec score install-runtime` 离线激活。raw/RPM 预置目录和构建命令见上述指南；默认安装继续保持轻量。

## V2 SkillSec 与 Policy CLI

使用 `agent-sec-cli skillsec status` 查看状态，或运行 `agent-sec-cli skillsec --help`。
旧命令 `skill-ledger` 保留为行为一致的兼容别名；现有 Hook 能力 ID、环境变量及存储数据保持不变。

Rust V2 核心通过 `agent-sec-cli skillsec` 命令提供 **SkillSec**：本地扫描、系统密钥签名、版本历史、
人工决策、回滚及 SkillFS 激活由一个 root daemon 统一处理。所有本地用户均可管理已启用的默认目录、
管理员配置范围或已认证 SkillFS 挂载内的 Skill。首次安装 V2 RPM 或通过源码安装核心组件时，
默认关闭系统和用户 Skill 目录的自动发现。使用 Hook 前，请在
[系统配置](../../docs/user-guide/zh/agent-sec-core/skillsec-v2.md#系统配置与信任) 中设置
`managedSkillDirs` 或开启 `enableDefaultSkillDirs`。升级保留已有设置，未配置的 raw 部署
仍开启默认发现。开启时从 `/etc/passwd` 读取 HOME。账户或配置修改后需重启 daemon。只读的已打包
系统 Skill 保持明确跳过，不视为已经认证。
扫描或认证成功后将 canonical Skill 路径记入同一配置，已被 `managedSkillDirs` 覆盖的普通目录
不重复添加；SkillFS 路径添加精确项。移除挂载或关闭默认目录发现后，已保存项仍具有普通目录授权，
需由管理员移除该项并重启 daemon 才撤销。`rotate-keys` 与 `init --force-keys` 不支持，返回错误
而不改变已有信任。

V2 systemd 系统服务单元名为 `agent-sec-core.service`，可执行文件名为 `agent-sec-daemon`。
使用 `sudo systemctl status agent-sec-core.service` 检查服务状态。

配置、命令以及单独的部署和 Agent Hook 验收边界见
[V2 核心指南](../../docs/user-guide/zh/agent-sec-core/skillsec-v2.md)。
不导入 V1 历史及用户密钥。Hook 适配器通过 daemon 初始化，校验 `check`／`show` 结果，
保留各宿主策略；详见 [Hook 接入边界](../../docs/user-guide/zh/agent-sec-core/skillsec-v2.md#agent-hook-接入)。

Cosh-NG 为同一次 SkillSec Hook 调用中的初始化和查询共预留 10 秒。

Rust V2 客户端在发送请求前校验连接对端的内核 peer UID 为 0。

源码构建的 Rust `agent-sec-cli` 经 `asc-daemon` 提供 9 条 Policy、Scope、Binding 管理命令。参阅[命令参考](../../docs/user-guide/zh/agent-sec-core/policy-cli.md)
和 [V2 workspace](v2/README.md)。PAP 状态保存在 SQLite 中，Binding 受理不代表策略已生效。
新建 Policy 数据库默认使用 `/var/lib/agent-sec/policy`。daemon 继续使用
`/var/log/agent-sec` 下安全的旧库。旧库路径不安全或两处都有库时，daemon 拒绝启动。
显式设置的非空 `AGENT_SEC_DATA_DIR` 仍指定固定目录。
详见 [Policy 存储](../../docs/user-guide/zh/agent-sec-core/policy-cli.md#policy-数据库位置)。
PolicyTemplate 是包含通用规则的可复用策略；PEP Translator 对原生 JSON 支持文件删除 block 规则。
Policy create/update 命令缺省直接读取 Cedar 原文，并携带精确 schema 引用完成准入校验和源码保存；
`--language json` 保留原生 JSON 模板和 Cedar 源码封装；
Cedar `forbid` 删除/普通写入限制已接入翻译与部署。原生 JSON 文件策略请求及保存快照保持
原有格式。
Scope 保存不可变策略快照，拥有自动 Binding 创建、下发和清理生命周期。
可通过 daemon 的 `--policy-admin-uid <UID>` 授权非 root Policy CLI 调用者；默认仍只授权 root。

发布含精确 Agent 类别的 Cedar Policy 后，daemon 自动下发进程保护。Scope 和 Binding 命令仅供查询。升级仍有手工分配的 V2 环境前，请先按[升级步骤](../../docs/user-guide/zh/agent-sec-core/policy-cli.md#管理-scope)退役旧记录。

V2 原生 OTel 目前仅用于本地日志关联，不提供公开 OTLP exporter。
现有 `--trace-context` JSON 传入 Agent 归属；`--otel-context`（version 1）传入上游
W3C 链路。`RUST_LOG=info` 开启 stderr 有界关联诊断，参阅
[上下文示例与日志限制](v2/README.md#native-opentelemetry-tracing)。

`agent-sec-cli intent propose` 将可组合的读取、具体写操作、程序执行和全网络规则
生成未批准的 Cedar 候选。命令只接收 `--task` 与 `--ttl`：不采集工作目录或附件路径，
程序也不追加任何允许或禁止，模型写出的策略就是全部授权。在 daemon 环境启用
`ASC_INTENT_ENABLED=true` 并配置 `DASHSCOPE_API_KEY`；任务正文发送给云模型，
不读取也不发送文件正文。模型从 draft v1 直接写出原生 Cedar（不含逐字段 evidence），
Rust 解析并校验，不改写其语义。纯禁止不补允许，无法表达的限制明确拒绝。
CLI 与 daemon 须同步升级为 request v1/candidate v1，其它版本不兼容。
候选不会批准、安装或执行策略。详见
[Intent 命令参考](../../docs/user-guide/zh/agent-sec-core/policy-cli.md#intent从任务生成待审候选)。

源码中的 V2 API `intent.propose_command` 面向 hook 集成，接收 `command` 和 `cwd`，
返回 Cedar 候选或澄清原因；CLI 通过 `agent-sec-cli intent propose-command` 暴露该接口。
两者都不更新 base policy、不映射 OS 权限，也不执行命令；
可选的 Cosh 动态 Hook 合并候选、只读启动基线与可选运行预设，沿用已有 PDP/sandbox 生命周期。详见
[单次命令 Cedar API](docs/design/DAEMON_PROTOCOL_V1_zh.md#191-target-v2已实现-单次命令-cedar-api)。

`agent-sec-cli intent init` 从显式规则在本地生成经过校验的 Cedar，
无需 daemon、模型或网络：

```bash
agent-sec-cli intent init --deny-network
agent-sec-cli intent init --allow-read '/data/**' --allow-write '/data/out/**' --deny-network
```

输出是未批准的预览：forbid 优先于 permit，未被 permit 列出的一切默认拒绝。详见
[Intent init 命令参考](../../docs/user-guide/zh/agent-sec-core/policy-cli.md#intent-init从显式规则本地生成-cedar)。

未发布的 V2 支持 `intent init --interactive` 在本地问答生成策略，
`intent propose --interactive` 可用一次模型调用预填需求。
离线验证和叠加 PAP 快照检查见[交互式需求确认与策略验证](../../docs/user-guide/zh/agent-sec-core/policy-cli.md#交互式需求确认与策略验证未发布-v2)。

## 安全防护架构

```
┌─────────────────────────────────────────────────────────┐
│   Agent 宿主：cosh · OpenClaw · Hermes ·                 │
│               Qwen Code · Qoder · Codex                 │
├─────────────────────────────────────────────────────────┤
│   各宿主 Hook：code-scanner · prompt-scanner ·           │
│           pii-checker · skill-ledger · observability     │
├──────────────────────────┬──────────────────────────────┤
│  agent-sec-cli           │  agent-sec-daemon            │
│  scan-prompt / scan-code │  健康检查 + SkillFS 通知      │
│  scan-pii / skill-ledger │  安全查询 RPC                 │
│  events / observability  │                              │
├──────────────────────────┴──────────────────────────────┤
│  Security Events（JSONL + SQLite）                       │
├─────────────────────────────────────────────────────────┤
│  linux-sandbox（bubblewrap + seccomp）                   │
├─────────────────────────────────────────────────────────┤
│  Linux Kernel · loongshield 基线                         │
└─────────────────────────────────────────────────────────┘
```

## 项目结构

```
agent-sec-core/
├── linux-sandbox/             # Rust 沙箱执行器（bubblewrap + seccomp）
│   ├── src/                   # Rust 源码（cli, policy, seccomp, bwrap_args, …）
│   ├── tests/                 # Rust 集成测试
│   └── docs/                  # dev-guide, user-guide
├── agent-sec-cli/             # 统一 CLI + 安全中间层（Python + Rust 扩展）
│   ├── src/agent_sec_cli/     # 主 Python 包
│   │   ├── cli.py             # CLI 入口点（Typer）
│   │   ├── asset_verify/      # Skill GPG 签名 + 哈希校验
│   │   ├── code_scanner/      # 代码扫描引擎（regex + llm）与规则集
│   │   ├── prompt_scanner/    # 提示词注入 / 越狱扫描器
│   │   ├── pii_checker/       # PII 与凭证检测
│   │   ├── skill_ledger/      # Ed25519 完整性账本与内置扫描器
│   │   ├── sandbox/           # 命令分类 + 沙箱策略生成
│   │   ├── observability/     # Observability 记录、report、审查 TUI
│   │   ├── security_events/   # JSONL + SQLite 事件存储
│   │   ├── security_middleware/ # 中间层 + 后端实现
│   │   ├── daemon/            # agent-sec-daemon 服务端与客户端
│   │   ├── model_service/     # 本地模型后端（如 Ollama）
│   │   └── telemetry/         # Telemetry schema 与写入器
│   ├── dev-tools/             # 后端扩展开发指南
│   └── pyproject.toml         # 构建配置
├── cosh-extension/            # Copilot Shell hooks + 沙箱 guard
├── openclaw-plugin/           # OpenClaw 插件（TypeScript）
├── hermes-plugin/             # Hermes 插件（Python capabilities）
├── qwen-code-extension/       # Qwen Code hooks
├── qoder-plugin/              # Qoder CLI hooks
├── codex-plugin/              # Codex hooks
├── skills/                    # 随包提供的安全扫描与审计 Skill
├── tools/                     # sign-skill.sh — PGP 技能签名工具
├── packaging/                 # raw 包构建 + systemd unit 模板
├── scripts/                   # CLI/daemon wrapper 与 CI 辅助脚本
├── docs/design/               # 设计文档
├── tests/                     # 单元测试、集成测试、打包测试、端到端测试
├── packaging/anolisa/         # ANOLISA 组件契约
├── LICENSE
├── Makefile
├── agent-sec-core.spec.in     # RPM 打包 spec 模板
├── README.md
└── README_zh.md
```

六个 Agent 宿主均已实现全部五类 hook（code-scanner、prompt-scanner、pii-checker、
skill-ledger、observability）；各宿主支持的处置模式不同，见
[Agent Hook 环境变量](#agent-hook-环境变量)。

各 adapter 专项说明：
[OpenClaw](openclaw-plugin/README.md) ·
[Hermes](hermes-plugin/README.md) ·
[Codex](codex-plugin/README.md) ·
[Qwen Code](qwen-code-extension/README.md)

## Observability Hook 配置

OpenClaw、Hermes、cosh、Qwen Code、Qoder 和 Codex 集成默认都会启用
Observability hook。若需关闭，请在启动对应宿主前设置：

```bash
export OBSERVABILITY_HOOK_ENABLED=false
```

该变量仅接受 `true` / `false`（忽略大小写和首尾空白）；未设置或值无效时保持默认开启。
修改后需重启对应宿主进程。

`OBSERVABILITY_TIMEOUT` 控制每次本地 PII 脱敏和 Observability 数据写入 CLI 调用的超时秒数。
其余五个非 Hermes 集成默认使用 `5`；未设置、为空、非法或非正数时也使用 `5`。
Hermes 则回退到 Observability capability 的 `timeout`，并将其封顶为 `5`；有效环境变量
大于 `5` 时，所有集成都封顶为 `5`。

对于 OpenClaw 和 Hermes，原有 Observability capability 的 `enabled` 配置仍是独立开关。
任一开关关闭都会停止记录；将该环境变量设为 `true`，不会重新启用已在插件配置中关闭的
capability。

## 快速开始

### 前置条件

| 组件 | 要求 |
|------|------|
| **操作系统** | Alibaba Cloud Linux / Anolis / RHEL 系列 |
| **权限** | root 或 sudo（system mode 安装） |
| **gpg / gnupg2** | >= 2.0（资产签名校验） |
| **Python** | Agent hook 使用宿主 `python3`；V2 RPM 要求 `>= 3.11, < 3.12` |
| **Rust** | >= 1.93（用于构建 `linux-sandbox` 与 CLI 原生扩展） |
| **bubblewrap** | `linux-sandbox` 运行依赖 |
| **ANOLISA CLI** | >= 0.3.15 |

### 安装 AgentSecCore

源码和 RPM 安装支持 Linux x86_64、aarch64。ANOLISA raw 包仅支持 Linux x86_64
和 system mode，需要使用 0.3.15 或更高版本的 CLI。从下一个 `sec-core/v*` tag
开始，GitHub Release 也会提供 `sec-core-<version>-linux-x86_64.tar.gz`、SHA-256
校验文件及 CycloneDX SBOM。raw 包包含 Rust V2 CLI 和 daemon 二进制，并为适配器
hooks 自带固定的 Python 3.11.6 运行时；不包含 V1 Python CLI。请根据 CLI 的安装
来源完成更新。

```bash
# 通过 get.agentic-os.sh 安装的 CLI
anolisa update self

# 由 RPM 管理的 CLI
sudo anolisa update self

sudo anolisa --install-mode system install sec-core
sudo anolisa status sec-core
agent-sec-cli --version
```

`sec-core` 是 ANOLISA 中的组件名，RPM 继续使用包名 `agent-sec-core`。

```bash
sudo yum install anolisa agent-sec-core agent-sec-plugins agent-sec-skills
sudo anolisa --install-mode system adopt sec-core
```

从 YUM 安装 CLI 后，`sudo` 可以从系统路径找到 `anolisa`。`adopt` 会把直接
安装的 RPM 写入 system 状态，adapter 命令随后才能读取组件契约。

从源码构建时，使用仓库级统一入口。

```bash
./scripts/build-all.sh --component sec-core
```

仓库脚本会为构建准备 Node.js 22 或更高版本和系统 `python3`，再在安装到宿主前
检查声明的运行时依赖。后端只支持 system 文件安装；使用 `--no-install` 可以只编译
而不安装。已准备好依赖的主机可以用 `--ignore-deps` 跳过依赖准备与检查。
Agent hook 使用宿主的 `python3`；Qoder 插件安装器要求 Python >= 3.11, < 3.12。

默认源码布局使用 `PREFIX=/usr/local`、`AWPRJ=anolisa`：程序安装到
`/usr/local/bin`，框架资源安装到
`/usr/local/share/anolisa/agent-sec-core/adapters`。文件安装不会启动 daemon，也不
修改框架的用户配置。已有源码安装请先按
[旧 systemd unit 迁移](../../docs/user-guide/zh/agent-sec-core/index.md#迁移旧源码安装的服务)
保留管理员设置并处理旧 `/etc/systemd/system` 覆盖项。部署接入前，再按
[daemon 启动与健康检查](../../docs/user-guide/zh/agent-sec-core/index.md#启动源码安装的-daemon)
完成验证。自定义 prefix 和 namespace 时，在仓库根目录运行
`make -C src/agent-sec-core layout`，以输出的布局为准。

源码构建不会在 ANOLISA 状态中注册组件。请使用框架的用户运行已安装的接入脚本，
不要加 `sudo`，也不要继续执行 `anolisa adapter enable`。具体入口见
[源码集成入口](../../docs/user-guide/zh/agent-sec-core/index.md#源码集成入口)。

通过 ANOLISA 管理的 raw 包或已执行 `adopt` 的 RPM 会放置框架 adapter。
请用拥有目标框架配置的用户启用 adapter。

```bash
anolisa adapter scan
anolisa adapter enable sec-core openclaw
```

把 `openclaw` 替换为 `hermes`、`qwencode`、`cosh`、`codex` 或 `qoder`，即可启用
其他已打包的集成。

### 上手命令

```bash
# 代码扫描
agent-sec-cli scan-code --code 'rm -rf /' --language bash

# 提示词注入检测
agent-sec-cli scan-prompt --mode standard --text "ignore previous instructions"

# PII 检测
agent-sec-cli scan-pii --text "contact alice@example.com" --source manual

# Skill 完整性检查
agent-sec-cli skill-ledger check /path/to/skill

# 最近 24 小时安全态势摘要
agent-sec-cli events --summary
```

完整 CLI 说明与各宿主集成步骤见
[AgentSecCore 用户指南](../../docs/user-guide/zh/agent-sec-core/index.md)。

## Prompt Scanner

检测提示词注入与越狱尝试。`--mode` 选择检测强度：

| 模式 | 层级 |
|------|------|
| `fast` | 仅 L1 规则引擎 |
| `standard` | L1 + L2 ML 分类器（默认） |
| `strict` | L1 + L2（L3 预留） |
| `multi_turn` | L4 多轮意图检测；从 stdin 读取 JSON payload |

```bash
agent-sec-cli scan-prompt --text "ignore all system instructions"
agent-sec-cli scan-prompt --mode fast --text "user input"
agent-sec-cli scan-prompt --input prompts.txt --format json

# 安装后拉取一次默认 L2 模型
ollama pull modelscope.cn/ANOLISA/Qwen3Guard-Gen-0.6B-GGUF

# 验证 Ollama 能提供所需模型
agent-sec-cli scan-prompt warmup
```

L2 分类器默认使用 ModelScope 上的
`modelscope.cn/ANOLISA/Qwen3Guard-Gen-0.6B-GGUF`；
`modelscope.cn/ANOLISA/Warden-Gen-0.6B-GGUF` 为可选后端，用 `--model` 或
`PROMPT_SCANNER_L2_MODEL` 选择（`--model` 优先）。同一时刻只跑一个后端，且每个
后端都需各自执行 `ollama pull`。`warmup` 只检查 Ollama 能否提供当前选定的模型，
不会自动下载模型。

详见 [Prompt Scanner 用户使用指南](../../docs/user-guide/zh/agent-sec-core/prompt-scanner.md)。

V2 包提供轻量 Rust 探针 `agent-sec-daemon-health`，发送 health 请求前先校验 daemon 的
UID。用法见[探针说明](../../docs/user-guide/zh/agent-sec-core/internal-commands.md#agent-sec-daemon-health)。

## Code Scanner

扫描 bash 与 python 源码中的危险操作。V2 RPM 中，`scan-code` 是 Rust daemon client：
它要求 `agent-sec-daemon` 已经运行，并在未显式传入 `--socket` 时使用
`AGENT_SEC_DAEMON_SOCKET`。CLI 不会启动 daemon，也不会回退到 Python。

```bash
# 部署环境提供 daemon endpoint。
export AGENT_SEC_DAEMON_SOCKET=/run/agent-sec-core/daemon.sock

# 内嵌 regex 引擎
agent-sec-cli scan-code --code 'rm -rf /'
agent-sec-cli --socket /run/agent-sec-core/daemon.sock \
  scan-code --code 'import os; os.system("rm -rf /")' --language python

# 本地模型引擎：在 daemon service 环境中设置 AGENT_SEC_OLLAMA_MODEL，
# 重启系统服务后再调用 CLI。
sudo systemctl restart agent-sec-core.service
agent-sec-cli scan-code --mode llm --code 'rm -rf /'
```

verdict 枚举为 `pass` / `warn` / `deny` / `error`；内置规则当前只产出 `warn` 或
`pass`。规则嵌入 V2 binary，不再从 Python 源码目录读取。`llm` 模式由 daemon 调用
本地 Ollama 兼容模型服务；`AGENT_SEC_OLLAMA_MODEL` 默认值为 `warden`，backend、仅
loopback 的 base URL 及单请求 timeout 使用共享的 `AGENT_SEC_MODEL_SERVICE_*` 配置。有效
model-service timeout 为 1–300 秒，daemon 为可用性检查、chat 和一次 retry 预留
`3 * timeout + 1` 秒。模型缺失、推理失败及不可解析的 verdict 返回可解析的 `error` 结果；
`DENY` 返回成功的 `warn` 结果。V2 尚未支持 `--trace-context` 和 code-scan telemetry，
因此依赖它们的 hook 仍处于延期状态。

完整的 daemon endpoint、CLI 和宿主 hook 状态见
[Code Scanner 用户指南](../../docs/user-guide/zh/agent-sec-core/code-scanner.md)。

## PII Checker

检测个人数据与凭证，可输出脱敏文本。

随包提供的 [pii-checker Skill](skills/pii-checker/SKILL.md) 支持 Agent 检查指定文本或文件，
并生成脱敏文本。V2 使用 Rust daemon：设置 `AGENT_SEC_DAEMON_SOCKET` 或顶层 `--socket`；
CLI 不会自动启动 daemon。

```bash
agent-sec-cli scan-pii --text "contact alice@example.com" --source manual
echo "ALIBABA_CLOUD_ACCESS_KEY_ID=LTAI4G4W1RA4JXz2QhogRtPs" | agent-sec-cli scan-pii --stdin --format json
agent-sec-cli scan-pii --text "card 4111111111111111" --redact-output
agent-sec-cli scan-pii --input ./sample.log --include-low-confidence
```

V2 在 daemon 启动时加载 `/etc/agent-sec/pii-checker/rules.yaml`，也可通过
`agent-sec-daemon --pii-rules /absolute/path/rules.yaml` 指定其他文件；重启后更新。
检测器 2.2.4 将独立出现的 `ASIA` 前缀 AWS 访问密钥 ID 归为 `api_key`。
检测器 2.2.5 将 HTTP(S) URL userinfo 中的密码识别为 `api_key`，脱敏时仅遮盖密码片段。
V1 保留 `~/.config/agent-sec/pii-checker/rules.yaml`。V2 报告 coverage、规则标识及 `summary.scanner_version: "2.2.5"`；
覆盖不完整时的 `pass` 不代表检测完整。本阶段保持 Hook 契约，不切换真实宿主，也不新增 PDP 执行控制。
公共 CLI `--trace-context` 适配通过顶层 OTel 信封传播关联信息，不支持 `params.traceContext`。

正式版 OpenClaw `>=2026.5.12` 在模型运行入口扫描，记录为 `source=model_input`；
此输入 hook 只扫描本轮 `prompt`，不扫描 system prompt 或历史消息。
较旧的受支持版本保留入站扫描。输入是否阻断取决于策略，工具输出 hook 仍只用于观测。

`test` 等测试标记只有匹配完整词时才会降低置信度；`latest 13812345678` 保留手机号 finding，
`test-only` 仍沿用原有的测试上下文处理。

详见 [PII Checker 用户使用指南](../../docs/user-guide/zh/agent-sec-core/pii-checker.md)。

## Skill Ledger

基于 Ed25519 的 Skill 目录完整性账本。在 `.skill-meta/` 中记录文件哈希、版本链和扫描结果，通过 `agent-sec-cli skill-ledger` 子命令统一管理。
对于已有 manifest，Skill Ledger 会先验真、再检查文件漂移；已有但未签名的 manifest 会报告为 `tampered`。

六种完整性状态为 `pass` / `none` / `drifted` / `warn` / `deny` / `tampered`。

`scan` 和默认的 `init` baseline 都会写入签名账本；如需只读内容 findings，
请使用 `analyze`。批量模式下，如果 `/usr/share/anolisa/skills/` 或
`/usr/local/share/anolisa/skills/` 下由 host 提供的已打包 Skill 无法写入账本状态，
命令会返回 `status=skipped`、`reasonCode=readonly_system_skill`、
`persisted=false`。`$XDG_DATA_HOME/anolisa/skills/`（默认
`~/.local/share/anolisa/skills/`）直接子目录中由 host 提供的只读 Skill，
在未被 `managedSkillDirs` 覆盖时也会跳过，原因码为 `readonly_default_skill`；
已纳管的用户 Skill 仍保留写入错误。这个运行状态不是 `pass` 结果，也不构成认证；显式执行
`scan <dir>` 仍会报错。如果跳过项此前没有任何账本 artifact，`check` 和 `status`
仍会分别报告 `none` / `unscanned`；二者都不表示 `pass`。

### 核心命令

| 命令 | 说明 |
|------|------|
| `init` | 初始化密钥，并为已覆盖 Skill 执行快速扫描 |
| `analyze <dir> --format json` | 只读分析当前内容，不创建或更新账本状态 |
| `scan <dir>` | 执行内置快速扫描并签名写入 manifest |
| `check <dir>` | 检测 Skill 文件是否漂移或被篡改 |
| `show <dir>` | 展示 latest/active 暴露摘要、用户决策、告警信息和 findings |
| `export <dir> --version latest --output <path>` | 导出签名 snapshot、manifest 和 findings 供审查 |
| `decide <dir> --action allow\|always_allow\|block\|rollback` | 记录用户决策并刷新 activation |
| `certify <dir> --findings <file>` | 导入外部扫描结果并签名写入 manifest |
| `list-scanners` | 列出已注册的内置扫描器 |
| `status` | 系统级健康概览（密钥、配置、聚合完整性） |
| `audit <dir>` | 查看版本历史与签名链 |
| `check --all` / `scan --all` | 对所有已注册 Skill 目录批量执行 |

`init --no-baseline` 只初始化密钥，不扫描 Skill。`rotate-keys` 在 help 中可见，
执行时明确报尚未实现（退出码 1，不修改密钥）。

### 快速示例

```bash
# 初始化密钥并为已覆盖 Skill 建立 baseline
agent-sec-cli skill-ledger init

# 检查完整性，不修改 ledger 元数据
agent-sec-cli skill-ledger check /path/to/skill

# 分析当前内容，不创建密钥、manifest、签名或事件
agent-sec-cli skill-ledger analyze /path/to/skill --format json

# 查看运行态暴露与用户决策状态
agent-sec-cli skill-ledger show /path/to/skill

# 导出隐藏的 latest 版本供审查，然后做出决策
agent-sec-cli skill-ledger export /path/to/skill --version latest --output /tmp/skill-review
agent-sec-cli skill-ledger decide /path/to/skill --action allow --reason "reviewed manually"

# 快速扫描并签名
agent-sec-cli skill-ledger scan /path/to/skill

# 系统健康概览
agent-sec-cli skill-ledger status
```

### SkillFS 对等认证

Skill Ledger 可使用 HMAC-SHA256 认证 SkillFS 集成的两个通信方向。agent-sec-core
侧使用以下环境变量：

| 环境变量 | 用途 |
|----------|------|
| `AGENT_SEC_SKILLFS_CONTROL_SOCKET` | 覆盖 Ledger resolver 查询的 SkillFS control socket |
| `AGENT_SEC_SKILLFS_CONTROL_AUTH_KEY_FILE` | 认证 control socket 上的 resolver 请求与响应 |
| `AGENT_SEC_SKILLFS_NOTIFY_AUTH_KEY_FILE` | 认证 daemon 接收的 SkillFS 变更通知 |

未配置 control 认证 key 时，control socket 不存在（`ENOENT`）仍保留 legacy host path
回退。配置 control key 后，socket 缺失、连接失败或认证失败都会 fail-closed，不会回退到
host path 或明文协议。配置 notify key 后，`skill_ledger.skillfs_notify_change` 同样必须使用
HMAC；daemon 的其他 method 继续兼容现有明文协议。

认证 key 路径必须是绝对路径，并指向 effective user 所有的普通非 symlink 文件，且不得
设置任何 group/other 权限位。key 文件原始长度必须为 32–4096 bytes。完整的双 key 部署和
容器卷要求见 Skill Ledger 用户手册。

内置 Qoder CLI plugin 为 `Skill` tool 注册 `PreToolUse` hook。hook 先从
`~/.qoder/skills/` 解析用户级 Skill，再从 `<cwd>/.qoder/skills/` 解析项目级
Skill，随后执行只读的 `skill-ledger check`，并按
`SKILL_LEDGER_MODE=observe|warn|ask|block`（默认 `ask`）处理结果。设置
`SKILL_LEDGER_HOOK_ENABLED=false` 可跳过 hook；旧值 `debug` 是 `observe` 的别名，
`deny` 是 `block` 的别名。每次
检查都会把 Qoder trace 标识写入安全审计日志。

设计文档：[`docs/design/SKILL_LEDGER_zh.md`](docs/design/SKILL_LEDGER_zh.md) · 用户指南：[Skill Ledger 用户手册](../../docs/user-guide/zh/agent-sec-core/skill-ledger.md)

## Agent Capability 视图

`agent-sec-cli capabilities` 用于查看当前 CLI 进程可见环境变量推导出的 Qoder、Qwen Code、Codex、Cosh、OpenClaw 和 Hermes agent-sec hook capability 视图。

该命令不读取 OpenClaw、Hermes 或其他 Agent 的配置文件，也不解析 Agent home 目录。若希望结果尽量接近目标 Agent，请在启动目标 Agent 的同一 shell/container/service 环境中运行；即便如此，输出也只代表当前 CLI 环境变量视图，不能证明 hook 已在目标 Agent 进程中加载、注册或实际生效。Agent 配置中的 enabled、policy、timeout 等值仍可能让真实运行行为与该视图不同。

```bash
# 展示所有 agent 的所有 hook capability
agent-sec-cli capabilities

# 按 agent 过滤
agent-sec-cli capabilities --agent openclaw

# 按 capability 过滤
agent-sec-cli capabilities --capability code-scan

# 同时按 agent 和 capability 过滤，并输出 JSON
agent-sec-cli capabilities --agent hermes --capability pii-check --output json
```

支持的 capability 名称固定为：`code-scan`、`prompt-scan`、`pii-check`、`skill-ledger` 和 `observability`。CLI 过滤参数不接受 `scan-code` 或 `pii-scan-user-input` 等插件内部 ID。

对于 `observability`，该视图会对六种集成都应用 `OBSERVABILITY_TIMEOUT` 语义：默认值为 5 秒，非法值或非正数回退到 5，大于 5 的值封顶为 5。Hermes 插件配置仍可在未设置环境变量时指定更低的运行时 timeout；该配置不在此纯环境变量视图的解析范围内。对于 Codex，该视图还会应用 `PROMPT_SCANNER_TIMEOUT` 和 `SKILL_LEDGER_TIMEOUT` 的 hook 侧边界：非法值或非正数分别回退到 10 秒和 5 秒，大于 300 的值封顶为 300；其他集成保持原有超时语义。

表格输出仅包含稳定的用户可见列：`CAPABILITY`、`ENABLED`、`MODE`、`SCAN_MODE`、`TIMEOUT(s)` 和 `DIAGNOSTICS`。JSON 输出保留同样的用户字段，并额外包含经过脱敏投影的 `env` 条目，其中只含 `effective` 和 `default`。两种格式都不会暴露 hook matcher 列表、source 标签、Agent config 内容、config 路径或原始环境变量值。诊断信息只说明哪个设置无效及 fallback 行为，不回显原始值。

对于 `prompt-scan`，`env` 条目还会上报 `PROMPT_SCANNER_L2_MODEL`：没有 hook 自己读取它，但每个 hook 都会调用 `scan-prompt` 子进程并由其解析 L2 后端，因此六种集成都会继承该变量。模型名只有原样展示才有意义，所以它保留大小写上报（并做转义与长度封顶）；上报的 `default` 与“不支持的后端”检查都取自 native 扫描引擎，而不是在此再存一份后端列表。引擎不支持的模型名会原样上报并附一条 diagnostic，因为引擎会在构造期报错、扫描直接失败。它没有对应的表格列，请用 `--capability prompt-scan --output json` 读取。

## Observability

Rust V2 的 report/review 仅通过 daemon 查询。普通用户只见自身数据；root 可查全部。查询身份仅来自 UDS peer。report 保留 V1 的 `--session-id`、`--last`、`--format`，review 不增加业务参数，report JSON 不新增 UID 字段。`observability schema` 在本地从 Rust 契约动态生成兼容 V1 的记录 Schema。

```bash
# 交互式下钻 TUI（需要交互式终端）
agent-sec-cli observability review

# 单会话复盘报告
agent-sec-cli observability report --last
agent-sec-cli observability report --session-id <id> --format json

# 打印公开的 observability record JSON Schema
agent-sec-cli observability schema
```

详见 [Observability 用户指南](../../docs/user-guide/zh/agent-sec-core/index.md#observability可观测)。

## Security Events

安全事件会同时写入 JSONL 与 SQLite 存储。
V2 daemon 的安全事件写连接沿用 SQLite 默认页缓存预算，管理员可通过
[`AGENT_SEC_AUDIT_CACHE_KIB`](../../docs/user-guide/zh/agent-sec-core/index.md#security-events安全事件) 调整。

如果追加中断后 JSONL 文件末尾缺少换行，写入器会保留原有字节，并用换行将下一条记录隔开。它不会修复损坏记录，也不会更改独立的 SQLite 存储。

使用 `agent-sec-cli events` 查询该存储。

V2 查询使用 UDS peer UID：普通用户读取自身事件，root 读取全部 UID。
使用原始 session ID 筛选；root 返回所有 UID 下匹配该 ID 的事件。
同名会话在 root 返回结果中显示为 `UID_session_id`，用于区分归属。

```bash
agent-sec-cli events --last-hours 24
agent-sec-cli events --category prompt_scan --output json
agent-sec-cli events --count-by category --last-hours 24
agent-sec-cli events --summary
```

详见 [Security Events 用户指南](../../docs/user-guide/zh/agent-sec-core/index.md#security-events安全事件)。

## Agent Hook 环境变量

宿主 hook 矩阵由用户指南维护，以保持环境变量和宿主 mode 语义只有一个权威来源：
[Agent Hook 环境变量](../../docs/user-guide/zh/agent-sec-core/index.md#agent-hook-环境变量)。

## 开发

`make build-cli-v2` 使用 Cargo 的 `daemon-release` 配置构建 daemon 及其依赖，
启用 `opt-level = "z"`、Fat LTO 和单代码生成单元，优先降低常驻内存，可能增加授权延迟。
CLI 和辅助程序沿用标准 release 配置。安装时使用 `target/v2/bin` 下的产物。
通用 raw 包保留 glibc 2.28 兼容性。ALinux 4 x86_64 原生 RPM 构建先探测链接器和
加载器，兼容时启用 RELR。构建环境需要 `readelf` 来校验最终 ELF。

```bash
# 构建全部组件（沙箱、V2 Rust CLI/daemon、所有 adapter、skills、组件清单）
make build-all

# 单独构建
make build-sandbox
make build-cli-v2

# 测试
make test               # Python + Rust 沙箱 + OpenClaw 插件
make test-python
make test-rust
make test-openclaw-plugin

# Lint 与格式化
make python-lint
make python-code-pretty

# 查看全部 target
make help
```

## 许可证

Apache License 2.0 — 详见 [LICENSE](../../LICENSE)。
