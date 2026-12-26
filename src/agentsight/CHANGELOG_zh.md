# 更新日志

## 0.19.1

### 修复
- 保留跨多次读取的多行 SSE 帧；已存储的 Token JSON 无效时返回错误；轨迹采集器在首次扫描前和扫描间隔为零时均响应停止信号。
- 因果分析保留长步骤中的请求证据；识别 ChatML 工具回复及角色别名，并计入开发者提示词的 Token。
- 区分轨迹中的嵌入引用 ID，并使用 Hermes 会话的最近活动时间。
- 批量 ATIF 导出保留只有缓存计数的用量；延迟统计按不区分大小写的规则分组，与数据库排序规则一致。
- 处理静态 SSL 读取探针的重复候选；Dashboard 的 URL 时间筛选拒绝非十进制时间戳。
- 校验采集总数、故障报告总数和 h2load 计数；按时间戳计数资源采样，并对齐多轮 A/B 对比的采样时间。
- 内核版本仅含空白时不启动 enforcer；修复源码路径含空格时无法加载 Makefile 片段的问题。

## 0.19.0

### 部署
- Linux 7.0 存在 eBPF 校验器兼容问题，随包提供的服务启动器会跳过可选的 enforcer，主服务仍启动采集和 Dashboard。RPM 仍包含 enforcer 二进制；直接运行该二进制不会经过启动器的内核版本检查。

### 修复
- SSE 中断检测能识别结构化错误中的数值型错误码或状态；顶层 `error` 为 null 或空时，继续读取内层 `response.error`。
- 批量 ATIF 导出保留纯图片用户轮次和 `input_text` 内容。合并 Claude 分次上报的用量时保留已读取的输入和缓存计数；消息 ID 相同、请求 ID 不同的 Claude 请求分别计量。
- Dashboard 资源图按秒去重同一 PID 的采样，筛选变化时清除过期图表或调用数据；恢复时间范围前先校验，Token 节省跳转使用上一次成功查询的筛选条件。
- 离开轨迹复用标签页时取消未完成的列表和 LLM 判定请求，防止快速重复点击触发多次操作，重新判定单条轨迹后刷新时保留当前筛选项。

## 0.18.1

### 安全
- Agent 重启保留原 UID、GID、附加组、工作目录和环境，不再继承特权服务器的 root 身份。凭据缺失或不一致时拒绝重启，非特权服务器拒绝跨用户重启。
- 轨迹扫描拒绝符号链接目录与元数据文件，避免通过符号链接读取预期扫描范围之外的私有文件。

### 修复
- 重组分片的初始 HTTP/1 请求头，包括方法名片段，并与响应正确关联；HTTP/2 续帧不再落入 HTTP/1 前缀处理路径。
- 保留流水线中后续带 Content-Length 边界的 HTTP/1 请求，在原有预算内按响应顺序重放；不覆盖 chunked 流水线或独立捕获的并发请求。
- 明文 tap 重挂失败时保留可能仍有效的旧链接并允许重试，原进程退出时仍使用经过 inode 核验的文件描述符发现和挂载 tap。
- 保留 Qoder 原始会话 ID，已明确解析的调用不再等待 PID 兜底；实时与连接结束路径解码封装的 SSE 结果、对象工具参数、model_config 模型、trace ID 和工具 ID。
- 推理路径分类忽略 query 参数，Token、审计和 GenAI 判定一致；存储管理子路径仍排除，原始 HTTP 路径不变。
- 本地 JSONL 会话头按 JSON 解析而非字符串标记匹配，支持不同空白和 Unicode 转义，保留权威元数据中的会话 ID。
- 旧版 pre-v10 GenAI 会话库无需迁移即可只读查询，保留含缓存的计费语义并排除未迁移的辅助行。技能指标排除待处理及辅助调用，归一化 suite 前缀名称，热度仅按连续桶计算。
- grounding 观测按调用身份关联，优先精确 ID，隔离并行同级调用，并拒绝歧义别名或空白回显。
- grader 采用结构化工具结果判定，不再把成功结果、助手说明或工具参数误报为失败文本，保留明确的结构化错误。
- 准确性分析将空白工具调用 ID 视为未锚定，避免无关调用共享证据或去重键；需求检查排除失败写入，并保留 Codex apply_patch 的全部文件目标。
- 偏好分类和排他键统一处理大小写及空白，保留得到佐证的冲突，显示截断前先比较完整值。
- 空闲间隔检测排除注入的用户 Step，浪费候选排除末尾尚未重放的提示词；正常退出与崩溃的同级 PID 不再互相污染崩溃判定。
- 优雅退出时，SQLite 可写或在有界退出窗口内解锁即可输出重试溢出的已完成调用，不再立即丢弃。
- Agent 健康读取出错时清除旧结果，废弃旧 Token 节省请求；切换语言时保留 containment 弹窗输入及提交状态，终态动作停止计时器。
- 无前缀流式验证保留选定的时间截止；指标 socket 扫描、proc stat 解析、h2load 汇总和统计计算正确处理竞态、不可读输入及非有限值。

### 兼容性
- 配置 schema 仍为 6，C FFI 函数签名与事件布局不变，三个 RPM 布局和可选插件弱依赖保持不变。
- 重启后的 Agent 保留自己的身份而非 root 权限；无法安全取得目标凭据时改为拒绝重启，不再提升权限。

## 0.18.0

### 新功能
- 轨迹查看器可用前后按钮或 Enter/Shift+Enter 跳转匹配轮次，自动显示屏幕外的匹配项，并同步火焰图会话选择且保留筛选焦点。
- 已采集轨迹与本地会话支持按活动时间窗口筛选，会话日志使用选定范围，子 Agent 按采集到的父会话分组，孤立子会话仍可见。
- 新增 `Http2TrackingState` 与解析器跟踪辅助方法，区分未跟踪、完整帧边界和不完整帧；复用连接开始 HTTP/1 时清除旧 HTTP/2 状态。

### 安全
- 健康探测不跟随重定向：本地 3xx 响应视为正常应答，不再发起外部请求或误报 Agent 无响应。
- URL 登录失败时也清除登录 token，登录后刷新认证状态，Dashboard 修改请求收到 401 时跳转登录。
- 否定或失败的安全判定不再显示为成功，保留非空备用详情，异常时间戳不再导致时间线崩溃。

### 修复
- 保留 Gemini 流式工具调用、工具定义、采样设置、模型与响应 ID、签名和原始 SSE 结尾；编码后的 JSON 含空格时仍正确关联响应 ID。
- 恢复截断 SSE 的用量与模型字段，部分用量恢复限定到对应调用，并正确完成使用 Content-Length 的 SSE 流。
- 在实时、连接结束及非流式路径恢复 OpenAI Responses 的终止消息、推理和同级工具调用，不重复已经输出的内容。
- 已存储 Chat Completion 的读取、元数据更新与删除不再计入推理、待处理调用、Token、审计、GenAI 或资源统计，POST 推理创建保持原行为。
- 交错的 Claude 用量仅统计一次，Codex 用量缺失、为 null 或 rollout 尾部出现时保留基线，Cline 重试 Step 累加用量。重试不可读的 Cline 用量文件，并处理 Hermes 空数据库字段及用量。
- 保留回答与结果完成时间和分组活动，性能统计使用 Step 结束时间，缺少时间戳时仍保留工具失败及重试顺序。
- ATIF 工具定义 Token 与系统提示词分别计量，统一 trace 详情总量，保留提供方 patch 调用状态，支持 Tokenless 统计 ID 为 null。
- 辅助或失败调用不再破坏提示词缓存对比链，历史只读 GenAI 数据库也可进行缓存诊断。
- 优化轨迹使用可写存储持久化；旧版优化、审计、AW 审计、中断和轨迹数据库可不经迁移直接读取，失败的 LLM 偏好查询不写入缓存。
- eBPF 查询失败时保留独立的日志会话与搜索兜底结果，抓取导出报错后可打开已有的日志 ATIF，并正确区分重复同级键与会话别名。
- Hermes 子会话与转换器描述的子 Agent 分类一致，Codex 子 Agent 不计入人工偏好，工具观测正确归入轮次，注入的用户 Step 不计入轮次或分诊。
- 保持快照时间顺序，重新开始过期快照分页，区分快照请求错误，选择子 Agent 后重定向因果分析，读取报错时清除旧安全与拦截数据。
- 废弃过期删除与预览读取，时间范围改变时重新加载 Agent，重置不存在的技能指标 Agent，切换提供方时清除旧自定义模型。
- 保留已解决的中断状态并去重崩溃导出，所有受跟踪的 Agent 均处理退出，包括 DNS 跟踪的进程。
- 经核验的命名空间目标可覆盖既有后代，保留活动策略版本，扫描结果绑定当前保护草稿。核验持有的文件身份，身份无法确认时报告缺口，不删除已被复用 PID 占有的状态。
- 正确读取 proc maps 的路径及非 UTF-8 proc 条目，发现会话时跳过目录，卸载探针时保留 SSL 负缓存，重试不可读的明文 tap 探针。
- 保留重复 HTTP/1 内容编码与 HTTP/2 分帧路由，带引号的探测分隔符不被拆开，探测调用错误明确记为失败。
- 旧异步页面读取不再恢复过期选择、预览或时间线，剪贴板回退复制后恢复焦点，仅复制成功时提示成功。
- 去除注入的系统上下文标签时不丢失真实内容，提取 JSON 时忽略普通说明文字中的括号。
- 资源报告容忍空字段、异常 CSV 和 manifest/config 类型，批量分析隔离解码上限失败，并对齐容量搜索与持续压测的 QPS。

