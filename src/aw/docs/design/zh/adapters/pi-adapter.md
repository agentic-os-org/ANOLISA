# Pi SDK Adapter

[English](../../en/adapters/pi-adapter.md)

显式常驻模式见[常驻 SDK 生命周期](resident-sdk.md)。
下文任务 worker 模式保留原有生命周期与失败策略。

Pi Adapter 支持公开的 Coding Agent/Core SDK
`@earendil-works/pi-coding-agent` 和 `@earendil-works/pi-agent-core`，
使用 Linux 与 Node.js >=22.19.0。入口为 `sdk`：AW 管理的前台 worker 导入应用
工厂。公开工厂、输入提交和严格输出验收覆盖 0.84.2–1.5.2 的 24 个已发布同版配对，
安装条件见 Pi 接入指南；其他版本需保留 Agent/AgentSession 与工具生命周期接口。
原生 Pi CLI 不在这个合同内。

应用自持的 `runPiWorker` 分开管理本地提示的执行期与远端 Task 调用记录。准入失败时，
会话没有可用策略，工具调用在执行前被拒绝，已配置的输入检查仍约束提示提交。监测、
登记或清理失败时，Bridge 停用该挂接。已准入会话沿用自己的选择器，未命中的工具仍可执行。
仅配置结果处理时，Bridge 跟踪原生调用身份，在原生准备完成后记录实际执行参数。审批和前置策略保留各自的参数校验。
释放故障不会覆盖已完成的回复或 Worker 原生异常。原生取消和释放沿用原有语义。
恢复连接后，工厂新建的会话可以重新挂接。同一会话可能包含多轮提示，Bridge 在会话内保持策略版本不变。

