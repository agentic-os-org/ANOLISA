# 应用自主管理的 Runtime SDK

[English](../../../en/aw/deployment/native-sdk.md)

当应用自主管理启动并需要 AW 策略与生命周期控制时，在 Linux 上使用 `@anolisa/aw-sdk`
（Node.js 22+）或 `anolisa-aw-sdk`（Python 3.11+）。两个核心包均提供连接传输、
`Instance`、`Task`、`Admission`、`TaskScope`、部署 Descriptor 加载、协作式控制以及
通用语言级 Source Runtime（`@anolisa/aw-sdk/sources` 与 `aw_sdk.sources`）。
AW 与 Provider 需单独安装；这些候选语言包不会升级 AW。

> [!IMPORTANT]
> 请使用与语言包相同的候选源码修订构建 AW。不包含 `aw-sdk/v1` 的旧版 AW 会拒绝连接；
> 协作式控制还需要 `aw-sdk-control/v1`。

核心 npm 包还提供两个显式 CLI 网关子路径：`./codex-gateway` 和 `./codex-worker`。
它们基于 Node 标准库与 Python 标准库生命周期脚本驱动已安装的 Codex CLI。
导入 SDK 根路径时不会加载这两个子路径。

## 候选包结构与选型

候选构建产出 2 个通用核心包与 6 个可选框架适配包（3 个 Python wheel 与 5 个 npm tarball）。
请从适用渠道（OS 软件包、发布／CI 归档或
[源码构建指南](../../../../../contribute/zh/aw/building.md)）获取产物，并按
[安装指南](../../../../user-guide/zh/aw/installation.md#获取安装包)校验校验和。
每个适配包都锁定对应的核心包版本，仅安装你所用框架对应的适配包即可。

| 语言 | 包名 | 角色 | 主要导入 | Descriptor Profile |
| --- | --- | --- | --- | --- |
| Python（`>=3.11`） | `anolisa-aw-sdk`（核心包） | 传输、`Instance`/`Task`/`Admission`/`TaskScope`、Descriptor 加载、协作控制、`LanguageSource` | `aw_sdk`、`aw_sdk.sources` | —（`adapter: sdk`） |
| Python（`>=3.11`） | `anolisa-aw-sdk-claude`（可选） | 常驻 Claude Agent SDK Worker | `aw_sdk_claude`（`ResidentClaude`） | `claude-resident-hooks` |
| Python（`>=3.11`） | `anolisa-aw-sdk-qwenpaw`（可选） | QwenPaw 原生插件与工具后延迟插件 | `aw_sdk_qwenpaw`（`QwenPawPlugin`、`AfterOnlyPlugin`） | `qwenpaw-installed-native-hooks` |
| TypeScript / Node（`>=22`） | `@anolisa/aw-sdk`（核心包） | 传输、`Instance`/`Task`/`Admission`/`TaskScope`、Descriptor 加载、协作控制、`LanguageSource` | `@anolisa/aw-sdk`、`@anolisa/aw-sdk/sources` | —（`adapter: sdk`） |
| TypeScript / Node（`>=22`） | `@anolisa/aw-sdk-qoder`（可选） | Qoder Agent SDK 公开 Hook 桥接 | `@anolisa/aw-sdk-qoder`（`createQoderBridge`） | `qoder-public-hooks` |
| TypeScript / Node（`>=22.19`） | `@anolisa/aw-sdk-pi`（可选） | 常驻 Pi 编程 Agent Worker | `@anolisa/aw-sdk-pi`（`runPiWorker`） | `pi-worker-hooks` |
| TypeScript / Node（`>=22.19`） | `@anolisa/aw-sdk-deepseek-harness`（可选） | [Cordis Bridge](../agents/deepseek-harness.md) | `createDeepSeekBridge` | `deepseek-cordis-hooks` |
| TypeScript / Node（`>=24.16.0`） | `@anolisa/aw-sdk-openclaw`（可选） | [OpenClaw Gateway exec 单次审批桥接](../agents/openclaw.md#gateway-exec-单次审批) | `installOpenClawExecApprovals`、`openClawApprovalPluginDirectory` | `openclaw-exec-approvals` |

按场景选择接入路径：

| 场景 | 安装包 | 操作流程 |
| --- | --- | --- |
| 自研 Python 或 Node.js Agent（零 Rust Adapter） | 仅核心包 | 用 `LanguageSource` 插桩输入与工具方法（见[通用应用接入](#通用应用接入)）。 |
| 现有 MCP 客户端，不改业务调用点 | 仅核心包 | 启用内置 Profile，通过 `aw run`、`aw instance exec` 或 `aw instance setup` 启动（见[内置插桩 Profile](#内置插桩-profile)）。 |
| 常驻框架应用 | 核心包 + 对应适配包 | 用 `aw config descriptor` 编译 Descriptor，原生启动后运行 `aw connect --sdk-pid`（见[部署 Descriptor](#部署-descriptor)）。 |

如果策略使用 `aw/v1alpha2`，请在 `aw config descriptor` 中加上
`--write-config /absolute/aw-effective.json`。准入成功后，AW 会把精确展开后的 JSON
写入该私有新文件。将它传给 SDK 的 `configFile` 或 `config_file`，因为其字节与
`configuration_sha256` 完全一致，并包含注册所需的 Provider 私有配置。请保持该文件私有，
每次重新生成 Descriptor 时同步重新生成。Descriptor 本身始终不包含 Provider 参数。

```bash
aw config descriptor --config /absolute/aw.yaml --agent pi \
  --profile pi-worker-hooks --write-config /absolute/aw-effective.json \
  > /absolute/aw-pi.descriptor.json
```

## 按配置接入 Qoder

调用 `createQoderBridge` 前先确认以下前提：

- 安装 `@anolisa/aw-sdk` 与 `@anolisa/aw-sdk-qoder`。
- 在 `aw.yaml` 中把 `spec.daemon.endpoint` 或 `spec.daemon.state_dir` 设为明确的私有绝对路径；
  两项同时为 `auto` 时桥接会拒绝初始化。
- 如果 `aw.yaml` 包含多个 `qoder-sdk` 目标，显式传入 `target`；仅有一个目标时自动选中。
- 桥接默认使用 `native_fallback`。如果所选目标有必需事件，请传入
  `availability: "required"`。配置冲突会导致初始化失败。

1. 导入 `createQoderBridge`（从 `@anolisa/aw-sdk-qoder` 直接导入，或经由兼容转发路径
   `@anolisa/aw-sdk/qoder` 导入）并包装原生 `query`：

```javascript
import { createQoderBridge } from "@anolisa/aw-sdk-qoder";
import { query } from "@qoder-ai/qoder-agent-sdk";

const aw = await createQoderBridge({
  configFile: "/absolute/aw.yaml",
  query,
});
const session = aw.query({ prompt, options: nativeOptions });
for await (const message of session) deliver(message);
// At application shutdown:
await aw.close();
```

2. 若想跳过离线 CLI YAML 解析（`aw config show`），传入部署阶段编译好的
   `descriptorFile`。两种加载路径都不会启动 AW 或 `sec-core`。
3. 应用原生就绪且后台准备好 `sec-core` 后，以应用所属 Linux 用户执行挂接：

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

4. 确认 `aw connect` 返回 `completed`。配置 `daemon.startup: on_demand` 时，该命令会为该
   Node PID 按需启动或复用 AW。

### Qoder 桥接运行规则

- **启动事件**：仅在 `session.start` 或 `input.submit` 启用时，桥接才会安装对应的
  `SessionStart` 和 `UserPromptSubmit`。两项都关闭时，模型推理可与挂接并行，首次
  `PreToolUse` 固定 Task 策略。`required` 准入最多等待 `attachTimeoutMs`（默认 5000 ms）；
  可选模式在路由未知时可立即拒绝工具。仅配置工具后策略时，仍会使用内部工具前观察做调用关联。
- **Descriptor 提示**：启用 `session.start` 时，新版 `qoder-public-hooks` Descriptor
  包含 `observe_session_start`；缺少该字段的旧 Descriptor 按关闭处理。开启 `session.start`
  后请重新生成 Descriptor 并重启桥接。
- **失联与策略范围**：首次回调无法取得策略快照时，AW 在本地拒绝该工具或需检查的输入；
  没有输入检查的纯文本回复可继续。已准入的 Query 失联后保留自身选择器，拒绝需阻断或替换的工具，
  放行无关调用。重连后新 Query 仅在新路由未超出已安装事件、保障级别和工具选择器时生效；
  若超出订阅范围（例如给仅工具前部署新增工具后压缩），AW 报告
  `qoder_bridge_reinstall_required`，需关闭桥接、更新配置与 Descriptor 后重建。AW 从不重放工具。
- **效果与故障处理**：`qoder-public-hooks` 支持输入和工具前的 `observe`/`block`，以及工具后的
  `observe` 与 `replace_result`。替换步骤使用 `on_error: report` 且在末尾执行；观察步骤看到原始回调结果，串联的替换步骤依次接收最新通过检查的输出。
  Adapter 通过 `PostToolUse` 的 `hookSpecificOutput.updatedToolOutput` 替换受支持文本槽并保留其他字段。
  对于受保护的成功结果，若 Service 确认并审计了可恢复的 Provider 故障，AW 用固定错误提示替换整份结果
  （含元数据）；工具已经执行，当前 Query 仍可调用其他工具。仅观察且为 `report` 的步骤失败不影响后续检查。
  工具执行后失联时，桥接同样整份替换未检查的受保护成功结果。AW 清理错误不会掩盖原生完成、取消或迭代异常。
- **Bash 失败结果**：SDK 1.0.56 / Worker 1.1.78 通过 `PostToolUseFailure` 回传前台 Bash
  合并诊断。AW 可替换首行为 `Exit code N`（1–255）且含首行在内不超过 **10,000 个 UTF-16 代码单元**
  的诊断：返回 `decision: "block"` 并将审核后文本写入 `reason`，Worker 加 `Error:` 前缀后交付，
  保留 `is_error: true` 与正文退出码，并将结构化退出元数据改为 `isHardFailure: true`。
  无需替换的失败保留原元数据，应用回调仍收到原错误。超长诊断被 Worker 截断后，AW 记录
  `incomplete_input` 并跳过替换 Provider 调用。受保护结果配置 `on_error: report` 时，如果 Service
  记录了诊断截断或可恢复的 Provider 故障，AW 仅用退出码首行和固定提示作为阻断原因。
  当前 Query 可继续运行，AW 不设置 `integration.failure`。
  配置 `tool_output_mask: best_effort` 时，检查失败可能放行敏感原文。
  常驻 Query 配置 `on_error: withhold_result` 时会在交付前关闭。公开桥接上受保护检查不可用时返回阻断决定。
  Worker 会在回调后重新抛出工具直接抛出的异常，请在源头脱敏。中断、PTY 和后台输出（含超时转后台命令）不在覆盖范围内。
- **辅助观察上限**：当工具某阶段无配置检查且辅助观察触及大小或次数上限时，AW 核实调用身份、
  记录审计缺口并放行工具。未命中任何选择器的超限回调在 Service 核实关联身份、受管调用参数且确认无已有事件占用后也可放行。
  命中的检查和传输帧大小限制始终生效。
- **Query 生命周期与环境**：`aw.query` 返回保留原生方法的代理。迭代结束、提前退出或调用
  `close()` 会同时关闭原生 Query 和 Scope；`aw.close()` 关闭所有剩余 Query。每个 Query 使用自身
  `cwd` 和复制环境；AW 默认从 Hook 环境排除 `QODER_PERSONAL_ACCESS_TOKEN`，其他敏感变量可通过桥接的
  `environment` 选项排除。每个 Query 只接入一种 AW 方式。本桥接仅使用公开 Hook，无模块补丁或 preload。

## Pi Worker 接入

前提条件：

- 在 Node.js 22.19 及以上安装 `@anolisa/aw-sdk` 与 `@anolisa/aw-sdk-pi`
  （兼容子路径 `@anolisa/aw-sdk/pi` 会在已安装该包时自动转发）。
- 在 `aw.yaml` 中配置 Pi 目标，并显式指定 daemon endpoint 或状态目录。
- 业务模块导出 `createSession({ sdk, cwd, args, ...options })` 和
  `runWorker({ args, createSession, closeSession, withSession })`，在工厂中保留模型、设置、工具和原生回调，
  通过 `createSession` 和 `session.prompt()` 执行受保护操作。

1. 部署时编译 `pi-worker-hooks` Descriptor（仅在希望使用离线 `aw config show` 解析时省略 `descriptorFile`）：

```bash
aw config descriptor --config /absolute/aw.yaml --agent pi \
  --profile pi-worker-hooks > /absolute/aw-pi.descriptor.json
```

2. 通过 `runPiWorker` 启动 Worker。进程在进入业务 Worker 前发布 SDK 监听。若希望重启后的常驻
   Worker 自动重连而无需外部追踪 PID，将 `automatic` 设为 `true`（默认 `false`）：

```javascript
import { runPiWorker } from "@anolisa/aw-sdk-pi";

await runPiWorker({
  application: "/absolute/pi-worker.mjs",
  configFile: "/absolute/aw.yaml",
  descriptorFile: "/absolute/aw-pi.descriptor.json",
  args: process.argv.slice(2),
  automatic: false, // 设为 true 时常驻 worker 重建后自动向 Service 重连
});
```

3. 以应用所属 Linux 用户执行挂接：

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

4. 确认 `aw connect` 返回 `completed`。

### Pi Worker 运行规则

- **必需可用性**：创建会话始终要求 AW Ready，`attachTimeoutMs` 默认 5000 ms。每个会话使用一个
  已确认的 Scope，由 SDK Task 承载注册、确认、续租与释放。会话结束时务必关闭以排空工作并释放策略快照。
- **版本覆盖**：版本支持沿用 `aw run` 共用的 Pi Adapter 能力声明。已安装的 Coding Agent 与
  Agent Core 版本均被接受；仅当两者为相同正式版本、位于已验收的 0.84.2–1.5.2 区间且暴露原生事件派发接点时，
  Worker 才声明 `withhold_result`。区间外版本仍可使用工具 Hook。如果策略要求严格扣留结果，Worker 会在注册时拒绝该策略。
  输入与严格输出套件在 0.84.2、1.3.0、1.5.2 上验收。局部 PII 脱敏格式见
  [Pi 工具输出说明](../agents/pi.md)。
- **输入提交**：旧版 `run(session, { args, createSession, closeSession })` 工厂仅支持工具策略；
  输入检查要求 `runWorker`。从纯工具配置切换为启用 `input.submit` 时需重启 Worker。

## 公共准入边界

TypeScript 与 Python 均在 `Instance`、`Task` 旁导出 `Admission`。

1. 先在 Source 中安装原生回调。
2. 为每个原生请求创建一个 `Admission`，传入已安装事件集合及复制后的工作目录与环境。
3. 在最早的受保护输入或首次工具调用前调用 `prepare()`。
4. 在调用 `close()` 前先停止并排空原生工作，因为 `close()` 会取消待完成准入并释放 Task。

核心 SDK 负责有界 Ready 等待、单请求唯一 Task、取消与关闭；Source 负责原生捕获、字段映射与效果采纳
（SDK 不会从 PID 推断模型派发或工具执行）；Service、Host 与执行器负责策略准入与 Provider 执行。

| 配置路由 | `required` 可用性 | `native_fallback` 可用性 |
| --- | --- | --- |
| 已安装 `input.submit` | 在截止时间内等待 Ready；错误照常传播。 | 在截止时间内等待 Ready；仅超时后回退；明确错误与取消照常传播。 |
| 仅工具路由 | 在截止时间内等待 Ready。 | 未接入时立即固定为原生回退。 |

Qoder 桥接与[配置式 QwenPaw 插件](python-sdk.md#安装与接入)共用这套生命周期。
对于未配置内置 Profile 的通用 `adapter: sdk` 目标，编译 Descriptor 时传入
`--profile application-hooks`，选用公共 `aw-hook-source/v1` 应用能力上限。
自动 Source 发现与解析仍属后续规划。

## 内置插桩 Profile

使用内置 Profile 可以不修改业务调用点就给现有 MCP 客户端加上工具策略。在应用环境中安装 AW 核心 SDK，
并保留原有解释器启动命令。

| Profile | 已验证客户端 | 受保护方法 |
| --- | --- | --- |
| `mcp.client.python` | CPython 3.11 上的 `mcp` 1.26.0、1.29.1、1.30.0 和 2.3.0 | `mcp.client.session.ClientSession.call_tool` |
| `mcp.client.ts` | Node.js ESM 加载的 `@modelcontextprotocol/sdk` 1.32.2 | `@modelcontextprotocol/sdk/client/index.js` 导出的 `Client.prototype.callTool` |

1. 在 `aw.yaml` 的 `spec.agents` 中声明 SDK 目标：

```yaml
spec:
  agents:
    reports-py:
      adapter: sdk
      argv: [python3, reports.py]
      sdk: {profiles: [mcp.client.python]}
    reports-js:
      adapter: sdk
      argv: [node, reports.mjs]
      sdk: {profiles: [mcp.client.ts]}
```

2. 将 `config` 设为配置文件的绝对路径，将 `target` 设为 SDK 目标。选择启动方式。

   - **托管启动**。执行
     `aw run --config "$config" --agent "$target"`。AW 以 `required` 模式启动应用，管理预加载文件与进程组，
     并在进程组退出后清理文件。如果进程退出时未确认 SDK 排空，`aw run` 报告
     `source_cleanup_unconfirmed` 并以非零退出。
   - **直接启动**。将 `directory` 设为新私有目录的绝对路径。
     执行 [`aw instance exec --config "$config" --agent "$target" --directory "$directory"`](../../../../user-guide/zh/aw/cli-reference.md#aw-instance-exec)。
     应用保留受监管的 PID。SDK 自动连接服务。AW 不检查就绪或清理回执。应用退出后，删除该目录。
   - **应用自主启动（`aw instance setup`）**：将 `directory` 设为私有绝对目录并生成启动环境：

```bash
aw instance setup --config "$config" --agent "$target" --directory "$directory"
```

   将输出中的 `environment` 应用到启动环境（Python 会链式加载原有 `sitecustomize`，Node.js 保留现有
   `NODE_OPTIONS`，预加载入口在业务代码开始前消费引导环境变量）。应用启动后执行
   `aw connect --config "$config" --sdk-pid APPLICATION_PID` 挂接并记录返回的 `application_id`；
   空闲时可用 `aw disconnect --config "$config" --sdk-instance APPLICATION_ID` 断开。
   应用退出后删除 `setup` 列出的启动文件。

   在 Node.js 中，自动释放 Scope 失败时，SDK 保留同步或异步调用的结果、异常或取消原因。
   Worker 可在异步调用返回后继续清理。预加载入口保留应用退出状态。
   如需在退出前确认清理完成，从 `@anolisa/aw-sdk/profile-preload` 导入
   `preloadedProfileSource`，执行 `await preloadedProfileSource.teardown()`。
   单独处理 `source_cleanup_unconfirmed`，保留原调用结果。

3. 如需检查或直接向 SDK 传递 Descriptor，执行
   `aw config descriptor --config "$config" --agent "$target"` 并将输出安装为 `0400`。
   配置或内置 Profile 版本变更后，选用新的私有目录重新运行 `aw instance setup`。

### 内置 Profile 行为与限制

- **指纹核验**：准入调用前同时核对包版本和方法指纹。Python 指纹取决于解释器字节码；
  Node.js 固定 ESM 导出方法，CommonJS 加载会因实现不同而在指纹校验时被拒绝。
- **参数与阻断**：两端 SDK 均允许省略 `arguments`，AW 按 `{}` 送审，仅当 `tool.before` 返回改写时补入。
  Python 支持位置参数和关键字参数。策略可在请求发往 MCP 服务器前阻断调用。
- **结果替换与扣留**：`tool.after` 过滤器可替换 MCP 结果中第一项内容的 `text`；其余内容项、
  结构化数据和元数据不在过滤范围内。配置 `on_error: withhold_result` 时，过滤失败或缺少 `text`
  均扣留结果。配置 `on_error: report` 时，缺少 `text` 仍会向观察和替换步骤发送 `tool.after`，
  调用方收到原结果。多个工具共用 Scope 时，动作按命中当前调用的选择器执行；若旧 Service 省略选择器，
  SDK 按该 Scope 中最严格规则处理。标准输出保留给 MCP 协议通信。详见
  [工具策略配置](../../../../user-guide/zh/aw/configuration.md)。
- **Python 进程边界**：Python 在守护线程运行 SDK 事件循环，未进入显式
  `async with preloaded_profile_source.request()` 的调用使用进程级 Scope。不要在 fork 子进程中调用继承的
  Profile，否则立即抛出 `source_inherited_across_fork`。

## 自定义函数指纹

如需为内置 MCP Profile 之外的应用函数增加策略保护，使用自定义插桩 Profile。

> [!WARNING]
> 直接调用 SDK 时只向 `probe()` 传入可信 Profile，因为 `verify()` 会执行自定义模块的初始化代码。

1. 参考 [Profile Schema](../../../../../src/aw/crates/aw-contracts/schemas/instrumentation-profile-v1alpha1.schema.json)
   和 [Python MCP Profile](../../../../../src/aw/crates/aw-contracts/src/instrumentation/builtin/mcp.client.python.json)
   编写 JSON：设置 `origin: custom`、独立 ID、兼容的 `package.versions` 范围，以及 `module`、`qualname`、
   `call` 和 `fields`。
2. 在与应用部署完全一致的包和解释器环境中计算每个目标的 `code_sha256` 写入 JSON，再计算整个文件的摘要供
   `sdk.profile_files` 使用：

```sh
python -c 'from app.tools import run; from aw_sdk.profile_source import function_code_sha256; print(function_code_sha256(run))'
node --input-type=module -e 'import {run} from "app-tools"; import {functionCodeSha256} from "@anolisa/aw-sdk/profile-source"; console.log(functionCodeSha256(run))'
sha256sum /opt/app/profiles/tools.json
```

   Python 对解包后的函数代码对象按 AW 版本化格式计算摘要（保持 Python 版本与优化参数一致）。
   Node 对 `Function.prototype.toString` 去首尾空白并将 CRLF 归一为 LF 后的 UTF-8 字节计算摘要
   （使用与应用一致的包导出入口）。

3. 将文件绝对路径与摘要填入
   [`sdk.profile_files`](../../../../user-guide/zh/aw/configuration.md)，再按上文执行 `aw run`、`aw instance exec` 或
   `aw instance setup`。
4. 通过应用实际入口触发一次拒绝调用，确认被包装工具未产生任何副作用。

可运行的 Node 起步示例见
[custom-profile.mjs](../../../../../src/aw/sdk/typescript/examples/custom-profile.mjs)：
将其复制到已安装 AW SDK 的应用目录，按实际入口调整包名、版本与参数映射（示例假设 `app-tools@1.0.0`
导出同步 `run(input)`），在无同名 `tools.json` 的目录执行 `node custom-profile.mjs && sha256sum tools.json`。

### 标记同步工具的执行线程

线程标记默认关闭。启用时，向 `ProfileSource.probe()` 同时传入两个参数。
Python 使用 `thread_carrier` 和 `session_epoch`，TypeScript 使用 `threadCarrier` 和 `sessionEpoch`。
宿主持有 `SessionCarrier` 或 [`TidCarrier`](../providers/sec-core.md#自定义-sdk-工具的线程归属)，
并保持载体可用，直至所有调用结束。传入派发时的非空白 epoch 字符串，或提供按已准入会话 ID
返回该字符串的同步函数。

SDK 仅在已准入的 `call: "sync"` 工具执行期间标记调用线程。工具返回或抛出异常时，SDK 恢复原标记。
调用被拒绝、进入 `native_fallback` 或目标为 `async`、`sync_iter`、`async_iter` 时，
SDK 跳过 epoch 查询和标记发布。请让工具返回已完成的结果。若已标记的工具返回可等待对象、
Promise 或迭代器，SDK 会在工具执行后报错。若异常的 `tool_executed`（Python）
或 `toolExecuted`（TypeScript）为 true，请勿重试该工具。

### 验证顺序与边界事项

Python 限制同步 Profile 调用等待事件循环的时间。Node.js 限制每次等待 Profile Worker 回复的时间。
取消异步调用后，调用方结束等待。Worker 保留 Scope，直到已取消的 RPC 清理完成。
未收到回复时，SDK 可能报告 `source_unavailable`。重试前请检查执行标记。

使用 `native_fallback` 时，如果已准入的后置观察在本地等待超时，SDK 可为默认的
`$aw.observe` 步骤和配置了 `best_effort` 的步骤保留当前可交付的结果。
所有受影响步骤都必须使用 `on_error: report` 且没有控制效果。
SDK 仍传递 Hook 明确返回的错误和取消原因。受保护的结果须通过强制检查后才能交付。

在 Python 中检查 `ProfileSource.last_bridge_code`，在 Node.js 中检查 `ProfileSource.lastBridgeCode`。
初始值分别为 `None` 和 `undefined`。SDK 在上述超时后交付结果时，将该值设为 `source_unavailable`。
同一 Profile 的所有并发调用共享该值。后续调用成功时保留该值。

- **固定阶段顺序**：双语言 SDK 均按 `probe()`（检查声明与已加载目标）-> `install()`（安装导入钩子）->
  `verify()`（加载自定义模块并核验指纹和包装；内置目标仍按需加载）-> `activate()`（注册前复查绑定）执行。
  任一不匹配都会终止启动。
- **部署摘要绑定**：CLI 每次编译仅读取一次各固定文件，同时用于 Descriptor 摘要和 SDK 启动载荷；
  Service 在每次准入和协作重挂时都会复验文件。部署自定义 Profile 前请同步升级 Service 与 SDK。
  无关策略调整可沿用原绑定；若更新被包装函数或遇到 `source_profile_binding_mismatch`，请更新两个摘要、
  重新生成启动文件并重启应用。
- **`required` 模式启动门禁**：当 Descriptor 在 `required` 模式下绑定自定义 Profile 时，须等激活完成后再调用
  已包装函数；更早的调用（含模块初始化期间）会立即报 `source_unavailable`。绕过包装的代码在导入期间仍可能产生副作用。
  直接 SDK `probe()` 与 `native_fallback` 保持原有启动行为。
- **Python 脚本导入**：Python 以脚本启动时，预加载会临时加入入口脚本目录以便 `verify()` 导入同目录模块；
  启用安全路径模式时遵循安全路径设置。
- **Node ESM、CommonJS 与导出稳定性**：Node 优先核验 `import` 入口，独立 `require` 构建在加载时核验且须匹配同一指纹。
  务必在加载调用方前安装 SDK。定义模块内直接调用、提前缓存函数引用，或挂接期间替换嵌套 ESM 导出所属对象
  （如重赋 `tools` 导致 `tools.run` 脱离包装），都会在重启前绕过保护；循环导入须等包装就绪后再调用。
  若 `require()` 无法保护原始导出（或仅 `import` 暴露的 CommonJS 导出无法确认包装），加载／启动会失败，
  请改用 ESM `import`。直接用公开 SDK 登记时，将原始文件字节传给 `probe()`，并在 `activate()` 传入
  `descriptorFile` 和 `configFile`。

## 部署 Descriptor

对于常驻框架应用，在部署阶段编译绑定配置的 Descriptor，可免去运行期 YAML 解析与 `aw` 子进程启动。

> [!IMPORTANT]
> - Descriptor、`aw.yaml` 及其直接父目录须由应用用户持有且 group/world 无写权限；使用普通文件
>   （绝对路径，无符号链接或 `..`，不超过 4 MiB，硬链接数为 1，无特殊模式位）。
> - 支持的文件系统：`ext2/3/4`、`XFS`、`Btrfs`、`tmpfs` 和 `OverlayFS`。其他文件系统会被拒绝，
>   请省略 `descriptorFile` 改用离线 CLI 加载。部署不带扩展 POSIX ACL 的普通文件可确保 Python、CLI 与 Node
>   行为一致（Node 允许有效写掩码通过检查的只读 ACL，Python 和 CLI 拒绝文件或父目录的扩展 ACL）。
> - 如果 `claude-resident-hooks` Descriptor 包含非空 `allow_plaintext_http_hosts`，安装时必须清除所有写权限位
>   （例如 `0400`）。

1. 用与 SDK 匹配的 AW 构建和运行期完全相同的配置文件，在暂存位置编译 Descriptor，确认退出码为 `0` 后与
   `aw.yaml` 一同安装：

```bash
umask 077
aw config descriptor --config /absolute/aw.yaml --agent sdk \
  --profile qoder-public-hooks > /absolute/aw-sdk.json
```

2. 原生启动应用并传入 `configFile` 和 `descriptorFile` 两个绝对路径，安装原生 Hook 并发布 SDK 监听：

```javascript
const aw = await createQoderBridge({
  configFile: "/absolute/aw.yaml",
  descriptorFile: "/absolute/aw-sdk.json",
  query,
});
```

3. 应用和外部 Provider 后端就绪后，在同 Linux 用户下按 PID 协作挂接：

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

4. 确认 `aw connect` 返回 `completed`。配置 `daemon.startup: on_demand` 时，该命令会按需启动或复用 AW
   并等待 Ready，不启动 Agent，也不向任意 PID 注入。

| 目标框架 | `--profile`（常用示例） | SDK 入口 |
| --- | --- | --- |
| Qoder SDK | `qoder-public-hooks` | `createQoderBridge(..., descriptorFile)`（`@anolisa/aw-sdk-qoder`） |
| Codex 0.166.0 网关 | `codex-gateway-hooks` | [协作 worker](../agents/codex.md#在-app-server-初始化后挂接)（`@anolisa/aw-sdk/codex-worker`） |
| DeepSeek Harness | `deepseek-cordis-hooks` | `createDeepSeekBridge({ configFile, descriptorFile })` |
| Pi SDK | `pi-worker-hooks` | `runPiWorker({ ..., descriptorFile })`（`@anolisa/aw-sdk-pi`） |
| QwenPaw | `qwenpaw-installed-native-hooks` | `QwenPawPlugin.from_config(..., descriptor_file=...)`（`anolisa-aw-sdk-qwenpaw`） |
| Claude SDK | `claude-resident-hooks` | `ResidentClaude.from_config(..., descriptor_file=...)`（`anolisa-aw-sdk-claude`） |

运行 `aw config descriptor --help` 可查看全部 17 个内置 Profile（含 `application-hooks` 及各框架交互审批 Profile）。仅当目标已配置 `sdk.profiles` 或 `sdk.profile_files` 时 `--profile` 可选，其余目标均为必填。

### Descriptor 校验与生命周期规则

- **启动严格校验**：SDK 加载时校验 schema 版本、Profile、可选目标和配置文件原始字节的 SHA-256 摘要。
  指定 Descriptor 后，文件缺失、损坏或与配置不匹配（哪怕仅修改 `aw.yaml` 中的空白字符）时，SDK 初始化失败。
  要改用 `config show`，请移除描述符参数后重启。
- **合同边界**：Profile 版本标识 Hook 合同，不随原生包版本变化。编译阶段执行能力准入并记录目标、Profile、
  socket、输入边界与可用性，不启动 Service、Provider 或 Agent。QwenPaw 要求服务可用；Qoder 保留调用方的可用性选择
  （默认 `native_fallback`），当 Descriptor 要求保护时须显式传入 `availability: "required"`，否则在启动监听前失败。
- **信任边界与更新**：摘要用于检测配置不匹配，不认证发布者身份；策略准入与执行仍由 Service 权威把关。
  接线变更时，先排空应用、部署匹配的新文件对并重启。如需恢复离线 CLI 加载，省略 `descriptorFile`／`descriptor_file`
  并确保对应 `aw` 可执行文件可用后重启。

## 通用应用接入

Linux 文件工具和子进程归属配置见
[自定义 SDK 工具的线程归属](../providers/sec-core.md#自定义-sdk-工具的线程归属)。

1. 在 `aw.yaml` 中配置 `adapter: sdk` 目标（应用自行启动，`aw run` 不启动未配 Profile 的纯 `adapter: sdk` 目标）：

```yaml
agents:
  app:
    adapter: sdk
    argv: [/usr/bin/env, python3, /absolute/path/to/agent.py]
```

2. 指定与 `aw.yaml` 一致的私有状态目录启动 AW Service，将输出的语义端点（`io.sock`）设为 `AW_SOCKET`。
   CLI 管理命令使用 `aw.sock`；部署 Descriptor 会自动选择 `io.sock`。

```bash
aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state
```

3. 安装核心 SDK 包，用 `LanguageSource`（`@anolisa/aw-sdk/sources` 或 `aw_sdk.sources`）插桩输入与工具方法。

**Node.js / TypeScript（`@anolisa/aw-sdk/sources`）**：

```javascript
import { LanguageSource, SourceDenied } from "@anolisa/aw-sdk/sources";

class CustomAgent {
  async ask(prompt) { return this.echo({ text: prompt }); }
  async echo({ text }) { return `echo:${text}`; }
}

const agent = new CustomAgent();
const source = LanguageSource.create({
  endpoint: process.env.AW_SOCKET,
  target: "app",
  availability: "required",
});

try {
  await source.connect();
  await source.withSession({ sessionId: "example-js-agent" }, async (session) => {
    session.instrument(agent, {
      inputMethods: ["ask"],
      toolMethods: { echo: "echo" },
    });
    try {
      console.log(await agent.ask("hello"));
    } catch (error) {
      if (error instanceof SourceDenied) console.log(`AW denied ${error.event}`);
      else throw error;
    }
  });
} finally {
  await source.close();
}
```

**Python（`aw_sdk.sources`）**：

```python
import asyncio
import os
from aw_sdk.sources import LanguageSource, SourceDenied


class CustomAgent:
    async def ask(self, prompt: str) -> str:
        return await self.echo(text=prompt)

    async def echo(self, *, text: str) -> str:
        return f"echo:{text}"


async def main() -> None:
    agent = CustomAgent()
    async with LanguageSource.create(
        endpoint=os.environ["AW_SOCKET"],
        target="app",
        availability="required",
    ) as source:
        async with source.session(session_id="example-python-agent") as session:
            session.instrument(
                agent,
                input_methods=["ask"],
                tool_methods={"echo": "echo"},
            )
            try:
                print(await agent.ask("hello"))
            except SourceDenied as denied:
                print(f"AW denied {denied.event}")


asyncio.run(main())
```

### Source Runtime 行为合同

- **Source 与会话范围**：`LanguageSource.create(...)` 构建标准 `aw-hook-source/v1` 能力声明
  （支持 `required` 与 `native_fallback`）。每次请求开启一个独立会话（TypeScript 用
  `source.withSession(...)`／`source.session(...)`，Python 用 `async with source.session(...)`），
  持有单一 `Admission` 与不可变 `Task`。缩小会话事件列表无法跳过已准入路由（报 `source_route_coverage_incomplete`）。
- **审批事件**。在 `LanguageSource.create` 中设置 `onApprovalRequested`（TypeScript）或
  `on_approval_requested`（Python）后，省略 `events` 或按任意顺序传入默认集合
  （`input.submit`、`tool.before`、`tool.after`），SDK 会自动加入 `permission.request`。
  使用其他事件集合时，如需处理原生审批提示，请显式加入 `permission.request`。
- **压缩观察**：在 Source 事件列表中加入 `compact.before`，配置 `observe` 步骤与 `on_error: report`。
  选定压缩内容后、首次折叠或生成摘要前调用 `await session.compactBefore("automatic")`（TypeScript）或
  `await session.compact_before("automatic")`（Python），按需使用 `manual` 或 `unknown`。
  默认每次生成操作 ID；如可能重复投递，传入稳定 `id`（TypeScript）或 `operation_id`（Python）。
  调用在事件预算内等待且无否决权，应用应在回调边界处理投递异常以继续压缩。[Provider 事件](../providers/protocol.md)
  默认仅携带元数据与空 `native` 对象。若需共享正文快照，在接收方绑定设置 `include_compaction_context: true`，
  并在修改历史前传入 `context={"scope": "history", "messages": history}`（Python）或
  `{context: {scope: "history", messages: history}}`（TypeScript）；选段使用 `selected`。
  后续取消或失败仍可能使历史保持不变。
- **包装与输入快照**：TypeScript 提供 `wrapInput`、`wrapTool`、`wrapInputStream`／`wrapToolStream`
  与 `instrument`，Python 提供 `wrap_input`、`wrap_tool` 与 `instrument`。被阻断的 `input.submit` 和
  `tool.before` 在原生执行前抛出 `SourceDenied`。包装器在准入前深拷贝普通 JSON 参数，供提取与原生执行
  （含流首次读取）共用。类实例等自定义参数须提供 `snapshotArg`（TypeScript）或 `snapshot_arg`（Python）
  返回独立副本（例如 `snapshotArg: req => new RequestData(req.text)`）。
  TypeScript 的 `Uint8Array` 和 Python 的 `bytes` 等二进制参数也需要快照
  （Python 示例为 `lambda v: memoryview(v).tobytes()`）。
  使用 `extractInput` 或 `extract_input` 生成无损 JSON 投影。
  缺少快照回调或返回原对象会触发 `source_input_snapshot_required`。
  仅当参数是 Python 内置 `bytes` 类型的空对象时，快照回调可以返回原对象。
  可在 `toolMethods`／`tool_methods` 中逐方法设置快照回调（Python 也支持在
  `instrument` 上设置默认值）。自定义提取器须读取参数副本并覆盖所有策略检查字段，SDK 会在派发前复核投影。
- **工具执行上下文**。要在嵌套操作中识别当前工具，Python 调用 `aw_sdk.sources` 的
  `current_execution_context()`，Node.js 调用 `@anolisa/aw-sdk/sources` 的
  `currentExecutionContext()`。只读的 `ExecutionContext` 在 Python 中包含
  `task_id`、`session_id`、`call_id` 和 `tool_name`，在 Node.js 中包含
  `taskId`、`sessionId`、`callId` 和 `toolName`。任务 ID 标识已准入的子 Scope。
  这些字段仅用于关联操作。SDK 在被包装的原生工具调用及其管理的每次流操作期间设置上下文。
  对于 `ProfileSource` 工具，上下文沿用 Hook 选定的会话 ID 和调用 ID。
  如果映射的 ID 在准入期间发生变化，SDK 会在原生执行前拒绝已变更的调用。
  嵌套的同步操作可按会话 ID 选择宿主已有的[线程归属绑定](../providers/sec-core.md#自定义-sdk-工具的线程归属)。
  宿主须保留该绑定已确认的 Task 和会话 epoch。
  嵌套调用结束时恢复调用方的上下文。被拒绝的调用不会发布身份。原生回退期间、调用范围外，
  或异步工作在所属操作结束后恢复执行时，读取函数返回 `None`（Python）或 `undefined`（Node.js）。
- **流与结果收集**：在 TypeScript 中，如需 SDK 管理流清理或收集工具结果，使用 `wrapInputStream`、
  `wrapToolStream` 或 `{ stream: true }`。自动识别模式下异步生成器返回迭代器、工厂返回 Promise，
  `await wrapped(...args)` 可统一接收。准入 `tool.after` 时，SDK 最多收集 `maxStreamItems`／
  `max_stream_items` 项并传给 `extractResult`／`extract_result`（普通 JSON 分块在产出前拷贝隔离）。
  仅前置或回退中的 Task 直接透传结果和分块。提取、规范化或收集错误携带 `toolExecuted`／`tool_executed`。
- **事件循环响应**：同步被包装函数运行在事件循环线程上。阻塞操作请改用 `async` 或卸载到后台执行器
  （如 Python 的 `asyncio.to_thread`），避免拖慢取消、并发会话和关闭超时。
- **排空与关闭**：会话关闭时先停止活动流，等待在途检查、已准入调用和 `tool.after` 观察完成，
  再恢复插桩方法并释放 Task。Python 会取消阻塞中的原生读取；Node 请将 `session.signal` 传给阻塞读取
  （需合并调用方取消时用 `AbortSignal.any` 合并后同时传给读取与 `extractSignal`；直接作为参数传入的
  `AbortSignal` 按引用保留）。若超过关闭超时（默认取会话超时，可用 `{ timeoutMs }`／`timeout_ms` 覆盖），
  显式关闭报 `source_close_pending` 并保持插桩与 Task；解除阻塞后可再次等待关闭（Source 持有 Instance 时重试
  `source.close()`，期间发生的原生清理失败会在重试时抛出）。`source.close()` 开始后，现有会话并发关闭，
  新会话报 `source_closed`。
- **自动关闭**。在 Python 中用 `async with` 管理 Source 或会话，在 TypeScript 中用
  `source.withSession()` 管理会话。清理失败时，SDK 保留原返回值、异常或取消。
  读取 `source.last_cleanup_code` 或 `source.lastCleanupCode` 查看最近一次自动关闭失败的
  AW 错误码或 `source_cleanup_unconfirmed`。后续成功不会清除此记录。
  保留会话对象，调用 `await session.close()` 核实该会话的清理结果。方法恢复失败时，停用受影响的对象。
- **单会话插桩**：同一对象实例的同一方法同一时刻仅允许一个活动 `SourceSession` 插桩
  （重复报 `source_already_instrumented`）。并发会话请按请求创建对象实例或直接包装函数。

### 输入／结果改写与故障扣留（`replace_input`、`replace_result`、`withhold_result`）

按 `LanguageSource` 实例显式开启，既有 observe/block 调用方行为不变：

- **开启选项**：在 `LanguageSource.create(...)` 中传入 `replaceInput: true`、`replaceResult: true`、
  `withholdResult: true`（Python 为 `replace_input=True`、`replace_result=True`、`withhold_result=True`）。
  路由确认会拒绝未声明对应效果或故障动作的策略步骤。审批步骤要求对应事件声明 `ask`，
  `on_error: block` 要求对应事件声明 `block`。SDK 仅接受 `report`、`block` 和
  `withhold_result` 三种 `on_error` 值。路由省略 `on_error` 时，SDK 按 `report` 处理。
- **`replace_input`**：`tool.before` 返回获准修改后的参数时，`wrapTool`／`wrap_tool` 安全重建普通 JSON
  object/dict（或调用 `applyInput`／`apply_input`）并在执行前复核投影；不支持的形态以
  `source_input_replace_unsupported` 失败关闭。
- **`replace_result`、`withhold_result` 与严格输出隔离**：`wrapTool`／`wrap_tool` 可替换字符串和普通结构化文本封装
  （或调用 `applyResult`／`apply_result`），不支持形态报 `source_result_replace_unsupported`。
  在严格后置路由（`replace_result` 或 `on_error: withhold_result`）下：
  - 未配 `extractResult`／`extract_result` 时，仅接受严格普通 JSON 值（稠密数组且无额外／不可枚举／Symbol／访问器属性，
    普通对象仅含可枚举字符串数据属性；非流式 TypeScript 工具的顶层 `undefined` 交付时原样保留、送审投影为 `null`，
    嵌套或流分块中的 `undefined` 拒绝），并交付与审核记录一致的独立 JSON 副本。不透明类型、稀疏／修饰数组与未缓冲迭代器均失败关闭
    （`source_result_isolation_required` 或 `source_stream_withhold_requires_buffering`）。
  - 配置 `extractResult`／`extract_result` 时，提取器在独立副本上仅求值一次并送审其规范化 JSON 投影。
    非流式严格路由默认拒绝不透明对象，除非同时提供 `snapshotResult`／`snapshot_result` 隔离原生副本。
  - `on_error: withhold_result` 下必需 `tool.after` 故障抛出 `SourceResultWithheld`（`toolExecuted`／`tool_executed = True`），
    不交付未审核原文。`on_error: report` 下已审计可恢复 Provider 故障放行原结果；Scope、RPC、取消与审计故障仍失败关闭。
- **有界流缓冲与字节预算**：未缓冲流无法撤回已产出分块，在严格后置路由启动原生生成器前即报
  `source_stream_withhold_requires_buffering`。设置 `bufferStream: true`／`buffer_stream=True` 可将严格普通 JSON
  分块缓冲在 `maxStreamItems`／`max_stream_items` 和 `maxStreamBytes`／`max_stream_bytes`（默认 `1048576` 字节，
  按紧凑 UTF-8 JSON 计量；ASCII 转义后的线缆 RPC 帧可能略长）双上限内。该字节预算仅用于流缓冲，即使配置了提取器或快照也拒绝不透明类型
  （`source_result_isolation_required`），并同时覆盖分块快照数组（含空流 `[]` 的 2 字节）与单次求值后的送审 `tool.after` 载荷。
  超限或扣留时立即关闭底层迭代器且产出零分块。

完整示例见 [TypeScript Source 示例](../../../../../src/aw/sdk/typescript/examples/language-source.mjs)、
[Python Source 示例](../../../../../src/aw/sdk/python/examples/language_source.py) 以及底层 `task.emit` 示例
（[TypeScript](../../../../../src/aw/sdk/typescript/examples/application.mjs)、
[Python](../../../../../src/aw/sdk/python/examples/application.py)）。
精确 `aw-hook-source/v1` 线缆字段与效果见
[通用语义入口](../../../../../src/aw/docs/design/zh/runtime/native-sdk.md#通用语义入口)。
Python 框架适配包见 [Python SDK](python-sdk.md)。

### 在模型发送前检查每次尝试

1. 使用同版 SDK 与 Service，并在 `LanguageSource.create` 的 `events` 中显式加入 `model.before_request`。
2. 强制拦截时，将 `availability` 设为 `required` 并绑定生效的阻断策略（例如
   [`admission: enforce` 示例](../../../../../providers/model-policy/README_zh.md)）。
   在完整 `aw/v1alpha1` 配置中，每个强制步骤都需包含 `block` 效果并设 `on_error: block`
   （仅观察步骤或 `on_error: report` 下的可恢复故障仍可能返回 `checked` 与 `continue`）。
3. 同一会话内每次独立推理使用唯一请求 ID，重试沿用该 ID 且 `attempt` 从 `1` 递增；切换备用模型时重新核对实际模型；
   仅在已知轮次时传入 `turn_id` 或 `turnId`。
4. 完成全部改写和序列化后再检查，并在检查与发送间复用同一份不可变 `bytes`（Python）或 UTF-8 JSON 字符串（TypeScript）：

```python
result = await session.before_model_request(
    request_id=request_id, attempt=attempt, model=model, api="responses", body=body
)
if result["coverage"] == "checked" and result["decision"] == "continue":
    await send(body)
```

```typescript
const result = await session.beforeModelRequest({
  requestId, attempt, model, api: "responses", body, signal,
});
signal?.throwIfAborted();
if (result.coverage === "checked" && result.decision === "continue") {
  await send(body, signal);
}
```

5. 收到拒绝后终止本次尝试。关闭检查点下游的自动重试与重定向，或将检查放入它们的派发循环内部。

SDK 在本地计算 SHA-256，AW 仅收到
[模型元数据](../providers/protocol.md#模型发送与上下文压缩)。通用函数 Profile 无法凭请求对象确认发送边界，
内置 Agent 入口另行验收。

## 在 Linux 上直接写入线程身份

可信宿主提供派发时的身份，且读取端支持以下布局时，可使用 SDK 的可选写入器。
部署前先确认双方使用同一布局。[注册表载体](../providers/sec-core.md)沿用独立的 16 字节记录。

1. 为每个进程实例创建清零的可写 `BPF_F_MMAPABLE` 数组。使用 1,024 条记录、
   32 位键和 1,024 字节的值。只委托该数组的文件描述符。测试可用相同总大小、
   权限为 0600 的私有文件。
2. Python 从 `aw_sdk.session_writer` 导入 `SessionWriter`，调用
   `writer = SessionWriter(fd)`。Node.js 先[编译原生扩展](../providers/sec-core.md)，
   从 `@anolisa/aw-sdk/tid-carrier` 导入 `createSessionWriter`，在工作线程调用
   `const writer = createSessionWriter(fd)`。创建完成后可以关闭原描述符。
3. 每个写入器配一个宿主回调。每次写入非空身份前，回调须根据当前授权核验 SDK 实例、原始会话和派发代次。
   不匹配时拒绝调用并保持原表项。写入器只存储传入的身份。
   在执行线程上按顺序写入 SDK 实例 ID、会话 ID 和原始派发代次。
   Python 传入三元组，JavaScript 传入含 `instanceId`、`sessionId` 和 `sessionEpoch` 的对象。
   确认写入返回真值后再执行工具。在 `finally` 中恢复上层身份，最外层用 `None` 或 `null` 清除。
   恢复失败时停用工作线程。全部调用结束后执行 `writer.close()`。

读取端按已核验的进程实例选择数组。索引为 `local_tid % 1024`。
每条记录含两个本机字节序的 64 位整数，随后是按上述顺序排列、尾部补零的 UTF-8 字段，
分别占 256、512、240 字节。字段内含 NUL 或超长时写入失败。记录已占用时，其他写入器会被拒绝。

按 acquire 语义读取偏移 8 的序号。复制偏移 0 的线程标识和偏移 16 开始的三个字段。
确保复制在第二次读取序号前完成。要求两次序号相等且为偶数，线程标识等于
`(local_tgid << 32) | local_tid`，三个字段均非空。使用写入端 PID 命名空间的进程和线程编号。
允许访问前，读取端还需按生效策略核验身份和代次。表项仅表示执行身份，宿主提供策略和读取端。

### 发布 AgentSight v3 身份摘要

在 Linux x86_64 上联调候选 ABI 时，可使用源码中的可选写入器。
已发布的 0.3.1 SDK 尚未提供此写入器。宿主为每次会话生命周期提供唯一键，
向策略下发端和工具派发端传递同一个键。排队任务保留原键。重建会话时使用新键。

#### 按部署配置选用载体

派发工具前，在每个 Python 工作进程和每个 Node.js Worker 中各初始化一次。
传入已确认准入的 `task` 或它所属的 AW 根实例 ID。两者同时提供时，ID 必须一致。
按宿主选择入口。

| 宿主 | 调用 | 关闭时的返回值 |
| --- | --- | --- |
| Python SDK | `aw_sdk.deployment.open_optional_session_carrier(task=task)` | `None` |
| QwenPaw | `aw_sdk_qwenpaw.open_optional_sight_carrier(task=task)` | `None` |
| Node.js | 从 `@anolisa/aw-sdk/tid-carrier` 导入并调用 `openOptionalSightSessionWriterSync({ task })` | `null` |

显式布尔参数 `enabled` 优先。省略该参数时，显式传入 socket 路径、对端 UID、超时、
登记 ID、实例键、FD 或交付数据中的任一项即可启用 Sight。Node.js 忽略值为 `undefined` 的选项。
只传身份信息或未传参数时，设置 `AW_SIGHT_CARRIER_ENABLED=1` 启用 Sight。
该变量未设置或值为 `0` 时，工厂跳过原生依赖加载、连接和映射。工厂读到其他值时报错。

使用可信环境。显式参数优先于对应环境变量。
通过 socket 交付时，设置 `AW_SIGHT_CARRIER_PEER_UID`，按需设置 `AW_SIGHT_CARRIER_SOCKET`。
用 `AW_SIGHT_CARRIER_AW_INSTANCE_ID` 指定 AW 根实例。
用 `AW_SIGHT_CARRIER_REGISTRATION_ID` 和 `AW_SIGHT_CARRIER_INSTANCE_KEY` 核对发送方的 UUID。
使用启动器交付的 FD 时，提供 `fd`、`handoff` 和预期登记 ID，省略 socket 选项。
按下文要求核验交付和就绪状态。

对每个已准入的 Task，在 Python 中调用 `carrier.bind_session(task, session_key)`，
在 Node.js 中调用 `writer.bindSession(task, sessionKey)`。用 `await binding.run(operation)` 执行工具。
直接向 Python 线程池提交任务时，在执行线程调用 `binding.run_sync`。
需要延后调用同步回调时，在工具内用 `carrier.capture` 绑定回调。

使用 QwenPaw 插件时，向 `QwenPawPlugin` 传入 `tid_carrier=carrier`。
在 `carrier.request(session_id, session_key)` 上下文中处理完整回复。
QwenPaw 在关闭流和清理已挂起的工具时保留最后一次标记。

正常退出时，停止派发，等待全部调用结束。用 `binding.close()` 逐一关闭绑定，
再调用 Python 的 `carrier.close()` 或 Node.js 的 `writer.close()`。
写入器忙时报告 `tid_carrier_busy`。等待在途任务完成后再重试关闭。
如需提前撤销某个绑定，关闭该绑定。后续受保护的入口会报 `tid_carrier_session_unacknowledged`。
其他绑定仍可继续使用。

如果 Python 报告 `tid_carrier_cleanup_timeout`，该载体的所有绑定都会拒绝新调用和挂起工具的正常恢复，
并报告 `tid_carrier_cleanup_fenced`。等待清理完成。关闭该载体并新建载体，然后再派发工具。

#### 在工作进程启动时直接接收标记表

在实际写表的工作进程中，派发工具前调用一次可选的 SDK 客户端。
Node.js 需重新[编译原生扩展](../providers/sec-core.md)。
从可信部署配置取得监听方 UID（`peer_uid` 或 `peerUid`）。
使用已准入的 AW 实例 ID（`aw_id` 或 `awId`）在本地核对任务归属。

```python
from aw_sdk.sight_session_writer import SightSessionWriter

writer = SightSessionWriter.connect(peer_uid=peer_uid, aw_instance_id=aw_id)
```

```js
import { connectSightSessionWriterSync } from "@anolisa/aw-sdk/tid-carrier";

const writer = connectSightSessionWriterSync({ peerUid, awInstanceId: awId });
```

客户端按下列顺序选用首个已配置的路径。使用可信的运行环境，保护端点及其父目录，防止其他进程替换端点。

1. 显式指定的绝对路径（Python 首个位置参数或 Node.js 的 `socketPath`）。
2. 环境变量 `AW_SIGHT_CARRIER_SOCKET`。
3. `/run/agent-sec-core/carrier.sock`。

工作进程通过 `AF_UNIX/SOCK_SEQPACKET` 连接并核验监听方 UID。
发送方须先核验连接进程、登记归属、Map ID 和数组规格。
在一个报文中通过 `SCM_RIGHTS` 发送一个 FD，并附上 `[3, 1024, 64, status]`。
UTF-8 JSON 正文最多 4096 字节。工作进程须能建立共享可写映射，无需读取
`/proc/self/fdinfo` 或调用 `bpf()`。

SDK 要求 `status.carrier_abi = 3`，且 `status.registration_id` 和
`status.instance_key` 均为非零 UUID。发送方从 Runtime 登记记录提供这两个值。
宿主有独立登记记录时，可传入一个或两个预期值。Python 使用 `registration_id` 和
`instance_key`，Node.js 使用 `registrationId` 和 `instanceKey`。不匹配时停止交付。

映射成功后，SDK 在同一连接发送 `{registration_id, carrier_abi: 3}`，
随即关闭连接及收到的 FD。接收超时默认为 1000 毫秒，取值范围为 1 至 60000 毫秒。

失败时保持受保护任务暂停。发送方须核验回执。等待策略生效并确认防护覆盖后，
按下方第 3、4 步使用和关闭写入器。

#### 使用可信启动器交付的描述符

1. 由可信启动器核验接收方、PID 命名空间、实例、Map ID 和数组规格。
   使用带 `BPF_F_MMAPABLE` 的可写数组，键为 32 位，共 1,024 项，每项 64 字节。
   通过私有通道交付设有 close-on-exec 的 FD 和 `[3, 1024, 64, status]`。
   要求 `status.carrier_abi = 3`。工作进程只需能建立共享读写映射。
   即使数组大小相同，写入器也会拒绝 v2 交付。
2. 从可信登记数据取得预期的 AgentSight 登记 UUID 和 AW 实例 ID。
   写入器会核对 `status.registration_id` 与预期 UUID 是否一致。
   请区分登记 UUID、`status.instance_key` 和 AW 实例 ID。
   Python 从 `aw_sdk.sight_session_writer` 导入 `SightSessionWriter`。
   Node.js 重新[编译原生扩展](../providers/sec-core.md)，
   从 `@anolisa/aw-sdk/tid-carrier` 导入 `createSightSessionWriter`。

   ```python
   writer = SightSessionWriter(
       fd, handoff, registration_id=registration_id, aw_instance_id=aw_id
   )
   ```

   ```js
   const writer = createSightSessionWriter(fd, handoff, {
     registrationId, awInstanceId: awId,
   });
   ```

3. 构造完成后关闭借出的 FD。确认映射成功后再回执。等待该会话的授权生效。
   在实际执行线程上使用已确认的 SDK 任务和原键调用同步工具。

   ```python
   result = writer.run_tool_sync(task, session_key, operation)
   ```

   ```js
   const result = writer.runToolSync(task, sessionKey, operation);
   ```

4. 确认嵌套调用结束后恢复外层标记，最外层调用结束后清空表项。
   恢复失败时停用该工作线程。全部调用结束后执行 `writer.close()`。

会话键必须包含非空白字符，不能带控制字符，UTF-8 编码最长 256 字节。
写入器依次拼接 `agentsight/session-carrier/v3`、一个 NUL 字节和会话键的
UTF-8 原始字节，再计算 SHA-256。`a` 的摘要为
`5dacff4e83e89fd25a28950a1d0264079d74fb55b466e48631571c805a7e0525`。
仅在布局测试中使用 `test_file=True` 或 `testFile: true`，传入权限为 0600、
大小为 65,536 字节的私有文件。该文件没有防护能力。

自行管理发布与恢复的宿主可以直接调用写入器。Python 从写入器模块导入
`SessionKeyIdentity` 并传入 `SessionKeyIdentity(aw_id, session_key)`，
JavaScript 传入 `{ instanceId: awId, sessionKey }`。用 `None` 或 `null` 清除标记。
每次操作前确认写入成功。写入器拒绝槽位冲突，也拒绝在线程带标记时切换发布方式。
宿主负责确认策略就绪并将身份传递到各执行线程。

## 安装与连接

1. 在应用目录安装核心候选 tarball，并按需安装所用的可选框架适配包：

```bash
npm install /absolute/artifacts/anolisa-aw-sdk-0.3.2.tgz
# 可选框架适配包（按需安装）：
npm install /absolute/artifacts/anolisa-aw-sdk-qoder-0.3.2.tgz
npm install /absolute/artifacts/anolisa-aw-sdk-pi-0.3.2.tgz
npm install /absolute/artifacts/anolisa-aw-sdk-deepseek-harness-0.3.2.tgz
npm install /absolute/artifacts/anolisa-aw-sdk-openclaw-0.3.2.tgz
```

2. 在应用用户持有的私有目录配置绝对状态目录与 socket 路径，并以同一用户独立启动 Service：

```bash
aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state
```

   SDK 从不启动 Service 或 Agent。只有目标没有必需事件时，才能选择 `native_fallback`。
   检查目标下适用的已启用事件。只要事件设为 `required: true`，或任一适用步骤声明了
   `assurance: enforce`，该事件就是必需的。Provider 的明确拒绝仍会生效。

3. 如需显式控制 Qoder 生命周期（配置式桥接示例见 `@anolisa/aw-sdk-qoder` 内的 `examples/qoder.mjs`）：
   - 构造 `Instance` 时显式传入 `endpoint`、`target` 和 `availability`。配合使用 `qoderProfile`、
     `qoderCapabilities(inputEnabled, sessionStartEnabled)` 与
     `qoderInstallRoutes(routes, inputEnabled, sessionStartEnabled)`，保持启动事件开关一致。
     在 `install(routes)`（注册及每个 Task 获取策略快照时调用）中仅确认应用实际接入的路由。
   - 将原生选项传给 `qoderOptions(task, options)`，创建原生 Query 后立即调用 `bind(query)`。
     使用 `WarmQuery` 时，为每个预热条目创建独立 `Admission`，启动前传给 `qoderOptions`，消费时绑定 Query。
     当目录或环境不同于应用默认值时，在 Task 或 `Admission` 中传入实际 `cwd` 和复制后的 `environment`。
   - 每个 Query 对应独立 Task；先关闭 Query 再关闭 Task，应用退出时关闭 `Instance`。
     同一 Query 不要混用旧 AW Query factory。

   注意：`Ready` 仅记录应用确认安装了路由；后续 Query 是否实际装配 Hook 并采纳结果，由应用接线和原生验收保证。

| 方法 | 作用 |
| --- | --- |
| `await instance.connect()` | 执行一次有界连接尝试。仅在 `native_fallback` 下传输不可用或登记未完成时返回 `false`。 |
| `instance.start()` | 启动单一后台重连循环。应用工作结束后，即使后台仍在尝试连接，Node.js 也可自然退出。如需等待结果，调用 `await instance.connect()`。通过 `state` 与 `lastError` 查看状态。 |
| `await instance.stop()` | 停止重连，暂停后台重试，等待当前释放操作结束。其余待释放任务留在队列中。调用 `instance.start()` 或 `instance.listen()` 恢复后台重试。 |
| `await instance.retryRelease()` | 手动重试释放队列中的任务，每次最多处理 4 项，首次失败时结束本轮重试。后台重试暂停期间仍可调用。 |
| `await instance.close()` | 停止后台工作，尝试释放所有剩余 Scope 和实例登记。原生 daemon 和共享 Service 继续运行。 |

Node.js SDK 尝试将诊断写到标准错误输出。管道已满或关闭、套接字处于阻塞模式、
流归 Worker 所有时，SDK 可能丢弃这条诊断。请检查 SDK 状态和显式关闭结果，确认清理情况。

## 可用性与任务归属

| 模式 | 服务缺席或连接丢失 | 明确错误或拒绝 |
| --- | --- | --- |
| `required` | 拒绝操作 | 保留错误或拒绝 |
| `native_fallback` | 有界检测后返回中性 AW 回调 | 保留错误或拒绝 |

- **超时边界**。生命周期 RPC 默认超时为 1000 ms。`LanguageSource.create()` 为注册（`register_sdk`）和
  打开任务 Scope（`open_scope`）分别提供 5000 ms 的默认超时。Service 在这两个阶段都会发现 Provider。
  显式指定的 `timeoutMs` 适用于所有生命周期 RPC。
  回调 RPC 至少覆盖准入事件预算加 1000 ms 传输余量。Service 在有序步骤间共享同一事件截止时间。
- **失联与恢复**：首次传输故障使当前连接退役。`native_fallback` 下活动任务固定为回退，后续回调立即返回；
  `required` 下活动任务保持失败，恢复前拒绝新受保护任务。两种模式的后台重连均重试传输不可用，
  但遇到明确协议或配置错误即停止。恢复时重新登记并确认 Ready，仅作用于新任务。AW 从不重放回调、工具或结果未知的
  Provider 调用；已采纳的输入／结果改写继续保留。
- **取消与错误传播**：向 `instance.task({ signal })` 或 `task.invoke` 传入 `AbortSignal`，用户取消保留取消语义。
  协议不匹配、输入无效、配置拒绝与远端期限错误均保持报错。Qoder before Hook 失败拒绝工具；
  [Qoder 公开桥接](#按配置接入-qoder)按单次调用处理 post Hook 故障而不中断 Query（底层 `integration.failure` 暴露固定诊断）。
- **事件清理**：Service 仍可达时，失败或取消的回调 RPC 会先排空该事件再抛出错误。原生代码在有序步骤间提前结束时，
  调用 `await task.closeEvent(hook, originalPayload)`（即使调用方 signal 已取消，仍使用独立有界请求执行清理）。
  成功关闭后 Task 保持可用，且阻止迟到步骤重开该事件。

## 在工具执行线程上标记派发身份

运行时提供同步线程写入函数并负责确认策略就绪时，使用 `SessionCarrier`。每个写入函数复用一个实例。
首次访问私有数据前，确认策略已生效且 SDK Task 已获确认。使用可信派发携带的会话 ID 和代次。
任务恢复时沿用原代次。写入函数须核对 SDK 实例并拒绝过期代次。

示例中的文件读取函数由应用提供，在调用线程上同步执行。`publish` 接收只读身份。
Python 字段为 `instance_id`、`session_id`、`session_epoch`，Node.js 字段为
`instanceId`、`sessionId`、`sessionEpoch`。将身份写入当前线程。收到 `None` 或 `null` 时清除标记。
仅在写入成功后返回 `true`（Python 使用 `True`）。拒绝写入时保留原状态。

```python
from aw_sdk.session_carrier import SessionCarrier

carrier = SessionCarrier(publish)
result = carrier.run_tool_sync(task, session_id, epoch, read_file)
```

```js
import { SessionCarrier } from "@anolisa/aw-sdk/tid-carrier";

const carrier = new SessionCarrier(publish);
const result = carrier.runToolSync(task, sessionId, epoch, readFileSync);
```

在运行时管理的线程上调用同步工具。若任务由其他线程执行，在实际工作线程内调用载体。
工具返回或抛出异常时，SDK 恢复上一层标记。恢复失败时立即停用该 Worker，防止其他任务复用该线程。
异步调度、生成器和 Node.js 的 `fs.promises` 需在此边界之外处理。
若工具返回异步可迭代对象，SDK 会在读取前抛出 `tid_carrier_unsupported_tool` 错误。

此路径无需 Slot 注册表或策略 RPC。应用提供写入函数，并单独验证防护效果。
使用现有 Linux 数组 ABI 时，参见 [TidCarrier](../providers/sec-core.md)。

### 在 Node.js 异步回调间传递身份

每个事件循环使用一个 `AsyncSessionCarrier`。提供同步且不会重入的写入函数。
在返回的 Promise 完成前，保持已确认的 SDK Task 有效。使用可信派发提供的原始 `sessionKey`。
为每个会话生命周期分配唯一键。同名会话重建时使用新键。排队任务保留原键。
键必须为非空白字符串，UTF-8 编码不超过 256 字节，且不含控制字符。载体保留键的原值。

写入函数收到冻结的 `{ instanceId, sessionKey }` 时发布标记，收到 `null` 时清除标记。
每次写入成功后返回 `true`。让工具返回一个原生 Promise，覆盖本次调用的全部异步工作。

```js
import { AsyncSessionCarrier } from "@anolisa/aw-sdk/tid-carrier";
import { readFile } from "node:fs/promises";

const carrier = new AsyncSessionCarrier(publish);
const data = await carrier.runTool(task, sessionKey, () => readFile(path));
```

多次或并发调用工具时，只需绑定一次可信的会话键。每次 `binding.run` 都使用原 Task 和连接。
任一项更换后，在新准入完成后重新绑定。下例依次读取 `paths` 中的文件。
`signal` 与创建 Task 时传给 `instance.task({ signal })` 的信号相同。

```js
const binding = carrier.bindSession(task, sessionKey);
try {
  for (const path of paths) {
    await binding.run(() => readFile(path, { signal }));
  }
} finally {
  binding.close();
}
```

默认情况下，调用 `binding.close()` 后，`AsyncSessionCarrier` 允许已接收的调用完成。
新调用会报 `tid_carrier_closed`。在已接收的调用全部结束前，保持 Task 有效。

可选 Sight 写入器使用 `revokeOnClose: true`。也可以用
`new AsyncSessionCarrier(publish, { revokeOnClose: true })` 选择此行为。
关闭绑定后，新调用和已绑定回调的入口立即报 `tid_carrier_session_unacknowledged`。
在途调用恢复时，载体停止发布该键。原本会成功的在途调用在结束时报同一个错误。
普通 Promise 后续代码仍可在没有标记的情况下执行。用 `bindCallback` 绑定每个受保护的入口。
如需取消在途操作，将 Task 的取消信号传给各工具。工具另有取消信号时，用 `AbortSignal.any` 合并。
在实际访问资源时独立执行权限检查。

Node 创建异步资源时，载体记录当前派发。进入回调时，载体发布该身份。
每次返回时恢复先前的标记，同一资源嵌套调用时逐层恢复。在派发外创建的异步资源按空标记执行。
操作完成后，脱离该操作的任务失去这份身份。为后台操作单独申请执行周期。
在每个 Worker 中创建独立载体。避免在同一线程混用多个写入函数。

共享 EventEmitter 在发送方的上下文中调用监听器。如果监听器属于注册它的派发，
在 `runTool` 或 `binding.run` 内调用 `carrier.bindCallback(onMessage)`。用返回的函数注册和移除监听器。
下例中，`emitter` 是共享事件源，`onMessage` 处理事件，`drain()` 等待本次派发的全部工作完成。

```js
await carrier.runTool(task, sessionKey, async () => {
  const listener = carrier.bindCallback(onMessage);
  emitter.on("message", listener);
  try {
    await drain();
  } finally {
    emitter.off("message", listener);
  }
});
```

绑定函数在入口核验原 Task 并发布捕获的键，在监听器返回或抛出异常时恢复发送方标记。
绑定失效或发布失败时，绑定函数在进入监听器前同步抛出异常。请在调用点处理异常。
绑定监听器无法延长派发周期。若敏感操作需要入口检查，请在 `await` 后通过绑定函数执行各项操作。

入口写入失败时，工具不会执行。后续写入失败时，载体停止接受新任务，当前调用无法成功返回。
如果工具和标记恢复同时失败，`runTool` 报告 `tid_carrier_publication_failed`，并在 `cause` 中保留工具异常。
钩子失败后回调仍可能执行。停止新派发并停用受影响的工作线程。禁止重试效果未知的操作。
强制隔离需要独立的执行端防护。

#### 可选的 libuv 文件线程池实验

SDK 包含 `examples/libuv`。JavaScript 发布只覆盖调用线程。可选的启动器示例将 v3 摘要传给文件工作线程。
验证环境为 Linux x86-64、原版 Node 24.14.0 和 libuv 1.51.0。
使用 libbpf 1.2.2 在具备 BPF 原子操作的 5.10.134 内核和 6.6 内核上通过冒烟测试。
请核验每个目标内核和 Node 构建。

在初始 PID 命名空间中使用可信启动器和 libbpf 1.2 或更高版本。
内核须支持 PID 命名空间辅助函数和 64 位 BPF 原子比较交换。
提供私有、可写、可映射的 BPF 数组，共 1024 行，每行 64 字节。
核验 AgentSight v3 交付信息。让匹配的写入函数使用同一张表。仅检查布局无法确认摘要格式。
首次执行受保护操作前，确认派发键对应的策略已就绪。默认的 `createSessionWriter` 使用另一种布局。

1. 核对 Node 构建和私有符号 `uv__work_submit`、`uv__fs_work`、`uv__fs_done`。
   验证该构建的参数布局与文件调度路径。核验程序对象和表的归属。
2. 在 exec 前暂停新建的子进程。将 `aw_uv_attachment` 初始化为零。
   调用 `attach.h` 中的 `aw_uv_attach`，传入宿主机子进程 PID、已核验的 Node FD、表 FD 和程序对象路径。
   加载或挂载失败时，保持启动门关闭并停止子进程。成功后执行同一个二进制文件。
   保持挂接至子进程退出。仅启动器持有 BPF 权限。
3. 完成受控文件操作后调用 `aw_uv_read`。确认错误数为零，进入和清理计数相同且大于零。
   排空时提交数应等于进入数加取消数。子进程退出后调用 `aw_uv_detach`。
   对于不支持的构建、槽位冲突或覆盖未确认的情况，拒绝受保护任务准入。

探针跟踪文件线程池提交，回收已取消的请求。探针无法阻止系统调用。
其他线程池、io_uring 和子进程不在覆盖范围内。在隔离主机上执行特权冒烟测试前，先审查源码。
进入 `examples/libuv` 的私有副本，将 `NODE_BIN` 设为已核验的 Node 绝对路径。
在每个目标内核上运行 `--check`。它加载实际的探针程序，检查内核能力和启动器权限。
预期输出 `libuv session profile loaded without attaching probes`。
再运行 Node 测试，确认挂载和文件线程池执行，预期输出 `libuv session smoke passed`。

如果验证器对 `enter_file` 报告 `BPF_STX uses reserved fields`，
请检查内核是否支持 `BPF_CMPXCHG`。仅凭内核版本号无法确认是否回移了该能力。
检查失败时保持此路径关闭。SDK 写入函数和探针必须以原子操作认领表行。

```sh
clang -g -O2 -target bpf -mcpu=v3 -D__TARGET_ARCH_x86 -c session.bpf.c -o session.bpf.o
cc -Wall -Werror -O2 smoke.c -lbpf -o smoke
timeout 15s sudo ./smoke --check
timeout 15s sudo ./smoke "$NODE_BIN"
```

## 协作式 attach 与 detach

应用调用 `instance.listen()` 即可发布 SDK 监听，可在 AW 启动前运行。后台控制只能在 `start()` 与
`listen()` 中二选一，切换前先等待 `await instance.stop()`。传入 `instance.listen({ automatic: true })`
可同时开启自动登记与 CLI 控制；启动监听前仍可显式调用 `connect()`。

> [!NOTE]
> 应用的 `AW_SOCKET` 使用语义端点 `io.sock`（部署 Descriptor 自动选用）；下列管理命令连接控制端点 `aw.sock`。

1. 以同一 Linux 用户列出已发现的 SDK 实例，记下准确的 `application_id`：

```bash
AW_MANAGEMENT_SOCKET=/absolute/private/aw.sock
aw instance list --socket "$AW_MANAGEMENT_SOCKET"
```

2. 按需挂接或断开目标实例：

```bash
AW_SDK_INSTANCE=application_id_from_list
aw connect --socket "$AW_MANAGEMENT_SOCKET" --sdk-instance "$AW_SDK_INSTANCE"
aw disconnect --socket "$AW_MANAGEMENT_SOCKET" --sdk-instance "$AW_SDK_INSTANCE"
```

3. 确认命令输出 `completed`（表示应用已确认 Ready 或已释放空闲登记）。

### 协作控制规则与故障排查

| 现象／条件 | 行为与处理动作 |
| --- | --- |
| 执行 `disconnect` 时存在活动任务 | 返回 `sdk_control_busy`。等待活动任务结束后再重试 `aw disconnect`。 |
| CLI 超时（`--timeout-ms`，默认 5000，范围 100–30000）或中断 | 确认结果未知。先用 `aw instance list`（或 `aw service status`）检查状态再继续操作；过期请求不会被迟到 Ready 激活。 |
| Service 确认当前注册已终止 | 已启用挂接的 SDK 监听器会重新注册并为新任务确认 Ready。原任务保持失败或回退状态。 |
| Service 重启 | 发现 ID 会变化。重新运行 `aw instance list` 后再选择实例。 |
| 同一 PID 内存在两个 SDK 实例 | 各实例拥有独立 `application_id`，改用 `--sdk-instance` 代替 `--sdk-pid`。 |
| 实例已被显式断开 | 即使 Service 恢复也保持未接入，直到再次 `aw connect`。原生应用与 Service 继续运行。 |
| 安全边界 | 未启用 SDK 监听的进程无法被挂接。私有 socket 仅接受 Service 同用户连接，核验 PID 与启动时间，无法远程修改可用性模式或安装 Hook。 |

调用 `await instance.stop()` 撤下发现记录并停止轮询；调用 `await instance.close()` 同时释放持有的任务与登记。

## 已验证范围

- **Qoder 公开 Hook**：接线使用 `UserPromptSubmit`、`PreToolUse`、`PostToolUse` 和 `PostToolUseFailure`，
  保留原有 Hook 分组并追加 AW 回调。Worker 可能并发调度分组，原生观察 Hook 仍可能看到原始结果；若其他 Hook
  也替换输出，需验收组合效果。命中 Before 策略的工具上，公开桥接会拒绝应用 `PreToolUse` 返回的 `updatedInput`；
  原生权限处理仍可能在 Hook 之后修改参数。
- **固定版本验收**：SDK 1.0.56 / Worker 1.1.78 验收覆盖真实 Bash 执行、原生 Hook 共存、Query 中途 AW 退出与新任务恢复、
  恰好一次工具副作用、AW 与原生拒绝零副作用，以及替换后的 Bash 结果交付给 WarmQuery 与下一轮模型（同时原生 Post Hook
  看到原始输出）。包顶层不导入 Qoder，不访问私有 binding 文件。其他版本按能力协商并需针对对应版本单独验收。
- **范围边界**：常驻 `aw run` 路径保留托管 MCP、私有凭据与固定 Worker 接点，公开 Hook SDK 暂不提供这些接点，
  原生 MCP 配置继续留在应用选项中。Skill 检查依赖标准 Adapter resolver 与原生 Query 接口。输入改写与 Skill／MCP
  组合须单独完成原生验收后再上线。

归属与线缆合同见 [SDK 协议](../../../../../src/aw/docs/design/zh/runtime/native-sdk.md)；
受管入口见 [Qoder 指南](../agents/qoder-sdk.md)。
