# DeepSeek Harness

[English](../../../en/aw/agents/deepseek-harness.md)

DeepSeek Harness 由 `aw run` 启动或通过 Cordis 插件接入原生 ACP 进程时，都使用同一份 AW 配置。Adapter 把 DSH 的输入和
工具回调转换为 AW 事件；Provider 根据事件内容返回观察、阻断或结果替换决定。
模型、凭据、工具权限及 profile 仍由 DSH 配置。当前在 Linux、DSH 0.2.1-rc.5 和
Node 24.15.0 上验证了 headless 和 ACP 中原生工具的实际调用。

受管 DSH 0.2.1-rc.5 在生成摘要前写入 `compaction/start`，AW 据此触发 `compact.before`，保留原生事务标识和可用的轮次标识。单独的 `compaction/prune` 不触发观察。空闲会话压缩记为手动，轮次内压缩记为自动。观察任务沿用有界生命周期队列，摘要可能在 Provider 完成前开始生成。原生标记没有待压缩的消息，因此该事件仅传递元数据。协作式 ACP 桥接尚未安装该会话监听器。

## 准备与配置

先按[接入教程](../integration.md)构建 AW，安装并初始化 DSH，在 `DSH_HOME` 中配置模型
和凭据。准备一个实现 [`aw-provider/v1alpha2`](../providers/protocol.md) 的 Provider。
仓库的[完整示例](../../../../../src/aw/crates/aw-service/examples/aw.deepseek.yaml)使用
sec-core；沿用示例时须替换 Provider、CLI 和 socket 路径，并按
[sec-core 接入说明](../providers/sec-core.md)启动后端。也可以使用自己的 Provider。

从仓库的 `src/aw` 目录复制示例：

```bash
cp crates/aw-service/examples/aw.deepseek.yaml ./aw.yaml
```

把 `spec.agents.dsh.argv` 中的可执行文件改为实际 DSH 路径，并选择业务使用的 profile。示例选用 `headless`；`aw run` 后面的任务文本会作为该 profile 的应用参数传入。

使用其他 Provider 时，在同一份 `aw.yaml` 的 `spec` 下替换 `providers` 和 `events`。
下面的操作名只是配置位置示例，须改成该 Provider 在 `describe` 中声明的名称；
`config` 也须填写其实际设置。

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

AW 启动时调用 Provider 的 `describe` 和 `validate_config`，核对操作、事件与效果。运行时每个步骤接收标准化事件并返回候选效果；Adapter 再把决定应用到 DSH：

| AW 事件 | DSH 接点 | Provider 决定的效果 |
| --- | --- | --- |
| `input.submit` | `agent/pre-step` | 检查本次提交的用户文本；`block` 拒绝该次提交 |
| `tool.before` | `tools/pre-execute` | 检查工具名和参数；`block` 阻止执行 |
| `tool.after` | 执行后回调或经验证的 rc.5 结果发布点 | 观察结果、替换可采用的文本，或在严格检查失败时扣留结果 |
| `security.violation` | 最终处理后、顶层 Session 提交前 | 检查最终结果；`block` 暂扣交付 |

DSH 0.2.1-rc.5 的 `tool.before` 支持 `observe` 和 `block`。模型产生的参数片段已通过事件流对外发布，助手消息和工具调用也已写入会话，此后才进入 `tools/pre-execute`。工具运行时冻结实参快照，原生审批通过调用 ID 关联已展示的参数。合法调用获批并通过其余原生检查后，执行器用该快照执行一次，拒绝时执行零次。模型流包装只能处理模型输出，Cordis 应用和嵌套工具都可以直接调用执行器。

