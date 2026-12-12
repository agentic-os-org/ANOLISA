# AgentScope SDK

[English](../../../en/aw/agents/agentscope.md)

从 `src/aw` 运行源码示例；先按[接入教程](../integration.md)构建 AW。

## 启动 AgentScope SDK

受管的 2.0.6 工厂在 AgentScope 选定待压缩消息后、生成摘要前触发 `compact.before`。
首次切分为空时，框架会缩小保留范围重试，只有非空切分触发通知。
切分点无法区分调用来源，触发类型为 `unknown`。在回复之外直接调用
`compress_context()` 时省略轮次 ID，需在启动时选中此事件。回复内沿用原生
`reply_id` 和当前策略快照。两条路径都在投递前应用私有执行租约的脱敏规则，
脱敏失败时跳过投递。独立审批工厂暂未接入此事件。

在结构化 Provider 的部署绑定中配置 `include_compaction_context: true` 后，
`compaction_context.messages` 携带选中的历史消息前缀，范围为 `selected`，
不含保留的尾部消息或摘要指令。消息无法编码、超过 4,096 条或紧凑 UTF-8 JSON 快照超过 256 KiB 时仅报告元数据。
AW 在脱敏后再次检查快照大小。若脱敏后的正文超过上限，所有观察者都只收到本次尝试的元数据。
观察结果不影响原生压缩。

独立 SDK 的已验证基线为 AgentScope 2.0.6，QwenPaw 的已验证运行时使用
AgentScope 2.0.10。其他版本可通过相同的公共工厂与 middleware 合同接入。
`argv` 指定 SDK 环境的 Python 和 `.py` 应用或 `-m MODULE`。AW 记录已安装版本，
提供 `aw_agentscope` 与受保护的运行配置，等待真实公共工厂安装 middleware 后生成的回执。

在 `src/aw` 中，将该环境的 `python3` 放到 PATH 后执行：

```bash
target/debug/aw run --config crates/aw-service/examples/aw.agentscope.yaml --agent agentscope
target/debug/aw service status --config crates/aw-service/examples/aw.agentscope.yaml
target/debug/aw service stop --config crates/aw-service/examples/aw.agentscope.yaml
```

示例使用确定性的离线 model 与本地 Echo 工具，无需凭据。before 布尔 Hook 返回
false（没有 block 命中），after 返回 true（observe）。把 before 命令改为
`printf true` 即可拒绝工具；原生 final response 为 denied，after 观察该拒绝。
修改配置之前先停止服务。

已有应用在**每个**公共工厂中使用 `AwBridge().create_agent(...)`，原样传入已有
middleware 列表。可信参数注入应先于追加的 AW middleware。readiness 回执只
覆盖所构造的 Agent，不覆盖其他工厂或直接 dispatch 路由。
[工厂合同](../../../../../src/aw/docs/design/zh/adapters/agentscope-adapter.md)说明顺序、预算、
调用身份与覆盖边界。

before 等待并可在工具副作用前阻断；after 等待一次 final `ToolResponse`，保留
success/error/interrupted，不重复中间 stream chunk。`on_acting` 之前的原生
参数/权限拒绝、直接 Toolkit 调用和外部执行请求需要另接。每条 `aw run` 管理一个
前台 worker；多个 worker 分别启动，共用 daemon。fork 型 Gunicorn supervisor
与子 worker 自动接线仍需独立工厂接入。工具调用记录按调用回收，轮次结束释放 Scope。

接入 PreTool 重试建议和最终 PostTool 压缩时，复制
[SDK 生命周期示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml)，
替换所有路径，并在 sec-core 映射 Toolkit 的准确工具名和参数指针。示例先做安全检查，
再执行 Tokenless PreTool；工具完成后先观察原始结果，再压缩一个成功的文本槽。
custom/native after Hook 放在最终压缩步骤之前；启用替换后 AW 按声明顺序执行此链。
native 和观察 Hook 不替换响应；只有最后一个已准入的结构化替换步骤可以修改模型
可见文本。Hook 故障按 report 处理后，后续步骤仍收到原始输入。
只有观察的链保持原生逆序退出。

