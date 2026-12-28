# Codex CLI

[English](../../../en/aw/agents/codex.md)

本指南说明如何在 AW 下运行本地 Codex CLI（已验证基线 `0.163.0` 与 `0.166.0`），涵盖 `UserPromptSubmit`、
`PreToolUse` 和 `PostToolUse` 命令 Hook、本地 Responses 网关与单次工具审批。Codex 保留原有模型配置与原生权限，
AW 在每个事件的单个命令 Hook 内按顺序执行已配置的 Provider 步骤。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管 TUI / `exec` / 普通 stdio `app-server` | `aw connect` + `aw run --agent codex` | 提示词、工具前、工具后（`replace_result`）、`compact.before`（`exec` 与 stdio `app-server`）；单次 `aw run` 上限 1,024 条关联 |
| 本地 Responses 网关（`0.166.0`） | `aw run` + `@anolisa/aw-sdk/codex-gateway` | 受控 stdio `app-server`、本地回环脱敏转发与预审查 Hook 信任 |
| 协作式 worker（`0.166.0`） | `@anolisa/aw-sdk/codex-worker` + `aw connect --sdk-pid` | 在 `initialize` 后延迟挂接；可选 `codex-gateway-approvals` 支持 `exec_command` 与 `apply_patch` 审批 |

## 使用 `sec-core` 快速上手

前提条件：

- 安装并登录 Codex，同时安装 `jq`。
- 将 [sec-core 示例](../../../../../src/aw/crates/aw-service/examples/aw.codex-security.yaml)
  复制为 `aw.yaml`，替换 Codex、`sec-core` Provider、CLI 以及运行中 `sec-core` socket 的绝对路径。

1. 在 Codex `0.166.0` 上，输出替换或扣留需要静态直接工具模式模型目录。使用 `aw.yaml` 中的同一 Codex
   可执行文件运行：

```bash
catalog="${CODEX_HOME:-$HOME/.codex}/aw-direct-models.json"
codex debug models --bundled |
  jq -e '.models |= map(select((.tool_mode // "direct") == "direct")) | select(.models | length > 0)' > "$catalog" &&
  jq -nr --arg path "$(realpath "$catalog")" '"model_catalog_json = " + ($path | @json)'
```

2. 将输出的 `model_catalog_json` 行写入 `$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`）顶层
   （第一个 TOML 表之前），并在 `[features]` 中将 `code_mode = false` 与 `code_mode_only = false`。
3. 在 `aw.yaml` 所在目录校验配置、安装 Hook，在 Codex 内审查并信任三条 AW 命令定义，再通过 `aw run` 启动：

```bash
aw config validate --config aw.yaml
aw connect --config aw.yaml --agent codex
codex
# In Codex, run /hooks and trust the three exact AW command definitions; then exit.
aw run --config aw.yaml --agent codex
aw service status --config aw.yaml
aw service stop --config aw.yaml
```

4. 确认 `aw config validate` 输出 `configuration valid`，且 `aw run` 在核对 Hook 清单与信任后正常启动。

### 受管 Hook 安装、容量上限与行为规则

- **Hook 备份协调**：`aw connect` 写入 `CODEX_HOME/hooks.json`（保留已有 Hook 且不自动授予信任），
  并将被替换文件备份为 `hooks.json.aw-backup`。任何重装或重试前，先关闭原生 Hook 编辑器，合并 `hooks.json`
  与 `hooks.json.aw-backup` 中的手动编辑，将备份移出该保留路径后再重装并审查信任。直接启动 Codex 时 AW 命令保持休眠；
  `aw` 路径变化后需重装并重新审查信任。
- **准入入口**：仅支持本地 TUI、`codex exec` 与本地 `codex app-server` stdio（`app-server` 或 `--listen stdio://`），
  拒绝其他入口、远程监听和未知覆盖参数。命令行提示词须放在 Codex 的 `--` 之后
  （如 `aw run --config aw.yaml --agent codex -- -- "Check this project"`）；`--ephemeral` 等选项放在 `--` 之前。
- **上下文压缩（`compact.before`）**：`0.163.0` 与 `0.166.0` 的受管 `exec` 与本地 stdio `app-server` 支持
  `compact.before`（短策略 `best_effort` 或 `effects: [observe]` + `on_error: report`）。重跑 `aw connect`
  并信任新增的 `PreCompact` 命令。观察步骤仅收到会话、轮次、操作 ID 与触发方式（不含正文或路径），失败不阻止压缩。
  TUI 和网关 worker 暂不开放此事件。
