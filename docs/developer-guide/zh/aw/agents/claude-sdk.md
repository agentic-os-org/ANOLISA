# Claude SDK

[English](../../../en/aw/agents/claude-sdk.md)

本指南说明如何将 Claude Agent SDK（已验证基线 Python `0.2.88` / 随包 CLI `2.1.161`，以及
Python `0.2.182` / CLI `2.1.325`、TypeScript `0.3.325` / CLI `2.1.325`）接入 AW。
先按[接入教程](../integration.md)构建 AW，再从 `src/aw` 运行源码示例。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管前台 worker | `aw run --agent claude` + `aw_claude.create_client` | 每 worker 单客户端；`input.submit`、`tool.before`、`tool.after`、`compact.before`、条件 `security.violation` |
| 原生启动 + 空闲更新 | `aw instance prepare` + `aw_resident.prepare_native` | 独立进程组（`setsid`）；客户端全部断开后用 `aw update` 更新策略 |
| 原生 Python worker 协作挂接 | `anolisa-aw-sdk-claude`（`ResidentClaude.from_config`）+ `aw connect --sdk-pid` | 多客户端、受管 MCP、`replace_input`、`replace_result`、`input.submit`，或 Bash 单次审批（`claude-resident-approvals`） |
| TypeScript 前台 Query | `aw run --agent claude` + `AW_CLAUDE_SDK_BRIDGE`（`createQuery`） | 单次前台 Query；`tool.before`（`observe`/`block`）、`tool.after`（`observe`）、条件 `security.violation` |

## 启动 Claude SDK worker

前提条件：

- 准备安装有 Claude Agent SDK `0.2.88`（随包 CLI `2.1.161`）的 Python 环境（固定依赖清单避开了已复现的
  MCP 2.x 兼容问题）；模型凭据保留在 SDK 配置中。
- 确保 `options.cwd` 等于启动 `cwd`；不要覆盖 `cli_path`、不要 detach，且直接任务模式每进程只允许一个客户端
  （多客户端请用[常驻入口](../deployment/resident.md)）。
- 每个 Claude SDK 事件预算须在 `1..55,000 ms` 内（`aw run` 在静态校验后核对）。

1. 从 `src/aw` 准备 Python 虚拟环境：

```bash
python3 -m venv target/claude-sdk-venv
target/claude-sdk-venv/bin/pip install -r tests/claude-sdk-requirements.txt
```

2. 复制 `crates/aw-service/examples/aw.claude-sdk.yaml`，将 Agent `argv` 解释器改为
   `target/claude-sdk-venv/bin/python` 绝对路径，并在业务工厂中通过 `aw_claude.create_client(options)`
   创建客户端（AW 通过 `PYTHONPATH` 提供 `aw_claude`）：

```python
from aw_claude import create_client

async with create_client(options) as client:
    await client.query(prompt)
    async for message in client.receive_response():
        handle_message(message)
```

3. 启动 worker 并检查状态：

```bash
target/debug/aw run --config /absolute/aw.claude-sdk.yaml --agent claude -- 'Use echo to return hello.'
target/debug/aw service status --config /absolute/aw.claude-sdk.yaml
target/debug/aw service stop --config /absolute/aw.claude-sdk.yaml
```

4. 确认就绪回执（真实 SDK 初始化握手接受回调后发布）。

### Worker Hook、原生设置与压缩规则

- **工具 Hook 边界**：AW 在 `PreToolUse` 观察或拒绝，`PostToolUse` 与 `PostToolUseFailure`
  （含 MCP `is_error`／`isError` 和 Bash 失败）提供 `tool.after` 观察。被拒工具不补造 after 事件。
  既有 Hook 否决与原生权限继续生效。Python SDK pre-hook `updatedInput` 与包装后 permission
  `updated_input` 改写均被拒绝。