PreTool 拒绝原始调用，向模型返回完整重试参数；每次新尝试重新经过原生权限和
sec-core。带 RTK 归属的重试即使使用新 call ID 也不会重复压缩。文本槽适用条件、
故障处理和遥测配置见
[Tokenless 行为](../../../../user-guide/zh/aw/tokenless.md)。无效的最终响应替换指令会报告故障并保留原结果。

## 由应用自行启动

Python 应用可以在导入 `AwBridge` 前自行准备 AW 实例，保留原来的启动命令。
AW Service 应已使用本应用的 `aw.yaml` 启动，其中 `agentscope` 目标选择相同的
Python 环境和入口。首次接入加入以下代码，然后重启应用：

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

按上文使用 `AwBridge().create_agent(...)` 构造每个受保护的 Agent。
实际 Agent 构造完成后才确认就绪；仅准备实例不会将 worker 标记为 Ready。
准备或工厂失败时停止受保护任务的调度。

在 `aw.yaml` 所在目录正常启动应用。在另一个终端检查实例，并从同一份配置应用更新：

```bash
python /absolute/application/worker.py
aw service status --config aw.yaml
aw update --agent agentscope
```

更新前暂停新回复，并完整排空已有回复。下一次回复通过既有常驻工厂采用更新后的输入和工具路由。
多个 worker 使用 `aw update --instance INSTANCE` 选择一个实例。
所有回复流和执行租约关闭后，在应用的 `finally` 中释放实例：

```python
subprocess.run(
    ["aw", "instance", "release", "--binding", instance["binding"]],
    check=True, timeout=10,
)
```

每个 OS worker 在 fork 后分别准备实例并构造桥接模块。继承父进程的桥接对象或已准备的
binding 不能用于接收任务。

## 在回复前检查用户输入

启用[生命周期配置](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml)
中的 `input.submit`，在写入 memory、请求模型之前执行 sec-core `scan_prompt` 和
`scan_user_input`。工厂使用 AgentScope 2.0.6 原生 `on_reply` 中间件与公共 `Agent`
子类管理回复生命周期。业务中间件保持原顺序，AW 检查它们传下来的实际输入。

| `reply` / `reply_stream` 的输入 | 检查行为 |
| --- | --- |
| role 为 `user` 的原生 `Msg` | 按顺序用换行拼接全部 `TextBlock.text` |
| `list[Msg]` | 按消息顺序拼接全部用户文本块 |
| system、assistant 消息（含工具结果）及已有 state/memory | 不计入本次用户输入 |
| `None`、原生确认、中断和外部执行结果事件 | 沿用原生续跑，不产生新提交 |
| 字符串、任意对象、用户媒体或非文本块 | 执行前抛出 `ValueError` |

历史消息保留在 Agent state；再次显式传入的用户消息会作为新提交检查。
启用检查时不支持直接调用私有 `_reply` 或嵌套派发子 Agent。同一 Agent 并发回复会
抛出 `CallbackFailure`；单个前台 worker 内的不同 Agent 可以并发，分别拥有轮次 Scope。
未配置输入路由时保留原生输入语义，每次回复仍使用独立 Scope。

策略拒绝抛出 `aw_submission.SubmissionDenied`，模型请求和输入 memory 写入均为零。
Provider 故障遵循 `on_error: block` 或 `report`；不支持的输入形状始终在执行前拒绝。
清理完成后同一 Agent 可继续输入。每次公共 reply 调用建立一个 AW turn ID 与 Scope，
纯模型回复也包含在内。输入步骤共享本轮身份和预算，工具调用复用本轮账本。
正常返回、拒绝、异常和取消都会释放 Scope；关闭未确认时，后续分配须等待有界清理重试成功。

完整消费 `reply_stream`，提前停止时在消费任务内显式关闭。可使用 `contextlib.aclosing`：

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

