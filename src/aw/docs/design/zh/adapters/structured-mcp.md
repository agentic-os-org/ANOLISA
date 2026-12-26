# 结构化 MCP 派发

[English](../../en/adapters/structured-mcp.md)

受管 SDK 边界在进程内 handler 或远端 `tools/call` 执行前授权实际 MCP 参数。
策略沿用 `tool.before`、`tool.after` 步骤及工具选择器。需要代码扫描和远端授权时，
将二者分别配置为步骤；Adapter 不添加隐式 Provider 调用。

## QwenPaw 2.2.2.post1 / AgentScope 2.0.10

AW 的 `aw-native` plugin 加载后，应用可将已连接的原生 `MCPClient` 转为受管工具：

```python
from agentscope.tool import Toolkit
from plugin_aw_native.aw_mcp import managed_mcp_tools

tools = await managed_mcp_tools(client)
toolkit = Toolkit(tools=tools)
```

将该 Toolkit 交给既有受管 Agent 工厂组装的 Agent。原生 client 的连接及关闭生命周期
由应用持有。helper 解析固定工具列表，发现结果变化时由应用显式刷新。
动态 `Toolkit(mcps=[client])` 发现保留既有原生行为，不安装此实际调用边界。

helper 调用实际 `MCPClient.list_tools()` / `get_tool()`，保留完整输入 schema、
annotations 和原生权限检查。resident 在 PreTool 前捕获已选工具；MCP 工具在
`ClientSession.call_tool()` 前再次比对 descriptor、连接、解析后参数及活动 invocation。
每个 invocation 允许一次 MCP 调用。身份缺失、参数或 descriptor 变化、重复进入、
取消及已退休的归属均失败关闭。无状态 client 在同一受管操作内创建原生 session；
有状态 client 保留既有 session。

`native.aw_mcp_context` 包含 `server`、原始 MCP `tool`、模型可见 `subject`、
`parent_tool_call_id`、以 scope 内 invocation 序号表示的 `generation`，以及
`identity_scope: model_tool`。这些字段来自实际原生工具及 resident 上下文，
不会通过模型工具名的字符替换反推 server/tool。Pre/Post 各由现有 resident 执行一次；
MCP 边界只核验实际派发，不重复调用阶段。

原生渲染保留文本、媒体和错误状态；完整 MCP `CallToolResult` 同时保存在
`ToolResponse.metadata.aw_mcp_result`，包括 `structuredContent`、`isError`、
内容块及扩展字段。完整回执经过既有 lease 脱敏器及 Post 屏障。选中的
`withhold_result` 失败会阻止交付及后续派发。取消通过原生 Coordinator 排空本地
client 调用；远端操作的取消及清理由远端 server 持有。

## Qoder SDK 1.0.56 / Worker 1.1.78

普通常驻 Query 使用原样 SDK/Worker。公开 PreToolUse 检查捕获当时可见的输入，
后续原生 Hook 与权限改写没有最终执行前再次检查；Post 策略记录保留已检查的快照。
调用身份、取消和回调退休检查继续生效。

原生 SDK 进程内 server 的模型策略回调委托到 SDK handler 边界。SDK 先解析输入
schema，AW 随后捕获实际 handler 与解析后的参数，登记具有 Query 身份的子调用并
执行 Pre 检查。handler 完成后先让 SDK 继续输出 schema 校验与异常转换，形成最终
响应，AW 对此响应执行 Post 后才允许 dispatch 返回。受跟踪的 handler/响应屏障
在取消和 finalizer 执行期间保留归属；严格 Post 在交付前关闭原生 transport。
AW 在运行时包装 `executeToolHandler`，核验原生派发实际选中的注册对象，并在 Pre
检查期间固定 callback。等待派发时注册对象被替换，本次调用在 handler 执行前拒绝；
后续请求可使用新注册对象。handler 进入前的原生 schema 错误保留错误回执并执行 Post。
Query 关闭后原生 server 可继续复用。

使用 AW 受管 Qoder bridge 既有的 `createSdkMcpServer()` 导出。工厂接受
`parentIdentity: "query"`（默认）或 `"required"`。固定 Worker 在 MCP 派发边界
未传递父模型身份，因此 `required` 在创建原生 server 前拒绝。

Worker sender 向控制通道传递 `{subtype: "mcp_message", server_name, message}`。
`SDKControlMcpMessageRequest` 使用同一字段；SDK 的
`QueryRunner.processControlRequest()` 将 `message` 转发到进程内 MCP transport。
这些合同提供 Query 归属及实际 server、tool、参数，未携带模型工具 ID。
需要父模型身份的接入必须在该派发点提供可信 Worker 生成的身份，并绑定到已登记的
原生模型 invocation 和代次。相同参数、命令拼写及派发顺序无法提供该证据。

`native.aw_mcp_context` 明确报告 `identity_scope: query`、
`parent_tool_call_id: null`、`parent_query_id` 及执行 `generation`。AW 登记新的
子 invocation，快照授权参数，核验原生 parser 派发与 schema 输出，每张 handler
票据仅消费一次。handler 函数在工厂构建时捕获。原生 MCP schema、annotations、
结构化错误及多模态结果 envelope 保留 SDK 语义。结果在 Post 前复制，后续变更无法
替换已检查结果。resident 在执行及交付前核验取消与代次，并在退休登记前排空原始
handler 的 finally。

