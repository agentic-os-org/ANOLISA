# OpenClaw

[English](../../../en/aw/agents/openclaw.md)

本指南说明如何在 AW 下运行 OpenClaw `2026.9.6`（已验证基线），涵盖受管前台启动、启动桥接策略热更新，以及由应用启动和管理的
Gateway `exec` 单次审批。先按[接入教程](../integration.md)构建 AW，再从 `src/aw` 运行源码示例。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管前台 Gateway | `aw run --agent openclaw` | `input.submit`、`tool.before`、`tool.after`（`replace_result`）、`compact.before`、实验性 `security.violation` |
| 原生启动 + 空闲更新策略 | `aw instance setup` + `aw update` | 单次运行（`before_agent_run` 到 `agent_end`）固定策略，空闲时增删工具步骤 |
| 由应用管理的 Gateway `exec` 审批 | `@anolisa/aw-sdk-openclaw`（`openclaw-exec-approvals`） | `native:openclaw:exec` 交互式单次 `ask` 审批 |

### 上下文压缩（`compact.before`）

经构建核验的 `2026.9.6` Gateway 在固定策略下支持内嵌客户端直接压缩的 `compact.before`，在客户端选出首个非空历史或轮次前缀后、
摘要扩展运行前通知观察者。

- 思考级别降级与备用模型重试沿用同一次请求，只通知一次；同一会话中的独立压缩请求各有独立 ID。
- 手动请求报 `manual`；预算、溢出与超时恢复报 `automatic`，并在可用时将原始运行 ID 写入 `turn_id`
  （`manual`、缺失运行 ID 或 `unknown` 时省略 `turn_id`）。
- 客户端在事件预算内等待观察者返回，仅发送元数据。空选段、服务端压缩、原生 CLI 后端与动态重载策略不在范围内。
  Gateway 较早的 `before_compaction` 通知本身无法确认已选出待压缩历史。

## 用户提交

在经构建核验的 OpenClaw `2026.9.6` 前台 Gateway 上，通过布尔 Hook 或 Provider 配置 `input.submit`
即可观察或阻断 `before_agent_run` 收到的用户输入文本。

- AW 检查原生用户触发的提示词，并在模型派发前将其绑定到会话 ID 与 run ID。
- 备用模型使用完全相同文本（含固定运行时的标准重试前缀）重试时沿用该决定；其他文本变化会阻断重试。
- 定时任务与心跳跳过 `input.submit`。被阻断的运行返回 Gateway 原生错误。
- 私有覆盖层仅向 AW 插件授予会话访问权，插件只转发提示词与身份。历史、系统提示词、附件及其他回调入口不在范围内。
  reloadable 模式拒绝 `input.submit`。

## 启动 OpenClaw

前提条件：

- 单独安装 OpenClaw（`2026.9.6` 为已验证基线；其他版本会记录版本号并同样要求原生插件注册和 Gateway 就绪回执）。
- 准备好已有的原生 JSON 配置文件和绝对路径 state 目录；若 `openclaw` 不在 `PATH` 中，将 `argv` 设为绝对路径。
- 确保没有冲突的 Gateway 占用该 state 目录（AW 拒绝所有权冲突且不接管已运行实例）。AW 对受管 Gateway 禁用 Node 编译缓存以稳定就绪 PID，
  自定义包装脚本必须 `exec` Gateway。

1. 在 `src/aw` 运行 [OpenClaw 中性示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.openclaw.yaml)：

```bash
target/debug/aw run --config crates/aw-service/examples/aw.openclaw.yaml --agent openclaw \
  --native-settings /absolute/openclaw.json --native-state-dir /absolute/openclaw-state
```

2. 确认 Gateway 启动回调完成后 AW 报告原生 Hook 就绪（该状态与 Service 可用性分开上报）。

运行规则：

- AW 生成私有配置覆盖层，保留 state 目录中的原有认证与会话。
- 每个 AW 步骤注册为一个原生插件 handler：OpenClaw 按原生优先级串行执行 before、并发执行 after，并保留其他插件优先级。
- 事件预算须在 `1..12,000 ms` 之间。被阻断的尝试也可能带错触发 after 回调，因此 after 不代表执行成功。
- 覆盖范围限新 Gateway 内的 Agent 工具执行，operator `tools.invoke` 不是完整前后接入入口。
- 中性示例不安装安全策略；可跨受支持适配器复用同一份 `aw-provider/v1alpha2` 策略，同时遵循各框架的 Hook 输出格式与事件覆盖。