原生暂停回复及稍后的续跑分别对应独立 AW 轮次。`tool.after` 路由配置
`on_error: withhold_result` 后抑制中间工具 chunk，全部检查和调用清理完成后
发布受检最终内容。`reply_stream` 消费者和模型收到相同的采用文本或拦截占位结果。
未配置严格 after 路由的目标保持原生中间 chunk。

## 在发送前检查 Chat Completions

要检查 `reply` 和 `reply_stream` 的主回复推理，请使用上面的工厂和
`agentscope==2.0.6`、`openai==3.46.0`、`httpx2==2.17.0`。主模型和备用模型均需使用
原生 `OpenAIChatModel` 和默认异步客户端。该入口覆盖流式和非流式请求，暂不支持
自定义 HTTP 客户端、认证 Hook 和重定向。自动压缩摘要和直接模型调用不经过主回复推理入口。

为 `model.before_request` 配置 Provider。例如，使用[模型白名单](../../../../../providers/model-policy/README_zh.md)
示例，在 `config` 中设置 `{"allow":{"chat-completions":["primary"]}}`，将
`primary` 换成允许使用的准确模型名。要强制检查，请启用具有 `block` 能力且设置了
`on_error: block` 的步骤，或使用示例的 `admission: enforce`。采用 `report` 时，
Provider 故障仍可能放行请求。

AW 按最终模型名和序列化请求体的 SHA-256 摘要逐次检查发送，包括 SDK 重试和备用模型。
同一次推理沿用请求 ID，尝试编号递增。拒绝时，工厂在本次发送前抛出
`aw_submission.ModelRequestDenied`，停止后续重试和备用模型调用。检查期间取消会停止本次发送。
按 AgentScope 默认设置，回复以 `interrupted` 结束，同一任务可以继续发起新回复。
移除该路由即可恢复原生发送。

## 任务私有工具凭据

在 `AwBridge.create_agent` 中传入 `execution_factory`，每次回复申请一份应用租约，
未配置 `input.submit` 时同样生效。复用 `aw_private.PrivateExecution` 合同；工具创建
子进程或客户端时，须显式消费 `execution_environment()`。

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

`credential_service`、`model`、`toolkit` 和 `command` 由应用提供。
同步脱敏函数须覆盖完整结果内容与 metadata，且重复调用保持幂等。AW 暂存工具分片，
对最终 `ToolResponse` 脱敏后再交给公开 Hook 和模型。全部 Hook 和调用退休完成后，
流消费者收到一个最终分片。原生参数与 worker 的全局环境保持原样，Hook 只接收 `hook_environment`。

