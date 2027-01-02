# AgentSight

[English](README.md)

基于 eBPF 的 AI Agent 可观测性工具，在 Linux 系统上提供零侵入式的 LLM API 调用监控、Token 用量统计、进程行为追踪和 SSL/TLS 流量捕获。AgentSight 是 [ANOLISA](../../README_zh.md) 的可观测性组件。

> **macOS** 支持本地轨迹采集（`trace`）、Dashboard（`serve`）和文件元数据检查（`check-writes`）。macOS 也可采集进程资源数据。eBPF 流水线需要 Linux。

## 特性

- **零侵入式监控** — 通过 eBPF 内核探针捕获事件，无需修改 Agent 代码或配置。
- **SSL/TLS 流量解密** — 基于 uprobe 拦截 OpenSSL/GnuTLS 库调用，捕获加密连接的明文 HTTP 流量。
- **LLM Token 精确计量** — 集成 Hugging Face tokenizer，支持 Qwen 等系列模型的精确 Token 计数。
- **AI Agent 自动发现** — 扫描 `/proc` 并监控 `execve` 事件，动态检测系统上运行的 AI Agent 进程。
- **流式响应支持** — 解析 Server-Sent Events (SSE)，追踪 LLM 流式响应。
- **审计日志** — 完整记录 LLM 调用和进程操作的结构化审计轨迹。
- **云端集成** — 原生支持导出至阿里云 SLS（日志服务）进行集中化日志分析。
- **GenAI 语义事件** — 构建 LLM 调用、工具使用和 Agent 交互的结构化语义事件。

## 架构

AgentSight 采用统一的数据流水线架构：

```
┌──────────┐    ┌────────┐    ┌────────────┐    ┌──────────┐    ┌───────┐    ┌─────────┐
│  Probes  │───▶│ Parser │───▶│ Aggregator │───▶│ Analyzer │───▶│ GenAI │───▶│ Storage │
└──────────┘    └────────┘    └────────────┘    └──────────┘    └───────┘    └─────────┘
  eBPF 事件      HTTP/SSE      请求-响应          Token/审计      语义         SQLite /
  (内核态)       结构化提取     关联聚合           信息提取        事件构建     SLS 导出
```

| 阶段 | 说明 |
|------|------|
| **Probes** | eBPF 程序（sslsniff、proctrace、procmon）通过 ring buffer 捕获内核事件 |
| **Parser** | 提取结构化的 HTTP 消息、SSE 事件和进程执行数据 |
| **Aggregator** | 关联请求-响应对；通过 LRU 缓存追踪进程生命周期 |
| **Analyzer** | 生成审计记录、Token 使用统计和 LLM API 消息 |
| **GenAI** | 将结果转换为语义事件（LLM 调用、工具使用、Agent 交互） |
| **Storage** | 通过 `DatabaseManager` 打开 typed SQLite Store，执行 schema-aware 生命周期策略，并可选上传至阿里云 SLS |

### eBPF 探针

| 探针 | 源文件 | 说明 |
|------|--------|------|
| **sslsniff** | `src/bpf/sslsniff.bpf.c` | 通过 uprobe 挂钩 SSL_read/SSL_write，捕获加密连接的明文数据 |
| **proctrace** | `src/bpf/proctrace.bpf.c` | 追踪 execve 系统调用，捕获命令行参数，构建进程树 |
| **procmon** | `src/bpf/procmon.bpf.c` | 轻量级进程监控，追踪进程创建/退出事件（用于 Agent 发现） |

### 项目结构

```
agentsight/
├── src/
│   ├── bpf/            # eBPF C 程序（sslsniff、proctrace、procmon）
│   ├── probes/         # eBPF 探针管理和事件轮询
│   ├── parser/         # HTTP、SSE 和进程事件解析器
│   ├── aggregator/     # 请求-响应关联和进程聚合
│   ├── analyzer/       # Token 提取、审计记录、消息解析
│   ├── genai/          # GenAI 语义事件构建器和 SLS 上传器
│   ├── storage/        # 基于 SQLite 的存储（审计、Token、HTTP、GenAI）
│   ├── discovery/      # AI Agent 进程扫描器（/proc + eBPF）
│   ├── tokenizer/      # HuggingFace tokenizer 集成，用于 Token 计数
│   ├── local/          # macOS 专用：轨迹查看器服务器 + 采集器调度
│   ├── bin/            # CLI 入口（agentsight 及子命令）
│   ├── unified.rs      # 主流水线编排器
│   ├── database.rs     # typed Store 清单与维护所有权
│   ├── config.rs       # 统一配置管理
│   └── event.rs        # 统一事件类型定义
├── crates/
│   └── agentsight-sqlite-lifecycle/ # 无业务模型依赖的 SQLite 生命周期原语
├── Cargo.toml
├── build.rs            # 为三个探针生成 eBPF skeleton
└── agentsight.spec     # RPM 打包规范
```

