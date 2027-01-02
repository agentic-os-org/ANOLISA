# Headless 模式

[English](../../../en/cosh-ng/core/headless-mode.md)

安装后的 `cosh` 可以运行一次有界、非交互 Core 任务。独立的
`cosh-core --headless` 继续保留面向现有客户端和前端适配器的 JSONL 协议。

## 公开单次任务

`cosh --headless` 可以只做问答，也可以按需授权工作区文件、宿主命令或 MCP 工具。
完整参数可用 `cosh --headless --help` 离线查看。
`--file-tools` 和 `--exec=host` 是两项独立授权：可以只开文件、只开命令，
也可以两者都开。

任务输入是一个非空 UTF-8 参数；传 `-` 时从非 TTY stdin 读到 EOF，上限
1 MiB。直接传问题不会消费 stdin。

在符合条件的阿里云 ECS 实例上，未配置 Provider、端点或凭据且已开启自动接入时，
Cosh 可以用实例身份调用模型。配置了 `auth_source = "ecs_identity"` 的 Provider
也会检查实例资格和自动接入偏好。参见 [ECS 免配置接入](providers.md#ecs-免配置接入)。

### 使用 MCP 工具

用 `--mcp SERVER` 指定本次任务可用的服务。每个服务传一次参数。

```bash
cosh --headless --mcp inventory --mcp metrics --output json \
  '用 inventory 和 metrics 工具检查实例状态'
```

服务定义来自系统或用户的 [MCP 配置](../mcp.md)。Cosh 只连接点名的服务，
并应用各服务的工具白名单和任务审计策略。本地 stdio 服务还须提前建立
启动信任，并符合部署的宿主执行策略。`--mcp` 与 `--exec=host` 和
`--file-tools` 各自授权。MCP 服务按自己的权限访问资源。任务超时包含
服务启动和工具调用。任务退出前最多额外用 500 毫秒关闭 HTTP 会话。
本地任务取消后，MCP 服务仍可能继续执行它已接收的工作。
选中的服务之间如果有工具名冲突，任务会在启动阶段失败。服务不可用或未授权时返回 `mcp_unavailable`，
部署策略禁止启动 stdio 服务时返回 `execution_forbidden`。

MCP 文本结果超过预览上限时，Cosh 可以脱敏并留存已接收的文本和结构化结果。
Agent 先收到预览和结果 ID，再用 `read_tool_result` 按每页最多 4 KiB 回读，
或用 `tail: true` 看末尾。上下文压缩后仍使用同一个 ID，任务结束后 ID 失效。
每次回读计入工具调用额度，且不会再次调用 MCP。

仅启用 `--mcp` 即可使用，关闭上下文压缩也可按需回读。留存受
`cosh/read_tool_result` 审计策略和任务共享的 32 MiB 留存额度约束。
无法留存且需要截断时，预览会说明原因。超过 1 MiB 的 MCP 消息在接收时会报错。

### 使用 Skills

用 `--skill NAME` 指定已安装的 [Skill](skills.md)，每个 Skill 传一次参数。
Cosh 在首次模型请求前加载点名的说明。用户安装的同名 Skill 优先于系统安装的
版本，`skills.system_paths` 排在标准系统目录之后。公开模式跳过项目 Skill、
自定义搜索目录和 Extension 提供的 Skill。

```bash
cosh --headless --skill service-health --skill incident-summary \
  --mcp inventory --output json - < prompt.txt
```

Skill 提供工作流说明。MCP、文件和宿主命令工具仍由各自的参数授权。
Skill 缺失、已禁用，或 Skill 状态文件不可读、无效时，任务在联系模型或 MCP
服务前返回 `skill_unavailable`。
Skill 文件须位于安装根目录内且最多 1 MiB。选中的 Skill 渲染后合计最多 100,000 字节。

### 不需要执行命令

默认不授予任何工具，适合问答、总结和方案设计：

```bash
cosh --headless '解释 Linux load average'
cosh --headless --output json '给出这个错误的排查步骤'
cosh --headless --output json - < prompt.txt
```

需要读取或修改工作区文件时，再按需授权文件工具：

```bash
# 只读：read_file、grep、glob、list_directory
cosh --headless --workspace "$PWD" --file-tools=read '查找启动入口'

# 读写：额外开放 edit、write_file
cosh --headless --workspace "$PWD" --file-tools=write '修正工作区配置里的拼写错误'
```

文件工具默认 `none`。`read` 开启读取、grep、glob 和目录列表，`write`
额外开启编辑和写入。两种授权都要求已存在的 `--workspace`；Core 文件
操作固定在该工作区内，并拒绝路径和符号链接逃逸。在 Linux 上，这两种文件授权
都需要内核提供 `openat2`，该系统调用由上游 Linux 5.6 引入。缺少它时，任务在联系
模型前返回 `workspace_unavailable`。这项内核要求适用于内置工作区文件工具。
公开模式不会隐式加载全局或项目的 `.copilot-shell/CONTEXT.md`。

### 需要执行命令

只有显式传入 `--exec=host`，模型才会获得 `run_command` 工具，可以运行
`ps`、`git`、测试、构建等命令：

```bash
cosh --headless --workspace "$PWD" --exec=host \
  '查看当前内存占用最高的 10 个进程'

cosh --headless --workspace "$PWD" --exec=host --timeout 10m \
  '复现失败测试，定位原因并重跑'
```

需要同时读改代码时，把文件授权一起加上：

```bash
cosh --headless --workspace "$PWD" --file-tools=write --exec=host --timeout 10m \
  '复现失败测试，修复并重跑'
```

与 `--exec=host` 一起传入 `--retain-command-output`，Agent 可在本次任务中
用预览里的 ID 调用 `read_tool_result`，回读超出预览的脱敏命令输出。
用 `tail: true` 查看末尾。每条结果最多留存 8 MiB，每次任务合计 32 MiB。
无法留存时，预览会给出原因。

`--exec=host` 的边界：

- `--exec=host` 必须和已存在的 `--workspace` 一起使用。
- `run_command` 接收程序名和 argv 数组；不是直接传 shell 字符串，但模型
  可以调用 `/bin/sh -c` 或 `bash -lc`。
- 命令从 `--workspace` 启动，以调用 Cosh 的用户身份运行，不会自动提权。
- 每条命令都是独立进程，不保留上一条命令的 cwd、环境变量或 shell 变量；
  命令退出时会清理其进程组，不能依赖它启动长期驻留的后台服务。
- **这不是 Cosh 沙箱。** 命令可以访问工作区外路径、修改文件、联网。
- 没有控制终端，stdin 关闭；交互式提示会失败，等待 stdin 输入的命令会
  立即读到 EOF。
- 单条命令默认超时 30 秒（模型可用 `timeout_ms` 调整），stdout/stderr
  每个管道最多 32 MiB；超时或任一管道超过上限都会杀掉整个进程组。
- 会移除 `DASHSCOPE_API_KEY`、`OPENAI_API_KEY`、
  `ALIBABA_CLOUD_ACCESS_KEY_ID`、`ALIBABA_CLOUD_ACCESS_KEY_SECRET` 和
  `ALIBABA_CLOUD_SECURITY_TOKEN`。
  其他环境变量会继承，不要把敏感凭据放在未列出的变量里。
- 在未配置审计策略时，默认没有命令白名单；系统或用户策略可以拒绝或
  要求审批，headless 遇到审批会直接失败。
- 命令非零退出会作为工具结果交回模型，允许修复和重试。

### 权限选择表

| 任务 | 参数 | 模型能做什么 |
|---|---|---|
| 纯问答 | 不加工具参数 | 只生成文本 |
| 读文件 | `--workspace PATH --file-tools=read` | 读取、grep、glob、列目录 |
| 改文件 | `--workspace PATH --file-tools=write` | 读文件 + 编辑、写入 |
| 执行命令 | `--workspace PATH --exec=host` | 运行程序，受策略和 OS 权限约束 |
| 改代码并验证 | `--workspace PATH --file-tools=write --exec=host` | 文件 + 命令 |

### 输出和状态

stdout 默认只写最终文本。`--output json` 输出一个含 `schema_version`、
`status`、`error_code` 和 `answer` 的对象。退出码 `0` 表示 `completed`；
`1` 覆盖 Provider、授权、策略、预算、超时和清理失败；`2` 表示输入错误。
最终答案最多 1 MiB。
部署策略禁止宿主执行时，任务以 `execution_forbidden` 失败。
缺少凭据且无法使用 ECS 自动接入，或 ECS 接入需要在操作系统控制台开通时，
Cosh 返回 `auth_required`。必须补充输入时返回 `user_input_required`，
需要人审的工具返回 `approval_required` 并停止派发同批后续调用。
这些错误都不会发送控制请求。
任务取消信号处理器安装失败时，返回 `runtime_unavailable` 和退出码 `1`，
不会联系 Provider；这与策略文件加载失败不同。

`cosh` 的终态描述整次 Agent 运行，不证明调用方自己的验收命令已通过；
CI 应独立运行该检查。

### 以 JSONL 流式输出进度

```bash
cosh --headless --output jsonl --mcp inventory 'Check the instance status'
```

stdout 每行是一个 JSON 对象，包含 `schema_version: 1` 和 `type`。
调用方可逐行读取，并用最后的 `result` 判断任务结果。只需要一个最终答案时，
使用 `--output json`。

| `type` | 字段 |
|---|---|
| `assistant_delta` | `text` 是一段可见的模型输出。按接收顺序拼接可得到实时正文，其中可能包含工具调用前的说明。 |
| `tool_started` | `call_id` 标识本次任务中的这次调用，`name` 是注册后的工具名。MCP 调用还包含 `mcp_server`，其值为配置中的服务器名称。 |
| `tool_finished` | 包含相同的 `call_id`、`name`、可选的 `mcp_server`，以及 `is_error`。调用中断或超时时，任务可能在发出 `tool_finished` 前直接输出 `result`。 |
| `provider_retry` | 记录一次重试等待：Provider 以 HTTP 429、502、503 或 504 结束请求且尚无回复内容，任务即将等待 `delay_ms` 毫秒后发起第 `attempt` 次请求；首次请求为 1。每次等待输出一条，最终失败不输出此事件，而是以 `provider_error` 结束任务。此记录描述已宣布的下一次请求，并不保证该请求一定发生：等待期间取消任务或到达 `--timeout`，任务会在该请求开始前以 `result` 结束。 |
| `result` | `status` 为 `completed` 或 `failed`。成功时 `error_code` 为 `null`，失败时为稳定错误码。此事件没有答案或诊断文本字段。 |

事件字段包括可见的模型正文和工具元数据。原始提示词、工具参数和结果、模型的
内部推理均无对应字段。模型仍可能在可见正文中引用数据。工具授权、审批规则和
进程退出码沿用公开模式。序列化后的进度事件共用 1 MiB 的预算。达到上限后，
Cosh 结束任务并发出 `output_limit` 结果。工具事件超过当前平台管道的原子写入大小时，
也会返回 `output_limit`。stdout 阻塞或断开时，Cosh 非零退出，最终结果可能无法送达。
通过其他传输方式读取时，丢弃末尾没有换行的片段。

### 超时、预算和部署限制

文本和只读任务默认超时 2 分钟，写入或宿主执行默认 5 分钟。
`--timeout` 接受正整数秒数或分钟数，例如 `60m`。它覆盖整次任务及结果输出。
输出管道阻塞或断开时非零退出，调用方须将缺失或不完整结果视为未知。
SIGINT、SIGTERM 会取消
任务并清理受监督命令组；输出通道可用时 JSON 返回 `cancelled`。
SIGKILL 和主动脱离受监督组的进程不在此保证内。

`--max-turns` 限制 Provider 生成轮次，默认 12。`--max-tool-calls` 限制整次任务的
累计工具调用次数，默认 30。两个选项都接受 1 到 4,294,967,295 的整数。
工具批次超过剩余调用预算时，Cosh 跳过超额调用并以 `max_tool_calls` 结束任务。
任务用完生成轮次预算后仍需继续生成时，以 `max_turns` 结束。

OpenAI-compatible Provider 提前截断最终回答时，任务以 `response_truncated`
（达到输出 token 上限）或 `response_filtered`（内容过滤）失败。默认文本输出仍将
已生成的部分写到 stdout，错误写到 stderr。JSON 输出的 `answer` 为失败原因。使用 `--output jsonl` 还可从 `assistant_delta` 记录取得已生成的部分文本。

公开模式不加载项目运行配置、Hooks 和 Extensions，
也不写可恢复 transcript。它使用受信用户／系统配置，无需进入交互登录。
已配置的 Provider 可从配置或环境变量获取凭据。非交互脚本不会自动加载 `.zshrc`
等 shell 启动文件。管理员可在受保护的 `/etc/copilot-shell/config.toml` 设置
`[headless] allow_host_exec = false`。环境声明
`AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1` 或 `true` 也会在联系 Provider 前
拒绝 `--exec=host`。已有的系统和用户配置必须是可读的普通文件，且每份最多 1 MiB。
配置无效或系统策略来源不可信时返回 `policy_unavailable`。
公开任务会同时落实适用的系统、用户和显式选择的审计策略；新增策略
只能收窄上述授权。非空 `COSH_AUDIT_POLICY` 必须指向可读的普通策略文件，
缺失或悬空链接返回 `policy_unavailable`。宿主命令同时按 `cosh/run_command`
和既有 `shell` 规则检查精确 argv，程序按传入形式及 basename 匹配。
这些检查不分析已授权解释器内部执行的命令，也不提供沙箱隔离。
审计记录策略决策版本，不记录原始 argv。Shell 入口还会在启动任务前核对
同目录 Core 的包版本，拒绝不匹配的安装。

## Core JSONL 一次性 prompt

这是低层 JSONL 入口，工具和审批遵循 Core 的 `--tools`、`--allowed-tools`
与 `--approval-mode`；不要把它等同于公开单次任务的默认无工具策略。

```bash
cosh-core --headless "Check disk usage; do not modify anything"
```

Core 会流式输出事件，写入 `assistant` 消息，最后输出 `result` 对象。脚本需要不同设置时，可以使用 `--model`、`--approval-mode`、`--tools` 或 `--allowed-tools`。

## 长驻客户端

启动进程，并且每行发送一个 JSON 对象：

```bash
cosh-core --headless
```

```json
{"type":"control_request","request_id":"init-1","request":{"subtype":"initialize"}}
{"type":"user","message":{"role":"user","content":"List files in current directory"}}
```

首个响应是初始化确认，随后是系统摘要：

```json
{"type":"control_response","response":{"subtype":"success","request_id":"init-1","response":{"subtype":"initialize","capabilities":{...}}}}
{"type":"system","subtype":"init","session_id":"...","session_resumable":true,"model":"...","tools":[...]}
```

只有 `session_resumable` 为 `true` 时才保存 `session_id`。客户端应持续读取 `stream_event`，直到消息结束，再处理最终的 `assistant` 和 `result` 消息。

## 控制请求（Control request）

Core 可能因为工具决策或用户输入而暂停。使用相同的 request ID 回复 `control_response`：

```json
{"type":"control_request","request_id":"req-1","request":{"subtype":"can_use_tool","tool_name":"shell","input":{"command":"df -h"},"tool_use_id":"toolu-1"}}
{"type":"control_response","response":{"subtype":"success","request_id":"req-1","response":{"behavior":"allow","toolUseID":"toolu-1"}}}
```

Core 还可能发出 `ask_user`、`auth_required` 和可选的 `shell_evidence` 请求。Core 等待执行工具前由工具策略要求的审批、`ask_user` 的回答或 `shell_evidence` 的响应时，发送 `interrupt` 可取消当前请求。

```json
{"type":"control_request","request_id":"interrupt-1","request":{"subtype":"interrupt"}}
```

在 `initialize` 中将 `request.capabilities.can_handle_turn_cancelled` 设为 `true`，中断上述等待时就会收到带有 `error_code: "turn_cancelled"` 的 `result`。收到结果后，可以在同一个进程中发送下一条用户请求。要关闭进程，请在空闲时发送 `shutdown`。

```json
{"type":"control_request","request_id":"stop-1","request":{"subtype":"shutdown"}}
```

缺少凭据时，使用所选 `provider_id`、对应表单的 `values` 和 `persist` 回复 `auth_required`。可选 Provider 见 [Providers](providers.md)。

## 恢复或压缩会话

```bash
cosh-core --headless --resume <session-id>
cosh-core --headless --resume <session-id> --compact
```

ID 的作用域是工作空间。未传入 `--workspace <path>` 时，工作空间使用当前目录。设置 `session.auto_persist = false` 后，历史只保存在内存中，此类会话不能恢复。

## 结果与错误

成功轮次以类似下面的 result 结束：

```json
{"type":"result","subtype":"success","is_error":false,"session_id":"...","duration_ms":1234}
```

成功时省略可选的 `result` 字段。

处理一般错误结果前，先检查 `error_code: "turn_cancelled"`。失败结果使用 `is_error: true` 并包含 `errors`。会话加载或持久化失败还会包含 `session_error_code` 和 `session_error_phase`。无效 JSONL 输入会输出错误 result，并以非零状态退出。stdout 只保留协议消息，诊断信息写入其他日志。

结果消息和 v1 兼容行为见开发者 [IPC 协议参考](../../../../../src/cosh-ng/docs/design/zh/ipc-protocol.md#cosh-core-headless-jsonl-取消)。
