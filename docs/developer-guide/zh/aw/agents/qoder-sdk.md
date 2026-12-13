# Qoder SDK

[English](../../../en/aw/agents/qoder-sdk.md)

本指南说明如何在 Node.js 22+ 上将 `@qoder-ai/qoder-agent-sdk`（已验证基线 `1.0.56` / Worker `1.1.78`；
最终工具结果检查使用 `1.0.57` / Worker `1.1.81`）接入 AW。如需应用原生启动并显式选择 `native_fallback`，
见 [TypeScript SDK](../deployment/native-sdk.md)。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管常驻 worker | `aw run --agent sdk` + `AW_QODER_SDK_BRIDGE` | `input.submit`、`tool.before`、`tool.after`（`replace_result`、`withhold_result`）、`check_skill`、`compact.before`、受管 MCP、`awExecutionFactory`、`awNativeExecutionFactory` |
| 应用自行启动 | `aw instance prepare --agent sdk` + `aw update` | 保留 `node /absolute/application/worker.mjs`；空闲时更新策略 |
| Bash 单次审批 | `@anolisa/aw-sdk-qoder`（`createQoderBashBridge`、`qoder-bash-approvals`） | 直接前台 Bash Query，支持 `permission.request`、`tool.before` `ask` 与 `post_permission` |
| 最终工具结果检查 | SDK `1.0.57` / Worker `1.1.81` + `aw run` | 原生编码前的必需 `security.violation`（`on_error: block`） |

### 上下文压缩（`compact.before`）

受管 SDK `1.0.56` 搭配 Worker `1.1.78` 在普通 Query 路径支持 `compact.before`（短策略选 `best_effort`）。
每次 `PreCompact` 回调在预算内等待观察步骤，上报会话、触发方式与新操作 ID（省略历史正文、路径与自定义指令）；
观察失败不中断压缩。公共协作桥、可重载纯工具模式与最终结果配置均未注册该回调。

## 依赖与工厂

1. 在应用目录安装 `@qoder-ai/qoder-agent-sdk@1.0.56` 并保留 SDK 认证（具备所需原生接口的其他版本也可接入，
   AW 会校验包身份、Hook 分发、调用身份与收尾）。
2. 在 `aw.yaml` 的 `spec` 下声明 `qoder-sdk` 目标：

```yaml
agents:
  sdk:
    adapter: qoder-sdk
    argv: [node, /absolute/application/worker.mjs]
```

3. 通过 `AW_QODER_SDK_BRIDGE` 调用 `startDaemon` 与 `createQuery`，处理 `SIGTERM`/`SIGINT` 并在 `finally` 关闭两者：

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

1. 校验 `aw.yaml`、启动 worker 并查看状态（`sec-core` 组合可参考
   [aw.sdk-security.yaml](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)，先启动 `sec-core`）：

```bash
aw config validate --config /absolute/aw.yaml
aw run --config /absolute/aw.yaml --agent sdk -- "Your task"
aw service status --config /absolute/aw.yaml
aw service stop --config /absolute/aw.yaml
```

2. 确认 `startDaemon()` 与 `createQuery()` 就绪，再按[原生验收](../validation.md)核验放行、阻断、后置故障与清理。

### Skill 校验规则（`check_skill`）

