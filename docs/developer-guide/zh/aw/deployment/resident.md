# 部署常驻 SDK 应用

[English](../../../en/aw/deployment/resident.md)

本指南说明如何在 `aw run` 下运行常驻 Claude、Pi、Qoder SDK 与 QwenPaw 宿主，配置任务工厂、托管 MCP 服务器及停机清理流程。

## Pi 和 Claude SDK 常驻宿主

启动前先满足以下前提：

- 在部署镜像中安装版本匹配的 AW、Provider 与固定版本 SDK。
- 单独启动 `sec-core` daemon，并在策略使用自定义 Hook 时提供真实可执行文件。
- 替换 [共用配置示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.resident-sdk.yaml)
  中的所有部署路径。

1. 通过 `aw run` 启动目标宿主：

```bash
aw run --config /etc/aw/aw.yaml --agent claude
aw run --config /etc/aw/aw.yaml --agent pi
```

### 接入常驻 Claude 宿主

1. 将 `claude` 目标的 `argv` 设为应用 Python 解释器后接 `-m aw_claude -- -m application`
   （前台 Gunicorn 使用 `-m aw_claude -- -m gunicorn -c conf/gunicorn.py main:app`，并在 fork 后的 worker 进程内创建客户端）。
2. 通过 `aw_claude.create_client` 为每个顺序会话创建客户端，并在 `finally` 中调用 `disconnect()`，确保未完成请求收到中断：

```python
from aw_claude import create_client

client = create_client(options)
try:
    await client.connect()
    await client.query(prompt)
    async for message in client.receive_response():
        yield message
finally:
    await client.disconnect()
```

3. 进程内 MCP 工具从 `aw_claude` 导入 `create_sdk_mcp_server`，每个客户端创建独立 server 并保留原 SDK `tool` 定义与闭包。
   单文本替换、错误处理与关联规则见
   [受管 MCP 合同](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/zh/adapters/claude-mcp.md)。

Claude 客户端运行规则：

- **顺序与并发**：仅在当前响应和回调全部排空后在同一客户端继续 `query`（会话上下文与 resume／session-store 选项保留）。
  并发任务使用独立客户端与独立 `cwd`/`env`。
- **单消息输入**：每次 `query()` 接受字符串或单消息有限 `AsyncIterable`，多消息输入在派发前被拒绝；多轮对话逐次 `query()`。
- **排空后交付**：`receive_response()` 与 `receive_messages()` 均在回调排空后交付 `ResultMessage`；缺少该消息即到 EOF 会报错。
- **`tool.after` 故障恢复（`on_error: report`）**：仅在以下条件全部满足时恢复——属于已完成的 Provider 非零退出、输入不完整、
  Provider 错误回复、协议错误或已核实的 `failure_detail: deadline_exceeded` 传输超时，且任务 Scope 与调用身份有效、
  故障审计完成、无效果且最终故障动作为 `report`。满足条件时，原生 HTTP MCP 文本／`structuredContent` 与 Bash 等内置工具的原始结果
  进入下一轮模型请求，客户端可继续使用。身份／Scope 失效、取消、清理失败、非法原生响应、未知传输详情及审计失败仍停止任务。
  前置检查未确认时拒绝调用；受管 SDK MCP 在 `tool.after` 前将无效 handler 返回转为工具错误。后置检查无法撤销已执行的工具副作用。
- **断开客户端**：在 `disconnect()` 期间，即使中断失败，AW 仍会尝试停止 SDK 子进程并排空回调。
  若原生工作无法排空，AW 会终止 `aw run` 管理的前台进程组。请配置监督器自动重启该组。
  使用[原生启动或协作式挂接](../agents/claude-sdk.md)时，AW 仅关闭受影响的客户端并报错，宿主进程组继续运行。
  原生工作排空后，若会话结束或 Scope 清理未获确认，AW 将诊断信息写入标准错误，保留断开结果。
- **计划停机**：发送终止信号前先排空请求。在目标上设置 `shutdown_grace_ms` 为清理留足时间。
  首次转发信号后的默认[退出宽限期](lifecycle.md)为 2 秒。

### 接入常驻 Pi 宿主

1. 从业务模块导出 `createSession` 与 `runWorker`，在 `createSession` 返回前安装业务回调，任务结束即关闭会话：

```javascript
export async function createSession({ sdk, cwd }) {
  return sdk.createAgentSession({ cwd /* application model/tools/options */ });
}
export async function runWorker({ withSession }) {
  await serveRequests(async (request) => {
    return withSession({ cwd: request.workspace, environment: request.environment },
      async (session) => session.prompt(request.prompt));
  });
}
```

   同一会话拒绝并发 `prompt`。所有客户端创建都应通过此工厂，避免在其他位置直接创建未受管客户端。

### 证据采集与能力边界

- 可选证据归属各已确认任务 Scope，随 Scope 关闭排空且并行任务间互不干扰。来源身份无法核实时仍记录已配置 Hook 的原生回调元数据。
  空策略不增加工具回调，启动接入不增加已验证 AgentSight 关联。设 evidence `mode: off` 可关闭来源 I/O。
- 不透明 MCP 工具须声明明确安全语义。Schema、BeforeModel 与 Retrieve 准入要求见
  [常驻合同](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/zh/adapters/resident-sdk.md)。

## 为常驻 SDK 复用一份安全策略

可通过 `--agent` 将 [统一 SDK 安全示例](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)
分别应用于 Qoder SDK 或 QwenPaw。

1. 替换 `aw.sdk-security.yaml` 中的所有绝对路径，按对应指南初始化原生运行时，并在配置的 socket 上启动 `sec-core`。
2. 校验配置并确认输出 `configuration valid` 后再启动目标：

```bash
aw config validate --config /absolute/path/aw.sdk-security.yaml
aw run --config /absolute/path/aw.sdk-security.yaml --agent qoder-sdk -- "your prompt"
QWENPAW_WORKING_DIR=/absolute/qwenpaw-home aw run \
  --config /absolute/path/aw.sdk-security.yaml --agent qwenpaw
```

共用配置的行为规则：

- **按目标投影**：`sec-core` 步骤仅匹配 `native:qoder-sdk:Bash` 与 `native:qwenpaw:execute_shell_command`。
  AW 在能力准入和 Provider 准备前按所选 `--agent` 投影步骤。其他工具仍执行自定义前后检查，不会隐式触发 `sec-core` 扫描；
  扩大范围时需显式添加 selector 和 Provider 工具映射。
- **布尔 Hook 合同**：自定义脚本从 `stdin` 读取一个规范化事件并输出 JSON 布尔值，退出码为 `0`。Before 返回 `true`
  请求 `block`；After 返回 `true` 记录 `observe`，返回 `false` 无效果但视为检查成功。结果检查失败须以非零退出，
  由 `on_error: withhold_result` 阻止交付与后续派发。
- **运维与凭据**：原生权限和调用方 daemon／App 生命周期保持生效。策略更新须在 Query 关闭或回复完成后的空闲窗口执行。
  私有凭据需在应用代码中接入[显式执行工厂](../../../../../src/aw/docs/design/zh/adapters/private-execution.md)，
  此 YAML 仅安装安全策略。
