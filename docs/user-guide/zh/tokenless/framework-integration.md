# Tokenless Agent 集成

[English](../../en/tokenless/framework-integration.md)

Tokenless 通过 Plugin、Hook 和 Extension 接入具体 Agent 产品。本文只说明产品 Adapter。
Python SDK 及其 AgentScope 专用子文档放在 [Python SDK 指南](../../../developer-guide/zh/sdk/tokenless/index.md) 下。

当解析器无法保留某个 JSON 数字的值时，PostTool 会保持整个响应原样。其他响应仍可进行清理和 Record Reduction；Core 仅在 TOON 解码后保留相同的值与类型时采用它。

## Agent Adapter 支持矩阵

| Agent 产品 | 值 | Tool Ready | 命令重写行为 | 响应交付方式 | TOON | Schema |
|------|----|------------|--------------|--------------|------|--------|
| cosh-ng | `cosh` | 已硬关闭 | 替换受支持的 Shell 输入 | Cosh-NG 替换受支持的 JSON 结果；旧版 Copilot Shell 透传 | 对可替换文本由 Pipeline 选择 | 透传；缺少静态恢复工具 |
| OpenClaw | `openclaw` | 已硬关闭 | 替换 `exec` 命令输入 | 在模型消费前替换单文本工具结果 | Core 为可替换文本选择 | — |
| Hermes | `hermes` | 已硬关闭 | 默认关闭；设置 `TOKENLESS_HERMES_PRETOOL_RTK=1` 可开启阻止第一次调用并建议使用 Core 返回的改写命令 | 替换已接受的正常/失败结果；支持 Marker 命令恢复 | 对可替换文本由 Core 选择 | — |
| Qoder | `qoder` | 已硬关闭 | 输出改写后的 Shell 输入 | 通过 `updatedToolOutput` 替换输出 | 对可替换文本由 Pipeline 选择 | — |
| 千问办公（macOS） | `qwenwork` | — | 将独立恢复命令转发给随插件提供的 CLI | 替换符合条件的完整结果；仅提供遥测的 MCP 包装工具透传 | 对可替换文本由 Pipeline 选择 | — |
| Claude Code | `claude-code` | 已硬关闭 | 替换 Bash 输入 | 2.1.121 及以上替换输出；否则透传 | 对可替换文本由 Pipeline 选择 | — |
| Codex | `codex` | 已硬关闭 | 替换受支持的 Shell 输入 | 保留原文（PostTool 环境诊断已下线为静默透传） | — | — |
| DeepSeek Harness | `dsh` | 未注册 | 默认关闭；设置 `rtkEnabled: true` 可开启阻止第一次调用并建议使用 Core 返回的改写命令 | 把已接受的单文本和可替换命令失败结果委托给 Core；支持 Marker 命令恢复 | 对可替换文本由 Core 选择 | 未注册 |
| OpenCode | `opencode` | 已硬关闭 | 替换 Bash 输入 | 替换工具输出 | 对可替换文本由 Pipeline 选择 | V1 插件透传 |
| Qwen Code | `qwencode` | 已硬关闭 | 输出改写后的 Shell 输入 | 宿主没有替换字段，因此透传 | — | — |
| QwenPaw | `qwenpaw` | — | 替换 `execute_shell_command` 的输入 | 在 AgentScope 中间件链中替换工具结果的文本块 | 对可替换文本由 Core 选择 | ✅ |
| WorkBuddy | `workbuddy` | 已硬关闭 | 默认透传 Bash 输入；设置 `TOKENLESS_WORKBUDDY_AUTO_ALLOW=1` 后才通过 `modifiedInput` 替换 | 在 CodeBuddy Code CLI 宿主上替换输出；其他 WorkBuddy 宿主原样透传 | 在响应压缩后尝试 | — |

“—”表示该能力不可用：当前 Adapter 没有注册，或当前宿主版本不会运行；对应的 Tokenless CLI 命令仍可能可用。

Cosh-NG 使用的 Adapter 值为 `cosh`，扩展仍使用现有的 `.copilot-shell` 目录。

QwenPaw 和 AgentScope SDK 集成提供静态恢复工具及当前模型调用的 Marker 授权，因此 Schema 压缩实际生效。Cosh-NG 的 `BeforeModel` 和 OpenCode V1 的 `tool.definition` 调用 Common Hook 时没有声明这一恢复能力，Core 会保留原始 Schema。Qwen Code 则在注册时跳过尚不支持的 `BeforeModel` 事件。

### 压缩覆盖与协议限制

可替换的文本结果统一进入 Core 的候选路由：JSON/TOON、构建日志、CSV/TSV、搜索路径、
HTML、Diff 裁剪、VCS 状态压紧、VCS 日志压紧和浏览器快照重编码。内容来源、可恢复性和收益门禁仍然生效，不代表每个结果
都会被压缩。QwenPaw 与 AgentScope 在构造 SDK 配置时继承
`TOKENLESS_COMPRESSION_ENABLED`、`TOKENLESS_SEARCH_PATH_SHARING_ENABLED`、
`TOKENLESS_HTML_EXTRACTION_ENABLED`、`TOKENLESS_DIFF_COMPRESSION_ENABLED`、
`TOKENLESS_VCS_STATUS_ENABLED`、`TOKENLESS_VCS_LOG_ENABLED`、`TOKENLESS_BROWSER_SNAPSHOT_ENABLED` 和
`TOKENLESS_MIXED_CONTENT_ENABLED`。显式 SDK 参数优先于环境默认值。Diff、VCS 状态、VCS 日志与浏览器快照压缩
默认开启，混合区域压缩默认关闭；压缩总开关控制 dry-run，不会关闭 RTK 改写。

| 宿主或集成 | 剩余边界 |
|------------|----------|
| Codex、Qwen Code | 当前 PostTool Hook 不能替换原始结果，JSON/TOON、日志、表格、搜索、HTML、Diff、VCS 状态、VCS 日志和浏览器快照无法由此减少模型输入；仍可使用 RTK 命令改写。两个集成都没有可用的模型工具 Schema 替换事件。 |
| Claude Code | 响应替换要求 2.1.121 及以上版本。结构化输出保留原类型，只有文本槽才能使用 TOON、表格／搜索视图、HTML 页面、Diff、VCS 状态、VCS 日志或浏览器快照视图。JSON 字符串值中的 HTML 在两种槽位中都可转写，因为结果仍是 JSON。未注册模型工具 Schema 替换 Hook。 |
| OpenClaw | 工具工厂收到会话 UUID 时，静态 `tokenless_retrieve` 支持可恢复的 PostTool 压缩。宿主工具策略须允许该工具。缺少工具注册 API 或 UUID 时只接受无损候选。Prompt Hook 能读取消息，但不能替换工具 Schema。多块和多模态结果透传。 |
| Cosh-NG／旧版 Copilot Shell | Cosh-NG 能替换受支持的结果，但 Common BeforeModel Hook 无法发布可执行的静态恢复工具。旧版 Copilot Shell 不能替换 PostTool 结果。 |
| OpenCode V1 插件 | `tool.definition` 缺少按 Marker 授权静态恢复所需的会话／模型调用上下文，且不覆盖 MCP 定义，因此 Schema 保持原样。OpenCode V2 插件 API 需要单独迁移，当前 V1 Adapter 不支持；这不表示 V2 协议无法支持 Schema 压缩。 |
| Qoder、千问办公、Hermes、DSH | 当前集成接口没有同时提供可修改的模型工具 Schema 列表和静态恢复授权。Hermes 和 DSH 默认关闭 PreTool RTK（避免额外往返），仅在显式开启时通过阻止后建议重试触发；DSH 在 pre-execute 前已冻结并审计参数，禁止直接修改。 |
| 千问办公 Shell 恢复 | macOS 恢复 Hook 使用随插件提供的 CLI 和同一份 Stash。此路径不可用时，工作区 Shell 和使用插件私有 CLI 的环境仅接受无损候选。 |
| QwenPaw／AgentScope | 已接入全部现有 Core 领域，包括 Schema 和静态恢复。中间流式 Chunk 与非文本块保持不变；AgentScope 自定义工具需要明确的内容来源契约。 |

OpenClaw 恢复授权来自当前历史中的 Marker 和刚交付的压缩结果，按会话 UUID 隔离。
历史刷新会移除已被压缩出上下文的 Marker；`/new`、`/reset` 和会话结束不会把旧授权传给
其他会话。取回原文不会再次压缩，Stash 过期规则仍然适用。

这些 Adapter 仍会注册 Tool Ready，但会在检查、修复或阻断之前无条件硬退出，任何运行时设置都无法重新启用。工具执行后的 `[tokenless:env]` 环境失败归因也已下线。

`additionalContext` 是追加型 Hook 字段。共享 Hook 不会把压缩副本放入其中，否则原文
仍然可见，总 Context 反而增加。统计记录只能证明压缩候选
内容变小了，不能单独证明宿主已经从模型请求中移除原文。

WorkBuddy 当前使用下文说明的随附生命周期脚本，本版本尚未把它注册到
`anolisa adapter enable` 的驱动集合。

## Adapter 处理规则

Cosh-NG、Qoder、千问办公、Claude Code 和 OpenCode 各自的 PostTool 适配器会向 `tokenless compress`
发送一个 `post_tool` 请求。当宿主可以替换结果，且裸 `tokenless` 能从 Shell 的 `PATH`
解析时，Marker 可以提示模型通过已有 Shell Tool 恢复省略内容。
没有恢复路径时，Core 只接受无损候选。
所有非 `applied` Disposition 都保留原文。当前路由如下：

