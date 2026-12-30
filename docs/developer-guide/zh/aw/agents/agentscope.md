# AgentScope SDK

[English](../../../en/aw/agents/agentscope.md)

本指南说明如何将 AgentScope（独立基线 `2.0.6`；QwenPaw 使用 `2.0.10`）通过受管启动（`aw run`）、
应用自主启动（`aw instance prepare`）或单次工具审批接入 AW。先按[接入教程](../integration.md)构建 AW，
再从 `src/aw` 运行源码示例。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管前台 worker | `aw run --agent agentscope` | `input.submit`、`tool.before`、`tool.after`（`replace_result`、`withhold_result`）、`compact.before`、`check_skill`、`aw update`、`execution_factory` |
| 应用自主启动 | `aw instance prepare` + `AwBridge().create_agent(...)` | 保留原有 Python 启动命令，空闲时用 `aw update` 更新策略 |
| 单次工具审批 | `aw_sdk_agentscope.approval_agent`（`agentscope-factory-approvals`） | 本地静态工具的交互式 `permission.request` 与 `tool.before` `ask` 审批 |

## 启动 AgentScope SDK

前提条件：

- 将 AgentScope 环境的 `python3` 放到 `PATH`（或在 `argv` 中填写绝对 Python 路径及 `.py` 脚本／`-m MODULE`）。
- 已有应用必须在**每个**公共工厂中调用 `AwBridge().create_agent(...)`，原样传入原有 middleware 列表
  （可信参数注入须排在 AW middleware 之前）。

1. 从 `src/aw` 运行离线示例（使用确定性模型和本地 Echo 工具，无需凭据）：

```bash
target/debug/aw run --config crates/aw-service/examples/aw.agentscope.yaml --agent agentscope
target/debug/aw service status --config crates/aw-service/examples/aw.agentscope.yaml
target/debug/aw service stop --config crates/aw-service/examples/aw.agentscope.yaml
```

2. 确认默认运行放行 Echo（`before` 返回 `false`，`after` 返回 `true`）。如需验证阻断，先停止 Service，
   将 `before` 命令改为 `printf true` 后重跑——工具会在执行前被拒绝，且 `after` 会观察到该拒绝。

### 工厂行为、Tokenless 与压缩观察

- **Hook 执行边界**：`tool.before` 同步等待并可在产生副作用前阻断；`tool.after` 等待唯一最终
  `ToolResponse`，保留成功、错误或中断状态且不重复中间流分片。`on_acting` 之前的原生参数／权限拒绝、
  直接 Toolkit 调用与外部执行请求需另行接入。就绪回执仅覆盖所构造的 Agent。每条 `aw run` 管理一个前台 worker
  （多 worker 请分别启动）；工具记录按次回收，Scope 随轮次结束释放。详见
  [工厂合同](../../../../../src/aw/docs/design/zh/adapters/agentscope-adapter.md)。
- **Tokenless PreTool 与 PostTool**：复制
  [SDK 生命周期示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml)，
  替换路径并在 `sec-core` 映射 Toolkit 的准确工具名和参数指针。安全检查先于 Tokenless PreTool；
  完成观察器和自定义 Hook 放在末尾的 `replace_result` 步骤之前（启用替换时按声明顺序执行；纯观察链保持原生逆序退出）。
  PreTool 拒绝原调用并返回完整重试参数，使新尝试重新经过原生权限与 `sec-core`；带 RTK 归属的重试不会重复压缩。
  无效替换指令报告故障并保留原结果。详见 [Tokenless 行为](../../../../user-guide/zh/aw/tokenless.md)。
- **上下文压缩（`compact.before`）**：受管 `2.0.6` 工厂在 AgentScope 选出非空历史前缀、生成摘要前触发
  `compact.before`（首次切分为空时重试且不触发），触发类型为 `unknown`。直接调用 `compress_context()` 时省略
  `turn_id` 且须在启动时启用该事件；回复内沿用原生 `reply_id` 与当前策略快照。两条路径都会先执行私有执行租约脱敏
  （脱敏失败则跳过投递）。在 Provider 绑定设置 `include_compaction_context: true` 可收到
  `compaction_context.messages`（`scope: selected`，不含保留尾部与摘要指令）；无法编码、超 4,096 条或紧凑
  UTF-8 JSON 超 256 KiB（脱敏前后均检查）时仅报元数据。观察不否决压缩。独立审批工厂未暴露此 Hook。

## 由应用自行启动