## CLI 命令

可用 [`agentsight check-writes`](../../docs/user-guide/zh/agentsight/cli-reference.md#agentsight-check-writes) 核查指定日志是否反复重写。Linux 和 macOS 上均可开启[资源监控](../../docs/user-guide/zh/agentsight/data-and-storage.md#资源异常)，发现最后一次模型调用之后的持续高 CPU 或高写入。

> `token`、`audit`、`discover`、`metrics`、`interruption`、`skill-metrics`、`summary` 依赖 Linux eBPF，在 macOS 上不可用。`trace` 和 `serve` 跨平台可用：Linux 上 `trace` 运行完整 eBPF 管线，macOS 上采集轨迹，并可按需监测进程资源。

### `agentsight trace`

启动 AI Agent 活动追踪。

**Linux**：完整 eBPF 追踪（probes → parser → aggregator → storage）。若 `features.trajectory_collection.enabled` 开启，同时运行轨迹采集器。

**Linux 无特权环境**：`--no-ebpf` 跳过探针，仅运行轨迹采集器，使无特权沙箱与容器同样可以采集轨迹。采集器支持 Claude Agent SDK/Claude Code、Qoder、Codex 和 Cursor JSONL 会话，以及 Hermes `state.db`；非标准 SDK 配置目录通过 `CLAUDE_CONFIG_DIR` 暴露，多租户工作区根目录通过 `features.trajectory_collection.scan_dirs` 指定。该参数会强制启用轨迹采集，不受 `features.trajectory_collection.enabled` 影响，因为此模式下它是唯一的数据来源。依赖 eBPF 的数据 —— Token 计量、审计事件、中断检测 —— 在此模式下不可用。

**macOS**：可选进程资源监测。轨迹采集器扫描本地 JSONL 会话文件（Claude Code、Qoder、Codex、Cursor），转换为 ATIF v1.7 格式，存入 `trajectories.db`。无 eBPF。

```bash
# 前台模式
sudo agentsight trace

# 仅轨迹采集 — 无需 root，无需 CAP_BPF
agentsight trace --no-ebpf

# 守护进程模式
sudo agentsight trace --daemon
```

> 使用 `--no-ebpf` 时，`trajectories.db` 在共享数据目录可写时写入该目录，否则写入 `$HOME/.local/share/agentsight/`。启动输出会打印实际路径和对应的 `serve --db` 命令。

SLS 导出通过 `SLS_LOGTAIL_FILE` 或 `agentsight.json` 中的 `runtime.sls_logtail_path` 配置，不是 `agentsight trace` 的命令行参数。详见[配置指南](../../docs/user-guide/zh/agentsight/configuration.md#外部日志导出)和[数据与存储](../../docs/user-guide/zh/agentsight/data-and-storage.md#外部日志导出)。

### `agentsight token`

查询 Token 用量数据。

Linux systemd 服务写入的数据由 root 管理，查询时需要使用 `sudo`。

```bash
# 查看今日 Token 用量
sudo agentsight token

# 本周用量，与上周对比
sudo agentsight token --period week --compare

# 按角色和类型的详细分解
sudo agentsight token --detail

# JSON 格式输出
sudo agentsight token --json
```

### `agentsight audit`

查询审计事件（LLM 调用、进程操作）。

```bash
# 查看最近的审计事件
agentsight audit

# 按 PID 和事件类型过滤
agentsight audit --pid 12345 --type llm

# 汇总统计
agentsight audit --summary

# 读取从其他主机拷贝来的数据库
agentsight audit --db /backup/agentsight/agentsight.db
```

### `agentsight serve`

启动 HTTP API 服务器，同时提供嵌入式 Dashboard UI。

> **macOS**：从 `trajectories.db` 读取数据（由 `agentsight trace` 写入）。可用 `--config` 为 trace 和 serve 选择相同的存储目录。

```bash
# 使用默认配置启动（绑定到 127.0.0.1:7396）
agentsight serve

# 绑定到所有网络接口并指定端口
agentsight serve --host 0.0.0.0 --port 8080

# 指定数据库文件路径（仅 Linux）
agentsight serve --db /path/to/genai_events.db
```

### `agentsight discover`

发现系统上运行的 AI Agent。

```bash
# 扫描运行中的 Agent
agentsight discover

# 列出所有已知 Agent 类型
agentsight discover --list-known

# 详细输出（包含可执行文件路径）
agentsight discover --verbose
```

## Dashboard

Dashboard 是基于 React 的 Web 可视化界面，用于查看对话历史、Trace 详情和 Token 统计数据。它在编译时嵌入到 `agentsight serve` 二进制文件中。Dashboard 默认根据浏览器语言选择 UI 语言；你可以手动切换语言，选择会被持久化并在刷新后保持。

### 构建 Dashboard

```bash
cd src/agentsight

# 构建前端并输出到 frontend-dist/（cargo build 前必须先执行）
make build-frontend

# 再单独构建包含嵌入 UI 的 Rust 二进制
make build-binary

# 或一步完成
make build-all
```

### 场景一 — 同时采集数据并查看 Dashboard

**Linux**（eBPF + 轨迹采集器）：

在两个终端中分别运行追踪器和 API 服务器：

```bash
# 启动前台 tracer 前，先停止软件包提供的服务
sudo systemctl stop agentsight.service

# 终端 1：启动 eBPF 追踪（写入 SQLite）
sudo agentsight trace

# 终端 2：启动 API 服务器（读取同一 SQLite 文件）
sudo agentsight serve
```

**macOS**（仅轨迹采集）：

```bash
# 终端 1：启动轨迹采集（扫描 JSONL → trajectories.db）
agentsight trace

# 终端 2：启动 API 服务器（读取 trajectories.db）
agentsight serve
```

在浏览器中打开 `http://127.0.0.1:7396`，Dashboard 会随新数据自动刷新。

> **在远程服务器上运行？** 绑定到所有网络接口，通过服务器公网 IP 访问：
> ```bash
> agentsight serve --host 0.0.0.0 --port 7396
> ```
> 然后在本地浏览器中打开 `http://<服务器公网IP>:7396`。
> 请确保服务器防火墙 / 安全组已放行 7396 端口。

### 场景二 — 仅查看历史数据

无需启动追踪，直接指向已有数据库启动服务器：

```bash
agentsight serve --db /path/to/genai_events.db
```

打开 `http://127.0.0.1:7396` 即可浏览已记录的对话和 Trace。

### Dashboard 开发

如需在不重新构建 Rust 二进制的情况下迭代前端：

```bash
cd src/agentsight/dashboard
npm install
npm run dev          # 在 http://localhost:3004 启动 webpack-dev-server
```

停止开发服务器后，回到 AgentSight 目录，重新构建包含最新界面的二进制文件。

```bash
cd ..
make build-frontend && cargo build --release
```

### 资源 benchmark（Linux）

[`scripts/benchmark/single_run/resource_run.sh`](scripts/benchmark/single_run/resource_run.sh)
可指定 Agent 数量和输出 tok/s 来测量 AgentSight RSS 和 CPU，默认 32 个 Agent、每路 100 tok/s、60 秒。
脚本会打印平均/峰值 RSS、整机内存占比、平均/P95/峰值 CPU（100% = 一个逻辑核）和负载/采集校验，
协作式 CPU 调度默认开启，目标为一个逻辑核的 25%，可能延迟投递；
`--cpu-budget-percent N` 可覆盖配置中的目标（`0` 关闭）。
正式负载窗口与尾部收流分别统计，并通过
`--ab --baseline REF --candidate REF` 支持 Git A/B 对比。`--ring-buffer-mb N` 可指定 Ring Buffer 大小；探针计数发现丢事件时，对比结果判为无效。采集需要 root 或 eBPF capabilities，
脚本默认请求 sudo。一键命令、工作区快照和报告说明见 [benchmark 使用指南](scripts/docs/BENCHMARK_USAGE_zh.md)。

添加 `--ffi` 可构建并测量最小 C FFI consumer；`--ffi-api typed|v2` 选择 typed 回调（默认）
或 JSON envelope 回调。`--candidate-lib PATH` 和 `--baseline-lib PATH` 支持已有动态库。
测量包含 AgentSight 线程、FFI 数据转换、凭证转发及少量 C 宿主基础开销。
FFI 就绪和采集校验直接使用回调凭证，不依赖 SQLite 存储。


## 快速开始

### 环境要求

#### 系统软件包

构建前需安装以下系统软件包：

**Anolis OS / CentOS / RHEL:**
```bash
sudo yum install -y openssl-devel elfutils-libelf-devel perl-IPC-Cmd libbpf-devel clang llvm bpftool
```

**Ubuntu / Debian:**
```bash
sudo apt install -y pkg-config libssl-dev libelf-dev libbpf-dev clang llvm linux-tools-common
```

| 软件包 | 用途 |
|--------|------|
| `openssl-devel` | OpenSSL 本地编译（通过 `openssl = { features = ["vendored"] }` 使用） |
| `elfutils-libelf-devel` | libbpf-sys crate（提供 `gelf.h`、`libelf.h`） |
| `perl-IPC-Cmd` | OpenSSL 源码构建（Perl IPC::Cmd 模块） |
| `libbpf-devel` | eBPF 程序编译和加载 |
| `clang` / `llvm` | eBPF C 程序编译为 BPF 字节码 |
| `bpftool` | eBPF skeleton 生成 |

可使用包含的依赖检查脚本验证：
```bash
./scripts/check-deps.sh
```

#### 版本要求

| 组件 | 版本 |
|------|------|
| Linux 内核 | >= 5.8（需要 BTF 支持） |
| Rust | >= 1.80 |
| clang / llvm | >= 11（用于 eBPF 编译） |
| libbpf | >= 0.8 |

### 通过 Anolisa 安装

```bash
sudo anolisa --install-mode system install agentsight
```

AgentSight 需要 Linux system mode。该命令会一并安装 AgentSight 服务和
`agentsight-enforcer` 服务。

Enforcer 对文件 open/write 和 connect 的阻断还要求内核启用 BPF LSM，并加载对应的 hook。
上述操作缺少阻断能力时，策略会被拒绝，详见[集成指南](../../docs/user-guide/zh/agentsight/integrations.md#agentsight-enforcer风险拦截)。

### 通过 RPM 安装

```bash
sudo yum install agentsight
```

安装内容：
- `/usr/bin/agentsight` — CLI 可执行文件
- `/usr/bin/agentsight-enforcer` — ActPlane 强制执行引擎
- `/usr/bin/agentsight-start` — trace/serve 监督脚本
- `/usr/lib/systemd/system/agentsight.service` — AgentSight systemd 单元
- `/usr/lib/systemd/system/agentsight-enforcer.service` — 强制执行 systemd 单元
- `/usr/share/agentsight/adapters/dsh/` — DSH 插件资源，来自弱依赖推荐的 `agentsight-plugins`；
  关闭弱依赖时不会安装

RPM 是 Linux system 包。两个单元会随包安装；当两个单元都运行时，
AgentSight 会排在 enforcer 之后启动。

### 启动服务

准备开始采集时，再启动主服务。

```bash
sudo systemctl enable --now agentsight.service
sudo systemctl status agentsight.service
```

主服务会一起运行 eBPF trace 和 Dashboard，并按顺序带起 enforcer 依赖。
服务进入 active 状态后，打开 `http://localhost:7396`。

该单元以 root 身份和 `UMask=0077` 运行，因此
`/var/log/sysak/.agentsight` 中的数据仅 root 可读。查询服务数据或读取
Dashboard 访问信息时需要使用 `sudo`。启动前台 tracer 前也要先停止该单元。

### Kubernetes DaemonSet

如需在 Kubernetes 中进行节点级采集，使用 `src/agentsight/packaging/` 下的
DaemonSet 清单与运行时镜像（`k8s/daemonset.yaml` 与 `docker/Dockerfile`）。
前置条件与验证步骤见
[部署指南](../../docs/user-guide/zh/agentsight/deployment.md#kubernetes-daemonset节点级)。

### 从源码构建

```bash
cd src/agentsight

# 验证依赖（推荐）
./scripts/check-deps.sh

# 构建内嵌 Dashboard 的 Rust 二进制
make build-all
```

二进制文件输出至 `target/release/agentsight`。在受支持的 Linux 系统上，
`make build-all` 还会调用 `scripts/build-enforcer.sh`，以构建经验证的
ActPlane enforcer，输出到每次新建的独立目录。脚本打印其绝对路径；保留相邻的
`.sha256` 凭据，并将该路径作为 `ENFORCER_BIN` 传给 raw 打包器。
共享目录中的 `target/release/agentsight-enforcer` 不代表经验证的本次构建结果。
`make build-mac` 不会构建 enforcer。

Linux 交叉构建通过 `scripts/build-enforcer.sh --target
<aarch64-unknown-linux-gnu|x86_64-unknown-linux-gnu>` 显式选择目标；不传参数时
保持宿主构建。`CARGO` 可指定准备好的 Cross 包装入口，但必须遵守指定目标。
两种 Linux 架构使用相同 raw 包布局及源码自有的
`packaging/anolisa/raw/component.toml`。macOS ARM64 使用
`packaging/anolisa/raw/component.macos.toml`，仅包含主程序。
从 Linux 交叉构建 macOS 时使用 `--no-default-features --features server`，
以跳过可选的 `bpf-build` 宿主依赖。
打包器消费凭据并完成打包后，才可清理本次 enforcer 独立目录。

> `cargo build --release` 只编译 Rust，不会重新构建内嵌的 Dashboard UI，因此面向用户的构建请使用 `make build-all`。

### GitHub 预构建产物

Release Preview 从选定的源码提交构建 Linux x86_64、Linux ARM64 与 macOS ARM64；
正式发布还要求 `sight/v<版本>` 指向该提交。每个平台输出
`agentsight-<版本>-<系统>-<架构>.tar.gz`、其 `.sha256`、CycloneDX `.cdx.json`
SBOM 及 SBOM 的 `.sha256`，共 12 个文件。Linux 保持 glibc 2.28 基线，
macOS ARM64 保持 11.0 基线。
Action 构建内嵌前端，并调用同一提交中的组件打包器与契约。Linux SBOM 包含
经校验 enforcer 的实际依赖图。正式发布前下载核验三个平台的完整产物集合；
该验证不代表 ARM64 真实内核上的 eBPF 验证。

### macOS 构建

macOS 构建 `agentsight trace`（轨迹采集器）和 `agentsight serve`（Dashboard 查看器）。不需要 libbpf、clang/llvm、内核头文件、root 权限或 Linux BPF capabilities。

**依赖要求：**

| 组件 | 版本 | 用途 |
|------|------|------|
| Rust | >= 1.80 | 编译 Rust 代码 |
| Node.js | >= 16 | 前端构建 |
| npm | >= 8 | 前端依赖管理 |

**构建步骤：**

```bash
cd src/agentsight

# 构建前端和 macOS 二进制
make build-mac
```

二进制文件输出至 `target/release/agentsight`。

**macOS 使用：**

```bash
# 终端 1：采集轨迹（扫描 JSONL → trajectories.db）
agentsight trace

# 终端 2：启动 Dashboard + 轨迹查看器
agentsight serve

# 或自定义 host/port
agentsight serve --host 0.0.0.0 --port 8080
```

打开 `http://127.0.0.1:7396` 查看 Dashboard。`trace` 扫描本地 AI Agent 会话文件（Claude Code、Qoder、Codex、Cursor），转换为 ATIF 轨迹存入 `trajectories.db`。`serve` 从同一数据库读取数据展示。

> **macOS 限制**：eBPF 相关命令（`discover`、`token`、`audit`、`metrics`、`interruption`、`skill-metrics`、`summary`）仅 Linux 可用。macOS 上 trace 和 serve 均支持 `--config`，开启采样后进程资源记录保存在 `genai_events.db` 中。

### 开始追踪

```bash
# 需要 root 权限以加载 eBPF 程序
sudo agentsight trace
```

## 离线分析

独立分析器和批处理脚本可用 `--stats-only` 运行本地 perf/cost 统计，无需凭据或模型请求。
用法和限制见 [CLI 参考](../../docs/user-guide/zh/agentsight/cli-reference.md)。

## 配置

AgentSight 通过 `agentsight.json` 配置文件进行统一管理（默认路径 `/etc/agentsight/config.json`，若不存在则使用内嵌默认值）。

默认配置包含 Qoder CLI 发现规则和旧版 `*.qoder.sh` 网关。
在 Linux 上，现有 TLS 探针将解码后的请求、原生 session ID、工具调用及
封装 SSE 中的 Token 用量交给观测流水线。已有配置的迁移方法和协议覆盖边界
见[配置指南](../../docs/user-guide/zh/agentsight/configuration.md)。

在 Linux 上，可通过可选的 `ws_ckpt` 配置连接本机的快照守护进程。回滚默认关闭。
详见[工作区快照配置](../../docs/user-guide/zh/agentsight/configuration.md#工作区快照后端linux)。

### SQLite 存储（`storage`）

`agentsight.json` schema v5 为每个 AgentSight 自有 SQLite 存储统一使用 `retention_days`、
`max_db_size_mb` 和 `check_interval_secs` 三个策略项；值为 `0` 时分别关闭按时间、按容量或定时维护。
主库与 GenAI 库默认每 60 秒维护一次，复用、因果与拦截库也有独立策略。每个长期运行进程最多使用一个
轻量维护线程顺序调度该进程负责的数据库，`trace` 与 `serve` 再通过逐库锁协调。清理先删除过期记录，
通过 checkpoint gate 后才按容量淘汰；物理占用超过阈值时，以逻辑占用降至 90% 为目标。自动维护不执行
`VACUUM`，释放页留在 freelist 供后续写入复用。Dashboard 设置页会展示策略、容量、覆盖范围与 worker
健康状态，但不返回数据库路径。详见
[配置指南](../../docs/user-guide/zh/agentsight/configuration.md#sqlite-存储策略)。

### 功能开关（`features`）

各功能默认值见下表。可通过 `agentsight.json` 的 `features` 区块关闭可选功能，以降低内存和 I/O 开销：

| 功能 | JSON 路径 | 默认值 | 说明 |
|------|-----------|--------|------|
| Token 统计 | `features.token_stats` | `true` | 核心功能，不建议关闭 |
| 本地 Tokenizer | `features.tokenizer.enabled` | `false` | HuggingFace 模型 fallback 计数（每个模型 50–100 MB） |
| Session 映射 | `features.session_mapping.enabled` | `true` | responseId → sessionId 关联（LRU 10,000 条） |
| SQLite 存储 | `features.sqlite_storage.enabled` | `true` | 持久化到磁盘 SQLite；关闭后用内存 noop store |
| 资源采样 | `features.resource_sampling` | `false` | Linux 和 macOS 每秒采集 CPU、RSS 和写入计数，依赖 SQLite。 |
| 自动热点文件诊断 | `features.auto_file_diagnosis` | `false` | 磁盘异常时诊断 15 秒。Linux 统计文件写入量，macOS 记录可写文件线索。只开启资源采样时，可在 Dashboard 手动发起诊断。修改开关后重启 trace。 |
| 中断检测 | `features.interruption_detection.enabled` | `true` | 死循环 / 崩溃 / 上下文溢出检测 |
| 审计 | `features.audit` | `true` | LLM 调用审计事件持久化 |
| Token 消费 | `features.token_consumption` | `false` | 聚合 Token 消费记录 |
| SLS Logtail | `features.sls_logtail` | `false` | 本身不会开启导出；Logtail 文件由 `SLS_LOGTAIL_FILE` 或 `runtime.sls_logtail_path` 启用（见上文 trace 示例） |
| 轨迹采集 | `features.trajectory_collection.enabled` | `false` | 定时扫描 Qoder/QoderWork 会话 JSONL，转 ATIF v1.7 存入 `trajectories.db`（仅 trace 模式；`scan_interval_secs` 默认 30，`scan_dirs` 可覆盖扫描目录） |

### 运行时资源上限（`runtime_limits`）

通过 `runtime_limits` 配置缓冲区上限，防止内存无限增长：

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `event_channel_capacity` | 10,000 | Probe → 事件通道的有界容量 |
| `event_channel_policy` | `"backpressure"` | 通过字节限额后等待队列槽位；也支持 `drop_newest` 与 `sample:N` |
| `event_channel_max_bytes_mb` | 64 | 排队事件的字节预算（单条 SSL 记录可达 4 MiB，仅靠槽位数无法限定内存）|
| `pending_genai_max_count` | 1,000 | 等待 session_id 的最大事件数 |
| `pending_genai_max_bytes_mb` | 16 | 等待 session_id 的最大字节数 |
| `pid_cache_size` | 1,024 | PID → agent_name 的 LRU 缓存大小 |
| `connection_capacity` | 128 | HTTP 连接缓存条目数；至少设为预计并发连接数，并重启采集 |
| `max_connection_body_mb` | 8 | 单 HTTP 连接 body 缓冲上限 |
| `connection_idle_timeout_secs` | 60 | SQLite pending snapshot 的空闲软超时 |
| `connection_hard_timeout_secs` | 300 | 空闲硬超时：输出不完整记录并释放状态；0 关闭该超时 |
| `connection_max_bytes_mb` | 64 | HTTP/1 与 HTTP/2 共用的 payload 保留预算 |
| `ffi_channel_max_bytes_mb` | 64 | FFI payload 预算，包含执行中的 callback |
| `max_sse_retained_mb` | 2 | 单流 SSE payload 上限 |
| `retain_raw_sse` | `false` | 为 raw 导出或调试保留原始 SSE 序列 |
| `ring_buffer_mb` | 64 | eBPF Ring Buffer 大小（必须为 2 的幂） |

仅投递语义事件时，SSE delta 会增量归约，原始 TLS buffer 在流结束前即可释放。
最近 5 秒活跃的在途连接受容量驱逐保护，包括请求组装和等待响应阶段；所有条目均受保护时拒绝新连接，
标记 `abandon_reason=capacity_rejected`。HTTP/1 调用完成后仅保留连接标识与时间，将名额保留 5 秒，
供下一次 keep-alive 请求复用，不保留 payload。资源移除仅输出有界元数据，包含 `incomplete=true` 和
`metadata_only=true`；硬字节上限仍可强制回收。Probe 与 FFI 队列同时执行条数和字节限额，
并记录被拒绝的事件数。这些预算约束保留的 payload；评估进程 RSS 时，
还应计入 ring buffer、解码器工作内存及 allocator 开销。超时、raw 捕获与过载语义见
[配置参考](../../docs/user-guide/zh/agentsight/configuration.md#运行时上限)。

配置 schema v5 随包提供上述默认值。启动升级时会备份并整体替换旧配置，自定义规则与设置需从备份恢复。
实现说明见 [HTTP payload 所有权与内存限额](docs/design/payload-memory_zh.md)。

### 运行时指标导出

设置 `AGENTSIGHT_METRICS_FILE` 可将 Prometheus 运行时指标写入文件。
`AGENTSIGHT_METRICS_INTERVAL_SECS` 控制两次更新之间的最短间隔，单位为正整数秒
（默认 `1` 秒）。退出时会额外写入最终快照，不受此间隔限制。未启用指标文件时，
间隔设置不会生效。

### 最小内存配置示例

如需在资源受限环境下运行，可关闭非必要功能并缩小 ring buffer：

```json
{
  "features": {
    "token_stats": true,
    "tokenizer": { "enabled": false },
    "session_mapping": { "enabled": false },
    "sqlite_storage": { "enabled": false },
    "interruption_detection": { "enabled": false },
    "audit": false,
    "token_consumption": false,
    "sls_logtail": false
  },
  "runtime_limits": {
    "ring_buffer_mb": 8,
    "event_channel_capacity": 5000,
    "pending_genai_max_count": 500,
    "pending_genai_max_bytes_mb": 32
  }
}
```

> 此配置下 idle 状态 RSS 约 24–30 MB，有事件流量时约 35–40 MB。

## ATIF 导出

使用 `scripts/batch-analyze.py --export-atif DIRECTORY` 可在本地保存转换后的 Claude/Qoder ATIF，无需启动分析器。
用法和限制见 [CLI 参考](../../docs/user-guide/zh/agentsight/cli-reference.md)。

## 支持的 LLM 提供商

Token 解析支持多种 LLM API 格式：

- OpenAI / OpenAI 兼容 API
- Anthropic（Claude，包括缓存 Token 处理）
- Google Gemini
- 通义千问 Qwen（支持原生 Chat Template）

## 批量分析并发

批处理脚本可显式启用 `--jobs 1..8`（默认 1），限制并发调用数，并按原始顺序输出结果。
`--limit` 仅接受非负整数；`0` 表示不处理文件。
用法和限制见 [CLI 参考](../../docs/user-guide/zh/agentsight/cli-reference.md)。

## 项目起源

本项目源于 [https://github.com/eunomia-bpf/agentsight.git](https://github.com/eunomia-bpf/agentsight.git)。

## 许可证

Apache License 2.0 — 详见 [LICENSE](../../LICENSE)。

可通过可选的 `tokenless_api` 配置记录远程 Tokenless 统计数据，详见[配置](../../docs/user-guide/zh/agentsight/configuration.md#tokenless-统计-api)。
