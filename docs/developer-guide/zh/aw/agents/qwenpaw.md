# QwenPaw

[English](../../../en/aw/agents/qwenpaw.md)

本指南说明如何将 QwenPaw（已验证基线 `2.2.2.post1` 与 AgentScope `2.0.10`）通过受管启动（`aw run`）、
原生命令启动（`aw instance setup`）或宿主单次审批（`QwenPawApprovalPlugin`）接入 AW。
如需应用原生启动并显式选择 `native_fallback` 或延迟 `AfterOnlyPlugin`，见 [Python SDK](../deployment/python-sdk.md)。
先按[接入教程](../integration.md)构建 AW，再从 `src/aw` 运行源码示例。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管常驻 App | `QWENPAW_WORKING_DIR=... aw run --agent qwenpaw` | 常驻 Scope、`input.submit`、`tool.before`、`tool.after`（`replace_result`、`withhold_result`）、`check_skill`、`compact.before`、私有执行租约、空闲 `aw update` |
| 原生 App 启动 + 空闲更新 | `aw instance setup --agent qwenpaw` + `qwenpaw app` | 保留原启动命令；`.pth` 引导；空闲 `aw update` |
| 单次工具审批 | `aw_sdk_qwenpaw.QwenPawApprovalPlugin`（`qwenpaw-tool-approvals`） | 互不重叠的 `permission.request`（MCP Driver）与 `tool.before` `ask`（Toolkit）审批 |

## 启动 QwenPaw

前提条件：

- 安装 QwenPaw 及其兼容依赖，并通过 QwenPaw 初始化模型配置。
- 将 `QWENPAW_WORKING_DIR` 指向已初始化的绝对目录。
- 事件预算保持在 `1..55,000 ms` 内。ACP/TUI 与多 worker 启动被拒绝；`aw run` 下不支持 `ask`/`approve` 指令。

1. 从 `src/aw` 启动 [QwenPaw 中性示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.qwenpaw.yaml)：

```bash
QWENPAW_WORKING_DIR=/absolute/qwenpaw-home target/debug/aw run \
  --config crates/aw-service/examples/aw.qwenpaw.yaml --agent qwenpaw \
  -- --host 127.0.0.1 --port 8096
```

2. 看到原生 Hook 就绪日志后再访问 App/API（启动回执确认前到达的请求最多等待 30 秒再构造 Agent）。

### 常驻行为、严格输出、Skill 检查与压缩观察

- **插件注册与隔离**：普通启动识别标准 pip／uv 控制台脚本（含 uv 可重定位入口）后，从私有临时包经原生 Registry
  注册 AW，跳过文件系统插件全量扫描并保留用户 `aw-native` 插件（自定义入口、`--reloadable` 与外部启动沿用原生加载器并使用独立
  `aw-native-<uuid>` ID）。即使空配置也会安装 resident 准入与清理 middleware。QwenPaw `2.1.1b3` 受管启动在可用时使用不缓存的
  libc `realpath` 加速插件隔离扫描。
- **执行顺序、Offload 与租约**：Before 正序执行、After 逆序展开。Offload 工具保留 Scope 直至生成器、Hook 与后台完成回调全部结束；
  后台 HTTP 输出与下一轮提示在必要回调全部成功后发布。应用凭据扩展每轮提供一份带幂等脱敏器的
  [私有执行租约](../../../../../src/aw/docs/design/zh/adapters/private-execution.md)。原生权限在 AW Hook 之前运行。
- **原生工具拒绝**。Coordinator 的 `before` 回调可抛出不带系统错误码的 `PermissionError`，拒绝单次工具调用。
  QwenPaw 跳过工具执行。AW 将固定错误交给已配置的 `tool.after` 检查。Agent 可以继续当前回复。
  带系统错误码的权限异常和 `after` 回调异常仍按 Hook 故障处理。
- **结果替换与扣留**：`on_error: report` 下，已确认回调完成的替换 Provider 故障返回不含原文的固定错误，Agent 可继续调用其他工具。
  结构化 Provider 与布尔 Hook 的 `withhold_result`（仅普通 resident 启动）以及私有执行会暂扣匹配工具的流式分片，待检查和清理完成后交付单个审核分片
  （未命中工具保持原生流式）。托管启动下原生 Hook 或生命周期故障会封锁 Agent（清理超时或状态不明会全进程封锁直至重启；停机共享 10 秒排空预算）。