- **竞争 `PreToolUse` 与权限 Hook**：显式启用 `enforce` 前置策略时，若原生 settings 的 `PreToolUse`
  matcher 同时覆盖受管工具（含纯日志 Hook、无法确定范围或无法读取设置），AW 执行 Provider 检查后拒绝调用
  （CLI 并发调度且不暴露合并参数）。启用 `tool.before` 时，非空 `PermissionRequest` matcher 和调用方指定
  `permission_prompt_tool_name` 在初始化前失败（改用 `PreToolUse` 或受保护 `can_use_tool`）。
- **原生设置与中继**：工厂保留 `setting_sources`、`settings`、`plugins` 与 SDK/HTTP/stdio `mcp_servers`
  的原生加载顺序（`extra_args` 仅允许 `strict-mcp-config: None`）。常驻客户端在接收查询前读取 CLI 合并设置，
  并在 `connect()` 固定上游模型地址、代理与 TLS 环境（变更后须新建客户端；凭据留在 CLI；依赖 SDK `0.2.88` /
  CLI `2.1.161` 配置控制接口）。普通前台 worker 不支持强制输出 `on_error: withhold_result`（启动前拒绝）。
  `sec-core` `check_skill` 尚未验收 Claude。详见
  [Adapter 合同](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/zh/adapters/claude-sdk-adapter.md)
  与 [Provider 指南](../providers/sec-core.md)。
- **上下文压缩（`compact.before`）**：Python 工厂与常驻 worker 通过原生 `PreCompact` 观察手动／自动压缩，
  同次通知共用操作 ID 并沿用活动轮次 ID。AW 省略指令与路径，观察失败时返回空响应，保留原生回调与顺序。
  TypeScript worker 暂不暴露此事件。
- **CLI 限制**：`aw connect` 不为 `claude-sdk` 提供持久安装，所有 `--native-*` 覆盖均不支持。

### 最终工具结果安全边界

应用 `PostToolUse` 回调仍可能在 `tool.after` 后返回 `updatedToolOutput`。配置必需的
`security.violation`（`on_error: block`）可在随包 CLI 发送序列化 Anthropic Messages HTTP 请求前追加终检。

前提条件：

- Linux `arm64` 或 `x86_64` 上的精确指纹构建：Python SDK `0.2.88` / CLI `2.1.161`、
  Python SDK `0.2.182` / CLI `2.1.325` 或 TypeScript SDK `0.3.325` / CLI `2.1.325`（未知构建在准入时失败）。
- 全新前台 `create_client`，`setting_sources=[]`，无 `settings`、`plugins`、`resume`、自定义 agents 或
  运行时／Provider 覆盖；直连 Anthropic 兼容 HTTP(S) base URL（支持 `/apps/anthropic` 网关前缀）；
  显式模型 ID（无 fallback，拒绝 `auto`/`default`/`sonnet`/`opus`/`haiku` 别名）；`tools=["Bash"]` 或
  `tools=[]`；仅使用进程内 SDK MCP server；禁用后台执行。

行为约束：

- AW 仅在配置终检时安装私有 Bun preload，同时覆盖全局 `fetch` 与连接池 `FetchSession.fetch`。
  适配器将最终文本关联到会话、调用、工具名与输入，执行 AW Hook 后发送不可变已检请求体。
  其他路由带请求体的请求（含令牌刷新和其他模型 API）、应用 Hook 上下文注入与未知请求结构均在发送前阻断。
- 策略拒绝、错误、超时、身份缺失或历史结果变化均扣留工具内容（已执行副作用保留）。
  最终回执仅存摘要与扣留标记；提前拒绝、错误或取消时通过有界清理调用关闭 AW 事件。
- 常驻会话、子 Agent、其他模型 API 与多模态交付不在认证范围内。Python SDK `0.2.182` 的可选验收同时覆盖了
  阿里云 Token Plan（`qwen3.8-flash`），经捕获代理验证原样转发已检请求体。

### TypeScript 前台 Query

前提条件：Linux、Node.js 22+、`@anthropic-ai/claude-agent-sdk@0.3.325`，以及 `claude-sdk` 目标配置
`argv: ["/absolute/path/to/node", "/absolute/path/to/worker.mjs"]`。即使仅启用 Post 也会拒绝未知 SDK 指纹。