当 Python 进程需要保留原有启动命令时使用此流程。运行中的 AW Service 须使用该应用的 `aw.yaml`，
且 `agentscope` 目标指向同一 Python 环境与入口。

> [!IMPORTANT]
> 每个 OS worker 必须在 fork **之后**分别准备实例并构造独立的 `AwBridge`。从父进程继承的桥接或 binding
> 无法准入任务。

1. 在导入 `AwBridge` 前执行一次实例准备，再用 `AwBridge().create_agent(...)` 构造每个受保护的 Agent
   （准备或工厂失败时必须停止受保护派发）：

```python
import json
import os
import subprocess
import sys

instance = json.loads(subprocess.check_output(
    ["aw", "instance", "prepare", "--agent", "agentscope"],
    text=True, timeout=30,
))
os.environ.update(instance["environment"])
sys.path[:0] = os.environ["PYTHONPATH"].split(os.pathsep)
from aw_agentscope import AwBridge
```

2. 在 `aw.yaml` 所在目录正常启动应用；在另一终端确认就绪（构造 Agent 后才标记 Ready），待活动回复排空后应用更新：

```bash
python /absolute/application/worker.py
aw service status --config aw.yaml
aw update --agent agentscope
```

   多 worker 时用 `aw update --instance INSTANCE` 指定目标。

3. 所有回复流与执行租约关闭后，在应用的 `finally` 中释放实例：

```python
subprocess.run(
    ["aw", "instance", "release", "--binding", instance["binding"]],
    check=True, timeout=10,
)
```

如果所有适用事件均为可选，且所有步骤都使用 `best_effort`，已注册的 worker 在 Service 失联后可继续运行。
工具登记或收尾失败时，原生结果仍可用。AW 跳过本轮回复的后续工具检查。
同一 Service 恢复后，下一轮回复可重新使用 AW。私有执行仍需有效租约。

如需添加强制检查，先释放可选实例，再准备新实例。直接热更新会返回 `native_fallback_policy_conflict`。
如果 Service 无响应，原 worker 可以释放本地绑定文件。AW 会提示 Service 未确认清理。
仍在运行的 Service 可在 worker 退出后回收注册。

## 在回复前检查用户输入

启用 [生命周期配置](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml)
中的 `input.submit`，即可在写入 memory 和请求模型前运行 `sec-core` 的 `scan_prompt` 与 `scan_user_input`。
工厂使用 AgentScope `2.0.6` 原生 `on_reply` 中间件，检查前置业务中间件传下的实际输入。

| `reply` / `reply_stream` 的输入 | 检查行为 |
| --- | --- |
| role 为 `user` 的原生 `Msg` | 按顺序用换行拼接全部 `TextBlock.text` |
| `list[Msg]` | 按消息顺序拼接全部用户文本块 |
| system、assistant 消息（含工具结果）及已有 state/memory | 不计入本次用户输入 |
| `None`、原生确认、中断和外部执行结果事件 | 沿用原生续跑，不产生新提交 |
| 字符串、任意对象、用户媒体或非文本块 | 执行前抛出 `ValueError` |

1. 务必完整消费 `reply_stream` 或用 `contextlib.aclosing` 显式关闭，并捕获 `aw_submission.SubmissionDenied`：

```python
from contextlib import aclosing
from agentscope.message import UserMsg
from aw_submission import SubmissionDenied

try:
    async with aclosing(agent.reply_stream(UserMsg("user", "hello"))) as stream:
        async for event in stream:
            handle(event)
except SubmissionDenied as error:
    show_rejection(str(error))
```

输入检查规则：

- **拒绝与错误**：策略拒绝抛出 `SubmissionDenied`，不发模型请求且不写入 memory；清理后同一 Agent 可继续接收输入。
  Provider 故障遵循 `on_error`（`block` 或 `report`）；不支持的输入形状始终在执行前失败。
- **Scope 与并发**：每次公开回复（含纯模型回复与暂停回复的续跑）各自创建独立 turn ID 与 Scope。
  历史消息保留在 Agent state 中；再次显式传入的用户消息会作为新提交检查。启用检查时不支持直接 `_reply` 或嵌套子 Agent。
  同一 Agent 并发回复抛出 `CallbackFailure`；同一 worker 内不同 Agent 可并发并各自隔离 Scope。
  Scope 关闭未确认时会阻塞后续分配，直到有界清理重试成功。
