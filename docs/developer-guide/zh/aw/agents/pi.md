# Pi SDK

[English](../../../en/aw/agents/pi.md)

从 `src/aw` 运行源码示例；先按[接入教程](../integration.md)构建 AW。

受管与 SDK Worker 可在当前扩展运行器分发 `session_before_compact` 时观察 `compact.before`。手动压缩、达到阈值和上下文溢出各次回调均分配独立操作标识，原生扩展保留取消和自定义摘要的决定权。更换扩展运行器时应通过工厂新建受管会话。直接编辑历史和轮次扩展写入的压缩条目会跳过该回调。 常驻 Worker 手动压缩后可继续提交输入。启用输入检查时，AW 按 Pi 原生规则校验摘要渲染，拒绝用户内容被改写。压缩期间主动调用 `session.abort()` 仍会取消任务。

AW 在事件预算内等待观察步骤结束，再调用原生扩展。默认只发送元数据。在获授权的 Provider 绑定上设置 `include_compaction_context: true` 后，`compaction_context.messages` 依次包含 Pi 的 `messagesToSummarize` 与 `turnPrefixMessages`，不包含保留的分支记录和单独存放的前次摘要。选段为空、无法序列化、超过 4096 条消息或编码后上下文超过 256 KiB 时仅传递元数据。后续取消压缩时，原始历史可能保持不变。

## 启动 Pi SDK worker

高代码 Pi 应用使用 `adapter: pi`、公开 Coding Agent/Core SDK 与 Node.js >=22.19.0。
0.84.2 至 1.5.2 的 24 个已发布同版配对，在满足下述安装条件后通过公开工厂、输入提交和
严格输出验收。AW 检查包身份、模块布局和原生 Agent/AgentSession 接口，记录已安装的
Coding Agent 版本，管理前台 SDK worker 并接通工具前后两个 Hook 点。应用应使用已提交的
依赖锁文件安装，保留现有模型与认证配置。原生 Pi CLI 是独立入口，这个 Adapter 不启动该 CLI。

已发布的 0.85.0 Coding Agent 导入 `@earendil-works/pi-server`，但未声明依赖；需额外安装
`@earendil-works/pi-server@0.85.0`。1.0.1–1.1.0 还需将
`@earendil-works/chord`、`pi-agent-core`、`pi-ai`、`pi-codemode`、`pi-mcp` 和 `pi-tui`
锁到相同 Pi 版本。npm 不锁定传递依赖时，可能解析到接口不兼容的 `pi-codemode`，使 SDK
导入失败。保存锁文件后使用 `npm ci` 安装。

0.85.0 安装命令：

```bash
npm install --save-exact @earendil-works/pi-coding-agent@0.85.0 \
  @earendil-works/pi-agent-core@0.85.0 @earendil-works/pi-server@0.85.0
```

1.0.1–1.1.0 选择业务使用的版本并锁定同版 Pi 包；以下以 1.1.0 为例：

```bash
PI_VERSION=1.1.0
npm install --save-exact \
  "@earendil-works/pi-coding-agent@$PI_VERSION" \
  "@earendil-works/pi-agent-core@$PI_VERSION" \
  "@earendil-works/pi-ai@$PI_VERSION" \
  "@earendil-works/pi-codemode@$PI_VERSION" \
  "@earendil-works/pi-mcp@$PI_VERSION" \
  "@earendil-works/pi-tui@$PI_VERSION" \
  "@earendil-works/chord@$PI_VERSION"
```

在绝对路径的 `.mjs` 应用模块中暴露已有公共工厂与前台任务：

```javascript
export async function createSession({ sdk }) {
  return sdk.createAgentSession({
    cwd: process.cwd(),
    agentDir: "/absolute/existing-pi-agent-directory",
  });
}

export async function run(session, { args }) {
  await session.prompt(args.join(" "));
}
```

复制 [Pi 示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.pi.yaml)，
将 `argv` 改为 `[node, /absolute/application.mjs]` 并设置工具前后策略。
附带命令为中性示例。随后执行：

```bash
target/debug/aw config validate --config /absolute/aw.pi.yaml
target/debug/aw run --config /absolute/aw.pi.yaml --agent pi -- 'Your task'
target/debug/aw service status --config /absolute/aw.pi.yaml
target/debug/aw service stop --config /absolute/aw.pi.yaml
```