### 构建与兼容性
- 仓库构建使用已提交的 pnpm 锁文件冻结安装 DSH 插件依赖（pnpm 11.25.0），之后显式编译插件。
- 配置 schema 仍为 6；C FFI 函数签名和事件布局、三个 RPM 的职责及插件弱依赖均不变。
- 命名空间保护仍要求可核验的进程及文件身份和有界预检。绑定后创建的挂载不会自动继承保护，应在内层进程挂载建立后单独绑定。

## 0.17.1

### 新功能
- Linux `serve` 进程支持通过 `--aw-binary`、`--aw-audit-state-dir` 导入 AW 公共执行审计，并用 `agentsight aw-audit` 查询私有投影。不可变执行对象与链游标一起提交，导入可达状态和上次成功检查分别报告。

### 安全
- 配置加密 salt 以仅属主可读的权限原子创建，读取时拒绝符号链接与 FIFO，并协调不支持硬链接的文件系统上的并发创建。
- fact-check 将以连字符开头的符号作为 grep 字面模式处理，文件与路径检查限定在仓库内并解析符号链接；跳过空白符号，接受仓库内的绝对路径。

### 修复
- 通过被观测进程的命名空间固定共享 SSL 镜像并校验映射身份，原进程在挂载过程中退出不再使剩余探针失效。启动预挂载探针跨进程退出保留，启动程序被替换时重新加载。
- Gemini SSE 结束时保留 `modelVersion`、`responseId`，主字段为空时正确回退，无索引候选限制到合并长度；非流式 Responses 用量归属标为 OpenAI。
- 在连续缓冲达到上限前折叠 SSE 用量，保留 Anthropic 权威 `message_delta` 用量，不被旧前缀覆盖，并将折叠结果传入交付分析。恢复未结束或以换行结束的无 framing 尾部，解码叠加的 SSE 内容编码。
- Anthropic 内容块按流索引关联并限制索引范围，空块仍保留原生工具调用，避免工具富化重复，并归一化空工具调用或结果 ID。
- HTTP/1 请求头与临时 1xx 响应分片时保留请求体，保留字节预算计入待处理请求体，并在不完整请求头被放弃时输出已收到的请求体。
- HTTP/2 END_STREAM 请求头或 trailer 续帧完成后才退休流，超大续帧被丢弃时重置过期 HPACK 状态。
- 应用迟到的提供方用量语义，归一化 ATIF 最终指标中不含缓存的提示词总量；优化记录保留真实缓存用量与最终提示词提示。
- 较旧读取不再覆盖新活动轮询或已完成的人工评估，安全处理非对象评估字段，解析消息缺少请求时使用缓存请求 JSON。
- 复用评审决定之后重新应用筛选条件，废弃决定前启动的旧读取，审计列表读取失败时清空旧快照，切换待审状态时重置选择模式。
- 存储配置保存成功后，用量刷新失败不再误报保存失败；保留保存期间修改的密钥输入，剪贴板回退复制仅在成功时显示成功提示。
- 支持轨迹 ID 为空或显式指定的外部子 Agent 引用，保留名称与标记相同的项目目录，历史导航时废弃旧分析运行。
- 资源时间线仅使用协议中的工具响应与调用 ID，不再把无关载荷内类似结果的 JSON 当成证据；保留旧式布尔命令与 `[` 命令。
- 全局容量检查计入所有活动绑定，激活使用预览返回的可信目标，目录树拒绝不再破坏运行时健康状态。
- enforcer 订阅清理按注册代际限定，旧退订不再关闭替换流；记录拦截证据时保留 containment 比较交换时间戳，截断的 violation 偏移对齐分页边界。
- FFI 先停止并等待工作线程退出，再关闭 eventfd；即使未启用 SQLite，也交付清理阶段的 `CleanExitPartial` LLM 调用。C FFI 函数签名与事件布局不变。
- 默认与显式 logtail 导出按内核文件身份去重，交接时输出待处理记录，重新激活后保留导出器注册状态。
- 守护进程切换目录前解析相对配置与 PID 文件路径，Token、HTTP 和 Token 消费存储统一限制超范围清理截止值。
- 缓存及 GenAI 查询统一清理 Agent 筛选空白，缓存 CLI 的空筛选行为与 API 一致。
- 批量分析临时输入或清理失败仅影响对应会话，不再中止剩余任务或丢弃已完成结果。
- 拒绝异常 campaign QPS 与重复次数，带告警跳过异常 k6 指标名，报告按实际 QPS 分组，遵守 SVG 点数上限，并用全部样本拟合 RSS 趋势。
- benchmark 丢失统计覆盖计数器重置，探针丢事件按阶段归属；正数容量计数序列消失时报告无法归因，不再视为零丢失。
- DateTimePicker 的标签与输入关联，支持无障碍时间选择。

### 性能
- 限制滚动 RSS 窗口查询开销，不改变按样本计算趋势的语义。

### 升级说明
- AW 审计导入可选且仅支持 Linux，需以 AW 状态目录的所有者身份运行，并使用可信 AW 可执行文件的绝对路径。私有 `aw-audit/audit.db` 投影的主文件上限为 64 MiB，普通保留策略不清理该投影。
- 升级或回滚时将原有 `.secret_salt` 与加密配置一起保留；本版不需要迁移配置格式，schema 仍为 6。

## 0.17.0

### 不兼容变更
- Rust 库移除 `AnalysisResult::Http(HttpRecord)`，调用方需匹配 `AnalysisResult::HttpContext` 并读取 `.http`。`HttpContext::new` 仍可用，字段保持公开；C FFI 函数签名与事件布局未变。

### 新功能
- 新增 `agentsight cache`、`GET /api/metrics/cache` 和 Dashboard 提示词缓存诊断：展示按 token 加权的命中率、字段覆盖率、低命中原因与基线对比。成本估算需显式提供全部四项价格；每个窗口最多分析最新 20,000 次调用。
- `POST /api/enforcement/file-read-bindings` 新增 `kind: directory_tree` 目录树禁读，覆盖 Apply 后新建、替换或移入目录树的普通文件。
- ATIF Step 与轮次边界支持查看工作区快照、比较文件变更，并通过认证接口显式确认后执行受保护的恢复。AgentSight 调用本机 ws-ckpt CLI；恢复默认关闭，快照能力不可用时仍可查看轨迹。

### 修复
- 扫描得到的静态 SSL 偏移经明文验证后才写入缓存，仅捕获响应的写候选会轮换。进程发现延迟时有界保留首次请求证据，避免旧信号确认复用 PID 或新候选；轮换前拒绝已变化或不存在的二进制。
- 启动时预挂载 `PATH` 中的 Claude Code 和 Codex 二进制，以捕获短生命周期进程的首次请求。保留内置偏移表要求的握手探针，卸载时清理验证状态，并允许最后一个候选在告警后由迟到请求完成验证。
- 恢复 RFC 7541 HPACK 静态表的正确顺序，补齐 `cookie`，使中途接入的 HTTP/2 抓取保留原始请求头名称，不再把 `host`、`user-agent` 等错认成其他字段。
- 成本账本的动作签名保留 Codex `exec_command`、argv 形式的 `local_shell_call`、`script` 工具及 `filePath` 编辑的命令和文件身份，避免把不同操作误报为重复动作。
- 历史 PID 复用在展示的进程树中形成父节点环时，审计进程及其子进程仍可见，原始审计证据保持不变。
- 记录分析请求时，将复制的请求历史作为输入而非新的 Agent 执行，避免 JSON 修复请求导致调用次数虚增，以及独立请求相互累积上下文。
- 安装拦截绑定时纳入已有的宿主可见子进程，保留重新挂接父进程后存活的子进程保护；覆盖不完整或无法确认时返回 `Degraded`。
- 解析子 PID 命名空间目标，接受 nsfs 挂载根，并通过目标根目录固定受保护祖先，适配 systemd PrivateTmp 等文件防护场景。
- 恢复不完整的 Responses 终止输出与连接结束时的自定义工具调用，保留跨对话的迟到工具结果、批量结果声明、Gemini 工具输入与推理 token，并处理空的 Anthropic SSE 用量。
- 在实时与连接结束路径去重重复的 Gemini 函数调用，JSON 在文档边界停止解析；请求同时含 Content-Length 时仍按 chunked 编码划分边界。
- 修复 token 消耗与相似度循环检测，不再把仅含空白的输出视为有效活动。
- 修正偏好轮次截止、完整系统提示快照、嵌套优化维度、缓存用量与工具分发耗时；人工标签决定不再视为新的轨迹证据。
- 在当前服务数据库中解析 trace ID，过大的 JSON 请求体返回 413，限定详情节省量窗口，并在缺少调用 ID 的记录之后继续正确编号轮次。
- 接受带 BOM 的 ATIF，校验内嵌 Step ID，跟随 ATIF URL 目标变化，保留并发保存期间修改的设置，并持续隐藏已解决的中断。
- 因果历史不可用时降级处理，仅确实存在下一条匹配 Step 时报告扫描截断。
- 减少 enforcer 缺失时的重复日志，校准数据库逐行读取而非全部载入内存。

