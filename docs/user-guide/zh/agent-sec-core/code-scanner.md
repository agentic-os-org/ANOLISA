# Code Scanner Hook 配置

Code Scanner hook 会在 shell 或代码工具执行前进行检查，并复用各 Agent 宿主现有的 hook 交互模式。环境变量只选择已有行为，不会为宿主插件新增此前不存在的审批或阻断返回。

## 安装

```bash
# 首选（需要 system mode）
sudo anolisa --install-mode system install sec-core

# 备选（已配置 YUM 源的 Alinux 系统）
sudo yum install agent-sec-core

# 源码构建（仅开发者）
cd src/agent-sec-core
make build-cli
```

按照 [AgentSecCore 快速开始](index.md) 安装或部署所用 Agent 的 adapter。

## V2 CLI 接口

在 V2 RPM 中，`agent-sec-cli scan-code` 是连接已运行 `agent-sec-daemon` 的 Rust client。
部署环境通过 `AGENT_SEC_DAEMON_SOCKET` 提供 daemon endpoint；绝对路径 `--socket`
优先于该变量。CLI 不会启动 daemon，也不会回退到 V1 Python 实现。

```bash
export AGENT_SEC_DAEMON_SOCKET=/run/agent-sec-core/daemon.sock

# 扫描 Bash（默认语言）或 Python 源码。
agent-sec-cli scan-code --code 'rm -rf /tmp/test'
agent-sec-cli --socket /run/agent-sec-core/daemon.sock \
  scan-code --code 'import os; os.system("rm -rf /")' --language python
```

V2 默认引擎使用内嵌 regex 规则。`--mode llm` 会将扫描发送到 daemon 的本地
Ollama 兼容模型服务。`--mode` 只接受 `regex` 或 `llm`；其它值会在联系 daemon 前
由 CLI 本地以用法错误拒绝。V2 尚未支持 `--trace-context` 或写入 code-scan telemetry；依赖
这些能力的 Agent hook 会在完成迁移前保持延期状态。

对于 Bash 输入，`regex` 会检查完整命令，并按源码顺序检查每个识别到的内联解释器载荷。
引号内的示例文字和注释不会触发 Python 扫描，但双引号内的命令替换可以触发。
例如，`echo "$(python3 -c 'print(1)')"` 报告 `language=python`，而
`echo "python3 -c 'print(1)'"` 报告 `language=bash`。扫描器只分析源码，不执行这些命令。

### 输入来源通道

`scan-code` 只接受一个来源。`--code` 通过命令行参数传入源码，行为与 V1 相同；由于
单个参数受 `MAX_ARG_STRLEN` 限制（Linux 上为 128 KiB），较大的源码应使用文件或
stdin：

```bash
# 从 UTF-8 文件读取源码。CLI 只在本地解析路径，绝不会把路径发给 daemon。
agent-sec-cli scan-code --code-file ./large.py --language python

# 从 stdin 读取到 EOF；--code-stdin 是等价别名。
cat ./large.py | agent-sec-cli scan-code --stdin --language python
```

`--code`、`--code-file` 和 `--stdin` 互斥。非空的 `--code` 与 `--code-file` 或
`--stdin` 同时出现，或 `--code-file` 与 `--stdin` 同时出现，都会在访问 daemon 前
报错。省略或为空的 `--code` 视为未提供，因此 `--code "" --code-file <path>` 会读取
文件。解析出的源码仍写入 `CodeScanParams.code`，daemon 请求契约保持不变。

文件和 stdin 输入必须是合法 UTF-8。daemon 的 4 MiB 业务帧上限（4194304 字节）约束的是
编码后的请求，而非原始源码：JSON 转义和请求 envelope 还会增加开销，因此未超过 4 MiB 的
源码在序列化后仍可能无法投递。CLI 按传输层同样的方式度量请求，并在连接前于本地拒绝这些
情况并以非零状态退出：

| 情况 | 消息 |
|---|---|
| 所有渠道都没有来源 | `Error: a code source is required (use --code '<source>', --code-file <path>, or --stdin)` |
| 提供了多个来源渠道 | `Error: --code cannot be combined with --code-file or --stdin` |
| 文件或 stdin 无法读取 | `agent-sec-cli: cannot read scan-code input: <reason>` |
| 输入不是合法 UTF-8 | `agent-sec-cli: scan-code input must be valid UTF-8` |
| 编码后请求超过 4 MiB 业务帧 | `agent-sec-cli: scan-code input exceeds the 4 MiB business frame limit` |

## LLM 模式

Daemon 读取 `AGENT_SEC_OLLAMA_MODEL`（默认 `warden`）及共享的
`AGENT_SEC_MODEL_SERVICE_BACKEND`、`AGENT_SEC_MODEL_SERVICE_BASE_URL` 和
`AGENT_SEC_MODEL_SERVICE_TIMEOUT` 配置。base URL 必须解析为 loopback host。单请求
 timeout 接受 1–300 秒；daemon 为模型可用性、chat 和一次 retry 预留
`3 * timeout + 1` 秒。CLI 默认等待合法 daemon 预算的最大值；显式
`--timeout-ms` 可以主动缩短 client deadline。