在 `tool.before` 为原生 `Skill` 配置 `check_skill`（见[加载前校验 Skill](../providers/sec-core.md#加载前校验-skill)）
并在 `sec-core` 中授权规范来源目录：

- `settingSources` 决定扫描目录：`user` 与 `project` 启用对应目录（项目配置可启用 `.agents/skills`），`local` 不添加目录。
  多个已启用目录中存在同名对象（含大小写变体或原生不可加载资产）会返回 `skill_resolution_error`，请保持命名唯一或收窄
  `settingSources`。模型专用 Skill 仍受支持。
- 已启用 user/project 来源中的本地 Workflow 脚本（`workflow.js`、`index.js` 或其他文件名）会触发解析错误
  （Worker 将其转为 Skill 且无法证明签名根目录），启用必需 Skill 检查前请移除或排除来源。
- 启用项目来源的 Query 一旦尝试过原生 `Read`（即便失败、被拒或经过空闲更新），后续 Skill 检查会因 Worker 缓存动态发现而报
  `skill_resolution_error`；请新建 Query 或从创建起使用 `settingSources: ["user"]`。

## 由应用自行启动

1. 在导入桥接模块、创建 daemon 或 Query 前执行一次准备（准备失败须中止启动；每个新建或恢复的受保护 Query 都须通过桥接创建）：

```javascript
import { execFileSync } from "node:child_process";

const instance = JSON.parse(execFileSync("aw", [
  "instance", "prepare", "--agent", "sdk",
], { encoding: "utf8", timeout: 30000, maxBuffer: 1048576 }));
Object.assign(process.env, instance.environment);
```

2. 在 `aw.yaml` 所在目录启动应用；另一终端查看状态，关闭全部活动 Query 后更新（多 worker 用 `--instance INSTANCE`）：

```bash
node /absolute/application/worker.mjs
aw service status --config aw.yaml
aw update --agent sdk
```

3. 所有 Query 关闭且 daemon 停止后，在 `finally` 释放实例：

```javascript
execFileSync("aw", ["instance", "release", "--binding", instance.binding],
  { encoding: "utf8", timeout: 10000 });
```

## 原生配置

- **保留原生设置**：普通常驻 Query 保留 user/project/local 配置源、未知字段、插件、MCP、Hook 顺序、权限与会话，
  不改动 SDK 或 Worker 文件（已验证 SDK `1.0.54`/Worker `1.1.74` 与 SDK `1.0.56`/Worker `1.1.78`）。入口支持 `.js` 与 `.mjs`。
- **保持 Hook 开启**：初始化拒绝 `disableAllHooks: true`、`hooksConfig.enabled: false`、`hooksConfig.headlessFastMode: true`
  与 `headless-fast-hooks`。AW 检查 `PreToolUse` 可见输入；后续原生 Hook 或权限改写不再复检，原生拒绝保持优先级。
- **一次性预热**：调用 `await bridge.startup({ options })`，`warm.query(prompt)` 再次校验 Scope；未使用或空闲更新前务必调用
  `await warm.close()`。详见 [接流前准备](../deployment/lifecycle.md#接流前准备)。
- **进程内与外部 MCP**：原生进程内 SDK MCP 保留 schema 默认值／transform（AW 检查解析后 handler 输入与最终响应）；
  外部 MCP 仅检查公开 Hook 参数。
- **Pilot 启动器**：通过 `qoder_sdk.runtime_launchers` 授权 runtime wrapper 并保留 preload 资产与环境。
  `declarative_plugins: true` 与 `awNativeExecutionFactory` 维持受限模式。

## 应用约束

| 项目 | 接入要求 |
| --- | --- |
| 退出 | 普通与 `--reloadable` worker 均处理 `SIGTERM`/`SIGINT`，停止接单并排空清理后再退出（否则 AW 强制回收遗留 SDK 子进程）。 |
| 工厂覆盖 | 所有受保护 Query 必须经由 Bridge；直接原生工厂绕过 AW。 |
| 原生设置 | 普通常驻 Query 保留原生配置；声明式／命令消费者模式保留限制；runtime wrapper/import 须配置[执行资产授权](../configuration.md#qoder-sdk-执行资产)。 |
| 权限与输入 | 保留原生拒绝；检查公开 Hook 输入，后续原生改写未复检。 |
| 环境与认证 | 共享 daemon 的 Query 不可覆盖 env/auth；用 `daemon.auth()` 或独立 daemon。 |
| 后置检查 | 普通常驻 Query 通过 `updatedToolOutput` 替换单文本槽（含原生 `Read` 的 `/file/content` 并保留元数据）；[前台 Bash 非零退出](../deployment/native-sdk.md#按配置接入-qoder)经阻断原因替换且仅在正文保留退出码；`withhold_result` 故障时停止交付。`--reloadable` 仅观察。 |
| AgentSight | 每个已确认 Query 持有有界回调观测；原生会话／工具关联已核验，AgentSight 来源进程身份需单独核验。 |
| worktree | 普通回调携带父 Query cwd，目录敏感策略不可用 worktree；受限模式直接拒绝。 |

清理会等待 Query、Hook、权限、凭据与 MCP 回调排空。私有租约清理失败或超时会封锁新任务直至重启 worker。

## 受管 MCP 与私有执行

- 每个 Query 通过 `await bridge.createSdkMcpServer(options)` 创建独立 server（拒绝 `parentIdentity: "required"`）。
  AW 在进入 handler 前拒绝经 schema 默认值／transform 改动的获批参数；后置故障按 `withhold_result` 处理并保留结构化结果。
- 通过 `options.awExecutionFactory` 开启私有执行：handler 消费 `executionEnvironment()`，结果在 Post 与交付前脱敏
  （内建 Bash 无环境注入接点）。详见[私有执行](../../../../../src/aw/docs/design/zh/adapters/private-execution.md)与
  [结构化 MCP](../../../../../src/aw/docs/design/zh/adapters/structured-mcp.md)。

## 原生 Bash 命令消费者

当内建 Bash 需经应用自管凭据消费者执行时使用 `options.awNativeExecutionFactory`（`--reloadable` 拒绝）。

1. 先在[执行资产配置](../configuration.md#qoder-sdk-执行资产)中授权 wrapper executable。
2. 将 `nativeBashOptions` 合入 Query 工厂（保留 `daemon`、`cwd`、`settingSources: []`、显式 `canUseTool` 与
   `default`/`acceptEdits` 权限模式，拒绝 `bypass`/`auto`）：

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

消费者合同：

- 票据为 16–256 位短期 opaque base64url 字符串；已授权 executable 接收 `[ticket, base64url(originalCommand)]`，
  须将票据绑定至该命令、隔离凭据、保留退出码并脱敏输出。
- 应用 Hook 与 `canUseTool` 不可改写获准输入（返回不同 `updatedInput` 会拒绝调用并释放票据）。注意 SDK `1.0.56` /
  Worker `1.1.78` 向 `PreToolUse` 和 `canUseTool` 传入解析后的 JS 数值（将 `9007199254740993` 舍入为
  `9007199254740992`），仅凭公开回调无法为单次审批核实数字原文。
- `settle({ signal })` 须确认进程树与消费者 finalizer 结束（含超时转后台），再由 `release()` 撤销票据。
  settle 或清理失败会封锁 worker 直至重启。详见[执行设计](../../../../../src/aw/docs/design/zh/adapters/private-execution.md#原生-bash-消费者)。

## Bash 单次审批

`createQoderBashBridge` 在 global SDK `1.0.56` 与 Worker `1.1.78` 上打开直接前台 Bash Query
（核验两份 JS 指纹；离线描述符用 `--profile qoder-bash-approvals`）。仅此入口声明 `post_permission`
（仅限 Bash、`default` 权限模式与空 `settingSources`）。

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

审批规则：

- `permission.request`（原生 `canUseTool`）与 `tool.before`（`ask`）共用 `onApprovalRequested(request, signal)`。
  展示 `request.toolCall.rawInputJson` 原文与实际目录，返回 `allow_once`、`reject_once` 或 `cancelled`，中止时撤回提示。
- 每个 Query 仅接纳**首个 Bash 调用**（后续命令须新建 Query，避免 `cd` 导致 Worker 目录与 Hook 目录不一致）。
  拒绝 `dir_path`、PTY 与显式后台调用。超时转后台时桥接等待 `stopTask` 确认再关闭；停止失败会保留 Scope 至进程退出，
  重启前须核对残留 Bash 任务。
- 末步 Provider 改写会在原生允许后交付；原生 deny 规则与 `canUseTool` 否决保持有效（仅配 `tool.before` 时须提供原生授权回调）。
- 数值完整性：桥接调用 `checkNativeApprovalInput(raw, input, true)` 校验精确有限 binary64 数值（保留 `1000.5`
  与命令字符串中的数字文本；`9007199254740993` 或 `1234.5678901234567890123` 等舍入值在展示与执行前即终止）。

## 最终工具结果检查

Linux `arm64`/`x64` 上的 SDK `1.0.57` / Worker `1.1.81` 支持单次前台 Bash Query 的 `security.violation` 终检
（`required: true`、`on_error: block`；`tool.after` 仅观察并设 `on_error: report`），需通过 `aw run` 与受管 daemon
启动，传入字符串 prompt、`settingSources: []`、`persistSession: false`、`tools: ["Bash"]` 与 `model: "auto"`。

- AW 核验 SDK/Worker 指纹并安装进程内 loader 插桩（不改动安装包），在原生请求编码前检查序列化 legacy 请求。
  拒绝、超时、身份无效、Provider 报错或重放字节变化均替换为 `AW withheld the final tool result`；原上下文变更或未知封装中止请求。
- 要求 global 包与原生 legacy 传输；不支持自定义模型／传输、上下文改写、MCP、插件、后台工具、额外轮次、压缩与热更新。
  [原生矩阵](../../../../../src/aw/tests/native-matrix.json) 中的五项 `final-1.0.57-*` 用例覆盖线上托管验收。

## 更新与长期运行

- **普通模式**：先关闭全部 Query，再执行 `aw update`（[策略更新](../deployment/policy-updates.md)）。
- **受限 `--reloadable`**：支持在同一 Query 请求间隙更新（要求显式 daemon、`msg_lifecycle_v1` 与原生空闲确认；
  拒绝严格 Post、私有租约、goal、后台调度与 worktree）。持续消费输出（停止时调用 `close()`/`return()`）；
  保留 1,024 条 Hook 关联与每类 64 个活动 claim 上限。详见[更新合同](../../../../../src/aw/docs/design/zh/runtime/policy-reload.md)。