### 性能
- 小型 TLS 事件使用 1 KiB 环形缓冲记录，大记录仍保持完整；限制 WAL 检查点与采集调度开销，并为延后交付和重试保留容量。

### 升级说明
- 目录树禁读需 `agent-file-guard`、BPF LSM 和 `directory_tree_read_protection: true`。已有文件映射、多个硬链接的文件或超过 100,000 项的目录树会导致 Apply 被拒绝。列目录、未绑定进程后续创建的硬链接与 io_uring/AIO 不在覆盖保证内。
- enforcer 激活数据布局及固定 profile 标记已变化；客户端与 enforcer 应一并升级，并允许重装不兼容的固定引擎。
- 工作区快照需兼容的本机 ws-ckpt CLI 与守护进程，仅在需要时显式启用恢复；即使通过回环地址，查询与恢复也要求 Dashboard 认证。

## 0.16.2

### 修复
- 抓取启动后很快完成的首次 TLS 调用（如热启动的 Claude Code）：内置 Claude Code 2.1.301、2.1.319、2.1.322 的静态 SSL 偏移，重启后复用此前扫描得到的偏移（保存在存储目录的 `ssl_offsets_learned.json`），并在每轮取完所有已完成的扫描结果。
- 内存压力下保留进行中的 SSE 响应：达到字节预算时拒绝新的 HTTP/1 连接和 HTTP/2 流，不再淘汰最早保留的连接。该修复在 0.16.1 版本提交之前已合入 `main`，但 `sight/v0.16.1` tag 及其安装包不包含它，因此自 0.16.2 起发布。
- 被 `SAFETY`、`BLOCKLIST`、`PROHIBITED_CONTENT` 或 `IMAGE_SAFETY` 拦截的 Gemini 提示词记为 `safety_filter` 中断，Gemini 工具提示词 token 计入输入，并保留 Gemini 原始工具 ID。
- 导出 Anthropic 服务端工具在同一响应中返回的工具结果，并保留 Codex rollout 末尾的工具完成时间。
- 成本分析按顺序重放变化的系统提示词，不再累加所有快照，并统计 argv 形式 Codex shell 调用中的回退。
- 会话新增轮次后使缓存的因果分析失效。

### 文档
- 更正 0.16.1 关于 ActPlane 的说明：策略仍可在容器默认 PID 命名空间中应用，仅在 BPF LSM 未启用时拒绝拦截策略。

## 0.16.1

### 安全
- 不再信任所有回环请求：Dashboard 仅对发往回环主机的同源请求免认证，`serve` 与 macOS 本地查看器的 CORS 都只允许自身 origin，访问的网页无法再通过 `127.0.0.1` 读取会话、轨迹或安全事件。

### 新功能
- 解析 PID 命名空间内目标进程在初始命名空间中的身份：enforcer map 操作、tracepoint 持有者与事件使用内核 PID，仅有 inode 的路径通过目标根目录解析。
- 轨迹采集新增 Cline 会话发现，将 Cline 用量与对应响应配对，并刷新 Cline 在任务结束后写入的用量。

### 变更
- `agentsight` 兼容 RPM 弱依赖同版本的 `agentsight-plugins`，默认 `dnf install agentsight` 会一并安装 DSH 插件资源。
- ActPlane 在 BPF LSM 未启用时拒绝拦截策略，且拒绝发生在修改 BPF 状态之前。

### 修复
- Bun 2026 年重建 BoringSSL 调整了 SSL 函数顺序，恢复对此类 Claude Code 的抓取；每个新 PID 重新挂载 SSL 探针，并重试延迟加载的 SSL 库。
- 加载探针前提升 memlock 上限，5.10 厂商内核的容器中不再所有探针都报 `EPERM`。
- 持久化文件删除审计证据，被拒绝的文件操作标记为已拦截，证据链接限定到筛选的 Agent，并对永远无法匹配的 exec 模式给出告警。
- 支持发现通过带一个 V8 参数的 Node 启动的 Qoder CLI，解码 overlay 挂载路径，读取非 UTF-8 进程名，并探测 IPv6 回环上的健康检查端口。
- 正确读取 Anthropic 流式工具结果；保留 Gemini 文本内容与项目元数据，规范并归一化 Gemini 请求内容，将 Gemini 思考 token 计入部分用量。
- 匹配 Codex 命令结果，限定推理重放抑制范围，原始回退 token 估算计入工具，缓存命中时折减提示词编辑，并限制 HPACK 解码块字节数。
- 保留无归属的采集结果、采集与本地完成时间、本地工具结果与 shell 输出、已记录的分发时间，以及准确性检查所需的完整命令证据。
- 展示并分析重放的用户观测，去除本地会话中注入的标签，保留有用的单步会话，隔离优化会话根，并上报本地标签库错误。
- 偏好轮次跨会话排序并区分重复指令，归并评估器的结果变体，按提示词校验引用，拒绝过期模型判定，并接受语义排序的对象封装。
- 加固论断抽取对嵌入 JSON、方括号列表、路径、URL、Markdown 引用和分号分隔值的处理；分诊窗口跳过已核验的行。
- 避免因果分析探针把完整响应体读入内存，清理因果归因错误信息，保留并发分析产物，固定节省策略分解顺序，并拒绝负数批量上限。
- 会话完成时清除过期中断，用户空闲时间不计入工具执行，崩溃备份按对话去重。
- WAL 转换遇忙时重试，清理旧版评估表，保留配置文件符号链接与权限，原子替换优化配置，读取带 BOM 的优化配置，被拒绝的配置不再生效，`serve` 遇到损坏的 JSON 时降级运行而非退出。
- 配置加载完成前禁止保存 Dashboard 设置，查询存储前先校验轨迹标签，仅在 Linux 上构建 Linux 专属目标。

### 性能
- 静态 SSL 特征扫描改由一个限速的后台任务执行，不再占用抓取事件消费者。
- 论断抽取的快速路径增加缓存、索引并避免复制文本。

### 文档
- 补充容器目标身份、EPERM 拒绝不变量以及中文 build-all 说明。

### 升级说明
- 默认配置新增 `QoderCLI` 规则 `["*node*", "*", "*qodercli*"]`，覆盖带一个 V8 参数的 Node 启动方式。升级时已有的 `cmdline` 配置节保持不变，需手动补充该规则才能发现此类启动。
- 启用弱依赖时（dnf 默认），安装或升级 `agentsight` 会一并安装依赖 `nodejs >= 22` 的 `agentsight-plugins`；不需要 DSH 集成时可用 `--setopt=install_weak_deps=False` 排除。

## 0.16.0

### 不兼容变更
- 解析到同一 tokenizer 的模型别名共享一个缓存槽位，自动别名不再作为独立的底层注册项出现。

### 新功能
- 新增密钥文件读取保护：仅拦截模式的模板可阻止选定 Agent 进程树读取显式配置的密钥文件，通过独立 HTTP 路由提供。
- 观测 Qoder CLI 网关调用，记录提示词、工具、会话 ID 和 token 用量；schema 6 的默认配置为新安装提供 Qoder 发现与网关规则（升级需手动补充，见升级说明）。
- 轨迹采集新增 Cline 会话解析器。
- token 节省会话支持按展示指标排序，CSV 导出与页面顺序一致。