```javascript
const { createQuery } = await import(process.env.AW_CLAUDE_SDK_BRIDGE);
const query = await createQuery({
  prompt: "Run printf hello once and report its result.",
  options: {
    model: "claude-sonnet-4-6", settingSources: [],
    tools: ["Bash"], allowedTools: ["Bash"], maxTurns: 2,
  },
});
try {
  for await (const message of query) console.log(JSON.stringify(message));
} finally {
  query.close();
}
```

支持单个前台 Query、`tool.before`（`observe`/`block`）、`tool.after`（`observe`）与条件终检（支持
`cwd`、`env`、公共 SDK `mcpServers` 及原生工具 `hooks`，应用回调在 AW 之后运行）。
不支持输入替换、结果压缩、常驻热更新、原生命令步骤与运行时重配置。

### 启用 Bash PreTool 与 PostTool 优化

1. 复制 [Tokenless 共享配置](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml)，
   选用 `claude` 目标并替换所有可执行文件、worker 与状态目录绝对路径，保留应用权限策略。详见
   [Tokenless 指南](../../../../user-guide/zh/aw/tokenless.md)。
2. 将完成观察器和自定义步骤放在末尾的 `replace_result` 步骤之前，确保它们看到原始结果。

运行规则：

- PreTool 阻断原 Bash 尝试并返回重试参数，新调用重新经过全部策略与原生权限。
- PostTool 仅替换已完成、非图片且未中断的 Bash `stdout`（保留 `stderr` 与其他字段；`report` 失败保留原输出）。
  原生 HTTP MCP 投影序列化 `structuredContent` 或单文本块（多块与媒体不变）；可靠 MCP 错误分类须用
  [受管 MCP 工厂](../deployment/resident.md)。固定版本原生测试见[贡献指南](../../../../../src/aw/CONTRIBUTING_zh.md)。

## 原生启动与空闲策略更新

> [!IMPORTANT]
> 用 `setsid python native_host.py` 在独立进程组启动宿主。AW 在 Ready 前拒绝没有独立进程组的宿主。
> 使用 `prepare_native()` 时，应用拥有该进程组。若中断或回调排空失败，AW 会扣留未确认的结果并报告错误。
> 请断开受影响的客户端。宿主和其他客户端可继续运行。断开期间，AW 仍会尝试停止 CLI 并排空回调。
> 若原生工作无法排空，任务仍会占用预留，可能阻止空闲策略更新。
> 原生工作排空后，若 Scope 清理未获确认，AW 会记录诊断信息并保留原生结果。

1. 在宿主启动处加入一次性 AW 准备代码，所有客户端沿用 `aw_claude.create_client` 并确保关闭，最后在 `finally` 释放 binding：

```python
import asyncio
import json
import os
import subprocess
import sys

prepared = json.loads(subprocess.check_output(
    ["aw", "instance", "prepare", "--agent", "claude"], text=True))
os.environ.update(prepared["environment"])
sys.path[:0] = prepared["environment"]["PYTHONPATH"].split(os.pathsep)

from aw_resident import prepare_native

async def main():
    await prepare_native()
    from application import run_worker
    await run_worker()

try:
    asyncio.run(main())
finally:
    subprocess.run(["aw", "instance", "release", "--binding", prepared["binding"]],
                   check=True)
```

2. 就绪后，待全部客户端断开并完成清理，运行 `aw update --agent claude`。已连接客户端保持当前策略至断开，
   新客户端在连接 SDK 前拉取更新路由。

## 原生 Python worker 协作式挂接

前提条件：

- 在 worker Python 环境安装 `anolisa-aw-sdk`、`anolisa-aw-sdk-claude` 和 Claude Agent SDK `0.2.88`
  （兼容路径 `aw_sdk.claude` 安装后自动转发），并与 Service 使用同一 Linux 用户。