`--agent` 选择配置中的目标名，`adapter` 保持为 `pi`。`--native-settings`、
`--native-profile` 与 `--native-state-dir` 不是 Pi SDK 选项。AW 绑定前核验实际
安装的 SDK 版本，等待工厂与 callbacks 安装，随后报告 `AW pi native hooks ready`。
应用任务必须留在同一个前台 worker。new/resume/fork/import 替换会话使用传给
`run` 的 `createSession`，保证每次工厂返回后安装同样的 Hook 组合。已有 before
拒绝/参数修改、after 结果替换继续生效，AW after 观察最终结果。Pi 被拒绝、参数
非法、提前取消的工具没有 after callback。

Tokenless 使用[共享优化示例](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml)中的 Pi SDK 目标。
安全检查位于 `pre_tool` 之前，观察器/自定义 Hook 位于最后 `post_tool` 替换之前。
重试理由进入模型，建议命令只能通过新工具调用执行。PostTool 替换成功结果的唯一
文本块并保留 SDK metadata。即使配置 `report`，替换失败也会返回工具错误，模型可继续当前轮。原生 Hook 不能提供替换。
AW 每次生成 invocation UUID 配对，原工具 ID 保留于 `native`，提前拒绝时关闭事件。
精确 callback、身份、取消、容量与可
复现的 SDK 验收见 [Adapter 合同](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/zh/adapters/pi-adapter.md)。
修改策略前退出 Agent 并停止原服务；审计状态按同样的本地服务清理流程保留或删除。

严格输出检查使用 sec-core `scan_tool_output`，并设置
`on_error: withhold_result`。两个 Pi 包须为同一正式版，处于 0.84.2–1.5.2 的闭区间。
后续新版本需重新完成 AW 严格输出验收才能准入。
在提供 `Agent.processEvents` 的版本中，对命中严格检查或替换步骤的工具，AW 抑制中间更新，订阅者和模型只收到最终结果。
其他工具保留原生流式更新。严格检查交付 Provider 实际检查的独立 JSON 快照，
其中包含原生 after 回调的生效值及元数据。例如，带条目的原生 `Map` 序列化为 `{}`，
订阅者收到空对象。工具需要保留具名元数据时，应返回普通 JSON 对象。原生 after 回调若只覆盖 content，Pi 会移除旧的
结构化输出。扫描故障后，同一会话可以继续处理下一条输入。

工具成功返回一个文本块，且 `structuredContent.output` 与 `content[0].text`
相同时，AW 同时替换这两处文本，并保留受检 JSON 快照中的其他字段。使用 `report`
时，替换成功后也交付这份快照，工具随后修改元数据不会改变订阅者收到的结果。例如，sec-core 的
`output_mode: mask` 可以只遮盖命令输出中的敏感片段。只有一个文本块的工具
沿用单字段替换。两处文本不同时，AW 只将文本块标为可替换。如果 sec-core
无法安全替换结果，Pi 丢弃包含 details 和结构化输出在内的整份结果，仅向当前调用返回错误。
纯观察步骤的 `report` 故障保留原生交付。

## 应用自持 Worker 的挂接与恢复

`runPiWorker` 为工厂创建的每个会话绑定一个 AW Task。首次等待挂接超时后，
Worker 仍可处理文本。缺少当前策略时，Bridge 在本地拒绝工具调用。若配置了输入检查，
相应提交也会被拒绝。控制器继续在后台发现服务。

已准入会话失联后，未命中的工具仍可执行。需要前置检查或保护输出的工具会收到本地错误。
工具已开始执行时，Bridge 暂扣未经检查的结果，不会重试工具。保护输出还要求 Pi 提供
原生事件分发接点，以便抑制中间输出。连接恢复后，在原 Worker 中新建会话即可使用新策略。
已有会话跨轮次沿用原来的策略边界。

## 内建 Bash 单次审批

应用自持 Worker 在 Coding Agent 与 Core 同为 **0.84.2、1.3.0 或 1.5.2**
时支持内建 `bash` 单次审批。安装同版 AW 核心 SDK 与 Pi 适配包，配置提供审批和
沙箱启动器操作的结构化 Provider。在 `spec.events` 下选择 Bash，将启动器放在末步。

