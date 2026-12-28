# AW 能力支持矩阵

[English](../../en/aw/capabilities.md)

本页汇总各 Agent 和 SDK 接入模式的 Hook 覆盖范围、生命周期边界、Skill 校验、受管 MCP 支持以及空闲策略热更新能力。
各框架已验证版本与接入步骤见 [Agent 接入索引](../../../developer-guide/zh/aw/native-agents.md)。

## 选择接入模式

- **AW 托管启动**（`aw run --config aw.yaml --agent <target>`）：适用于 CLI Agent 及受管 worker。详见[配置与启动](configuration.md)。
- **[直接启动](cli-reference.md#aw-instance-exec)**（`aw instance exec`）让服务管理器通过原 PID 监管 Python 或 Node.js 应用。SDK Profile 自动连接服务。
- **协作式 PID 挂接**（`aw connect --config aw.yaml --sdk-pid <PID>`）：适用于应用自启动的常驻 Claude、Pi、Qoder 与 QwenPaw worker。详见[协作式控制](../../../developer-guide/zh/aw/deployment/native-sdk.md#协作式-attach-与-detach)、[Claude Python 工厂](../../../developer-guide/zh/aw/agents/claude-sdk.md)与 [Pi TypeScript 工厂](../../../developer-guide/zh/aw/deployment/native-sdk.md#pi-worker-接入)。
- **无框架通用 SDK（`sdk/application`）**（Python 或 TypeScript 的 `LanguageSource` / `SourceSession`）：适用于需要输入、工具、生命周期或模型发送检查的自研 Python / Node.js Agent。详见[通用应用接入](../../../developer-guide/zh/aw/deployment/native-sdk.md#通用应用接入)与[模型发送检查](../../../developer-guide/zh/aw/deployment/native-sdk.md#在模型发送前检查每次尝试)。
- **声明式 Python Profile（`aw_sdk.profile_source`）**（`ProfileSource.probe()` -> `install()` -> `verify()` -> `activate()`）：适用于为 `session.start`、`input.submit`、`tool.before`、`tool.after`、`turn.stop`、`session.end` 声明调用点的 Python 应用。详见 [Python SDK](../../../developer-guide/zh/aw/deployment/python-sdk.md)。

关键接入约定：

- **由应用启动和管理的 QwenPaw App 与 Qoder Query**：可通过 [Python SDK](../../../developer-guide/zh/aw/deployment/python-sdk.md) 或 [TypeScript SDK](../../../developer-guide/zh/aw/deployment/native-sdk.md) 在支持处显式启用原生回退；公开 Hook 覆盖范围独立于 `aw run` 记录。
- **常驻 Claude 与 Pi SDK 挂接监听**：在受保护任务启动前始终要求 AW 可用，覆盖已配置的 `input.submit`、`tool.before`（含 `replace_input`）与 `tool.after`（含 `replace_result`）。Pi 严格结果保护覆盖 `0.84.2`–`1.5.2` 版本区间。
- **常驻清理**：Pi 会退役关闭失败的会话，同一 worker 可创建新会话。若 Claude CLI 未退出或回调未排空，协作式挂接仅关闭受影响的客户端并报错。在 `aw run` 下，只有原生工作无法排空才会在断开时触发进程组终止。原生工作排空后，AW 单独报告未获确认的清理，保留原生结果。
- **`sdk/application` 与 `ProfileSource` 数据要求**：流式严格替换或扣留需先完成有界缓冲。使用 `ProfileSource` 时，每个业务请求通过 `async with profile.request()`（或已有 SDK Session）绑定；懒加载迭代器需声明对应流式形态；工具输入须为 JSON 对象或其 JSON 字符串；可写路径支持内置字典、列表和元组，已存储对象属性为只读。启用 `model.before_request` 时，应用在每次发送（含重试）前须遵守 `block` 决策。

## Hook 支持矩阵

✓ 已声明且有契约测试覆盖；× 尚不支持。多数 Adapter 仅替换获准文本槽，并保留原生回执与失败状态；Codex 的普通模型文本替换范围见下文。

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

通用 Hook 规则：

- `tool.before` 支持 `observe` 或 `block`；`tool.after` 通过结构化 Provider 支持 `observe` 或 `replace_result`。布尔脚本与原生命令不能请求结果替换。
- 步骤可按[工具选择器](configuration.md#为-hook-步骤选择工具)过滤工具；原生权限与拒绝始终优先。
- Qoder CLI 将失败工具调用交给 `tool.after` 做[审计](../../../developer-guide/zh/aw/agents/qoder.md)。下文的 Bash 失败结果替换需要 Qoder SDK。

各 Adapter 专项说明：

- **`model.before_request`** 逐次检查选定的模型和缓冲 JSON 请求体的 SHA-256 摘要。[AgentScope 2.0.6 工厂](../../../developer-guide/zh/aw/agents/agentscope.md#在发送前检查-chat-completions)和[QwenPaw 2.2.2.post1 常驻 App](../../../developer-guide/zh/aw/agents/qwenpaw.md#检查模型请求)覆盖主回复的 Chat Completions 请求、重试和备用模型切换。要在启动或空闲更新时启用此 Hook，AgentScope worker 需使用工厂指南中指定的客户端版本。直接调用和后台摘要在范围外。[Codex 受控 Responses 网关](../../../developer-guide/zh/aw/agents/codex.md#在发送前检查-responses)需要应用自管的 SDK 会话，单独计入 SDK 接入范围。
- **Codex（`0.163.0`、`0.166.0`）**：在关闭 Code Mode、无其他 `PostToolUse` Hook 且（`0.166.0`）配置静态直接工具模型目录时，已验收通过 `PostToolUse` 替换普通模型可见文本；策略前捕获、遥测与 Hook 故障不在保护范围。必需的 `tool.before` 会拒绝其他原生 `PreToolUse` Hook（防止其在 AW 检查后改参）。本地 `app-server` stdio 在线程/轮次 `cwd` 与配置不变时具备同等效果；`0.166.0` 网关限制为新建固定 cwd 线程，支持模型出口独立凭证检查及[初始化后挂接](../../../developer-guide/zh/aw/agents/codex.md#在-app-server-初始化后挂接)。Shell 与 MCP 通知仍可能携带原文。详见 [Codex 指南](../../../developer-guide/zh/aw/agents/codex.md)。
- **各 Adapter 的 `input.submit`**：普通 resident Qoder SDK 与 QwenPaw、Claude SDK 前台/常驻工厂、Pi worker、AgentScope `2.0.6`（`reply` / `reply_stream`，见[输入合同](../../../developer-guide/zh/aw/agents/agentscope.md#在回复前检查用户输入)）、DeepSeek Harness headless 轮次及本地 Codex CLI headless 轮次支持模型派发前的 `observe` 与 `block`。Claude 接受字符串或单条异步文本消息，拒绝或取消后完成清理再复用；Pi 要求 `runWorker` 与字面量交互文本（拒绝媒体、`input`/`context`/`before_provider_request` 处理器、展开斜杠命令、队列输入与直接改写）；DeepSeek 启用后拒绝非文本提交（Web/SDK/ACP 路径待原生验收）。受限 reloadable 模式和不支持该能力的 Adapter 拒绝此事件。详见[用户提交检查](security.md#检查用户提交)。
- **工具 PII（`Qoder SDK` / `QwenPaw`）**：已在 Qoder SDK `1.0.56` / Worker `1.1.78` 普通常驻 Query 和 QwenPaw `2.2.2.post1` / AgentScope `2.0.10` App 回复上验收。输入检查先于工具派发；输出检查替换一个获准文本槽，必需检查失败时扣留结果。QwenPaw 在 SSE/模型交付前缓冲选中工具流。Qoder SDK `--reloadable` 拒绝结果替换；多块/媒体、受管 MCP 与后台 PII 需单独验收。详见 [PII 配置](security.md#在-qoder-sdk-或-qwenpaw-中检查工具-pii)与[原生验收用例](../../../../contribute/zh/aw/testing.md#工具-pii-验收)。
- **Qoder SDK `Read`、前台 Bash 失败与最终结果门禁**：前台 `Read` 文本结果支持 PII 内容替换并保留文件元数据（图像等非文本需单独验收）。[前台 Bash 非零退出](../../../developer-guide/zh/aw/deployment/native-sdk.md#按配置接入-qoder)时，Worker 会截断含退出码首行在内超过 10,000 UTF-16 代码单元的诊断，导致替换检查失败（`best_effort` 下可能交付原文）。受保护结果配置 `on_error: report` 时，诊断截断或可恢复的 Provider 故障只会让该结果保留退出码和固定提示。当前 Query 可继续运行。Qoder SDK `1.0.57` / Worker `1.1.81` 在 Linux `arm64`/`x64` 上另提供单次前台 Bash Query 的必需[最终结果门禁](../../../developer-guide/zh/aw/agents/qoder-sdk.md#最终工具结果检查)。

### 按 Agent 的 16 Hook 覆盖

图例：`o` observe、`b` block、`ri` replace_input、`rr` replace_result、`a` ask、`×` 不支持。

本表由 [tests/regression-matrix.json](../../../../src/aw/tests/regression-matrix.json) 生成，展示已声明的默认 Profile（条件审批 Profile 见上方引用行）。`runtime.observed`、`runtime.exited` 与 `coverage.changed` 由 AW Service 与 AgentSight 产生。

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

## 生命周期边界

会话 Hook 观察原生生命周期事件；`turn.stop` 视 Adapter 而定，既可观察已结束轮次，也可在原生定稿前检查停止请求。
审计记录保留原生停止/结束原因并关联会话、轮次、任务与进程身份，策略步骤结果与原生结果分开记录。

| 入口 | 生命周期接点 |
| --- | --- |
| Qoder CLI | 固定策略受管 TUI（`1.1.64`、`1.1.91`）观察 `compact.before`。普通托管启动与 `aw instance setup` 预装 Hook 投递原生 `SessionStart` 和 `SessionEnd`（升级 AW 后先重启旧服务再启动 Qoder）。当前固定版本的 `Stop` 缺少轮次 ID。`--reloadable` 与运行中 TUI 挂接借助这些边界确认就绪与清理。 |
| Qoder SDK | 普通托管 Query 观察会话开始和结束；公开 Hook bridge 观察会话开始；受限 reloadable 和最终结果 Profile 不覆盖这些接点。 |
| Claude SDK | Python 前台及常驻工厂检查原生 `Stop`，阻断时向 Claude 传递 Provider 原因请求继续。SDK `init` 与确认断开提供会话边界。同一原生控制请求 ID 的重复 `Stop` 复用决策；新请求 ID 重新执行策略。 |
| QwenPaw、AgentScope | 普通回复观察 `ReplyEndEvent`（含中断和迭代上限），恢复回复沿用原 reply ID；两者均在每个原生会话 ID 首次已准入 `on_reply` 时观察会话开始。 |
| Hermes | 受管 chat、专用原生 Gateway 与 SDK Gateway 观察 `session.start`（`on_session_start`）、`turn.stop`（带轮次 ID 的 `on_session_end`）和 `session.end`（`on_session_finalize`）。专用原生 Gateway 启动时选定生命周期事件，空闲时可热更新其观察步骤；reloadable 本地 chat 沿用工具和输入边界；SDK 观察会话开始需设 `plugins.hook_callback_timeout: 0`。 |
| Pi | 工厂创建与释放报告会话；原生 `turn_end` 记录模型停止原因（含错误和中断）。 |
| OpenClaw | 已验证构建的普通 Gateway 报告原生会话起止；首次 `before_agent_finalize` 带轮次或运行 ID 观察停止请求。 |
| Codex | 受管 `exec` 与本地 stdio `app-server`（`0.163.0`、`0.166.0`）观察 `compact.before`。受信命令观察 `SessionStart` 和首次 `Stop`；`exec --ephemeral` 观察 `SessionEnd`（将 `session.end.budget_ms` 设为 `1`–`1000` ms 以适配 Codex 3 秒关闭时限）。启用事件后运行 `aw connect` 并复核原生 Hook 定义。 |
| DeepSeek Harness | Cordis SDK Bridge 在每个会话 ID 首个准入 Task 时观察会话开始；受管启动观察 Agent 创建和已提交的 `turn/end`；固定版本 headless 退出时无会话结束回执。 |

### 观察宿主关闭活跃会话

`session.end` 表示宿主成功关闭了一个活跃会话（配置 `effects: [observe]` 与 `on_error: report`）。
传入已知关闭原因（未知时传 `unknown`）。观察失败仅记为关闭后报告错误；切勿重试关闭动作本身，以免误关已恢复的新会话。

| 十个内置框架的覆盖口径 | 已验证范围 |
| --- | --- |
| 默认 Adapter | 6 个支持 `session.end / observe`：Claude SDK、Hermes、OpenClaw、Pi、Qoder CLI、Qoder SDK。 |
| 含已验证宿主接入 | 按框架去重；持有明确关闭边界的宿主可通过 `sdk/application` 上报，通用 SDK 单独验收不增加框架计数。 |

在宿主关闭成功之后、释放 AW Scope 之前，调用 `SourceSession.sessionEnd`（TypeScript）或 `session_end`（Python）。
若同一会话 ID 可恢复，每次激活分配新的 `sessionEpoch` / `session_epoch`，并在该 Scope 的开始、关闭与重送中保持一致（需搭配支持该字段的 AW Service）。重复关闭不会触发两次 Provider 调用。
AgentScope 与 QwenPaw 要求应用具备明确的关闭动作（回复结束、对象销毁或删除聊天映射均不足以替代），并按首次关闭、重复投递与恢复后再次关闭三种场景验收。

## 16 个通用 Hook

公共 Provider Hook 实现状态（各 Adapter 效果见上方矩阵）：

| Hook | 状态 |
| --- | --- |
| `session.start` | 观察能力见上方生命周期接点 |
| `input.submit` | 10 个 Adapter 在各自已验证文本入口均支持观察和阻断（OpenClaw 限已验证 `2026.9.6` 前台 Gateway） |
| `tool.before` | 已实现 |
| `tool.after` | 已实现 |
| `permission.request` | 见上方条件审批 Profile |
| `compact.before` | SDK 可在压缩前观察尝试；原生覆盖范围见上方矩阵 |
| `compact.after` | 已定义元数据合同，待原生 Profile 验收 |
| `subagent.start` | 规划中 |
| `subagent.stop` | 规划中 |
| `turn.stop` | 观察能力见生命周期接点；Claude Python 与显式 SDK 接入支持阻断 |
| `session.end` | 观察能力见生命周期接点 |
| `model.before_request` | 上述 AgentScope 和 QwenPaw 入口以及显式 `sdk/application` 发送方支持 `observe` 与 `block` |
| `runtime.observed` | 规划中 |
| `runtime.exited` | 规划中 |
| `security.violation` | 固定版本 DeepSeek Harness `0.2.1-rc.5` 已实现；OpenClaw `2026.9.5`–`2026.9.7` 已验证 Gateway（显式 OpenAI-completions）提供实验性支持（`observe` 与 `block`） |
| `coverage.changed` | 规划中 |

最终 `security.violation` 边界：

- **Claude SDK**：仅对精确匹配的 Python/TypeScript SDK 与内置 CLI 构建开放，在 Post 回调后检查序列化 Anthropic 工具结果，未知构建默认拒绝。见 [Claude 最终结果限制](../../../developer-guide/zh/aw/agents/claude-sdk.md#最终工具结果安全边界)。
- **OpenClaw**：要求精确构建、前台且非 reloadable Gateway，在原生结果与请求改写后检查模型请求，未知构建或路径默认拒绝。见 [OpenClaw 最终结果检查](../../../developer-guide/zh/aw/agents/openclaw.md#工具结果最终检查)。
- **Qoder SDK**：`1.0.55`/`1.0.56` 仅保留普通 Hook 覆盖；已验证 `1.0.57` / Worker `1.1.81` 前台 legacy Profile 在 Linux `arm64`/`x64` 提供最终检查。

## Skill 校验

| Agent | 触发点 | 说明与参考 |
| --- | --- | --- |
| Qoder SDK（`1.0.56` / Worker `1.1.78`）、QwenPaw（`2.2.2.post1` / AgentScope `2.0.10`） | `tool.before`（`check_skill`，普通常驻模式） | 拒绝即阻止指令进入模型；不支持 `--reloadable` 与交互 `ask`。在 [native-matrix.json](../../../../src/aw/tests/native-matrix.json) 中登记为 `skill-ledger`（QwenPaw 另含 `skill-objects`）。见[安全指南](security.md#加载前校验-skill)。 |
| AgentScope（`2.0.6`） | `tool.before`（`check_skill`） | 复用 Toolkit 解析器，由 `skill-objects` 与 `skill-provider` 套件验收。 |
| Hermes（本地 chat） | `tool.before`（`skill_view`） | 支持目录型 `skill_view` 校验。见 [Hermes Skill 信任检查](../../../developer-guide/zh/aw/agents/hermes.md#skill-信任检查)。 |
| Pi（`0.84.2`–`1.5.2`） | `input.submit`（`/skill:name`） | Ledger 校验前先固定选中目录内容，prompt 与 PII 检查覆盖最终展开文本（`skill-objects`、`skill-input`）。见 [Pi Skill 校验](../../../developer-guide/zh/aw/agents/pi.md#校验-skill-输入)。 |

## 任务私有凭据

AgentScope SDK `2.0.6` 工厂回复支持应用自有私有凭据租约。
工具显式消费执行环境，公开 Hook 与模型结果仅接收脱敏视图；租约申请、工具排空与撤销期间策略更新保持 `busy`。
在 [native-matrix.json](../../../../src/aw/tests/native-matrix.json) 中登记为 `private-lease` 与 `private-native`。详见[任务私有工具凭据](../../../developer-guide/zh/aw/agents/agentscope.md#任务私有工具凭据)。

## MCP 与策略更新

Python 与 Node.js 应用可在启动配置中选择内置 Profile，为现有 MCP 客户端接入 AW 策略：`tool.before` 可阻断请求或改写发往服务器的参数，`tool.after` 可脱敏 `content[0].text` 并在 Provider 失败时扣留结果（其余内容块和结构化结果需单独边界）。详见[内置插桩 Profile](../../../developer-guide/zh/aw/deployment/native-sdk.md#内置插桩-profile)。

| 入口 | 受管 MCP | 空闲策略更新 |
| --- | --- | --- |
| Qoder SDK | AW 将每次进程内或远端 MCP 调用绑定到单个 Query。[`createQoderRemoteMcpServer`](../../../developer-guide/zh/aw/agents/qoder-sdk.md#远端-mcp-客户端) 仅适用于普通或已准备的常驻 Query 工厂。`--reloadable`、公开 Hook 和最终结果 Profile 均不支持该接口。 | 普通或已准备的原生工厂；全部 Query 关闭后更新 |
| QwenPaw App | 显式包装 MCP 客户端调用 | 普通或已准备的原生 App；全部 reply 与清理排空后更新 |
| AgentScope SDK | 覆盖已暴露的原生工具回调 | 普通或已准备的原生工厂；reply、工具与 Scope 清理完成后更新 |
| Claude SDK resident | 进程内 handler；单文本结果压缩（`report` 故障保留原文） | 已准备的原生工厂；全部客户端断开并完成清理后更新 |
| Pi SDK | 通过受管自定义工具接入 MCP 客户端 | 已准备的原生 worker 工厂；全部 Session 关闭后更新 |
| OpenClaw Gateway | 覆盖已暴露的原生工具回调 | 已准备的原生 Gateway；run 成功完成并排空工具回调后更新 |
| Hermes 本机 chat | 覆盖已暴露的原生工具回调 | 已准备的原生 chat；轮次完成并排空回调后更新 |
| [Hermes Gateway](../../../developer-guide/zh/aw/agents/hermes.md#原生-gateway-启动与后台挂接) | 进程内原生工具回调 | 受控轮次与对应工作区绑定排空后更新 |
| Qoder CLI | 原生工具回调 | 已准备的原生 TUI/print（TUI 另支持首请求前 attach 或 `--reloadable`）；请求与清理完成后更新 |

策略热更新前提：

- 已准备的原生入口在相关任务排空后，执行 `aw update --agent TARGET` 即可加载默认 `aw.yaml`。
- SDK 应用保留 AW 工厂接入；OpenClaw、Hermes 和 QwenPaw 需一次性安装启动组件并重启；Qoder TUI 在首个请求前挂接。未准备的进程没有就绪的 AW 实例。
- 普通 `aw run` 启动的 Pi、Claude SDK、OpenClaw 和 Hermes 仍需重启生效。Qoder SDK 与 QwenPaw 保留受限 `--reloadable` 模式（QwenPaw 另保留受限外部 attach）。详见[策略更新](../../../developer-guide/zh/aw/deployment/policy-updates.md)。
- MCP 工具需按实际输入语义配置安全检查：[Qoder SDK / QwenPaw MCP](../../../../src/aw/docs/design/zh/adapters/structured-mcp.md) · [Claude SDK MCP](../../../../src/aw/docs/design/zh/adapters/claude-mcp.md)。
- Qoder SDK 另支持[原生 Bash 命令消费者](../../../developer-guide/zh/aw/agents/qoder-sdk.md#原生-bash-命令消费者)与[原生配置和一次性预热](../../../developer-guide/zh/aw/agents/qoder-sdk.md#原生配置)（后续原生改参不在公开 Hook 检查保障内）。

## 使用边界

- **DeepSeek Harness `0.2.1-rc.5`**：同步脱敏前台 Bash 两处 stdout；严格输出故障时在工具观察者与模型之前扣留整段结果。[DeepSeek Harness](../../../developer-guide/zh/aw/agents/deepseek-harness.md)
- **Hermes `0.23.1`**：支持 `tool.after` 的 `on_error: withhold_result`，失败时写入 `AW result withheld`；已发生的工具副作用保留。
- **普通 Qoder SDK 与 QwenPaw**：支持 `tool.after` 的 `on_error: withhold_result`，扣留结果并停止后续派发；已有副作用保留。
- **AgentScope `2.0.6+`**：桥支持结果替换时，`tool.after` 支持 `withhold_result`，在中间件链末端以错误态占位替换未检查原文。
- **Pi 受管 `tool.after`**：`on_error: report` 在 Provider 或传输故障时保留已检查原文，同一会话可继续下一次 prompt；前置故障、后置 `block`/`withhold_result` 故障、取消、身份与清理失败会停止任务；输入拒绝在清理后允许继续提交。
- **Claude SDK resident `tool.after`**：`on_error: report` 在已审计且可恢复的 Provider 故障（含原生 HTTP MCP 文本/`structuredContent` 及 Bash 等内置工具）时保留原文，并在回调排空后允许同一客户端接收新任务。未确认放行的前置检查拒绝调用；受管 SDK MCP 在 `tool.after` 前将非法 handler 输出转为工具错误；身份、取消、清理、审计失败及 `on_error: block` 保持 fail-stop。详见[常驻部署](../../../developer-guide/zh/aw/deployment/resident.md)。
- **QwenPaw 配置式 SDK 插件**：按配置选择准入点——会话观察在首次回复准入、输入检查在提交时准入、仅工具策略在首次工具准入（允许模型推理与挂接重叠并在工具进入前固定 Scope）。固定套件覆盖 QwenPaw `2.2.2.post1` / AgentScope `2.0.10` 的 after-only、before-only 与 input-only 配置；`AfterOnlyPlugin` 保持较窄兼容合同。详见 [Python SDK 部署](../../../developer-guide/zh/aw/deployment/python-sdk.md#安装与接入)。
- **Qoder SDK 配置式桥接（`qoder-public-hooks`）**：使用公开原生 Hook 与协作 PID attach。关闭 `session.start` 与 `input.submit` 时，模型推理可先于挂接开始并在首次工具准入固定 Scope。支持输入与工具前观察/阻断、`PostToolUse` 文本替换以及 `PostToolUseFailure` 诊断替换（保留退出码和错误标志）；故障扣留与最终结果检查需使用受管入口。详见 [SDK 部署](../../../developer-guide/zh/aw/deployment/native-sdk.md#按配置接入-qoder)。
- **OS 隔离**：AW 通过原生 Hook 执行策略，OS 沙箱隔离需另行部署。

矩阵由 [regression-matrix.json](../../../../src/aw/tests/regression-matrix.json) 生成，固定版本基线记录于 [native-matrix.json](../../../../src/aw/tests/native-matrix.json)（验收方法见[贡献指南](../../../../src/aw/CONTRIBUTING_zh.md)）。记录基线用于复现验证，其他版本可沿用相同原生合同。

## 原生配置加载

通用 native-loader API 与离线来源引用编辑器保留原文件不动，区分声明、加载、准入和激活。
各内置 Adapter 的来源选择规则见对应 Agent 指南，编辑命令见[记录原生配置来源](configuration.md#记录原生配置来源)。

### Claude SDK 原生配置

| 原生能力 | 兼容情况 | AW 边界 |
| --- | --- | --- |
| 默认发现、user/project/local 来源与内联/文件 settings | 沿用 SDK 加载器 | 原文件与来源优先级保持原生行为 |
| 原生 settings 中的常驻模型地址 | Anthropic Messages 上游沿用合并配置 | 接受 query 前确认会话中继路由，模型响应经过 AW |
| 项目 Skills 与本地插件 | 保留并验证原生 CLI 发现 | 内部命令需单独核对覆盖证据 |
| CLI settings/project/plugin 参数改写 | 未受管工具保留原生改写 | 强制前置检查与 settings Hook 命中同一工具时，AW 完成 Provider 检查后拒绝调用；独立插件 Hook 保留公共 Hook 覆盖 |
| SDK、HTTP 与 stdio MCP 配置 | 原样保留（已验证 HTTP 租户请求头） | 原生回调支持观察与前置策略；HTTP MCP `tool.after` 压缩模型可见字符串（`structuredContent` 或单文本块）；`report` 故障保留原投影 |

在已验证的 SDK `0.2.88` / CLI `2.1.161` 上，原生 `disableAllHooks: true` 会关闭 settings Hook，但 SDK 注册的 AW 回调仍继续执行；仅配置输出检查时，settings Hook 仍可能改写工具输入。运行时与回调组合限制见 [Claude SDK 指南](../../../developer-guide/zh/aw/agents/claude-sdk.md)。
