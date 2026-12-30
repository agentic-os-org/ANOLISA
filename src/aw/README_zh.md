# AW

[English](README.md)

AW 为 Linux 上的 AI Agent 和 SDK 应用提供统一的 Hook 编排、受管 MCP 检查和策略热更新。
一份策略即可在 CLI Agent、原生框架适配与自研 Python/Node.js 应用之间组合工具前安全检查（`sec-core`）、工具后输出压缩（`Tokenless`）和自定义 Provider。
支持的常驻宿主可在当前任务排空后切换策略，无需重启宿主进程。
各 Agent 继续管理自己的模型、界面和原生权限。

<a id="安装与使用"></a>
<a id="安装与首次运行"></a>

## 5 分钟快速入门

### 前提条件

- Linux 主机已安装 AW core（安装前缀记为 `$AW_PREFIX`），且 `aw` 在 `PATH` 中（见[安装指南](../../docs/user-guide/zh/aw/installation.md)）。
- 目标 Agent 已安装并完成登录。下文示例使用 `PATH` 中的 `qodercli`。

### 初始化、校验并启动

1. 创建权限为 `700` 的私有目录和工作区。

   ```bash
   export AW_HOME="$HOME/aw"
   install -d -m 700 "$AW_HOME" "$AW_HOME/workspace"
   ```

2. 为 Qoder CLI 生成初始配置文件。

   ```bash
   aw config init --prefix "$AW_PREFIX" \
     --config "$AW_HOME/aw.yaml" --state-dir "$AW_HOME/state" \
     --qoder "$(command -v qodercli)"
   ```

3. 校验配置文件。

   ```bash
   aw config validate --config "$AW_HOME/aw.yaml"
   ```

   确认 `aw` 输出 `configuration valid` 且退出码为 `0`。

4. 在工作区目录中通过 AW 启动 Qoder。

   ```bash
   cd "$AW_HOME/workspace"
   aw run --config "$AW_HOME/aw.yaml" --agent qoder
   ```

5. 在 Qoder 中要求它调用工具读取当前目录，并按原生提示确认权限。

6. 结束使用后，检查并停止本地 AW 服务。

   ```bash
   aw service status --config "$AW_HOME/aw.yaml"
   aw service stop --config "$AW_HOME/aw.yaml"
   ```

   停止前确认 `aw service status` 返回服务套接字状态，停止后确认 `aw service stop` 退出码为 `0`。

### 选择策略与接入路径

| 使用目标 | 推荐路径 | 文档 |
| --- | --- | --- |
| 快速开启或切换 Provider 能力 | 使用 `aw/v1alpha2` 短能力策略（通过 `providers.<id>.<capability>: enforce \| best_effort` 启用 Shell 扫描与工具输出压缩） | [配置与启动](../../docs/user-guide/zh/aw/configuration.md) |
| 定制 Hook 步骤、匹配规则或 Provider 传输参数 | 编写完整 `aw/v1alpha1` 配置 | [配置参考](../../docs/developer-guide/zh/aw/configuration.md) |
| 直接启动受支持的 CLI Agent | 执行 `aw run --config aw.yaml --agent <target>` | [配置与启动](../../docs/user-guide/zh/aw/configuration.md) |
| 挂接到已运行的常驻 SDK 应用 | 执行 `aw connect --config aw.yaml --sdk-pid <PID>` | [Runtime SDK 指南](../../docs/developer-guide/zh/aw/deployment/native-sdk.md) |

## 通用能力