### 修复
- 保留 Codex 请求、回答和流式输出中的 shell 调用，保留 Codex 结果归属，并纳入仅末尾出现的 Codex 用量。
- 修复 Gemini 会话列表打开、工具响应隔离、推理 token 计数、生成配置读取、剩余停止原因分类，以及回退快照清理。
- 正确读取空的 Anthropic 用量、SysOM 响应封装与 tool_use 快照、DeepSeek 资源停止原因，跳过 Responses 子端点用量并标注 Responses 与原生操作。
- 空的工具输出和结果统一为空值，解析以字符串编码的块数组，保留字符串形式的助手回复、原生停止字符串和未知风险原因文本。
- 保留未匹配的批量结果、批量工具完成时间、批量导出中的已记录标识以及本地会话用量。
- 隔离并发存储写入，原子写入 Agent 配置。
- LLM HTTP 请求按单次尝试限制超时，LLM 偏好查询增加开关，防止优化接口被重定向，非对象轨迹原样返回。
- 合并重叠的推理窗口，统计结构化排查消息，要求完整的 RSS 证据，修正带符号的 RSS 趋势结论，拒绝非有限的采集耗时，并防止 token 上限比例除零。
- 上报进程终止状态，重放中断的恢复阶段，规范导出结果 ID，统一工具失败优先级。
- 提供方已声明成功的工具结果按成功保留，不再根据结果文本重新判定。
- post-edit 格式化 hook 在载荷的 `edits` 不是列表时保留已解析的文件路径，不再静默跳过格式化。
- 降低 x86_64 与 aarch64 enforcer 对象中 `recvfrom` SCM_RIGHTS 路径的 eBPF 栈占用，使其低于校验器 512 字节上限。
- 策略编译器中的端点“全不匹配”哨兵值不再可能被命中。
- 身份切换时重置因果分析面板。
- 加固 benchmark 评测：容忍部分产物缺失、仅统计可用检查、跳过无法分组的恢复记录、空评估块视为门禁失败、停止 tracer 与 server 进程组，`test.sh` 失败时返回非零退出码。

### 文档
- 在 dashboard 指南中说明 LLM 查询的鉴权方式。

### 升级说明
- 配置 schema 从 5 升到 6。升级只按顶层节合并：已存在的节（如 `cmdline`、`https`）原样保留，不会补入新的默认条目。因此从 0.15.3 沿用的配置不含 Qoder CLI 规则；如需观测 Qoder CLI，请参照随附默认配置 `src/agentsight/agentsight.json`，在 `cmdline.allow` 中添加 `agent_name` 为 `QoderCLI`、规则分别为 `["qodercli*"]`、`["*/qodercli*"]`、`["*node*", "*qodercli*"]`、`["*node*", "*", "*qodercli*"]` 的四个条目，并在 `https` 规则中加入 `*.qoder.sh`。
- 升级前的文件会保存在当前配置旁，命名为 `<文件名>.bak.<时间戳>`，例如 RPM 安装为 `/etc/agentsight/config.json.bak.<时间戳>`。
- enforcer 的 map 布局有变，升级时会重新安装过期的已 pin 引擎，而不是复用不兼容的 pin。

## 0.15.3

### 修复
- 成本分析保留最终 token 用量，最终回答限定到最新轮次。
- 保留 ATIF 开发者指令和已记录的工具完成时间。
- 解码多层 HTTP 内容编码，缺失的吞吐量观测保持未知。
- 保留 Hermes 兜底调用标识，清除空的 Hermes 历史记录。
- 写入权限预检覆盖旧版防护，修复文件防护的内容丢失问题。
- 接受 benchmark 结果前校验资源采集质量。

### 变更
- ANOLISA 发现契约的文件归属仍由发行包管理。

## 0.15.2

### 新功能
- 结构化文件保护策略正式生效：对策略路径分类、转换为 map 条目并加载执行，覆盖内核级删除、重命名/交换以及普通文件写入的拦截。
- 对外上报结构化文件保护能力。

### 变更
- 可通过 core 和 plugins RPM 分别选择安装运行时和 DSH 集成：`agentsight-core` 包含程序、配置和服务，`agentsight-plugins` 包含 DSH 集成，`agentsight` 保留为兼容包、精确依赖同版本的 core。
- 程序安装到系统二进制目录；`make install` 改为直接安装预编译文件，且不启动服务。（破坏性变更）

### 测试
- 端到端覆盖结构化策略，并校验命中的文件防护审计规则。

## 0.15.1

### 不兼容变更
- 统一文件安装方式：`make install` 改为安装预构建文件且不再激活；新增 `make install-core` 与 `make install-plugins`，分别安装程序、配置与服务，以及原生宿主集成资源；本地安装默认 `PREFIX=/usr/local` 且 `AWPRJ` 为空，`DESTDIR` 仅作为打包根前缀。`make build` 仍通过根 Makefile 编译组件。

### 新功能
- 结构化文件保护开始生效：已激活的策略会拒绝 `unlink`、`rmdir`、跨边界的改名与交换，以及对受保护普通文件的 `write`/`pwrite`，拒绝事件会标明具体操作。截断、`O_TRUNC`、共享可写 mmap 与动态挂载仍不在范围内，也不保证文件内容不可改。
- ActPlane 在 enforce 模式下接受结构化策略，健康响应上报四项受支持的结构化能力；集成文档改为说明普通写入与 Apply 的稳定性边界，不再是一概拒绝。
- 支撑上述能力的结构化文件保护策略契约：保护项归一化、静态与动态重解析的保护拓扑、路径解析无竞态、兼容旧的 `path_rename` hook、策略激活与卸载由自身管理、策略 map 事务化暂存、策略代次写入 pinned map，并定义结构化的策略 map ABI。
- 新增资源上限检查。

### 变更
- 可通过 core 和 plugins RPM 分别选择安装运行时和 DSH 集成。
- RPM 按文件归属拆分为 `agentsight-core` 与 `agentsight-plugins`，core 拥有服务资源并可独立安装。

### 性能
- 缓存 GenAI 标识哈希，SSL 可执行文件扫描改为向量化，采集数据库查询改为流式。

### 修复
- 说明文件防护的激活条件、上报文件防护能力，并校验文件保护边界。
- 按架构分发 BPF 产物，enforcer 的 payload 随构建目标选取而非宿主架构。
- SSL uprobe 提前挂载以捕获首个 TLS 连接；补充已验证的 Codex TLS 偏移；限制未知进程的注册量。
- 保留 Qoder 的部分批量用量、仅含用量的批量记录、裸 JSON 形式的 SSE 用量，以及最后一份可用的批量用量。
- 正确处理 Gemini 成功的工具调用、保留 Gemini 函数响应、支持回放 Gemini 会话预览。
- 保留本地会话标识、将本地回复关联到对应调用、区分被回显的重复工具调用 ID、完整比较重复轮次。
- schema 迁移时保留用户配置；会话控件支持无障碍访问。
- 激活失败时上报清理错误，且不丢失原始的编译或内核失败分类。
- 保留部分完成的 campaign 报告与 worker 结果，资源构建发布加锁，拒绝不可能的 benchmark 指标，保留缺失的丢弃计数，按阶段限定恢复证据，校验已执行的回归命令。

### 升级说明
- enforcer 控制协议从 v4 升到 v5，不向后兼容：0.15.0 的客户端连 0.15.1 的 enforcer 时，所有请求（含健康检查）都会被判为 `UnsupportedVersion` 而拒绝。客户端与 enforcer 必须一同升级。
- full 与 agent-file-guard 升级会替换过期的 v4 hook 布局，而不是在普通写入策略未生效的情况下静默接受。
- 上线前核对上述安装目标：`make install` 不再激活所安装的内容，依赖原单目标行为的部署需显式调用 `make install-core` 与 `make install-plugins`。

## 0.15.0

### 新功能
- 轨迹采集器和本地查看器可发现 `~/.gemini/tmp/<project>/chats/` 下的 Gemini CLI JSONL 会话，识别项目名及子 agent 轨迹；查看器也可打开旧版整文件会话。子 agent 的组合 ID 暂不关联父会话记录。
- 独立 `analyze` CLI 和批量分析脚本新增 `--stats-only`，可在无 API 凭证、无 LLM 请求的情况下计算本地 `perf`/`cost` 统计；不支持 `accuracy --stats-only`，不加此参数时保持原有模型分析模式。
- Rust 库新增无需挂载探针的 `PipelineCore` API，支持事件解析、关联与分析；并公开导出 `agentsight::analyzer::HttpContext`，库调用方可直接使用 `AnalysisResult::HttpContext` 携带的 HTTP 数据类型。现有命令语法和采集行为保持不变。

