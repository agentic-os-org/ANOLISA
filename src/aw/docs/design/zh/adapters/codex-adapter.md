# Codex CLI Adapter

[English](../../en/adapters/codex-adapter.md)

`codex` Adapter 通过 `aw run` 将本地 Codex 进程接入共享 Service 和 Provider 链。
`aw connect` 为 UserPromptSubmit、PreToolUse 和 PostToolUse 各写入一个稳定的 AW 命令 Hook。
会话、模型、沙箱、审批和原生 Hook 调度由 Codex 管理；AW 负责启动准入、单个 AW 命令内
Provider 步骤的有序执行及允许或阻断结果。

安装有一个明确的发布边界：原子交换或首次不覆盖写入之前，观察到取消会保持当前 Hook 不变；
发布提交后，即使收到取消，也要完成同步和验证。被替换的 inode 持续保留，供未参与 AW 锁的
原生编辑器完成晚写入。任何保留备份都会阻止后续安装，包括无变更成功路径，直至操作者完成协调。
备份的存在构成跨崩溃的持久恢复状态；当前 AW 定义匹配不能证明旧内容已经协调。
人工确认步骤见[接入指南](../../../../../../docs/developer-guide/zh/aw/agents/codex.md)。
取消、发布失败和连续重装按状态转换组合测试。

启动前检查记录 CLI 报告的版本，并核对公开 Hook 清单、启用状态、信任状态和 AW 定义。
0.163.0 和 0.166.0 已有原生验收证据；普通启动入口在运行时探测能力。必需的
`tool.before` 还会拒绝其他 PreToolUse Hook：Codex 并发运行匹配的 Hook，可能在 AW 检查原始输入后执行其他 Hook 的
`updatedInput`。非必需检查保留这种原生组合，证据仅对应原始输入。

使用普通本地 app-server stdio 入口时，AW 沿用继承的 stdin/stdout 传输并检查同一套启动
Hook 清单；探测进程和正式进程均携带 Codex 远程控制禁用标记。0.166.0 在启动后报告禁用状态。
两个已验证版本在新线程沿用启动工作目录与原生配置时，均执行提示词、工具前后 Hook。
app-server 接受客户端 RPC 覆盖线程与轮次的工作目录和配置；原生实验中，
`thread/start.config` 关闭 Hook 后绕过了 AW。启动准入因此只覆盖受信、固定配置的客户端；
任意 app-server RPC 还需要独立的受控请求边界。

0.166.0 网关入口接受六个独立的模型 Provider `-c` 参数，包括数字回环端口和存放
Bearer 密钥的环境变量名。五项 Provider 设置须归属 `model_provider` 指定的 ID。
转发器在启动时取得已校验的 ID，拒绝指定其他 `thread/start.modelProvider` 的请求。
库存查询使用正式启动的 argv、cwd 和 HOME。经审查的原生定义
哈希可按新 HOME 的路径生成信任条目。每个 worker 都检查实际生效的配置层，各 HOME
使用独立的实例身份与清单结果。

协作 worker 无法精确表示结果中的数字时，命中正式步骤会拒绝回调。仅命中影子步骤时保留原生交付，
并向标准错误输出写入诊断。Service 不接收舍入后的数据，该事件没有评估记录。

绑定记录的入口为 `app-server-gateway`。stdio 转发器接受整数请求 ID，
最多保留 128 个待响应请求和 1024 个线程 ID，单帧上限 4 MiB。转发器允许创建新线程，从原生响应中
登记线程 ID，拒绝能够恢复其他配置或注入 Hook 的请求。未知请求收到协议错误；
服务端发起的动态工具或审批请求收到不支持该方法的响应。原生通知按原数据转发。
协作入口 `gateway-worker` 在原生初始化后绑定 Node PID。离线描述符
`codex-gateway-hooks` 要求服务可用。确认 Ready 前，worker 核对已审查的可执行文件
与 Provider 选择，在实际子进程的 stdio 上查询 `hooks/list`、`config/read`。
原生初始化响应标识 0.166.0 版本。每个新 Task 确认前会按自身路由重新核对清单。