- **普通 stdio `app-server` 与 1,024 条关联上限**：将 `argv` 设为 `[/absolute/path/to/codex, app-server]`，
  由客户端以 stdio 子进程方式启动 `aw run`。AW 会通过标记禁用 Codex 远程控制（`0.166.0`）。每次 `aw run`
  跨所有线程累计最多保留 **1,024 条事件关联**（每次工具 before+after 占 2 条，提示词 Hook 共用容量），
  耗尽报 `native_event_limit`（`block` 拒绝、`withhold_result` 扣留、`report` 继续）。在达限前的任务间隙关闭
  stdio 子进程、等待 `aw run` 退出后重启新实例即可轮换恢复容量（共享 Service 继续运行）。普通 stdio 直接透传 RPC，
  客户端须保持 `cwd` 与 `config.toml` 不变且不传 `thread/start.config` 覆盖；恢复、分叉与配置写入需受控 RPC 边界。
- **安全与结果替换**：`tool.before` 为 `required` 时，AW 在启动前拒绝其他原生 `PreToolUse` Hook，防止并行 Hook
  在检查后改写参数（非 `required` 时 AW 仅对原输入背书）。`scan_tool_output`（`pii.output_mode: replace_result`）
  将普通模型文本中检出的 PII 替换为固定提示。若替换失败，配置了 `withhold_result` 或未启用
  `best_effort` 的 `report` 步骤会返回 `AW result withheld`。
  若命中的结果缺少受支持的文本投影，`withhold_result` 步骤也会扣留结果。
  后续步骤无法解除扣留。若最后一步未匹配该工具，Codex 仍会收到最近一次检查通过的替换结果。
  `PostToolUse` 最多接收 4 MiB 以识别未命中工具并放行；
  命中结果仍限 1 MiB；无法识别或超 4 MiB 时暂扣。启用替换时拒绝 Code Mode 与其他 `PostToolUse` Hook。
  替换不覆盖 Code Mode、未触发 `PostToolUse` 的失败、策略前捕获、遥测、终端流式输出及原生 Hook 命令失败。
  详见[能力矩阵](../../../../user-guide/zh/aw/capabilities.md)与[原生矩阵](../../../../../src/aw/tests/native-matrix.json)。

## 本地 Responses 网关接入 Codex 0.166.0

使用同一源码修订构建的 AW 与 TypeScript SDK。在 AW 目标的 `argv` 中固定 Provider 选择器，
确保遗漏网关参数时在启动阶段即失败：

```yaml
argv: [/absolute/path/to/codex, app-server, --listen, "stdio://", -c, 'model_provider="gateway"']
```

1. 预热前创建私有 `CODEX_HOME` 与固定的规范工作目录 `cwd`，在 `config.toml` 写入经审查的沙箱、审批、Shell、
   工具与 MCP 配置，并隔离工具对 `CODEX_HOME`、工作目录配置层和网关的写权限。
2. 在部署镜像上审查 AW 命令定义，保存 `hooks/list.currentHash`（键名 `user_prompt_submit`、`pre_tool_use`、
   `post_tool_use`，启用时含 `session_start` / `stop`）。全新 HOME 中每个 AW Handler 位于第 0 组第 0 项时，
   将经 `realpath` 解析后的物理路径传给 `reviewedHookTrust(home, pins)` 追加到 `config.toml`，
   再运行 `aw connect --config aw.yaml --agent codex`（定义变更后需重新审查哈希）。
3. 启动带鉴权的本地回环 Responses 网关并用 `LOCAL_CODEX_GATEWAY_KEY` 传递密钥，移除控制器线程配置中的
   Bash MCP `PostToolUse` 声明，然后由客户端启动 AW：

```js
import { spawn } from "node:child_process";
import {
  gatewayArgs, reviewedHookTrust, forwardCodexResponses,
} from "@anolisa/aw-sdk/codex-gateway";

const gateway = { provider: "gateway", name: "Local Gateway", envKey: "LOCAL_CODEX_GATEWAY_KEY" };
const child = spawn(aw, [
  "run", "--config", awConfig, "--agent", "codex", "--", ...gatewayArgs(port, gateway),
], { cwd, env, stdio: ["pipe", "pipe", "pipe"] });
```

4. 在带鉴权的模型网关中，将 Responses 直转、Chat 转换与协议重试**全部**包进 `forwardCodexResponses`：

```js
return forwardCodexResponses(payload, text => redactor.text(text), (checked, counts) => {
  recordCredentialScan(counts);
  return forwardToConfiguredModel(checked);
});
```