- **严格工具后扣留**：`tool.after` 配置 `on_error: withhold_result` 时，AW 抑制中间工具分片，
  待全部检查和清理完成后向 `reply_stream` 和模型交付受检终稿或扣留占位结果。

## 在发送前检查 Chat Completions

要检查 `reply` 和 `reply_stream` 的主回复推理，请使用上面的工厂和
`agentscope==2.0.6`、`openai==3.46.0`、`httpx2==2.17.0`。主模型和备用模型均需使用
原生 `OpenAIChatModel` 和默认异步客户端。该入口覆盖流式和非流式请求，暂不支持
自定义 HTTP 客户端、认证 Hook 和重定向。自动压缩摘要和直接模型调用不经过主回复推理入口。

`aw run` 和 `aw instance prepare` 都会检查所配置的 Python 环境中的包版本。
如果缺少模型客户端依赖或版本不符，AW 会拒绝启用 `model.before_request` 的策略。
空闲更新被拒绝后，原策略继续生效。安装指定版本并重启 worker 后，再次提交更新。

为 `model.before_request` 配置 Provider。例如，使用[模型白名单](../../../../../providers/model-policy/README_zh.md)
示例，在 `config` 中设置 `{"allow":{"chat-completions":["primary"]}}`，将
`primary` 换成允许使用的准确模型名。要强制检查，请启用具有 `block` 能力且设置了
`on_error: block` 的步骤，或使用示例的 `admission: enforce`。采用 `report` 时，
AW 报告 Provider 或回调故障后，会在 Scope 有效且尚有剩余时间时执行后续步骤。
一次发送的所有回调共用一个截止时间。超时后，AW 直接按剩余步骤的 `on_error` 处理，
停止启动新回调。强制检查失败会停止发送。

AW 按最终模型名和序列化请求体的 SHA-256 摘要逐次检查发送，包括 SDK 重试和备用模型。
同一次推理沿用请求 ID，尝试编号递增。拒绝时，工厂在本次发送前抛出
`aw_submission.ModelRequestDenied`，停止后续重试和备用模型调用。检查期间取消会停止本次发送。
按 AgentScope 默认设置，回复以 `interrupted` 结束，同一任务可以继续发起新回复。
空闲时更新策略后，新建和已有 Agent 均按每轮确认的策略执行。移除该路由即可恢复原生发送。

## 任务私有工具凭据

向 `AwBridge.create_agent` 传入 `execution_factory`，每次回复获取一份租约（未配 `input.submit` 也生效），
并在每个工具子进程或客户端中显式传入 `execution_environment()`：

```python
import asyncio
from contextlib import asynccontextmanager
from aw_private import PrivateExecution, execution_environment

@asynccontextmanager
async def execution_factory():
    credentials = await credential_service.acquire()
    try:
        yield PrivateExecution(
            environment=credentials.environment,
            hook_environment=credentials.public_environment,
            secrets=credentials.secrets,
            redact=credentials.redact,
        )
    finally:
        await credentials.revoke()

agent = bridge.create_agent(
    name="worker", model=model, toolkit=toolkit,
    execution_factory=execution_factory,
)
# Inside an application tool:
process = await asyncio.create_subprocess_exec(command, env=execution_environment())
```

租约规则：

- 提供同步且幂等的 `redact` 回调，覆盖完整结果正文与 metadata。AW 暂存工具分片，在交给公开 Hook 与模型前对最终
  `ToolResponse` 脱敏，全部 Hook 和调用退休后仅交付一个最终分片。原生参数与全局环境不变，Hook 只收到 `hook_environment`。
