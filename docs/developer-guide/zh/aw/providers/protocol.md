# Provider 协议与能力准入

[English](../../../en/aw/providers/protocol.md)

[设计索引](../../../../../src/aw/docs/design/zh/README.md) · [架构总览](../../../../../src/aw/docs/design/zh/architecture.md)

`aw-provider` 定义实验性的 `aw-provider/v1alpha2` 接口，供外部策略程序使用，
并离线检查消息和请求的能力。它将统一配置衔接到 Provider 合同，本身不启动进程、
安装 Agent Hook 或建立运行时绑定。原生接入由 `aw-adapter` 实现、`aw-cli` 编排，支持范围见[能力矩阵](../../../../user-guide/zh/aw/capabilities.md#hook-支持矩阵)。


## 传输约定

执行约定为每个方法启动一个进程：调用方按配置的 argv 启动程序，将一个 UTF-8
JSON 对象写入 stdin 后关闭 stdin。Provider 仅在 stdout 返回一个 JSON 对象，
诊断写入 stderr；不隐式执行 shell 展开。`aw-provider` 定义并校验消息，
[本地 Provider Host](../../../../../src/aw/docs/design/zh/runtime/provider-host.md) 通过 `aw-exec` 执行交互。

策略阻断是成功结果，进程退出码必须为零。非零退出码表示执行失败，不论 stdout
内容是什么。JSON 非法、消息超限、身份不匹配和效果不合法都属于失败，不是策略判断。
Host 在应用配置的失败策略时必须保留这一区别；本离线库不执行原生效果。

请求和响应 Schema 随 crate 提供：

- [请求 Schema](../../../../../src/aw/crates/aw-provider/schemas/request-v1alpha2.schema.json)
- [响应 Schema](../../../../../src/aw/crates/aw-provider/schemas/response-v1alpha2.schema.json)

`Protocol::new` 无需网络即可编译 Schema。`Protocol::parse_request` 校验请求，
`Request::as_value` 提供已检查的值。`Protocol::check_response` 将响应与请求
匹配，返回 `Reply::Description`、`Reply::Configuration` 或 `Reply::Invocation`。
消息最多 1 MiB、32 层嵌套，Host 可以设置更小的输出上限。解析拒绝重复键和额外
JSON 文档。公共信封拒绝未知字段；Provider 私有配置和原生
载荷保持为 JSON 数据，不作为可执行内容或原生设置解释。

## 三个方法

每条请求包含 `api_version`、`method` 和请求 ID。Provider 必须返回相同版本和
请求 ID。调用方分配 ID，并负责其生命周期及与所选 Provider 实例的关联。

| 方法 | 调用时机 | 关键请求字段 | 关键成功响应字段 |
| --- | --- | --- | --- |
| `describe` | 能力发现／准入 | `api_version`、`method`、`request_id` | `operations[]`（`name`、`events`、`effects`、可选 `event_adapters`） |
| `validate_config` | 配置准入 | `config`（私有 JSON 对象） | `status: "ok"`（或 `status: "error"`、`error_code`） |
| `invoke` | 运行时 Hook 评估 | `operation`、`config`、`config_revision`、`budget_ms`、`allowed_effects`、`input_digest`、`event` | `input_digest`（原样回传）、`effects[]` |

发现阶段拒绝协议版本不匹配的 Provider。升级时同时更新 Provider 二进制与配置。

### `describe`

```json
{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"describe-1"}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"describe-1","status":"ok","operations":[{"name":"check","events":["tool.before"],"effects":["observe","block"]},{"name":"record","events":["tool.after"],"effects":["observe"]}]}
```

描述最多声明 64 个操作及其支持的事件和效果，操作名不得为空或重复。声明来自 Provider，不能
扩大 Adapter 的可信能力或证明运行时身份。词表识别配置中的全部 16 个事件。Provider 执行链按三类门禁在所选 Adapter 支持相应
事件与效果时准入运行时 Hook：生命周期事件（`session.start`、`session.end`、`compact.after`）、
决策门禁（`input.submit`、`permission.request`、`turn.stop`、`model.before_request`、`compact.before`、`security.violation`）以及按槽位约束的
改写门禁（`tool.before`、`tool.after`）。提交检查需要受支持的 resident 入口，
例如 Qoder SDK、QwenPaw 或 Pi；内置框架能力集仅在对应原生 Source 接通并验收后
声明 `session.start`、`session.end` 和 `turn.stop`。

操作可以通过可选 `event_adapters` 限制某个事件支持的 Adapter，例如
`"event_adapters":{"input.submit":["pi"]}`。键必须出现在该操作的 `events` 中；
每个列表包含 1–64 个不重复 ID，ID 最多 128 个 ASCII 小写字母、数字或连字符，
且以字母开头。未列出的事件没有 Provider 声明的 Adapter 限制。
准入会在原生 Hook 就绪前，将当前目标的可信 Adapter ID 与列表核对。
不匹配时准备失败，`on_error` 不会改变该结果，也不会静默跳过步骤。
此声明约束能力，配置目标选择仍遵循现有规则。此类 Provider 应与支持该字段的
Host 一起部署；旧 Host 在发现阶段会拒绝未知字段。

### `validate_config`

```json
{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"validate-1","config":{"rule_sets":["command-safety"]}}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"validate-1","status":"ok"}
```

`config` 是必填 JSON 对象。Provider 定义其 Schema，必须拒绝不支持或非法的设置。AW 检查响应，
并保留它与本次校验的精确配置之间的关联。成功响应不代表 Agent 配置通过校验、
规则已经安装或 Provider 可执行文件已经认证。

### `invoke`

```json
{"api_version":"aw-provider/v1alpha2","method":"invoke","request_id":"invoke-1","operation":"check","config":{"blocked_tools":["Bash"]},"config_revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","budget_ms":5000,"allowed_effects":["observe","block"],"event":{"name":"tool.before","agent":{"adapter":"qoder","binding_id":"qoder","instance_id":"inst-1"},"session_id":"sess-1","tool":{"name":"bash","native_name":"Bash","call_id":"call-1","input":{"command":"ls"},"result":null},"native":{}},"identity":{"configuration":{"config_revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","deployment_id":null,"provenance":"platform_confirmed"},"instance":{"target":"qoder","instance_id":"inst-1","startup_generation":"f046ddf1d886f3288ab54ede06cc962b9adc8486e37313b6e3a85fb62c6dbccb","managed_target":null,"provenance":"platform_confirmed"},"session":{"instance_id":"inst-1","native_session_id":"sess-1","binding_generation":"8c7285878b143f2ae6854f6fff028852bfb1279335f100b9447e34874c7b27f1","provenance":"application_reported"},"invocation":{"task_id":null,"call_id":"call-1","tool_name":"bash","input_sha256":"4cf29611a66934862f29acfcc817e30b905c1ab73d5e65831413eb6b454d49db","provenance":"application_reported"}},"input_digest":"sha256:8755b1d11db881b393b36d752d17c984dd238793b3686649ac98c5e78ccf6b3d"}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"invoke-1","status":"ok","input_digest":"sha256:8755b1d11db881b393b36d752d17c984dd238793b3686649ac98c5e78ccf6b3d","effects":[{"type":"block","reason_code":"tool_policy"}]}
```

调用包含配置的操作、私有配置、配置版本、剩余预算、允许的效果、统一事件和不透明
输入摘要。随附 JSON Schema 校验消息信封与各事件字段形状，`Protocol` 进一步校验
各事件门禁允许的效果集合及请求-响应绑定。通过检查的成功响应返回相同摘要及候选
效果列表。空列表不增加约束；`observe` 请求观测；`block` 可拒绝待提交输入、过早
轮次停止或尚未执行的工具调用，也可在支持 `security.violation` 的 Adapter 边界
暂扣最终工具结果；生命周期事件（`session.start`、`session.end`、`compact.after`）仅允许
`observe`。候选效果在本库中不写入审计记录，也不授予原生权限。
`Outcome::requests_block()` 只报告候选效果中是否包含阻断请求。

| 调用字段 | 含义 |
| --- | --- |
| `operation`、`config` | 所选 Provider 操作及已校验的私有设置 |
| `config_revision` | 调用方精确配置文档的 SHA-256，以 64 位小写十六进制表示 |
| `budget_ms` | Host 提供并执行的正数剩余预算 |
| `allowed_effects` | 为本次操作和事件准入的效果 |
| `event.cwd` | 可选。Host 绑定的工作目录，以 `/` 开头，最多 4096 个字符，且不含控制字符 |
| `event.agent` | Adapter、配置的 `binding_id` 和可空的运行时 `instance_id` |
| `event.session_id`、`event.tool.call_id` | 原生标识；会话、轮次、提交、模型及压缩事件的 `session_id` 非空，工具事件缺失时为 null |
| `event.tool` | `tool.before`、`permission.request`、`tool.after` 和 `security.violation` 携带 `name`、`native_name`、`call_id`、`input`、`result`。前两种事件要求 `result` 为 null |
| `event.turn_id` | 提交和轮次停止事件必填。模型发送和压缩事件有原生轮次时携带，会话内轮次外的后台任务可省略。工具和会话生命周期事件省略。 |
| `event.input.text` | 提交事件专用的完整用户文本；事件不带 `tool` |
| `event.native` | 模型和压缩事件固定为空对象。其他事件保留 Adapter 回调快照，提交快照带 Adapter 生成的 `aw_turn_id` |
| `input_digest` | 为完整调用生成的不透明绑定 |

事件保留配置中的 Adapter 和绑定、可获得的原生会话及调用标识、任意工具名、JSON
参数、工具结果和原始载荷。缺失的标识为 null。JSON 对象键可以包含 Unicode。
负整数字面量必须落在 `i64` 范围内，非负整数字面量必须落在 `u64` 范围内；
超出范围的整数字面量被拒绝。小数和指数形式按有限 IEEE-754 `f64` 值处理。
协议不支持任意精度数字，也不保证原始数字拼写的无损往返；以字符串表示的大标识
仍保持字符串。

私有值和工具结果在上述数字范围内保留 JSON 类型和 Unicode 数据。字符串结果
不会被悄悄解析成另一个对象，null 结果也不证明执行成功。协议不推断未知工具属于
shell，不认证其参数来源。

`Protocol::bind_invocation` 接收不含 `input_digest` 的本地调用，对紧凑 JSON
序列化计算摘要，再加入 `sha256:` 前缀的绑定。`parse_request` 校验此绑定；Provider
在响应中原样返回，无需重新实现序列化。该摘要域与 `aw-contracts` 更严格的
canonical wire 编码不同。摘要一致不证明发送方已认证或效果已采用。
`config_revision` 标识调用方提供的配置；本库仅检查其格式，不核实配置文件的存在或内容。

错误响应使用 `status: "error"` 和 `error_code`，不得包含成功字段。非法响应或
Provider 错误产生协议错误，协议检查器不会将其转成成功的 `block` 结果。
最多返回 64 个效果。`reason_code` 和 `error_code` 由 1–128 个 ASCII 字母、数字、
下划线、连字符或句点组成。库的错误显示不回显不可信代码或载荷，其诊断用途由调用方控制。

### 身份

每个 `invoke` 在 `event` 之外携带 `identity`。部署与实例归属由准入运行时提供，
会话与工具的原生语义由应用通过 Adapter 上报。

| 层级 | 身份字段 |
| --- | --- |
| `configuration` | `config_revision` 固定实际策略字节。`deployment_id` 为预留字段，在存在可信部署来源前保持 null。 |
| `instance` | `target`、根 `instance_id`、不透明的 `startup_generation`，以及预留的 `managed_target`。受管对象引用包含 `kind`、`reference` 和自己的 `provenance`，本地 Service 中保持 null。 |
| `session` | 根 `instance_id`、`native_session_id` 和 `binding_generation`。关联键以已准入的根实例为作用域，进程代次可用时也纳入计算。 |
| `invocation` | 任务 Scope 内的 `task_id`、`call_id`、标准化 `tool_name` 和 `input_sha256`。摘要使用工具参数或提交输入的紧凑 JSON。 |

每层用 `provenance` 记录来源。`platform_confirmed` 表示受管启动器或 Service 配置
确认的事实。`peer_verified` 表示通过操作系统对端身份核验的进程。`application_reported`
表示在该运行上下文中由应用上报的原生语义。`unknown` 表示来源未知。可信部署来源尚未提供
对应事实时，本地 Service 将部署 ID 和受管对象引用填为 null。

任务执行期间，`event.agent.instance_id` 标识回调的 Scope。跨回调关联使用
`identity.instance.instance_id` 和 `identity.session.binding_generation`，涵盖会话开始、请求与
工具回调以及会话结束。原生会话名仅在所属实例内有效。原生请求具有预约记录且满足动作绑定条件时，
预约代次记录在 `binding.task_version`。Provider 原样返回 Host 提供的 `input_digest`，它绑定完整身份、事件及调用信封的
其他字段。`provenance` 由准入运行时声明，Provider 无法独立核验该来源。

`execute_obligation` 请求同时携带已准入动作的 `identity` 和 `binding`。绑定实例须等于
调用身份中的任务或根实例。`Protocol::bind_obligation` 要求调用方提供该既有身份，
不会根据不完整的回调凭空构造。

### 模型发送与上下文压缩

下列事件沿用 `spec.events` 策略、Provider 调用信封和任务绑定，要求提供实例与会话身份。每个原生 Profile 须分别证明接点与配置所需的效果才能通过准入。持有最终发送权的应用可通过 `sdk/application` [显式启用模型检查](../deployment/native-sdk.md#在模型发送前检查每次尝试)。[应用 SDK](../deployment/native-sdk.md) 可观察 `compact.before`。各原生入口的支持范围见[能力表](../../../../user-guide/zh/aw/capabilities.md)。

| 事件 | Provider 调用元数据 | 效果与原生采纳边界 |
| --- | --- | --- |
| `model.before_request` | `model_request` 包含会话内唯一的逻辑请求 `request_id`、从 1 开始的发送序号 `attempt`、实际 `model`、协议类别 `api`（如 `responses`）和 `body_sha256`（传输压缩前，最终编码正文的 SHA-256 小写十六进制值）。 | `observe` 读取元数据；`block` 在向传输层交付之前停止该次发送。首发、重试和模型切换分别检查，正文变化后先前决定失效。 |
| `compact.before` | `compaction.id` 标识会话内的一次压缩尝试。`trigger` 取 `manual`、`automatic` 或 `unknown`。可选的 `context_revision` 指向压缩前活动历史。 | `observe` 观察一次压缩尝试。支持原生否决且否决后保留原历史的 Profile 可声明 `block`。 |
| `compact.after` | 沿用同一次压缩的身份和触发方式；能取得已提交历史版本时填写 `context_revision`。轮次外的压缩可省略 `turn_id`。 | 原生运行时提交新历史后才允许 `observe`。取消、摘要失败或历史未变时不产生提交事件。两个阶段可各自验收。 |

运行时选定要压缩的内容后，Source 在首次折叠或生成摘要前采集一次 `compact.before`。仅检查压力、自动触发条件未满足或没有选中内容时跳过。轮次外手动压缩省略 `turn_id`。

每次尝试对应一个逻辑事件，投递可能失败。分批处理、内部重试和重复投递沿用同一个 `compaction.id`。独立尝试即使在同一轮也使用新 ID。后续失败、取消或历史未变都保留已采集的事件。

共享的 PreCompact 命令每次调用生成新 ID。使用该入口的 Adapter 须保证每次尝试只调用一次。

各 Profile 须说明原生入口是否在预算内等待 Provider 完成。异步投递时，Provider 可能在新历史提交后才执行。默认只传元数据。

部署者可在单个结构化 Provider 的 `protocol`、`transport` 同级配置 `include_compaction_context: true` 授权传递正文。Provider 私有配置和能力清单无权自行授权。Host 向其他 Provider 投递时移除 `event.compaction_context`。支持快照的 Source 可在 `compact.before` 发送 `{"scope":"selected","messages":[{"role":"user","content":"example"}]}`。`selected` 表示选中的消息，`history` 表示应用的全部活动历史。消息按原顺序排列，字段由 Source 定义，限 1 至 4096 个 JSON 对象，紧凑 JSON 序列化后最多 256 KiB。缺失时视为正文不可用，禁止跟随事件中的路径读取会话。生命周期审计仅保留元数据。完整用例见 [compress2file](../../../../../providers/compress2file/README_zh.md)。

Adapter 在构造事件前将原生协议标识转换为 AW 的协议类别。OpenAI Responses 统一使用 `responses`，适用于 Codex 的 `wire_api="responses"` 和 Pi 的 `api="openai-responses"`。OpenAI Chat Completions 使用 `chat-completions`（Pi 为 `openai-completions`），Anthropic Messages 使用 `anthropic-messages`（Pi 同名）。兼容端点按实际传输协议归类。公共请求 Schema 只接受这三个值。接入新的传输协议时，先在 Schema 中加入公共名称，再由 Adapter 声明支持。

后台标题生成、手动压缩的摘要生成都可在会话内的用户轮次之外发送模型请求。仍须用请求、尝试、会话和实例身份绑定每次决定。

Provider 可以按模型、协议类别、尝试序号和正文指纹判断。该元数据合同将 `native` 固定为空对象，不传输请求头、URL、消息正文或摘要。提示词和工具 schema 的内容检查需要独立授权的数据投影。摘要模型调用与历史提交分别触发各自事件。发送阻断验收核对模型端实收为零，压缩阻断验收核对活动历史保持原样。[协议样例](../../../../../src/aw/crates/aw-provider/tests/fixtures/model-compaction.json)

## 离线准入

`admission::preflight(config, target, capabilities)` 根据受支持的模型和可信 Adapter
能力检查已启用的配置需求，不执行发现或启动进程。Host 在启动任何 Provider 前运行
预检。返回的步骤仍是候选项；预检不证明 Provider 支持这些需求。

`admission::admit` 接收已通过静态检查的 `aw_config::Configuration`、目标 ID、
调用方信任的 `AdapterCapabilities`，以及按配置 Provider ID 绑定的证据。每项
Provider 证据包括已检查的描述和私有配置校验结果。Adapter 证据包含 Adapter、
版本、入口及支持的事件与效果；调用方须从与实际运行时匹配的可信来源取得这些事实。

准入逐项确认启用且选中的步骤具有受支持的操作、事件和效果，配置校验证据与该
Provider 的精确私有配置一致。成功返回已检查的步骤；不返回 Core `PreparedPlan`，
不安装绑定、不启动 Agent，也不报告 `Ready`。
当前传输模型要求 `stdio` 和 `location: agent`。禁用事件和步骤不要求发现证据。
准入保留单个事件内的步骤顺序，不调度不同事件，也不选择串行或并行执行。

| 请求 | 准入结果 |
| --- | --- |
| `session.start`、`session.end`：`observe` | Provider 与 Adapter 均支持时通过；拒绝阻断、改写、启用态工具选择器和原始 native-hook 步骤 |
| `input.submit`：`observe`、`block` | Provider 与 Adapter 均支持时通过；拒绝工具选择器和原始 native-hook 步骤 |
| `turn.stop`：`observe`、`block` | Provider 与 Adapter 均支持时通过；拒绝改写、启用态工具选择器和原始 native-hook 步骤 |
| `tool.before`：`observe`、`block`、`ask`、`replace_input` | 所选操作和 Adapter 均支持全部请求效果时通过 |
| `tool.after`：`observe` | 双方均支持时通过 |
| `tool.after`：`replace_result` | 单个结构化步骤与可信文本替换能力 |
| `security.violation`：`observe`、`block` | Provider 与 Adapter 均支持时用于 DeepSeek Harness 最终结果边界 |
| 生命周期阻断、`tool.after` 阻断 | 拒绝 |
| 启用 Adapter 不支持的事件 | 拒绝，`required: false` 也不例外 |
| `events.tool.before.guard` 配置字段 | 运行时准入拒绝；工具执行前的检查配置在 `tool.before` 步骤中 |
| 事件与步骤的 `match.tools` | 工具事件（`tool.before`、`tool.after`、`security.violation`）接受；Host 仅调用同时匹配两层选择器的工具 |
| 高于 `native_hook` 的保证 | 拒绝 |
| 缺少 Provider、操作、能力或匹配的配置校验证据 | 拒绝，并给出明确原因 |

生命周期事件（`session.start`、`session.end`、`compact.after`）仅支持 `on_error: report`。决策与工具执行前门禁（含 `model.before_request` 和 `compact.before`）的 `on_error` 支持 `report`；Adapter 支持阻断时，也可以使用 `block`。
工具执行后的失败支持 `report`；已准备的 Adapter 显式声明该事件失败动作时，
还支持 `withhold_result`。目前普通 Qoder SDK 和 QwenPaw resident 入口声明该能力。其他动作拒绝。

`required: false` 不允许静默丢弃已启用但不受支持的步骤。所有启用的结构化
Provider 仍须在运行时选择工具之前提供发现证据和精确的配置校验证据。

事件与步骤选择器取交集；任一层省略或使用 `["*"]` 时，该层覆盖全部工具。
标准选择器 `bash`、`file_read`、`file_write` 匹配规范化的 `event.tool.name`；
精确的 `native:<adapter>:<name>` 匹配 `event.agent.adapter` 和保留的
`event.tool.native_name`。名称区分大小写，不提供 glob 或正则模式，见
[配置参考](../configuration.md#事件效果与工具选择)。回调归一化、绑定检查和单次
执行占用之后，未匹配步骤返回 Host 生成的跳过结果，不调用 Provider，也不产生
效果。事件校验、共享期限、取消、顺序和完成审计仍生效。
Provider 只接收选中的调用，负责私有的输入提取和后端策略。

原生拒绝和待确认权限请求优先于中立或跳过结果；不受支持的参数改写仍被拒绝。
Provider 结果不授予原生权限。`permission.request` 携带逻辑工具及值为 null 的 `result`，
可声明 `observe`、`block` 或 `ask`。准入的 `ask` 效果可携带 `reason_code`、
`text` 与 `requested_permissions`（最多 16 类，每类最多 32 个互异字符串，每项不超过
512 个字符）。决策操作也可返回 `decision: "ask"`，说明字段名为 `reason`。
未准入 `ask` 时，该决定以 `provider_decision_approval_required` 阻断调用。

`aw-host` 在本地执行时落实超时、事件预算和输出限制。离线准入本身无法落实耗时
限制、进程回收、原生调度或失败处理。因此，准入通过只是建立可运行原生绑定的
前置条件之一。


## 独立 stdio 示例

[policy.rs](../../../../../src/aw/crates/aw-provider/examples/policy.rs) 以独立程序实现三个方法。
从仓库根目录运行：

```bash
cd src/aw
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"demo-describe"}' | \
  cargo run --locked -q -p aw-provider --example policy
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"demo-config","config":{"blocked_tools":["example_tool"]}}' | \
  cargo run --locked -q -p aw-provider --example policy
```

每条命令启动一个独立 Provider 进程。`printf` 添加换行并关闭管道，示例读取 stdin
直到 EOF，再解析唯一的 JSON 请求。换行属于 JSON 空白，不表示第二条消息。
第一条命令输出 `check` 的 JSON 描述；第二条在 stdout 输出以下 JSON 确认，
字段顺序不影响含义：

```json
{"api_version":"aw-provider/v1alpha2","request_id":"demo-config","status":"ok"}
```

示例只接受一项私有设置 `blocked_tools`，其值为工具名数组。`invoke` 在工具执行前
匹配 `event.tool.native_name`，命中且本次调用允许 `block` 时请求阻断；其他调用，
包括工具执行后事件，返回空效果列表。这是示例策略，不是 sec-core 实现或内置安全
规则集。运行示例不会启动 Agent，也不使 AW 库开始执行命令。


## PostTool 文本替换

结构化 `tool.after` 操作在可信 Adapter 能力支持时可以请求 `replace_result`，并且
必须是事件最后一个启用步骤；之前可保留观察、布尔 Hook 和原生 Hook。第二个替换
步骤或替换之后还有启用步骤时，准入会拒绝。布尔 Hook 不能请求该效果。Provider 与 Adapter 证据仍
分别检查。工具选择器保留这一准入顺序；未匹配的替换步骤返回跳过，保留原始结果。
只有已准入的替换步骤获得可选投影，既有观察步骤保持原事件形态。Adapter 可提供 `event.tool.result_projection`，包含 `text`、`status`、
`content_origin` 及可选 Shell `command`。原 `result` 和原生载荷保留，并参与请求绑定。

可选的 `text_paths` 包含两个相对于 `tool.result` 的不同 JSON Pointer。两者须指向与投影一致的文本。
Adapter 向两处同时写入同一个替换文本，保留其他字段。

`replace_result` 效果要求字符串 `text`；`block` 可携带非空、有界的 `text` 原因，其他效果拒绝该字段。响应最多包含一个
替换，且要求输入中存在投影。缺少投影时只允许不替换的结果。Adapter 替换选定文本
槽并保留失败状态。原生结果结构通常保持不变。[Qoder SDK 前台 Bash 非零退出](../deployment/native-sdk.md#按配置接入-qoder)
时，Worker 在替换后仅在正文中保留退出码，移除结构化的 `exitCode` 字段。
AW Journal 不记录替换文本。模型实际收到的内容需另行验证。
CLI、服务和 Provider 须按同一验证构建配套部署。
Host 在每个 invoke 请求中写入 `event.cwd`。按旧版 Schema 校验的 Provider 会拒绝该字段，即使没有启用沙箱策略也须同步升级。

### Tokenless 组合

`tool.before` 最多有一个执行策略的步骤声明 `replace_input`，所有执行策略的步骤
统一使用 `on_error: block`。逻辑改写放在首位，声明 `replace_input`，可附带 `observe`。
后续检查看到改写后的参数，最后一个成功回调交付参数。改写前已有其他检查，或改写步骤同时声明
`block` 时，该步骤属于执行交接，必须放在末位。选择改写的响应只返回一个 `replace_input`
效果，对象 `input` 保留原参数的全部键。返回 `block` 会记为策略拒绝。

Pi 的受管和 SDK worker 支持执行交接。当前工具同时命中事件和交接步骤的工具选择器时，
Pi 先用原生前置回调检查原始参数。放行后 AW 执行检查，末位步骤可为同一次调用提供执行参数。
交接要求当前执行器为 Pi 注册的内建工具。同名 SDK 或扩展工具可使用独立工作目录，
命中交接时会在调用 Provider 前阻断。未命中的工具沿用原生回调行为。Hermes 支持首位逻辑改写。其终端命令检查发生在前置 Hook 返回后的
工具内部，因此 AW 在准入阶段拒绝 Hermes 的执行交接策略。

Provider 需要绑定的工作目录时，读取顶层 `event.cwd`。工具参数中的 `cwd` 或 `workdir` 可以指定其他目录。

旧 `block` 重试建议继续受支持。PostTool 只替换获准的文本槽。SDK 托管的 MCP
handler 会在检查候选参数前拒绝输入改写。
RTK 归属、结果分类和遥测设置见[Tokenless 参考](tokenless.md)。
当前接入的恢复能力为 `none`，Schema/BeforeModel 与 Retrieve 接点尚未开放。
Core 计划 API 的独立合同见[Core 执行](../../../../../src/aw/docs/design/zh/core-execution.md)。