- 独立 worker 用 `setsid python worker.py` 启动；Gunicorn 在 `post_fork` 中调用 `os.setsid()` 并在 fork 后
  创建 `ResidentClaude`。创建工厂时要求进程拥有独立会话。断开时若原生工作无法排空，
  `ResidentClaude` 仅关闭受影响的客户端并报错。协作式清理不会终止宿主进程组。
- 本入口固定要求 AW 可用（不支持 `native_fallback`）。

1. 部署阶段编译 `claude-resident-hooks` Descriptor（若 `allow_plaintext_http_hosts` 非空，必须清除全部写权限位，如 `0400`）：

```bash
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config /absolute/aw.yaml --agent claude \
    --profile claude-resident-hooks > "$staged"
  install -m 0400 "$staged" /absolute/aw-claude.descriptor.json
)
```

   省略 `descriptor_file` 时回退到离线 `aw config show` 解析。

2. 在 worker 事件循环启动监听（`listen()` 显式挂接，或 `listen(automatic=True)` 自动挂接）。每个客户端在
   `connect()` 最长等待 `attach_timeout_ms`（默认 5000 ms）：

```python
from aw_sdk_claude import ResidentClaude
from claude_agent_sdk import ClaudeAgentOptions

async def startup():
    worker = ResidentClaude.from_config(
        "/absolute/aw.yaml",
        target="claude",
        descriptor_file="/absolute/aw-claude.descriptor.json",
    )
    worker.listen()
    return worker

async def ask(worker, prompt):
    async with worker.create_client(ClaudeAgentOptions()) as client:
        await client.query(prompt)
        async for message in client.receive_response():
            yield message

async def shutdown(worker):
    await worker.close()
```

3. 按 worker PID 挂接并记录返回的 `application_id`（调用 `aw disconnect` 前先排空响应迭代器并断开客户端，否则返回忙）：

```bash
aw connect --config /absolute/aw.yaml --sdk-pid "$WORKER_PID"
aw disconnect --socket "$AW_SOCKET" --sdk-instance "$AW_SDK_INSTANCE"
```

运行时能力：

- 受管进程内 MCP 使用 `aw_sdk_claude.create_sdk_mcp_server`；在 query 外捕获 `aw_sdk_claude.SubmissionDenied`。
  支持 `input.submit`、`tool.before`（`replace_input`）与 `tool.after`（`replace_result`）；终检边界使用独立前台入口。
- `claude-resident-hooks` 下，若原生 Bash 的 `tool.before`（`on_error: block`）在 Provider 启动**之后**失败，
  且 Service 确认故障审计、清理与调用归属，则 Bash 不执行、模型收到一次工具错误，且同一客户端在 relay 或 direct 模式下继续可用。
  Provider 启动前失败、原生响应畸形或清理／归属未确认则会停止客户端。

## Bash 单次审批

前提条件：Claude Agent SDK `0.2.88`（随包 CLI `2.1.161`）、匹配的 `anolisa-aw-sdk` 与 `anolisa-aw-sdk-claude`、
独立进程组 worker，以及常驻 Messages Relay（`tools=["Bash"]`、`setting_sources=[]`、`permission_mode="default"`、
已核验 `cwd`）。Direct 传输、托管 CLI、TypeScript 与 MCP 审批不在本 Profile 范围内。

1. 在 `aw.yaml` 中启用 `permission.request`（接管原生 `can_use_tool`）和／或在 `tool.before` 配置返回 `ask`
   的 Provider（为原生已自动放行的命令发起审批），设置 `approval_timeout_ms` 后校验配置：

```bash
aw config validate --config /absolute/aw.yaml
```

2. 确认 `aw.yaml` 不再改动后，用 `--profile claude-resident-approvals` 编译只读 `0400` Descriptor：

```bash
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config /absolute/aw.yaml --agent claude \
    --profile claude-resident-approvals > "$staged"
  install -m 0400 "$staged" /absolute/aw-claude-approvals.json
)
```

