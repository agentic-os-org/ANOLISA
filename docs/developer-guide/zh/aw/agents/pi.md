# Pi SDK

[English](../../../en/aw/agents/pi.md)

本指南说明如何将 Pi Coding Agent / Agent Core SDK（Node.js `>=22.19.0`，已验证 `0.84.2` 至 `1.5.2`
共 24 组同版配对）通过受管启动（`aw run`）、原生启动（`aw instance prepare`）或由应用启动和管理的 SDK Worker
（`runPiWorker`）接入 AW。先按[接入教程](../integration.md)构建 AW，再从 `src/aw` 运行源码示例。
本 Adapter 不启动原生 Pi CLI。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管前台 worker | `aw run --agent pi` | `input.submit`（配合 `runWorker`）、`check_skill`、`tool.before`、`tool.after`（`replace_result`、`withhold_result`）、`compact.before` |
| 原生启动 + 空闲更新 | `aw instance prepare` + `aw update --agent pi` | 保留 `node native-host.mjs`；所有会话关闭后更新策略 |
| 由应用启动和管理的 SDK Worker | `@anolisa/aw-sdk-pi`（`runPiWorker`）+ `aw connect --sdk-pid` | 协作式挂接（`pi-worker-hooks`），可选内建 Bash 单次审批（`pi-worker-approvals`，限 `0.84.2`/`1.3.0`/`1.5.2`） |

### 上下文压缩（`compact.before`）

受管与 SDK Worker 在扩展运行器分发 `session_before_compact` 时观察 `compact.before`（手动、阈值与溢出回调各自获得独立操作 ID；
AW 在事件预算内等待观察完成后再调用原生扩展）。

- 原生扩展保留取消与自定义摘要决定权；压缩期间调用 `session.abort()` 仍可取消任务。直接编辑历史和轮次扩展写入的压缩条目会跳过此回调。
- 在获授权的 Provider 绑定设置 `include_compaction_context: true`，即可在 `compaction_context.messages` 依次接收
  `messagesToSummarize` 与 `turnPrefixMessages`（不含保留分支记录与前次摘要；选段为空、无法序列化、超 4,096 条或超 256 KiB 仅报元数据）。
- 启用 `input.submit` 时，AW 校验 Pi 原生摘要渲染并拒绝用户内容被改写。更换扩展运行器时请新建受管会话。

## 启动 Pi SDK worker

1. 用已提交的锁文件安装版本一致的 Coding Agent / Agent Core 配对并执行 `npm ci`：
   - **`0.85.0`** 需额外安装未声明的 `@earendil-works/pi-server@0.85.0`：

```bash
npm install --save-exact @earendil-works/pi-coding-agent@0.85.0 \
  @earendil-works/pi-agent-core@0.85.0 @earendil-works/pi-server@0.85.0
```

   - **`1.0.1`–`1.1.0`** 需锁定整套 Pi 包版本，避免 npm 解析到不兼容的传递依赖 `pi-codemode`：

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

2. 在绝对路径的 `.mjs` 模块中导出 `createSession` 与 `run`（new/resume/fork/import 替换会话须使用传给 `run` 的
   `createSession` 以保留 AW Hook 组合）：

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

3. 复制 [Pi 示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.pi.yaml)，
   将 `argv` 设为 `[node, /absolute/application.mjs]`，校验并启动（`--native-*` 不适用于 Pi SDK）：

```bash
target/debug/aw config validate --config /absolute/aw.pi.yaml
target/debug/aw run --config /absolute/aw.pi.yaml --agent pi -- 'Your task'
target/debug/aw service status --config /absolute/aw.pi.yaml
target/debug/aw service stop --config /absolute/aw.pi.yaml
```

4. 确认输出 `AW pi native hooks ready` 后再提交任务。

### 工具输出、Tokenless 与严格扣留

- **Hook 组合**：AW 保留已有 Hook 的拒绝、改写和替换结果；AW after 观察最终结果。被拒、参数非法或提前取消的工具不触发
  after 回调。修改策略前先退出 Agent 并停止 Service。详见
  [Adapter 合同](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/zh/adapters/pi-adapter.md)。