| 内容 | 当前共享 Hook 行为 |
|------|--------------------|
| JSON | 无损结构清理；文本替换槽还会考虑 TOON |
| 需要 Record Reduction 或字符串、数组、深度截断的 JSON | 仅在 Marker 命令恢复可用时应用；否则以 `recoverability_unavailable` 拒绝候选 |
| 来自命令输出的构建/测试/包管理日志 | 终端输出清理与常规进度缩减；每段省略都带有就地取回标记 |
| 宿主支持文本替换时的 CSV/TSV 表格 | 仅在字符数和估算 Token 数同时减少时做保留全部单元格的整表压紧，否则透传；不写 Stash，无需恢复能力 |
| 路径共享开启且宿主支持文本替换时，带行号的 API 搜索记录、已识别的原生 Shell 搜索，或非文件来源命令/API 结果中的纯路径列表 | 无损共享连续路径或目录前缀；保留全部已收到记录，无需 Stash 或恢复调用 |
| 宿主支持文本替换时，来自命令输出或 shell 文件读取的完整 Git Diff（`git diff`、`git show`、`git log -p`、内联 `git format-patch`）及裸 unified `diff -u`/`diff -ru`（默认开启，`TOKENLESS_DIFF_COMPRESSION_ENABLED=0` 关闭） | Stage 1 无需 Stash 无损剥离无歧义外围展示 ANSI（外围清理后仍含残余 SGR 的带色 Git Diff 整份原样透传）；恢复能力可用时，Stage 2 进一步清理全 hunk 一致的 Git `+` sign-split 并按 Hunk 裁剪未变更上下文，保留全部变更行与 Stash 原文恢复，收益过小的候选会被拒绝 |
| 宿主支持文本替换时，来自命令输出（不含文件读取与错误态）的标准英文 `git status`（默认开启，`TOKENLESS_VCS_STATUS_ENABLED=0` 关闭并将 wire 标签回退为 `plain_text`） | Stage 1 无需 Stash 与恢复能力，无损剥离 ANSI SGR 展示码、CLI 用法提示与冗余尾提醒，将 `Staged:`/`Unstaged:` 压为单字母状态码并在严格缩小时对同目录 `>= 3` 个普通路径使用花括号共享（`dir/{a,b,c}`）；`--short`/`--porcelain`、非英文、`git status -v`、歧义路径与复合输出均原样透传 |
| 宿主支持文本替换时，来自命令输出（不含文件读取与错误态）的标准 `git log` / `git show --stat`（`medium`/`full`/`fuller`/`short` 及可选 `--stat`/`--shortstat`/`--numstat`/`--name-status`；默认开启，`TOKENLESS_VCS_LOG_ENABLED=0` 关闭并将 wire 标签回退为 `plain_text`） | 中小型日志（`<= 10` 条 commit 或 Stage 1 `< 1,500` Token）与无恢复宿主走无损 Stage 1（零 Stash），保留完整 SHA、作者邮箱、日期、正文与 `--stat` 柱状图，仅去 ANSI、头标签、正文缩进与 `--stat` 空白；大型日志且具备恢复能力并在预检净多省 `>= 500` Token 时进 Stage 2，将原文单 Key 存 Stash 并折叠散文正文、样板 trailer、时间戳秒数以及 `medium`/`short` 下的作者邮箱，同时保留全部 commit、完整 SHA、`Merge:` 父提交、`full`/`fuller` 下的完整作者与提交者身份（含邮箱）及 `CommitDate`、保留分钟精度与原始 UTC 偏移的时间戳、主题、关键 trailer 与全部文件名；`--graph`、`--name-only`、`--raw`、`gpg:`、`Notes:`、`tag`、`git log -p` 及复合尾行原样透传 |
| 宿主支持文本替换且 Stash 恢复可用时，来自命令输出或 API 响应（不含文件读取）的完整 HTML 文档；默认开启，`TOKENLESS_HTML_EXTRACTION_ENABLED=0` 关闭 | 主内容转写为 Markdown，视图头部写明移除计数；完整原文经 Stash 可取回，收益过小的候选会被拒绝 |
| 宿主支持文本替换且 Stash 恢复可用时，来自命令输出或 API 响应（不含文件读取）的 Playwright MCP／chrome-devtools-mcp 无障碍快照；默认开启，`TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` 关闭 | PW 快照无损重编码为 TSV 记录表，去除交互角色的冗余 cursor 标注并按净收益共享 URL 前缀；包装、尾注与全部 ref 原样保留，无法解析的输入整体透传，完整原文经 Stash 可取回，收益过小的候选会被拒绝。chrome-devtools-mcp uid 快照仅识别、原文直通（裸引号序列化无显式记录边界） |
| Stash 恢复可用时，来自命令输出或 API 响应（不含文件读取）的 JSON 字符串值中的 HTML 片段或文档；与 HTML 页面共用开关 | 每个值就地完整转写为 Markdown，类型、数字和其他字段不变；视图可能丢失可见文字、目标地址、表单状态以及样式、属性、换行、列表编号或表头所承载含义，或暴露屏幕上被隐藏文字的值原样保留，每个原始值经 Stash 可取回。详见 [JSON 值中的 HTML](configuration-and-privacy.md#json-值中的-html) |
| `TOKENLESS_MIXED_CONTENT_ENABLED` 显式开启（默认关闭）且宿主支持文本替换时，任何整内容领域都无法处理的混合工具输出 | fenced `json`/`csv`/`tsv` 块与括号平衡的裸 JSON 文档按区域用与独立路由相同的策略压缩；周围文本逐字节保留，被拒绝的区域逐字节保留 |
| 已识别的源码 | 整段保留，包括形似独立数据区域的字面量 |
| 长纯文本、Stack Trace、Unknown | 对应领域 Compressor 接入前原样透传 |

内容检测、PostTool 200 字符门禁、基于工具来源的阈值、诊断、TOON 选择和最终接受均属于
Core 策略。Hook 只把宿主对象映射为 v2 字段；它可以跳过明显不是 JSON 的 Skill 文件，避免
无意义地启动子进程。

原生 Shell 包装中的主要 `stdout` 或 `stderr` 字段从 200 字符起进入文本路由，让短日志
与纯文本使用相同的领域压缩器；Qoder 原生 Bash 仅在 `kind` 缺失或为 `"completed"`、`stderr` 为空，
且不存在任何附属或异常字段（`returnCodeInterpretation`、`staleReadFileStateHint`、`persistedOutput`、
`persistedOutputPath`、`persistedOutputSize`、`backgroundTaskId`、
`errorMessage`、`signal`、`error`、`interrupted`、`timedOut`、`isError`、`isImage` 或多模态块）时，
才选择字符串 `stdout`（包括较短或为空的值）并保留对象替换：原因是 `qodercli` 对对象替换只读取 `stdout`，
而 CodeMode 要求 `toolUseResult` 保持为已完成对象；其余情况均原样透传不替换。
Qoder 的 `PowerShell` 在满足净收益时以纯文本（`stdout:`、`stderr:` 及可选的 `returnCodeInterpretation`）返回，
并跳过非零退出码（含各退出码别名、嵌套 `process` 与顶层载荷元数据）、`errorMessage`、`staleReadFileStateHint`、后台任务、已落盘、中断、超时、信号终止或报错标记的结果；
若 `qodercli` 未将 `staleReadFileStateHint` 写入 `PowerShell` 的 `tool_response`，替换该结果时无法保留该宿主侧提示。Qoder 与千问办公均不在
`PostToolUse` 响应中输出 `suppressOutput`，以免 `qodercli` 和 `qoderclicn` 将 `returnDisplay`
覆写为 `"[Output suppressed by hook]"`。Claude Code 的 Bash 在
`stderr` 为空且 `stdout` 非空时直接选择字符串 `stdout`，不限长度，此时信封只有这一个流，命令成功或失败都一样；
两者都为空时仍按原信封路由。千问办公会直接跳过同时缺少 `stdout` 与 `stderr`（且不含 `process`、`error` 或 `isError`）
的 Shell 对象而不调用 `tokenless compress`，在 Shell
调用中透传 `exit_code`，在不存在未识别元数据、中断或图片且具备净收益时，
按需组合本地 `[stderr]`、`[stdout]` 与 `[exit code: N]` 并以文本字符串替换；其余异常、拒绝或未识别
Shell 包装保持透传，并为非 Shell 的结构化 MCP 结果保留对象和数组类型。
OpenCode 保留字符串输出契约，并把整型 `metadata.exit` 作为 `exit_code` 透传给 Core。Cosh-NG 解包 `llmContent` 内的 Shell JSON 后，会把更新后的包装
序列化为其要求的字符串替换值；带宿主框架的 Shell 文本不限长度地按框架拆分，只把主流交给 Core，
捕获不完整时的状态行、`[stderr]` 段、宿主的输出截断提示，以及截断提示后的保留或未保留输出行都在替换值周围原样恢复。
行尾 `[exit code: N]` 只在 `run_command` 中属于框架；`shell` 仅在捕获不完整时打印退出状态行。
宿主打印的退出状态作为 `exit_code` 透传；拆出的流即使能解析为 JSON 也按文本处理。

Common BeforeModel Hook 同样没有 Marker 授权恢复路径。当前 Schema 变换均为有损，因此 Core
原样返回 Tools，OpenCode V1 的逐工具定义路径也如此。直接 `compress-schema` 命令仍可使用。

OpenClaw、Hermes 与 DeepSeek Harness 已把 PostTool 决策委托给 Core。独立
`compress-response` 命令继续作为显式 JSON 清理入口。

对于 JSON 响应清理，Adapter 按以下方式把宿主工具映射为 Core 的内容 Origin：

| 类别 | Adapter 默认行为 |
|------|------------------|
| 内容读取与文件写入/编辑类，包括 Read/Glob/Grep/LSP/NotebookRead 别名及 `Write`/`Edit` | 跳过响应压缩 |
| Shell/exec | 字符串 65,536 字符、数组保留 128 项、深度 8 |
| 其他结构化工具 | 字符串 1,048,576 字符、数组保留 65,536 项、深度 32 |

Common Hook、OpenClaw 与 Hermes 的 PostTool 大小门禁、基于工具来源的阈值和 TOON 选择均归
Core。只有宿主槽支持文本且 Core 找到更小的合法表示时才会使用 TOON。独立
`compress-toon` CLI 和 SDK TOON 路径继续使用文档规定的默认门槛，CLI 可通过
`--min-toon-chars` 为单次调用降低阈值。Codex 和 Qwen Code 当前的 PostToolUse 契约不能
替换原始模型可见输出，因此不运行响应压缩或 TOON。

Common Hook 与 OpenClaw 会把 RTK 所有权传给匹配的 PostTool 调用。Hermes 为兼容旧宿主版本
采用阻止后建议重试；最终结果 Hook 会从 Hermes 实际执行的命令中识别带 Attribution 的 RTK
Wrapper（含可选的执行批次参数）。只有完整回执确认成功调用的输出字节未变，Core 才恢复 PostTool，并用保存的原命令
检查文件来源。宿主必须在 PostTool 的 `command` 中传回注册的完整执行命令；命令缺失或被修改，
以及输出已改变或无法确认时，均保持旁路。三种 Adapter 在回执查询前均为 RTK 输出声明
`recovery: none`，因此回退仅接受无损候选，不会为这些调用启用 Stash/retrieve 恢复。

Claude Code 需要 2.1.121 或更高版本才能使用 `updatedToolOutput`。版本更旧或无法确定时，响应压缩会关闭，以免重复注入原文。`Write` 与 `Edit` 已从 `PostToolUse` matcher 排除并按 `file_content` 跳过，以保持写入/编辑确认信息完整。结构化工具输出会保留宿主 Schema，不会转换成文本 TOON；以字符串承载的 JSON 在 TOON 更小时可以使用 TOON。含多模态块的 MCP 结果原样透传；对于纯文本 MCP 内容块数组（以及结果对象内的 `content` 数组），Core 生成的裸字符串省略提示会包装为 `{"type": "text", "text": "..."}` 块，仅在序列化结果（以及发生包装时的可见文本）同时减少字符数与估算 Token 数时才应用替换。

对于只含一个文本块的 MCP `browser_snapshot` 结果，Claude Code 适配器会将文本交给 Core。Core 接受压缩后，`updatedToolOutput` 保留 MCP 数组和块元数据，并替换该块中的文本。

### 千问办公（Windows x64 本地模式）

Tokenless 可在千问办公中自动精简受支持的命令和工具输出，保留文件读取原文。
Windows 支持范围为 x64 上的千问办公 1.3.2 本地会话，需要安装 Node.js/npm 和
Python 3.10+。不支持 Windows ARM64 和安全工作区／VM 会话，其他 Windows Agent
尚未验证。

使用 `npm install -g anolisa-tokenless` 安装已发布的软件包。源码构建请按
[Windows 构建说明](../../../developer-guide/zh/tokenless/windows.md#在-windows-上构建和测试)构建并安装本地 npm 包。

安装 npm 包后，退出千问办公，在 PowerShell 中执行：

```powershell
$adapter = Join-Path (npm root -g) 'anolisa-tokenless/adapters/tokenless/qwenwork/scripts/lifecycle.ps1'
& $adapter -Action detect
& $adapter -Action install
```

重启千问办公，在应用内按需启用 Tokenless 插件，再开启新的本地会话。
之后照常使用千问办公，受支持的输出会自动精简。

适配器注册 `PostToolUse` 来压缩工具输出。Shell 命令按原始参数执行。

如果找不到 Python，可在上述命令后添加 `-Python 'C:/path/to/python.exe'`。
千问办公安装在自定义位置时，先将 `TOKENLESS_QWENWORK_APP` 设置为包含
`QwenWorkCN.exe` 的目录，再执行安装命令。

卸载时先退出千问办公，执行以下命令后再重启应用：

```powershell
& $adapter -Action uninstall
```

### 千问办公（macOS）

`qwenwork` Adapter 面向千问办公 QwenWorkCN，与 Qoder CLI、Qwen Code、QwenPaw 独立。
已在 QwenWorkCN 1.2.5 的 macOS 本地会话中实测 Bash 输出压缩、完整 MCP 响应替换、
JSON 转 TOON 输出及 Read 透传。适配器也接受 QwenWorkCN 1.3.2 中观察到的
macOS 工作区 Shell 契约。适配器清单中的 `compatibleVersions` 已声明为
`1.2.5 || 1.3.2 || 2.6.2`；`anolisa` 与 `lifecycle.py` 的版本告警仍以 `1.2.5` 和
`1.3.2` 为准。Linux VM 执行仍不受支持，Hook 在非 macOS 环境直接透传。

适配器仅对独立的 `tokenless retrieve <hash>` 命令使用 `PreToolUse`。普通 Shell 命令按原始参数执行。
`PostToolUse` 将符合条件的完整 Bash 及非 Bash 结果交给公共策略。`mcp_list`、`mcp_get`、`mcp_call`
仅包含遥测信息的回调保持透传，避免用遥测替换真实内容；完整的 `mcp_call` 响应仍可正常压缩。
被接受的结果通过 `updatedToolOutput` 替换原文：符合条件的原生 Shell 信封与纯文本槽返回字符串
（在文本中保留同级输出流与非零退出码，文本槽可使用 TOON 且不把 Shell 包装序列化进输出；被中断、信号终止、图片、报错标记或多模态 Shell 结果保持透传），非 Shell 的结构化 MCP 对象和数组在最终交付文本同时减少字符数与估算 Token 数时保留类型（对于纯文本内容块数组及结果对象内的 `content` 数组，裸字符串省略提示会包装为 `{"type": "text", "text": "..."}`，前一块末尾无换行时补一个前导换行，且发生包装时还要求可见文本净减少）。千问办公 2.6.2 中观察到的两项宿主限制仅作文档说明：`flash-cli` 会在 `JSON.parse` 前于 64 KiB 处截断 Hook `stdout`（并静默回退为 `{}`），非插件模式的 `UserSettings` / `Profile` Hook 要求 `updatedToolOutput` 为字符串；由于 Hook 输入无法可靠区分这些模式与插件模式下的 `qoderclicn` / `qwencode`，Tokenless 不做全局 64 KiB 截断或无条件转字符串。
文件内容受保护，不支持的内容原样返回。统计使用独立 Agent ID `qwenwork`。

在 macOS 上，当原生 `Bash` 输出达到 16 KiB（UTF-8）或 2,000 行时，适配器会原样透传且不写入
压缩记录。适配器合计 `stdout` 和 `stderr`，纯文本结果也适用相同限制。
由于桌面端 `PostToolUse` 载荷不包含截断标记和完整输出
文件路径，保留原文可避免丢失宿主显示的 `Full output saved to: …` 路径；较短的原生 `Bash`
输出和工作区 Shell 结果仍按正常策略压缩。

工作区 Shell 的结果恰好包含一个普通 MCP 文本块时，内容进入文本槽，支持 JSON 转 TOON。
多个块、混合媒体或带注解的块数组保持透传，其他 MCP 工具保留已有结构化结果处理。
千问办公工作区 Shell Hook 的 Tokenless 数据库使用默认的
`~/.tokenless`，或 `TOKENLESS_DATA_DIR` 指定的绝对路径。
默认家目录按操作系统用户身份解析。
Adapter 保留该环境变量，
不再自动选择工作区内的数据目录。已有的 `<cwd>/.tokenless` 数据库不会自动迁移；
查询历史记录时，需要显式指定原目录。

`TOKENLESS_DATA_DIR` 未设置或为空时使用默认目录；路径无效时（相对路径、文件系统
根目录、父目录遍历、非目录目标或无法解析的链接），工作区 Shell Hook 原样放行，
不创建数据目录。系统家目录不可用且未设置覆盖路径时，也按此处理。

Hook 进程在权限允许时写入压缩统计。安装和检测会显示各自进程解析出的数据目录。

插件自带 `bin/tokenless` 时，恢复 Hook 将独立恢复命令转发给该程序，读取 PostTool 写入的同一份 Stash。
此路径不可用时，工作区 Shell 和使用插件私有 CLI 的环境仅做无损压缩。原生 Shell 的 `PATH`
可以使用独立安装的 CLI 恢复，前提是适配器使用同一个 CLI 和同一份 Stash。恢复命令以只读模式
打开已有的 Stash。精确匹配的恢复结果会跳过压缩。

升级后，如果 Stash 最后由旧版写入端关闭，SQLite 的 WAL 辅助文件可能已被清理。
若工具 Shell 无法写入该目录，先让更新后的插件完成一次向同一份 Stash 写入原文的压缩，
再使用升级前的恢复提示。更新后的写入端关闭时会保留两个辅助文件。

先通过 `anolisa install tokenless` 安装 Tokenless。本 Adapter 需要 Bash、Python 3.9+
和 Tokenless 二进制。请在实际使用插件的桌面会话中确认这些二进制可用。

安装或升级前退出千问办公，然后执行：

```bash
anolisa adapter scan
anolisa --dry-run adapter enable tokenless qwenwork
anolisa adapter enable tokenless qwenwork
anolisa adapter status tokenless
```

CLI 将自包含插件复制到 `~/.qwenworkcn/plugins-custom/tokenless` 并记录文件归属。
完成后重启千问办公、开启新会话，并在应用内检查插件激活状态。
`status` 验证应用存在及受管理文件完整性，加载和激活状态保持 `unknown`。
旁加载不修改 settings、权限、数据库或禁用／阻止列表。

`TOKENLESS_QWENWORK_APP` 指定非默认应用 Bundle；`TOKENLESS_QWENWORK_HOME` 指定数据目录。
默认在 `/Applications` 和 `~/Applications` 查找应用，数据目录为 `~/.qwenworkcn`。
使用绝对路径（支持开头的 `~`）。status、disable 和重新 enable 时保持同一数据目录；
需要迁移时，先使用原配置 disable。不要指向 Qoder CLI 或 Qwen Code 的配置目录。

CLI 不接管没有自身 receipt 的已有安装。若此前使用随包脚本或 `make qwenwork-install`，
先用原脚本卸载，再通过 CLI 启用（按实际安装位置调整资源路径）：

```bash
bash ~/.local/share/anolisa/adapters/tokenless/qwenwork/scripts/uninstall.sh
anolisa adapter enable tokenless qwenwork
```

CLI 管理的副本使用以下命令卸载：

```bash
anolisa --dry-run adapter disable tokenless qwenwork
anolisa adapter disable tokenless qwenwork
```

卸载不依赖应用、源 Bundle 或 Hook 运行依赖仍然存在。只移除未修改的 receipt 归属文件及
空插件目录，无关文件保留。修改过的文件会被保留，同时保留清理失败的 receipt：
恢复或移除报告的冲突后重试。重新 enable 拒绝覆盖用户修改；复制中断会保留 receipt，
供重试或清理。卸载后同样需要重启应用。

随包脚本及源码 Checkout 的 `make qwenwork-install` / `make qwenwork-uninstall`
仍是独立的备选方式。CLI 副本不包含这些生命周期脚本及其归属标记。两种方式均不调用
内嵌 Qoder CLI 或未公开的桌面 API。需要恢复独立脚本管理时，先 disable CLI 管理的
Adapter，再使用独立安装器。

### DeepSeek Harness 原生处理路径

源码中的插件支持 DSH 0.1 系列（从 `0.1.0-rc.2` 起）和 0.3 系列
（从 `0.3.0-rc.3` 起）。从 `0.2.0` 起到 `0.3.0-rc.3` 之前的版本不在支持范围内。
DSH 在检查时会计入预发布版本，因此 `0.2.0-rc.1` 仍能匹配较早的版本范围。
使用预构建包时，请检查 `adapters/dsh/package.json` 中的 DSH 对等依赖版本范围。

Node.js 版本需要同时满足插件要求（22 或更高版本）和所用
[DSH 发行版](https://github.com/deepseek-ai/deepseek-harness/releases)
中 `@deepseek-ai/dsh` 的 `engines.node` 要求。已验证的 DSH 0.3 版本要求
Node.js 24.x（从 24.22.3 起）或 26.13.1 及以上版本。

应在同一条 enable 命令中列出全部目标 profile，随后使用其中一个名称启动 DSH。

```bash
anolisa adapter enable tokenless dsh \
  --profile web \
  --profile headless
dsh --profile web
```

`--profile` 是必填且可重复的参数。每次 enable 或 re-enable 都会把本次参数视为
完整目标集合。旧 receipt 中已有但新命令没有列出的 profile 会卸载 Bundle，因此
每次都要列出需要继续使用 Tokenless 的全部 profile。ANOLISA 会把选择的 profile
和解析后的 DSH home 写入 adapter receipt。后续 status、disable 和 re-enable 会
继续操作同一棵 profile 目录树。

PreTool RTK 改写（`tools/pre-execute`）默认关闭（`rtkEnabled: false`），避免每次命令增加一次
工具往返。仅当显式设置 `rtkEnabled: true` 时，Plugin 才会阻止原本获准执行的受支持根 Shell
命令并给出 Core 返回的 RTK 重试建议，同时保留 DSH 已经记录的参数；已有拒绝、取消和审批决定
保持不变。再次提交完全相同的建议命令会获准执行，结果保留 RTK 归属以避免重复压缩。

Plugin 在 DSH 的 `tools/post-execute` Waterfall 上运行，把包含一个文本块、可替换的
根调用结果——以及非 `isError`、无 signal、未超时的可替换结构化命令失败结果——连同 `exit_code` 一起发送给 `tokenless compress`。
成功的前台 Shell 结果若在结构化 `result.value` 中带有 `stdout` 与非空 `stderr`，且渲染文本以宿主为这两段流生成的框架开头，则只提交较长的一段流：长度相同时取 `stdout`，`stdout` 为空时即 `stderr`。替换值保留另一段流及其后的宿主内容（如 `[exit code: N]`），并且只在模型可见文本的 UTF-8 字节数变小时采用。被截断的流不提交：`stdout` 被截断，或较长的 `stderr` 被截断时，仍提交渲染文本。其余结果仍提交渲染文本。
内容检测、JSON / Build Log / 诊断错误日志压缩、
TOON 选择、大小门禁、基于工具来源的阈值和最终接受均由 Core 负责（环境错误归因已下线）。不受支持的内容域与文件内容结果会
透传。当裸
`tokenless` 能从 DSH Shell 的 `PATH` 解析到 Core 调用选中的同一个可执行文件时，Marker
可以提示模型执行一条独立的 `tokenless retrieve` 命令；成功的恢复输出会绕过压缩。多文本块、图片、Code Mode 子调用的
成功结果，以及后续 Waterfall Listener 已替换的 Canonical Value 均保持不变。CLI 缺失、
失败或超时也会保留原始内容。

DSH 会从模型 Shell 命令中移除继承的 `TOKENLESS_*` 环境变量。Adapter 会发布选定数据目录
以及可选统计库和 Stash 库路径的受控别名，让 Core 与 Shell 使用同一份恢复状态。默认状态
位于会话工作区下的 `.tokenless`。Adapter 会创建内容为 `*` 的
`.tokenless/.gitignore`，避免完整工具文本与 Stash Payload 被 `git add -A` 纳入提交。
如需自定义，应在启动 DSH 前设置 `TOKENLESS_DATA_DIR`、`TOKENLESS_STATS_DB` 或
`TOKENLESS_STASH_DB`，路径必须是其 Shell 沙箱可访问的绝对路径；自定义路径需要按仓库策略
自行保护并排除。

在 `$DSH_HOME/profiles/<profile>/cordis.patch.yml` 中覆盖安装后的 row，然后重启
对应的 DSH profile。

```yaml
- id: anolisa-tokenless
  config:
    rtkEnabled: false
    responseCompressionEnabled: true
    timeoutMs: 5000
    maxBuffer: 4194304
```

后续 DSH patch layer 会替换该 row 的完整 `config` 值。Plugin 会为省略的 key 提供
默认值，因此只需写出准备修改的 key。

| 配置项 | 默认值 | 行为 |
|--------|--------|------|
| `rtkEnabled` | `false` | 控制 PreTool `tools/pre-execute` 阻止后建议式 RTK 改写开关（默认关闭，避免额外工具往返）。 |
| `responseCompressionEnabled` | `true` | 控制响应及可替换命令失败结果压缩（环境错误归因已下线）。 |
| `tokenlessBin` | `$TOKENLESS_BIN`，随后使用 `tokenless` | 选择 Tokenless CLI 可执行文件。非空 Plugin 配置优先于环境变量。Marker 恢复还要求 Shell `PATH` 中的裸 `tokenless` 解析到同一个文件。 |
| `timeoutMs` | `3000` | 限制一次 Tokenless 子进程的运行时间，单位为毫秒。只接受正整数。 |
| `maxBuffer` | `2097152` | 限制捕获的子进程输出，单位为 byte。只接受正整数。 |
| `agentId` | `dsh` | 设置 Tokenless 统计记录中的 Agent Attribution。 |

Plugin 把 DSH 内置的读取/搜索工具映射为 `file_content`，命令工具映射为
`command_output`，未知工具映射为 `api_response`。这些映射只描述宿主事实，后续策略由
Core 决定。
后续 Waterfall Listener 替换 Canonical `value` 后，Tokenless 只检查该替换值，且不会对其
应用内容压缩。

完整触发条件（压缩开关、最小响应长度、受支持的压缩域、严格变小保护）与阈值含义见[用户手册 · 压缩的触发条件与阈值](index.md#压缩的触发条件与阈值)。

## 通过 anolisa 管理（推荐）

这些命令需要 ANOLISA 组件记录。如果 Tokenless 是通过 YUM 直接安装的，
继续操作前先记录该 RPM。

```bash
sudo yum install anolisa
sudo anolisa --install-mode system adopt tokenless
```

YUM 安装的 CLI 位于 `sudo` 可见的系统路径。`get.agentic-os.sh` 安装在用户
目录中的 CLI 可能会被 `sudo` 的 `secure_path` 隐藏。

后续 adapter 命令请用拥有目标 Agent 配置的用户执行。user scope 的 adapter
操作可以读取已采纳的 system 软件包，同时把框架改动留在当前用户的配置中。

### 1. 扫描 Agent 产品

```bash
anolisa adapter scan
```

如果目标框架未出现，先确认其 CLI 或应用已经安装，再重新扫描。

### 2. 启用一个 Adapter

```bash
anolisa adapter enable tokenless <framework>
```

例如：

```bash
anolisa adapter enable tokenless cosh
anolisa adapter enable tokenless openclaw
anolisa adapter enable tokenless hermes
anolisa adapter enable tokenless qoder
anolisa adapter enable tokenless claude-code
anolisa adapter enable tokenless codex
anolisa adapter enable tokenless opencode
anolisa adapter enable tokenless qwencode
anolisa adapter enable tokenless qwenpaw
anolisa adapter enable tokenless dsh \
  --profile web \
  --profile headless
```

只需启用实际使用的 Agent 产品。多个产品应分别执行并验证各自的命令。DSH 的全部
目标 profile 应写在同一条 enable 命令中。

DeepSeek Harness 按 profile 管理，因此必须至少提供一个 `--profile`。每个名称应与
`dsh --profile <profile>` 使用的名称一致，不带 profile 的通用命令会被拒绝。
后续 enable 或 re-enable 必须再次列出需要保留的全部 profile。

执行 OpenClaw adapter enable 或 tokenless 的 OpenClaw `install.sh` 即同意
插件声明的能力。两个入口仅在 `plugins install --help` 列出完整的
`--accept-capabilities` 参数时传递它，以兼容旧版宿主。独立的 `install.sh`
也只在安装器仍声明该参数有效时传递 `--dangerously-force-unsafe-install`；
将其列为 deprecated no-op 的宿主（OpenClaw 2026.6.5+）不再收到该参数，
安全扫描改由 `security.installPolicy` 决定。

对于 OpenClaw，anolisa 会先尝试普通安装，默认不会加入 unsafe-install 覆盖参数。如果 OpenClaw 的安全扫描拒绝此 Plugin，应先阅读其报告；确认接受风险后，才显式重试：

```bash
anolisa adapter enable tokenless openclaw \
  --allow-unsafe-plugin-install
```

如果当前 OpenClaw 不支持底层覆盖参数，或已把它标记为无效的废弃选项，anolisa 会拒绝上述参数；此时应按照错误中的 `security.installPolicy` 指引处理。

组件软件包可以安装在 system scope，adapter receipt 仍由当前用户管理。只有
目标框架配置和 receipt 都明确归 root 所有时，才需要使用 `sudo`。

### 3. 检查状态

```bash
anolisa adapter status tokenless
anolisa doctor tokenless
```

完成后重启目标 Agent CLI 或 IDE。已经运行的会话通常不会动态载入刚安装的 Hook/Plugin。

### 4. 禁用

```bash
anolisa adapter disable tokenless <framework>
```

请用启用 adapter 的同一用户执行禁用操作。只有 root 管理的 receipt 需要在
两个操作中都使用 `sudo`。

禁用后重启目标 Agent。卸载 Tokenless 前必须先释放所有已启用的 Adapter。

## npm 安装后的手动接入

npm 的 postinstall 脚本会尝试把 Adapter 资源复制到：

```text
~/.local/share/anolisa/adapters/tokenless/
```

应确认该目录确实存在。Adapter 复制属于补充步骤，失败时只输出警告，不会让二进制安装失败；因此可能出现命令可用但这里没有资源副本的情况。目录缺失时应检查 npm postinstall 警告，并优先改用 anolisa 管理的安装。

npm 安装不会创建 anolisa 组件安装记录，因此不要假设 `anolisa adapter enable` 能管理这次安装。OpenClaw、Hermes、Qoder、Claude Code、Codex、OpenCode、Qwen Code 和 QwenPaw 可以运行各自的安装脚本：

```bash
bash ~/.local/share/anolisa/adapters/tokenless/<framework>/scripts/install.sh
```

例如：

```bash
bash ~/.local/share/anolisa/adapters/tokenless/claude-code/scripts/install.sh
bash ~/.local/share/anolisa/adapters/tokenless/opencode/scripts/install.sh
```

卸载相同 Adapter：

```bash
bash ~/.local/share/anolisa/adapters/tokenless/<framework>/scripts/uninstall.sh
```

脚本会调用框架自身的 Plugin/Extension 机制；按照脚本输出完成重启。安装脚本缺失、失败或框架版本不兼容时，优先改用 anolisa 管理的安装方式。

在安装器仍执行安全扫描的宿主上，OpenClaw 安装脚本会带 `--dangerously-force-unsafe-install` 调用 `plugins install`，因为 Plugin 通过 Node.js 子进程 API 启动 `tokenless` 二进制；将该参数列为 deprecated no-op 的宿主不再收到该参数，安全扫描由 `security.installPolicy` 决定。运行前应审查已安装的 Adapter 源码和 OpenClaw 安全策略。如果策略不允许该覆盖参数，就不要安装此 Plugin。

### npm + Cosh-NG

Cosh-NG 使用 Extension 目录，不提供单独的 `scripts/install.sh`。将 npm 安装的共享资源复制到用户 Extension 目录：

```bash
mkdir -p ~/.copilot-shell/extensions/tokenless
cp -R ~/.local/share/anolisa/adapters/tokenless/common/hooks \
  ~/.local/share/anolisa/adapters/tokenless/common/commands \
  ~/.local/share/anolisa/adapters/tokenless/common/cosh-extension.json \
  ~/.copilot-shell/extensions/tokenless/
```

完成后重启 Cosh-NG。移除前先退出 Cosh-NG，并确认目标目录确实是本次 npm 安装创建的 Tokenless Extension。

## Agent Adapter 生效提示

### Cosh-NG

Extension 在启动时发现。启用后重启 Cosh-NG，并运行一个 Shell 工具任务，再使用 `tokenless stats list` 检查记录。

### OpenClaw

如果 OpenClaw CLI 不可用，Tokenless 会检查状态目录下的 `plugins/tokenless`、
`extensions/tokenless` 以及 `openclaw.json`（可用 `OPENCLAW_CONFIG_PATH` 指定）。
如果任一路径仍然存在、配置中仍提及该插件，或配置文件无法读取，独立卸载程序会以
非零状态退出，保留适配器和安装记录以供重试。

请先检查并备份该配置目录。可以恢复 CLI 后重试卸载，也可以移走残留的插件路径，
清除 `plugins.allow` 和 `plugins.entries` 中过期的 Tokenless 注册项，再重试。
没有 CLI 时，卸载程序会检查整个文件。即使只在备注中写了 `see tokenless docs`，
也可能导致卸载暂停。恢复 CLI 后即可重试，无需修改无关配置。

RPM 卸载在插件清理失败时会发出警告并继续。检查受影响的配置后，可以在对应环境
运行 `openclaw plugins uninstall tokenless`。

要求 OpenClaw 2026.6.6 或更高版本，并显式启用 Tokenless 插件。插件通过声明的工具结果
middleware，在同轮模型请求之前替换支持的文本结果；不另外压缩持久化副本。

安装脚本会在旧版宿主上使用上文说明的 OpenClaw unsafe-install 覆盖参数。确认风险并安装后，重启 Gateway。Plugin 代码默认启用响应压缩和 RTK 重写；PreTool 会显式声明 `post_tool_replacement`（`full_retrievable`、`lossless_only` 或 `none`）以便 Core 协调原生命令与 RTK 豁免，PostTool 会向 Core 传递整型 `exit_code` 供错误日志压缩使用；Core 会选择符合条件的无损 TOON 候选。由于底层检查已硬关闭，Plugin 的 Tool Ready 选项当前不会生效。

插件在 manifest 中声明 `tokenless_retrieve`；宿主工具策略必须允许该工具，恢复功能才能使用。
提交 prompt 时会根据当前历史重建授权。自动 compaction 事件只提供计数，不提供保留的
消息，因此会撤销此前全部 Marker 授权。保留下来的 Marker 在下一次提交 prompt 时恢复
可用；此后新产生的压缩结果仍可立即取回。

Tokenless 只处理 OpenClaw 交付的结果。2026.8.2 等旧版宿主只要注册了适用的结果
middleware，就会在回调前将每个文本块裁剪到 100,000 个 UTF-16 Code Unit，即使
middleware 不返回替换内容也是如此。过大的 `details` 也可能被截断，丢失退出状态等
字段。Fail-open 保留的是收到的结果，无法恢复宿主已经移除的文本或元数据。因此，被
截断的 JSON 可能直接透传而不压缩。这些宿主仍在该限制内受支持。

如需在此边界接收完整的原生文本结果，建议使用包含
[上游提交 `2f620b970a04`](https://github.com/openclaw/openclaw/commit/2f620b970a0458531588d6c8067540164197580e)
的 OpenClaw 构建。已验证构建和此前发布版均报告 `2026.10.2`，仅凭版本字符串不能
确认修复是否存在。旧式嵌套 `toolResult` 归一化、工具自身和下游模型上下文预算仍可能
限制输出。Tokenless 不会自动读取保存完整输出的文件，也不能恢复已丢弃的尾部。
设置 `post_tool_enabled: false` 可停止 Tokenless 注册该 middleware；其他插件仍可能
注册自己的 middleware。

可选的 `selective-claw` 上下文引擎在 `plugins.entries.selective-claw.config` 中配置，
与响应压缩适配器的配置相互独立：

```json
{
  "plugins": {
    "entries": {
      "selective-claw": {
        "config": { "enabled": true, "freshTailTurns": 3, "dbPath": "~/.openclaw/selective-claw.db" }
      }
    }
  }
}
```

`~/` 会展开为当前用户的主目录。未设置 `dbPath` 时，归档为 `OPENCLAW_STATE_DIR` 下的
`selective-claw.db`；该环境变量未设置时使用 `~/.openclaw`。将插件的 `enabled` 选项设为
`false` 时，不打开数据库，也不注册上下文引擎或召回工具。

上下文引擎保留完整的最近轮次，并用连续的较新历史摘要填充剩余的本地估算 Token 预算。
预算允许时，省略轮次范围会附带 `expand_turn` 标记；无法容纳标记时，宿主日志仍会记录
省略范围，原始归档消息保持可用。如果最近轮次本身超过预算，组装会抛出插件入口导出的
`TokenBudgetExceededError`（`RangeError` 的子类）。宿主可以读取 `requiredTokens`、
`tokenBudget`、`freshTailTurnCount` 和 `freshTailMessageCount`，减少近期输入或提高预算后
重试。工具调用和工具结果载荷不会为了满足预算而被截断。

宿主预算缺失、非有限或非正时，沿用 128,000 Token 的默认值。无法容纳省略标记时，
模型看不到省略范围；宿主日志不保证模型会发现或恢复缺失上下文。归档召回的编号和
缓存行为不变。预算只约束插件成功返回的本地估算，不包括宿主追加的消息或提供方的
实际 Token 计数。OpenClaw 2026.5.22 会捕获组装失败并继续使用原始流水线消息，
因此插件拒绝不等于宿主限制了整个请求。

#### Selective-Claw 归档写入失败

Selective-Claw 将每次首次导入或历史对齐批次的消息写入放在同一个 SQLite 保存点中。
批次失败时回滚其中的写入并传递原始错误，因此空归档仍可执行首次导入。
解决存储故障（例如容量耗尽）后，再重试失败的操作。旧代码已经留下的部分导入不会自动修复。

若导入位于调用者已有的 SQLite 事务内，仍须由调用者提交。遇到 `SQLITE_FULL` 等错误时，
SQLite 自身可能中止整个外层事务，调用者必须处理该失败；连接不可用时，清理也无法保证回滚。
若保存点清理也失败，Plugin 会记录该二次错误，仍传递原始导入错误。仅凭这条警告无法判断
SQLite 是否已经结束事务；若无法完成清理，须先重新打开 Plugin 的数据库连接再使用。
该批次边界不覆盖后续摘要生成或上下文装配失败、其他生命周期调用，以及此前已提交的消息。
无需迁移数据库结构。

#### selective-claw 召回窗口

`expand_turn` 使用最近一次成功组装的上下文窗口中的轮次编号。每次 `assemble` 同时替换
内存召回窗口及其指向原始归档轮次的 SQLite 映射。`afterTurn` 继续归档消息和生成摘要，
但不改变已经发布的窗口。归档消息的角色和内容与发布时一致的完整轮次，可以在缓存淘汰
或重启后恢复。保存的消息边界排除后来追加到同一个归档轮次的消息。边界或发布时显示的
内容无法恢复时，缓存丢失后会返回缺失。这包括局部轮次、改写轮次、工具角色写法不同的
轮次，以及没有保存消息边界的旧映射。窗口之外的编号仍按原有归档编号查找，返回存储的
角色和内容。
从旧窗口保留的标签会按最新成功窗口解析：如果该编号已对应另一轮，`expand_turn` 会
返回新对应轮次的内容，不提示映射已变化，也不会因标签过期而报告缺失。例如，后续
组装可使标签 `1` 从归档第 3 轮改为第 6 轮。同一会话的调用没有窗口或运行标识来区分
这些标签，并发运行也受此限制。

每次组装会读取会话已保存的映射。完全相同的映射会直接复用，不开启召回映射写事务，
因此已发布窗口不会仅为重复发布相同别名而请求写锁。首次发布或映射有变化时仍须写入。
此前的消息导入和摘要更新也可能写入；这不表示整个组装过程只读，也不协调同一会话的并发运行。

保存新的或有变化的映射是必要步骤：SQLite 写入失败会使 `assemble` 报错，在发布新的召回缓存或上下文
结果之前停止，并保留上一份完整映射。宿主会收到上下文组装错误；插件不会静默回退或
自动重试写入。操作人员须先修复归档的写入权限、可用空间或其他已报告的 SQLite 问题，
再重试该操作。本次调用此前已经导入的消息不会回滚。若保存点清理也失败，插件会记录
该二次错误，同时继续抛出原始映射写入错误。告警不表示连接已恢复；再次使用前应重新打开
插件的数据库连接。`afterTurn` 不写入召回映射。
新增的 `recall_aliases` 表不会改写归档消息，旧版本会忽略该表；回退版本会恢复原来的
召回行为。

### Hermes

Plugin 在 Hermes 新会话中生效。重启 Hermes 后可执行返回 JSON 或长文本命令的工具任务验证结果
替换；PreTool RTK 阻止后重试改写默认关闭，仅当设置环境变量 `TOKENLESS_HERMES_PRETOOL_RTK=1`
时开启。当裸 `tokenless` 能从 Shell 的 `PATH` 解析时，Marker
可以提示 Hermes 执行 `tokenless retrieve`；成功的恢复结果不会再次进入压缩。对于不带独立 `error`
信封字段的失败 Shell 命令，Hermes 会转发 `exit_code`，由 Core 执行大体积
错误日志压缩并保留关键诊断事实。`terminal` 命令退出码非零或超时时，即使 Hermes 标记为 `ok`，
也按失败处理。

其他 Hermes 工具返回的 JSON 会保持合法，并保留顶层字段，因为 Hermes 需要从中读取
`bytes_written`、`success` 等值。这类结果不会转换成 TOON 或其他文本形式。Hermes 会用 `todo` 的结果
恢复待办列表，因此其中的条目不会被省略。失败结果为 JSON 对象时，诊断信息会写入 `additional_context` 字段。

卸载会禁用插件并移除安装时创建的 `plugin.yaml` 和 `__init__.py` 链接。插件目录里的其他文件会保留。
如果其中一项已被替换，或失效链接指向另一个安装前缀，卸载会在禁用插件前停止。请检查提示中的路径，
将需要保留的本地修改移到其他位置后重试。再次启用前，Hermes 的 `plugins.disabled` 中可能仍有 `tokenless`。

### Qoder

Qoder IDE 和 qodercli 可能缓存 Plugin 配置。启用或升级后应完全重启 IDE。若出现旧 Hook 路径错误，参阅[Qoder Plugin 缓存问题](troubleshooting.md#qoder-plugin-缓存问题)。

对于懒加载 MCP 调用（`tool_name: "mcp_call"`），Qoder 适配器优先从 `mcp_context`（`server_name` 与 `tool_name`）解析真实工具名，缺失时回退到 `tool_input.toolName`（及可选 `serverName`/`server_name`），且对无 `server_name` 的裸工具名统一保留 `mcp__` 命名空间前缀以避免与内建文件/Shell 工具分类冲突、始终留在 `api_response` 路由；仅含遥测字段（`mcp_operation` 与 `mcp_invocation_path`）的 `mcp_list`、`mcp_get`、`mcp_call` 回调直接跳过。含多模态块的 MCP 结果原样透传；纯文本 MCP 内容块数组会将裸字符串省略提示包装为 `{"type": "text", "text": "..."}`（前一块末尾无换行时补一个前导换行），并在满足净收益时直接返回原始 JSON 数组而非转义字符串，其余通用结构化对象仍序列化为 JSON 字符串。

### Claude Code

Marketplace Plugin 在 Claude Code 重启后生效，也可以按照安装脚本提示刷新 Plugin。

### Codex

随包提供的 Codex `install.sh` 和 `uninstall.sh` 脚本使用 `XDG_DATA_HOME`
（默认为 `~/.local/share`）下的 `anolisa/codex-marketplace`。遇到安装冲突时，
请先备份并移走冲突文件。安装脚本创建 `marketplace.json` 时，会在同一目录
创建名为 `.tokenless-manifest` 的硬链接来记录文件归属。注销后，卸载脚本会
清理指向当前插件的链接。只有清单未经修改且与归属记录仍指向同一个文件时，
脚本才会删除清单。旧版清单、用户复制的清单和没有归属记录的清单都会保留，
包括文件系统不支持硬链接的情况。

通过独立脚本卸载旧版适配器或从 npm 切换到源码安装时，脚本会保留旧的
marketplace 目录。重新安装前，请检查保留下来的 `tokenless` 链接是否仍然
有效。如需移走旧目录，请先备份本地文件。

托管命令 `anolisa adapter enable tokenless codex` 使用
`anolisa/codex-marketplaces/<marketplace>/`。禁用适配器时会删除安装记录中指定的
整个目录，旧记录可能指向 `anolisa/codex-marketplace`。请勿在这两处存放个人文件。

Codex 生命周期和检测脚本仅在 `HOME` 为绝对路径时，才从中查找用户级 Codex 和 Tokenless CLI。未设置、空值或相对路径的 `HOME` 不会增加用户级候选。包含空格的绝对路径仍受支持。显式 `CODEX_BIN`、`PATH` 和系统 CLI 查找保留原有优先级。这条规则仅适用于 CLI 查找。

Plugin 在新的 Codex 会话中加载。关闭旧会话并重新启动后验证行为。Codex 的 PostToolUse Hook 不能替换或抑制原始输出，因此 Plugin 不追加压缩内容，也不记录响应压缩候选，只对识别出的环境失败追加上下文。真正的首轮节省来自 RTK 在执行前重写受支持的 Shell 命令。

### DeepSeek Harness

原生 Bundle 会在选定的 DSH profile 启动时加载。启用 Bundle 或修改 profile patch
后，重启 `dsh --profile <profile>`，运行一个返回可压缩 JSON 的工具，再检查
`tokenless stats list`。禁用命令是 `anolisa adapter disable tokenless dsh`。
receipt 已经记录 profile 名称，因此 disable 不再接受 `--profile`。

### OpenCode

Schema 压缩使用宿主提供给模型的 JSON Schema，并保留运行时参数校验器。
仅提供运行时校验器的宿主会跳过 Schema 压缩；响应压缩和命令重写仍然可用。

OpenCode 启动时会自动加载配置目录下的 Plugin。通过 ANOLISA 管理安装时，使用：

```bash
anolisa adapter enable tokenless opencode
anolisa adapter status tokenless
anolisa adapter disable tokenless opencode
```

内置 driver 按 `OPENCODE_CONFIG_DIR`、`XDG_CONFIG_HOME/opencode`、`~/.config/opencode`
的顺序解析配置目录。它不读取 `TOKENLESS_OPENCODE_CONFIG_DIR`；如需与独立脚本共用自定义目录，
请设置 `OPENCODE_CONFIG_DIR`，禁用时也保持相同的目录设置。

上述 Bundle 生命周期脚本仍可用于 npm 和手工安装，源码构建可使用 `make opencode-install`。
这些脚本额外支持 `TOKENLESS_OPENCODE_CONFIG_DIR`，其优先级最高。两种方式都会创建
`plugins/tokenless.js`，并拒绝覆盖冲突的文件或链接。ANOLISA enable 会将已存在且指向同一
插件源文件的链接纳入 receipt 管理，之后 disable 会删除该链接。链接按原目录展开相对路径后，
必须与记录的源路径一致；通过目录别名或不同安装前缀指向源文件的链接会作为冲突保留。
这样可以确保源目录删除后仍能清理。

通过 ANOLISA 启用前，请使用原安装 profile 以及原有的 `PREFIX` 或 `SHARE_DIR` 覆盖值
卸载冲突的独立链接。例如，在 Tokenless 源码目录中移除使用默认 system 前缀安装的链接：

```bash
make opencode-uninstall INSTALL_PROFILE=system PREFIX=/usr
anolisa adapter enable tokenless opencode
```

两条命令都应保持原配置目录设置。如果使用 Bundle 中的 `scripts/uninstall.sh`，请运行
原 adapter Bundle 内的脚本；若设置了 `ANOLISA_ADAPTER_DIR`，它也必须与原目录匹配。
从其他前缀卸载会保留链接，输出 warning 并以 0 退出；启用前请确认链接已移除。如果原 Bundle
已不可用，请用 `readlink` 检查 `plugins/tokenless.js`，仅手动移除确认过的旧符号链接，
保留无关文件和目录。

若要恢复独立脚本管理，请先完成 `anolisa adapter disable tokenless opencode`，包括所有
待恢复的操作。清理成功前应保留错误中报告的恢复目录；独立脚本不会恢复 ANOLISA 的 receipt
或 journal。之后再运行 `make opencode-install` 或 Bundle 中的 `scripts/install.sh`。

启用或禁用后请重启 OpenCode：已有进程会保留加载的插件及其工具输出替换行为，直到重启。
启用并重启后，执行一次工具调用，再运行 `tokenless stats list` 检查统计记录。

### Qwen Code

独立 Adapter 脚本的 `QWEN_BIN` 可指定 `PATH` 中的命令名或可执行文件路径。
安装、检测与卸载时应保持相同取值。设置 `ANOLISA_DRY_RUN=1` 后，安装和卸载只输出
操作预览，不会调用 Qwen CLI。

Extension 在新的 Qwen Code 会话中加载。重启后执行一次工具调用验证。

如果 Qwen CLI 不可用，清理已有的 `~/.qwen/extensions/tokenless` 目录需要 Python 3。
卸载脚本可以移除空目录，或仅包含顶层名称均为 `tokenless` 的旧版注册文件的目录。
遇到链接注册、额外文件或无法核实的记录时，脚本会停止。请先备份本地改动，
恢复 Qwen CLI 后重试。如果 RPM 包已卸载，请运行 `qwen extensions uninstall tokenless` 完成清理。

### QwenPaw

该 Adapter 是一个 QwenPaw Plugin。自带安装脚本及 `make qwenpaw-install` 会先让
QwenPaw 在隔离的临时工作目录中准备插件，再将其发布到 `<工作目录>/plugins/tokenless/`。
发布需要 Python 3 和文件系统支持不覆盖已有路径的重命名。独立的
`anolisa adapter enable tokenless qwenpaw` 命令使用 ANOLISA 内置驱动。驱动会核验自己的
归属凭据，升级受管插件时会备份原目录。驱动与脚本使用不同的归属标记，后续升级请沿用
原来的安装方式。

该依赖是对应 GitHub Release 中的
`anolisa_tokenless` wheel，因此首次安装需要联网。QwenPaw 只在其解释器的包元数据里找不到 `anolisa_tokenless`
时才运行 pip，所以离线主机可先用 `pip install` 把 wheel 装进 QwenPaw 的 Python 环境；同样的规则意味着已装过的旧版
wheel 不会被 `plugin install` 升级。因此安装脚本会通过 `qwenpaw` 命令背后的解释器确认 `anolisa_tokenless`
可导入且具备插件需要的 SDK 接口，没有 wheel 匹配当前平台（`requirements.txt` 列出 Linux x86_64、Linux aarch64
以及 macOS arm64 和 x86_64）时安装失败。插件本身也会拒绝在旧版 wheel 上注册并在日志中给出所需的 release，而不是在第一次模型
调用时报错。插件需要 Tokenless 0.9.8 提供的恢复入口及 `PostToolRequest.exit_code` 字段。请在 QwenPaw 的 Python 环境中安装与插件 Release 匹配的
SDK Wheel；0.7.14 或 0.8.0 等旧版 Wheel 不提供这些 API。工作目录与 QwenPaw 本身的解析一致：`QWENPAW_WORKING_DIR`，否则 `COPAW_WORKING_DIR`，否则已存在的
`~/.copaw`，否则 `~/.qwenpaw`。没有 `qwenpaw` 命令时安装脚本打印提示并以 0 退出，`make setup` 在未安装 QwenPaw
的主机上可以完整跑完。

正在运行的 QwenPaw 会热加载插件；否则启动 QwenPaw 即可。Schema 压缩和 `tokenless_retrieve` 工具从下一次
模型调用开始生效；命令重写发生在 QwenPaw 的审批步骤之后，因此已批准的 `execute_shell_command` 会执行改写后的
命令。工具分类与其他 Tokenless 宿主适配器一致：`execute_shell_command` 为命令输出（启用 PreTool RTK 改写；非零退出失败时会解析 QwenPaw 失败头并将 `exit_code` 透传进入 Core 的错误分支），显式的文件读取、媒体查看与上下文回溯内置工具（`read_file`、`migration_compat_read_file`、`recall_context`、`recall_history`、`recall_history_python`、`view_image`、`view_video`、`view_audio`）作为文件内容原样透传，`tokenless_retrieve` 跳过 PostTool 压缩，其余所有工具（其他内置工具、MCP 工具、Skill、自定义插件工具以及后续 QwenPaw 版本新增的工具）默认按 API 响应压缩且不启用 PreTool RTK 改写（纯文本与源码在 Core 中仍原样透传）。QwenPaw 自己的工具结果裁剪在 Tokenless 之后运行，且保留结果头部（最近两条工具结果 50000 字节，更早的 3000
字节，溢出部分写入 `tool_results/`），因此压缩结果末尾的恢复指令只在结果未超出该预算时可见；被省略的内容仍可用
`tokenless retrieve` 从 Stash 取回。统计记录默认按 QwenPaw 工作区写入 `<workspace>/.tokenless`。可在 QwenPaw 环境中设置绝对路径 `TOKENLESS_DATA_DIR` 覆盖此位置；相对路径会被拒绝。运行 `tokenless stats list --data-dir` 时指向实际使用的目录。

新安装的插件带有 `.tokenless-owner` 归属标记。升级时，安装脚本会将整个旧目录保留在 `<工作目录>/plugins/.anolisa-tokenless-backup.<随机值>/tokenless` 并打印备份位置；用户添加的文件保留在备份中，不会自动复制到新插件。如果三个插件文件已经匹配，目录和额外文件保持不变，此时不会重新安装依赖。旧安装没有标记或目录属于其他插件时，如果文件不同，脚本会保持原目录不变；若明确要替换并保留备份，可在安装命令中设置 `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1`。目标为符号链接或普通文件时始终拒绝安装。如果发布失败，脚本会尝试恢复旧目录；若目标路径已被占用而无法恢复，会报告备份位置。卸载前请保存需要的内容。

从 0.9.10 或更早版本升级时，若旧目录没有标记且文件不同，`make setup` 会在安装
QwenPaw 插件时停止，提示 `ownership is unverified`。请检查目录路径和内容，确认之前
使用的是 Tokenless 自带脚本后，在 `src/tokenless` 目录下沿用原安装设置，单独重试
这一步。使用默认安装设置时，执行一次以下命令即可。

```bash
ANOLISA_TOKENLESS_FORCE_ADAPTERS=1 make qwenpaw-install
```

记下备份路径，重启 QwenPaw 加载新插件。若之前使用 `anolisa adapter enable tokenless qwenpaw`
安装，请继续用该命令升级。

冻结打包的 QwenPaw 桌面版本尚未验证；若其把
依赖安装在临时工作目录中，这些依赖可能随临时目录清理而丢失。

卸载脚本会保留其他作者发布的同名插件。移除 ANOLISA 插件前，脚本会借助 Python 读取
已安装插件的清单，即使 QwenPaw CLI 不可用也会执行这项检查。如果无法读取清单，脚本会
报错退出，组件卸载器会保留适配器文件以便重试。请检查脚本提示的插件路径，并按提示处理后重试。

### WorkBuddy

WorkBuddy（腾讯 CodeBuddy）的各产品形态共用同一套 Hook 协议：CodeBuddy Code CLI、WorkBuddy 桌面版（IDE）与 WorkBuddy 企业版都读取用户级 `~/.codebuddy/settings.json` 中的 `hooks` 键，其结构沿用 Claude Code 的 matcher 组形态。较新的 CodeBuddy CLI 版本虽然也提供了插件系统，但 `settings.json` Hook 仍是唯一同时覆盖三种宿主的集成面，因此随附的生命周期脚本把 Tokenless Hook 组合并进该文件：

```bash
# 先通过 `make -C src/tokenless install`（或 RPM）安装 Adapter 资源，然后：
make -C src/tokenless workbuddy-install
# 或直接运行脚本：
bash ~/.local/share/anolisa/adapters/tokenless/workbuddy/scripts/install.sh
# 移除：
bash ~/.local/share/anolisa/adapters/tokenless/workbuddy/scripts/uninstall.sh
```

用户已有的 Hook 配置和其他所有设置键都会被保留；卸载脚本只移除 Tokenless 自己的条目。两个脚本都通过临时文件改写 `settings.json`，且从不放宽已有文件的权限位——`.codebuddy` 目录可能存放凭据（官方支持在 `settings.json.env` 中保存 `CODEBUDDY_API_KEY` 与认证 token）；新建的 `settings.json` 默认使用 `0600`。替换前还会校验临时文件的属主与属组是否已恢复成原文件的：当这一步不被允许时（例如以其他账户运行且没有 `chown` 权限），两个脚本都会输出 `cannot preserve the ownership of …` 并报错退出，保持原有 `settings.json` 不变，而不是把它替换成一个真正属主可能已无法读取的 `0600` 文件。此时请以文件属主身份重新运行脚本。当 `settings.json` 是符号链接时（dotfiles 托管配置的常见形态），两个脚本都会先解析链接并改写它指向的文件，链接因此得以保留，Hook 也会落到用户真正维护的那份配置里；若链接指向不存在的路径，或指向的不是普通文件，脚本会输出 `… is a symlink to …` 并报错退出，而不是把它替换掉。解析出的目标文件还必须与链接属于同一账户：跨账户（特权）运行时，脚本会输出 `… is a symlink to …, which is owned by uid …` 并报错退出，而不是把改写落到链接指向的任意位置——dotfiles 链接照常可用，但指向他人文件的链接无法把改写重定向出去。

命令重写 Hook 输出 WorkBuddy 的 `modifiedInput` 部分字段覆盖，并同时返回官方 PreToolUse 契约要求参数修改生效所必须的 `permissionDecision: "allow"`（契约的故障排查明确：其他任何决策下工具都按原参数执行）。由于 `allow` 会绕过宿主的权限确认，Hook 只在重写获得背书时才输出它。Protocol v2 将 rtk 执行移入 Tokenless Core，而 Core 向 Hook 上报时刻意不区分 Allow 判定（rtk 权限规则批准）与 Ask/Default 判定（未背书），Hook 因此无法证明重写已获背书。WorkBuddy 契约无法把 `modifiedInput` 与确认弹窗组合使用（输出 `ask` 时参数修改会被静默丢弃），因此默认情况下，Hook 原样透传原始命令，保留宿主自身的权限流程。愿意跳过宿主确认运行重写的用户可以设置 `TOKENLESS_WORKBUDDY_AUTO_ALLOW=1`，此时 Hook 输出重写及 `allow`，决策原因中会明确记录该绕过。响应压缩在 CodeBuddy Code CLI 宿主下通过 `updatedToolOutput` 整体替换工具结果；CLI 宿主由多信号组合识别，且每个信号都向非 CLI 方向保守失败：`CODEBUDDY_FORCE_HEADLESS_BUNDLE`（自 CLI 2.136.0 起由 WorkBuddy 宿主在启动 headless bundle 前设置）是宿主持有的正向证据；`CODEBUDDY_SESSION_KIND=daemon` 标记常驻 daemon 工作进程（官方 Daemon Mode 参考将该变量记载为 worker 类型，`daemon start` fork 的常驻子进程会在参数前补 `--serve`）；进程祖先中的 CLI 二进制（`codebuddy` / `codebuddy-code` / `cbc`）若携带托管 sidecar 标志（`--prewarm` / `--prewarm-force` / `--teammate-mode`），即使在早于该 marker 的产物中也属于被托管的 headless 进程；不携带这些托管信号的 CLI 二进制祖先即为独立 CLI。此处刻意不要求控制终端——受支持的 headless 形态（用于 CI/CD 与 stdin 管道的 `-p` / `--print`，以及 `--acp`、`--bg` 和用户自启的 `--serve` Web UI）本来就没有 TTY，CLI Hooks 契约在这些场景下同样支持 `updatedToolOutput`。`--serve` 刻意不作为宿主证据：官方 Web UI 参考记载用户直接以 `codebuddy --serve` 启动 Web UI，该形态是独立 CLI 会话；参数形态完全相同的常驻 daemon 子进程改由上述 daemon 会话类型区分。除 `daemon` 之外的会话类型（`interactive` / `bg` / 未声明）绝不作为宿主证据——独立 CLI 自己的会话也会声明它们（如 `codebuddy --bg` 声明 `bg`）。marker 缺失绝不会被当作独立 CLI 的证明：它自 CLI 2.136.0 才存在，而声明的支持范围从 1.16.0 开始，更早的产物已经携带托管模式；早于 marker 且不携带上述任何托管信号的 sidecar 形态会按 CLI 处理——这是良性的，因为这类 bundle 执行的是同一份 CLI Hooks 契约。`CODEBUDDY_PROJECT_DIR` 同样无法区分，IDE Hooks 参考也为 IDE Hook 脚本列出了该变量（CLI 的 Hook 能力要求 CodeBuddy Code v1.16.0 及以上版本）。宿主分类在任何压缩动作之前完成，非 CLI 宿主不做压缩工作，也不会产生压缩统计或 stash 记录：PostToolUse 钩子仍会拉起一个 `tokenless compress` 子进程，由它完成宿主分类后原样返回工具结果；在没有 `/proc` 的平台（macOS）上，分类器每次调用还会额外执行一次 `ps` 扫描。IDE 与企业版宿主的 PostToolUse 契约只定义了追加式的 `additionalContext`，原始工具结果会保留，经由它压缩反而会让上下文变长，因此在这些宿主上压缩被禁用，只交付真正追加式的环境归因诊断。安装或移除后请重启 WorkBuddy/CodeBuddy；CodeBuddy CLI 的 `/hooks` 面板可能会要求你先审核外部添加的 Hook 才会生效。

生命周期脚本由 `make -C src/tokenless install`、RPM、npm 的 postinstall 复制，以及 raw 方式的 `anolisa install` 组件契约安装——契约中的 `workbuddy` `[[adapters]]` 条目会把本 Adapter 目录与其他 Adapter 一起铺设。WorkBuddy 仍没有内置 anolisa 驱动，本版本也未注册进 `anolisa adapter enable`；请通过生命周期脚本安装或移除 Hook。

`scripts/detect.sh` 是只读脚本，采用与其他生命周期 Adapter 一致的三态退出码汇报状态：`0` = 已检测到 WorkBuddy/CodeBuddy 且 Tokenless Hook 已安装；`1` = 已检测到但 Hook 尚未安装；`2` = 缺少前置条件。缺少 `~/.codebuddy` 视为未安装 WorkBuddy/CodeBuddy，`detect.sh` 返回 `2`；而 `install.sh` 对同样情况做优雅跳过（输出提示并以 `0` 退出），因此在没有 WorkBuddy 的主机上运行生命周期脚本不会失败。本版本中，缺少 `tokenless` 或 `rtk` 二进制同样按前置条件缺失（退出码 `2`）上报。

RPM 卸载钩子（`%preun`）以 root 身份运行，因此只会清理 root 用户的 `~/.codebuddy/settings.json`。在多用户主机上，其他用户需要自行运行 `uninstall.sh`。

## AgentScope 框架集成

AgentScope 是 Python SDK 的第二层，不是产品 Adapter。完整的构建、版本、挂载、配置与验证说明
现已放在 [AgentScope SDK 集成](../../../developer-guide/zh/sdk/tokenless/agentscope.md) 子文档。本标题继续保留，作为已有链接的兼容入口。

## 验证 Agent Adapter

对于 Agent Adapter，不要只以“安装命令退出码为 0”作为成功标准。至少完成：

```bash
tokenless --version
anolisa adapter status tokenless
tokenless stats list --limit 5
```

然后在目标 Agent 中执行一次有明显输出的工具任务。如果 `stats list` 仍为空，请按照[启用后没有产生统计记录](troubleshooting.md#启用后没有产生统计记录)排查。

## 相关文档

- [快速开始](index.md)
- [Python SDK](../../../developer-guide/zh/sdk/tokenless/index.md)
- [AgentScope SDK 集成](../../../developer-guide/zh/sdk/tokenless/agentscope.md)
- [效果度量](measuring-savings.md)
- [配置与数据隐私](configuration-and-privacy.md)
- [故障排查](troubleshooting.md)