审批可以展示原始参数。`replace_input` 缺少的是执行侧的接口。rc.5 的前置决策接受允许、拒绝、取消和询问，执行包装器只允许更换取消信号。同一次调用若要采用新参数，需要 DSH 接收替换值并把它传给原生执行器。[调用调度](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/core/agent-loop/src/tool-calls.ts#L164-L170) · [原生决策类型](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/core/tools/src/index.ts#L599-L612) · [审批关联](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/interaction/user-approval/src/index.ts#L117-L124)

需要最终结果阻断时，Provider 应检查 `security.violation` 收到的完整结果并在违规时
返回 `block`；`on_error: block` 使检查故障也暂扣结果。`tool.after` 的替换只适用于
成功的根调用单文本结果。rc.5 受管模式在 `finalizeContent` 后检查原生 bash 替换和
严格扣留策略。受保护调用收到原生 value 或 block 决定时，也要等结果成形后再检查。
后处理或最终渲染失败时，rc.5 的发布 Hook 会暂扣未经检查的受保护结果，`report` 模式也遵守这一规则。
原生取消和可核实的执行前拒绝仍可交付。更早的受管版本缺少这一发布入口。

其他工具的普通受管替换在 `tools/post-execute` 中执行。若原生渲染还会追加内容，
请配置 `security.violation` 检查最终结果。

DSH 插件还注册原生 `tools.guard`：它在执行前同步复核 `tool.before` 已得到的决定，
阻止其他插件绕过前置回调后放行工具，不会再次调用 Provider。AW 的
`events.tool.before.guard` 引用字段会被运行时准入拒绝，这里无需设置。

## 运行与核对

在 `src/aw` 目录运行：

```bash
target/debug/aw config validate --config ./aw.yaml
target/debug/aw run --config ./aw.yaml --agent dsh -- "Review this repository"
target/debug/aw service status --config ./aw.yaml
```

`aw config validate` 检查配置；`run` 还会完成 Provider 准入、插件注册及实际 Hook 调用。
验证策略时分别触发允许、工具前阻断、工具后替换和最终结果阻断：被拒绝的工具
不应执行；headless 顶层最终结果被阻断时，模型和 CLI 只接收暂扣错误结果。
需要停止按需启动的 AW 服务时运行 `target/debug/aw service stop --config ./aw.yaml`。

## 连接原生 ACP 进程

使用 DSH 0.2.1-rc.5 时，ACP 客户端可以通过 Cordis 插件将原生 CLI 接入 AW。在启动 DSH 的 Node 项目中安装匹配版本的 `@anolisa/aw-sdk` 和 `@anolisa/aw-sdk-deepseek-harness`。只需要压缩结果时，可复制 [Tokenless 工具后配置](../../../../../src/aw/crates/aw-service/examples/aw.deepseek-tokenless-post.yaml)，填入实际的程序路径和状态目录。将 AW 配置和描述文件放到 DSH 用户拥有的目录中，文件权限设为 0600。`AW_CONFIG` 和 `AW_DESCRIPTOR` 分别取两个文件的绝对路径。修改配置后重新生成描述文件。

```bash
umask 077
aw config validate --config "$AW_CONFIG"
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-hooks > "$AW_DESCRIPTOR"
```

将以下 JSON 保存为 Cordis patch，并将 `PATCH` 设为该文件的绝对路径。把示例中的两个文件路径换成上一步使用的绝对路径。Cordis 从包根读取命名导出 `name`、`inject` 和 `apply(ctx, options)`。插件按原值读取 `options.configFile` 和 `options.descriptorFile`。JSON 中的 `$AW_CONFIG` 不会展开为环境变量。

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

ACP 传输层保留原生 profile 的 `acpAppStartup` 依赖，并等待 `agentLoop` 注册 agent 工厂。这样，即使 AW 尚未连接，客户端也可以在 `initialize` 后立即调用 `session/new`。让客户端在该 Node 项目目录中使用以下命令启动子进程，确保 Node 在 DSH 导入工具模块前完成预加载。

```bash
node --import @anolisa/aw-sdk-deepseek-harness/preload \
  ./node_modules/.bin/dsh --profile acp --patch "$PATCH"
```

ACP 的 `initialize` 成功后，将 `DSH_PID` 设为客户端启动的 DSH 子进程 PID，使用同一用户连接。

```bash
aw connect --config "$AW_CONFIG" --sdk-pid "$DSH_PID" --timeout-ms 5000
```

返回 `result.state: completed` 后，客户端即可向新会话发送 `session/prompt`。每轮由插件在首次模型请求前的 `agent/pre-step` 创建 AW Task，在匹配的 `turn/end` 后释放。提前到达的首个提示会等待准入，默认最多五秒。若配置了 `session.start`，插件在该会话首次准入时通过 `bridge/runTask` 触发一次观察。应用直接提交普通 ACP 提示。未加载插件的 DSH 进程按 PID 连接会返回 `sdk_control_application_not_found`，需要按上述配置重新启动。

**工作目录。** 插件在准入时将 DSH 当前会话目录传给 `runTask`，Provider 整轮使用该目录。Bash 可通过 `workdir` 为单次调用指定其他目录，原生 `working_directory` 工具也可以切换后续调用使用的会话目录。AW 在下一轮开始时重新读取会话目录。

因此，同一相对路径在 Bash 和 Provider 中可能指向不同文件。涉及路径的策略应使用绝对路径。若 Provider 必须按每次工具调用的实际目录解析相对路径，当前 ACP 接入方式无法满足该要求。

示例只在 `tool.after` 调用 Tokenless。对于符合压缩条件的原生 bash 结果，原命令执行一次，下一次模型请求就收到同一工具调用的压缩结果，用户无需重试。

## 应用自主管理的 Cordis Bridge

使用同一候选版本构建 AW、sec-core Provider、核心 npm SDK 与可选包
`@anolisa/aw-sdk-deepseek-harness`。沿用 Bridge 的工作区和业务凭据，将
`AW_CONFIG` 和 `AW_DESCRIPTOR` 设为 Bridge 用户自有目录中的绝对路径。
部署阶段生成 Descriptor，Node 加载 DSH 前先加载预检模块。Bridge 打包时保留
rc.5 发布包中的独立 tools 模块，供启动时校验。

```bash
umask 077
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-hooks > "$AW_DESCRIPTOR"
node --import @anolisa/aw-sdk-deepseek-harness/preload bridge.mjs
```

在现有 Profile 初始化回调中安装插件，并在 agent-loop 条目注入 `awDeepseek`。
插件安装后异步监听 SDK 控制请求，Bridge 可以先报告应用就绪。

```js
import { createDeepSeekBridge } from "@anolisa/aw-sdk-deepseek-harness";

const aw = await createDeepSeekBridge({
  configFile: process.env.AW_CONFIG,
  descriptorFile: process.env.AW_DESCRIPTOR,
});
const context = await bootProfile(ctx => ctx.plugin(aw.plugin));
```

控制器使用 Node Bridge 的 PID 挂接。

```bash
aw connect --config "$AW_CONFIG" --sdk-pid "$BRIDGE_PID" --timeout-ms 5000
```

配置 `session.start` 观察步骤后，Bridge 在每个原生会话 ID 的首个 Task 准入后、执行 `work` 前调用观察步骤。后续 Task 复用该会话。缓存的 Cordis Agent 可能早于 Task 创建，因此 Bridge 记录的接点为 `bridge/runTask`，受管启动记录原生 `agent/created`。

等待挂接超时后，未配置输入检查的轮次仍可继续文本对话。Task 缺少策略时，Bridge 在本地
拒绝工具调用和需要输入检查的提交。已准入的轮次失联后沿用自己的选择器，未命中的工具
继续执行。需要保护的调用会尽量在执行前被拒绝。若执行已开始，Bridge 暂扣未经检查的结果，
向模型返回工具错误，不会重试工具。控制器在后台恢复连接，同一会话的下一轮即可取得新策略。
释放故障不会覆盖原生轮次结果。

用 `aw.runTask(sessionId, work, { cwd, signal })` 包装完整的异步运行。
在 `work` 内提交受保护输入，等待工具和会话结束后再返回。多轮 Bridge 应覆盖
`followup()`、`whenIdle()` 和子任务收尾。SDK 等待 AW 挂接的期限由
`attachTimeoutMs` 指定，默认 5000 ms。每个会话同时接受一个运行，并发会话分别绑定策略快照。
缺少活动 Task 的会话会被拒绝，独立 ID 的子会话需要单独绑定。Cordis 卸载时关闭监听。

协作 Profile 支持文本 `input.submit`、`tool.before` 和 `tool.after`。
应用自身的脱敏插件沿用 `tools/post-execute`。DSH 先采用插件返回的文本或结构化值，
完成工具自身的最终渲染。AW 在 `tools/result`、会话记录和模型交付前检查此时的完整结果。
rc.5 受管启动中匹配的原生 bash 结果替换也采用这个顺序。

前台 `bash` 根调用成功、结果仅含一个文本块，且 `content[0].text` 与
`value.stdout.text` 完全相同时，AW 将两处文本关联。sec-core 扫描包括 stderr、元数据和附加上下文在内的完整结果，
两处同时采用经复核的脱敏文本。为 `tool.after` 配置 `on_error: withhold_result` 后，
扫描故障、含敏感信息的两处文本不一致，或严格检查未完成，均交付固定错误，原值、元数据和附加上下文随原结果一起扣留。
AW 在发送回调前同时检查事件和步骤的工具选择器。没有步骤命中的事件
不会在 Service 创建审计记录。只要有步骤命中，Service 就按原顺序记录整个事件，
包括跳过的步骤。命中的替换步骤失败时，即使配置
`report`，也只返回固定工具错误。模型可以在同一轮继续调用其他工具。已经执行的工具
可能产生外部副作用。纯观察步骤的 `report` 故障保留原生交付。

## Bash 单次审批

`deepseek-cordis-approvals` 已验证 DSH 0.2.1-rc.5 Agent 循环中的顶层 `bash`。
应用安装 Bridge 插件、原生 `approval` 与 `workingDirectory` 服务，并预加载 `tools`。
Service、核心 SDK 和 DeepSeek SDK 使用同一 AW 构建，部署时生成审批专用描述文件。

```bash
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-approvals > "$AW_DESCRIPTOR"
```

在 `spec.events` 下为 Bash 启用原生权限请求。需要由 Provider 独立发起审批时，
在 `tool.before` 步骤上选择同一工具，配置 `ask` 并使用已声明该效果的 operation。

```yaml
permission.request:
  enabled: true
  required: true
  match: {tools: ["native:deepseek-harness:bash"]}
  approval_timeout_ms: 30000
  steps: []
```

给 `createDeepSeekBridge` 传入 `onApprovalRequested`。两类事件都进入这个回调，
由宿主向获授权的用户展示工具、有效工作目录、原因、请求的权限以及完整的
`toolCall.rawInputJson` 原文。回调返回 `allow_once`、`reject_once` 或 `cancelled`；
收到中止信号时撤下界面。AW 同意后，原生策略仍可拒绝执行。

Cordis 宿主沿用上文的插件安装和 `runTask`。已验证的 headless 宿主停用单次运行的
`headless-runner`，由应用驱动会话。ACP 宿主再传入一个专用、尚未连接的
`@agentclientprotocol/sdk` 1.4.0 `ClientApp`。客户端、伴随插件和 DSH ACP 插件
须运行在**同一进程**。先安装插件并连接客户端，再挂接 AW。Bridge 注册
`session/request_permission` 处理函数，将答复映射为该次请求的原生单次选项 ID；
无法关联的请求返回取消。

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

伴随插件从已提交的 `tool/call` 取得参数原文，逐值核对冻结实参，取得原生有效目录，
并在原生询问时带上原因。呈现器收到的原文保留空白、Unicode 键和 `1000.5` 等
`timeoutMs` 小数。DSH 在执行前已将 `9007199254740993` 舍入为 `9007199254740992`，
插件会在提示或执行前拒绝该调用。任何一层 JSON 对象出现重复键时也会阻断，包括 Unicode 转义解码后相同的键。
缺少调用原文或无法核实目录时同样会阻断。预加载模块在 Bash 执行命令或启动作业前再次核对
原生 Shell 解析的目录。描述符编译和运行时准入要求权限事件及每个审批步骤仅选择 Bash。

原版 ACP 权限请求仅含调用 ID，前一条工具更新中携带的结构化输入已解析，无法恢复参数原文。
无人值守的受管 headless 及普通 Cordis 描述文件在准入时拒绝必需审批策略。DSH 审批期间沿用冻结实参和原生执行器。

## 适用范围

启用 `security.violation` 时，Adapter 检查已发布的 DSH 0.2.1-rc.5 Agent loop 构建；
构建不匹配会阻止启动。AW 不按版本或 profile 名称限制普通入口。Web、SDK、ACP 和
自定义 profile 已有插件就绪检查，实际输入、工具调用及最终交付须按
[原生验收](../validation.md)逐一确认。

最终检查覆盖已验证的 headless 顶层模型、Session 和 CLI 交付。嵌套/PTC 结果及
直接调用 `ToolRuntime.execute` 的消费者不经过该提交点；同进程的 `tools/result`
观察插件会在该终检前收到 tool.after 的处理结果。DSH 的 `skill` 工具只向 Hook 提供名称，无法提供
解析后的 Skill 对象，`check_skill` 步骤会在准入时被拒绝。

## 观察应用自持的 ACP 会话关闭

使用 DeepSeek Harness 0.2.1-rc.5 和 ACP SDK 1.4.0 时，持有 ACP 客户端的应用可在原生确认关闭后观察 `session.end`。AW CLI／Service、`@anolisa/aw-sdk` 与 DeepSeek SDK 请使用同一次包含会话活跃期标识（`sessionEpoch`）的构建，或使用统一发布且已包含该能力的版本。早期 0.2.2 核心 SDK 会静默忽略此参数。为 AW 的 `sdk` 目标配置 `observe` 和 `on_error: report`，连接 TypeScript `LanguageSource`，并保持其 `SourceSession` 开启至原生关闭返回。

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

由同一 ACP 连接负责该原生会话。每次打开或恢复后，使用返回的句柄关闭本次活跃会话。锁版服务拒绝恢复仍然活跃的 ID。关闭后，同一连接上的两个恢复请求并发竞争时，一个获得本次活跃会话，另一个收到 ACP 错误。同一句柄的并发及后续关闭共享原生结果。恢复成功会沿用原生会话 ID，并分配新的 AW epoch。关闭失败会向调用方返回 ACP 错误；关闭成功后若观察失败，帮助函数记录诊断。受管 headless、ACP 启动和 Cordis 工具入口各自沿用现有 Hook 集。