- **Tokenless**：使用[共享优化示例](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml)
  中的 Pi 目标。将安全检查放在 `pre_tool` 之前，观察器与自定义 Hook 放在最后 `post_tool` 替换之前。即使在 `report` 下，
  替换失败也会返回工具错误，会话可继续。
- **严格输出检查与局部 PII 脱敏**：将 `sec-core` 的 `scan_tool_output` 设为 `on_error: withhold_result`
  （要求 Coding Agent/Core 同为 `0.84.2`–`1.5.2` 正式版）。具备 `Agent.processEvents` 的版本会为命中工具抑制中间流式输出，
  并交付 Provider 实际核验的独立 JSON 快照（例如 `Map` 会序列化为 `{}`，需保留具名元数据时应返回普通 JSON 对象）。
  当成功工具返回一个文本块且与 `structuredContent.output` 相同时，AW 同步替换两处（如 `sec-core` `output_mode: mask`）
  并保留快照中其余字段。两处不同时仅投影文本块；安全替换失败时丢弃整份结果（含 details 与结构化输出）并仅向该调用返回错误。
  纯观察步骤失败保持原生交付。

## 由应用启动和管理的 Worker 挂接与恢复

`runPiWorker` 为每个会话绑定一个 AW Task：

- **挂接超时**：纯文本仍可继续，工具在本地拒绝，启用 `input.submit` 时相应提交也被拒绝；控制器在后台继续发现服务。
- **准入后失联**：未命中工具照常运行；需要前置检查或输出保护的工具返回本地错误，已开始执行的受保护工具暂扣未检输出且不重试
  （依赖原生事件分发接点抑制中间输出）。重连后在原 Worker 中新建会话即可采用新策略，已有会话沿用原边界。

## 内建 Bash 单次审批

由应用启动和管理的 Worker 在 Coding Agent/Core 同为 **`0.84.2`、`1.3.0` 或 `1.5.2`** 且使用 `openai-responses` 模型 API
时支持内建 `bash` 单次审批。

前提条件：

- 安装版本匹配的 `@anolisa/aw-sdk` 与 `@anolisa/aw-sdk-pi`。
- 在导入 Pi Responses 模块**之前**启动 Worker，使 AW 能核验解析器。
- 将 `tool.before` 及每个审批步骤限定为仅匹配 `native:pi:bash`。如同时改写输入（如沙箱启动器），将 `replace_input`
  放在 `ask` 之后的最后一步。无人值守 Worker 拒绝含 `ask` 的策略。本 Profile 不暴露 `permission.request`
  （原生弹窗由 `tool_call` 扩展自行管理）。

1. 在 `aw.yaml` 中配置 `tool.before`（不改写原命令时省略 `wrap`）：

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

2. 编译 `pi-worker-approvals` 描述符：

```bash
aw config descriptor --config /opt/app/aw.yaml --agent pi \
  --profile pi-worker-approvals > /opt/app/pi-approvals.json
```

3. 在 `runPiWorker` 中传入 `onApprovalRequested`。审批界面展示会话、原生调用 ID、绝对工作目录与
   `request.toolCall.rawInputJson` 原文，返回 `allow_once`、`reject_once` 或 `cancelled`，`signal` 中止时关闭弹窗：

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

