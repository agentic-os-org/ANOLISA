# 应用持有的 Python SDK

[English](../../../en/aw/deployment/python-sdk.md)

在 Linux（Python 3.11+）环境中，当应用自主管理启动、配置、权限和调度并需要共享 AW 策略与生命周期控制时，
使用 `anolisa-aw-sdk`。核心 wheel 包含 `Instance`、`Task`、`Admission`、`TaskScope`、
部署 Descriptor 加载、协作式控制与语言级 Source Runtime（`aw_sdk.sources`）。
框架专属集成作为独立可选 wheel 分发（`anolisa-aw-sdk-qwenpaw` 与 `anolisa-aw-sdk-claude`）。
AW 与 Provider 需单独安装，Service 以应用所属 Linux 用户运行。

> [!IMPORTANT]
> 请使用与 Python wheel 相同的候选源码修订构建 AW。不包含 `aw-sdk/v1` 的旧版 AW 会拒绝连接；
> 协作式控制还需要 `aw-sdk-control/v1`。安装这些 wheel 不会升级 AW。

完整 8 包矩阵、`aw_sdk.sources` 显式改写选项（`replace_input`、`replace_result`、`withhold_result`）、
严格输出隔离、有界流缓冲、`snapshot_arg` 及底层 `task.emit` 回调见
[通用应用接入](native-sdk.md#通用应用接入)。

| 包名 | 角色 | 主要导入 | Descriptor Profile |
| --- | --- | --- | --- |
| `anolisa-aw-sdk`（核心包） | 传输、`Instance`/`Task`/`Admission`/`TaskScope`、Descriptor 加载、协作控制、`LanguageSource` | `aw_sdk`、`aw_sdk.sources` | —（`adapter: sdk`） |
| `anolisa-aw-sdk-claude`（可选） | 常驻 Claude Agent SDK Worker | `aw_sdk_claude`（`ResidentClaude`） | `claude-resident-hooks` |
| `anolisa-aw-sdk-qwenpaw`（可选） | QwenPaw 原生插件与工具后延迟插件 | `aw_sdk_qwenpaw`（`QwenPawPlugin`、`AfterOnlyPlugin`） | `qwenpaw-installed-native-hooks` |

## 自研 Python Agent 零适配接入（`aw_sdk.sources`）

1. 仅安装核心包 `anolisa-aw-sdk`。
2. 在 `aw.yaml` 中配置 `adapter: sdk` 目标 `app`。
3. 运行 `aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state`（与 `aw.yaml` 中的私有状态目录一致），将输出的语义 socket（`io.sock`）导出为 `AW_SOCKET`。
4. 插桩 Agent 的输入与工具方法：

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

如果 Service 以 `event_size_limit` 或 `native_input_limit` 拒绝 SDK 回调，
Python SDK 会抛出 `AwError`，其 `code` 为 `input_limit`。
如果拒绝发生在 `tool.before`，插桩的工具不会执行。请缩小输入后再试。

如需通过 `anolisa-aw-sdk-claude`（`ResidentClaude.from_config`、`--profile claude-resident-hooks`
与 `aw connect --sdk-pid`）接入常驻 Claude Worker，见 [Claude SDK 指南](../agents/claude-sdk.md)。

## 安装与接入

1. 在应用环境安装核心 wheel，并按需安装所用的可选框架适配 wheel：

```bash
python3 -m pip install /absolute/artifacts/anolisa_aw_sdk-0.3.2-py3-none-any.whl
# 可选框架适配包（按需安装）：
python3 -m pip install /absolute/artifacts/anolisa_aw_sdk_qwenpaw-0.3.2-py3-none-any.whl
python3 -m pip install /absolute/artifacts/anolisa_aw_sdk_claude-0.3.2-py3-none-any.whl
```

顶层 `aw_sdk` 导入不加载任何 Agent 框架，核心 wheel 也不含二进制、策略引擎或框架私有适配源码。
直接集成时，构造 `Instance` 传入绝对 `endpoint`、`target`、原生 `capabilities`、显式 `availability`
和 `install(routes)` 回调（可选：`cwd`、`environment`、`config`、`timeout_ms`、`reconnect_ms`），
确保 `cwd` 与原生 Agent 工作目录一致。

每个 Python `Instance` 最多同时执行 4 个同步 `on_approval_requested` 回调。
收到取消信号后，请让回调尽快返回。回调返回前会一直占用名额，即使调用
`stop()` 和 `start()` 重启实例或实例自动重连也是如此。4 个名额都被占用时，新审批请求会等待空闲名额。

### 标记同步工具的执行线程

对已准入的 `call: "sync"` 工具，调用
`ProfileSource.probe(profile, thread_carrier=carrier, session_epoch=epoch)`。
宿主持有 `SessionCarrier` 或 `TidCarrier`。将 `epoch` 设为派发时的会话代次，或传入按会话 ID
查询代次的同步函数。请让工具返回已完成的结果。若返回可等待对象或迭代器，Python 会在恢复线程标记后
抛出 `source_target_call_shape_mismatch`。原生回退、异步目标和迭代器目标均跳过标记。
详见[同步工具的线程标记约定](native-sdk.md#标记同步工具的执行线程)。

### 在专用 Python 线程执行文件操作

将 [tool_worker.py](../../../../../src/aw/sdk/python/examples/tool_worker.py) 复制到应用。
配置 [TidCarrier](../providers/sec-core.md#自定义-sdk-工具的线程归属) 并确认会话策略已生效。
使用已确认的 SDK `task`、派发时的 `session_id` 和 `epoch`，以及已获授权的 `Path` 对象 `path`。
连续调用可复用同一个工作线程。

```python
from tool_worker import tool_worker

with tool_worker(carrier.run_tool) as run:
    text = await run(task, session_id, epoch, path.read_text, encoding="utf-8")
```

工作线程复制调用方上下文，在实际打开和读取文件的线程上设置标记。
传入有时限的同步操作，并在操作内执行私有路径检查。调用返回或抛出异常后再释放 Task 和锁。
取消时移除排队任务，等待已开始的操作结束。载体失败时，工作线程停用并取消排队任务。
启动新工作线程前先检查载体和策略。

### QwenPaw 插件配置步骤

1. 同时安装 `anolisa-aw-sdk` 与 `anolisa-aw-sdk-qwenpaw`（兼容路径 `aw_sdk.qwenpaw` 会在安装后自动转发至
   `aw_sdk_qwenpaw`）。
2. 将 `share/anolisa-aw-sdk-qwenpaw/examples/qwenpaw/` 复制到新的原生插件目录，启用 `plugins.aw-sdk`，
   并将 `AW_CONFIG` 设为 `aw.yaml` 的绝对路径。保留 `qwenpaw app`、原模型、权限与其他插件；每个 App 只保留一种 AW 接线。
3. 在 `aw.yaml` 中为 `daemon.endpoint` 或 `daemon.state_dir` 指定明确的私有绝对路径；多个 `qwenpaw` 目标时显式传入 `target`。
4. 选择离线 CLI 解析或部署阶段编译的 [Descriptor](native-sdk.md#部署-descriptor)
   （`--profile qwenpaw-installed-native-hooks`）加载插件。两条路径都不会启动 AW 或 `sec-core`：

```python
from aw_sdk_qwenpaw import QwenPawPlugin

plugin = QwenPawPlugin.from_config("/absolute/aw.yaml")
```

```python
plugin = QwenPawPlugin.from_config(
    "/absolute/aw.yaml", descriptor_file="/absolute/aw-qwenpaw.json"
)
```

   Descriptor 路径直接核验配置原始字节而不调用 `aw`，任何 Descriptor 错误都会在注册原生中间件前失败。

5. 已验证 QwenPaw `2.1.1b3` 的可选启动加速：导入插件时会自动为后续插件启用隔离路径加速且不启动服务。
   若希望在进程启动早期覆盖全部插件加载，在 QwenPaw 加载插件前调用 `prepare_runtime()`（可重复调用，
   持续至进程退出，返回布尔值表示是否生效）：

```python
from aw_sdk_qwenpaw import prepare_runtime

accelerated = prepare_runtime()  # Before QwenPaw starts loading plugins.
```

   关闭 AW 插件、移除显式调用并重启 App 即可恢复原生解析。

6. HTTP 就绪且部署侧准备好 `sec-core` 后，按 PID 挂接：

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID
```

7. 确认 `aw connect` 返回 `completed`。

### QwenPaw 插件运行行为

- **事件边界**：
  - 启用 `session.start` 时，每个 `agent.state.session_id` 的首次原生 `on_reply` 在模型派发前打开 Scope 并上报开始（含纯文本回复）。
  - 启用 `input.submit` 时，每次回复在模型派发前等待 Ready 与 Scope；从无输入检查切换为启用 `input.submit` 需先排空并重启 App 再重挂。
  - 仅配置 `tool.before`／`tool.after` 时，模型调用可与部署准备并行，首次工具调用前等待 Ready 并固定 Scope；无工具回复不建远端 Scope。
- **配置式插件与直接中间件的区别**：`QwenPawPlugin.from_config` 固定 `required` 可用性（默认 5000 ms 等待），
  支持工具前阻断与工具后替换／扣留。超时或失联后，无策略的新请求若无输入门禁仍可生成文本，但工具调用在本地拒绝；
  已获策略的请求可继续执行未命中工具并隐藏未核验的受保护结果；后台控制器恢复连接后新请求自动恢复。
  直接 `QwenPawPlugin(instance)` 支持 `native_fallback` 与单回复 Task，但因公开中间件无法覆盖全部原生交付通道而拒绝结果替换路由。

### 在 QwenPaw 中使用可选的 AgentSight v3 写入器

此候选功能需要 Linux x86-64 和版本匹配的核心及 QwenPaw 适配包。
宿主必须控制回复派发和会话键。使用 16 字节注册表时，请按[原生工具线程归属](#发布原生工具线程归属)操作。

1. 启动前，使用 AW 实例 `instance` 和原生插件 `api` 注册一个载体。
   配置工厂 `QwenPawPlugin.from_config` 也接受 `tid_carrier`。

```python
from aw_sdk_qwenpaw import QwenPawPlugin
from aw_sdk_qwenpaw.sight import SightCarrier

carrier = SightCarrier()
plugin = QwenPawPlugin(instance, tid_carrier=carrier)
plugin.register(api)
```

2. 完成实例登记后，[映射 v3 线程表](native-sdk.md#发布-agentsight-v3-身份摘要)。
   将得到的 `writer` 绑定一次。等待匹配的策略生效后再派发。
   可信宿主提供本次会话生命周期的原始键和预期的原生会话 ID。
   在 `consume_reply` 内启动、消费并关闭一次回复。所有步骤都须在下列上下文内完成。

```python
carrier.attach(writer)

async def dispatch(native_id, session_key):
    with carrier.request(native_id, session_key):
        await consume_reply()
```

3. 确认每个工具步骤在执行线程发布预期摘要。会话 ID 不匹配或缺少有效 AW Scope 时拒绝进入工具。
   挂起、返回或异常退出时恢复原标记。如果协程在挂起时失去 Scope，载体用原会话键
   驱动协程退出。如果在两次输出之间失去 Scope，载体用原会话键关闭流。
   `finally` 块可以等待异步清理。新工具调用和后续读取仍需有效的 Scope。
   清理后应继续传递取消和其他退出信号。载体保留 `asyncio.TaskGroup` 中的子任务异常。
   载体覆盖已包装的工具体、子 Task、
   `asyncio.to_thread` 和 `loop.run_in_executor` 提交的任务。
4. 同步回调和直接提交给线程池的任务需要在工具内调用 `capture`。
   使用应用的事件循环、线程池和回调。工具返回前等待两个回调完成。直接提交未包装的回调无法自动归属。

```python
loop.call_soon(carrier.capture(complete), result)
job = pool.submit(carrier.capture(read_file), path)
data = await asyncio.wrap_future(job)
```

关闭插件前先排空所有任务。插件关闭时会关闭写入器。恢复标记失败或 AW 实例更换时停用相关工作进程。
如需停用，移除载体后重启应用。访问判权需另行与策略服务联验。

### 发布原生工具线程归属

先启用 [sec-core 会话注册表](../providers/sec-core.md#绑定-linux-工具会话)，如果消费者使用宿主机 ID，请让受信任的 Linux 应用运行在宿主机 PID 命名空间。
使用启动器传入的映射时，请遵循[描述符归属与本地 PID 要求](../providers/sec-core.md#自定义-sdk-工具的线程归属)。

> [!IMPORTANT]
> - `AW_TID_CARRIER_MAP` 须指向已清零、可写的 `BPF_F_MMAPABLE` 数组（1024 项，4 字节键，16 字节值）；
>   用户态联调可设为 `file:/run/aw-agent/threads.bin`（新建的应用用户所有、权限 `0600` 的 16384 字节全零文件）。
>   内核强制执行要求 BPF 消费者加载会话策略并支持 fork 继承。
> - `TidCarrier` 依赖 Linux `libatomic.so.1` 提供的无锁 64 位原子操作。
> - 关闭载体或插件前，必须等待所有请求、子 Task、线程池任务完成，并用 `aclose()` 显式关闭未耗尽的异步工具流。
>   生产者崩溃后，须先排空继承归属的任务并更换共享表，再启动新生产者。

1. 在构造随包 QwenPaw 插件前导出以下环境变量（自动启用 `EPERM` 到 `AwError("tid_carrier_policy_denied")` 的转换）：

```bash
export AW_TID_CARRIER_MAP=/sys/fs/bpf/aw/tid_sessions
export AW_TID_SESSION_REGISTRY=/run/aw-agent/sessions.json
```

   也可直接向 `QwenPawPlugin(instance)`、`QwenPawPlugin.from_config(...)` 或 `AfterOnlyPlugin(...)`
   传入 `tid_carrier=carrier`。仅工具后部署需要外部生命周期管理方在首个工具调用前发布会话。

2. 直接使用 Python SDK 借用可写文件描述符：

```python
from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier

carrier = TidCarrier.from_fd(fd, SessionSlotResolver(registry_path), translate_eperm=True)
tool = carrier.wrap(tool_function)
try:
    carrier.install_executor()  # 在应用的 asyncio 事件循环中调用。
    with carrier.request(session_id):
        result = await tool(**arguments)  # 本例使用异步工具。
finally:
    carrier.close()  # 等待所有工具流和已提交任务结束后关闭。
```

#### 线程归属保障与错误码

- **会话绑定凭据**：负责生命周期的插件会在当前 SDK 注册下让同一会话的并发回复共享一次启动确认，
  每次派发核对活跃记录中的 Scope 实例 ID、绑定 epoch、目标与工作目录。回调结果不确定时，插件检查该步骤是否为
  当前 Scope 与绑定 epoch 留下待确认或活跃记录，有凭据则允许同注册后续回复重试，无凭据则以
  `tid_carrier_session_step_uncertain` 围栏拒绝。验证后并发回复共用同一次 Scope 释放；取消某个等待方不会破坏凭据与释放；
  新注册不能接管旧绑定。
- **执行包装与异步流**：QwenPaw 包装实际注册的工具函数或经核验的 MCP Driver 执行叶子方法（含实例重写与后续装饰器），
  原生治理和 Driver 审批保持 Harness 身份。每次同步调用、协程恢复、生成器拉取和清理返回时都会恢复先前线程状态，
  框架让出期间看到的槽位为零。每个异步流固定在同一 asyncio Task 上恢复和清理。离开工具／回复或关闭公开 Toolkit 迭代器时，
  插件在原槽位下以 60 秒事件循环期限关闭剩余内部流；超时后调用方收到 `tid_carrier_cleanup_timeout`，
  后续派发报 `tid_carrier_cleanup_fenced`，载体在清理完成前持续占用映射和线程槽位。活跃 TID 冲突同样阻止工具进入。
- **子任务、线程池与 fork**：`install_executor()` 为工具创建的 asyncio 子 Task 传递槽位
  （在共享 `contextvars.Context` 上不跨挂起点泄漏 AW 上下文变量），同时覆盖 `asyncio.to_thread` 与
  `run_in_executor` 线程池任务；Harness 创建的 Task 保持 Harness 身份。独立调度的回调（含 C 扩展回调）需单独建立边界。
  若应用替换了事件循环钩子，安装会抛出 `tid_carrier_executor_in_use`。fork 子进程通过内核任务继承获得归属；
  Python 使用 `MADV_DONTFORK` 映射并拒绝子进程侧访问。

## 异步生命周期与可用性

| 调用 | 作用 |
| --- | --- |
| `await instance.connect()` | 执行一次连接尝试。 |
| `instance.start()` | 启动单一后台重连循环（通过 `state`、`last_error` 查看状态）。 |
| `await instance.stop()` | 停止重连，暂停后台重试，等待当前释放操作结束。其余待释放任务留在队列中。调用 `instance.start()` 或 `instance.listen()` 恢复后台重试。 |
| `await instance.retry_release()` | 手动重试释放队列中的任务，每次最多处理 4 项，首次失败时结束本轮重试。后台重试暂停期间仍可调用。 |
| `await instance.close()` | 停止后台工作，尝试释放所有剩余任务和实例登记。应用和共享 Service 继续运行。 |
| `await instance.task()` / `await task.invoke_native(hook, payload)` | 打开 Task 并调用原生路由，返回 `(code, stdout_bytes, stderr_bytes)`；务必在 `finally` 或 `async with` 中关闭。 |

- **可用性与超时**：模式与策略约束同 [TypeScript SDK](native-sdk.md#可用性与任务归属)。
  只有目标没有[必需事件](../configuration.md#配置字段)时，才能选择 `native_fallback`。
  传输不可用时，首次有界检测后，当前任务保持回退状态。恢复仅作用于新任务。`required` 传输失联退休当前连接并使已有任务失败，后台重连供新任务使用。
  生命周期 RPC 默认超时为 1000 ms。`LanguageSource.create()` 为注册（`register_sdk`）和
  打开任务 Scope（`open_scope`）分别提供 5000 ms 的默认超时。Service 在这两个阶段都会发现 Provider。
  显式指定的 `timeout_ms` 适用于所有生命周期 RPC。
  回调 RPC 至少覆盖事件预算加 1000 ms 传输余量。AW 不重放结果未知的回调或工具。
- **错误、取消与清理**：`asyncio.CancelledError` 保留取消语义。配置、协议、Provider 错误与明确拒绝不会降级为传输回退。
  before 拒绝阻止工具进入；post 处理错误沿原生任务传播（公开中间件不含 resident Coordinator 流式结果扣留或托管
  MCP／凭据接点，AW 之后改写参数的中间件不在最终输入保障内）。Service 可达时，失败或取消的回调会先排空事件再传播异常；
  在有序步骤间提前停止时，调用 `await task.close_event(hook, original_payload)`。等待原生生成器排空后再关闭 Task。
- **Scope 续租监视**：使用 `required` 可用性与调用账本的原生 Source 可在激活后调用
  `await task.watch_scope(probe=..., on_failure=...)`，在等待期间自动续租、锁存桥接故障并在 Task 关闭时停止汇合。
  配置式 QwenPaw 插件已复用该能力。

### 原生回调与 Python 包装共用一个工具

两个回调都能收到同一次工具调用时，可由 Service 为每个阶段选择一个执行方。
使用版本匹配的 SDK 和 Service，注册固定策略的 `sdk/application` 并指定
`availability="required"`。对这些工具显式调用
SDK。双来源模式下调用 `wrap_tool`（含流式工具）或使用带工具方法的
`instrument`，都会在安装包装前报 `sdk_tool_sources_unsupported`，即使策略只检查
工具结果也一样。仅对输入方法插桩仍可用。自动工具包装、可重载会话和可选降级
沿用单来源接入。

选择未配置插桩 Profile 的目标。声明描述回调能力，应用负责安装并验证回调。
准入后，如果当前阶段没有步骤选中该工具，SDK 在本地跳过该阶段。
隐式观察仍需回调。如果两个阶段都没有匹配步骤，单来源包装器会传递原始参数。

本地跳过时，若该阶段已配置 Hook 且调用方负责该阶段，`before_tool` 和
`after_tool` 返回 `coverage="checked"`，表示 SDK 已在本地检查工具选择器。
若该阶段未配置 Hook 或调用方未获分配，则返回 `coverage="not_configured"`。
有步骤匹配时，SDK 会在派发前拒绝缺少来源 ID 或来源 ID 错误的调用。

下例用原生输入检查包住 Python 函数，策略已配置工具前后两个阶段。原生回调
支持阻断，只有 Python 能采纳输入改写或过滤结果。将 Service 端点传给
`connect_tools`，在 `async with connect_tools(endpoint) as source` 和
`async with source.session() as session` 中调用
`await invoke(session, run, data, call_id)`，传入异步工具、输入字典和唯一调用 ID。

```python
from aw_sdk.sources import LanguageSource


def connect_tools(endpoint):
    return LanguageSource.create(
        endpoint=endpoint, target="app", availability="required",
        replace_input=True, replace_result=True, withhold_result=True,
        native_tool_hooks={
            "tool.before": {
                "mode": "control", "effects": ["observe", "block"], "failure_actions": [],
            },
        },
    )


async def invoke(session, run, data, call_id):
    owners = session.tool_owners

    async def wrapped(args):
        if owners["tool.before"] == "python":
            _, args, _ = await session.before_tool(
                "run", args, call_id=call_id, tool_source="python"
            )
        result = await run(args)
        reply = await session.after_tool(
            "run", args, result, call_id=call_id, tool_source="python"
        )
        return reply.get("replaced_result", result)

    if owners["tool.before"] == "native":
        _, data, _ = await session.before_tool(
            "run", data, call_id=call_id, tool_source="native"
        )
    return await wrapped(data)
```

进入会话后即可读取只读映射 `session.tool_owners`。在上下文管理器之外使用时，
先执行 `await session.prepare()`。上例中，阻断检查会选中 `native`。策略要求输入
改写时，整个工具前阶段都交给 `python`。只有 Python 声明了工具后阶段。
每个回调传入自己的固定 ID，两个阶段共用同一调用 ID 和实际执行的输入。
拒绝和错误向上传递，避免重复执行工具。分配缺失会阻止进入会话，来源 ID 缺失
或不匹配时不会派发。

恢复单来源接入时，等待在途任务结束并关闭 Source，移除 `native_tool_hooks` 和
`tool_source`，仅保留一条回调路径并重新连接。

## 协作式控制

1. 安装原生回调后调用 `instance.listen(automatic=False)` 发布初始未接入的监听
   （传入 `automatic=True` 同时开启自动接入与 CLI 控制）。
2. QwenPaw 插件默认显式挂接；传 `QwenPawPlugin(instance, automatic=True)` 开启后台连接与重连。
   通过 `application_id` 获取发现 ID。
3. 按 [协作式控制](native-sdk.md#协作式-attach-与-detach) 中的命令、期限与重启规则使用
   `aw instance list`、`aw connect` 和 `aw disconnect`。
4. 调用 `await instance.stop()` 撤下监听，`await instance.close()` 释放资源。

## 工具后的延迟接入

当 `qwenpaw app` 需要独立于 AW 与 `sec-core` 启动且仅执行 `tool.after` 策略时，使用实验性 `AfterOnlyPlugin`。

> [!IMPORTANT]
> 请单独启用 `plugins.aw-after`（替代 `plugins.aw-sdk`）。本插件仅接受 `tool.after` 策略，
> 拒绝 `input.submit` 与已配置的 `tool.before` 检查。

1. 从已安装的 `anolisa-aw-sdk-qwenpaw` wheel 复制 `share/anolisa-aw-sdk-qwenpaw/examples/qwenpaw-after/`
   到新的原生插件目录，启用 `plugins.aw-after`。
2. 将 `AW_SOCKET` 设为 AW 配置中的私有 socket，正常启动 `qwenpaw app`。
3. HTTP 就绪后，通过部署入口启动或预热 `sec-core`，再从另一终端按应用 PID 挂接：

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID \
  --timeout-ms 10000
```

   配置 `daemon.startup: on_demand` 时，`--sdk-pid` 会按需启动或复用 AW、等待监听并按精确 PID／启动身份确认 Ready
   （同进程多实例时改用 `--sdk-instance`）。传入 `--socket` 仅连接已有 Service。CLI 不启动 Agent 或 `sec-core`。

4. 确认 `aw connect` 返回 `completed`。

### 延迟接入行为与停用

- **惰性 Scope 准入**：提示词可在挂接前进入模型，纯文本回复可不等待 AW 完成。首次工具调用前在
  `attach_timeout_ms`（默认 5000 ms，范围 100–60000）内等待 Ready，创建仅工具后策略快照的 Scope，
  并复用 resident 调用账本、Coordinator 扣留与审核交付。内部 `tool.before` 观察仅用于关联，不执行工具前扫描。
- **故障语义**：固定为 `required` 可用性。超时拒绝工具派发；扫描失败扣留未检查输出同时保持 HTTP 进程存活；
  清理状态未知保持失败围栏。无任务回退，不重放工具。`reconnect_ms` 默认 100 ms 用于发现轮询。
  每轮任务传递原生工作目录与清洁 Hook 环境；直接 Python 调用也可通过 `instance.task(cwd=..., environment=...)` 指定。
- **停用与移除**：排空活动任务后断开实例，再按部署生命周期停止 AW 与 `sec-core`。禁用 `plugins.aw-after`
  并重启 `qwenpaw app` 即可移除该边界（同时移除这层附加保护；`aw run` 不受影响）。
- **验收基线**：基于 QwenPaw `2.2.2.post1` 与 AgentScope `2.0.10` 的 `after-only-sdk` 套件验收。
  部署时请分别实测插件启动差值、后端准备与首次工具剩余等待。

## 已验证范围

默认门禁在仓库外构建并安装 wheel，检查顶层无框架导入并运行共享生命周期、传输与协作控制测试。
真实 App 验收基于 QwenPaw `2.2.2.post1` / AgentScope `2.0.10`、受控模型与原生观察插件，
覆盖服务缺席与在线、失联、恢复、AW 明确拒绝、公开原生事件与恰好一次 shell 副作用。
其他版本按能力协商，需针对实际版本单独验收。

原生 Skill、输入／结果改写、后台 offload 与托管 MCP 组合上线前需单独验收。完整受管入口见
[QwenPaw 指南](../agents/qwenpaw.md)。

## Hermes Gateway 工作进程

独占进程的 Hermes `0.23.1` Gateway 可自行启动 API，再由 AW 按 PID 挂接。

前提条件：

- 在工作进程 venv 中安装同版本 `anolisa-aw-sdk` wheel。
- 将 `hermes` 目标 `argv` 设为 `[/opt/hermes-agent/hermes, chat, --cli]`，AW 与工作进程使用同一 Linux 用户。
- 冻结部署保留官方修订 `3b421578588243f920886e6fe79a6faa87ea026e` 的完整源码树，将 `uv sync --frozen --no-install-project`
  生成的依赖 venv 放在源码树外；镜像不含 Git 时 AW 仍核验源码内容、可执行位与权限。
- 启动 Python 前，使用无字节码缓存的只读源码树并设 `PYTHONDONTWRITEBYTECODE=1`，或将
  `PYTHONPYCACHEPREFIX` 指向工作进程用户所有的新建空目录（权限 `0700`）。
- 关闭 Gateway 的 profile 多路复用。

1. 在工作进程 profile 中安装一次原生插件，并用控制端实际使用的配置编译 Descriptor：

```bash
umask 077
export AW_HERMES_PYTHON=/opt/hermes-venv/bin/python
aw connect --config /srv/hermes/aw.yaml --agent hermes --native-profile /srv/hermes/profile
aw config descriptor --config /srv/hermes/aw.yaml --agent hermes \
  --profile hermes-installed-native-hooks > /srv/hermes/descriptor.json
```

2. 在 Hermes profile 中配置 `plugins.hook_callback_timeout`：
   - 启用 `session.start` 时，在挂接前将 `plugins.hook_callback_timeout` 设为 `0`，使 Hermes `0.23.1`
     在各自调用线程上执行回调，确保并发会话启动全部到达 AW。
   - 仅工具配置且含 `tool.before` 时，将 `plugins.hook_callback_timeout` 设为至少覆盖 AW 事件预算加 5 秒清理时间，
     或设为 `0`（不限时）。
3. 以 `HERMES_HOME=/srv/hermes/profile`、启用 `aw-native-hooks` 并将已校验源码加入 `PYTHONPATH` 启动工作进程。
   在异步入口中先安装监听器再启动 API，停机时先排空活动轮次再调用 `control.close()`
   （每个进程只安装一次监听；`close()` 后需启动新进程才能再次监听）：

```python
from aw_sdk.hermes import listen
from gateway.run_api import start_gateway_api, stop_gateway_api

control = listen(runner, config_file="/srv/hermes/aw.yaml",
                 descriptor_file="/srv/hermes/descriptor.json", attach_timeout_ms=15000)
api = await start_gateway_api(runner)
try:
    await shutdown_requested.wait()
finally:
    await stop_gateway_api(api)
    await control.close()
```

4. 在同一 Linux 用户下，按运行 Gateway 事件循环的 Python PID 执行挂接：

```bash
aw connect --config /srv/hermes/aw.yaml --sdk-pid "$WORKER_PID" --timeout-ms 30000
```

5. 确认 `aw connect` 返回 `completed`。

### Hermes Gateway 事件行为

- **生命周期事件**：每个会话 ID 首次受保护的 `on_session_start` 会在会话工作目录打开本轮 AW Task（含无工具轮次），
  并在本次挂接期间记住该 ID（切换模型重建提示词时保留首次上报）。纯工具策略在首个工具调用时打开 Task，无工具轮次不打开。
  订阅 `turn.stop` 可在轮次完成时打开 Task；订阅 `session.end` 即使首轮中断也可在已记录工作目录执行观察。
- **工具 Hook 与故障**：本 Profile 支持工具前 `observe`/`block` 与工具后 `observe`/`replace_result`。
  首次挂接超时会阻断该轮工具派发，后续未就绪轮次直接拒绝工具而不重复等待，模型仍可回复。
  配置 `on_error: withhold_result` 时，结果检查失败向模型历史写入 `AW result withheld`（已发生的工具副作用保留）。
  仅结果检查时的自动元数据观察保留原生参数改写。释放错误保留在已排空 Task 上。修改配置后必须重新生成 Descriptor。