- 申请和撤销各有 60 秒超时。AW 在申请前保留占用，在工具排空、子 Scope 关闭及撤销确认后释放。
  撤销失败或超时会锁定占用并拒绝后续回复，需重启 worker。详见
  [租约合同](../../../../../src/aw/docs/design/zh/adapters/private-execution.md#agentscope-回复工厂)。

## 更新常驻 worker

1. 暂停新派发，等待所有 `reply` / `reply_stream` 结束并显式关闭部分消费的流。
2. 应用新策略并确认状态：

```bash
aw update --config current.yaml --agent agentscope --policy next.yaml
aw service status --config current.yaml
```

已有 Agent 与状态继续保留，下一次回复取得新的不可变策略快照（同步生效新增或删除的输入／工具路由并保留中间件顺序）。
模型执行、活跃工具或未确认清理会使更新返回 busy。Scope 打开响应丢失会围栏后续回复直到重启 worker；
子 Scope 关闭已确认但占用释放未确认时会在下一回复前重试。AgentScope 来源身份保持未核实（`coverage: unknown`）。
详见 [策略更新](../deployment/policy-updates.md)。

## 启动多个 OS worker

1. 在各自终端使用同一配置与 Linux 用户分别运行 `aw run`（各 worker 通过 `AwBridge.create_agent()` 获得独立 `instance_id`）：

```bash
aw run --config current.yaml --agent agentscope
```

2. 查看就绪实例，暂停目标 worker 派发后按 `instance_id` 更新：

```bash
aw service status --config current.yaml
aw update --config current.yaml --instance INSTANCE --policy next.yaml
```

停止一个 launcher 仅停止对应 worker；待全部 worker 退出后再停止共享 daemon。业务自管 prefork/Gunicorn worker
须在 fork 后独立登记并构建工厂。

## Skill 信任检查

通过 [通用安全配置](../../../../user-guide/zh/aw/security.md#加载前校验-skill)
为 `native:agentscope:Skill` 启用 `check_skill`。AW 解析 Toolkit 实际选中对象（保留原生重名优先级）并锁定受检对象至调用结束。
AgentScope `2.0.6` 会跳过 BOM manifest；直接读文件与自动上下文注入需独立策略边界。

## 应用自管工厂的单次工具审批

前提条件（AgentScope `2.0.6`）：

- 主模型与备用模型均须使用内置 `OpenAIChatModel(stream=False)`（流式模型、自定义模型类以及先解析对象的入口如非流式
  `AnthropicChatModel` 均在准入时被拒绝）。
- 使用标准 Toolkit 与实现 `ToolBase.call` 的静态本地工具清单。含 MCP 客户端或动态技能加载器的活跃工具组会被拒绝；
  状态注入、工具中间件、MCP 与外部分发不在范围内（`post_permission: false`）。

1. 安装可选 AgentScope 适配包与同版 AW Python SDK，在 `/srv/app/aw.yaml` 中启用带工具选择器的
   `permission.request`（原生确认），和／或在 `tool.before` 配置声明 `ask` 的 Provider 步骤
   （通过 `approval_timeout_ms` 限制人工等待时长），然后校验配置：

```sh
python -m pip install ./src/aw/sdk/python ./src/aw/sdk/python-adapters/agentscope
aw config validate --config /srv/app/aw.yaml
```

2. 确认 `/srv/app/aw.yaml` 不再改动后，基于该精确配置编译只读 `0400` 审批 Descriptor：

```sh
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config /srv/app/aw.yaml --agent agentscope \
    --profile agentscope-factory-approvals > "$staged"
  install -m 0400 "$staged" /srv/app/agentscope.json
)
```

3. 使用这套匹配的配置和 Descriptor 启动应用，通过 `approval_agent` 注册 `present(request, cancel_event)`
   与 `tool_cwd`。审批界面须展示 `request["toolCall"]["rawInputJson"]` 与 `cwd`，返回 `allow_once`、
   `reject_once` 或 `cancelled`，并在 `cancel_event` 触发时撤下弹窗：

```python
from aw_sdk_agentscope import approval_agent

def tool_directory(tool):
    if tool is report_tool:
        return report_tool.directory  # 工具实际使用的绝对目录。
    if tool is echo_tool:
        return None  # Echo 与目录无关。
    raise ValueError("无法确定工具执行目录")

async with approval_agent(
    config_file="/srv/app/aw.yaml", descriptor_file="/srv/app/agentscope.json",
    on_approval_requested=present, tool_cwd=tool_directory,
    name="assistant", system_prompt=prompt, model=model, toolkit=toolkit,
) as agent:
    await agent.reply(message)
```

审批保障：

- `RequireUserConfirmEvent` 中每个命中调用分别获取单次 `ConfirmResult`，无持久授权；未选中的原生确认留在应用事件流。
  通过同一回复的 `UserConfirmResultEvent` 恢复执行（恢复时原生否决仍生效）。
- 工厂独占模型调用、回复与 acting 中间件，从模型响应直接记录调用 ID、工具名与 `function.arguments` 原文，
  并在分发前再次核对工具对象、原始 JSON 与目录。目录未知、需修复的 JSON、重复键、Python 舍入的小数及超出
  `[-2^63, 2^64 - 1]` 的整数都会阻断调用（`9007199254740993`、`1000.5` 与 Unicode 键原样保留）。
  普通受管工厂会在准入阶段拒绝审批策略。