模型缺失、推理失败或输出不可解析时，会返回可解析的 `error` 结果并使 CLI 以非零状态退出。
200 响应解析后的 JSON body 不是 chat 回复（数组、标量或缺少 `message.content` 的对象）时
同样返回 `error` 结果，summary 会指明 body 形态，例如 `non-object chat response body: array`。
模型返回 `DENY` 时，扫描成功并返回带有 `llm-judge` finding 的 `warn` 结果。

当模型回复为自由文本而非 JSON 时，回退解析只把 `PASS` 或 `DENY` 作为独立 ASCII 词元采纳，
词字符为 `[A-Za-z0-9_]`。仅出现在 `PASS_`、`DENY_FLAG` 这类下划线连接片段中的词元不可解析，
会返回 `error` 结果并使 CLI 以非零状态退出。与词元相邻的中文属于边界中性，行为与 Python CLI
一致，`PASS中文` 仍按 `PASS` 处理。`error` 结果表示扫描器无法判定；Agent hook 仍可能放行
扫描器故障，因此不保证所有 hook 都会阻断执行。

## 环境变量

| Agent 插件 | `CODE_SCANNER_HOOK_ENABLED` | `CODE_SCANNER_MODE` | `CODE_SCANNER_TIMEOUT` |
|---|---|---|---|
| Qoder | `true` / `false` | `observe`、`ask`、`block` | 支持；默认 10 秒 |
| Qwen Code | `true` / `false` | `observe`、`ask`、`block` | 支持；默认 10 秒 |
| Codex | `true` / `false` | `observe`、`block` | 支持；默认 10 秒 |
| Cosh | `true` / `false` | 仅 `ask` | 不支持；固定 10 秒 |
| Hermes | `true` / `false` | `observe`、`block` | 不支持；使用 capability `timeout` |
| OpenClaw | `true` / `false` | `observe`、`ask`、`block` | 不支持；固定 10 秒 |

`CODE_SCANNER_HOOK_ENABLED=false` 会跳过 hook input 处理和 CLI 调用。在 Hermes 和 OpenClaw 中，合法布尔环境变量会覆盖 capability `enabled`；非法值等价于未设置，并回到 capability 配置。

`CODE_SCANNER_MODE` 控制插件如何处理带 findings 的 scanner `warn` 和 `deny` verdict：

- `observe` 执行扫描和审计，但放行工具调用。
- `ask` 使用宿主现有的审批交互。
- `block` 使用宿主现有的 deny 或 block 交互。

兼容别名会先完成归一化，再检查宿主能力：`debug` 映射为 `observe`，`deny` 映射为 `block`。`warn`、非法值以及宿主不支持的模式都等价于未设置；这些配置错配不会进入 stdout、systemMessage 或其他 HookOutput。独立脚本会向 stderr 记录 bounded diagnostic，Hermes/OpenClaw capability 会写宿主 logger。

因此，Cosh 收到 `observe` 或 `block` 时仍保持固定 `ask`；Codex 和 Hermes 忽略 `ask`；OpenClaw 支持 `observe`、`ask` 和 `block`，其中 `deny` 会归一化为 `block`。不受支持的模式会使用未设置 `CODE_SCANNER_MODE` 时相同的默认值或原生配置。

## 原生配置优先级

Hermes 保留 `[capabilities.code-scan]` 配置：

```toml
[capabilities.code-scan]
enabled = true
timeout = 10
enable_block = false
```

受支持的 `CODE_SCANNER_MODE` 优先于 `enable_block`；否则 `enable_block=true` 选择 block，`false` 选择 observe。

OpenClaw 保留 `capabilities["scan-code"].enabled` 和 `codeScanRequireApproval`。受支持的 `CODE_SCANNER_MODE` 优先于 `codeScanRequireApproval`；否则 `true` 选择 ask，`false` 选择 observe。在 `ask` 模式下，普通 findings 返回 `requireApproval`；在 `block` 模式下，普通 findings 返回 `{ block: true, blockReason }`。

## 示例

```bash
# Qoder 或 Qwen Code：请求审批
CODE_SCANNER_MODE=ask qoder
CODE_SCANNER_MODE=ask qwen

# Codex：阻断 scanner warn 和 deny findings
CODE_SCANNER_MODE=block codex

# 完全禁用 hook
CODE_SCANNER_HOOK_ENABLED=false codex
```

托管部署时，请在负责运行 hook 的服务中配置环境变量，修改后重启该服务。如果 Codex TUI 连接到已运行的 app-server，参见 [Codex 配置](index.md#codex)。

不要为 Cosh、Hermes 或 OpenClaw 配置 `CODE_SCANNER_TIMEOUT`，这些 adapter 不消费该变量。

## 故障与安全语义

CLI 启动失败、超时、非零退出、非法 JSON 和未知 verdict 都保持 fail-open。非法或不支持的配置等价于未设置环境变量。

Hermes 和 OpenClaw 保留现有 self-protect findings；当工具调用尝试禁用安全插件时会强制 block。这是固定安全例外，不是额外的可配置 MODE。禁用整个 hook 后不会扫描，也不会执行 self-protect 检查。

## Hook MODE 与扫描引擎

`CODE_SCANNER_MODE` 控制宿主 hook 响应，不选择扫描引擎。V2 默认使用内嵌 regex 规则；调用方选择 `--mode llm` 时使用 daemon 支持的本地模型服务。