## 工具结果替换

AW 通过 OpenClaw 工具结果中间件应用 `tool.after` 替换，支持纯字符串或单个文本块正文。对 `exec`（含别名 `bash`），
当 `details.aggregated` 与 `content[0].text` 完全一致时，AW 同步更新两处文本；两者不一致时保留 `details.aggregated`，
且 Provider 仍会检查该字段。同步替换已在 OpenClaw `2026.9.6` 与 Node `24.16.0` 前台 Gateway 上验证。

## 工具结果最终检查

实验性 `security.violation`（`observe` 与 `block`）支持 OpenClaw `2026.9.5`、`2026.9.6`、`2026.9.7` 精确构建（Node `24.16.0`）。

> [!IMPORTANT]
> 部署前务必针对实际安装包运行[原生验收夹具](../../../../../src/aw/docs/design/zh/js-final-gate-compatibility.md)。

前提条件：

- 使用受管前台 Gateway（`aw run`），显式将主模型 Provider 设为 `openai-completions`，不配置模型 fallback，策略使用 `on_error: block`。
- 原生包文件保持不变；仅配置最终事件时，启动器才会装配私有 preload。

行为与排除范围：

- AW 校验并插桩 stream resolver，仅准入原生 `boundary-aware:openai-completions` 策略（Provider stream 覆盖与自定义会话 stream 在发送前被拒绝）。
- 缺少原生工具身份的记录（`bashExecution`、自定义消息、分支与压缩摘要）在转换前停止投影。
- 最终检查读取结果中间件、上下文转换与 payload Hook 之后的序列化文本（`2026.9.7` 还会等待原生请求编码）。策略拒绝、异常、超时或身份不符均扣留工具文本，
  其他请求字段变化会停止模型请求（已执行的工具副作用保留）。
- 会话结束或请求取消会终止活动回调、跳过后续步骤并显式关闭未完成的最终事件。
- 未知构建、其他模型 API、reloadable 策略、多模态结果以及嵌套／后台交付均不在范围内。移除 `security.violation` 并重启 Gateway 即可恢复常规 Hook 行为。

## 准备原生启动并更新策略

对于已验证的 OpenClaw `2026.9.6` 前台 Gateway，可在专用目录安装一次启动桥接，在专用终端启动 Gateway 并在空闲时更新策略。
请确保 `aw.yaml` 中的 Gateway 参数与原生命令一致。

1. 生成启动引导文件，在专用终端中导出环境变量并启动 Gateway：

```bash
aw instance setup --config /absolute/aw.yaml --agent openclaw \
  --directory /absolute/aw-openclaw-startup \
  --native-settings /absolute/openclaw.json \
  --native-state-dir /absolute/openclaw-state > openclaw-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("openclaw-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
export NODE_OPTIONS="$(python3 -c 'import json; print(json.load(open("openclaw-startup.json"))["environment"]["NODE_OPTIONS"])')"
openclaw gateway run
```

   预加载模块在原生启动前准备绑定，插件在 `gateway_start` 确认就绪。私有覆盖层仅向 AW 插件授予会话 Hook 访问权以登记运行占用
   （不导出会话正文），原生配置保持不变。

2. 在另一终端中，于 Gateway 空闲时应用新策略：

```bash
aw update --config /absolute/aw.yaml --agent openclaw
```

### 动态桥接规则与限制

- **单次运行锁定策略**：从 `before_agent_run` 到工具回调完成且 `agent_end` 成功期间策略固定不变。
  运行间隙可为两个工具事件增删步骤（支持从空策略起步）。未获准入的工具调用会被阻断；`tools.invoke` 不在此受管入口内。
- **更新门禁占用**：缺失完成回调、原生取消、活动运行 ID 重复或清理不确定都会让更新保持忙碌，须重启 Gateway 后恢复管理。
- **4,096 次运行上限**：桥接保留已完成运行 ID 以拦截延迟回调和 ID 复用，每个 binding 最多接纳 4,096 个不同运行（含活动与已完成）。
  达到上限后阻断新运行，重启 Gateway 建立新 binding 即可继续。