处理 [sec-core Bash 审批](../providers/sec-core.md#bash-审批展示)时，`confirmToolCall` 还须在用户选择
`allow_once` 前完整展示 `request.reason` 和 `request.toolCall.requestedPermissions`。

原生权限回调可在展示前否决原命令。其他模型传输、任意层级重复 JSON 键（含 Unicode 转义解码同名）、原文缺失、数值精度丢失、
同名工具覆盖、取消与超时均在执行前阻断调用。

## 原生启动与空闲策略更新

1. 将 `aw.yaml` 置于宿主工作目录（`pi` 目标指向业务工厂与 SDK 包），在 `native-host.mjs` 加入一次性准备代码并以
   `node native-host.mjs` 启动：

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

2. 宿主就绪后，关闭全部活动会话并在配置目录执行 `aw update --agent pi`。已打开会话保留旧策略，新建会话采用新策略
   （含输入与 Skill 检查；`input.submit` 仍要求 `runWorker`）。所有会话关闭后再释放 binding。

## 检查用户输入

1. 复制 [Pi 输入检查示例](../../../../../src/aw/crates/aw-service/examples/aw.pi-submission.yaml)，替换可执行文件与
   `sec-core` socket 路径，单独启动 `sec-core` 并授权 Skill 目录。
2. 导出 `createSession` 与 `runWorker`：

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

3. 运行 `aw run --config /absolute/aw.pi-submission.yaml --agent pi -- 'Your task'`。

输入检查规则：

- `session.prompt(text, options)` 在原生执行前完成 `scan_prompt` 与 `scan_user_input`，原文（含中文、空白与空串）
  原样送入 Pi。策略拒绝或 `on_error: block` 使 Promise 拒绝（捕获后可在同会话继续提交；若提供则调用 `preflightResult(false)`）。
- **支持边界**：仅限 interactive 文本。图像／附件、`input`/`context`/`before_provider_request` 扩展处理器、
  非受检 `/skill:name` 的斜杠展开、`steer`、`followUp`、`sendUserMessage`、`sendCustomMessage`、直接 Agent 提交与
  并发 prompt 均被拒绝（字面量斜杠文本请用 `expandPromptTemplates: false`）。直接回调 `Agent.transformContext` /
  `Agent.convertToLlm` 须保留用户消息顺序与内容，`Agent.onPayload` 不得改写序列化请求。
- **取消与销毁**：等待 `session.abort()`、`session.dispose()` 或 `close()` 完成。AW 先拦截回调和模型请求，再执行原生清理。
  原生 abort 或 dispose 失败，或排空超过 12 秒时，本次调用报错。即使关闭失败，AW 也会退役该会话。
  下一项任务可在同一 worker 上调用 `createSession` 创建新会话。原生工作排空后，若会话结束或 Scope 清理未获确认，
  AW 将诊断信息写入标准错误，保留原生结果。

## 校验 Skill 输入

1. 为 `input.submit/check_skill` 使用 Pi 专属配置（如 `aw.pi-submission.yaml`）——Provider 声明该事件仅支持 Pi，
   用于其他 Adapter 会在准入阶段失败（不同配置请设不同的 `metadata.name` 或独立的 `state_dir`/endpoint）。
2. 开启 `config.skill: true`，在 `input.submit` 中将 `check_skill` 排在 `scan_prompt` 和 `scan_user_input` 之前
   （必需信任检查设 `on_error: block`），并通过 [Skill Ledger](../../../../user-guide/zh/agent-sec-core/skill-ledger.md)
   授权并签署规范 Skill 目录。
3. 通过受管 `session.prompt` 提交 `/skill:name 可选参数`。

在已验证 `0.84.2`–`1.5.2` 配对上，AW 从 `resourceLoader.getSkills()` 选中首个匹配对象，固定其 `SKILL.md`
（上限 1 MiB，通过 V2 Ledger `manifestHash` 与 `fileHashes["SKILL.md"]` 认证），对展开文本执行全部输入检查后以
`expandPromptTemplates: false` 提交，防止原生二次展开。来源变更或无法解析即使在 `on_error: report` 下也拒绝采用。
普通文本与字面量斜杠文本返回 `skill_not_requested`，不访问 Ledger。详见
[Provider 合同](../providers/sec-core.md#加载前校验-skill)。

## 任务观测

启用 `evidence` 后，每个已确认托管会话持有有界观测任务并在关闭时排空。证据查询失败不阻断已准入工具调用。
回调关联保持 `unverified`、覆盖保持 `unknown`，不宣称 AgentSight 历史属于该 SDK 会话。空工具策略不增加合成回调。