网关合同规则：

- `gatewayArgs` 固定 Provider ID（`[a-z][a-z0-9_-]{0,63}`，匹配 `model_provider`）、非空显示名（无引号或控制字符）、
  `http://127.0.0.1:PORT/v1`、密钥环境变量（`[A-Z][A-Z0-9_]{0,63}`，排除 `HOME`/`PATH` 及 `LD_*`/`CODEX_*`/`AW_*`/`PYTHON*`/`NODE_*`）、
  Responses 协议并关闭 WebSocket。
- RPC 入口仅接受 `initialize`、`initialized`、`thread/start`、纯文本 `turn/start`（限本 worker 线程）与 `turn/interrupt`，
  拒绝恢复、分叉、动态工具、远端环境、注入 Hook 与配置写入。工作目录变更时新建 worker。
- `forwardCodexResponses` 脱敏字符串工具结果与 `input_text` 块（返回 `scanned`/`changed` 计数）。默认遇 `input_image`
  中止转发，传入 `{ allowImageOutput: true }` 可在校验字段、base64 与 PNG/JPEG/WebP 签名后原样转发。
  可选 `id`/`call_id` 须为字符串，`status` 须为 `in_progress`/`completed`/`incomplete`。远程 URL、文件引用、
  未知块／字段、间接会话或脱敏失败均中止转发并返回错误。AW Provider 在网关脱敏前看到原文；shell `aggregatedOutput`、
  MCP `item/completed.result`、转录与通知消费者需单独保护。AW 输入检查为 `required` 时拒绝并行凭证 `PreToolUse`。

### 在发送前检查 Responses