- **执行顺序与预算**：前置步骤串行执行；普通后置观察并发执行；存在结果替换时替换步骤在先前观察完成后执行。
  被拒工具的原生完成回调仍会审计。事件预算上限为 `12,000 ms`。
- **停用清理**：退出 Gateway 与专用终端，删除 `aw instance setup` 列出的启动文件。已运行的 Gateway 需重启后该配置才生效。

## Gateway exec 单次审批

当应用自行启动和管理 Linux 上的 OpenClaw `2026.9.6` 前台 Gateway（Node `24.16.0`、固定版本 npm 安装、原生 OpenAI Completions
传输与本地 Gateway exec 执行器）时，可选用 `openclaw-exec-approvals`，允许 `tool.before` Provider 对
`native:openclaw:exec` 返回 `ask`。支持的模型参数为 `command`，以及可选的 `workdir` 和 `timeoutSeconds`。

前提条件：

- 安装版本匹配的 `@anolisa/aw-sdk` 与 `@anolisa/aw-sdk-openclaw`。
- 在 `aw.yaml` 中设置绝对路径的 Service endpoint 或状态目录，将 `tool.before` 限定在
  `match.tools: ["native:openclaw:exec"]`，配置 `approval_timeout_ms`、声明 `ask` 效果的 Provider，
  并为每步设 `on_error: block`。`aw.yaml` 中的 Agent 命令须与实际 Node 二进制、原生入口和 Gateway 参数一致。

1. 指定与 `aw.yaml` 一致的私有状态目录启动 AW Service：

```bash
aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state
```

2. 输出审批插件绝对目录，将其加入原生配置的 `plugins.load.paths`，把 `aw-native-hooks` 加入 `plugins.allow`
   并启用对应条目（每个 Gateway 只加载一份该 ID 插件）：

```sh
node --input-type=module -e 'import {openClawApprovalPluginDirectory as dir} from "@anolisa/aw-sdk-openclaw"; console.log(dir)'
```

3. 创建应用预加载文件（如 `approval-app.mjs`）。`showApprovalDialog` 须展示会话、工具名、原生调用 ID、
   绝对执行目录与 `request.toolCall.rawInputJson` 原文，返回 `allow_once`、`reject_once` 或 `cancelled`，
   并在取消信号触发时关闭弹窗：

```js
import { installOpenClawExecApprovals } from "@anolisa/aw-sdk-openclaw";
import { showApprovalDialog } from "./approval-ui.mjs";

await installOpenClawExecApprovals({
  configFile: "/absolute/aw.yaml",
  onApprovalRequested: showApprovalDialog,
});
```

4. 在加载 OpenClaw 前通过 `--import` 加载预加载文件并启动 Gateway：

```sh
OPENCLAW_NO_RESPAWN=1 NODE_DISABLE_COMPILE_CACHE=1 \
  node --import /absolute/approval-app.mjs /absolute/node_modules/openclaw/openclaw.mjs gateway run
```

### 审批绑定与停用

- **执行前双重绑定核验**：展示弹窗前，Gateway 将原生调用对象与模型输入原文及解析后的工作目录绑定
  （构建指纹不符、目录未核实或 JS 解析造成数值失真均终止调用）。原生 Hook 与参数定稿后，执行器单次消费放行决定并再次核对参数与目录。
  子进程启动时（含延迟宿主审批后），Linux 启动器与 IPC spawn broker 均核对目录路径、设备号与 inode，
  并通过 procfs 目录描述符设置子进程工作目录。需要额外 service-child relay 的 Gateway 模式会拒绝调用。
- **原生策略共存**：插件否决、`requireApproval`、宿主 exec 策略与 `exec.approval.resolve` 返回 `deny`
  在 AW 放行后仍可阻止执行。原生审批 RPC 不含模型原文参数，故此 Profile 不暴露 `permission.request` 且声明
  `post_permission: false`。常规 Gateway、`tools.invoke` 与无人值守 `aw run` 不支持此审批展示入口。
- **停用**：停止 Gateway，移除审批预加载和对应插件配置，再按原配置重启。