3. 使用这套匹配的配置和 Descriptor 启动 worker，并在 `ResidentClaude.from_config` 中传入
   `on_approval_requested=present`。审批界面须原样展示 `toolCall.rawInputJson` 与 `toolCall.cwd`，
   将答复绑定到会话与请求 ID，返回 `allow_once`、`reject_once` 或 `cancelled`，并在取消时撤下弹窗：

```python
from aw_sdk.claude import ResidentClaude
from claude_agent_sdk import ClaudeAgentOptions

async def present(request, cancel_event):
    # The application supplies this authenticated UI and withdraws it on cancellation.
    return await application.confirm_once(request, cancel_event)

worker = ResidentClaude.from_config(
    config_file, target="claude", descriptor_file=descriptor_file,
    on_approval_requested=present,
)
worker.listen()
client = worker.create_client(ClaudeAgentOptions(
    cwd=workspace, tools=["Bash"], setting_sources=[], permission_mode="default",
))
```

审批边界：

- 工具前审批放行后，原生权限（含应用自定义 `can_use_tool`）仍可否决调用。
- 工厂禁用原生后台任务，并在展示前拒绝 `run_in_background: true`、竞争 Hook、额外工具、同会话重叠 Bash、
  缺失流式参数原文、CLI 数值舍入和工作目录变化。不同客户端可并发等待各自审批。
- 自动允许的调用跳过权限回调，因此本 Profile 不提供权限后参数替换。无人值守 worker 请使用 `claude-resident-hooks`
  （审批策略在该 Profile 准入阶段会被拒绝）。

## 提交前检查用户文本

1. 复制 [Claude 提交配置](../../../../../src/aw/crates/aw-service/examples/aw.claude-submission.yaml)
   以启用 `scan_prompt` 和 `scan_user_input`，替换路径并单独启动 `sec-core`。
2. 在 `query` 或常驻 `connect(prompt)` 外捕获 `aw_submission.SubmissionDenied`（被拒输入无响应流，
   同一已连接客户端可继续处理下一轮输入）。

| 启用检查后的工厂路径 | 支持的输入 |
| --- | --- |
| 前台 `async with create_client(options)` 后调用 `query` | 字符串或单消息异步迭代器；每 worker 单客户端 |
| 常驻 `connect(prompt)` 与 `query` | 字符串或单消息异步迭代器；排空后保留会话继续使用 |
| 异步消息 content | 字符串，或非空 `{type: "text", text: "..."}` 列表 |

输入规则：

- **信封限制**：异步信封须含 `type: "user"`、仅含 `role: "user"` 与 `content` 的 `message`，以及可选
  `session_id`、`uuid` 和空值 `parent_tool_use_id`。AW 在扫描前读完并关闭迭代器。多消息、媒体、未知字段、
  空白文本、编码后超 256 KiB 的输入或不在 `1..512` UTF-8 字节内的会话标签均在提交前拒绝。
- **扫描边界**：所有步骤共享不可变快照、轮次 ID 与事件预算。扫描时以换行连接文本块，交给原生 SDK 的消息保留原块。
  检查先于原生 `UserPromptSubmit` Hook（后续 Hook 上下文或改写不在此快照中，仅扫描本次用户文本）。
- **故障与生命周期**：已审计可恢复 Provider 故障遵循 `on_error`（`block` 或 `report`）；风险拒绝始终阻断。
  协议、身份、Scope、审计与不确定清理故障会阻止后续提交。每轮必须排空响应后再调用 `query`。与 `can_use_tool`
  并用时，先不带提示词连接再调用 `query`（或传入受支持异步消息）。常驻客户端按次回收记录且可超 1,024 次提交；
  前台 binding 与旧工具事件共用 1,024 条累计上限，达限前须重建 binding。

## 任务观测

启用 `evidence` 后，每个已确认托管会话持有有界观测任务，记录已配置 Hook 元数据并在关闭时排空。
证据查询失败不阻断已准入工具调用。Pi 与 Claude SDK 保持 `unverified` 回调关联与 `unknown` 覆盖，
不宣称 AgentSight 历史属于该 SDK 会话。空工具策略不增加合成回调。