```yaml
tool.before:
  enabled: true
  required: true
  match: { tools: ["native:pi:bash"] }
  approval_timeout_ms: 30000
  steps:
    - { id: confirm, provider: policy, operation: confirm, effects: [ask], on_error: block }
    - { id: wrap, provider: policy, operation: wrap, effects: [replace_input], on_error: block }
```

`confirm` 操作可返回 `ask`。只需审批原命令时，省略 `wrap` 步骤。
部署时可预编译 Descriptor。

```bash
aw config descriptor --config /opt/app/aw.yaml --agent pi \
  --profile pi-worker-approvals > /opt/app/pi-approvals.json
```

启动 Worker 时传入应用的审批界面回调。

```javascript
import { runPiWorker } from "@anolisa/aw-sdk-pi";
import { confirmToolCall } from "./approval-ui.mjs";

await runPiWorker({
  application: "/opt/app/worker.mjs",
  configFile: "/opt/app/aw.yaml",
  descriptorFile: "/opt/app/pi-approvals.json",
  onApprovalRequested: (request, signal) => confirmToolCall(request, signal),
});
```

界面展示会话、原生工具调用 ID、绝对工作目录和 `request.toolCall.rawInputJson`
原文，返回 `allow_once`、`reject_once` 或 `cancelled`。`signal` 中止时关闭弹窗。
Pi 的原生权限回调先检查原命令，可直接否决；允许本次后，末步启动器可为同一次执行
提供替换参数。

使用 `openai-responses` API 的模型，在导入 Pi 的 Responses 模块前启动 Worker。
AW 验证安装的解析器，将最终参数字符串与完整的流式原文和 Bash 校验后的参数核对。
其他传输方式、最终参数原文缺失或不一致时均阻断审批。
描述符编译和 Worker 注册要求每个审批步骤仅选择 Bash。
策略需要改写输入时，将 `replace_input` 放在 `ask` 之后，作为最后一步。
任一层对象的成员名在解码后重复，Worker 都会在展示审批前终止调用。
原文缺失、数值精度丢失、调用变化、同名工具覆盖、取消和超时均终止执行。
无人值守 Worker 在准入时拒绝含 `ask` 的策略。这三个版本的原生权限弹窗由
`tool_call` 扩展自行管理，审批 Profile 仅声明策略触发的 `tool.before`。

## 原生启动与空闲策略更新

原生 Node 宿主可以在启动时准备 AW，再在自身进程中运行已有
`createSession` 与 `runWorker` 或 `run` 工厂。工作目录中的 `aw.yaml` 以 `pi` 指定工厂应用及其
已安装 SDK。将下面的准备代码加入宿主，重启一次，随后使用
`node native-host.mjs` 启动。

```javascript
import { execFileSync } from "node:child_process";
import { pathToFileURL } from "node:url";

const aw = "aw";
const prepared = JSON.parse(execFileSync(aw,
  ["instance", "prepare", "--agent", "pi"], { encoding: "utf8" }));
Object.assign(process.env, prepared.environment);
try {
  const { runNativeWorker } = await import(pathToFileURL(prepared.command.args[0]));
  await runNativeWorker({ application: prepared.command.args[1], args: prepared.command.args.slice(2) });
} finally {
  execFileSync(aw, ["instance", "release", "--binding", prepared.binding]);
}
```

宿主报告 Ready 后，在配置目录执行 `aw update --agent pi`。
每个会话在 prompt、工具回调与销毁期间保留同一份策略。会话未关闭、工厂正在准备
或清理尚未确认时，更新会被拒绝；关闭全部会话后再更新。新建会话采用新策略，
包括输入和 Skill 检查。严格结果控制仍要求两个 Pi 包版本相同且处于上述发布线。
准备失败时不会开放任务派发，全部会话关闭后才能释放实例。应用导出
`run(session, context)` 时，原生启动入口创建首个受管会话，并在 `context` 中提供
`createSession` 和 `closeSession`。更新实例前需要关闭所有活动会话；`run` 返回时
清理尚未关闭的会话。`input.submit` 继续要求 `runWorker`，策略更新后也遵守该限制。

## 检查 Chat Completions 请求