- **`--reloadable` 注意**：仅当下游 acting 中间件保持工具名与调用 ID 时使用 `--reloadable`（先解析别名，或使用普通 resident 模式）。
  启用热更新结果替换前须同步升级 Service、CLI 与插件并重启 App。
- **Skill 检查（`check_skill`）**：按[加载前校验 Skill](../providers/sec-core.md#加载前校验-skill)
  在 `tool.before` 为原生 `Skill` 启用 `check_skill`，并在 `sec-core` 中授权规范来源目录。
- **上下文压缩（`compact.before`）**：受管 `2.2.2.post1` 常驻回复中，Scroll 自动压缩在折叠已完成轮次工具结果或为非空中段生成摘要前通知一次
  （单纯压力检查静默）；内置 AgentScope 策略在非空切分时以 `unknown` 触发。两条路径均沿用可用原生 `reply_id`。
  回复外手动命令、Scroll 强制驱逐、自定义管理器与独立 SDK 不在范围内。

## 分开统计 HTTP 启动与首个受保护操作

请分别度量启动到 HTTP、HTTP 到 Agent 就绪、以及首个 Hook 的延迟：HTTP 监听就绪本身不代表可以执行受保护请求。

- 使用 [sec-core 首用等待](../providers/sec-core.md#重叠后端与-agent-启动) 时，supervisor 可解除 App 启动对后端健康的前置依赖，
  在 CPU 受限容器上待 HTTP 就绪后再触发扫描预热（仅预热活动策略引用的能力）。
- 如果 App 初始化阶段自身会触发受保护操作，请独立于 HTTP 就绪启动 `sec-core` 以免死锁，仅推迟显式预热。
  `aw run` 不启动或托管外部后端。

## 保留原生 App 启动命令

前提条件：先用 `aw.yaml` 启动 AW Service，且 `qwenpaw` 目标的 `argv` 与实际原生命令（含 `--host`、`--port`）一致。
所选 `purelib` 目录须归当前用户所有、无 group/other 写权限且不存在旧 AW 激活文件。仅支持单原生 App 进程
（不含 ACP、TUI 或多进程）。

1. 在 `aw.yaml` 所在目录安装一次 `.pth` 激活模块（保留原有 `sitecustomize`），导出引导变量后正常启动 `qwenpaw app`：

```bash
QWENPAW_PYTHON=/absolute/qwenpaw-venv/bin/python
AW_STARTUP_DIR="$("$QWENPAW_PYTHON" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
aw instance setup --agent qwenpaw --directory "$AW_STARTUP_DIR" > aw-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("aw-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
export QWENPAW_WORKING_DIR=/absolute/qwenpaw-home
qwenpaw app --host 127.0.0.1 --port 8096
```

   在 service 或 shell 配置中保留 `AW_INSTANCE_BOOTSTRAP`。实际启动命令与配置不符会在 App 启动前失败。

2. 修改 `aw.yaml` 并暂停派发后，在另一终端空闲更新：

```bash
aw service status --config aw.yaml
aw update --agent qwenpaw
```

3. 移除集成时，先停止 App，删除 `aw-startup.json` 列出的安装文件，取消 `AW_INSTANCE_BOOTSTRAP` 后重启。

### 原生 MCP 权限热更新提示

原版 QwenPaw `2.2.2.post1` 在并发重载期间可能发布过期 MCP 权限。如需原生权限热更新，请使用包含
[驱动发布修复](https://github.com/kongche-jbw/QwenPaw/commit/6e7fb8a19ce61eca3b8dbc86d1818fc94b7252a8)
的版本（未发布 Preview [2.2.2.post1 回补提交](https://github.com/kongche-jbw/QwenPaw/commit/099f645819218256364e7d63ae35dce21e383bda)，
源码构建请用 [wheel 构建脚本](https://github.com/kongche-jbw/QwenPaw/blob/099f645819218256364e7d63ae35dce21e383bda/scripts/wheel_build.sh)
以保留 Console 静态资源）。未修复版本请在 App 停止后修改 MCP 配置与权限，核验后再重启。

## 检查模型请求

使用 pip 或 uv 生成的标准入口脚本，通过 `aw run` 启动普通常驻 App。
安装 QwenPaw 2.2.2.post1、AgentScope 2.0.10、OpenAI Python 2.33.0 和 HTTPX 0.29.0。
如果启动探测无法确认这些版本，AW 会在启动和空闲更新时拒绝 `model.before_request`，
工具策略仍可用。修正安装版本后，重启 App。

启用模型策略后，插件在发布 Ready 前和每轮回复前复核版本。
如果版本发生变化，App 会拒绝本轮回复。恢复仅含工具的策略后，同一 Agent 可以继续回复。
主模型和备用模型均需使用 OpenAI Provider 的
`OpenAIChatModelCompat` 和默认异步客户端。请直接配置 Chat Completions 端点，
受检请求会禁用自动重定向。

为该 Agent 启用 `model.before_request`。要强制检查，请在事件上设置 `required: true`，
并为匹配的 Provider 步骤配置 `effects: [observe, block]` 和 `on_error: block`。
显式拒绝会停止本次发送和后续回退。采用 `on_error: report` 时，AW 报告 Provider 或回调故障后，
会在 Scope 有效且尚有剩余时间时执行后续步骤。一次发送的所有回调共用一个截止时间。
超时后，AW 直接按剩余步骤的 `on_error` 处理，停止启动新回调。
强制检查失败会停止发送。清理完成后，同一 Agent 可开始下一轮回复。

每次发送都会提供 API、实际模型、请求 ID、尝试序号和序列化请求体的 SHA-256，
正文保留在原生客户端。QwenPaw 保留原生用量统计、重试和备用模型切换机制。
首个 Token 到达前发生断流时，每次重试或切换备用模型都会重新检查，保持请求 ID
并递增尝试序号。停用事件后，下一次回复恢复原生发送。

此入口只覆盖常驻 Agent 经 `_call_model` 发送的主回复请求及其重试和备用模型。
绕开该路径的压缩摘要、标题生成和独立后台请求，以及 `--reloadable`、SDK 挂载、
自定义客户端和其他 API 均在覆盖范围外。

## 在宿主中审批单次工具调用

自行构造 QwenPaw `2.2.2.post1` / AgentScope `2.0.10` Agent 的应用可从 `anolisa-aw-sdk-qwenpaw` 安装
`QwenPawApprovalPlugin`。

前提条件：

- 用 `--profile qwenpaw-tool-approvals` 编译部署描述符。
- 主模型与备用模型均使用内置 `OpenAIChatModel`（插件须独占模型调用中间件）。
- 前台工具由静态 Toolkit 注册；命中强制 `ask` 的普通工具须实现 `ToolBase.call`、使用标准 `ToolBase.__call__`
  且工具中间件链为空。
- 为 `permission.request`（MCP Driver 工具）和 `tool.before` `ask`（Toolkit 工具）配置**互不重叠**的工具选择器
  （例如 `native:qwenpaw:fixture__record` 与 `native:qwenpaw:record`；省略选择器会匹配全部工具，重叠选择器在编译、注册与更新时均会被拒绝）。
  外部执行、状态注入、动态 MCP 发现、技能加载器与权限检查后输入改写不在范围内。

1. 在构造 Agent 前，每个 App 注册一次插件：

```python
from aw_sdk_qwenpaw import QwenPawApprovalPlugin

plugin = QwenPawApprovalPlugin.from_config(
    config_file, descriptor_file=descriptor_file,
    on_approval_requested=present, tool_cwd=effective_tool_directory,
)
plugin.register(api)
```

2. 实现两个回调：
   - `effective_tool_directory(tool, arguments)`：返回工具绝对执行目录，目录无关工具返回 `None`，无法确定时抛异常。
   - `present(request, cancel_event)`：按 `sessionId` 路由给有权审批用户，展示 `toolCall.rawInputJson` 原文、调用 ID、
     工具名、目录与原因，返回 `allow_once`、`reject_once` 或 `cancelled`，收到取消信号时撤回提示。

运行时保障：

- 参与 AW 审批的 MCP `DriverCapabilityTool` 请求只能通过宿主回调批准（Console 与推送继续展示普通原生请求；
  原生拒绝、会话停止与超时仍取消受管请求）。
- 插件将模型参数原文与最终调用及 Toolkit 解析值核对（小数舍入、工具变化或目录无法核实均阻止执行）。
  原生确认暂停回复时，在同一会话恢复即可核对剩余 Toolkit 调用。shadow 与普通策略步骤沿用 Service 筛选与原生派发。
