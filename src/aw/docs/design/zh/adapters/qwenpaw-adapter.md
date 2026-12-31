# QwenPaw App 适配器

[English](../../en/adapters/qwenpaw-adapter.md)

AW 通过原生 middleware 和 Coordinator 管理工具调用，已验证基线为
QwenPaw `2.2.2.post1` / AgentScope `2.0.10`。普通 `aw run` 为每个 Agent 请求创建共享 SDK 任务作用域。
原生权限、调度与模型配置由 QwenPaw 负责。

## 应用自有挂载

配置式公开挂载遵循[生命周期归属](../architecture-boundaries.md#生命周期归属)。
仅有工具策略时，模型可在挂载前开始推理。首次到达保护边界时有一次限时等待。
首次超时或曾经挂接成功后，连接不可用期间的新请求局部拒绝工具，直到控制器恢复。
显式输入检查仍可拒绝无法核验的本次提交。

任务已有可信策略时，远端监视、调用登记或回调失效仍保留原生收尾。
无法执行的必需检查仅拒绝对应操作，未经核验的受保护结果及中间分片保持隐藏，
未命中工具按本轮快照继续执行。新回复独立取得策略。远端释放确认失败时，
已排空的任务退出派发，由 SDK 控制器继续处理释放。

下文的进程级清理限制适用于托管执行及私有凭据归属。公开 SDK 请求独立准入。
原生装配、身份及排空检查仍保护相应资源。有活跃原生任务的 Agent 不能将其复用为新请求。

## 准入与身份

App startup 回执确认插件加载。在 `AgentBuilder.build` 返回 Agent 前，AW 检查实际
安装的 reply、acting middleware。构造守卫要求恰好一个 resident middleware 和一个
Coordinator。QwenPaw 会记录并跳过普通插件工厂异常；AW 必需工厂异常、中间件缺失或
Coordinator 缺失均使 Agent 构造失败。Resident middleware 位于 Coordinator 之前。

QwenPaw 2.1.0 通过 `agent.state.session_id` 提供会话标识。插件在该 ID 的首次已准入 `on_reply` 观察 `session.start`。同一插件实例下的各 Agent 中间件共享已观察的 ID，纯文本回复也能触发会话开始。

每个请求通过与 Claude SDK 共用的 CLI 传输和服务调用账本取得已确认的子作用域。
原生派发取得新的 `aw_invocation_id` UUID，`tool_call.id` 保留 QwenPaw 原始 ID。
服务按 UUID 关联事件，适配器只保留活跃原生调用的所有权记录。原生执行前精确比较
参数，包括大于 `2**53` 的整数，再进入共享协议的数值归一化。准入复用原生 Toolkit 的解析器和工具 schema，
保留空输入及修复语义。Toolkit 在实际派发前再次核对有效参数。调用身份一致、工具
尚未执行时，参数不符只拒绝该调用。前台流收到一次经审核的终态错误正文，模型收到
工具响应后可继续当前轮次。调用身份变化或执行后发现参数变化会使所属 Agent 失败。
过期回调和已回收的作用域不能派发。外层派发核验完成后，嵌套 Toolkit 调用使用自身参数。

配置后置策略且没有前置步骤选中当前普通原生工具时，应用中间件可以在执行副本中准备参数，例如附件暂存路径。
Coordinator 保留原始请求。AW 在派发前登记最终参数，后置检查使用这份参数。
命中前置检查、MCP 绑定或私有执行时，仍须遵守准入时的参数约束。
输入超过登记上限时，需要前置检查的调用会被单独拒绝。仅需后置处理的普通工具可以执行，无法完成选中的结果保护时暂扣正文。

存在 offload 工具时，请求作用域继续保留。原生流、原生 Hook 和 Coordinator 清理
全部结束后回收调用；请求释放等待所有活跃调用排空。顺序完成的调用及时释放账本
记录；历史累计 512 次限制仅保留在旧 reloadable 路径。活跃容量饱和时拒绝新调用，
已有调用排空后可恢复准入。

## 模型发送

启用检查的常驻回复临时包装本 Agent 的 `_call_model`，并在末尾追加 `on_model_call`
中间件。共享的 AgentScope 传输层将每次完整缓冲的 Chat Completions POST
绑定到一次推理。回复已确认的 Scope 依次执行 `model.before_request` 步骤，
用正文摘要和请求元数据完成检查后发送同一个请求。
App 工厂在 OpenAI 模型外包装用量统计、重试和可选的备用模型链。
中间件为本次推理复制这些包装，在各 OpenAI 模型上绑定受检客户端，直到流消费结束。
流内重试和备用模型发送均经过同一检查，拒绝时终止这两条路径。
回复结束、拒绝或取消时恢复原绑定。参见[验证版本与限制](../../../../../../docs/developer-guide/zh/aw/agents/qwenpaw.md#检查模型请求)。

## 原生结果与取消

Before Hook 按配置顺序执行；After Hook 按注册逆序执行，保持最终结果替换顺序。
AW 拒绝产生原生 denied `ToolResponse`，执行已准入的 After Hook，工具函数不会进入。
Resident 传输保留拒绝文本，包括 Tokenless 重试参数及原生命令解释。
原生权限检查继续位于 acting middleware 之前。

适配器包裹 Coordinator 的 `_run_tool_with_hooks`、`_begin_offload`、
`_finalize_completed` 与 `_supervise` 接点，等待受 shield 保护的原生 After Hook
真实结束、生成器耗尽，并将 offload 所有权保留到后台处理和完成回调结束。原生 shutdown
与嵌套清理共用十秒截止时间，包含取消后的排空。
后台结果保存在私有完成 entry 中，处理器及全部 completion handler 成功后才发布。
Handler 收到该私有 entry，保留原 context、task 和 stream。工具在 Hook 结束后关闭
原生流，completion handler 可以等待 offload handler 启动的订阅者退出。公开 SSE 在
结果发布或失败条目移除后发送 `done`。发布前也会等待 offload 通知回调完成。
回调失败时不发布缓存结果或提示。核验通过的结果发布早于账本退休：后续 finish/release
失败会封锁 worker 新活动，已经提交的已核验结果仍可读取。
并发退休路径共享一次 finish 确认；确认失败会封锁 worker。确认原生工作排空后，
即使服务确认失败也释放本地凭据；原生工作尚未结束则保留 lease 并封锁新请求。
公开 `reply_stream.aclose()` 与 `agent.close()` 等待被中断的前台工作清理后释放 scope。
若等待方收到取消且底层清理成功，当前请求继续传播取消，同一 worker 仍可准入新 Agent。
底层清理失败或清理超时会停止该 worker 的新请求准入。
正常请求关闭保留 offload，直到原始回调完成。Offload 与 completion 回调异常在进入
原生日志前移除敏感内容，并将所属请求标记为失败。

使用 `on_error: report` 时，若已确认并审计 Provider 故障，SDK 的纯观察步骤记录错误后继续。
结果替换失败时，AW 丢弃未经检查的响应，向模型和前台流交付固定的工具错误，同轮可以继续调用工具。
SDK 延迟连接在任务准入前超时时，当前工具收到未执行提示。取消、归属不明和清理失败仍按原范围隔离。

显式配置 `withhold_result` 时仍执行严格交付检查，检查失败可停止后续派发。
reloadable 和原生命令步骤不支持该动作。`tool.after` 不支持 `block`。
事件与步骤选择器共同决定哪些工具暂扣流式 chunk。
公开挂载在检查和观察都未命中时可跳过整个工具事件。托管执行保留已登记的回调。
事件一旦开始，适配器将完整回调交给 Host，使跳过的步骤推进有序执行状态。
若入参过大导致命中的严格检查无法登记，AW 在执行前停止派发。Host 确认 skip 前的
传输失败仍采用已准入的失败动作，包括 withholding；本地流选择不会豁免该动作。
受支持的文本替换保留响应外壳、状态与结构化字段。

Coordinator 在派发前等待原生 `before` 回调。不带系统错误码的 `PermissionError` 表示拒绝本次调用。
受跟踪的任务返回内部标记，后续等待该任务时可以正常完成。适配器在任务外向 Coordinator 抛出固定的拒绝信息。
原生日志不会包含原始异常详情。拒绝结果与其他派发拒绝经过相同的结果检查。

托管执行中，其他原生 Hook 异常、所有权异常及清理异常会封锁 Agent。AW 明确加强 QwenPaw 的记录后继续
行为：凭据终结器或原始 Hook 状态不明时，吞异常接点不能将其转成成功结果。
其他原生 Hook 保留顺序及正常返回值。清理超时后取消并短暂等待所属任务，仍未结束的
任务保留至可收取其最终异常；不会无截止时间地等待。清理超时还会在进程范围内
封锁新请求及派发，包括新构造的 Agent；修复原因后重启 worker。其他原生 Hook
故障封锁所属 Agent。

## 任务私有执行扩展

应用可在 `ctx.aw_execution_factory` 提供返回 `PrivateExecution` 的异步上下文管理器，
并声明 `ctx.aw_environment_version = 1`。原生工具启动子进程时显式将
`execution_environment()` 传给 `env=`。任务上下文会传递至 Coordinator 创建的后台任务；
AW 不向 `os.environ` 写入任务凭据。缺少声明的原生接点时，在作用域创建前拒绝准入。

Lease 分别提供 Hook 环境和结果脱敏函数。结果脱敏先于原生 After Hook、AW 对外 Hook
及受支持的输出处理。私有 lease 会对公开 reply 和原生流订阅者暂扣中间 chunk，
包括 report 模式请求；脱敏处理累积后的终态响应，避免跨 chunk 拆分的凭据泄漏。
脱敏函数必须幂等：重复处理已脱敏内容时保持其内容不变；多个交付及 Hook 边界会重复调用它。
脱敏函数必须保留授权所依据的工具参数，改写参数会拒绝调用；
凭据通过私有环境传递。成功、拒绝、故障和取消路径均在任务排空后执行 lease 清理，
AW 清空自身持有的环境与凭据字典。凭据文件创建、进程失主清理及应用部署接入由应用
lease 实现负责，需单独验收。

版本化租约字段及显式消费者要求见[私有执行租约](private-execution.md)。

## 入口与兼容边界

每次启动使用独立的 `plugins/aw-native-<uuid>` 目录与 manifest ID，保留已有
`aw-native` 插件及其配置。原生 App 负责加载 `config.json`，沿用自身默认值、校验与
更新行为；AW 不解析或改写该文件，退出时仅删除自身拥有的目录。
挂接记录保存生成的 ID，用于原生 API 安装和卸载；已有固定名称挂接记录仍可卸载。
使用已初始化的绝对 `QWENPAW_WORKING_DIR`
和 App/API 入口；ACP、TUI、多 worker 启动仍在本适配器准入范围之外。

降级 AW 前，使用创建挂接的版本卸载调用方自管 App 的挂接。AW 自行启动的 App 应先
停止，等待临时插件清理完成，再切换二进制。

`--reloadable` 要求下游 acting 中间件保持工具名和调用 ID。AW 在进入中间件时选择保护范围。
下游将别名改派到其他工具可能泄露分片和终态原文。请在进入 AW 前解析别名，或使用会校验派发身份的 resident 模式。

在 `--reloadable` 模式下，工具开始回执携带当前结果替换规则的选择条件，工具占用期间策略版本保持不变。
命中的工具暂扣普通、错误和中断分片，原生清理结束后交付一份审核后的分片和终态响应。
检查成功且无需替换时可以保留原文。检查失败、无法确认或缺少终态响应时，返回固定工具错误。
纯观察和未命中工具保留原生流式交付。保护范围限于经过 acting 中间件的输出。
旧插件可能提前发布分片，启用替换前须同步升级 Service、CLI 和插件并重启 App。

`--reloadable` 保留既有整请求/工具 busy 跟踪及策略更新行为，其 binding 无法创建
resident 子作用域；混合启用两种模式会明确失败。普通 resident 子作用域确认后启动
已配置的有界观测，关闭时释放来源关联声明。原生回调沿用既有 QwenPaw 身份核验；
来源查询不可用时保留 unknown 覆盖。reloadable 证据采集行为保持原状。

原生权限拒绝和外部执行工具在 acting middleware 前完成，因而不产生 AW 工具回调。
零步骤的普通配置仍会安装 resident 准入及清理 middleware。

## 验证

每 PR 的 `qwenpaw` Rust 目标通过 `AwPlugin.register`、工厂及安装守卫加载实际
暂存插件，贯通 `aw run`、配置准入、Scope CLI、服务和 Provider。原生框架替身用于
隔离启动接线，覆盖 withholding 失败、report 继续、工具前拒绝、注册失败、清理和
reloadable 拒绝；真实固定版本的生命周期语义由下述独立套件覆盖。

`native_resident.py` 运行已安装的 AgentScope acting 链、QwenPaw Coordinator 和实际
middleware 构造函数。传输替身用于隔离验证原生顺序、严格 Post 失败、取消、offload
收尾、输入完整性、私有环境/脱敏、容量恢复及连续 1,025 次调用。
`native_resident_service.py --bin <directory>` 将相同 Coordinator 接至真实 Scope CLI、
服务和 Provider，验证拒绝及完成排空。原生矩阵继续保留既有 middleware、reload 和 App 套件。

`native_app_reload.py` 还通过本地模型运行普通常驻 App，在同一 profile 中对照原生与
AW 行为，检查用户插件、原生初始化后的配置字节、策略切换、范围外文件工具的成功与错误，
以及 MCP 动态创建、环境更新、原生拒绝和删除。原生初始化可能规范化自身配置；
对照测试先记录这一行为，再安装 AW。

Middleware 构造原样转发原生工厂参数。面对收到最终响应或错误 chunk 后停止拉取的
Coordinator，AW 先耗尽并关闭底层工具生成器，再交付终态，确保工具清理先于后置 Hook、
结果交付和 scope 释放。准入继续验证实际接点，不依据版本字符串拒绝接入。

这些确定性用例无需模型凭据。完整 App 部署、应用凭据生命周期、真实安全后端组合及
生产流量验收在整套 SDK/MCP 接入完成后单独执行。

## 源码参考

初始插件接入基于 QwenPaw 固定提交 `3822ec7`：
[plugin API](https://github.com/agentscope-ai/QwenPaw/blob/3822ec7173d17cf37c8a02f51d3ed5628079e86e/src/qwenpaw/plugins/api.py),
[App startup](https://github.com/agentscope-ai/QwenPaw/blob/3822ec7173d17cf37c8a02f51d3ed5628079e86e/src/qwenpaw/app/_app.py),
[AgentBuilder](https://github.com/agentscope-ai/QwenPaw/blob/3822ec7173d17cf37c8a02f51d3ed5628079e86e/src/qwenpaw/runtime/builder.py).
当前 resident 验收使用 `tests/native-matrix.json` 声明的已安装
`qwenpaw==2.2.2.post1` 和 `agentscope==2.0.10` 制品，包括
`qwenpaw.tool_calls`、`qwenpaw.agents.react_agent` 与
`agentscope.tool._toolkit`；调整版本时须重新验证这些原生接点。