将 Coding Agent、Agent Core 和 `@earendil-works/pi-ai` 都锁到 1.3.0。
使用 `openai-completions` 模型的 `runWorker` 应用需把公开的 `streamSimple`
或 `stream` 导出为 `awModelStream`，并在返回每个会话前将同一函数赋给
`streamFunction`。应用负责认证。下例假设已选好 OpenAI Chat Completions
模型，且 Worker 环境中已有 `OPENAI_API_KEY`。

```js
import { streamSimple } from "@earendil-works/pi-ai/api/openai-completions";

export const awModelStream = streamSimple;

export async function createSession({ sdk, cwd }) {
  const result = await sdk.createAgentSession({ cwd });
  result.session.agent.getApiKey = () => process.env.OPENAI_API_KEY;
  result.session.agent.streamFunction = awModelStream;
  return result;
}
```

沿用托管启动方式。协作挂接时给 `runPiWorker` 传入 `modelRequests: true`，
编译 Descriptor 时选择 `--profile pi-worker-model`。普通和审批 Profile 维持原有范围。
缺少发送函数或会话实际函数与声明不符时，检查入口拒绝运行。选择该入口后，
即使已有启动工具规则，协作 Worker 也会在当前 Task 确认策略前拒绝提交。
挂接成功后，请创建新会话重新提交。

启用 `model.before_request`，配置支持 `observe` 和 `block` 的 Provider 步骤。
强制检查需将事件设为必需，并使用 `on_error: block`。使用 `report` 时，
Provider 故障可能允许发送。拒绝会让原生流在发出 HTTP 请求前以错误结束。
每次传输重试沿用请求 ID 并递增尝试序号。Provider 收到最终模型名和序列化正文的
SHA-256 摘要，正文和请求头留在应用内。

检查覆盖主对话和工具执行后经该函数发起的续轮请求。默认模型路由、自定义 fetch、
HTTP 重定向、压缩摘要、后台任务和独立模型调用均在范围外。

## 检查用户输入

[Pi 输入检查示例](../../../../../src/aw/crates/aw-service/examples/aw.pi-submission.yaml)
使用导出 `runWorker` 的常驻工厂。替换可执行文件及 sec-core socket 路径，保留应用的
模型与认证配置，再运行 `aw run --config /absolute/aw.pi-submission.yaml --agent pi -- 'Your task'`。
这份 Pi 配置同时检查输入文本、Skill 和 PII，在执行前扫描 `bash` 参数与命令，
并扫描最终工具输出；扫描故障按 `withhold_result` 隐去结果。接入其他原生工具时，
先补充工具映射与匹配规则。需单独启动 sec-core，并授权 worker 使用的 Skill 目录。
应用保留现有工厂，并导出以下 worker 入口：

```javascript
export async function createSession({ sdk, cwd }) {
  return sdk.createAgentSession({ cwd, agentDir: "/absolute/existing-pi-agent-directory" });
}

export async function runWorker({ args, withSession }) {
  await withSession({ cwd: process.cwd() }, async (session) => {
    await session.prompt(args.join(" "));
  });
}
```

`session.prompt(text, options)` 等待已配置的 `scan_prompt` 和 `scan_user_input`
步骤完成后，才进入原生 prompt 执行。中文、空白和空字符串均原样交给 Pi。
策略拒绝或 `on_error: block` 故障会使 Promise 拒绝；应用捕获后，可在同一会话提交
下一条输入。`on_error: report` 记录失败检查后继续。提供 `preflightResult` 时，
被检查拒绝的输入会收到 `false`。

启用检查后支持 interactive 来源的文本。图像/附件、`input`、`context` 和
`before_provider_request` 扩展处理器、除下文受检 `/skill:name` 路径之外的斜杠命令展开、
`steer`、`followUp`、`sendUserMessage`、`sendCustomMessage`、直接 Agent 提交及
并发 prompt 均被拒绝。使用 `expandPromptTemplates: false` 可提交字面量斜杠文本。
其余合法 prompt options 保留；模型续跑和工具重试属于既有执行，不生成新的用户提交。
最终 Agent prompt 中的用户文本必须与检查内容一致。context 和 provider-request
变换会在该检查之后改写文本，因此启用输入检查时拒绝这两类扩展。
使用上述未支持入口的应用需移除
输入事件配置，或使用支持的纯文本工厂。直接设置的 `Agent.transformContext` 和
`Agent.convertToLlm` 回调必须保留用户消息内容及顺序，包括既有历史；
`Agent.onPayload` 必须保留序列化请求。AW 隔离回调输入和输出，并在交付前拒绝改写。
受管会话的这些回调槽位固定。会新增用户消息的转换（包括 custom/summary 消息）
需要使用未开启输入检查的工厂。未配置 `input.submit` 时保留 Pi 原生输入模式和回调。

