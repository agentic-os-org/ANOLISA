# DeepSeek Harness

[English](../../../en/aw/agents/deepseek-harness.md)

本指南说明如何将 DeepSeek Harness（已验证基线 Linux、DSH `0.2.1-rc.5`、Node `24.15.0`）通过受管启动
（`aw run`）、原生 ACP 进程或应用自管 Cordis Bridge 接入 AW。DSH 保留原有模型、凭据、工具权限与 profile 配置。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管 headless 启动 | `aw run --agent dsh` | `input.submit`、`tool.before`、`tool.after`（`replace_result`、`withhold_result`）、`security.violation`、`compact.before` |
| 原生 ACP CLI | `node --import @anolisa/aw-sdk-deepseek-harness/preload dsh --profile acp --patch "$PATCH"` + `aw connect --sdk-pid` | 在 ACP `initialize` 后延迟挂接；`tool.after` 压缩（Tokenless）、`session.start`、`input.submit`、`tool.before` |
| 应用自管 Cordis Bridge | `createDeepSeekBridge`（`deepseek-cordis-hooks` 或 `deepseek-cordis-approvals`） | 协作式 PID 挂接、`runTask` 范围绑定、可选单次 Bash 审批 |
| ACP 会话关闭观察 | `openDeepSeekAcpSession`（`@anolisa/aw-sdk-deepseek-harness/acp`） | 通过 `LanguageSource` 观察带 `sessionEpoch` 的 `session.end` |

### 上下文压缩（`compact.before`）

受管 DSH `0.2.1-rc.5` 在生成摘要前写入 `compaction/start` 时触发 `compact.before`（单独的 `compaction/prune`
不触发）。空闲压缩报 `manual`，轮次内压缩报 `automatic` 并附带轮次 ID。观察使用有界生命周期队列，摘要可能在
Provider 完成前开始，且事件仅携带元数据。协作式 ACP 桥接未安装此监听器。

## 准备与配置

1. 按[接入教程](../integration.md)构建 AW，在 `DSH_HOME` 安装并初始化 DSH，准备实现
   [`aw-provider/v1alpha2`](../providers/protocol.md) 的 Provider。
2. 从 `src/aw` 复制 [完整 `sec-core` 示例](../../../../../src/aw/crates/aw-service/examples/aw.deepseek.yaml)：

```bash
cp crates/aw-service/examples/aw.deepseek.yaml ./aw.yaml
```

3. 替换 Provider、CLI 与 socket 路径（按 [sec-core 指南](../providers/sec-core.md)启动后端），并将
   `spec.agents.dsh.argv` 设为实际 DSH 可执行文件与 profile（`headless` 将 `aw run --` 后的文本作为任务提示词）。
4. 如改用自定义 Provider，按其 `describe` 返回的操作名替换 `spec` 下的 `providers` 与 `events`：

```yaml
providers:
  policy:
    protocol: aw-provider/v1alpha2
    transport:
      type: stdio
      location: agent
      argv: [/absolute/path/to/provider]
    timeout_ms: 4500
    max_output_bytes: 4096
    config: {}
events:
  input.submit:
    enabled: true
    required: true
    steps:
      - id: check-input
        provider: policy
        operation: check_input
        effects: [observe, block]
        on_error: block
  tool.before:
    enabled: true
    required: true
    steps:
      - id: check-tool
        provider: policy
        operation: check_tool
        effects: [observe, block]
        on_error: block
  tool.after:
    enabled: true
    required: true
    steps:
      - id: transform-result
        provider: policy
        operation: transform_result
        effects: [observe, replace_result]
        on_error: report
  security.violation:
    enabled: true
    required: true
    steps:
      - id: check-final
        provider: policy
        operation: check_final
        effects: [observe, block]
        on_error: block
```

### 事件边界与 rc.5 限制

| AW 事件 | DSH 接点 | Provider 决定的效果 |
| --- | --- | --- |
| `input.submit` | `agent/pre-step` | 检查本次提交的用户文本；`block` 拒绝提交 |
| `tool.before` | `tools/pre-execute` | 检查工具名与参数；`block` 阻止执行 |
| `tool.after` | 执行后回调或经验证的 rc.5 结果发布点 | 观察结果、替换符合条件的文本，或在严格检查失败时扣留 |
| `security.violation` | 最终处理后、顶层 Session 提交前 | 检查最终结果；`block` 暂扣交付 |