网关能控制每次 Responses POST 时，可使用 `createCodexResponsesSender`。
默认 CLI 和网关 worker 配置不提供此检查。单独配置
[SDK 模型策略](../deployment/native-sdk.md#在模型发送前检查每次尝试)，设置 `availability: "required"`。
将 SDK 会话 ID 绑定到已认证的 Codex 线程 ID。拒绝无法确认线程和任务归属的请求。

在重试循环前创建发送器。仅在已知时传入原生 `turnId`。
在 `payload` 中提供最终模型和显式输入。使用选定的 Responses 地址和当前取消信号发送请求。

```js
import { createCodexResponsesSender } from "@anolisa/aw-sdk/codex-gateway";

const send = createCodexResponsesSender(session, { turnId, signal });
const attempt = (payload, url, threadId) => send(
  payload, text => redactor.text(text),
  body => fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body, redirect: "error", signal,
  }),
  { threadId },
);
```

每次重试或切换备用模型时调用 `attempt`。工具续轮需创建新发送器。
发送器先执行现有凭据过滤，再将结果序列化一次，以 `api: "responses"` 调用
`beforeModelRequest`。只有已检查且返回 `continue` 时，才会发送同一份 UTF-8 字符串。
凭据过滤或检查失败会终止该发送器。策略显式拒绝时，发送器会终止并抛出
`@anolisa/aw-sdk/sources` 导出的 `SourceDenied`。关闭传输层的自动重试和协议转换。
此检查不覆盖 CLI 直连和其他上游路径。

## 在 app-server 初始化后挂接

使用独立 Node 进程，沿用私有 `CODEX_HOME`、已审查 Hook 定义（即使仅配置生命周期策略，也须审查两个工具 Hook；
启用 `SessionStart`/`Stop` 时一并审查）、固定 `argv` 与带鉴权的 Responses 网关。

1. 在应用自有目录中编译 `codex-gateway-hooks` 描述符：

```sh
umask 077
aw config descriptor --config "$PWD/aw.yaml" --agent codex --profile codex-gateway-hooks > deployment.json
```

2. 在 `CODEX_HOME/config.toml` 的 `[shell_environment_policy]` 中设置 `inherit = "none"`，关闭 shell profile
   加载并从 `set` 中排除 `AW_CODEX_*`，避免原生命令继承 Hook 凭据。策略含结果替换或扣留时，关闭两个 Code Mode
   标志并通过 `modelCatalogFile` 提供直接工具模型目录（仅观察且 `on_error: report` 时可省略）。
3. 启动协作 worker，并将 app-server 客户端连到其 `stdin`/`stdout`：

```js
import { startCodexWorker } from "@anolisa/aw-sdk/codex-worker";

const worker = await startCodexWorker({
  configFile, descriptorFile, executable: codexPath, awExecutable: awPath,
  modelCatalogFile: directModelCatalogPath,
  port, gateway: { provider: "gateway", name: "Local Gateway", envKey: "LOCAL_GATEWAY_KEY" },
  attachTimeoutMs: 5000,
});
process.once("SIGTERM", () => { void worker.close(); });
await worker.done;
```

4. 发送 `initialize` 和 `initialized`（可在 AW 启动前完成），再使用 **Node 进程 PID** 挂接（外部 Service 需先启动）：

```sh
aw connect --config aw.yaml --sdk-pid "$WORKER_PID"
```

5. 记下返回的 `application_id`，空闲时用于断开：

```sh
aw disconnect --config aw.yaml --sdk-instance "$APPLICATION_ID"
```

协作 worker 规则：

- **任务归属与轮换**：已挂接线程从 `thread/start` 到首次 `turn/completed` 占用 Task（停在首轮前会使 `aw disconnect`
  返回忙）。AW 策略修订更新后须新建线程；累计创建 **1,024 个线程** 后更换 worker（每轮事件预算随 Scope 释放）。
  关闭客户端 `stdin` 或等待 `worker.close()` 回收 `app-server`。
- **大帧与失联安全**：`PreToolUse` 最多读取 4 MiB 识别工具（已准入轮次的无关工具即便超 1 MiB 或含 JS 失真数值仍可放行；
  命中检查／审批须精确参数且 `<= 1 MiB`；超 4 MiB 或未知身份本地拒绝）。断开后，具备已验证直接目录和独占可信 `PreToolUse`
  的 worker 可继续对话：未取得策略的轮次拒绝工具；已准入轮次沿用选择器（已验独占 `PostToolUse` 时，仅后置规则放行执行并暂扣未检结果；
  必需前置／输入／审批检查继续生效）。重连后发起新轮次即可恢复，AW 不重试工具。

## 单次工具审批

`codex-gateway-approvals` 覆盖 `0.166.0` 协作 stdio worker 上的 `exec_command` 与自由文本 `apply_patch`
（要求带鉴权的 Responses 网关与 worker 同进程运行）。TUI、`exec` 和独立 `app-server` 保持原生审批。

1. 在 `aw.yaml` 中启用 `permission.request` 接管原生审批，和／或在 `tool.before` 添加声明
   `effects: [ask]` 的 Provider（为各事件设 `approval_timeout_ms`；策略审批与后续原生审批各自独立确认），
   并校验配置：

```sh
aw config validate --config aw.yaml
```

2. 确认 `aw.yaml` 不再改动后，用 `--profile codex-gateway-approvals` 编译只读 `0400` 描述符：

```sh
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config "$PWD/aw.yaml" --agent codex \
    --profile codex-gateway-approvals > "$staged"
  install -m 0400 "$staged" deployment.json
)
```

3. 使用这套匹配的配置和描述符启动 worker，将 `onApprovalRequested` 传给 `startCodexWorker`，
   在 Responses 处理函数中缓存完整模型工具调用，仅发布 `worker.gateToolCall` 返回的对象
   （拒绝时丢弃；保留出站脱敏检查）：

```js
const worker = await startCodexWorker({
  ...workerOptions,
  onApprovalRequested: (request, signal) => displaySingleUsePrompt(request, signal),
});

// 在已认证的 Responses 处理函数中收齐工具调用，使用当前 Codex 请求的元数据。
const { thread_id, turn_id } = request.client_metadata;
const checked = await worker.gateToolCall(thread_id, turn_id, completeItem);
await publishToolItem(checked);
```

审批界面合同：

- 展示调用 ID、有效 `cwd` 与 `rawInputJson` 原文（Bash 保留 Responses `arguments` 原文及空白，Provider 读取
  `tool.input.cmd`；补丁为 `{"command": patchText}`）。重复键（含 Unicode 转义解码同名）、无法无损表示的数值、
  超时、未知调用或超范围权限均阻断执行。
- Bash 准入参数：`cmd`、等于工作目录的可选 `workdir`、整数 `yield_time_ms` 与 `max_output_tokens`、
  `justification` 以及 `sandbox_permissions`（`use_default` 或 `require_escalated`）。命令审批还会核对原生
  shell 调用并通过 `toolCall.requestedPermissions.commandExecution` 展示（完整命令上限 512 字符）。
- 回调返回 `allow_once`、`reject_once` 或 `cancelled`（分别对应原生 `accept`、`decline`、`cancel`）。
  原生拒绝仍生效；`post_permission` 保持 `false`。
