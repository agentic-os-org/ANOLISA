# AW Hook 与 Source 开发规则

[English](../../en/development/hooks.md)

这些规则由 [AGENTS.md](../../../../AGENTS.md) 按任务索引；修改前必须阅读适用章节。

## 语义、效果和证据

沿用配置 schema 中的 16 个名称：`session.start`、`input.submit`、`tool.before`、
`tool.after`、`permission.request`、`compact.before`、`compact.after`、
`subagent.start`、`subagent.stop`、`turn.stop`、`session.end`、`model.before_request`、
`runtime.observed`、`runtime.exited`、`security.violation`、`coverage.changed`。
名称、效果或负载变化需要兼容且版本化的合同；识别名称本身不代表能力可执行。

支持声明同时记录事件阶段、效果、目标范围、入口、运行时 profile 与采纳保证。
区分观测输入、实际执行输入、回调结果和最终交付结果。before 检查只覆盖实际检查的
输入；更强保证需要验证后续转换及最终副作用边界。结果检查只覆盖已验证字段与交付
路径，包括 profile 宣称的流式路径。保留取消和期限，`withhold_result` 等故障动作
与 Provider 效果分开。

保留现有 `security.violation` 最终结果检查语义：支持的 gate 将候选结果交给策略
判断，允许结果也经过该入口。确认违规与成功采纳阻断分别记录。审计生命周期事实不
自动建立公共 Provider Hook。原生 Session、模型 Turn、请求结束、任务排空和进程
退出分别需要身份及完成证据；框架事件对照归双语 Adapter 设计与原生测试。

## 生命周期绑定