- **`tool.before`（仅 `observe`/`block`）**：DSH `0.2.1-rc.5` 在进入 `tools/pre-execute` 前冻结实参快照，
  前置决策仅支持允许、拒绝、取消和询问，无法向执行器传递改写参数，因此不支持 `replace_input`。
  （[调用调度](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/core/agent-loop/src/tool-calls.ts#L164-L170) · [原生决策类型](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/core/tools/src/index.ts#L599-L612) · [审批关联](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/interaction/user-approval/src/index.ts#L117-L124)）
- **原生 `tools.guard`**：DSH 插件自动注册 `tools.guard`，在执行前同步复核 `tool.before` 决定以防止被其他插件绕过
  （不会重复调用 Provider）。`aw.yaml` 中的 `events.tool.before.guard` 暂不被运行时准入支持，保持留空。
- **结果替换与最终阻断**：`tool.after` 仅替换成功根调用的单文本结果。受管 `rc.5` 在 `finalizeContent` 后检查原生
  Bash 替换与严格扣留路由；后处理或最终渲染失败时，发布 Hook 即使在 `report` 模式下也会暂扣未检结果（原生取消与
  已核实的前置拒绝仍可交付）。其他工具的替换在 `tools/post-execute` 执行；若最终渲染会追加内容，请配置
  `security.violation`（`on_error: block`）。

## 运行与核对

1. 在 `src/aw` 校验、运行并查看状态：

```bash
target/debug/aw config validate --config ./aw.yaml
target/debug/aw run --config ./aw.yaml --agent dsh -- "Review this repository"
target/debug/aw service status --config ./aw.yaml
```

2. 分别验证四种路径：放行、工具前阻断（零执行）、工具后替换与顶层最终结果阻断（模型与 CLI 仅收到暂扣错误）。
3. 完成后停止按需 Service：`target/debug/aw service stop --config ./aw.yaml`。

## 连接原生 ACP 进程

前提条件：在启动 DSH `0.2.1-rc.5` 的 Node 项目中安装匹配的 `@anolisa/aw-sdk` 与 `@anolisa/aw-sdk-deepseek-harness`。
结果压缩可参考 [Tokenless 工具后配置](../../../../../src/aw/crates/aw-service/examples/aw.deepseek-tokenless-post.yaml)。
将 `AW_CONFIG` 与 `AW_DESCRIPTOR` 放在 DSH 用户自有目录且设为 `0600`，策略变更后重新生成描述文件。

1. 校验配置并编译 `deepseek-cordis-hooks` 描述符：

```bash
umask 077
aw config validate --config "$AW_CONFIG"
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-hooks > "$AW_DESCRIPTOR"
```

2. 将以下 JSON 保存为 Cordis patch，把两个路径替换为字面绝对路径（不会展开 `$AW_CONFIG`），并将 `PATCH` 指向该文件：

```json
[
  {"insert": [{
    "id": "aw-deepseek",
    "name": "@anolisa/aw-sdk-deepseek-harness",
    "config": {
      "configFile": "/srv/dsh/aw/aw.yaml",
      "descriptorFile": "/srv/dsh/aw/descriptor.json"
    }
  }]},
  {"id": "agent-loop", "inject": ["awDeepseek"]},
  {"id": "acp", "inject": ["acpAppStartup", "agentLoop"]}
]
```

3. 配置 ACP 客户端以预加载结果门禁的方式启动 DSH（允许在 AW 挂接前 `initialize` 后立即 `session/new`）：

```bash
node --import @anolisa/aw-sdk-deepseek-harness/preload \
  ./node_modules/.bin/dsh --profile acp --patch "$PATCH"
```

4. ACP `initialize` 成功后，以同一用户按 DSH 子进程 PID 挂接：

```bash
aw connect --config "$AW_CONFIG" --sdk-pid "$DSH_PID" --timeout-ms 5000
```

5. 确认 `result.state` 为 `completed` 后发送 `session/prompt`。（未加载 patch 的进程会返回
   `sdk_control_application_not_found`。）

ACP 运行注意：

- 每轮在 `agent/pre-step` 创建 Task 并在 `turn/end` 后释放（提前到达的首个提示默认最多等 5 秒）；配置
  `session.start` 时在首次准入轮次经 `bridge/runTask` 触发。
- **工作目录说明**：AW 在轮次准入时读取 DSH 会话目录；Bash `workdir` 或 `working_directory` 工具可能在轮次中改变目录，
  而 AW 仅在下一轮重新读取。路径策略请使用绝对路径。
- Tokenless 后置示例中，符合条件的原生 Bash 执行一次，后续模型请求直接收到压缩结果。

## 应用自主管理的 Cordis Bridge

前提条件：使用同一候选版本构建 AW、`sec-core` Provider、`@anolisa/aw-sdk` 与 `@anolisa/aw-sdk-deepseek-harness`。
打包 Bridge 时保持 `rc.5` 发布包的 tools 模块外置，并在导入任何 DSH 模块前预加载。

1. 编译描述符并带预加载启动 Bridge：

```bash
umask 077
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-hooks > "$AW_DESCRIPTOR"
node --import @anolisa/aw-sdk-deepseek-harness/preload bridge.mjs
```

2. 在 Profile 启动回调中安装插件并将 `awDeepseek` 注入 `agent-loop`（异步启动监听，可先报告应用就绪）：

```js
import { createDeepSeekBridge } from "@anolisa/aw-sdk-deepseek-harness";

const aw = await createDeepSeekBridge({
  configFile: process.env.AW_CONFIG,
  descriptorFile: process.env.AW_DESCRIPTOR,
});
const context = await bootProfile(ctx => ctx.plugin(aw.plugin));
```

3. 按 Node Bridge PID 挂接并确认返回 `completed`：

```bash
aw connect --config "$AW_CONFIG" --sdk-pid "$BRIDGE_PID" --timeout-ms 5000
```

4. 用 `aw.runTask(sessionId, work, { cwd, signal })` 包装完整异步轮次（含 `followup()`、`whenIdle()` 与子任务排空）。

Bridge 行为规则：

- **任务隔离与超时**：每个会话同时准入一次运行（`attachTimeoutMs` 默认 5000 ms）；并发会话各自持有策略快照；
  无活动 Task 的会话会被拒绝；独立 ID 的子会话需单独绑定。Cordis 卸载时关闭监听。`session.start` 在首次准入
  Task 的 `work` 前执行（记录 `bridge/runTask`；受管启动记录 `agent/created`）。
- **失联安全**：挂接超时后，无 `input.submit` 的轮次可继续纯文本对话，工具与受检提交本地拒绝。失联后已准入轮次
  沿用原选择器，无关工具继续执行，受保护工具在执行前拒绝，已开始执行的未检结果转为工具错误且不重试；下一轮自动恢复。
- **执行顺序与 Bash 脱敏**：应用 `tools/post-execute` 脱敏与 DSH `finalizeContent` 先于 AW 检查运行（AW 位于
  `tools/result`、会话历史与模型交付之前）。成功前台根 `bash` 结果中 `content[0].text` 与 `value.stdout.text`
  相同时，`sec-core` 扫描完整结果（含 stderr、元数据与附加上下文）并同步替换两处。配置 `on_error: withhold_result`
  时，扫描失败、敏感字段不一致或严格校验未完成均返回不含原内容的固定错误。命中替换失败即使在 `report` 下也返回固定错误；
  纯观察步骤失败保留原生交付。

## Bash 单次审批

`deepseek-cordis-approvals` 覆盖 DSH `0.2.1-rc.5` 顶层 `bash`（需配合原生 `approval`、`workingDirectory`
与预加载 `tools`）。无人值守受管 headless 与普通 Cordis 描述符在准入时拒绝审批策略。

1. 在 `$AW_CONFIG` 中将 `permission.request`（及任何 `tool.before` `ask` 步骤）限定为仅匹配
   `native:deepseek-harness:bash`，并校验配置：

```yaml
permission.request:
  enabled: true
  required: true
  match: {tools: ["native:deepseek-harness:bash"]}
  approval_timeout_ms: 30000
  steps: []
```

```bash
aw config validate --config "$AW_CONFIG"
```

2. 确认 `$AW_CONFIG` 不再改动后，编译只读 `0400` 审批描述符，确保其 SHA-256 与配置文件原始字节一致：

```bash
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config "$AW_CONFIG" --agent dsh \
    --profile deepseek-cordis-approvals > "$staged"
  install -m 0400 "$staged" "$AW_DESCRIPTOR"
)
```

3. 使用这套匹配的配置和描述符启动 Bridge，并向 `createDeepSeekBridge` 传入 `onApprovalRequested`。
   审批界面展示工具、有效 `cwd`、原因、请求权限与完整 `toolCall.rawInputJson`，返回 `allow_once`、
   `reject_once` 或 `cancelled`，收到取消信号时撤下弹窗（原生策略仍可否决）。
   - **直接 Cordis 宿主**：安装 `bridge.plugin`，停用单次 `headless-runner`，用 `runTask` 包装轮次。
   - **ACP 宿主**：在**同一进程**中创建专用、未连接的 `@agentclientprotocol/sdk` `1.4.0` `ClientApp`，传入
     `acpClient`，先安装插件并连接客户端，再挂接 AW：

```js
const acpClient = client({ name: "business-host" });
const bridge = await createDeepSeekBridge({
  configFile, descriptorFile, acpClient, onApprovalRequested: present,
});
await ctx.plugin(bridge.plugin);
const connection = acpClient.connect(clientStream);
// AW 已挂接，ACP 已创建会话。
await bridge.runTask(sessionId, () => connection.agent.request(
  methods.agent.session.prompt, { sessionId, prompt }, { cancellationSignal: signal },
), { cwd, signal });
```

审批核验：伴随插件从 `tool/call` 读取原始 JSON，逐值核对冻结实参，并在 Bash 启动前再次核对工作目录。
重复键（含 Unicode 转义解码同名）、被 JS 舍入的整数（如 `9007199254740993`）、缺失证据与未核实目录均在展示或执行前阻断
（`1000.5`、空白与 Unicode 键原样保留）。

## 适用范围

启用 `security.violation` 时，Adapter 核验 DSH `0.2.1-rc.5` Agent loop 构建并在不匹配时停止。普通入口不按版本设限；
Web、SDK、ACP 与自定义 profile 需通过[原生验收](../validation.md)确认。终检覆盖 headless 顶层模型、Session 与 CLI 交付
（嵌套／PTC 与直接 `ToolRuntime.execute` 不经过该提交点；同进程 `tools/result` 观察者先于终检运行）。DSH `skill`
工具仅暴露名称，因此 `check_skill` 在准入时被拒绝。

## 观察由应用管理的 ACP 会话关闭

在 DSH `0.2.1-rc.5` 与 ACP SDK `1.4.0` 上，为 `sdk` 目标配置 `session.end`（`observe`、`on_error: report`），
使用共同支持 `sessionEpoch` 的 AW、`@anolisa/aw-sdk` 与 `@anolisa/aw-sdk-deepseek-harness` 构建
（早期 `0.2.2` 核心 SDK 会静默忽略 `sessionEpoch`）。

```js
import { openDeepSeekAcpSession } from "@anolisa/aw-sdk-deepseek-harness/acp";

await source.withSession({ sessionId: "acp-owner" }, async observer => {
  const params = { cwd: process.cwd(), mcpServers: [] };
  const active = await openDeepSeekAcpSession(connection.agent, observer, params);
  await active.close();

  const resumed = await openDeepSeekAcpSession(connection.agent, observer, { ...params, sessionId: active.sessionId });
  await resumed.close();
});
```

由同一 ACP 连接负责该会话，并通过每次打开／恢复返回的句柄关闭对应活跃会话。恢复活跃 ID 会报错；关闭后的并发恢复仅一个成功、
另一个收到 ACP 错误；成功恢复沿用原生 ID 并分配新 AW epoch。关闭失败向上传播 ACP 错误且不发观察事件；
关闭成功后若观察失败，帮助函数会报告诊断。