### 修复
- 有时间戳时，Tokenless 节省量按请求时间窗口限定，缩小 Dashboard 范围后排除历史优化记录。本地旧版 `stats.db` 的表缺少 `timestamp` 时仍保留全部匹配记录，节省量可能继续包含窗口外的优化。
- mode 缺失、为 null 或大写的 Tokenless 记录也计入已应用的节省量，仅排除 dry-run 记录。
- 连接中断后重建流式响应时，保留 Anthropic 服务端工具与 MCP 工具调用及其参数。
- 工具结果以 JVM 或 SQL 异常开头时，会话评分与中断检测均将其识别为工具失败，与 grounding 分类器保持一致。
- Token 拆分可保留非流式 Anthropic、Responses、Gemini 及旧 completions 的回答和工具调用，避免输出被计为零。
- 从已解析消息生成 Gemini 调用时，即使没有原始 HTTP body，也保留提示、回答、工具和停止原因。
- DeepSeek Harness 的 `agentsight_status` 工具通过文本内容块渲染结果，使宿主和模型能获取已校验的状态。
- 在 Python 可执行文件和共享 libpython 中识别 SSL 符号，接入已有 TLS 采集路径；保留镜像读取重试和启动错误原因。
- 故障请求未完整送达时判定 benchmark campaign 失败，避免错误报告为通过。(#8890)
- 恢复中断的 benchmark campaign 时校验检查点、归档无效结果并重新执行，检查点改为原子替换。(#8857)
- 在网络或文件操作前拒绝无效 benchmark 时间参数，防止 PID 复用污染进程存活与资源证据。(#8889, #8856)
- 正确读取含 URI 标点的实际采集数据库路径，损坏 JSONL 行不影响其他有效记录，并报告丢弃记录的告警。
- 缺失或无效资源观测会中断恢复窗口，异常最终丢事件计数不再证明改善，并报告无法证实的恢复条件。
- 正确读取新版 h2load 的请求延迟汇总，保留平均值、中位数、p95 和 p99，不从相邻行拼接字段。
- 修复 macOS 发布构建，使 0.15.0 发布产物包含 macOS 安装包。
- benchmark campaign 产物改为原子发布，运行被中断时不会留下写入不完整的清单。

### 性能
- benchmark 延迟分位数复用一次排序的快照，并释放未使用的回退样本，降低长期运行的计算与内存开销。(#8888)

### 文档
- 用户手册目录结构扁平化。
- ANOLISA 集成容器镜像源文件从 `docker/` 迁移到 `distribution/docker/`，AgentSight 部署文档中的入口脚本路径同步更新；CLI 语法、镜像 tag 和容器行为保持不变。

## 0.14.3

本节统一汇总 0.14.2 与 0.14.3 的发布改动。0.14.2 中补记的已发布修复在下方单独标明。

### 新功能
- 新增只读采集 Hermes `state.db` 轨迹和发现 Claude SDK 会话的能力，工具结果按调用 ID 匹配。(#8713)
- 新增 Gemini CLI 会话文件到 ATIF 的转换，支持旧版 JSON 文件及会话修正记录的回放；本版尚不支持自动发现 `~/.gemini` 下的会话文件。(#8801)
- 为适用的中断查询增加类型、状态和 agent 过滤，汇总总量可限定到单个 agent，中断解决操作支持 JSON 输出。
- 新增无需分析的批量 ATIF 导出，并支持配置批量分析并发数。
- 新增 `token --db`、`summary --tokenless-db` 和按 agent 输出 JSON 指标的能力，便于离线查询与脚本调用。
- 新增远端 Tokenless 统计，查询前刷新节省量，仅统计实际应用转换所节省的 Token。
- 新增按天统计技能热度以及 benchmark 中的 RSS/CPU 指标。

### 性能
- 降低采集和数据库处理开销，批量 JSONL 转换改为流式处理，复用 benchmark 指标快照。
- 通过 `runtime_limits.cpu_budget_percent` 增加协作式 CPU 节流，默认目标为单个逻辑 CPU 的 25%，`0` 表示关闭；默认连接容量从 32 提升到 128。

### 修复
- 将网关前缀、厂商名称和带日期的模型别名映射到可用 tokenizer，覆盖 Gemini 2.5/latest/preview、GLM 4.5、Qwen 3.6、Kimi K2、GPT-5 及 OpenAI 音频/实时系列。
- 正确保留 Anthropic、Gemini、Responses、OpenAI 兼容、GLM、Codex 和 DashScope 的回答、推理、拒答、服务端工具块与停止原因，覆盖未完成、过滤和非流式响应。
- 流式、缓存和回放用量避免重复计数，保留完整 Token 观测；模板渲染失败时回退到原始 Token 计数。
- 并行工具调用与结果按 choice 和调用 ID 正确关联，保留部分工具输入，准确记录工具执行结果与首次输出时间。
- 保留待处理 SysOM 记录的元数据和会话归属；批量转换保留主会话、仅含推理的步骤及并行工具结果，单个分析失败不影响其他会话。
- 避免缓慢 TLS 握手阻塞新连接，隔离已取消的 HTTP/2 流，临时 HTTP 响应之后保留最终响应头，并报告 HTTP/2 首 Token 延迟。
- 将自定义 `serve --db` 文件纳入存储预算，支持带 BOM 的存储、优化和 Tokenless 配置。
- 修改存储设置及调用产生 LLM 费用的接口须提供凭证；使用 Agent Security V2 socket，正确匹配 IPv4 映射地址规则，并限制 Agent Security 响应行长度。
- 没有 GenAI 记录时也可查看已采集轨迹；刷新审计过滤与轨迹节省量，安全截断 UTF-8 预览，内容变化时清除过期模型标签。
- 改进会话搜索、偏好计数和因果证据匹配；区分已处理与未解决的工具失败，恢复结论须有连续证据支撑。
- 记录空闲 agent 的 OOM 中断并避免重复报告，保留截断轮次状态，显式处理异常计数器、缺失 CPU 测量及读取失败。
- 复用全局 Prometheus recorder 并在 worker 启动前初始化指标；静态 SSL 探测跳过 Python 可执行文件。

### 0.14.2 中补记的已发布修复
- agent 退出时保留无响应体的调用；仅含回顾的会话可正常查看，分析器记录分类与会话聚合正确。这些修复已包含在 0.14.1 中，此处用于统一发布汇总，不属于 0.14.3 的新增行为。(#7271)

### 升级说明
- 上线前核对 CPU 节流与连接容量；已有配置中显式设置的连接容量保持不变，CPU 节流是协作式目标而非硬配额。
- 修改存储设置或调用产生 LLM 费用的接口的脚本需要提供凭证。轨迹采集仍须显式启用；采集 Hermes 需要能访问其数据库和 WAL 文件。

## 0.14.2

### 修复
- 补记 agent 退出时保留无响应体调用、仅含回顾的会话可查看、分析器记录分类与会话聚合等已发布修复；代码已包含在 0.14.1 中。(#7271)

## 0.14.1

### 新功能
- 查询类命令支持 `--db` 参数。(#7478)
- 对未知可执行文件做内容探测以识别静态 BoringSSL，并缓存未命中结果。
- 支持显式指定预编译目标，CI 构建 agentsight 预编译产物。

### 修复
- 将 OpenAI、Claude、Qwen3、InternLM、Baichuan、phi-3-small、yi-9b-chat 等模型名映射到真实可加载的 tokenizer。
- 解析 Gemini 流式响应、采用 Anthropic 最终用量、合并整条消息形式的 chat SSE 快照，并支持以 CR 结尾的 SSE 行。(#7329, #7193, #7398)
- 聚合先于请求结束的 HTTP/2 响应，仅在行边界截断 chunked 结束符，并使此前未生效的 HTTP 配置项生效。(#6562)
- 无索引与无名称的工具调用分开记录，按工具调用匹配迟到的结果，保留混合工具结果。(#7385)
- 按地址豁免可信 sink，exec 通配 basename 可匹配任意命令，所有旧版规则动作均映射到对应的管控模式。
- 保留 JSON 数字键、payload 中的 null 成员、证据中的数值及完整成本签名；报告保留全部 skill，CSV 导出容忍空 agent 名称。(#7451, #7032, #7403, #7413)
- 将 CJK 标点与管道符视为字面分隔符，系统时钟早于 epoch 时健康检查仍可正常上报。(#7488, #7479, #7239)
- 在过滤器、token 拆分与模型序列中合并仅大小写不同的 agent 与模型。(#7456, #7184)
- SQLite 维护任务相互隔离，opt-store 迁移串行化，清理在容量上限内停滞时给出告警。
- 限制 payload 内存生命周期与防护扫描目录范围。(#6781)
- 加强审计时间窗、ATIF token 总量与会话 ID、containment 快照及 grounding 证据匹配的校验。(#7326, #7467)
- 修复 Dashboard 翻页、排名刷新、仅缓存步骤指标、空闲间隔与时间戳精度问题。(#7183, #7093, #7091, #7089, #7095)
- 允许仅含回顾的会话生成记录，保留已采集的子会话，拆分 analyzer 调用类型。
- 仅服务端使用的模块改由 server feature 控制编译。

## 0.14.0

### 新功能
- 统一 SQLite 存储总容量上限（默认 2200 MB），优先裁剪最大的数据库；维护任务会重读该上限，无需重启。

### 修复
- 修正 Anthropic、Gemini、Codex 与 Responses provider 的流式内容、推理、工具调用、响应 ID、结束原因和 token 用量解析及统计。
- 提升 Agent 发现、轨迹过滤、复用标签、语义搜索、Dashboard 指标、节省率和中断聚合的准确性与稳定性。
- 加强 enforcement、凭证发现、IMDSv2、BPF 轮询、进程重启、OOM 检测与审计/事件校验。
- 使 SQLite 维护、存储预算、UTF-8、SSE/HPACK 解析及时间处理能够应对异常和边界输入。
- 支持旧内核 enforcement、inode guard 包装标签、旧 function_call 工具请求及更多进程/文件引用格式。

### 测试
- 扩展 provider、SLS、轨迹、Dashboard 过滤、存储预算和 enforcement 的回归覆盖。

## 0.13.1

### 新功能
- 新增 JSON 输出与优雅的 CLI 错误提示。

### 修复
- 命名空间 PID 解析为宿主 PID，并做 init namespace 自检。(#3041)
- 主日志器遵循 RUST_LOG 正则。(#3186)
- 为 5.10/6.6 内核的 file-delete-guard 增加 inode guard 支持。
- traces 列表中移除 trace_id 别名。(#3261)
- 修复 enforcer ringbuf 消费者在 mmap 推进后的陈旧文件描述符。
- 加强凭证发现逻辑。
- 将 drain 触发条件固定为 membarrier。
- 新增 token-plan provider 预设。
- 从请求工具定义中补全空的 tool_call 名称。
- 记录语义搜索降级原因。(#3443)
- 加强 SQLite 生命周期管理。
- 将 qwen3.8-max 映射到对应 tokenizer。(#3409)
- `agentsight-enforcer` 升级后自动恢复旧版遗留的 enforcement 布局，文件删除防护与健康检查不再需要人工清理才能恢复。(#3445)
- 删除并重建 binding 时保留应用的进程树覆盖。(#3370)
- 拒绝不受支持的 audit case 事件过滤条件，避免静默忽略。

## 0.13.0

### 新功能
- 新增 `GET /api/preferences` 与 `GET /api/preferences/export`，从近期会话中识别用户的工作习惯（语言偏好、先出方案再动手、要求补测试、纠正模式、常用工具倾向），并通过 `/api/preferences/turns` 返回本次分析所依据的用户输入。分析在请求时实时计算，Linux 读取 `genai_events`，其他平台读取已采集的轨迹，因此不产生需要迁移或会过期的派生数据。
- 新增 `GET /api/trajectories/steps`，按派生类别（`user_input`、`system`、`agent_message`、`thinking`、`tool_call`、`tool_result`）检索 ATIF 步骤，并随每个命中返回其上下文步骤。类别是多标签的：同一个 agent 步骤可能同时包含消息、推理、工具调用与观测结果。
- 新增可复用轨迹标注体系：为轨迹打上可复用分诊标签、支持人工裁定标签、新增复用标签评审页，并将搜索限定为提供已标注的轨迹历史。
- 为 5.10/6.6 内核的 file-delete-guard 新增 inode guard，含域隔离、违规事件与启动清理。

### 修复
- macOS `trace` 路径初始化日志，使轨迹采集失败能够暴露而非被静默丢弃。
- 新增 token-plan provider 预设。
- 修复 enforcer ringbuf 消费者在 mmap 推进后的 fd 失效问题。
- traces 列表中移除 trace_id 别名。(#3261)
- 主日志器遵循 RUST_LOG 正则。(#3186)
- 命名空间 PID 解析为宿主 PID，并做 init-ns 自检。(#3041)
- 先创建 conversation_id 列再建其索引。(#3378)

## 0.12.1

### 破坏性变更
- 内核事件时间戳对齐：BPF 单调时钟改与实时时钟校准，不再基于容器启动时长。当时处于排队中的事件其历史墙钟时间无法重建；已持久化的记录不受影响。

### 新功能
- 支持采集 cosh-ng 的 rustls 明文，并按名称挂载 cosh 明文探针。(#3191)

### 修复
- token 总量统计不再重复计入缓存 token。(#3081)
- 静态 SSL 特征扫描改为流式处理。(#3087)
- SSL uprobe 重挂载 TTL 缩短至 30 秒。
- 拼接被分片的 HTTP 响应。
- 收到 SSE 结束标记时完结 h2 流，并正确统计通过请求头而非消息体开关声明的流式调用。(#3147)
- 合并长时间空闲后恢复的调用所产生的重复记录。
- 启动时数据库清理遇锁重试，并识别启动恢复中的结构化 oom-kill 信息。(#3135)
- 识别带 --max-old-space-size V8 参数启动的 OpenClaw 网关。
- 补充 agentsight-enforcer 日志。

## 0.12.0

### 新功能
- 新增 `--no-ebpf` 仅轨迹采集模式，支持 eBPF 不可用的环境。
- 支持 DashScope/Bailian 原生协议。(#2954)
- 新增 Kubernetes DaemonSet 打包。(#2976)
- 监控 Agent 资源使用情况。(#3005)
- 因果归因基于确定性、可复核的证据进行判断。(#3011)
- 新增仅依赖 LSM 的 Agent 文件删除防护 profile，并上报其能力。(#2979)
- 新增 vendored ABI guard、一键审计防护和 Dashboard 联动。(#2775)

### 修复
- 数据库清理跳过 VACUUM，避免触发 cgroup OOM。(#2916)
- 合并跨事件的 Anthropic SSE Token 用量。(#2920)
- 数据目录位于 overlay 存储时输出告警。(#2977)
- 通过可配置 procfs 根目录解析 PID。
- 按 session 统计 conversation 数量。(#3014)
- 为因果归因保留 tool 结果。
- 同步 ActPlane policy delta，并防止 enforcement fail-open。(#2979, #3016)
- 拒绝超长 enforcement 文件路径，避免静默截断。
- 从 systemd cgroup driver 布局提取容器 ID。(#2997)
- 识别现代 OOM-kill dmesg 格式。(#3001)
- 在初始化 BPF `cap_task` 状态前解析 PID namespace。(#3022)
- 将 Dockerfile RPM 包选择固定为 `TARGETARCH`。(#3025)

### 文档
- 补充 `--no-ebpf` trace 模式文档。

## 0.11.2

### 新功能
- 展示 Agent 历史活动记录。(#2817)

### 修复
- SSL uprobe 被内核静默注销后按 TTL 自动重挂载，抓包可自愈，无需重启。(#2792)
- agentsight 被 OOM 杀死后自动重启。(#2925)
- 探针事件通道按字节数限制容量，避免事件洪峰时内存激增。(#2925)
- CLI 与 dashboard 与文档对齐，并去除指南侧边栏重复项。(#2899)
- 数据库超限时按行比例裁剪。(#2872)
- 中断事件数据库裁剪至容量上限。(#2823)
- 保持 binding 接口状态一致。(#2794)

### 文档
- AgentSight 用户指南扩展为任务导向页面。(#2825)

## 0.11.1

### 修复
- 中断事件按 session/conversation 拆分时保留无 session 的记录，保证分组计数与总数一致。(#2796)
- 新增 Bun SSL_do_handshake prologue 模式，支持捕获 Claude Code（Bun 构建，>= 2.1.113）的 LLM 流量。(#2782)

## 0.11.0

### 变更
- 为 RPM 打包发布提升版本号，相对 0.10.3 无功能变更。

## 0.10.3

### 新功能
- 会话列表新增语义搜索。(#2733)
- 新增 DeepSeek Harness 的 dsh 插件。
- Agent 发现按类型分组。
- agent-health 新增 filtered_count。
- 新增 /api/docs 路由清单。
- Agent 健康卡片展示 LLM latency 指标。(#2586)

### 修复
- 移除 savings 上硬编码的负号。(#2754)
- 将 analyzer 调用归类为 internal。(#2755)
- savings 比率以分数形式返回。(#2732)
- 循环检测中匹配 tool 参数。(#2719)
- 探测伴随组件以提供 dashboard 能力。(#2696)
- graceful reap 仅作用于 worker agent。
- dashboard 中将 no_port gateway 计为健康。(#2694)
- 全新安装时打印 deadloop 提示。
- SIGHUP 时重新加载配置。
- 审计事件补齐 provider 与 session_id。
- 将 decompress fallback 降级为 debug 日志。
- Agent 发现中排除 sftp-server。
- 修正 copilot cmdline 规则拼写错误。

## 0.10.2

### 新功能
- 对 sqlite 存储实施大小上限。(#2644)
- Dashboard UI 支持中英双语。(#2612)
- 新增 raw 打包，用于不可变发布产物。(#2550)
- 新增 LLM latency 指标 API。(#2578)

### 修复
- latency agent 匹配不区分大小写。(#2590)
- 处理 latency 指标 CI 后续问题。(#2583)

## 0.10.1

### 新功能
- 初始化 dashboard i18n，按浏览器首选语言匹配。
- 在 agent 发现规则中新增 agentscope 框架。
- 精简组件接入文档并澄清服务启动方式。

### 修复
- 将 pause_turn 视为正常 SSE 结束。(#2320)
- 在 SSE continuation delta 之间保持 tool_call 名称。
- 在 observer namespace 中报告 pid。(#2360)
- 校验 enforcer RPM payload、保留 RPM staging 目标，并抑制重复的 enforcer 错误。
- 将 extractor 错误包装为 JSON envelope，并按变体分类 store 错误。(#2417, #2418)
- 去重 unavailable 状态并优化 dashboard metadata 同步。

## 0.10.0

### 新功能
- 新增 case containment 生命周期，包含策略交接、无空窗替换、专用 API 与 Dashboard 视图。
- 新增 system audit 协议、事件存储、Dashboard，并将 audit service 提取为独立 crate。
- 新增 ActPlane 风险执法，包含 enforcer 服务、硬化文件控制、安全生命周期与风险执法 Dashboard。
- 将 Codex rollout JSONL 转换为 ATIF，并覆盖 Codex routing 与 tool calls 测试。
- 在 raw HTTPS 事件上报告 process metadata，并在通用 envelope 中携带。

### 修复
- tool-call stop 时保持 turn 打开，并将 user_message_count 加入 turn.id bucket key。
- 流式解码分片 zstd SSE 响应。
- 提升 QwenCode trace 数据准确性，并在 agentsight config 中新增 QwenCode allow rules。
- cosh 重启后保持 session。
- 映射 cosh session 临时文件写入。(#2080)

## 0.9.1

### 新功能
- 重做 optimization Dashboard 视图，新增基于 detour 的成本浪费分析。
- 将 agent health 与 interruptions 移至专用 Dashboard 页面。

### 修复
- 为 OpenAI（`prompt_tokens_details.cached_tokens`）和 DashScope（顶层 `cached_tokens`）响应提取 cache token，并从 cosh-ng adapter prompt 模板提取真实 user query。
- 捕获通过绝对路径或 node wrapper 启动的 Claude Code。
- 正常退出时跳过 `agent_crash` 检测，并在 agent 退出时 flush 延迟的 GenAI 事件。
- 对非 LLM 路径跳过消息解析。
- 加密 optimization config API key。
- 展示已知 agent 规则。

### CI
- 将 eBPF 构建固定到 clang 15，并使用专用 runner pool。

## 0.9.0

### 新功能
- 新增 optimization 分析工作区、API、持久化分析历史，以及 accuracy/performance/cost 审查 Dashboard 页面。
- 新增 Qoder 轨迹采集、ATIF v1.7 导出、批量分析工具，以及带拓扑视图的 subagent 轨迹导航。
- 新增 CoshNG 命令行发现规则，并通过命令行上下文归一化 LLM 事件归属。
- 新增六种中断类型，以及对不可解析 LLM HTTPS 流量的回退捕获。

### 修复
- 修复 Anthropic SSE 解析、system prompt 注入与 cache token 核算。
- 修复 ATIF 批量输出以使用共享 ATIF v1.7 schema，并移除过期 v1.6 路径。
- 修复 optimization 与轨迹采集的边界情况，包括过期 conversation anchor 和 syscall tracepoint probe attach。
- 修复 Dashboard 空状态、错误提示措辞、auth loopback 处理与 session 导航行为。
- 将 raw HTTPS FFI 输出改为 opt-in，并对 OpenAI 和 Anthropic 流跳过重复 SSE 消息解析。

### 变更
- 将 optimization 维度分析归组到 per-target run root 下，并将并行 LLM 调用表示为 ATIF subagent 轨迹。
- 精简并门控默认 SLS 输出，除非显式启用否则不上传 trace 内容。

## 0.8.1

### 修复
- 将 `lock().unwrap()` 替换为 poison-safe `unwrap_or_else` 以恢复 mutex。
- 将 SSL 库归属从 aws-lc/BoringSSL 更正为 OpenSSL 3.x。
- 将 Claude 进程名加入 BoringSSL 分类。
- schema 迁移时保留用户配置而非覆盖。
- 不再自动覆盖无效 JSON 配置；在 ns pid helper 中记录进程 pid 而非线程 tid。
- 将高频事件日志从 debug 降为 trace 以减少噪声。

### 测试
- 扩展 handlers、interruption store 和 token store 的单元测试。
- 为 mutex `unwrap_or_else` 变更新增 poison-recovery 测试。

## 0.8.0

### 新功能
- 新增基于 Dashboard token 的认证，auth 配置仅限文件。
- Dashboard 中新增 LAN/公网 IP 地址展示与中文输出。
- Dashboard 新增 ECS 安全组指南与 metadata 集成。
- 新增 conversation grader API 与 Dashboard 控制。
- 新增 `COSH_SESSION_ID` 导出，用于 per-run session 关联。
- 通过 `schema_version` 自动升级过期配置。

### 修复
- 修复 Codex SSL 捕获与 SSE token 提取。
- 修复误报中断信号。
- 持久化 idle 流与 tool 结果以避免快照丢失。
- 显式检测 SSE 流错误。
- 将 `/health`、`/metrics` 和 server auth 限制为 localhost/仅文件配置。
- 从默认构建依赖中移除 `hf-hub` git fork。
- 修复 IMDSv2 token 获取、probe deadline 和 ECS metadata 去重。
- 修复 RPM 构建以将 `agentsight.json` 复制到 source tarball。
- 处理 clippy `single_match`、嵌套 if-let 和架构边界问题。

### 测试
- 新增 Dashboard mock HTTP 和单元测试以满足覆盖率门控。
- 新增 `build_output` 和 `public_address` 测试。
- 将 probe 测试标记为 `#[ignore]` 以适配 CI ECS runner。

## 0.7.1

### 修复
- 改进严重级别标签与 agent 侧边栏 UX。
- 在 summary 命令中展示所有 verdict。
- 同步 component.toml 版本与 package 版本。

## 0.7.0

### 新功能
- 新增 Codex CLI 适配，采用三级 SSL probe attach（符号表 → 字节模式 → offset 表）与跨 chunk SSE 续接 buffer。
- 新增安全可观测性 Dashboard 与 server proxy，用于 agent 威胁可见性。
- 新增内存优化，包含有界事件 buffer、feature flag（`features.*`）和可配置运行时限制（`runtime_limits.*`）。
- 在 `AgentsightLLMData` 中新增 `container_id`，用于容器级归属。
- 从进程环境变量和请求 metadata 派生 `session_id`，而非消息内容。
- 在 GenAI 语义事件中新增 `call_kind` 分类（chat / completion / embedding / tool_use）。
- 为 `agentsight audit` CLI 新增 `--exclude` 过滤以降噪，并在 audit 输出中展示非流式 LLM 调用。
- 新增统一 `agentsight summary` 命令用于一次性状态概览。
- 增强 token 节省页面，包含基线对比、策略分解、行级 diff 高亮与优化建议。
- 通过 SLS Logtail exporter 上传 skill metrics。
- 改进 agent health UX：角色徽章（P1/P2）、TTL 清理、进程族分组与 Session ID 帮助提示。
- 从 health API 过滤客户端进程以减少 Dashboard 噪声。
- 新增 anolisa component contract 用于 RPM 生命周期集成。

### 修复
- 修复 kernel 5.15 上 sslsniff BPF verifier 拒绝，并新增 BPF 加载测试。
- 修复 traced_processes BPF map 泄漏导致的长时间运行后 uprobe attach 失败。
- 在 detach 时将 inode 保留在 `traced_files` 中以防止重复 uprobe `Link`。
- 解码压缩（zstd/brotli）SSE 流，使 Claude Code 等 agent 被完整捕获。
- 加固压缩 SSE 解码以处理部分 chunk 边界。
- 从非流式和 HTTP/2 响应中提取 token 用量。
- 修复 udpdns 和 tcpsniff probe 中的 namespace PID 使用。
- 在容器化环境中为 uprobe attach 剥离 `/proc/{pid}/root` 前缀。
- 实现分级 SSL 和 tcpsniff ring buffer 预留以减少事件丢失。
- 在 filewrite/udpdns BPF probe 中先 clamp 再 mask；将 stdout payload 上限设为 `MAX-1`。
- 将 cgroup 门控改为 OR 语义，并新增 `trace_cgroup` FFI 接口。
- 收紧 SSE 截断检测，并为延迟 GenAI 调用写入 pending 行。
- 在 SLS exporter 模式选择中尊重动态 sysom 路径；用 `logtail_path` 过滤器替换已移除的 `sysom_logtail_path`。
- 在启动时校验 ring buffer size 为 2 的幂。
- 将 feature flag 和运行时限制接入实际运行时代码路径。

### 重构
- 将 `genai/builder.rs` 拆分为 4 个聚焦模块，`genai.rs` 拆分为 5 个子模块。
- 将共享 BPF map 打包进 `SharedMaps` 以减少重复。
- 提取后台线程模块并支持 stop-signal。
- 用 `if-let` / `?` 模式替换剩余 `unwrap()` 调用。

### CI 与质量
- 新增 fmt、clippy、单元测试覆盖率和架构边界检查 CI 门控。
- 新增 `clippy.toml` + `cargo-deny` 用于 lint 和供应链审计。
- 新增架构边界检查脚本（`check-arch-boundary.py`）。
- 为 FFI、unified orchestrator 和 storage 模块新增 scoped AGENTS.md。
- 定义 Footprint Ladder 用于代码表面增长控制。
- 新增 `agentsight-code-review` 和 `pr-body` develop-skills。

## 0.6.1

- 在 trace 模式中新增实时 agent_crash 检测。
- 新增 OOM 崩溃检测。
- 新增 cgroup 级事件过滤，兼容 v1/v2。
- 通过 per-user home 扫描支持 QwenCode skill 发现。
- 通过动态路径支持 SLS Logtail 激活可逆。
- 支持通过 token-collector 开关将 ilogtail `SLS_LOG_PATH` 桥接到 config。
- 默认 `traceEnabled` 设为 false，以默认从 SLS 中丢弃对话内容。
- 当 `traceEnabled=false` 时从 SLS 上传中丢弃 `gen_ai.system_instructions`。
- 将 session_id 和 conversation_id 的派生从 message 内容改为 response_id。
- 修复 CJK deadloop 检测、`kill()` 错误检查和 SIGKILL 升级。
- 通过 VACUUM 优化修复 SQLite 读写竞争。
- 修复 rpm-build.sh agentsight 构建失败。
- 修复重复 new+start 时的 allow log path 重新初始化。

## 0.6.0

- 新增失控 agent 进程的 deadloop 检测与自动 kill 机制。
- 新增 retry storm 检测和 `/metrics` 中断计数器。
- 新增 BPF 层 HTTP 协议过滤和针对未知 IP/port 目标的通配捕获（`*`）。
- 新增敏感消息字段的客户端混合加密。
- 新增 `traceEnabled` 配置开关，由 SLS 上传层强制执行。
- 新增通过 DNS 解析到 tcpsniff BPF map 的 HTTP domain 规则。
- 新增默认 DashScope HTTPS 规则和 `anolisa_release` 模块。
- 新增 `tcp_targets` 和 `input_delta` 配置的 FFI 接口。
- 为 kernel 6.0+ 的 UDP DNS probe 新增 CO-RE 兼容性。
- 通过 config 热加载支持运行时 SLS logtail 路径。
- 扩展中断类型并新增 logtail 导出。
- 将 config 重构为 `https`/`http` 规则。
- 重构按 `tool_use_id` 查询 `stats.db` 并统一 savings 展示。
- 重构从 `agentsight.json` 加载加密公钥。
- 修复 HPACK Huffman header 解码。
- 修复 BoringSSL probe attach、FFI 事件投递和 chunked-body panic。
- 修复在 event-stream 响应中保留初始 SSE chunk。
- 修复 `c_char` / BPF comm 可移植性（i8 vs u8）。
- 移除死代码和已废弃 API。

## 0.5.0

- 新增 Claude Code 支持，包含 BoringSSL 的 SSL probe attach、Anthropic SSE thinking/tool_use 内容块，以及基于 `message.id` 的 session 关联。
- 新增 tcpsniff probe 用于明文 HTTP 流量捕获，支持可配置 IP/port 过滤（默认禁用，`tcp_targets` 为空）。
- 新增基于 User-Agent 的 agent 检测，带 `comm` 回退以简化 agent 匹配。
- 新增 UDP DNS probe 用于 agent 发现（替代 TLS SNI probe），QNAME 解析移至用户态。
- 新增 TLS SNI probe 模块，并将发现重构为 config 驱动规则。
- 新增用于已建立 LLM API 连接的连接扫描器。
- 在 `AgentsightLLMData` FFI 结构中新增 `tools` 字段，作为原始 JSON 透传。
- 在 BPF traced 进程过滤和事件发射中新增容器 PID namespace 支持。
- 新增 agent 匹配规则，并将 BPF ring buffer 降至 32MB。
- 在 SLS 日志中新增 `uid` 字段，使用 `OnceLock` 缓存和启动校验。
- 支持基于 profile 的安装。
- 修复 LLM data 中 `duration_ns` 计算。
- 修复进程退出时 SSL probe 的过期 inode 清理。
- 通过移除 `udpdns.bpf.c` 中的嵌套 `#pragma unroll` 和在旧内核上 mask `payload_len`，修复 BPF verifier `-E2BIG` 问题。
- 修复 Hermes agent 架构的 skill 提取。
- 修复 OpenClaw matcher 中 Node.js `process.title` 变更处理。

## 0.4.0

- 新增分片 SSL write 的 HTTP/1.1 请求 body 重组。
- 新增基于 cosh 文件系统的 skill metrics 分析。
- 新增 GenAI 事件的 SLS 上传和 Logtail 文件 exporter。
- 新增 hermes agent matcher 用于 LLM 进程发现。
- 在 SSL sniffer 中检测 uv Python 静态 OpenSSL。
- 移除基于 AK/SK 的 SLS 直接上传，保留 Logtail 文件导出。

## 0.3.1

- 修复简化 agent_crash 检测和修复多进程去重。(#411)
- 修复 audit CLI db 路径使用 SqliteConfig。(#399)
- 修复在 agent health UI 隐藏 Cosh 并移除 keepalive 支持。(#401)
- 修复 AGENTS.md 中的 API endpoint 表。(#397)

## 0.3.0

- 新增中断检测系统，带 drain 机制和 Dashboard 集成。(#315)
- 新增 token 节省页面和 API endpoint 用于优化可视化。(#310)
- 新增复合 token 节省和请求计数追踪。(#320)
- 新增带 cbindgen 头文件生成的 C FFI API。(#306)
- 新增 filewatch 和 filewrite eBPF probe 用于文件访问监控。(#308, #309)
- 支持 cosh 的 SysOM AK/SK GenAI 捕获。(#305)
- 使用 LLM API response_id 作为 trace_id 并新增 conversation_id 字段。(#304)
- 从 agent 自身 session 通过 ResponseSessionMapper 解析 session_id。(#303)
- 修复 interruption CLI 并对齐 conversation_id 命名。(#318)
- 修复通过支持 snake_case response_id 的 cosh session_id 识别。(#307)
- 修复 token savings 复合中的错误 tool call id。(#316, #317)
- 修复标准化 call_id，新增 tool_call_ids 列。(#319)
- 修复 genai builder 和 storage 中的 session_id 和 response_id 映射。(#321)
- 修复对话列表中的 token savings 展示。(#322)
- 修复按 pid 缓存 agent name 用于死进程解析。(#358)
- 修复移除自定义 db 路径并使用默认路径。(#359)
- 支持 CI 中 nightly docker 镜像构建。(#302)

## 0.2.2

- 支持以 AgentSight 服务启动 backend-server 用于 Dashboard。
- 修复 Dashboard 前端针对多种 display-size 的动态宽度。

## 0.2.1

- 为 agent 发现向 CoshMatcher 新增 `/usr/lib/copilot-shell` 路径。(#190)
- 为 `genai_events.db` 新增 200MB 大小限制以防止无限增长。(#211)
- 移除返回错误数据的 `/api/stats` endpoint。(#197)
- 从 HttpRecord 提取 audit 并过滤非 LLM 调用。(#196)
- 在 token 查询中使用 `--compare` flag 时始终展示对比数据。(#194)
- 修复 README 文档中错误的 `discover` 命令。(#191)
- 移除 breakdown 命令并保留 token 消耗注释。(#193)
- 在 systemd service 文件中用 `MemoryMax` 替换已废弃的 `MemoryLimit`。(#181)

## 0.2.0

- AgentSight Dashboard Web UI，带实时监控界面。(#74)
- Agent health 监控，带离线告警和卡死进程 Dashboard 重启。(#158)
- 从 Dashboard 一键导航到 ATIF trace 分析页面。(#116)
- `/metrics` endpoint，暴露标准 Prometheus 格式数据。(#134)
- 支持 HTTP 2.0 协议。(#147)
- 支持构建 RPM 包。(#166)