协作式 `pi-worker-approvals` Profile 将 Responses 流式和最终 Bash 参数原文与模型调用、Pi 校验后的参数核对。
内建工具身份和原生权限检查通过后，才进入共享 Service 审批等待。执行 Scope 在轮询期间
以及采纳末步启动器参数前复核调用。接入方式见[内建 Bash 单次审批](../../../../../../docs/developer-guide/zh/aw/agents/pi.md#内建-bash-单次审批)。

## 工厂与生命周期

`spec.agents.<target>.argv` 为 `[node, /absolute/application.mjs, ...arguments]`。
AW 按 Node 标准 `node_modules` 搜索路径核验实际安装包的元数据及固定导入入口，
预检不导入应用或执行业务工厂。Core 从 Coding Agent 实际安装位置解析，包含嵌套
依赖。Yarn PnP 与其他包布局不支持。运行时从同一路径导入，并要求返回真实
`AgentSession` 与 Core `Agent`。元数据和就绪回执是同用户安装证据，不是可信证明。

应用导出 `createSession({sdk,args,...options})`，返回公开 `createAgentSession`
结果，以及 `run(session,{args,createSession})`。worker 等待应用工厂完成，组合
已安装的 callbacks，写入受保护的 PID/token 回执，再等待 `run` 完成。
new/resume/fork/import 的替换会话必须使用提供的公共 `createSession` 工厂；每次
业务工厂返回后重新组合。业务 callbacks 必须在 `createSession` 返回前配置。
受管期间两个 callback 属性拒绝赋值、删除与重新定义，包括 `run` 和替换会话；捕获
赋值错误也不会移除 AW。dispose 恢复原 callback 值并允许赋值；保护描述符保留到
Agent 生命周期结束，重新绑定使用新的工厂结果。直接调用 SDK 工厂或独立启动进程
会绕过受管边界。
退出时 worker 恢复 callbacks 并 dispose 所有受管会话；AW 释放 binding 并删除
生成文件。共享 daemon 和持久 journal 保留，直到显式停止或删除。

## 模型请求

Pi 1.3.0 Worker 核对应用导出函数与已安装的公开 Chat Completions 函数，并逐会话确认
实际发送函数身份。已有的模型调用跟踪复用每个流独立的 fetch 回调。每次尝试在载荷回调
结束后对序列化的 UTF-8 正文计算摘要，经当前 Scope 提交公共模型事件。拒绝时返回不可重试的
本地 HTTP 错误。发送前再次检查取消状态和执行归属。每个流独立维护请求 ID 和尝试计数。
协作挂接仅 `pi-worker-model` 声明该能力。配置解析器标明已启用的模型检查，防止普通
Worker 在 Service 准入前直接发送。启动规则只描述工具。无论启动工具表是否为空，
模型 Worker 都在每次提交前检查当前 Task 是否已确认策略且仍有效。

## 用户输入边界

配置 `input.submit` 时要求 `runWorker`；传统 `run` 应用会在执行工厂前报错。
常驻包装器开始一次执行，为提交生成递增 AW turn 序号，并读取原生 session ID。
`submission::normalize` 生成 `input.text`、`session_id` 和 `turn_id`，不构造工具调用。
所有输入步骤复用已准入任务路由和共享事件预算，工具调用账本保持原有职责。
策略拒绝或 block 故障后排空当前执行，同一会话可继续 prompt；report 故障保留原文继续。
输入事件使用 Service 顺序输入账本。每次检查在派发或恢复之前确认输入关闭，
回收关联明细并保留防重放能力。1,024 条上限约束活动输入，不限制累计提交次数。

支持边界为传给 `session.prompt` 的 interactive 字面量文本。`input`、`context` 和
`before_provider_request` 扩展处理器、媒体、
队列和其他输入入口、展开的斜杠命令均在原生 prompt 执行前拒绝。
受保护的 `agent.prompt` 核验 Pi 最终用户消息与已扫描文本一致。context 和 payload
处理器在此边界之后执行，因此异步扫描前后均检查并拒绝这些处理器。`agent.continue`
仅在该次授权执行内可用。工具结果、模型续跑和重试不生成用户输入事件。
支持的选项与生命周期调用见 [Pi 接入指南](../../../../../../docs/developer-guide/zh/aw/agents/pi.md#检查用户输入)。

直接设置的 Agent 回调同样在 prompt 校验后执行。边界包装并固定 `transformContext`、
`convertToLlm` 和 `onPayload`，隔离传入值和返回值。消息回调必须保留用户内容及顺序，
payload 回调必须保留完整 Provider 请求，覆盖返回替换、原地修改和保留引用后的修改。
违规记录会跨越原生 assistant 错误转换保留，即使 Pi 消费回调异常，外层 prompt 也会拒绝。
调用模型 stream 前，AW 再次将用户内容与授权时的 prompt/历史快照比较，并要求使用
受保护的 payload 回调。

abort/dispose 先封锁 scope 并取消输入传输，再等待原生清理。worker 等待在途 prompt
结束后释放 scope，清理失败则要求重启。scope 释放会回收 callback 在确认前被中断的输入
事件。迟到结果无法通过 scope/执行检查进入模型传输。普通策略拒绝不修改原生会话，
排空后可以提交下一条 prompt。

## 工具语义

工厂返回会话时，AW 从 SDK 扩展上下文读取内建工具的工作目录。Pi 执行时沿用该路径，
因此这里只接受 AW 已规范化的绑定路径，符号链接别名会被拒绝。
常驻任务还会核对会话管理器的目录。末位交接时，bridge 核对本次选中的执行器与当前注册表，
只向内建工具交付执行参数。同名 SDK 或扩展工具可以使用独立的工作目录。

工具命中首位逻辑改写时，原生 before 回调检查改写后的参数。命中末位交接时，回调先检查
原参数，放行后 AW 再运行 Provider 步骤。两种情况下回调都收到参数副本，改变参数值会
阻止执行。AW 将通过检查的参数写入 Pi 交给工具的对象。其他工具先运行原生回调，
AW 接收回调就地规范化后的参数。AW 拒绝返回 `{block:true,reason}`，
Pi 跳过工具执行与 after。未知工具、参数校验失败、提前取消、原生 before 异常
同样不产生 after；工具执行异常进入 after，携带 `isError:true`。

原 after callback 先执行。AW 按 Pi 的 nullish 字段合并语义观察其替换结果，包含
图片归一化、`isError` 与 `structuredContent`。原回调仅覆盖 content 时，Pi 会删除旧的
结构化输出。原生回调异常只影响当前工具。Bridge 在 Pi 继续前释放已登记的调用，受保护结果使用固定错误消息。
`block` 可携带 Provider 给出的重试理由。Pi 将拒绝结果加入下一次模型上下文。模型重试
会发起新调用，重新通过 before 检查与原生权限检查。

AW after 支持 `observe` 和 `replace_result`。步骤按配置顺序处理同一有效原生结果：
观察器和自定义 Hook 位于唯一、最后的结构化替换步骤之前。只有这个受保护步骤
可返回 `aw_replacement`。工具成功返回一个文本块，且 `structuredContent.output`
与 `content[0].text` 的字符串相同时，适配器在 `result_projection.text_paths` 中声明
这两个 JSON 指针。Bridge 校验两处均替换为同一字符串，其余字段与受检 JSON 一致。
单文本块结果缺少匹配的结构化输出时，沿用单文本投影。仅替换文本会删除旧的结构化输出。

替换成功后，Bridge 在订阅者收到最终事件前，将完整、独立的 JSON 结果写入 Pi 的最终
结果对象。`report` 模式成功替换时也采用该快照，工具随后修改原对象不会改变交付的
元数据。Pi 沿用已有的工具结果消息。Tokenless 跳过媒体、多块及失败结果。观察与压缩均不能回滚工具副作用。

每次准备读取当前 `sessionManager.getSessionId()`，不使用 Agent 的 provider cache
`sessionId`。每次准备生成新的 UUID v4 `invocation_id`，作为全部 before/after 步骤的
标准化 `tool.call_id`。模型原 `tool_call.id` 保留于 `native`；Pi 后续轮次可复用该 ID。
准备阶段固定会话、invocation UUID 与参数快照，直到完成；会话身份中途改变不会串线。Bridge 最多保留 512 个在途准备调用，在原生完成事件清理，包含跳过
after 的取消路径。保留 Pi 顺序准备、并行执行的调度：after 按完成顺序，结果消息
按原调用顺序，不添加全局工具锁。服务保留关联记录的容量仍限制长期 worker；
旧任务 worker 每实例保留最多 1024 个关联（含已关闭的 before/after）。常驻工厂使用
模型产生身份、活动状态回收和可配置并发预算，见[长期会话](resident-sdk.md)。在最后配置步骤之前拒绝会显式关闭
事件，不运行剩余步骤，包含 `on_error:block` 下原生非法 JSON、非零/信号退出及
执行故障。关闭失败会报告，且不会把拒绝变成允许。

影子步骤命中时会开启事件，审批和替换仍按正式步骤的选择条件执行。参数超限时记录影子评估缺口。
Bridge 在登记参数前同时检查事件和步骤的工具选择器。没有步骤命中的事件
不会在 Service 创建审计记录。只要有步骤命中，Service 就按原顺序处理整个事件，
并记录各步骤的跳过情况。两个工具事件都未命中时，
Bridge 在本地核对模型调用与完成事件的身份，工具参数无需发送给 Service。
托管 CLI 按包含 Scope 句柄的完整注册请求检查大小。仅当本地确认请求尚未发出时，下一次调用才能复用注册序号。
仅命中后置步骤时，即使参数超过登记上限，工具也可执行。需要检查或替换的结果会被暂扣。
若执行前就需要检查超限参数，Bridge 拒绝本次调用。

命中的替换步骤失败时，即使配置 `report`，Pi 也会丢弃整份结果并返回固定工具错误。
模型可以继续当前轮，同一会话也可处理下一轮。纯观察步骤的 `report` 故障保留原生交付。
取消、调用身份异常和无法确认的清理失败仍按原有范围传播。
SDK 取消或本地传输上限可能在 helper
确认关闭前终止它；已打开事件随后在原截止时间或 binding release 时终结，不延长
预算。这与已等待完成的策略拒绝路径不同。

## 严格工具输出

为 `scan_tool_output` 配置 `on_error: withhold_result`，要求工具数据进入模型或
Agent 订阅者前完成检查。此路由要求两个 Pi 包版本相同且为正式版，处于
0.84.2–1.5.2 闭区间。24 个已发布配对均通过针对 `Agent.processEvents` 交付边界的
原生最终事件用例；预发布版、混装版本和后续新版本须另行验收后才能启用严格输出。
在提供 `Agent.processEvents` 的 Pi 版本中，对命中严格检查或替换步骤的工具，
AW 抑制 `tool_execution_update`，只交付最终结果。
其他工具保留原生流式更新。

调用 Provider 前，AW 将原生 after 回调覆盖后的生效结果保存为独立的 JSON 快照。
严格检查放行原文时，也在分发前将完整受检快照写入 Pi 新建的最终结果对象，覆盖 nullish 回退及 Pi
原本保留的 execute 额外字段。工具或回调持有的引用在 Provider 调用、清理和最终
交付期间发生变化，不会改变已检查的结果。

PII 检查沿用上述替换流程，并保留受检的原生状态与元数据。检查失败或保留字段包含
敏感数据时，SDK 错误路径丢弃整个原结果并提供固定占位文本。私有 `aw_withheld`
回复只由已审计的 Provider 故障产生，原生 Hook 无法伪造。调用身份异常、取消和无法确认的清理
失败仍会停止受管任务。

## Callback 协议与验证

AW 生成的 binding/config 文件属于前台启动的私有资源。Callback 用字面参数执行
`aw hook --adapter pi`，限制 stdin、stdout、stderr 和等待时间；取消会终止并等待
自己创建的进程组。原生命令输出可为空，或仅包含布尔 `block` 与可选字符串
`reason` 的 JSON 对象，`input.submit` 和 `tool.before` 可阻断。常驻输入通过
`aw scope --action invoke` 携带私有任务句柄，复用相同回复方言。原生命令回复若请求审批或修改工具参数、结果，AW 会拒绝。
非零/信号退出、非法输出按配置的失败动作处理。native Hook 不得伪造
`aw_replacement`；只有通过准入的最后结构化替换步骤通过受保护 AW 配置输出。

默认 AW 检查运行合成 launcher 合同 fixture。独立发布包验收运行真实公共工厂、
真实 Core loop 和自定义工具，使用确定性 stream，不调用模型或云服务。
固定 npm lock 保留包 integrity 和传递依赖：

```bash
cd src/aw
cargo build --locked -p aw-cli --bin aw
mkdir -p target/pi-sdk-validation
cp crates/aw-cli/tests/fixtures/pi/package*.json target/pi-sdk-validation/
npm ci --prefix target/pi-sdk-validation --ignore-scripts --no-audit --no-fund
python3 crates/aw-cli/tests/fixtures/pi/public-smoke.py \
  --aw target/debug/aw --root target/pi-sdk-validation
```

脚本记录命令、PID、截止时间，验证允许/拒绝的副作用、两个 Hook 的等待、工具
失败、已有 callback 参数修改/结果替换、两会话与并行完成身份、失败策略、完整
Audit 链核验、binding 释放与 socket 删除。Linux UDS 的 state 路径须保持足够短。
这是 SDK 验收，未验原生 CLI、业务部署、模型或远端执行器。

## Tokenless 验收

复用同一固定 SDK 目录，构建实际 Tokenless CLI 和 Providers：

```bash
cargo build --locked --manifest-path ../../providers/tokenless/Cargo.toml
cargo build --locked --manifest-path ../../providers/agent-sec-core/Cargo.toml
cargo build --locked --manifest-path ../tokenless/Cargo.toml \
  --target-dir target/t -p tokenless-cli
python3 crates/aw-cli/tests/fixtures/pi/tokenless-smoke.py \
  --aw target/debug/aw --root target/pi-sdk-validation \
  --tokenless-provider ../../providers/tokenless/target/debug/aw-provider-tokenless \
  --tokenless-cli target/t/debug/tokenless \
  --sec-core-provider ../../providers/agent-sec-core/target/debug/aw-provider-sec-core
```

这里运行真实 SDK、AW、Tokenless Provider 和 Protocol v2 CLI，改写由 CLI 内置的
RTK 生成。模型 stream、bash 工具及 scanner backend 使用确定性 fixture，不执行建议的
shell 命令。验证选中的压缩进入模型上下文、新重试重新通过 sec-core、RTK 已处理结果
保持不变。两个遥测 sink 均关闭，状态只位于指定测试 root。8 个 Bridge 授权与
结果字段边界用例也通过默认 Rust Pi 门禁运行。

## 输入验收

```bash
cargo build --locked --manifest-path ../../providers/agent-sec-core/Cargo.toml
python3 crates/aw-cli/tests/fixtures/pi/submission-smoke.py \
  --aw target/debug/aw --root target/pi-sdk-validation \
  --sec-core-provider ../../providers/agent-sec-core/target/debug/aw-provider-sec-core \
  --output target/pi-submission
```

此入口运行 Pi 1.3.0、AW 和真实 sec-core Provider，模型使用本地 HTTP 端点，扫描使用
受控 CLI。覆盖原文保留、风险/PII 拒绝与恢复、Provider 非零退出/超时/非法输出的
block/report 语义、input/context/provider-request 扩展拒绝、其他输入入口、并行会话/并发 prompt、abort/dispose
及资源回收。模型端点独立断言被拒输入不得到达。扫描夹具不代表 sec-core 规则效果或
业务镜像验收。

```bash
python3 crates/aw-cli/tests/fixtures/pi/strict-smoke.py \
  --aw target/debug/aw --root target/pi-sdk-validation \
  --sec-core-provider ../../providers/agent-sec-core/target/debug/aw-provider-sec-core \
  --output target/pi-strict-output
```

此入口使用真实 SDK、HTTP 模型传输和 sec-core Provider，scanner 为受控 fixture。
覆盖敏感文本跨 chunk、AW 安装前注册的原生事件订阅、模型请求、保留 metadata、
工具及 callback 错误、扫描故障、取消、下一次输入和新任务。
