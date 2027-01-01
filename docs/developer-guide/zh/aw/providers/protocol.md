# Provider 协议与能力准入

[English](../../../en/aw/providers/protocol.md)

[设计索引](../../../../../src/aw/docs/design/zh/README.md) · [架构总览](../../../../../src/aw/docs/design/zh/architecture.md)

`aw-provider` 定义外部策略程序的 `aw-provider/v1alpha2` stdio JSON 协议，并离线校验请求、响应与能力准入。
Host（`aw-host`）通过 `aw-exec` 执行 Provider，`aw-adapter` 负责在原生框架中采纳返回效果；各框架支持范围见[能力矩阵](../../../../user-guide/zh/aw/capabilities.md#hook-支持矩阵)。

## 传输约定

- **每方法一进程**：Host 按 `transport.argv` 启动进程（不经 Shell 展开），向 stdin 写入单个 UTF-8 JSON 对象后关闭 stdin。
- **stdout 与 stderr 分离**：stdout 仅输出单个 UTF-8 JSON 对象，诊断日志写 stderr。
- **退出码语义**：放行和策略 `block` 均须以 `0` 退出；任何非零退出、非法 JSON、超限消息、身份不匹配或非法效果均属执行故障，按 `on_error` 处置（不会转为策略 `block`）。
- **上限与 Schema**：消息上限 `1 MiB`、嵌套上限 `32` 层（Host 可设更小限制），拒绝重复键、多余文档和公共信封未知字段。
  - [请求 Schema](../../../../../src/aw/crates/aw-provider/schemas/request-v1alpha2.schema.json)
  - [响应 Schema](../../../../../src/aw/crates/aw-provider/schemas/response-v1alpha2.schema.json)
- **版本匹配**：发现阶段拒绝协议版本不匹配的 Provider；升级时同步更新二进制与配置。

在 Rust 中，`Protocol::new` 离线编译两份 Schema，`Protocol::parse_request` 校验请求，`Protocol::check_response` 返回 `Reply::Description`、`Reply::Configuration` 或 `Reply::Invocation`。

<a id="三个方法"></a>

## Provider 方法

每条请求均携带 `api_version`、`method` 与 `request_id`，Provider 必须原样回传 `api_version` 与 `request_id`。

| 方法 | 调用时机 | 关键请求字段 | 关键成功响应字段 |
| --- | --- | --- | --- |
| `describe` | 发现 / 准入 | `api_version`、`method`、`request_id` | `operations[]`（`name`、`events`、`effects`、可选 `event_adapters`）、可选 `approval_release` |
| `validate_config` | 配置准入 | `config`（私有 JSON 对象） | `status: "ok"`（或 `status: "error"`、`error_code`） |
| `invoke` | 运行时 Hook 评估 | `operation`、`config`、`config_revision`、`budget_ms`、`allowed_effects`、`input_digest`、`identity`、`event` | `input_digest`（原样回传）、`effects[]` |
| [`approval_release`](#可选的审批资源释放通知) | 已订阅的 Provider 发起的 `tool.before` 审批未获批准就结束 | `invoke_request_id`、`approval_id`、`event_id`、`step_id`、`outcome`、`config` | `status: "ok"` |

### `describe`

```json
{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"describe-1"}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"describe-1","status":"ok","operations":[{"name":"check","events":["tool.before"],"effects":["observe","block"]},{"name":"record","events":["tool.after"],"effects":["observe"]}]}
```

- 最多声明 `64` 个唯一操作名，覆盖 16 个 AW 事件并分为三类门禁：生命周期事件（`session.start`、`session.end`、`compact.after`）、决策门禁（`input.submit`、`permission.request`、`turn.stop`、`model.before_request`、`compact.before`、`security.violation`）和改写门禁（`tool.before`、`tool.after`）。
- 可选 `event_adapters`（如 `{"input.submit":["pi"]}`）将事件限定为 1–64 个 Adapter ID（`[a-z][a-z0-9-]{0,127}`）。准入时若 Adapter 不匹配直接拒绝，不受 `on_error` 影响（需支持该字段的 Host）。

### `validate_config`

```json
{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"validate-1","config":{"rule_sets":["command-safety"]}}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"validate-1","status":"ok"}
```

Provider 定义 `config` 私有 Schema 并负责拒绝非法配置；AW 将校验结果绑定到该精确配置对象。

### `invoke`

```json
{"api_version":"aw-provider/v1alpha2","method":"invoke","request_id":"invoke-1","operation":"check","config":{"blocked_tools":["Bash"]},"config_revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","budget_ms":5000,"allowed_effects":["observe","block"],"event":{"name":"tool.before","agent":{"adapter":"qoder","binding_id":"qoder","instance_id":"inst-1"},"session_id":"sess-1","tool":{"name":"bash","native_name":"Bash","call_id":"call-1","input":{"command":"ls"},"result":null},"native":{}},"identity":{"configuration":{"config_revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","deployment_id":null,"provenance":"platform_confirmed"},"instance":{"target":"qoder","instance_id":"inst-1","startup_generation":"f046ddf1d886f3288ab54ede06cc962b9adc8486e37313b6e3a85fb62c6dbccb","managed_target":null,"provenance":"platform_confirmed"},"session":{"instance_id":"inst-1","native_session_id":"sess-1","binding_generation":"8c7285878b143f2ae6854f6fff028852bfb1279335f100b9447e34874c7b27f1","provenance":"application_reported"},"invocation":{"task_id":null,"call_id":"call-1","tool_name":"bash","input_sha256":"4cf29611a66934862f29acfcc817e30b905c1ab73d5e65831413eb6b454d49db","provenance":"application_reported"}},"input_digest":"sha256:8755b1d11db881b393b36d752d17c984dd238793b3686649ac98c5e78ccf6b3d"}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"invoke-1","status":"ok","input_digest":"sha256:8755b1d11db881b393b36d752d17c984dd238793b3686649ac98c5e78ccf6b3d","effects":[{"type":"block","reason_code":"tool_policy"}]}
```

| 字段 | 含义 |
| --- | --- |
| `operation`、`config` | 所选操作及已校验私有配置 |
| `config_revision` | 调用方精确配置的 64 位小写十六进制 SHA-256 |
| `budget_ms` | Host 提供并执行的正数剩余预算 |
| `allowed_effects` | 本次操作和事件已准入的效果集合 |
| `event.cwd` | 可选，Host 绑定的绝对工作目录（`<= 4096` 字符，不含控制字符） |
| `event.agent` | Adapter ID、`binding_id` 与可空 `instance_id` |
| `event.session_id`、`event.tool.call_id` | 会话/轮次/提交/模型/压缩事件非空；工具事件缺失时为 `null` |
| `event.tool` | `name`、`native_name`、`call_id`、`input`、`result`（`tool.before` 与 `permission.request` 要求 `result: null`） |
| `event.turn_id` | `input.submit` 与 `turn.stop` 必填；模型/压缩可选；工具与会话生命周期省略 |
| `event.input.text` | 完整用户提交文本（无 `tool`） |
| `event.native` | 模型/压缩固定为 `{}`；其他事件保留原生快照（提交事件含 `aw_turn_id`） |
| `input_digest` | `Protocol::bind_invocation` 生成的 `sha256:<hex>` 绑定，Provider 原样回传 |

响应约束：
- 最多返回 `64` 个候选效果（`[]` 不施加额外限制；生命周期事件仅接受 `observe`）。
- 失败返回 `status: "error"` 和 `error_code`（不含成功字段；`reason_code` 与 `error_code` 为 1–128 位 `[A-Za-z0-9._-]`）。
- 负整数须在 `i64` 内、非负整数须在 `u64` 内，小数与科学计数法按有限 IEEE-754 `f64` 解析。

### 身份

每条 `invoke` 携带四层 `identity`，每层标注 `provenance`（`platform_confirmed`、`peer_verified`、`application_reported` 或 `unknown`）：

| 层级 | 字段 |
| --- | --- |
| `configuration` | `config_revision`、预留 `deployment_id`（本地 Service 为 `null`） |
| `instance` | `target`、根 `instance_id`、`startup_generation`、可选进程引用 `managed_target` |
| `session` | 根 `instance_id`、`native_session_id`、`binding_generation` |
| `invocation` | 任务 Scope `task_id`、`call_id`、标准化 `tool_name`、`input_sha256` |

跨会话起止与工具回调关联时使用 `identity.instance.instance_id` 与 `identity.session.binding_generation`（`event.agent.instance_id` 标识当前任务 Scope，预约代次记于 `binding.task_version`）。AW 分别检查 `invoke` 和 `execute_obligation` 接收方的授权。

#### 根进程身份

在受信任的 `aw-provider/v1alpha2` 定义中，将 `include_process_identity: true` 与 `config` 放在同一层。私有配置和 Hook 数据无法授权。接收方支持 `identity.instance.managed_target` 的对象型引用后再启用。

旧版 `aw-provider/v1alpha2` 协议 允许 `kind: linux_process` 使用字符串形式的 `reference`。现在该类型只接受包含 `pid`、`start_ticks`、`pid_namespace` 和 `boot_id` 的对象。如需保留不透明字符串，请在发送端和接收端使用双方约定的其他 `kind`。使用默认值 `managed_target: null` 的集成无需修改。

Service 在每次向已授权的接收方发出请求前检查根进程。子任务沿用根实例的进程。引用指向受管 Agent（`platform_confirmed`）或已核验的应用实例所有者（`peer_verified`）。同一宿主进程可以承载多个会话。工具也可能在独立进程中执行。

```json
{
  "kind": "linux_process",
  "provenance": "peer_verified",
  "reference": {
    "pid": 42,
    "start_ticks": 456,
    "pid_namespace": "pid:[123]",
    "boot_id": "12345678-1234-1234-1234-123456789abc"
  }
}
```

默认值 `null` 表示引用不可用。Service 无法核验引用时也返回 `null`。下发进程策略前，先确认调用方有权执行该操作，再使用与 Service 相同的 Linux procfs PID 视图，逐项核对目标进程的四个字段。读取 `/proc/<pid>/stat` 第 22 个字段获取启动时钟计数 `start_ticks`，读取 `/proc/<pid>/ns/pid` 链接获取 `pid_namespace`，读取 `/proc/sys/kernel/random/boot_id` 获取 `boot_id`。PID 可能复用，视图或身份不匹配时停止绑定。请求摘要覆盖进程引用，授权由接收方独立核验。

### 模型发送与上下文压缩

以下事件均需具体实例与会话身份（详见[模型发送检查](../deployment/native-sdk.md#在模型发送前检查每次尝试)、[通用应用接入](../deployment/native-sdk.md#通用应用接入)与[协议样例](../../../../../src/aw/crates/aw-provider/tests/fixtures/model-compaction.json)）：

| 事件 | 元数据 | 效果与采纳边界 |
| --- | --- | --- |
| `model.before_request` | `model_request`：会话内唯一 `request_id`、从 1 计数的 `attempt`、`model`、`api`（`responses` \| `chat-completions` \| `anthropic-messages`）、`body_sha256`（压缩前） | `observe`、`block`（在发往传输层前拦截；首发、重试、切模型或正文变更均须重新决策） |
| `compact.before` | `compaction.id`、`trigger`（`manual` \| `automatic` \| `unknown`）、可选 `context_revision` | `observe`、可选 `block`（须保证原生否决保留原历史）；选定压缩内容后每次逻辑尝试触发一次 |
| `compact.after` | 同一 `compaction.id` 与 `trigger`、已提交 `context_revision` | 仅在原生提交新历史后 `observe`（取消、失败或无变化不触发） |

- **上下文正文授权**：`compact.before` 默认仅传元数据（`event.native: {}`）。仅当部署者在单个结构化 Provider 顶层设置 `include_compaction_context: true`（私有 `config` 无权授权）时，Host 才透传 `event.compaction_context`（`{"scope":"selected"|"history","messages":[...]}`，1–4096 对象，`<= 256 KiB`）。示例见 [compress2file](../../../../../providers/compress2file/README_zh.md)。
- **API 协议族映射**：`responses`（OpenAI Responses、Codex `wire_api="responses"`、Pi `openai-responses`）、`chat-completions`（Pi `openai-completions`）、`anthropic-messages`（Pi `anthropic-messages`）。

## 可选的审批资源释放通知

如果 Provider 为 `tool.before` 请求预留资源，请在 `describe` 响应的顶层添加 `"approval_release": true`。
请先升级 Host。旧版 Host 会拒绝未知字段。省略该字段或设为 `false` 即可停用通知。

待审批的 `ask` 未获批准就结束时，AW 向发起审批的 Provider 最多发送一次 `approval_release` 请求。
用户拒绝时，`outcome` 为 `denied`。审批超时时，该值为 `expired`。取消、断连、关闭或快照变更时，该值为 `cancelled`。
审批通过和原生 `permission.request` 提示均不触发通知。

```json
{"api_version":"aw-provider/v1alpha2","method":"approval_release","request_id":"release-1","invoke_request_id":"invoke-1","approval_id":"approval-1","event_id":"event-1","step_id":"confirm","outcome":"denied","config":{}}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"release-1","status":"ok"}
```

用完整的 `invoke_request_id` 匹配原 `invoke` 请求的 ID。仅释放该请求预留的资源。
如果当前目标的强制步骤或路由需要已订阅的 Provider，AW 会在发现时生成随机前缀。
此前缀可避免进程重启或不同 PID 命名空间中的调用 ID 重复。
在当前目标上仅执行 `best_effort` 观察的 Provider 无法请求审批，其调用 ID 沿用标准格式。
通知还标明审批、Service 事件和步骤的 ID，并携带原 Provider 配置。通知省略工具和会话数据。
原样回传通知自身的 `request_id`。仅返回上例中的确认响应或标准错误。AW 拒绝该通道上的效果和决策。

AW 先向调用方返回拒绝结果，再执行清理。释放实例时，AW 会等该实例的清理结束后再确认释放。
如果等待超时，请保留实例文件并重试释放。通知超时后，只要 AW 确认进程组清理完成，实例就可以释放。

如果 AW 无法确认清理结果，实例会停止接受新任务。释放该实例或其父注册时，AW 返回 `instance_cleanup_unconfirmed`。
受影响的绑定在本代 Service 内保持排空状态（`draining`）。AW 不会重发通知。
请保留实例文件。确认 Provider 及其后代进程已停止后，再删除文件。
禁止使用错误信息中的 PID 发送信号。如需回收绑定名额，请等待其他工作结束，重启 Service 并重新注册。

通知的独立时限最多为 250 毫秒，同时受 Provider 超时和清理调用方截止时间的限制。
超时后，AW 向进程组发送 SIGTERM。包装进程最多有 250 毫秒来停止嵌套命令，随后 AW 强制清理进程组。进程组核验另有 1 秒时限。
AW 单独限制清理并发数，上限取 8 和 `spec.daemon.limits.calls` 中的较小值。清理名额已满时，AW 跳过通知并记录 `release_limit`。请确保释放操作具有幂等性，并保留过期回收机制，以便在通知丢失时释放资源。

通知失败时，AW 继续阻断工具调用，并将失败信息写入私有审批审计。
如果创建或追加审计记录失败，AW 会增加 `aw service status` 中的 `result.approval_release_audit_gaps` 计数。
主审计的健康状态保持不变。

## 离线准入

`admission::preflight(config, target, capabilities)` 离线检查静态要求；`admission::admit` 依据 Provider 的 `describe` / `validate_config` 证据和可信 `AdapterCapabilities` 逐项校验启用步骤。

| 请求 | 准入结果 |
| --- | --- |
| `session.start`、`session.end`：`observe` | 双方均支持时通过（拒绝阻断、改写、工具选择器、原生步骤） |
| `input.submit`、`turn.stop`：`observe`、`block` | 双方均支持时通过（拒绝工具选择器与原生步骤） |
| `tool.before`：`observe`、`block`、`ask`、`replace_input` | 双方支持全部请求效果时通过 |
| `tool.after`：`observe` / `replace_result` | `observe` 支持时通过；末尾可串联一个或多个结构化 `replace_result` 步骤（其后不得再有非替换步骤） |
| `security.violation`：`observe`、`block` | 已验证最终结果边界（如 DeepSeek Harness）通过 |
| Adapter 不支持的启用事件（含 `required: false`） | 拒绝 |
| `events.tool.before.guard` 或高于 `native_hook` 的保证 | 拒绝 |

- **错误动作**：生命周期事件（`session.start`、`session.end`、`compact.after`）仅允许 `report`；决策与前置门禁允许 `report` 或 `block`（需 Adapter 支持）；`tool.after` 允许 `report` 或 `withhold_result`（需 Adapter 声明）。
- **`permission.request`**：携带逻辑工具与 `result: null`，准入 `observe`、`block`、`ask`。`ask` 可附 `reason_code`、`text` 与 `requested_permissions`（最多 16 类、每类最多 32 项、每项 `<= 512` 字符）。未准入 `ask` 时返回 `decision: "ask"` 会以 `provider_decision_approval_required` 阻断。
- **工具选择器**：事件与步骤的 `match.tools` 取交集（`*`、`bash`、`file_read`、`file_write`、`native:<adapter>:<name>`），未命中返回 Host `skipped` 且不启动 Provider。见[事件、效果与工具选择](../configuration.md#事件效果与工具选择)。

## 独立 stdio 示例

在仓库根目录运行 [policy.rs](../../../../../src/aw/crates/aw-provider/examples/policy.rs) 验证 `describe` 与 `validate_config`：

```bash
cd src/aw
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"demo-describe"}' | \
  cargo run --locked -q -p aw-provider --example policy
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"demo-config","config":{"blocked_tools":["example_tool"]}}' | \
  cargo run --locked -q -p aw-provider --example policy
```

确认第二条命令输出：

```json
{"api_version":"aw-provider/v1alpha2","request_id":"demo-config","status":"ok"}
```

## PostTool 文本替换

- 将所有结构化 `replace_result` 步骤连续放在 `tool.after` 的非影子步骤末尾。若后面还有未声明 `replace_result` 的非影子步骤，AW 会拒绝该配置。前面的观察器和原生 Hook 检查原始结果。
- AW 按声明顺序执行匹配的替换步骤。每次替换后，AW 更新 `event.tool.result` 和 `event.tool.result_projection`，并将 `event.native` 置为 `{}`，防止后续 Provider 从中读取原文副本。
- AW 只更新 Adapter 最终替换的文本槽。其他独立字段即使包含相同文本，也保留原值。若 Adapter 通过 `text_paths` 声明了成对路径，AW 会同时更新这两个位置。
- 只有替换步骤接收投影。投影包含 `text`、`status` 和 `content_origin`。可选字段包括 `command` 和 `text_paths`（指向 `tool.result` 的两个不同 JSON Pointer）。
- 每条 `invoke` 响应最多包含一个 `replace_result` 效果。该效果要求输入有投影，且响应提供字符串 `text`。`block` 效果可包含长度受限的 `text`。
- 若步骤未匹配、返回空效果列表，或 `best_effort` Provider 发生可恢复的故障，AW 会保留最近一次检查通过的替换结果。此规则也适用于最后一步。使用通用 SDK 时，若步骤设置了 `on_error: report` 且省略了 `assurance`，发生可恢复的故障时也会保留替换结果。
- 配置了 `on_error: withhold_result` 的步骤失败时，AW 会扣留输出并跳过后续替换。部分 Adapter 还会在其他故障下扣留输出，详见 [Codex 规则](../agents/codex.md)。
- 替换会保留原生封装和失败状态。对于 Qoder SDK 前台 Bash 失败，Worker 在消息中保留退出码，并移除结构化字段 `exitCode`。
- CLI、服务与 Provider 须同版配套部署：Host 在每条 `invoke` 中附加 `event.cwd`，旧版闭环 Schema Provider 会拒绝该字段。

### Tokenless 组合

- `tool.before` 最多允许一个强制 `replace_input` 步骤，且该事件全部强制步骤须用 `on_error: block`。
- **首位逻辑改写**（`[replace_input]` + 可选 `observe`）：后续检查读取改写后参数（支持 Qoder、Claude SDK、QwenPaw、Hermes、Pi、AgentScope）。
- **末位执行交接**（位于其他检查之后或同时声明 `block`）：支持 Pi 受管/SDK worker 内置执行器（Hermes 准入期拒绝，因终端检查在工具内部执行）。
- 需要工作区目录时读取顶层 `event.cwd`（工具参数中的 `cwd`/`workdir` 可能指向其他目录）。
- 旧 `block` 重试建议继续支持；SDK 托管 MCP handler 拒绝输入改写；当前恢复能力为 `none`。见 [Tokenless 参考](tokenless.md)与 [Core 执行](../../../../../src/aw/docs/design/zh/core-execution.md)。