AW 在申请凭据前保留回复占用，等待原生工具排空、子 Scope 关闭、凭据确认撤销后释放。
申请和撤销各限时 60 秒。撤销失败或超时会保留占用并拒绝后续回复，需要重启 worker；
晚到操作仍由原任务清理，不会进入新的任务执行。详见[租约合同](../../../../../src/aw/docs/design/zh/adapters/private-execution.md#agentscope-回复工厂)。

## 更新常驻 worker

普通 `aw run` 在全部 `reply` / `reply_stream` 及清理结束后支持策略更新。
Agent 和原生状态继续保留；下一次回复先取得不可变策略快照，再检查输入和派发工具。
业务 middleware 保留原有顺序，输入与工具路由的增删整体生效。

```bash
aw update --config current.yaml --agent agentscope --policy next.yaml
aw service status --config current.yaml
```

更新前暂停派发。模型执行、活跃工具任务和未确认的清理都会保持 busy；
部分消费的回复流须显式关闭。Scope 打开响应丢失时需重启 worker 后继续；
子 Scope 已确认关闭但请求占用释放未确认时，下一次回复前重试释放。
每个确认就绪的回复 Scope 独立保存有界回调观测，关闭前排空。AgentScope 来源身份
仍为未核实，覆盖保持未知。可修改字段与版本选择见
[策略更新](../deployment/policy-updates.md)。

## 启动多个 OS worker

每个 worker 独立运行一条 `aw run`，共用配置、运行用户与 daemon。各 worker
通过 `AwBridge.create_agent()` 构造 Agent，分别拥有实例身份、就绪回执和启动目录。

在各 worker 的终端执行：

```bash
aw run --config current.yaml --agent agentscope
```

查看就绪实例，暂停目标 worker 的任务派发后更新其策略。将 `INSTANCE` 换为
status 中该 worker 的 `instance_id`：

```bash
aw service status --config current.yaml
aw update --config current.yaml --instance INSTANCE --policy next.yaml
```

停止一个 launcher 会终止并排空对应 worker，其余 worker 保留自己的身份、策略和
会话。全部 worker 退出后再停止共用 daemon。业务自管的 prefork/Gunicorn worker
需要独立登记与工厂接入；跨 OS 进程继承同一个 `AwBridge` 仍不支持。

## Skill 信任检查

通过[通用安全配置](../../../../user-guide/zh/aw/security.md#加载前校验-skill)
为 `native:agentscope:Skill` 启用 `check_skill`。AW 解析 Toolkit 实际选择的
对象，保留原生重名优先级，并固定受检对象直到本次调用结束。AgentScope 2.0.6
会跳过 BOM manifest；直接读文件与自动注入上下文需要独立的策略接点。

## 应用自管工厂的单次工具审批

AgentScope 2.0.6 可安装独立适配包和配套 AW Python SDK。使用运行中 Service 的配置生成部署描述文件。在源码检出目录执行：

```sh
python -m pip install ./src/aw/sdk/python ./src/aw/sdk/python-adapters/agentscope
aw config descriptor --config /srv/app/aw.yaml --agent agentscope \
  --profile agentscope-factory-approvals > /srv/app/agentscope.json
chmod 600 /srv/app/agentscope.json
```

为原生确认启用 `permission.request` 并选择工具。需要策略触发提问时，在 `tool.before` 配置声明 `ask` 效果的 Provider 步骤。事件级 `approval_timeout_ms` 限制等待答复的时间。接收请求前在工厂安装业务审批回调：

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

应用提供原生 Agent 参数及 `present(request, cancel_event)`。回调展示 `request["toolCall"]["rawInputJson"]` 和 `cwd`，返回 `allow_once`、`reject_once` 或 `cancelled`，收到取消信号时撤回界面。工厂为 `RequireUserConfirmEvent` 中命中策略的每个调用分别请求决定，通过各自的 `ConfirmResult` 恢复，无持久授权。未选中的原生确认继续交给应用事件流处理。应用通过对应回复的 `UserConfirmResultEvent` 恢复执行。工厂会保留同一回复中尚未完成的各个调用的参数原文。恢复时的原生否决仍然生效。

主模型及配置的备用模型均须使用内置 `OpenAIChatModel(stream=False)`。其 Chat Completions 解析器将 HTTP 响应中的 `function.arguments` 字符串直接交给 `ToolCallBlock.input`。工厂独占模型调用中间件，从本次模型响应记录调用 ID、工具名和参数原文，在展示和分发前逐项核对。流式模型、自定义模型类和会先解析参数对象的入口（如非流式 `AnthropicChatModel`）均在准入时拒绝。

已验范围为静态本地工具清单、标准 Toolkit 和实现 `ToolBase.call` 的本地工具，工厂负责回复和 acting 中间件。活跃工具组包含 MCP 客户端或动态技能加载器时，原生分发可能在重新查找工具期间挂起，命中审批策略的调用会被拒绝。执行前再次核对工具对象、原始 JSON 和有效目录。目录未知、需要修复的 JSON、重复键和会被 Python 舍入的小数都会阻止执行。`9007199254740993`、`1000.5` 及 Unicode 键均保留原值。共享 AW 协议接受 −2⁶³ 至 2⁶⁴−1（含端点）的整数，超出范围会在提问前拒绝。状态注入、工具中间件、MCP 与外部分发未纳入此配置，`post_permission` 保持 `false`。默认受管工厂沿用既有能力，在准入阶段拒绝审批策略。