共享生命周期要求覆盖实例／任务身份、准入、任务内固定策略修订、Provider 执行、
审计和有界清理。保留[Service 登记合同](../runtime/local-service.md)及
[原生启动流程](../architecture.md#业务自管原生启动)中已有的两种绑定：

- 普通 `Register` 工厂，包括 SDK 工厂和 QwenPaw，确认根实例 Ready 后，通过已确认的
  child Scope 执行各任务；原生清理完成前保留该 Scope 的路由快照和策略修订。
- Qoder、OpenClaw 和 Hermes 经准入的 `RegisterNative` 桥接在 Ready 后直接使用
  native root 执行。完整原生 request/tool 占用持续到清理完成，期间阻止策略更新。
  保留 owner 鉴权和回调 peer 校验；native root 无法打开 SDK child Scope。

后续统一生命周期表达时，须明确原生 request/task 身份、准入、更新占用和清理到
Scope 的映射，并在改变任一绑定前提供迁移方案和回归覆盖。

## Source 选择与生命周期

运行期统一 Source SPI 切流与每任务 Resolved Hook Plan 的运行期接管仍属开发目标；
版本化契约 `aw_contracts::source::SourceCapability`（`source-capability-v1alpha1`）、
`aw_contracts::hook_plan::ResolvedHookPlan`（`resolved-hook-plan-v1alpha1`）以及
无副作用纯求解器 `aw_core::resolver` 已定义并完成契约与离线 Shadow Plan 等价测试
（见 [Core 准入](../core-admission.md#多源-hook-求解与-shadow-plan-等价核对)）。
声明式插桩合同 `aw_contracts::instrumentation::InstrumentationProfile`
（`instrumentation-profile-v1alpha1`）同样已完成离线契约测试并可编译为
`SourceCapability`。Python 与 JS 应用可在运行时通过现有 SDK Scope 启用可选 ProfileSource。
SDK 目标还可声明内置 Profile，通过托管启动或协作式准备进入同一条 ProfileSource 准入路径
（见 [插桩 Profile](../core-admission.md#插桩-profile)）。
当前 Adapter 提供准备后的能力和原生接线；引入共享抽象时保留现有可执行合同。未接入运行期主路径的
SPI、wire 字段和 CLI 不得写成已激活的运行期功能。

新增解析按语义 Hook、效果和保证计算需求，优先选择满足要求的原生 Hook，以适合
实际运行时且已验证的插桩补缺。一个实例可组合多种来源。Python 可复用 monitoring 或
wrapper 机制，dowhen 为可选；Node/Bun 复用共享 module-patch 和 request-gate。
ptrace/BPF 观测保持已验证范围，运行时拦截本身不证明 Agent 语义关联。

Source 合同描述探测、安装、验证、激活、卸载，以及运行时／代码身份、阶段、字段映射、
效果采纳、范围、成本、失败和取消。公共原生 API 需要兼容声明及验收证据；私有代码
补丁额外验证目标指纹与接点。通用 SDK 传输不继承私有补丁的精确版本限制，核心导入
不强制加载可选插桩依赖。

每个逻辑事件／阶段及准入策略步骤选择一个派发 owner，包括纯观测步骤。执行控制
边界最多一个控制 owner，辅助来源补充证据，不重复派发同一步骤。关联经核实的
代际、Instance、task/request 与 invocation 身份，采用 Scope 的生命周期绑定同时
关联 Scope 身份；保留来源自身身份与明确的关联缺口。
不按近似时间或工具名称去重。复用 Service ledger，保留未知结果，不重试不确定的
Provider 效果或重放工具来承诺无条件恰好一次完成。

受保护工作准入前解析并验证来源。在目标模型中，每个任务固定来源分配和策略版本。
来源重配置在安全边界重新探测、安装和验证；普通策略更新不授权热补丁。分别确认
App Ready、已安装、已验证、AW Ready 和实际采纳。attach 不将已在途工作标记成
受保护。在运行期静态能力准入（`admission::preflight` 与 `resolve_shadow_preflight`）中，
适用且启用的事件，以及适用且启用的步骤所请求的效果或失败动作缺少能力支持时，
无论 `required` 取值如何都拒绝准入；启用且没有步骤的事件仍须得到支持，只有不承载任何配置要求的
额外辅助观察 Source 可以降级并显式报告。在离线多源规划（`aw_core::resolver::resolve`）中，
不满足的 `required: true` Hook 返回 `ResolveError::UnsatisfiedRequired` 拒绝，不满足的
`required: false` Hook 生成显式 `CoverageGap` 记录（`Coverage::is_complete() == false`），
由运行期准入在激活前统一拒绝任何存在缺口的计划。显式原生回退管理 Service 可用性，不能
放宽静态能力准入；须与策略兼容并保留拒绝、Provider 错误和取消。
来源失联沿已准入故障合同处理，任务内不换 owner。
机制无法撤除时，卸载可能需要重启。

纯需求解析归共享准入，进程探测和安装归 Adapter/Source。Service 管理 Instance、
Ready、Scope 激活、预算和审计，Host/executor 保留 Provider 执行。
Resolved Hook Plan 表达接入绑定，与独立 `Core::prepare/execute` 计划 API 分开。
新增 Agent 不向 Service、Core 或 Host 引入框架专属代码。

## 输入替换与原生授权

一次 `tool.before` 最多准入一个声明 `replace_input` 的执行步骤，所有执行步骤都须配置
`on_error: block`。首位逻辑改写可同时声明 `observe`。Host 将候选参数绑定到当前调用，
Service 在后续检查全部通过后才交付参数。如果改写前已有步骤（包括审批），或改写步骤同时声明
`block`，该步骤必须放在末位，并要求 Adapter 入口支持在原生权限检查后采用执行参数。
两种改写都沿用本次调用的身份、claims 和预算。原生拒绝会阻止执行。按 Tokenless
建议重试会发起新调用。

## 新增 Agent 或调整支持

新集成在三种一等入口内扩展现有合同，同一接入模式不得新增平行 launcher。
启动、检查和清理沿用该入口的既有流程。

统一 Hook、受管 MCP 和策略更新是共享 AW 能力。配置、准入、修订、生命周期所有权与
审计归公共框架，Adapter 提供原生边界和效果采纳。框架可按不同顺序交付能力；原生
边界缺失时在准入中显式声明不支持。

支持变化同一 PR 更新双语[能力参考](../../../../../../docs/user-guide/zh/aw/capabilities.md)，
记录 Adapter/Source、运行时 profile、入口、执行边界、限制与可运行验收证据。
设计决定、实现、合同测试、原生采纳验证、发行产物分别表述。静态网格覆盖默认 profile，
有条件的准备后能力另需 profile 专项测试与文档；探测成功不扩大默认支持，也不证明
原生采纳。README 与能力页展示生成网格，后者补充 MCP 和更新摘要，Agent 页面保留
具体接线说明。

策略更新复用候选准备、修订校验、持久审计和原子激活。原生请求／Scope 准入与激活
共享门控；准备中、未确认交接和未完成清理都算占用。任务的 before/after 与 MCP
检查使用同一策略修订。派发前确认原生路由采纳；更新拒绝保留旧策略，不确定清理保持
失败关闭。说明各 Adapter 已验 Ready、入口和切换边界，不从 PID 或配置监听推断 reload。
外部 PID attach、内部进程身份和更新目标选择分开。预热 worker 在首任务前确认 Ready。
控制面可为更新暂停派发，运行时 busy gate 保留；活动任务切换需要显式合同。激活后
审计失败停止派发，不能报告仍使用未变更的旧策略。当前支持归能力参考，开发顺序归设计。

在同一变更中共同更新以下各项：

1. 在 `crates/aw-adapter/src/adapter/catalog.rs` 登记原生方言和默认事件／效果 profile，
   构造准备后能力时复用。条件 profile 的新增和限制显式测试。共享来源尽量复用现有
   方言；新公共语义入口需要经准入、版本化的合同，配置 schema 同步。
2. 在 Adapter/Source 实现归一化、登记、效果采纳和卸载。启动的子进程归 `aw-exec`，
   应用自有登记与 Scope 归 Service，各入口沿原调用方编排，复用准入和回调 helper。
3. 每个事件／效果及生命周期、安全、Tokenless 组合在 `tests/regression-matrix.json`
   引用精确可运行 case；新增原生负载扩展 `crates/aw-cli/tests/regression/native.rs`。
   共享 PreTool/PostTool 测试遍历矩阵且无兜底方言，未实现夹具必须失败。
4. 从 `src/aw` 执行 `python3 scripts/check_matrix.py --write-docs`，在双语能力参考
   说明采纳限制，并同时生成两个 README 网格。
5. 在 `tests/native-matrix.json` 加入固定版本原生命令、报告、owner 和精确验收边界。
   单元 suite 声明计数，定制 suite 声明 JSON 结果与精确 case 名或观测计数；执行及
   产物汇总都验证报告。每个已登记 Agent 都必须纳入夜间验收。
6. 从 `src/aw` 执行 `python3 scripts/check.py`。门禁核对编译目录、矩阵和 schema，
   通过真实 libtest 可执行文件解析 case，拒绝缺失／忽略测试，并检查生成网格。

相关推送使用确定性的 Service/CLI/Provider 夹具。真实 SDK/CLI 采纳检查固定版本并明确
实际原生接点；传输测试不代表采纳验收。不得以忽略、opt-in 或需凭据测试替代必需矩阵
case。包验收另覆盖真实 Tokenless 二进制。

## 单次工具审批

SDK 实例通过 TypeScript 的 `onApprovalRequested(request, signal)` 或 Python 的
`on_approval_requested(request, cancel_event)` 安装审批回调。回调可返回 `allow_once`、
`reject_once`、`cancelled` 或带请求 ID 的完整答复。来源须安装回调，才能为相应事件声明
`ask`。原生权限提示走 `permission.request`，先执行策略检查。Provider 也可以在
`tool.before` 返回 `ask` 暂停调用。十个框架 Adapter 的原生审批覆盖仍为零。
TypeScript ProfileSource 支持在异步目标上运行审批回调。

Service 验证实例所有者的进程身份。`approval_next` 向所有者返回本实例及其子任务的待审请求，
并列出已撤回的请求 ID，宿主据此取消提示。所有者通过 `approval_reply` 答复。执行方保留 Hook，
携带原输入文本和目录调用 `approval_poll` 领取结果。步骤暂停时返回 `approval_pending`（请求 ID）和 `event_id`。
轮询时携带这两个 ID、`instance_id`、`raw_input_json` 和显式 `cwd`。首位逻辑改写后，
审批方看到 Service 持有的候选参数，执行方持续核对手中的原参数。末步放行可一并返回
`replace_input` 指令和 `replacement_json`，供 JSON 字符串入口逐字采纳 Provider 的参数。
Service 逐项核对原输入和改写输入中的数值。JSON 原文中的每个数都须等于工具参数中的值：
整数须能用有符号或无符号 64 位整数精确表示，浮点数须能精确表示原文中的十进制值。
例如，`-0`、`1.0`、`1e2` 和 `1000.5` 的原文均可送达审批方。
若 `1.0000000000000001` 舍入为 `1.0`，Service 会在展示该快照前拒绝调用。
SDK 每 40 毫秒轮询一次，
单次 RPC 上限为两秒。桥接进程在原生调用存续期间须续订三秒的执行方租约。Service 另按单调时钟
判定审批到期。关闭 Hook、执行方租约失效或 Scope 关闭会撤回请求。私有日志按请求 ID 和摘要关联决定。

Service 分配新的 `requestId`，保留原调用及其 `instanceId`、`sessionId`、准入配置修订 `configRevision`
和 Unix 毫秒到期时刻 `expiresAtMs`。请求记录事件、`toolCallId`、工具 `name`，并将完整的逻辑输入
一次编码成 JSON 原文保存在 `rawInputJson` 中。原生字符串保留 JSON 引号。必填的 `cwd` 保存生效的绝对
工作目录，与目录无关的工具显式传 `null`。依赖目录的工具无法确认目录时终止准入。
有原生名称、结构化权限、原因码或原因说明时，分别填写 `nativeName`、`requestedPermissions`、
`reasonCode`、`reason`。权限映射最多 16 类，每类最多 32 个互异字符串，每个字符串最多 512 个字符。
包含输入快照在内，完整 AW 请求的规范 JSON 编码最多 4 MiB。答复仅包含 `version`、`requestId` 和 `decision`，
决定可取 `allow_once`、`reject_once` 或 `cancelled`。
[请求 Schema](../../../../crates/aw-contracts/schemas/approval-request-v1alpha1.schema.json) ·
[答复 Schema](../../../../crates/aw-contracts/schemas/approval-response-v1alpha1.schema.json)

宿主向有审批权限的用户展示完整逻辑调用、目录、申请的权限和原因。宿主必须逐字展示
`rawInputJson` 原文，或无损解码并展示其中的数值。`9007199254740993` 和 `1.0000000000000001`
均须保留精确值。JavaScript 和 TypeScript 可在 `JSON.parse` 的 reviver 中通过 `context.source`
取出数字原文。Python 可用 `int` 保留整数，并以 `json.loads(snapshot, parse_float=Decimal)`
解码小数。工具输入属于私有数据。
Service 可为审计计算原请求摘要，宿主与 ACP 桥接通过请求关联直接返回决定。

- **宿主对接 ACP 客户端。** 将会话 ID、工具调用 ID、作为标题的工具名和解码后的输入投影到
  `session/request_permission`。ACP 工具调用的文本内容包含生效目录（含 `null`）、已有的原生名称、
  权限、原因码和说明，以及逐字保留的输入快照。审批界面使用这段文本展示原调用，结构化的 `rawInput`
  可能对小数取近似值。存在生效目录时，`locations` 同时提供该路径。宿主将 RPC 关联到待审批请求。
  ACP v1 允许客户端按用户设置自动选择。自动和手动选择返回相同的 `selected` 结果。
  生产宿主仅可对可信客户端启用这条审批路径，并须确认其配置要求完整、无损地展示快照，
  再由获授权的用户逐次手动选择。无法确认这些条件时，宿主必须保持该路径关闭。
  只提供“允许本次”和“拒绝本次”，按实际提供的选项 ID 转换决定，取消则返回 `cancelled`。
  遇到重复或未提供的 ID 时拒绝答复。
- **原生 ACP Agent 对接 AW。** Adapter 保留 Agent 原来的选项 ID，要求全部 ID 唯一，
  单次允许与单次拒绝各有一项。“本会话允许”等持久选项不进入 AW 审批。依据 AW 决定返回带原生
  单次选项 ID 的 ACP `selected` 结果，或返回 ACP `cancelled` 结果。可选的 `_meta` 不参与授权。
  [ACP v1 工具审批](https://agentclientprotocol.com/protocol/v1/tool-calls#requesting-permission)

TypeScript 提供 `toAcpPermissionRequest`、`resolveAcpPermissionResponse` 和
`SingleUseAcpOptions.fromNative(options).response(decision)`。Python 提供
`to_acp_permission_request`、`resolve_acp_permission_response` 和
`SingleUseAcpOptions.from_native(options).response(decision)`。Python 的结构化输入
以 `Decimal` 保存小数，发送该投影时应使用支持十进制数的 JSON 编码器。独立进程所有者
可用 `presentApprovals` 或 `present_approvals` 处理已注册实例的审批请求。

恢复时，Service 鉴别答复会话，核对待审批请求 ID，并在到期前只采纳一次决定。执行方确认等待期间
原调用的逻辑输入和 `cwd` 与快照一致。调用丢失、内容变化、拒绝、取消或到期均终止执行。
`allow_once` 恢复同一轮 `tool.before` 流程后，后续已准入的步骤可以通过 `replace_input`
改写输入。这种末位改写要求入口具备已验证的权限检查后采纳能力。原生权限校验原命令，
拒绝即终止执行。通用 ProfileSource 可以先做首位逻辑改写，再请求审批；审批方看到的参数
与原生目标收到的参数一致。Service 在审批通过后才交付参数。
审批方每次轮询上报处理中请求的 ID。未答复的请求如果缺席，Service 会重新交付，
以便在首次轮询响应丢失后恢复。
原生权限提示同样遵循事件级工具选择器。审计分别记录用户决定、原生采纳情况和工具结果。
[沙箱恢复执行需求](https://github.com/agentic-os-org/ANOLISA/issues/10744)