| 能力 | 用户能做什么 |
| --- | --- |
| Hook 编排 | 按目标和工具匹配规则，组合 `sec-core`、`Tokenless` 与自定义 Provider，统一步骤顺序、执行期限和审计记录。 |
| 应用函数 | 通过 [`sdk.profile_files`](../../docs/user-guide/zh/aw/configuration.md#固定应用工具函数) 为带指纹的 Python 或 Node.js 工具函数启用 Hook。 |
| 受管 MCP | 在受支持的实际工具调用边界执行同一套策略，校验调用方身份和获准参数。 |
| 策略更新 | 通过 `aw update` 向受支持的空闲实例显式应用新策略，后续任务立即生效。 |

Adapter 负责接通原生 Agent 事件并采纳支持的效果，Provider 负责策略判断。
AW core 可独立运行；需要安全扫描时安装 `sec-core`，需要输出压缩时安装 `Tokenless`。
工具结果替换仅作用于获准位置，Agent 原生权限检查保持优先。

## Hook 支持矩阵

✓ 已声明且有契约测试覆盖；× 尚不支持。矩阵由[回归清单](tests/regression-matrix.json)生成。原生结果替换限制、Skill 校验、MCP、策略更新范围见[完整能力表](../../docs/user-guide/zh/aw/capabilities.md)，测试框架版本见[已验证基线](../../docs/developer-guide/zh/aw/native-agents.md)。

AgentScope 2.0.6 工厂和 QwenPaw 2.2.2.post1 常驻 App 支持在主回复的每次 Chat Completions 发送前检查模型。应用自管的 [Codex Responses 网关](../../docs/developer-guide/zh/aw/agents/codex.md#在发送前检查-responses)需单独启用 SDK 检查。

<!-- aw-regression-matrix:start -->
| Agent | `tool.before` / `observe` | `tool.before` / `block` | `tool.before` / `replace_input` | `tool.after` / `observe` | `tool.after` / `replace_result` | `compact.before` / `observe` | `input.submit` / `observe` | `input.submit` / `block` | `model.before_request` / `observe` | `model.before_request` / `block` | `security.violation` / `observe` | `security.violation` / `block` | `session.end` / `observe` | `session.start` / `observe` | `turn.stop` / `observe` | `turn.stop` / `block` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `agentscope` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | ✓ | ✓ | × |
| `claude-sdk` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | ✓ |
| `codex` | ✓ | ✓ | × | ✓ | ✓ | × | ✓ | ✓ | × | × | × | × | × | ✓ | ✓ | × |
| `deepseek-harness` | ✓ | ✓ | × | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | ✓ | ✓ | × | ✓ | ✓ | × |
| `hermes` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | × |
| `openclaw` | ✓ | ✓ | × | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | × |
| `pi` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | × |
| `qoder` | ✓ | ✓ | ✓ | ✓ | ✓ | × | ✓ | ✓ | × | × | × | × | ✓ | ✓ | × | × |
| `qoder-sdk` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | × | × |
| `qwenpaw` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | ✓ | ✓ | × |
| `sdk` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | ✓ | ✓ | ✓ | ✓ |

> `agentscope-factory-approvals` (2.0.6) · `OpenAIChatModel(stream=False), local Toolkit` · `permission.request / ask`, `tool.before / ask`

> `claude-resident-approvals` (Python 0.2.88 / CLI 2.1.161) · `bash` · `permission.request / ask`, `tool.before / ask`

> `hermes-gateway-approvals` (0.23.1) · `terminal` · `permission.request / ask`, `tool.before / ask`

> `openclaw-exec-approvals` (2026.9.6) · `exec` · `tool.before / ask`

> `pi-worker-approvals` (0.84.2, 1.3.0, 1.5.2) · `bash` · `tool.before / ask`

> `qwenpaw-tool-approvals` (2.2.2.post1 / AgentScope 2.0.10) · `Toolkit / MCP Driver` · `permission.request / ask`, `tool.before / ask`

> `qoder-bash-approvals` (SDK 1.0.56 / Worker 1.1.78) · `bash` · `permission.request / ask`, `tool.before / ask`

> `deepseek-cordis-approvals` (0.2.1-rc.5) · `bash` · `permission.request / ask`, `tool.before / ask`

> `codex-gateway-approvals` (0.166.0) · `exec_command, apply_patch` · `permission.request / ask`, `tool.before / ask`
<!-- aw-regression-matrix:end -->

### 按 Agent 的 16 Hook 覆盖

图例：`o` observe、`b` block、`ri` replace_input、`rr` replace_result、`a` ask、`×` 不支持。

本表由 [tests/regression-matrix.json](tests/regression-matrix.json) 生成，展示已声明的默认 Profile，条件审批 Profile 见上方引用行。
`runtime.observed`、`runtime.exited` 和 `coverage.changed` 由 AW Service 与 AgentSight 产生，Agent Adapter 不重复申报。

<!-- aw-hook-coverage:start -->
| Agent | `session.start` | `input.submit` | `tool.before` | `tool.after` | `permission.request` | `compact.before` | `compact.after` | `subagent.start` | `subagent.stop` | `turn.stop` | `session.end` | `model.before_request` | `security.violation` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `agentscope` | o | o b | o b ri | o rr | × | o | × | × | × | o | × | o b | × |
| `claude-sdk` | o | o b | o b ri | o rr | × | o | × | × | × | o b | o | × | × |
| `codex` | o | o b | o b | o rr | × | × | × | × | × | o | × | × | × |
| `deepseek-harness` | o | o b | o b | o rr | × | o | × | × | × | o | × | × | o b |
| `hermes` | o | o b | o b ri | o rr | × | o | × | × | × | o | o | × | × |
| `openclaw` | o | o b | o b | o rr | × | o | × | × | × | o | o | × | × |
| `pi` | o | o b | o b ri | o rr | × | o | × | × | × | o | o | × | × |
| `qoder` | o | o b | o b ri | o rr | × | × | × | × | × | × | o | × | × |
| `qoder-sdk` | o | o b | o b ri | o rr | × | o | × | × | × | × | o | × | × |
| `qwenpaw` | o | o b | o b ri | o rr | × | o | × | × | × | o | × | o b | × |
| `sdk` | o | o b | o b ri | o rr | × | o | × | × | × | o b | o | o b | × |
<!-- aw-hook-coverage:end -->

<a id="hook-支持"></a>
<a id="adapter-能力覆盖"></a>

## 双语言 Runtime SDK

AW 提供 8 个独立 SDK 包（2 个核心包和 6 个可选框架适配包），应用可保留原生启动方式、认证和任务调度：

| 语言 | 核心包 | 可选框架适配包 |
| --- | --- | --- |
| Python（`>=3.11`） | `anolisa-aw-sdk`（`aw_sdk`、`aw_sdk.sources`） | `anolisa-aw-sdk-claude`、`anolisa-aw-sdk-qwenpaw` |
| TypeScript / Node.js（`>=22`） | `@anolisa/aw-sdk`（`@anolisa/aw-sdk`、`@anolisa/aw-sdk/sources`） | `@anolisa/aw-sdk-qoder`、`@anolisa/aw-sdk-pi`、`@anolisa/aw-sdk-deepseek-harness`、`@anolisa/aw-sdk-openclaw` |

- **自研 Python / Node.js Agent**：只需安装核心包，通过 `LanguageSource`（`aw_sdk.sources` 或 `@anolisa/aw-sdk/sources`）包装输入与工具方法。
- **常驻框架应用**：安装对应的框架适配包，先用 `aw config descriptor` 生成启动提示，原生启动应用后再用 `aw connect --config aw.yaml --sdk-pid PID` 挂接。

可运行示例与部署 Descriptor 流程见 [Runtime SDK 指南](../../docs/developer-guide/zh/aw/deployment/native-sdk.md)和 [Python SDK 指南](../../docs/developer-guide/zh/aw/deployment/python-sdk.md)。

## Provider 协议

外部安全检查、输出压缩、策略控制或快照工具可通过 `aw-provider/v1alpha2` stdio JSON 协议接入 AW，无需链接 Rust 库：

1. 在 stdin/stdout 上实现三个一次性 JSON 方法：`describe`、`validate_config` 和 `invoke`。
2. 在 `aw.yaml` 中通过 `providers.<id>.transport.argv` 指向已安装的可执行文件，或按可选本地扩展包格式安装。
3. 参考 `providers/agent-sec-core` 和 `providers/tokenless` 中的第一方实现。

最小独立 Provider 骨架见 [Provider 开发与分发](../../docs/developer-guide/zh/aw/providers/index.md)，完整 Schema 与准入规则见 [Provider 协议](../../docs/developer-guide/zh/aw/providers/protocol.md)。

## 文档导航

| 任务 | 文档 |
| --- | --- |
| 安装并完成首次运行 | [快速入门](../../docs/user-guide/zh/aw/index.md) · [安装指南](../../docs/user-guide/zh/aw/installation.md) |
| 查询完整子命令与参数 | [CLI 命令参考](../../docs/user-guide/zh/aw/cli-reference.md) |
| 选择 Agent、配置规则和更新策略 | [配置与启动](../../docs/user-guide/zh/aw/configuration.md) |
| 对比 Hook、Skill、MCP 与策略更新支持 | [能力支持矩阵](../../docs/user-guide/zh/aw/capabilities.md) |
| 启用输出压缩或安全检查 | [Tokenless](../../docs/user-guide/zh/aw/tokenless.md) · [sec-core](../../docs/user-guide/zh/aw/security.md) |
| 查看运行与审计记录 | [AgentSight](../../docs/user-guide/zh/aw/observability.md) · [运行维护](../../docs/user-guide/zh/aw/operations.md) |
| 接入 SDK、独立实例或编写自定义 Provider | [开发者指南](../../docs/developer-guide/zh/aw/index.md) |

<a id="代码架构"></a>
<a id="开发与验证"></a>

[架构总览](docs/design/zh/architecture.md)说明框架与 Provider 的职责划分和调用路径。
本地验证命令、首批可领取贡献方向与 CI 门禁见[贡献指南](CONTRIBUTING_zh.md)。