等待 `session.abort()`、`session.dispose()` 或工厂返回的 `close()`，即可取消并释放
受管任务。取消后的会话不可继续使用，后续请求需创建新工厂会话。清理最多等待 12 秒，
覆盖原生 abort、在途 prompt/检查和 dispose，随后释放 AW scope。清理失败需要重启
worker。扫描结果迟到不会触发模型请求。

## 校验 Skill 输入

为 `input.submit/check_skill` 使用 Pi 专属配置，例如 `aw.pi-submission.yaml`。
Provider 声明该事件仅支持 Pi；从同一配置选择 Qoder SDK、QwenPaw 或其他 Adapter，
会在原生 Hook 就绪前准入失败，`on_error: block` 和 `report` 均如此。
输入事件不支持 Agent 选择器。其他 Agent 应使用独立配置，移除该输入 Skill 步骤，
保留自身的 Prompt/PII 步骤及适用的工具加载前 Skill 检查。
使用自动 daemon 路径时，为两份配置设置不同的 `metadata.name`；使用显式路径时，
分别设置不同的 `state_dir` 和 endpoint。

设置 `config.skill: true`，在 `input.submit` 中将 `check_skill` 放在
`scan_prompt` 和 `scan_user_input` 前，配置见上面的输入检查示例。
按 [Skill Ledger](../../../../user-guide/zh/agent-sec-core/skill-ledger.md) 授权并签署实际
Skill 目录，再通过受管 `session.prompt` 提交 `/skill:name 可选参数`。
签名通过后指令进入模型；信任拒绝、来源变化或必需检查失败会在模型请求前拒绝 prompt。

已验证的 Coding Agent/Core 0.84.2–1.5.2 同版配对，从当前会话的 `resourceLoader.getSkills()`
选择原生首个同名对象，
固定其目录中 `SKILL.md` 的文本，复用 SDK frontmatter 解析与原生命令格式。
包含参数的最终展开文本经过全部输入检查，再以 `expandPromptTemplates: false` 提交，
原生会话不会二次选择或展开对象。文件上限 1 MiB，策略返回后再次核对来源。
Provider 用现有 V2 Ledger 返回的 `manifestHash` 认证本地清单，再将清单的
`fileHashes["SKILL.md"]` 与读取快照时的原始文件摘要比较，防止目录交换或伪造
清单摘要标签放行不同正文，沿用现有后端接口。清单访问与大小限制见
[Provider 合同](../providers/sec-core.md#加载前校验-skill)。必需 Skill 信任检查应配置 `on_error: block`。
来源变化或无法解析时拒绝采用，即使步骤配置 `on_error: report`。

普通文本和明确关闭展开的斜杠文本携带无 Skill 标记；`check_skill` 返回
`skill_not_requested`，不调用 Ledger。未知 Skill、独立 Markdown 文件以及同名扩展命令
无法提供受检来源。自动注入上下文、直接读文件及 Skill 内部命令需在各自执行点配置策略。
仅使用 pi-agent-core 的应用需要先提供业务 Skill 加载器，才能采用此 Coding Agent 来源合同。


## 任务观测

启用 `evidence` 后，每个已确认的托管 Session 独立持有有界观测任务。已配置的原生 Hook
调用产生回调元数据；Session 关闭时等待在途读取结束并释放来源会话声明。证据查询失败不会
阻断已准入的工具调用。Pi 和 Claude SDK 沿用现有来源身份范围：回调关联保持 `unverified`，
覆盖保持 `unknown`，AW 不宣称 AgentSight 历史属于该 SDK Session。这两个 Adapter 的空工具
策略不会额外安装合成观测回调。
