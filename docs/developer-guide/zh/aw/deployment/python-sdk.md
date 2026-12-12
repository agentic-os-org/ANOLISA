# 应用持有的 Python SDK

[English](../../../en/aw/deployment/python-sdk.md)

`anolisa-aw-sdk` 提供无框架耦合的 Python 3.11+ Linux 异步核心客户端，包含
`Instance`、`Task`、`Admission`、`TaskScope`、部署 Descriptor 加载、协作式控制与
语言级 Source Runtime（`aw_sdk.sources`）。框架专属集成作为独立可选 wheel 分发
（`anolisa-aw-sdk-qwenpaw`、`anolisa-aw-sdk-claude`），不再物理捆绑在核心 wheel 中。
应用保留原生启动、配置、权限和调度。AW／Provider 分别安装，Service 使用应用用户
运行。当前 wheel 为源码构建候选，registry 发布沿 AW 发行流程。

AW 应与语言包采用同一候选源码版本构建。未提供 `aw-sdk/v1` 的既有发行版会拒绝
连接；协作式控制还要求 `aw-sdk-control/v1`。安装语言包不会升级 AW。

通用语言级 Source Runtime（`aw_sdk.sources`，含显式启用的 `replace_input`、
`replace_result`、`withhold_result`、严格输出隔离与有界流缓冲）及无框架语义回调
（`task.emit`）的完整包矩阵与规则见
[通用应用接入](native-sdk.md#通用应用接入)。工具接收类实例时，参照其中的
`snapshot_arg` 约定提供参数副本，使流迭代沿用已检查的输入。

| 包名 | 角色 | 主要导入 | Descriptor Profile |
| --- | --- | --- | --- |
| `anolisa-aw-sdk`（核心包） | 传输、`Instance`/`Task`/`Admission`/`TaskScope`、Descriptor 加载、协作控制、`LanguageSource` | `aw_sdk`、`aw_sdk.sources` | —（`adapter: sdk`） |
| `anolisa-aw-sdk-claude`（可选） | 常驻 Claude Agent SDK Worker | `aw_sdk_claude`（`ResidentClaude`） | `claude-resident-hooks` |
| `anolisa-aw-sdk-qwenpaw`（可选） | QwenPaw 原生插件与工具后延迟插件 | `aw_sdk_qwenpaw`（`QwenPawPlugin`、`AfterOnlyPlugin`） | `qwenpaw-installed-native-hooks` |

## 自研 Python Agent 零适配接入（`aw_sdk.sources`）

仅安装核心包 `anolisa-aw-sdk`，在 `aw.yaml` 中配置 `adapter: sdk` 目标 `app`，
启动 `aw service serve --config /absolute/aw.yaml` 并将私有 socket 设为 `AW_SOCKET`：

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

使用可选包 `anolisa-aw-sdk-claude`（`ResidentClaude.from_config` 搭配
`--profile claude-resident-hooks` 与 `aw connect --sdk-pid`）接入常驻 Claude Worker 时，
见 [Claude SDK 指南](../agents/claude-sdk.md)。

## 安装与接入

在应用环境安装核心 wheel，并按需仅安装实际使用的可选框架适配 wheel：

```bash
python3 -m pip install /absolute/artifacts/anolisa_aw_sdk-0.2.4-py3-none-any.whl
# 可选框架适配包（按需安装）：
python3 -m pip install /absolute/artifacts/anolisa_aw_sdk_qwenpaw-0.2.4-py3-none-any.whl
python3 -m pip install /absolute/artifacts/anolisa_aw_sdk_claude-0.2.4-py3-none-any.whl
```

顶层 `aw_sdk` 导入不加载任何 Agent 框架，核心 wheel 也不包含框架私有适配源码。`Instance` 接受绝对 `endpoint`、配置中的
`target`、原生 `capabilities`、显式 `availability` 和 `install(routes)` 回调；
还可传入 `cwd`、`environment`、`config`、`timeout_ms`、`reconnect_ms`。
上下文默认采用应用目录和环境，目录应与原生 Agent 一致。wheel 不包含二进制或策略引擎。

QwenPaw 接入时，在安装 `anolisa-aw-sdk` 的同时安装 `anolisa-aw-sdk-qwenpaw`，将安装后的
`share/anolisa-aw-sdk-qwenpaw/examples/qwenpaw/` 示例复制到
新的原生插件目录，启用 `plugins.aw-sdk`，并将 `AW_CONFIG` 设置为部署配置的绝对路径。
兼容子路径 `aw_sdk.qwenpaw` 会在已安装该可选包时转发至 `aw_sdk_qwenpaw`，未安装时提示安装指引。
沿用 `qwenpaw app`、原模型、权限和其他插件。初始化复用 AW 权威离线解析器，
不启动 AW 或 sec-core。

```python
from aw_sdk_qwenpaw import QwenPawPlugin

plugin = QwenPawPlugin.from_config("/absolute/aw.yaml")
```

可将配置解析移至部署阶段：使用 `qwenpaw-installed-native-hooks` Profile 生成
[Descriptor](native-sdk.md#部署-descriptor)，再传入其绝对路径：

```python
plugin = QwenPawPlugin.from_config(
    "/absolute/aw.yaml", descriptor_file="/absolute/aw-qwenpaw.json"
)
```

此路径校验配置的准确字节，不调用 `aw`；Descriptor 错误会在注册原生 middleware 前
使初始化失败。

QwenPaw 专用入口同时尝试安装 Adapter 的插件隔离路径加速，仅适用于已验证的
QwenPaw `2.1.1b3`。安装不启动服务，保留原生隔离与清理；其他版本或接点不可用时
跳过加速。通过插件导入时，从安装后的加载过程开始生效，已经加载的插件保留此前耗时。
业务有早期 Python 启动入口时，可在 QwenPaw 加载插件前调用，让后续全部插件受益：

```python
from aw_sdk_qwenpaw import prepare_runtime

accelerated = prepare_runtime()  # Before QwenPaw starts loading plugins.
```

返回值表示加速是否已安装。重复调用安全，补丁持续到进程退出。这项 Adapter 可选优化
不改变 SDK 能力准入及后续 PID 协作 attach；`aw run` 复用同一实现。关闭 AW 插件并移除
显式初始化调用后，重启 App 即恢复原生解析。

只有一个 `qwenpaw` 目标时自动选择，多个目标时传入 `target`。
`daemon.endpoint` 或 `daemon.state_dir` 采用明确的私有路径。
配置 `session.start` 观察步骤后，每个 `agent.state.session_id` 的首次原生 `on_reply` 会在模型派发前打开 Scope 并报告开始，无工具回复同样适用。启用 `input.submit` 时，每个 reply 在模型派发前等待 Ready 和 Scope；
仅配置 `tool.before`／`tool.after` 时，模型调用可与部署准备重叠，首次工具进入前等待
Ready 并固定 Scope。内部准入门不执行未配置的 before 策略；工具策略下的纯文本回复不建远端 Scope。

HTTP 就绪后，部署方准备 sec-core，再执行
`aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID`。
此协作式选择需要已安装插件。配置式 resident 路径采用 required 可用性，默认等待
5000 ms，支持工具前阻断与工具后替换／扣留；原生生成器、后台任务和最终结果交付
沿用 resident 保障。每个 App 使用一种 AW 接线。
初始未安装输入接点时，增加 `input.submit` 需要排空并重启，再重新 attach；已发起的模型
请求无法补做输入检查。普通策略更新继续沿用空闲更新门。

需要显式管理公开 middleware 时，`QwenPawPlugin(instance)` 保留既有 Instance API、
可选可用性和每个 reply 的 Task 归属，`ready` 对登记和 Scope 确认实际安装的路由。
需要保护输出时使用 `QwenPawPlugin.from_config`。直接安装的公开中间件无法覆盖所有
原生交付通道，因此拒绝结果替换路由。显式选择 `native_fallback` 且未配置输出保护时，
脱离状态可直接交付原生内容。

配置式插件仅在首次挂接时限时等待。超时或失联后，没有可信策略的新请求会局部拒绝工具，
没有输入检查时仍可生成文本。已经取得策略的请求可继续使用未命中工具，未核验的受保护结果
保持隐藏。后台控制器恢复连接后，新请求自动恢复检查。

### 发布原生工具线程归属

启用 [sec-core 会话注册表](../providers/sec-core.md#绑定-linux-工具会话)，让受信任的 Linux 应用在宿主 PID 命名空间运行。随包 QwenPaw 示例在构造插件时读取以下变量。

```bash
export AW_TID_CARRIER_MAP=/sys/fs/bpf/aw/tid_sessions
export AW_TID_SESSION_REGISTRY=/run/aw-agent/sessions.json
```

固定路径应指向已清零、可写的 `BPF_F_MMAPABLE` 数组，包含 1024 项，键长 4 字节、值长 16 字节。用户态联调可将 `AW_TID_CARRIER_MAP` 设为 `file:/run/aw-agent/threads.bin`，准备一个由应用用户所有、权限为 `0600` 的 16384 字节全零文件。两个用户态映射可直接观察同一张表。内核强制执行需要 BPF 消费者加载会话策略并支持 fork 继承。

也可向 `QwenPawPlugin(instance)`、`QwenPawPlugin.from_config(...)` 或 `AfterOnlyPlugin(...)` 传入 `tid_carrier=carrier`。仅安装 after 钩子时，由外部生命周期管理方在首个工具调用前发布会话。负责生命周期的插件在当前 SDK 注册期间为同一会话的并发回复共享一次启动确认。每次工具分发均核对活跃记录中的生命周期 Scope 实例 ID、绑定 epoch、目标及工作目录。插件逐步记录启动回调的确认结果。若某一步骤的回复丢失，插件检查该步骤是否为当前 Scope 和绑定 epoch 创建了待确认或活跃记录。凭此记录，同一注册的后续回复可以重试绑定。缺少凭据时，会话以 `tid_carrier_session_step_uncertain` 拒绝执行。验证成功后，并发回复共同等待同一次 Scope 释放；取消其中一个回复仍保留绑定凭据和释放任务。新注册不能接管旧绑定。

直接使用 SDK 时可借用可写文件描述符。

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

线程归属表依赖 Linux `libatomic.so.1` 提供无锁 64 位原子操作。QwenPaw 在工具分发前解析活跃槽号，包装实际执行的工具函数或经核验的 MCP Driver 执行叶子方法（含实例重写的方法和后续添加的装饰器），原生治理与 Driver 审批流程保持 Harness 身份。工具可返回等待后生成的同步或异步生成器。同步调用、协程恢复、生成器迭代及清理完成时都会恢复先前状态，框架在让出执行权后看到的线程状态为零。每个异步流在同一 asyncio Task 上恢复执行并最终清理，流内的超时可以跨越 `yield` 生效。关闭 Toolkit 对外返回的迭代器，或退出工具调用、回复时，插件在原槽号下关闭仍未耗尽的内部工具流。异步流清理共用 60 秒的事件循环期限。若清理仍在等待，调用方收到 `tid_carrier_cleanup_timeout`，后续工具分发返回 `tid_carrier_cleanup_fenced`。清理结束前，载体保留映射和线程槽位。等待清理完成后关闭载体，再重启工作进程。此期限要求事件循环能够继续调度。活跃线程槽位冲突时也会拒绝执行。`translate_eperm=True` 将工具抛出的 `EPERM` 转为 `AwError("tid_carrier_policy_denied")`，使用环境变量的插件默认启用该转换。

执行中的工具创建 asyncio 子 Task 时，`install_executor()` 会记录当前会话槽号。子 Task 每次恢复执行时按单步绑定该槽号，即使多个任务共享显式 `contextvars.Context` 也不会跨挂起点泄漏 AW 上下文变量。工具或其子 Task 通过 `asyncio.to_thread` 或 `run_in_executor` 提交到默认或显式线程池的任务也继承该槽号。Harness 创建的 Task 保持 Harness 身份。独立调度的回调（包括 C 扩展回调）需要单独的执行边界。如果应用替换了事件循环上的任一钩子，下次安装会返回 `tid_carrier_executor_in_use`。fork 子进程通过内核任务继承获得归属。Python 映射使用 `MADV_DONTFORK`，子进程调用会被拒绝。共享表要求进程内的生产者可信。插件关闭前应等待请求、子 Task 和线程池任务结束。在事件循环清理异步生成器前，使用 `aclose()` 显式关闭尚未耗尽的工具流。生产者异常退出后，需要等待继承归属的任务结束，再更换共享表并启动新生产者。

## 异步生命周期与可用性

`await instance.connect()` 执行一次连接尝试；`instance.start()` 启动单一后台重连流程。
`state`、`last_error` 暴露就绪状态和明确错误。`await instance.stop()` 停止重连；
`await instance.close()` 释放任务和登记，原生 App 与共享 Service 继续按各自归属管理。
直接集成可用 `await instance.task()` 创建任务，通过
`await task.invoke_native(hook, payload)` 调用原生路由，在 `finally` 或 `async with`
中关闭任务。结果为 `(code, stdout_bytes, stderr_bytes)`。

显式模式及策略约束与 [TypeScript SDK](native-sdk.md#可用性与任务归属)一致。
`native_fallback` 要求注册目标适用的全部已启用事件设置 `required: false`。传输缺席／丢失经首次
有界检测后使当前任务固定回退，后续回调立即返回中性结果；恢复仅影响新任务。
生命周期 RPC 默认超时 1000 ms；回调 RPC 至少容纳事件预算加 1000 ms 传输余量，
Service 保留同一事件截止时间。
结果未知的回调和原生工具均不重放。

`asyncio.CancelledError` 保留取消语义。配置／协议错误、Provider 失败和明确拒绝均不转为
传输回退。before 拒绝阻止工具进入，post 处理错误沿原生任务传播。
当前公开 middleware 尚未提供 resident Coordinator 的严格流式结果扣留、托管 MCP／凭据
接点。其他 middleware 在 AW 之后改写参数的场景尚不具备最终输入保护保证。

`required` 模式传输失联后退休连接，已有任务保持失败；后台重连继续，仅新任务使用恢复后的登记。
Service 仍可达时，回调取消或失败先等待事件清理，再传播原异常。原生步骤之间提前结束时，调用
`await task.close_event(hook, original_payload)`，随后可在同一 Task 内执行其他事件。
原生生成器清理完成后再关闭 Task。

使用 required 可用性及调用账本的原生 Source，在激活后可调用
`await task.watch_scope(probe=..., on_failure=...)`。SDK 在模型和工具等待期间续租，
向 owner 锁存桥接失败，并在原生排空后关闭 Task 时停止、汇合监视任务。
配置式 QwenPaw 插件复用这项公共 Task 能力。

### 原生回调与 Python 包装共用一个工具

两个回调都能收到同一次工具调用时，可由 Service 为每个阶段选择一个执行方。
使用版本匹配的 SDK 和 Service，注册固定策略的 `sdk/application` 并指定
`availability="required"`。应用负责安装并验证两个回调，对这些工具显式调用
SDK。双来源模式下调用 `wrap_tool`（含流式工具）或使用带工具方法的
`instrument`，都会在安装包装前报 `sdk_tool_sources_unsupported`，即使策略只检查
工具结果也一样。仅对输入方法插桩仍可用。自动工具包装、可重载会话和可选降级
沿用单来源接入。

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

原生回调安装后调用 `instance.listen(automatic=False)`，发布初始未接入的应用；
`automatic=True` 同时启用自动接入与 CLI 控制。QwenPaw 插件默认等待显式 attach。正常启动 `qwenpaw app` 后，选择发现列表中的 ID
执行链接中的 attach 命令。`QwenPawPlugin(instance, automatic=True)` 在后台完成首次连接和后续重连。
`application_id` 提供发现 ID。命令、请求期限、空闲脱离和重启规则沿用
[协作式控制](native-sdk.md#协作式-attach-与-detach)。
`await instance.stop()` 撤下监听，`await instance.close()` 释放应用持有的资源。

## 工具后的延迟接入

实验性 `AfterOnlyPlugin` 保留原生 `qwenpaw app` 启动，启动阶段不等待 AW 或 sec-core。
从已安装 `anolisa-aw-sdk-qwenpaw` wheel 的 `share/anolisa-aw-sdk-qwenpaw/examples/qwenpaw-after/` 复制到新的原生插件目录，
启用 `plugins.aw-after`，将 `AW_SOCKET` 设置为 AW 配置选择的私有 socket。
该应用使用这一种 AW 接线，替代可选的 `aw-sdk` 插件；原模型、权限和其他 Hook 沿用业务配置。

启用插件后执行原生命令。HTTP 就绪后，通过 sec-core 既有部署入口启动／预热后端，
再从另一个终端使用应用的实际 PID 接入：

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID \
  --timeout-ms 10000
```

配置 `daemon.startup: on_demand` 后，`--sdk-pid` 配合配置文件会按需启动或复用 AW，等待应用发布 SDK 接线，并按准确 PID／
启动身份选择一个实例。同进程存在多个 SDK 实例时改用 `--sdk-instance` 精确选择。
命令等待应用确认 Ready，不向任意进程注入，也不启动 Agent。传入 `--socket` 时仅连接
已有服务。CLI 不启动 sec-core，后端生命周期继续由部署方管理。

prompt 可在 attach 前进入模型。预装入口在首次工具前等待准备完成，创建 Scope 并确认
仅工具后策略快照，复用 resident 的调用账本、Coordinator 暂扣及审核后模型／事件交付。
只接受 `tool.after` 策略；内部 `tool.before` 观察路由用于关联，不执行工具前业务扫描。
`input.submit` 和已配置的工具前检查会被拒绝。无工具的文本回复无需等待 AW。
Scope 固定同一策略修订，直到原生工作完成清理。

插件固定使用 `required` 可用性。`attach_timeout_ms` 默认 5000，范围 100–60000；
过早到达的工具等待剩余准备，超时拒绝派发。扫描失败扣留未检查输出，HTTP 进程继续存活；
未知清理状态沿 resident 的失败围栏处理。不回退该任务，也不重放工具。
该插件的 `reconnect_ms` 默认 100，控制 SDK 发现轮询。可通过 `cwd` 指定实例工作目录；
每轮任务传入原生 workspace 和不含任务凭据的 Hook 环境。
直接 Python 接入也可使用 `instance.task(cwd=..., environment=...)`，上下文按任务复制。

停止时先排空活动任务、detach 选定实例，再按部署生命周期停止 AW／sec-core。
仅禁用 `plugins.aw-after` 并重启原生 App 即可移除本地接点，同时取消这层附加保护。
既有 `aw run` 行为保持。原生验收使用 QwenPaw 2.2.2.post1／AgentScope 2.0.10、
本地模型与替换 Provider 夹具；`after-only-sdk` 覆盖延迟接入、普通／替换结果、扫描失败、
脱离时纯文本回复及未接入时的有界拒绝。该验收不构成启动或业务时延承诺；原生与插件启动
差值、后端准备和首次工具剩余等待分别实测。

## 已验证范围

默认 gate 在仓库外构建、安装 wheel，检查顶层导入无框架依赖，并运行共享生命周期、传输与协作控制测试。真实 App 验收采用 QwenPaw 2.2.2.post1／AgentScope 2.0.10、控制模型、原生配置
和 observer 插件，核对服务缺席／在线、失联、恢复、AW 明确拒绝、公共原生事件与 shell
副作用恰好一次。其他版本按能力协商，验收结论对应实际测试版本。

原生 Skill、输入／结果改写、后台 offload 与托管 MCP 组合仍需单独验收后进入业务采用。
现有 required 入口及其更完整接点见 [QwenPaw 指南](../agents/qwenpaw.md)。

## Hermes Gateway 工作进程

独占进程的 Hermes 0.23.1 Gateway 可以自行启动 API，再由 AW 按 PID 挂接。
在工作进程的 venv 中安装同版本的 `anolisa-aw-sdk` wheel，将 `hermes` 目标的 argv
设为 `[/opt/hermes-agent/hermes, chat, --cli]`，让 AW 服务与工作进程使用同一系统用户。
冻结安装使用官方修订 `3b421578588243f920886e6fe79a6faa87ea026e` 的完整源码树，
将 `uv sync --frozen --no-install-project` 生成的依赖 venv 放在源码目录之外。
镜像可移除 Git，AW 通过文件内容、可执行位和权限核验源码身份。

部署时将插件安装到工作进程的 profile，并用控制端实际使用的配置生成 descriptor。

```bash
umask 077
export AW_HERMES_PYTHON=/opt/hermes-venv/bin/python
aw connect --config /srv/hermes/aw.yaml --agent hermes --native-profile /srv/hermes/profile
aw config descriptor --config /srv/hermes/aw.yaml --agent hermes \
  --profile hermes-installed-native-hooks > /srv/hermes/descriptor.json
```

启动工作进程时设置 `HERMES_HOME=/srv/hermes/profile`，保留已启用的
`aw-native-hooks`，将已校验的源码加入 Python 导入路径。启动 Python 前，使用没有字节码缓存的只读源码树并设置
`PYTHONDONTWRITEBYTECODE=1`，或将 `PYTHONPYCACHEPREFIX` 指向新建的空目录，
目录属主为运行工作进程的用户，权限为 `0700`。
关闭 Gateway 的 profile 多路复用。在异步入口初始化 runner 和 session authority，
安装监听器后再开放 API。示例中的 `shutdown_requested` 为应用的停机事件，关闭监听器前需等待活动轮次结束。
每个工作进程只安装一次监听器，调用 `close()` 后需启动新的工作进程才能再次监听。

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

控制端使用同一系统用户，选择实际运行 Gateway 事件循环的 Python 进程 PID。

```bash
aw connect --config /srv/hermes/aw.yaml --sdk-pid "$WORKER_PID" --timeout-ms 30000
```

启用 `session.start` 时，先在 Hermes 配置中设置 `plugins.hook_callback_timeout: 0`，再挂接 SDK Worker。Hermes 0.23.1 会在各自的调用线程上执行回调，并发启动的会话都能到达 AW。
SDK Worker 首次收到受保护会话的 `on_session_start` 时，在会话工作目录中打开本轮 AW Task 并调用观察步骤，无工具调用的轮次也可触发。Worker 在本次挂接期间记住该会话 ID，同一会话切换模型并重建提示词时只保留首次上报。纯工具策略由本轮首次工具调用打开 Task，无工具轮次不会打开 Task。订阅 `turn.stop` 后，轮次完成时可以打开 Task。订阅 `session.end` 后，即使首轮中断，最终关闭时也可在已记录的工作目录中执行观察步骤。
首次挂接超时后，本轮拒绝派发工具，模型仍可回复。后续轮次在挂接恢复前直接拒绝工具，
省去重复等待。释放失败只影响已结束的 Task。仅配置结果检查时，自动元数据观察保留原生参数改写。
仅配置工具 Hook 且启用 `tool.before` 时，将 Hermes 的 `plugins.hook_callback_timeout`
设为至少覆盖 AW 事件预算加 5 秒清理时间，或设为 0 表示不限时。此 profile 支持工具前的 `observe`、`block` 和工具后的
`observe`、`replace_result`。配置 `on_error: withhold_result` 后，结果检查失败会向模型历史写入
`AW result withheld`。已发生的工具副作用仍然保留。更新配置后需重新生成 descriptor。
