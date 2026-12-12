# Qoder SDK

[English](../../../en/aw/agents/qoder-sdk.md)

应用原生启动并显式选择故障回退时，使用 [TypeScript SDK](../deployment/native-sdk.md)。

受管 SDK 1.0.56 搭配 Worker 1.1.78 时，普通 Query 路径可观察 `compact.before`。
在短策略中为 Provider 的压缩观察能力选择 `best_effort`。每次 `PreCompact` 回调在时限内等待观察步骤，
传递会话、触发方式和独立操作 ID，省略历史正文、路径和自定义指令。观察失败时压缩继续。
公共协作桥、可重载工具模式和最终结果配置均未注册该回调。

## 依赖与工厂

已验证基线为 `@qoder-ai/qoder-agent-sdk@1.0.56` 与 bundled Worker 1.1.78 国际版。使用 Node.js 22+，SDK 安装在应用目录，认证沿用 SDK 设置。具备所需原生接口的其他 SDK/Worker 版本也可接入，AW 记录实际版本，并在启动和使用时检查包身份、声明站点、Hook 分发、调用身份和 Query 收尾。
在完整 AW 配置的 `spec` 中设置目标。

```yaml
agents:
  sdk:
    adapter: qoder-sdk
    argv: [node, /absolute/application/worker.mjs]
```
应用使用受管 daemon 和 Query 工厂，并在 finally 中关闭两者。

```javascript
import { startDaemon, query, accessTokenFromEnv } from "@qoder-ai/qoder-agent-sdk";
import { pathToFileURL } from "node:url";

const prompt = process.argv[2];
if (!prompt) throw new Error("A prompt is required");
const bridge = process.env.AW_QODER_SDK_BRIDGE
  ? await import(pathToFileURL(process.env.AW_QODER_SDK_BRIDGE)) : undefined;
const makeQuery = bridge ? bridge.createQuery : async (request) => query(request);
const makeDaemon = bridge ? bridge.startDaemon : startDaemon;
let daemon, current, stopping = false, cleanup, initialized;
function close() {
  return cleanup ??= (async () => {
    // Creation failures are reported by the main task; still close its daemon.
    await initialized.catch(() => {});
    try { await current?.return(); }
    finally { await daemon?.stop(); }
  })();
}
function stop() {
  stopping = true; // A service also closes its HTTP/queue admission here.
  void close().catch(error => { console.error(error); process.exitCode = 1; });
}
process.on("SIGTERM", stop);
process.on("SIGINT", stop);
initialized = (async () => {
  daemon = await makeDaemon({ auth: accessTokenFromEnv() });
  if (!stopping) current = await makeQuery({ prompt, options: {
    daemon, cwd: process.cwd(), settingSources: [],
  } });
})();
try {
  await initialized;
  if (!stopping) {
    for await (const message of current) {
      if (stopping) break;
      console.log(JSON.stringify(message));
    }
  }
} finally {
  try { await close(); }
  finally {
    process.removeListener("SIGTERM", stop);
    process.removeListener("SIGINT", stop);
  }
}
```
## 启动与验证

```bash
aw config validate --config /absolute/aw.yaml
aw run --config /absolute/aw.yaml --agent sdk -- "Your task"
aw service status --config /absolute/aw.yaml
aw service stop --config /absolute/aw.yaml
```

`startDaemon()` 确认 daemon 就绪；`createQuery()` 在 SDK 握手后确认 Query 就绪。按[原生验收](../validation.md)检查允许、阻断、后置故障和清理。
安全组合使用[SDK 示例](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)，先替换路径并启动 sec-core。