两种入口共用已安装的命令定义和原生信任键。worker 向子进程传入私有 Unix socket
和独立凭据；生命周期、提示词和工具命令经同一回调进入该线程的 Task。worker 顺序执行
准入步骤并返回 Adapter 生成的原生退出码和决定。每轮开始前读取 Scope 核实服务仍可用，
收到原生轮次完成通知后释放 Scope。

Adapter 以会话和工具调用身份标准化原生事件。单个 AW 命令经 Service、Host、Provider
依次执行准入步骤。工具执行前的阻断使用 Codex 原生拒绝状态；允许结果仍由原生审批决定。
Codex 0.163.0 和 0.166.0 可将 PostToolUse 的 `continue:false` reason 用作普通模型请求中的文本。
结果替换和失败扣留共用交付检查。0.166.0 使用固定的直接工具模型目录，检查两个
Code Mode 特性的实际状态，并要求 PostToolUse 只有 AW 处理器。每轮开始前，worker
按已加载的线程 ID 调用 `hooks/list`，核对创建线程时的策略修订。原生 shell 使用隔离
环境；回调客户端在发送凭据和输入前验证私有套接字 inode 及 Linux 对端 UID。

命中替换步骤后，如果检查失败，`report` 和 `withhold_result` 都向模型返回
`AW result withheld`。工具已经执行，模型可以继续调用下一个工具。检查成功且只返回观测时保留原结果。
配置 `withhold_result` 时，缺少可投影文本的命中结果也会暂扣。
PostToolUse 最多接收 4 MiB，用于识别超过 1 MiB 事件上限的无关结果。命中的检查仍受事件上限约束。
协作 worker 也可读取最多 4 MiB 的 PreToolUse 回调来识别工具。已有本轮策略时，
即使参数超过 1 MiB 或包含 JavaScript 无法精确表示的数字，无关调用仍可继续。
命中的检查和审批仍要求参数在限额内且能无损表示。跳过观察时记录缺口。
协作 worker 挂接不可用时，若能核验直接工具模式和独占、可信的 PreToolUse，
仍可继续对话。拿到有效策略前，PreToolUse 拒绝工具调用。已配置输入检查时，
未经检查的提示词仍会被拒绝。已准入轮次中途失联时，只使用该轮固定的工具选择条件。
已核验独占 PostToolUse 时，仅配置结果处理的工具继续由 Codex 派发。Service 无法检查
结果时，本地命令暂扣受保护结果。必需的前置检查和审批仍可拒绝本次调用。
Service 按 Scope 限制关联事件数量，已完成轮次不占用后续轮次的额度。生命周期观察和
释放失败保留原生轮次的完成状态。无法核验原生拒绝能力时，worker 拒绝准入。

Codex 仍在 Hook 前捕获和记录
部分原结果，原生 Hook 命令失败时也可能交付原文；完整结果保护需要另行验证交付门禁。

凭证协作模式下，控制器移除自己的 Bash PostToolUse，在带鉴权的 Responses 网关调用
业务实时凭证脱敏器。AW PostToolUse 先处理原始结果并应用准入的 PII 策略。网关逐一脱敏
字符串工具结果及结果数组中的文本块。网关默认拒绝内联图片。显式启用图片转发后，
网关校验图片的字段、编码和文件签名，再将处理后的请求传给上游发送器或 Chat 转换器。
网关拒绝后停止转发。AW Hook 审计和网关的扫描数、变更数分别记录两个阶段。
Shell 的 `aggregatedOutput` 和 MCP 的 `item/completed.result` 位于 Hook 前。
[原生验收用例](../../../../tests/codex_gateway.py)检查这些通知、模型请求、错误的信任哈希和被拒绝的 RPC。

Codex PostToolUse 的公开审计根据 MCP `isError`、结构化退出码等显式字段，以及已识别
MCP `CallToolResult` 载荷中省略 `isError` 默认成功的语义确定 `resultStatus`。shell 的
纯字符串 `tool_response` 缺少退出状态时，审计保留 `aw.native_metadata_unavailable`，
导出该事件链时返回 `projection_unavailable`。

配置步骤见[接入指南](../../../../../../docs/developer-guide/zh/aw/agents/codex.md)，
支持的效果见[能力参考](../../../../../../docs/user-guide/zh/aw/capabilities.md)。