受管工具的原生 AW 策略回调委托给实际 MCP 边界；应用原生 Hook 和权限检查继续执行。
配置的每个 AW 阶段只在实际调用点执行一次。非受管 server/tool 上下文沿用普通原生
策略回调。委托依赖固定 Worker Hook 中的 `mcp_context.server_name` / `tool_name`
识别受管工具；这些字段属于原生元数据，与模型提供的工具参数分开。后续 control 请求
仍须通过实际调用的身份及参数检查。原生元数据合同变化时，需要重新验证两个边界。
已安装的 `resident.executionOwner` 以私有执行 lease 包裹原始 handler
Promise，并在 Post 前对完整结果脱敏；Query owner 负责提供及关闭该 owner。

### 远端客户端与结果交付

[远端工厂](../../../../../../docs/developer-guide/zh/aw/agents/qoder-sdk.md#远端-mcp-客户端)
为一个常驻 Query 注册固定的一组 SDK 工具。服务器键必须与已连接的客户端匹配。
使用英文字母、数字、下划线或连字符。保留 `__` 作为分隔符，服务器键末尾不得使用下划线。
工具名还可以包含句点。AW 使用 `mcp__<server>__<tool>` 作为策略匹配名。
可信控制帧分别提供服务器名和工具名。

常驻进程从 Query 的原生消息获取必需的会话身份。两个阶段记录相同的 `session_id`、
本次子调用新分配的 `tool_use_id` 和 Query 级 `aw_mcp_context`。
应用把 HTTP、SSE 或 `mcporter` 回调绑定到该服务器，并管理连接和权限。
每个工具只注册一次。为外层 Bash 策略使用独立选择器。
Worker 直连和 Shell 命令缺少可核验的内层派发证据。
公开 Hook 在准入时拒绝强制扣留结果的要求。

工厂创建的工具通过 `aw_mcp_context` 报告身份。已解析输入的原生 SDK 回调保留
`mcp_context` 标记。受管工厂将 `tool.before` 最终获批的参数交给 SDK 解析 schema。
解析结果完全匹配后，回调才会执行。工厂外注册的原生 server 已经解析了输入。
若强制改写选中其工具，AW 在确认 Scope 前拒绝该 Query。
最后一个 Pre 步骤即使跳过该工具，其回执仍可能携带改写。
派发前发生拒绝、改写回执丢失、强制检查失败、取消或归属失效时，客户端调用次数为零。
派发后，客户端通过信号接收取消请求。远端执行能否终止取决于传输层。

仅观察时，`tool_response` 保留 JSON-RPC 响应。选中改写步骤、结果只有一个文本块且
不含 `structuredContent` 时，AW 将完整的 `CallToolResult` 交给已有的
`/content/0/text` 投影。Adapter 将序列化回执与原始结果比对，只复制获批的文本。
RPC ID、`isError`、注解和元数据保持不变。多块内容、媒体、RPC 错误和应用可读 JSON
均无获准的改写槽位。加入投影后，若归一化事件超过 1 MiB，Adapter 会移除投影并通知常驻进程。
强制改写缺少投影时，即使最后一个改写步骤为可选，AW 也会停止该 Query 的交付。
`withhold_result` 检查失败时，AW 同样停止交付。
若选中的改写步骤均采用 `best_effort` 和 `report`，AW 保留原始信封，并输出不含结果数据的诊断。

## 验收

`remote-mcp.test.mjs` 通过本机 HTTP 回环客户端核验并发 Query 归属。
CLI 测试 `remote_mcp_authorizes_once_and_adopts_checked_slots` 使用真实 AW Service
和模拟的 SDK、Provider 与客户端。固定版本的 SDK 解析器测试核验参数改写和文本交付。
这些测试未使用托管模型或在线 `mcporter` 服务。

`qwenpaw/native_mcp.py` 使用真实 MCP 协议 session、原生 Toolkit parser 及
QwenPaw Coordinator，覆盖拒绝后 server 零调用、篡改、并发归属、取消、完整结构化
错误和媒体。`qwenpaw/native_mcp_service.py` 增加真实 AW scope/Host/Provider，
核验身份及原始 envelope 到达两阶段且各执行一次。`qoder_sdk/parser.test.mjs`
使用固定真实 SDK parser、MCP server 和 fixture transport 核验身份、拒绝、schema、
取消及代次。仓库 native matrix 自动执行在线 Qoder daemon/Hook、reload 和严格 Post
测试。在线受管 MCP 的允许、拒绝、严格 Post 及取消目前保留独立人工容器验收证据，
记录在 PR 中，尚未纳入定时矩阵。部署候选须重跑这四项，核验原生 Hook 委托、真实
handler 进入、私有结果脱敏和原始 finalizer 排空；纳入 native matrix 的工作由 #9071
继续跟踪。