共用的 sec-core Provider 还提供[加载前 Skill 校验](../providers/sec-core.md#加载前校验-skill)。在 `tool.before` 为原生 `Skill` 工具配置 `check_skill`，并在 daemon 授权实际规范化来源目录。
Skill 解析遵循 Query 的 `settingSources`：`user` 和 `project` 启用对应目录，
`local` 不增加 Skill 目录。项目配置可启用 `.agents/skills`。多个已启用目录出现
同名对象时，包括大小写差异及原生无法加载的对象，均产生 `skill_resolution_error`。
可使用唯一名称或缩小 `settingSources`。模型专用 Skill 即使没有出现在刷新响应的
可显示列表中，仍可正常参与检查。
已启用的 user/project 来源中存在本地 Workflow 脚本时返回解析错误，覆盖任意文件名
及目录入口 `workflow.js`、`index.js`。Worker 使用 JavaScript 元数据把 Workflow
转换为 Skill，公共接口无法证明选中了哪个签名根目录。启用必需 Skill 检查前，
移除这些本地 Workflow 资产或排除其来源。
Query 尝试过原生 `Read` 后，Worker 可能保留动态发现的 Skill，刷新不会清除缓存。
启用项目来源时，后续 Skill 检查返回 `skill_resolution_error`，包括 Read 失败、
被拒绝或空闲更新策略的情况。必需检查应新建 Query，或从创建时使用
`settingSources: ["user"]`。

## 由应用自行启动

Node 应用可以自行准备 AW 实例，保留原来的启动命令。首次接入时，在导入桥接模块、
创建 daemon 或 Query 前加入以下代码。AW Service 应已使用同一份 `aw.yaml` 启动，
其中 `sdk` 目标配置本应用的 Node 可执行文件和入口。

```javascript
import { execFileSync } from "node:child_process";

const instance = JSON.parse(execFileSync("aw", [
  "instance", "prepare", "--agent", "sdk",
], { encoding: "utf8", timeout: 30000, maxBuffer: 1048576 }));
Object.assign(process.env, instance.environment);
```

接着使用上文的受管工厂。准备阶段返回待就绪实例，`startDaemon()` 或完成初始化的
`createQuery()` 确认原生接线就绪。准备失败时停止启动。所有受保护的新建、恢复 Query
均须通过返回的桥接模块创建；尚未接入的运行中应用需要重启一次。

在 `aw.yaml` 所在目录启动应用：

```bash
node /absolute/application/worker.mjs
aw service status --config aw.yaml
aw update --agent sdk
```

在另一个终端执行状态和更新命令。修改 `aw.yaml` 后，暂停新建 Query、关闭现有 Query，
再执行更新。多个 worker 使用 `aw update --instance INSTANCE` 明确选择实例。
两种启动方式沿用相同的常驻策略、原生配置和清理规则。所有 Query 关闭、daemon 停止后，
在应用的 `finally` 中释放准备的实例：

```javascript
execFileSync("aw", ["instance", "release", "--binding", instance.binding],
  { encoding: "utf8", timeout: 10000 });
```

## 原生配置

普通常驻 Query 保留原生 user/project/local 配置源、未知字段、插件路径、MCP 配置、
Hook 顺序、权限与会话行为。AW 不修改 SDK 或 Worker 文件。已验证版本为
SDK 1.0.54 / Worker 1.1.74 和 SDK 1.0.56 / Worker 1.1.78，覆盖 CN/global parser
及 Linux arm64 上的 global 认证联调；其他版本需要验证 AW 使用的接口。

AW 检查公开 `PreToolUse` 回调当时可见的参数。原生 Hook 和权限处理随后仍可改写
参数，这些后续参数没有经过最终执行前的再次检查。Post 策略记录沿用 AW 检查时的
输入快照，应用 Hook 收到原生 payload。原生拒绝保留优先级。Hook 命令和 Skill
插值位于模型工具边界之外；此接入不提供操作系统进程隔离。
Query 生命周期内须保持原生 Hook 开启。初始化发现有效配置为 `disableAllHooks: true`、
`hooksConfig.enabled: false` 或 `hooksConfig.headlessFastMode: true`，以及
`headless-fast-hooks` CLI 覆盖时，会在提交 prompt 前报错；不支持在活跃 Query
期间关闭 Hook。

省略 `settingSources` 可沿用原生默认值，也可传入应用原有的配置源列表。
settings、插件、Hook 和权限选项沿用原值。探测、普通 Query、预热 Query 和 daemon
创建均经过 Bridge；配置了 AW 时，准入失败须向调用方返回。应用入口支持 `.js` 与 `.mjs`。

一次性预热使用 `await bridge.startup({options})`：初始化期间不提交 prompt，
`warm.query(prompt)` 再次校验 scope 有效性。每个预热对象只能使用一次，关闭前持有实例和任务
scope；空闲策略更新前先关闭预热对象。按[接流前准备](../deployment/lifecycle.md#接流前准备)
与配置的输入 scanner 并行初始化。未使用的实例通过 `await warm.close()`
清理。AW 启停保持 SDK/Worker 文件不变；移除 AW 接入时，重启应用并恢复原生工厂调用。

原生 SDK 进程内 MCP 保留 schema transform 和默认值：AW 检查解析后的 handler 输入，
在 SDK 完成输出校验和异常转换后检查最终响应。模型回调委托到具有 Query 身份的 MCP
接点，取消时保留 handler finalizer 与 scope，直到清理完成。外部 MCP 回调检查公开
Hook 可见的参数，远端 server 内部执行由 server 负责。下文显式受管 MCP/私有执行
工厂继续沿用参数不得经 schema 改变的合同。

Pilot 沿用原生 Stop 设置，通过 `qoder_sdk.runtime_launchers` 授权 runtime wrapper。
wrapper 须启动所选 SDK 的 Worker，镜像保留其 preload 资产与环境。显式设置
`declarative_plugins: true` 以及使用 `awNativeExecutionFactory` 的 Query 继续沿用
下文的受限模式。Query 派发及原生 MCP 接管仍使用部分 SDK 内部接口，升级时需要回归验证。

## 应用约束

| 项目 | 接入要求 |
| --- | --- |
| 退出 | 普通与 `--reloadable` worker 均处理 TERM/INT，停止接单并等待清理后退出；没有处理器时 Node 立即退出，AW 随后强制回收遗留 SDK 子进程。 |
| 工厂覆盖 | 所有受保护 Query 经过 Bridge；直接使用原生工厂的 Query 无 AW 检查 |
| 原生设置 | 普通常驻 Query 保留原生配置；显式声明式与命令消费者模式保留原有限制。不支持替换 transport；runtime wrapper/import 需要[执行资产授权](../configuration.md#qoder-sdk-执行资产)。 |
| 权限与输入 | 保留原生拒绝，检查公开 Hook 可见的参数；后续原生改写未经过最终执行前再次检查 |
| 环境与认证 | 共享 daemon 的 Query 不覆盖 env/auth；更换凭据用原生 `daemon.auth()`；不同凭据可用独立 daemon |
| 后置检查 | 普通常驻 Query 通过 `updatedToolOutput` 采用单文本槽的 `replace_result`，包括原生 `Read` 文本结果中的 `/file/content`；文件元数据保留，PII 检查也覆盖保留字段。[前台 Bash 非零退出](../deployment/native-sdk.md#按配置接入-qoder)时通过阻断原因替换，仅在正文中保留退出码。检查失败用 `withhold_result` 停止交付。受限 `--reloadable` 模式仍仅支持观察。 |
| AgentSight | 每个确认就绪的 Query 独立保存有界回调观测，随 Scope 关闭。原生 session/tool-call 关联已核验；AgentSight 来源进程身份需单独核验，证据不可用时覆盖保持未知 |
| worktree | 普通模式回调携带父 Query cwd，依赖实际执行目录的策略不支持 worktree；受限模式直接拒绝 |

清理须等待原生 Query、Hook、权限、凭据及 MCP 回调排空。私有租约清理失败或超时会封锁新工作，修复后重启 worker。

## 受管 MCP 与私有执行

使用 `await bridge.createSdkMcpServer(options)`，每个 Query 创建新 server。固定版本提供 Query 身份；要求来源模型工具 ID 的 `parentIdentity: "required"` 会被拒绝。
参数经 schema 默认值或 transform 改变时，AW 在 handler 前拒绝。Post 故障沿用 `withhold_result`，保留原生结构化结果。

私有执行通过 `options.awExecutionFactory` 显式接入，handler 消费 `executionEnvironment()`，结果在 Post 与交付前脱敏。内建 Bash 没有环境注入接点。
API 与清理顺序见[私有执行](../../../../../src/aw/docs/design/zh/adapters/private-execution.md)，MCP 身份见[结构化 MCP](../../../../../src/aw/docs/design/zh/adapters/structured-mcp.md)。

## 原生 Bash 命令消费者

内置 Bash 需要通过应用的凭据消费者执行时，使用 `options.awNativeExecutionFactory`。
先在[执行资产配置](../configuration.md#qoder-sdk-执行资产)中授权 wrapper executable。
普通 Daemon 和直接 Query 均支持此工厂，`--reloadable` 会拒绝。

将下面返回的 options 合入现有 Query 工厂，保留 `daemon`、`cwd` 和 `settingSources: []`。
应用提供原生权限回调 `approveTool`，以及负责获取绑定命令的票据、管理执行进程树的
`acquireConsumer`。

```javascript
export function nativeBashOptions(bridge, approveTool, acquireConsumer) {
  return {
    permissionMode: "default",
    canUseTool: approveTool,
    awNativeExecutionFactory: async (context, control) => {
      const consumer = await acquireConsumer(context, control);
      return {
        version: bridge.NATIVE_COMMAND_WRAPPER_VERSION,
        commandWrapper: {
          executable: consumer.executable,
          ticket: consumer.ticket,
        },
        settle: (control) => consumer.settle(control),
        release: () => consumer.release(),
      };
    },
  };
}
```

每个 wrapper Query 都需显式 `canUseTool` 回调，权限模式使用 `default` 或 `acceptEdits`。
创建与模式切换拒绝 bypass/auto 等其他模式；每次 Bash Hook 还会在获取票据前核对
Worker 上报的模式。PreTool 保持逻辑命令供原生规则检查，回调明确允许后才通过 SDK
权限结果发布 wrapper。应用 Hook 不能改写获准输入。权限回调修改收到的参数或返回
不同的 `updatedInput` 时，
AW 拒绝本次 Bash 调用，并释放未使用的票据。

在 SDK 1.0.56 / Worker 1.1.78 中，`PreToolUse` 和 `canUseTool` 收到的数字均已转为
JavaScript 数值。例如，模型参数流中的数字 `9007199254740993` 到达这两个回调时已变为
`9007199254740992`。仅凭公开回调无法为 AW 单次审批核实数字原文。

工厂收到冻结的 `{invocationId, nativeToolUseId, sessionId, policyRevision, toolName, input}`
与 `{signal}`。租约仅接受示例中的四个字段，`commandWrapper` 仅接受 `executable` 和 `ticket`。
票据为 16–256 个 base64url 字符。已授权 executable 接收两个参数：票据与 base64url
编码的原始命令。将票据绑定到该命令，隔离凭据、保留退出状态并脱敏输出。
原生规则、权限回调、AW 策略和应用 Post 输入使用逻辑命令；后续执行元数据可能显示
wrapper 句柄。票据应为短期 opaque 句柄，并在等待审批期间保持有效。

`settle({signal})` 须确认进程树与消费者 finally 已结束，包括原生工具超时转后台的情况。
正常完成没有固定任务时长上限；取消要求消费者在共享清理期限内停止并 join。
应用须限制获取期限、响应 signal，并在获取失败时清理已创建的资源。
AW 等待消费者确认完成后才结束有限输入、关闭原生传输，
随后排空原生工作与原始回调，最后调用 `release()` 撤销票据。
原生拒绝发生在发布前时，直接回收未使用票据，不调用 `settle`。
settle 或清理失败会保留所有权并封锁 worker；排查原因后重启。
顺序不变量见[执行设计](../../../../../src/aw/docs/design/zh/adapters/private-execution.md#原生-bash-消费者)。

## Bash 单次审批

`createQoderBashBridge` 使用 global SDK 1.0.56 和 Worker 1.1.78 创建直接运行的前台
Bash Query，加载前核对两个 JavaScript 产物的指纹。目标配置使用 `qoder-sdk`，
生成离线描述文件时选择 `qoder-bash-approvals`。AW Service 必须可用，宿主必须提供
`onApprovalRequested(request, signal)`。示例中的配置绝对路径、工作目录、提示词、
消息消费者和原生权限回调由应用提供。

```javascript
import { createQoderBashBridge } from "@anolisa/aw-sdk-qoder";

const bridge = await createQoderBashBridge({
  configFile, target: "app", cwd, onApprovalRequested,
});
try {
  const query = await bridge.query({ prompt, options: {
    auth: { type: "accessToken", accessToken: { envVar: "QODER_PERSONAL_ACCESS_TOKEN" } },
    canUseTool: authorizeNativeBash,
  } });
  for await (const message of query) consume(message);
} finally {
  await bridge.close();
}
```

Worker 通过 `canUseTool` 发起的权限请求进入已启用的 `permission.request`。
Provider 在 `tool.before` 返回 `ask` 时，AW 按该事件的审批期限等待。
两个入口共用宿主回调。界面展示 `request.toolCall.rawInputJson` 原文和实际目录，
返回 `allow_once`、`reject_once` 或 `cancelled`。回调的 signal 取消时撤回提示。
Query 可传入自己的 `abortController`，每个 Query 各自持有一个 AW Task，只接纳首个 Bash 调用。
后续 Shell 操作须新建 Query。命令切换目录后，Worker 可以沿用新目录，而下次
Hook 仍报告原 Query 目录。桥接层在提交提示词前核对 Hook 可用性，在审批等待前后
核对目录身份，并拒绝 `dir_path`、PTY 和显式后台调用。Bash 超时转入后台时，
桥接层调用 `stopTask`，提前退出迭代时也会等待确认，再关闭 Query 并释放 Task。
停止失败时，Query 和桥接层的关闭操作报错，宿主保留 Scope 至应用退出。
重启应用前先确认是否仍有 Bash 任务在运行。

末步 Provider 可以改写命令。AW 保留改写结果，Worker 先按原命令检查权限，
原生允许后才通过权限答复交付启动器。命中原生 deny 规则时结束调用。
应用可传入既有的 `canUseTool` 保留原生否决权。为 Bash 启用 `permission.request`
时，Worker 权限回调也进入该 AW 路由。仅启用 `tool.before` 策略时，启动器交接
需要应用原生权限回调。原生询问既无适用审批路由也无权限回调时，调用被拒绝。
原生规则可通过 `permissionRules: { allow, deny, ask }`、`allowedTools` 和
`disallowedTools` 传入。

`post_permission` 只在这个直接入口声明。Query 仅启用 Bash，使用 default 原生权限模式
和空 settings sources。Daemon、预热 Query、应用 Hook、后台请求和自定义传输各有独立边界。
桥接层核对模型参数原文和 Worker 控制帧，匹配后才展示完整 JSON。数值须与有限 binary64
数值完全相等，支持 `1000.5` 等可精确表示的小数。`9007199254740993` 和
`1234.5678901234567890123` 在 Worker 中发生舍入，这类调用在展示和执行前终止。
命令字符串中的数字文本保持原样。
桥接层调用 SDK 的 `checkNativeApprovalInput(raw, input, true)` 比较模型 JSON
与原生参数，接纳精确表示的大整数，再将实际持有的数值交给 Service 精确核对。
SDK 默认的双参数调用要求整数落在安全范围内。

## 最终工具结果检查

Linux arm64、x64 上的 SDK 1.0.57 / Worker 1.1.81 支持单次前台 Bash Query 的
`security.violation` 检查。启用该事件并设置 `required: true`，结构化 Provider
步骤使用 `on_error: block`。此模式下 `tool.after` 只支持观察，使用 `on_error: report`。
通过 `aw run` 启动，使用受管 daemon，传入字符串 prompt，以及
`settingSources: []`、`persistSession: false`、`tools: ["Bash"]`、`model: "auto"`。
返回的 Query 提供迭代和 `close()`。

AW 在启动前验证 SDK 和内置 Worker 指纹，通过进程内 Node loader 插桩，并在
Worker 插桩与原生 Hook 均就绪后释放首个 prompt。安装包文件保持不变。
应用 Post Hook 完成后，检查点位于序列化的 legacy 请求交给原生编码器之前。
每份 Bash 结果绑定原生 session、call 和参数，调用已有 AW Provider 链。
策略拒绝、超时、身份无效或 Provider 失败时，替换为
`AW withheld the final tool result`；同一调用后续出现不同结果字节也会被阻断。

该模式要求 global 包和原生 legacy 传输。自定义模型或传输、SDK 上下文修改、MCP、
插件、后台工具请求、额外用户或通知轮次、上下文压缩、策略更新暂不支持。
原始上下文变化或结果封装超出验证范围时停止模型请求。其他发行版保留普通 Post
行为；必需最终检查在遇到未验证构建时于应用启动前拒绝准入。

[原生矩阵](../../../../../src/aw/tests/native-matrix.json) 的五项 `final-1.0.57-*`
测试使用授权 Qoder PAT，覆盖安全输出、AW Post 后改写、超时、Provider 报错及原生 Bash 失败。
失败用例检查 PostFailure、最终 `is_error` 及模型文本复述受检 stderr；
断言实际模型回复、策略记录、安装包未变和进程及事件释放。
网络载荷使用原生编码，检查对象为编码器输入的明文，实际模型回复提供交付证据。

## 更新与长期运行

普通模式在全部 Query 完整关闭后[更新策略](../deployment/policy-updates.md)，下一 Query 取得新快照。
受限 `--reloadable` 可在同一 Query 的请求之间更新，要求显式 daemon、`msg_lifecycle_v1` 和原生空闲确认，拒绝严格 Post、私有租约、goal、后台调度和 worktree。
持续消费 Query 输出，停止消费时停止派发并调用 `close()` 或 `return()`。该模式没有固定输出缓冲上限，且保留 1024 条 Hook 关联及每类 64 个活动 claim 的限制。
完整受限入口清单见[更新合同](../../../../../src/aw/docs/design/zh/runtime/policy-reload.md)。
