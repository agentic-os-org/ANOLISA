# Response 压缩功能说明

## 一、功能概述

PostTool 压缩由 Runtime 内部的 `PostToolPipeline` 编排，并按内容类型与内容来源静态派发给七个领域之一：JSON、Build Log、Tabular、Search Results 路径共享、HTML 页面转写与 Browser Snapshot 重编码默认启用；Diff 上下文裁剪也默认启用，可通过 `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` 关闭。JSON 压缩器只解析一次输入，先生成保留全部字段、空值和数组元素的 Compact JSON/TOON 候选。Stash 与恢复路径可用时，再生成把字符串值中的嵌入内容（HTML 转写开启且非错误、非 `file_read` 来源时的 HTML 片段，以及 `TOKENLESS_EMBEDDED_CONTENT_ENABLED` 开启时的构建/测试日志、非错误状态下的 CSV/TSV 表格与嵌套序列化 JSON 容器）就地路由压缩的候选（见下文“JSON 值中的嵌入内容”），整体更小时取代前者。两者中较优的无损候选同时减少字符与估算 Token 且 Token 节省率达到 15% 时直接采用。否则再生成包含 Record Reduction 或既有截断规则的 Bounded 候选，并选择更小的合法表示。Build Log 压缩器处理成功及带 `exit_code` 的失败 `command_output` 或 `file_read`（失败路径启用 `BuildLogMode::DiagnosticFailure`），沿用 SGR 颜色清理，对已识别 pnpm 日志进行无需恢复的布局压紧，并对构建、测试和包安装日志中的常规进度进行可恢复缩减。Tabular 压缩器生成保留单元格或可恢复选取整行的 CSV/TSV 视图；Search Results 压缩器在连续行之间共享重复路径，不丢弃任何命中；Diff 压缩器（`DiffCompressor` / `vcs::diff`）处理完整 Git Diff（含 `git show`、`git log -p`、内联 `git format-patch` 与 `GIT binary patch`）与裸 unified `diff -u`/`diff -ru`，先按 diff 语法边界无损剥离展示用 ANSI SGR 序列（`terminal_cleanup`，保留代码行内的字面转义字节与合法二进制补丁），在 Stash 与恢复路径可用时再按代价删减非折叠文件的未修改上下文行，并对符合条件的 Tier-1 锁文件/生成代码/压缩资产、`GIT binary patch` base85 流、顶部生成注释头声明文件及超大整文件删除按单文件独立 Stash 折叠（`diff_reduction`），原样保留提交头、元信息、合并段（`diff --cc`/`--combined`，含 `--combined-all-paths`）、子模块与全部非折叠改动行；错误路径若可恢复压缩被 `FactInvariantGuard` 拒绝，则回滚全部 Stage 2 Stash 写入并回退至 Stage 1 无损候选；HTML 转写选取 `<main>`、`role=main` 或唯一的最外层 `<article>` 作为主内容根（都不存在时为 `<body>`），只渲染该根并移除其中可枚举的非内容元素，根外节点计数后省略；Browser Snapshot 重编码把 Playwright MCP 的无障碍快照无损重写为 TSV 记录表，去除交互角色的冗余 cursor 标注并按净收益共享 URL 前缀，解析失败时整体透传；chrome-devtools-mcp 快照仅识别、原文直通（上游裸引号无显式记录边界，无损不可分解）。HTML 与 Browser Snapshot 以及 Diff 的上下文裁剪阶段会把原文写入 Stash，只有恢复路径可用时才会执行，结果可通过 Retrieve 找回。Tool Error 按 `exit_code` 分级处理：未携带 `exit_code` 或属于硬执行失败/短错误（Level E1）时保留原始输出；携带正常退出码且长度达到门槛的失败进入 Level E2 安全压缩并由 `FactInvariantGuard` 守卫事实（环境错误归因已下线，`additional_context` 恒为 `None`）；`file_content` 来源与其他内容类型透传。此外还有一个默认关闭的 Mixed Content 领域：整内容
候选全部未命中时，按显式定界的 typed region 逐段压缩混合输出（见「三、递归处理顺序」
之后的「Mixed Content 领域」一节）。

## 二、压缩规则与保留约定

| # | 规则 | 判断条件 | 处理方式 | 默认阈值 |
|---|------|---------|---------|---------|
| R1 | **字符串截断** | Unicode 字符数 > 4096 | 在 Unicode 字符边界截断，追加截断标记 | 4096 字符 |
| R2 | **Record Reduction** | 数组至少有 33 项，且每项都是 JSON Object | 保留首尾、错误、结构异常和数值异常记录；普通记录去重后稳定等距采样；完整数组写入 Stash | 32 条普通预算；关键记录可突破预算 |
| R3 | **普通数组截断** | 非 Record Array 的元素数超过配置预算 | 保留前 32 个 + 末尾 8 个（`array_tail_preserve`），head 与 tail 之间插入截断标记；head+tail 覆盖全部元素时不截断 | 32 + 8 个 |
| R7 | **深度截断** | 嵌套深度 > 8 | 对象 / 数组 / 字符串替换为 `<{type} truncated at depth {N}>`；`null` / bool / number 无法再嵌套，按 R8 原样保留，不占 Stash、不计入截断数 | 8 层 |
| R8 | **原始类型保留** | null / bool / number | 直接保留，不做处理 | — |

**保留约定**：所有字段名均按普通业务字段处理，包括 `debug`、`trace`、`traces`、`stack`、`stacktrace`、`logs`、`logging`。`null`、`""`、`[]`、`{}` 在对象和数组中均保留；数组空项保留原来的位置与顺序。只有下述显式 Record Reduction 和截断规则会省略内容，Compact JSON 与通过校验的 TOON 仅改变表示。规则编号沿用原编号，R4–R6 删除规则已移除。

**R8 数值字面量保真**：JSON 领域按扫描到的源字面量保留每个数字，Record Reduction、
深度截断、Compact 序列化与 Stash Payload 都不会重新序列化它。因此 `serde_json::Value`
无法精确表示的数字（`18446744073709551617`、`-9223372036854775809`、
`1.234567890123456789`、`1e-400`）同样参与压缩，输出保持原拼写与 JSON 数字类型，不会变成
字符串或四舍五入近似值。等价拼写不做归一化：`1.2500` 仍写作 `1.2500`，`-0` 保留负号。
Record 去重按数值而非拼写比较，`1.2500` 与 `1.25` 视为同一条记录，被保留的那条输出自己的
拼写；数值离群点只使用 `f64` 近似值排序，近似值不进入输出，没有有限近似值的数字所在的
记录直接保留。TOON 候选必须解码回与原文档一致的结构、字符串、数值类型和精确十进制值才会
被采用，允许等价拼写归一化（`1.2500` 可写作 `1.25`），不接受精度损失、整数与浮点类型互换
或负零丢符号；校验失败时保留已压缩的精确 JSON 候选。`serde_json` 无法读回的数字（例如超出
有限 `f64` 范围的 `1e400`）沿用既有失败保护：整个响应原样透传，不写入 Stash。

Record Reduction 固定保留前 4 条和后 4 条；保留非空 `error/errors/exception/failure`
字段，以及 `status/state/level/severity` 中带错误信号的记录；还会保留字段集合不同于众数
Shape 的记录，以及至少 5 个数值样本中偏离均值超过 `2σ` 的记录。其余记录按完整内容去重，
再稳定等距采样补足到 32 条。输出维持原始顺序。

每个被缩减的数组只为集合本身写入一个 Stash Entry，Payload 是变换前完整数组的 Compact
JSON；输出末尾追加总数、遗漏数和 Retrieve Marker。没有可用 Stash 或写入失败时，不执行
Record Reduction，也不会回退为普通数组的位置型截断。

## 三、递归处理顺序

```
compress_value(value, depth)
 ├─ 1. 检查深度限制 → 超限则返回截断标记（R7）
 ├─ 2. 按类型分支：
 │   ├─ null / bool / number → 直接返回（R8）
 │   ├─ string → compress_string()（R1）
 │   ├─ array  → compress_array()
 │   │   ├─ Record Array → 保留关键记录并稳定采样（R2）
 │   │   ├─ 其他 Array → 截取 head/tail（R3）
 │   │   ├─ 逐项递归 compress_value(item, depth+1)
 │   │   └─ 追加截断标记
 │   └─ object → compress_object()
 │       └─ 保留所有字段，逐值递归 compress_value(val, depth+1)
```

### Build Log 领域

`BuildLogCompressor` 识别 Cargo/rustc、pytest、unittest/Django、npm/Jest、Vitest、pnpm、Go、Make/C，
以及具有明确 Shell 边界、带编号进度词和稳定重复模板的通用日志。检测只采样首尾各 100 行、
每端最多 32 KiB，不依赖请求中的 command；证据不足时透传。pnpm 需要完整完成行加配套进度、
完整通知或依赖区段，或者至少三条完整进度加 `Packages:` 行；孤立关键词、加号或框线不足以识别。

处理沿用 SGR 颜色清理，然后在原始行坐标上规划互不重叠的布局替换与进度省略，一次渲染。
布局压紧和进度缩减可同时生效，共用现有 `build_log_reduction` 标签，每次结果只报告一次。
操作与恢复等级分别记录：

| 操作 | 内容 | 恢复要求 |
|---|---|---|
| `terminal_cleanup` | 清理已有契约允许的 SGR 颜色序列 | `lossless`，无需 Stash |
| `build_log_reduction` | pnpm 已识别通知、依赖清单和装饰条的布局压紧，以及连续常规进度中间部分的省略 | 仅布局为语义 `lossless`，无需 Stash/恢复提示，不保证全文字节可逆；包含进度省略时为 `retrievable`，要求 Stash 与恢复路径均可用 |

pnpm 只处理完整 LF 记录。CRLF、裸 CR、TAB、OSC、光标控制或残缺 ESC 会停用 pnpm 新转换，
只保留既有 SGR cleanup-only 行为。进度和依赖行必须位于原始顶层列；不把脚本、引用、代码围栏
或 Trace 中看似进度的文本提升为 pnpm 记录。扫描遇到警告、脚本头或未知正文后，保留从该处
到结尾的完整后缀（仍沿用 SGR 清理），不靠空行或后续进度文本恢复解析。

- 只拆完整、已识别的七行更新通知模板，保留三行正文及版本、链接、命令和内部空格。
  缺边框、嵌套或额外正文不拆；内部行宽不齐本身不使模板无效。
- 只删除原始相邻 `Packages: +N`/`Packages: -N` 后恰好 N 个同号字符的完整条形图；
  数量、正负号保留，孤立、混合、缩放或数量不符的条形图不删。
- `dependencies`、`devDependencies`、`optionalDependencies` 在类别内共享 `version; available`
  列说明，保留全部包名、版本、可升级版本、正负号、顺序和重复项。无第二列仅表示原文未打印
  available 注释。只接受完整包名/版本行；别名、路径依赖、未知注释或异常续行使整个类别保持原样。
  类别须明确结束，且完整替换同时减少字符与估算 Token 才采用。

同一 Progress Family 连续至少 9 行时才考虑缩减：保留前 2 行和后 2 行，中间每个遗漏区间
写入一个 Stash Entry 并插入真实恢复路径的 Marker。pnpm 四个计数中任一个回退都会开启新段；
`done`、包总数、通知、依赖类别和其他边界分隔进度，先按原始相邻关系分段，不因拆框或删条拼接。
`done`、包总数、最终耗时和 pnpm 版本保持可见。省略正文可逐字恢复为 SGR 清理后的进度记录。

其他方言仍保护 Diagnostic、Summary、Phase、Unknown 以及 Python、JavaScript、Java、Rust、Go
和 .NET Stack Trace。Cargo 编译及成功测试进度、pytest verbose/quiet 进度、unittest/Django
以 `... ok` 结束的单行测试记录可缩减；除 Vitest 外，失败、跳过、测试汇总、数据库准备、多行描述、npm Warning
与 Make 目录边界保持可见。不会为了压缩而修改命令参数或宿主成功/失败状态。

- **Vitest 专属规则与契约例外**：
  - **检测与围栏隔离**：只处理未位于 Markdown 围栏内、首非空行（跳过 `$ ` / `> ` / `exit code:` / xtrace 前置行后）匹配 Vitest 头部的完整 LF 记录，且需在首尾 100 行 / 32 KiB 采样窗内（遵循 `\0` 跨窗围栏守卫）具备 `RUN  v...`/`DEV  v...` 横幅、结构化 `Test Files`/`Tests`/`Duration (transform ...)` 汇总或至少两行计数文件行等强证据；CRLF、孤立横幅、单行记录及围栏片段不路由到 Vitest，围栏内 Vitest 失败树亦不会向 Jest 或 Generic 回退提供证据或被缩减。
  - **可缩减行（契约例外：`↓` 跳过行可恢复省略）**：与通用方言“跳过保持可见”不同，Vitest 将以 `✓ ` 或 `↓ ` 开头的纯通过/跳过行（包括 `✓`/`↓ <path> (N test[s] [| K skipped/todo]) [<dur>]` 文件行，以及 `✓`/`↓ <path> > <test>` 或已在 Vitest 上下文中的缩进 `✓`/`↓ <test>` 树/verbose 行，支持 `|tag|` / `[tag]` 项目标签）统一归入 `RoutineFamily::VitestPass` 并写入 Stash 可恢复省略；文件行与 verbose 行分属相邻子段，切换时自动断段，超过 `4096` 字节或含控制字符的行保持原样并切断当前段。
  - **强制原样保留的锚点**：`stderr | ` / `stdout | ` 块、`⎯⎯⎯ Failed/Unhandled/Error` 与 `FAIL  ` 失败报告、`❯` / `×` 失败文件行、显式诊断行（`×`/`✕`/`✗`/`❯`/`→`/`FAIL `/`⎯⎯⎯`/`- Expected`/`+ Received`/`AssertionError`/`Serialized Error:`/`Error:`/`TypeError:`/`ReferenceError:`/`SyntaxError:`/`RangeError:`/`WARN `/`Warning:`/`DEPRECATED`）、`RUN`/`DEV` 横幅与阶段行、`Test Files`/`Tests`/`Snapshots`/`Errors`/`Start at`/`Duration`/`Transform` 与 `exit code:`/`exit status:` 汇总尾注，以及 `BuildLogMode::DiagnosticFailure` 下的失败锚点与含异常名或 `file:line` 风险的通过描述行均原样保留。
  - **四态分段机与退出边界**：规划器维护 `Normal`、`Stdio`、`FailedFile`、`FailureReport` 四个状态。`FailureReport` 仅在缩进 `≤ 1` 空格的汇总尾注或 `RUN`/`DEV` 横幅处退出，内部空行与缩进 diff 上下文（如 `"  exit code: 1"`）保持为 `Diagnostic`；`Stdio` 保留内部空行与任意看似用例行的控制台输出，仅在失败横幅、`FAIL  ` 头、带 `(N tests)` 计数的 `❯`/`×` 失败文件行、`RUN`/`DEV` 横幅或缩进 `≤ 1` 空格的汇总尾注处退出；`FailedFile` 保留内部空行及失败文件树内嵌项，仅在另一条通过文件行或上述结构边界处退出。
  - **无无损布局编辑**：Vitest 不产生任何无损布局替换，仅依赖可恢复进度省略；因此 `recovery: none`、无可用 `StashStore` 或 Stash 写入失败时节省率为 0（除已有 SGR 清理外原样透传）。单块输出二次压缩幂等；若单次日志超过共享 `MAX_OMISSION_BLOCKS = 24` 上限，首次压缩仅保留净收益最高的 24 段，其余段保持未压缩（二次压缩可继续处理剩余满 9 行的区段，而已插入标记的区段不会被二次折叠）。

遗漏区间按净节省 Token 与字节排序，单次最多保留净收益最高的 **Top-24** 段（`MAX_OMISSION_BLOCKS = 24`）；单行超过 `64 KiB` 时仅关闭当前活动作用域而不中止整份日志的其余段落。每个保留的遗漏区间在计入真实恢复提示后必须同时减少字符、UTF-8 字节与估算 Token，不用布局收益补贴省略开销。无 Stash 或 `recovery: none` 时仍可返回布局候选且零写入。
省略不划算或写入失败时，压缩器返回布局候选及全部 tentative writes/错误计数；但 Runtime 入口
仍将 Stash 错误提升为操作错误，宿主可能保留原输出，不能宣称此时布局已生效。
Runtime 只执行一次全局 **UTF-8 字节数、字符数、估算 Token 三重严格递减仲裁** 和 Stash Commit/Rollback，保留 dry-run、时限与归属保护。
Tool Error 分层进入管线（向后兼容未传入新字段的旧宿主）：
- **显式准入前提**：当 `status == error` 时，只有请求显式携带 `exit_code`（`request.exit_code.is_some()`）才会退出兼容直通门；未携带 `exit_code` 时直接透传为 `tool_error`（环境错误归因已下线，`additional_context` 恒为 `None`）。
- **Level E1（原样直通）**：`exit_code` 为 `126`、`127`、`< 0` 或 `>= 128`（硬执行错误/信号中止），或字符数低于 `error_min_input_chars`（默认 `400` 字符）时，直接保持原样输出并报告 `tool_error`。
- **Level E2（安全压缩 + 事实守卫）**：其余达到阈值的失败输出跳过 HTML / Browser Snapshot / Tabular / Mixed 等易损域，允许进入 Build Log（`BuildLogMode::DiagnosticFailure`，关闭 `detect_generic` 并保护错误/断言/行首诊断锚点）、Diff 或 JSON branch；提交 Stash 前强制经 `FactInvariantGuard` 校验（提取文本与 JSON/TOON 叶子中的错误码、Summary 行、失败测试名、`file:line` 诊断位置及断言/异常信号，任一丢失或任一类别追踪锚点超出 `256` 上限即触发 fail-safe 回滚并置回 `ToolError`）。

两种转换内部统一为 `BuildLogOperation::Reduction`，映射到现有 `AppliedOperation::BuildLogReduction`。
Wire 保持 Protocol v2，旧调用方省略 `PreToolCapabilities.post_tool_replacement` 与 `PostToolRequest` 可选错误字段时保持既有默认语义；由于 Protocol v2 请求体使用 `#[serde(deny_unknown_fields)]`，向后兼容（旧 SDK/Adapter → 新 Core）成立，但**不前向兼容**——发送新字段的 SDK/Adapter 必须配合或晚于新版 Core 升级，否则旧 Core 会拒绝未知字段。

PreTool 按宿主声明的 `post_tool_replacement`（默认 `full_retrievable`，可选 `lossless_only` / `none`）决定原生输出豁免范围，并与 PostTool 共享统一的透明包装前缀剥离（`env` 含 `-u`/`--unset`/`-C`/`--chdir`/`-S`/`--split-string`/`-P`/`--` 及如 `-vS`/`-iS`/`-vC` 等短选项簇、`command`/`exec`/`builtin`/`noglob`/`nocorrect`、`uv run`、`timeout`/`time`/`nice`/`nohup`）：`full_retrievable` 保留 `head`/`tail`、搜索与构建/测试域原生输出；`lossless_only` 仅保留预览与搜索；`none` 关闭 PreTool 搜索/构建豁免，恢复 RTK 改写兜底。同时 PostTool 入口识别被透明包装（含 `env -C <dir>`）的 `tokenless retrieve` Shell 调用并原样透传。`pnpm install` 不在本轮新增原生命令豁免范围，
仍可能被 RTK 改写；pnpm 能力只处理按既有归属规则实际进入 PostTool 的原始内容。

### Browser Snapshot 领域

`BrowserSnapshotCompressor` 处理 Playwright MCP 的无障碍快照（a11y snapshot），
重编码为 TSV 记录表（视图保留每个 ref、name 与 URL；完整原文经 Stash 可恢复，管线整体无损）：

- **Playwright MCP（PW）**：覆盖三种无障碍结果形态——① `### Page` markdown 包装（Page URL/Title）加 ```yaml 围栏内的 aria YAML 快照（记录形如 `- role "name" [ref=eN] [cursor=pointer]:`，含 `- /url:` 子行、`- text:` 文本节点与单引号整行包裹形态）；② 无包装的裸 YAML 树；③ `browser_find` 的 `### Result` 形态（行首 `### …` 标题开头、`### Result` 段落内可带 Playwright MCP 的 `Found N matches for …:\n\n` 摘要头及无围栏 aria 子树，多组匹配间以列 0 独立行 `----` 分隔，后可跟 `### Ran Playwright code` 等尾注；段内要求 LF 换行且至少含 2 个不重复 `[ref=]`）。

**chrome-devtools-mcp（CDT）仅识别、不压缩**：CDT 快照（`## Latest page snapshot` 头下的扁平
uid 列表，记录形如 `uid=N_M role "name" url="…"`，容忍 `Successfully clicked…`/`Page navigated to…`
动作前缀）会被检测器识别并标注为 `browser_snapshot`，但压缩器一律整体直通原文。原因：上游对 name
与属性值都用裸双引号包裹，且**不转义**内嵌引号与原始换行，故「name 后跟带引号属性值」「name 本身含
内嵌引号」「name 的多行续行」与合法记录字节同形——`"Draft" description="Ready"` 既是 name=`Draft`
+description=`Ready`，也是单一 name=`Draft" description="Ready`；续行还可能长得像 `uid=…` 记录或
role 节点。任何解析器都无法确立这些记录边界，启发式守卫只会不断留下新口子。为守住 ref/uid 动作空间
不容混合权威的硬约束，CDT 快照在无损前提下不可分解，故原文直通（fail-open），绝不产出可能绑错
uid/name 的压缩视图。PW 的 YAML 双引号转义内嵌引号、边界显式，可安全压缩，不受此限。若上游将来对
name/属性加转义提供显式边界，可再引入 CDT 压缩。

检测位于域链最前（二进制门之后、Diff 之前）：ref/uid 锚点是最独特的形状，快照内嵌的
diff/测试/源码标记会被后续检测器误抢；真 diff 以首非空行的 `diff --git`/`---`/`+++`/`@@`
头锚定，不被抢占。`browser_find` 以列 0 `### …` 标题与 `### Result` 段落锚定，按块检查 `----`
外是否存在有效节点并要求 ≥2 个不重复 `[ref=]`。检测只在 64 KiB / 200 行窗口内判形状，解析权威在压缩器；
任何解析失败整体透传原文（fail-open）——ref/uid 动作空间不容混合权威。

视图变换（v1 不做有损折叠或去 URL）：

| 变换 | 内容 | 约束 |
|---|---|---|
| TSV 重编码 | PW 快照及单块 find 用 `depth role name ref attrs url text`；多块 `browser_find` 用 `block depth role name ref attrs url text`（`block` 索引取代 `----` 分隔行，`...` 省略行保留为 `role=...` 结构断点）；转义 `\\` `\t` `\n`，单遍还原 | 包装头、块前后 `### …` 尾注逐字保留；PW 多行 name 按 YAML 双引号折叠语义合并为一个空格；`browser_find` 按匹配块隔离 `/url:` 父节点查找 |
| 冗余 cursor 去除 | 仅对 17 种交互角色（link/button/textbox 等）去除 `cursor=pointer` | generic 容器上保留（可点击信号） |
| URL 前缀共享 | 出现 ≥2 次的前缀（取至最后一个 `/`，不短于 scheme://host/ 根）入 `U1=…` legend，表内 URL 编码为 `U1/后缀`，空后缀编码为裸 `U1` | 任一原始 URL 形如 `U<数字>` 或 `U<数字>/…` 时整体禁用（碰撞守卫）；仅当字符与估算 Token 双降且优于不共享候选时启用 |

保真双层自检：① 解析记录按原始字节重建输入（包装、围栏、续行、尾注逐字保留）；
② encode→decode 记录级自检（含 legend 还原与转义单遍还原），按序逐字段比对，
不一致即返回原文。最终输出还须整体同时减少字符与估算 Token。原文写入 Stash，
响应为 `retrievable`，恢复指令前置于输出；仲裁门槛与 Diff/HTML 对齐为 16 个估算 Token，
轻页面自然直通。

来源 `file_read` 不进入该域（`cat page-*.yml` 打印的快照文件视为可编辑源码保持原样）；
MCP 工具结果通常为 `api_response` 来源，不要求 shell 输出。
`TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0`（SDK：`browser_snapshot_enabled=False`）关闭整个域；
关闭时检测结果在标注前重映射为 `plain_text`，直通响应不携带新 wire 值，旧严格解析器完全安全。

离线参考实测（真实公开页面捕获，仅无损变换）：PW 快照组合变换（o200k tokenizer）
HN 约 32% / GitHub 约 21% / 百度约 13%。`browser_find` 合成样本（内置 `heuristic-v1` 估算）：
3 块包含官方 `Found 3 matches for …` 摘要头与 `...` 省略断点的 golden 夹具 `browser_find_multi_block`（压缩器自身）
812 → 601 字节，30 块全流水线夹具（含 Stash 恢复指令前缀）2020 → 1156 估算 Token（约 42.8%）。
CDT 快照一律原文直通、不参与压缩，故无 CDT 收益数字
（早期原型曾测得 HN 约 19%，但那是把不可无损分解的格式强行压缩的上界，已废弃）。这些数字
不是任意页面的保证值；运行时仲裁使用内置 heuristic-v1 估算器，实际节省取决于页面结构与 URL 重复度。

### Mixed Content 领域（默认关闭）

通过 `TOKENLESS_MIXED_CONTENT_ENABLED` 显式开启。开启后，当一段工具输出既不是完整的
结构化文档、也不是任何整内容候选（JSON、Build Log、Tabular、Search Results、Diff、HTML、Browser Snapshot）
能处理时，Pipeline 把它按 **typed region** 拆分处理：识别输出中显式定界的结构化片段并逐段
压缩，周围的 prose、日志与分隔符逐字节保留。该路由只做结构性识别，不需要宿主提供任何
语义提示，也不会从受保护的代码块中提取内容。

识别的 region 类型（边界必须显式可验证）：

- **Fenced code block**（``` 或 ~~~，缩进不超过 3 个空格，闭合 fence 同标记且长度不小于
  开 fence）：info string 首词决定领域——`json` 走 JSON 压缩器，`csv`/`tsv` 走 Tabular
  压缩器。未闭合的 fence 保护其余全部输出；info string 含反引号的反引号 fence 不构成
  fence；未知标签（`python`、`rust` 等）的块整体受保护，其中的内容不参与识别。
- **裸 JSON 文档**：行首（缩进不超过 3 空格）以 `{` 或 `[` 开始且括号平衡（字符串内的
  括号、转义引号均正确处理）的完整文档。裸 CSV/TSV 没有可验证边界，不识别。

每个 region 独立交给对应领域的压缩器，使用与整内容路由完全相同的配置和策略：
压缩失败、区域无节省或压缩器拒绝时，该区域逐字节保留；某个 fenced JSON 区域选择了 TOON
时，仅其 info word 改写为 `toon`，其余属性保留原文与顺序，保持表示元数据与实际变换
一致。整个候选仍需通过 Pipeline 的全局字符/Token 仲裁与 savings 门禁；没有任何区域
发生变化、未产生暂存 Stash 写入且没有 Stash 错误时直接透传；携带暂存写入的未变化候选
进入 NoSavings 处置，让 ledger 回滚暂存行。任一区域写入 Stash 失败时，整个候选被拒绝，
ledger 回滚本次请求的全部暂存写入，包括其他区域成功的写入，再由 Runtime 报告存储错误。
如果整段输出已识别为 `SourceCode`，Pipeline 会跳过区域扫描，保留程序中的字面量和
字符串里的围栏。统计声明标记时跳过围栏里的代码示例。报告和堆栈跟踪中的独立数据
仍可参与区域压缩。

区域识别只覆盖与
其他领域相同的 64 KiB / 200 行检测窗口，开在窗口之外的区域逐字节保留。区域压缩产生的
Stash 写入与可恢复性按各区域结果合并，取最弱可恢复性。

检测为 `Diff`、`BuildLog` 或 `SearchResults` 的内容即使不满足各自的压缩条件，也不进入
混合路由，以免把补丁上下文行等原文当作独立的 JSON 文档改写。
`protect_search_output` 为真的请求（Grep 工具输出与已识别的 Shell `grep`/`rg` 命令输出）
不进入该路由，关闭搜索路径共享也不例外；`replace_with_text` 为假的请求同样不进入。

在 fence 与已识别的 JSON 文档之外，扫描器跳过 HTML 注释、CDATA 区段以及
`script`、`style`、`textarea`、`title`、`xmp`、`noscript`、`iframe`、`noembed` 和 `noframes` 元素的内容。
标签名不区分 ASCII 大小写。对普通起始标签，扫描器跳过带单引号或双引号的属性值，
以保留跨行 JSON，并避免把属性里的 `<script>` 当作新元素。普通起始标签名以 ASCII 字母开头，后续可包含非 ASCII 字符。
属性名按分隔符识别，允许模板绑定（如 `@click`、`[hidden]`）和非 ASCII 字符。
扫描器会检查结束标记所在行是否还打开了其他元素，
从下一行继续识别独立区域。遇到 `plaintext` 或窗口内找不到结束标记时，
剩余内容保持原样。这项保护依赖片段中可见的起始标记。

## 四、集成路径

### 路径 1：OpenClaw 插件（实时工具结果 middleware）

```
工具执行完成
   ↓
OpenClaw 在模型消费前调用已声明的 agentToolResultMiddleware
   ↓
Plugin 按 Tool Call ID 消费 PreTool 输出优化状态
   ↓
转换为 `operation: "post_tool"` 的 Protocol v2 Request
   ↓
execFileSync("tokenless", ["compress"], { input: Request, timeout: 8s })
   ↓
Core 执行状态路由、内容域 Pipeline、TOON 与最终仲裁
   ↓
Plugin 通过 { result } 替换单文本 Tool Result，保留其余元数据
```

OpenClaw 的 PreTool 同样调用一次 `tokenless compress`，并把 Core 返回的
`output_optimization: "rtk"` 按 Session 与 Tool Call ID 存入进程内、消费一次的 Ledger。
匹配的 PostTool Request 携带该状态，Core 根据执行回执判断是否继续处理字节未变的输出。
OpenClaw 对 RTK 输出声明 `recovery: none`，回退仅接受无损候选。Ledger 按 24 小时 TTL、
1024 条上限和 Session 结束事件清理。

OpenClaw 启用静态 `tokenless_retrieve` 工具按会话 ID 授权 Marker 恢复：PreTool 请求显式
申报 `post_tool_replacement`（可用静态恢复时为 `full_retrievable`，关闭或缺失策略授权时为
`lossless_only`，关闭 `post_tool_enabled` 时为 `none`），PostTool 对 `command_output` 透传
整型 `exit_code` 供 Core 错误日志压缩使用。当对话缺少工具注册或策略禁用 `tokenless_retrieve` 时，需要恢复的
Lossy Candidate 以 `recoverability_unavailable` 透传；本地 `tokenless retrieve` 仍是受信
运维入口，不能替代 Agent 授权。插件要求 OpenClaw 2026.6.6 或更高版本，Manifest 必须声明
`contracts.agentToolResultMiddleware: ["openclaw"]`，且插件须显式启用。
`registerAgentToolResultMiddleware` 返回的结果直接进入同轮模型请求，并由宿主持久化；
插件不再注册 `tool_result_persist`，避免重复压缩与统计。仅单个 Text Block 可以替换，
其余 Tool Result 元数据保留；结构化、Media 和多个 Block 原样透传。
安装器拒绝旧版和无法识别的版本。运行时 API 缺失或注册失败时，PostTool 明确关闭，
PreTool 可以继续；Core 失败、超时或响应非法时，Adapter 不返回替换内容，保留宿主
交付的结果。2026.8.2 等旧版宿主会在 middleware 回调前裁剪到 100,000 个 UTF-16
Code Unit；Fail-open 无法恢复被宿主丢弃的内容或元数据。它们仍在此限制内受支持，
建议使用包含上游提交 `2f620b970a04` 的构建，详见
[OpenClaw 兼容说明](../../../docs/user-guide/zh/tokenless/framework-integration.md#openclaw)。

### 路径 2：共享 PostTool Hook（Protocol v2）

```
工具执行完成
   ↓
Adapter 触发 PostTool 事件，stdin 传入框架 Envelope
   ↓
Hook 转换为 `operation: "post_tool"` 的 v2 Request
   ↓
调用一次 `tokenless compress`
   ↓
Runtime 执行门禁、内容检测和静态派发
   ↓
JSON → `JsonCompressor`；Build Log → `BuildLogCompressor`；Tabular → `TabularCompressor`；
Search Results → `SearchResultsCompressor`；Diff → `DiffCompressor`（默认开启）；
VCS Status → `VcsStatusCompressor`（默认开启，可关闭）；VCS Log → `VcsLogCompressor`（默认开启，可关闭）；
HTML → `HtmlExtractor`（默认启用，可关闭）；Browser Snapshot → `BrowserSnapshotCompressor`（默认启用，可关闭）；其他 → Passthrough
   ↓
Runtime 执行一次字符/Token 仲裁和一次 Stash Commit/Rollback
   ↓
Hook 校验版本与 Operation，并按宿主 Capability 应用 v2 Result
```

**流水线说明**：`PostToolPipeline` 位于 Runtime 内部。`file_content` 来源、未携带 `exit_code` 或触发 Level E1（硬退出码/低于 `error_min_input_chars` 默认 400 字符）的工具错误，以及低于 `min_input_chars` 的输入在入口直接透传；携带 `exit_code` 且满足门槛的错误按 Level E2 安全路由并经 `FactInvariantGuard` 校验后才可采用。来源由 adapter 按工具分类，shell 工具随请求附带
`command` 字段；Core（`post_tool/file_read.rs`）把只打印本地文件的命令（`cat`、`head`、`tail`、
`nl`、`less`、`more`、`bat`、打印范围的 `sed -n`，可带 `cd … &&` 前缀，不含管道、重定向或其他命令）
改判为 `file_read`：其中的数据照常压缩，打印出的 HTML 页面视为可编辑源码而保持原样，
且跳过新增的纯路径列表策略。`Grep` 工具及通过 `command` 识别出的原生 `grep`、`rg` 输出
只允许进入无损的 Search Results 路径共享。格式识别由统一搜索压缩入口负责；关闭搜索压缩、
格式不支持或无收益时原样返回，即使设置 `force_json` 也不会转入其他压缩器。
纯路径列表按内容识别，允许非文件来源的命令或 API 结果，不依赖 `find` 或特定工具名。
通过入口后按下表静态派发，每个领域各调用一次：

| ContentType | 前提 | 领域处理 | 默认 |
|------|------|------|------|
| `json`（含宿主强制 JSON 与包裹的结构化 JSON） | 无；字符串值中的嵌入内容要求 Stash 与恢复路径可用（HTML 另需 HTML 转写开启、非错误状态且来源不是 `file_read`；非 HTML 嵌入域可通过 `TOKENLESS_EMBEDDED_CONTENT_ENABLED=0` 关闭，错误状态下跳过 Tabular 并以 `DiagnosticFailure` 渲染 Build Log） | `JsonCompressor`：Record Reduction、截断、Compact JSON、可选 TOON，以及字符串值中 HTML、Build Log、Tabular 与序列化 JSON 的就地递归路由 | 启用 |
| `build_log` | 来源为 `command_output` 或 `file_read` | `BuildLogCompressor`：SGR Cleanup、pnpm 无需恢复的布局压紧、Stack Trace 保护、可恢复 Progress Reduction | 启用 |
| `tabular` | 宿主支持文本替换 | `TabularCompressor`：保留全部单元格的 CSV/TSV 压紧，无收益时原样返回，不写 Stash | 启用 |
| `search_results` | 宿主支持文本替换；已识别 `Grep` 或 Shell 搜索直接交给压缩器；其他来源中，带行号记录要求 `api_response`，纯路径列表也允许 `command_output` | `SearchResultsCompressor`：连续记录共享完整路径，或全部路径共享目录前缀，无损且无需 Stash | 启用，`TOKENLESS_SEARCH_PATH_SHARING_ENABLED=false` 关闭 |
| `diff` | 来源为 `command_output` 或 `file_read`，宿主支持文本替换；Stage 1 按生成工具无损剥离无歧义外围 ANSI 帧且无需 Stash、不折叠文件（门槛 1 token；外围帧清理后仍含残余 SGR 的带色 Git Diff 整份原样透传），Stage 2 可恢复地清理外围帧、`commit`/`tag` 彩色 `--stat` 与全 hunk 一致的 Git `+` sign-split、裁剪非折叠段远端上下文并按单文件独立 Stash 折叠高体积低信噪文件段（非折叠段或折叠段头部若仍含残余 SGR 则整份原样透传），需 Stash 与恢复路径可用（单文件折叠门槛 32 token，整体门槛 16 token） | `DiffCompressor`（`vcs::diff`）：兼容普通 `git diff`、`git show`、`git log -p`、内联 `git format-patch`（含 `To:`/`Cc:`/`--base`，MIME `--attach` 与自定义非版本 `--signature` 透传）、`GIT binary patch`（校验 `literal`/`delta` base85 块，截断仍 fail-open）、`diff.suppressBlankEmpty=true` 与裸 `diff -u`/`diff -ru`，安全透传 `diff --cc`/`--combined`（含 `--combined-all-paths`）与子模块；Stage 1 保留正文内所有字面转义序列与合法二进制补丁且不产出半清理补丁，Stage 2 按代价裁剪非折叠段未修改上下文，并对 Tier-1 锁文件/生成代码/压缩资产（`>= 30` 行，排除 `.snap`/`.svg`/普通 `vendor/`）、`GIT binary patch`、顶部生成注释头声明文件（`new file` 或 `+1,` 起前 12 行注释匹配，`>= 80` 行）及超大整文件删除（`deleted file mode` 且 `> 150` 行）按单文件独立写 Stash 折叠（仅当非折叠段发生 Stage 2 变更时才写入仅含非折叠切片的顶部共享 Stash）；若仅最后一个 hunk 内容行缺少末尾换行，Stage 1 严格透传，Stage 2 仍可恢复压缩（连续保留末次改动至 EOF 尾部或折叠末尾符合条件文件，省略 `[End diff]`，带色 EOF 行须闭合 SGR 重置且改动正文非空）；错误路径 `FactInvariantGuard` 拒绝 Stage 2 时原子回滚全部 Stage 2 Stash 写入并优先回退至可用的 Stage 1 无损候选（否则返回原文） | 开启，`TOKENLESS_DIFF_COMPRESSION_ENABLED=0` 关闭 |
| `vcs_status` | 来源为 `command_output` 且非错误态，宿主支持文本替换；Stage 1 纯无损且无需 Stash 与恢复通路（门槛 1 token） | `VcsStatusCompressor`（`vcs::status`）：1 MiB 上限内按完整标准英文 `git status` 文法做单遍有界流式检测（超过 1 MiB 直接透传，防止复合输出抢占下游域），压缩阶段共用同一完整文法解析器（兼容 LF/CRLF、宿主 `.trimEnd()` 缺尾换行、固定列宽标签、`git add -N` 与 `color.status=always` ANSI 清理），剥离 `  (...)` 用法提示与冗余尾提醒，完整保留分支/detached HEAD/上游/rebase/merge/cherry-pick/revert/bisect/Submodule 注释/Stash 计数/枚举耗时提示及 `Unmerged paths` 英文冲突描述，`Staged:`/`Unstaged:` 压为单字母码（`M`/`A`/`D`/`R`/`C`/`T`）并在严格缩小时对同目录同状态 `>= 3` 个普通路径使用 `dir/{a,b,c}` 无损前缀共享；`--short`/`--porcelain`/非英文/`git status -v`/首尾空白路径/字面 `{...,...}` 路径/与紧凑表头或尾注同形路径/未识别行整体透传；关闭时 wire 标签回退 `plain_text` | 启用，`TOKENLESS_VCS_STATUS_ENABLED=0` 关闭 |
| `vcs_log` | 来源为 `command_output` 且非错误态、非搜索保护输出，宿主支持文本替换；Stage 1 纯无损且无需 Stash 与恢复通路（门槛 1 token）；Stage 2 需 Stash 与恢复通路可用（满足 `> 10` 条 commit、Stage 1 `>= 1,500` token 且预检相对 Stage 1 净多省 `>= 500` token） | `VcsLogCompressor`（`vcs::log`）：1 MiB 上限内按完整标准 `git log` / `git show --stat` 文法做有界全量检测与解析（兼容 `medium`/`full`/`fuller`/`short` 与可选 `--stat`/`--summary`/`--shortstat`/`--numstat`/`--name-status`、LF/CRLF、宿主 `.trimEnd()` 缺尾换行及 ANSI SGR 清理）；Stage 1 零 Stash 无损保留完整 40/64 位 SHA、装饰、`Merge:`、完整作者与邮箱、完整日期字符串、完整正文与 trailer 及完整 `--stat` 柱状图，仅剥离 ANSI、冗余头标签、4 空格正文缩进与 `--stat` 对齐空白；Stage 2 先预检再单 Key 写 Stash（写入失败时压缩器返回 Stage 1 候选并计 1 次 `stash_errors`，Runtime 入口按统一契约上报 `RuntimeError::StashWrite`），折叠散文正文、样板 trailer（`Signed-off-by`/`Assisted-by`/`Co-Authored-By`）、时间戳秒数及 `medium`/`short` 下的作者邮箱，顶置恢复指令与如实声明折叠/保留项的契约横幅，保留全部 commit、完整 40/64 位 SHA、装饰、独立 `  Merge:` 父提交、`full`/`fuller` 下的完整作者与提交者身份（含邮箱）及 `CommitDate`、保留分钟精度与原始 UTC 偏移的时间戳（`YYYY-MM-DD HH:MM±HHMM` / `Z`）、完整展开主题段落、展开后的关键 trailer（RFC-822 冒号、无冒号 GitHub `#issue`、`owner/repo#issue` 或 URL、`cherry picked from` 及评审类 trailer）、单作者提升及 `--stat`/`--numstat`/`--name-status` 全部文件名；`--graph`/`--name-only`/`--raw`/`gpg:`/`Notes:`/`tag`/`git log -p`/截断 `--stat` 及复合尾行整体透传；关闭时 wire 标签回退 `plain_text` | 启用，`TOKENLESS_VCS_LOG_ENABLED=0` 关闭 |
| `html` | 来源不是 `file_read`，宿主支持文本替换，Stash 与恢复路径可用 | `HtmlExtractor`：只渲染主内容根（`<main>`、`role=main`、唯一的最外层 `<article>` 或 body），移除可枚举非内容元素（含表单控件、媒体嵌入、dialog）后转写为 Markdown，根外节点计数省略，嵌套超过 512 层不解析 | 启用，`TOKENLESS_HTML_EXTRACTION_ENABLED=false` 关闭 |
| `browser_snapshot` | 来源不是 `file_read`，宿主支持文本替换，Stash 与恢复路径可用 | `BrowserSnapshotCompressor`：PW 快照（含 `browser_find` `### Result` 多块匹配）无损重编码为 TSV 记录表，交互角色去冗余 cursor，URL 前缀按净收益共享；包装与尾注逐字保留，解析失败整体透传。CDT 快照仅识别、原文直通（裸引号无显式边界，无损不可分解） | 启用，`TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` 关闭 |

**JSON 值中的嵌入内容**：`json/embedded.rs` 按节点路由字符串值，判断只看值本身（要求至少 256 个字符且不超过 256 KiB），不看字段名。非 HTML 嵌入路由默认启用，可通过 `TOKENLESS_EMBEDDED_CONTENT_ENABLED=0`（SDK：`embedded_content_enabled=False`）独立关闭；`file_read` 来源仅绕过 HTML（保持本地文件内 HTML 可编辑），Build Log、Tabular 与序列化 JSON 仍与顶层不变量一致照常压缩；Level E2 错误状态（`status == error` 且携带非硬失败 `exit_code`）下禁用嵌入 HTML 与嵌入 Tabular，并将嵌入 Build Log 切换为 `BuildLogMode::DiagnosticFailure` 以通过 `FactInvariantGuard` 校验。当前识别四类形态：
1. **序列化 JSON 容器（`{...}` 或 `[...]`）**：去除首尾空白后为合法 JSON 对象或数组时，在 `exact.rs` 中扫描其内部活跃字符串值槽位的字节区间（未转义键以零分配切片跟踪重复键遮蔽），在计算外层非槽位骨架字符下界通过字符串上限剪枝后按嵌套深度递归路由内部叶值。仅对满足零克隆 RFC 8259 规范转义校验的槽位就地写回压缩后的 JSON 字符串字面量（跳过含 `\u003c` 等非规范转义的槽位），因此**外层值始终保持合法 JSON 字符串（绝不展开为对象或数组）**，未改写字段、外层缩进空白、键顺序与任意精度数字字面量逐字节不变，逐个恢复叶节点 Stash 后可逐字节还原原始外层字符串。
2. **Build Log（构建与测试日志）**：包含换行且通过 `BuildLogCompressor::detect` 时，通过与 `compress_with_options` 共享 Stage 0–Stage 2 规划（含 Vitest 路由）与 Top-24 省略排序的 `render_embedded_view` 复用 SGR 清理、布局压紧、诊断/失败锚点保护与常规进度折叠，在首行前置纯 ASCII 标记 `[Build log reduced; <recovery_instruction>]`；整个原始字段值仅写入 1 条 Stash 记录，单次 `retrieve` 即可逐字节还原原始日志。
3. **Tabular（CSV/TSV 表格）**：非错误状态下包含换行且通过 `TabularCompressor::detect`、同时剥离前导 BOM 并折叠连续空行后的未引号字符下界与渲染后长度均不超过有效字符串上限时，调用 `TabularCompressor` 去除冗余引号与归一化行尾，前置 `[Tabular data compacted; <recovery_instruction>]` 并整值写入 1 条 Stash 记录；扣除首行和 JSON 转义后净省不足 16 个估算 Token 或超出外层字符串上限时在写 Stash 前零开销跳过。
4. **HTML 片段或文档**：HTML 转写开启、非错误状态且来源不是 `file_read`，并以受支持的 HTML5 或 SVG 标签、注释或
`<!doctype html` 开头并以 `>` 结尾时，交给 `HtmlExtractor` 的片段模式。文档类型名和
元素名都可由 `>` 或 ASCII 空白字符（含换页符）终止。只有元素名还可由 `/` 终止。
片段模式与页面模式共用同一 `Renderer`，通过 `FragmentPlan`（`html/fragment/plan.rs`）
对整段 HTML 做四分类规划，不选择主内容根，只移除纯外观 `<style>` 与注释并在首行计数：
富文本子树转写为 Markdown；携带 `data-*`、`aria-*`、非表现性 `role`、`cite`、被引用 `id` 的容器及 `nav`、
`header`、`footer`、`aside` 等框架容器保留外层 HTML 起止标签（`Shell`）并递归压缩内部富文
本；无法用 GFM 表达的表格与编号或状态会漂移的列表在含可压缩富文本时保留成套 HTML 表格/列
表壳，否则原样保留（非结构型 `Shell` 在起止标签与内部正文之间插入空行以结束 CommonMark
type-6 HTML block，使下游渲染器能继续解析壳内 Markdown；`table`/`tbody`/`tr`、`ul`/`ol`、
`dl` 等结构型 `Shell` 用单个 `\n` 连接子节点以维持父子标签结构，壳内 Markdown 解析依赖各
非原样保留的单元格或列表项自身提供空行边界，直接落入结构型壳内的行内子节点仍处于 HTML
block 中）；`<svg>`（保留 `xlink:href` 等前缀属性，去除根上纯外观 `style`/`class` 与纯外
观 `<style>`）、
合法 JSON 数据块（不带 `src` 的 `<script type="application/json">` 与
`application/ld+json`）、表单控件与状态、`del`/`ins`/`s`/`sub`/`sup`/`time`/`data`、行内
`line-through`/`sub`/`super`/`white-space`、不含函数调用的 `list-style`、含文字的
`aria-hidden` 及 `javascript:`/`data:`
链接和图片作为紧凑 HTML 原地保留（`Verbatim`）。零值 `text-indent` 作为纯外观样式移除；
未分类的行内 CSS 声明连同其元素、原始 `style` 属性和完整子树保留为 HTML，其他独立子树
继续压缩。非零缩进、逻辑尺寸、定位、网格位置、计数器和动画等已知可见性或跨元素效果仍整值回退。
样式表中未识别的声明同样整值回退，因为当前不匹配选择器，无法定位到局部元素。
全局风险——可执行或外部 `<script>`、行内 `on*` 事件属性、`javascript:`/`data:` 表单提交
地址、`<template>`、`iframe`/`object`/`embed`、MathML、未知或自定义元素、`<base>`、`<link>`、非
纯外观 `<meta>`、折叠或分组 `details`、`hidden` 属性、HTML 或 SVG `<style>` 中超出纯外观白
名单的规则、带 `url()` 等函数的 `list-style*`、零尺寸隐藏替换图片、
非零 `order`、`flex-basis: 0` 裁切、符号字体、负或过宽字间距、无法判读的转义/厂商前缀/自定
义属性/`var()`，或文字在屏幕上难以看清（`html/fragment/legibility.rs` 沿行内样式、表现属
性、`<style>` 和浏览器默认样式推算每段可见文字的颜色、背景、字号与行高，跳过 `<script>`、
`<style>` 及 SVG 定义/元数据节点，并为表单控件补充 UA 白底黑字默认值；对比度低于 1.5、位于
背景图片或渐变之上、字号小于 6px、行距小于字号一半、文字可能溢出的固定宽高、超过 8px 的行
内上下内边距/边框或设粗细的装饰线，或超过 65,536 次不同颜色对比较时拒绝），以及无任何子树
转换为 Markdown，或任何可见文字、保留标签与链接/图片目标未按源码顺序和分词边界出现在视图中
时，整值原样保留。表格的第一个 `thead` 与 `tfoot` 按浏览器位置分别输出在最前和最后，页面模
式同样如此。源中以空白、`br`、块级元素、表格单元、按钮或 flex/`inline-block` 子项分开的相邻
文字，视图中也必须以空白分开，因此任何渲染路径把 `a<br>b` 拼成 `ab` 都会被拒绝；`pre` 与行
内代码中的 `br` 和块级元素按换行渲染。每个叶节点改写值在 JSON 转义形式下（含首行与恢复指令）须至
少节省 16 个估算 Token，直接基于内容摘要计算 24 位恢复 Key 单次渲染，并在内存中通过全部外层字符上限与严格变小门禁校验后才在顶层对最终采纳的叶节点写入 Stash；`< 256` 字符在哈希前 O(1) 短路，定长 BLAKE3 摘要缓存置于领域嗅探之前并有界记忆无候选/低收益负结果（上限 1024 条），同一值最多嗅探、渲染与写入一次，各候选共享结果。改写值替换原字符串，字段名、类型、数字字面量和记录关联不变，原值可通过该值中的
恢复指令逐字节取回。工作量按文档限定：值不超过 256 KiB、深度不超过 32（序列化 JSON 内部嵌套深度一并计入）、最多解析 128 个值和
2 MiB。Bounded 候选中视图超过字符串上限的值改为普通截断。所有候选的 Stash 写入按发生顺序交
给 Runtime Ledger，未出现在最终输出中的写入在 Commit 时删除，拒绝时回滚。响应内容类型为 `json`，操作按实际命中的嵌入叶域单射映射为既有的 `html_extraction`、`build_log_reduction` 与 `tabular_compaction`，不新增 Protocol v2 Wire 枚举。

Diff、HTML 与 Browser Snapshot 领域要求至少节省 16 个 Token 才采用结果，其他领域至少 1 个，且全部采用结果须同时满足 UTF-8 字节数、字符数与估算 Token 三项严格递减。
Diff、HTML 与 Browser Snapshot 没有可用 Stash 或宿主未声明恢复能力（例如裸 `tokenless` 不在
Shell `PATH` 中）时，即使已开启环境变量也原文透传。
纯路径列表至少包含三条 POSIX 路径，统一使用 LF 或 CRLF。固定英文说明后接紧凑 JSON，
字段为 `base`、`paths`、`line_ending`、`trailing_newline`；将 `base` 与每个解码后的路径项
拼接，按 `line_ending` 连接，仅当 `trailing_newline` 为 true 时追加该行尾，即可逐字节还原。
全部路径、顺序、重复项均保留。空行、混合输出、NUL 分隔或歧义格式透传；完整视图的字节数
和估算 Token 均减少才采用。检测器只采样完整行，压缩器仍验证全部输入。

当宿主声明 `post_tool_replacement` 允许原生路径（默认 `full_retrievable` 或针对预览/搜索的 `lossless_only`）时，PreTool 让包含已识别原生 `find`、`grep`、`rg` 调用的整条命令跳过 RTK（声明 `none` 时恢复 RTK 改写兜底），包括复合命令及 RTK 内置透明前缀：
`env`（含 `-u`/`--unset`/`-C`/`--chdir`/`-S`/`--split-string`/`-P`、`--` 及 `-vS`/`-iS`/`-vC` 等短选项簇；`-S` 按 GNU 引号/转义/注释与 `\c`/`\_` 拆分，不做 `${VARNAME}` 变量求值）、`command`、`exec`、`noglob`、`nocorrect`、`builtin`、`timeout`、`time`、`nice`、`nohup`
和 `uv run`；支持嵌套及反斜杠换行续行，进程 Wrapper 的未知参数会停止识别。
不读取自定义 `hooks.transparent_prefixes`，这些前缀中的调用仍可能被 RTK 改写。
关闭搜索路径共享只停止后置压缩，仍保留原生搜索和 `find` 的完整输出；混合或不支持的输出因此可能不压缩。
同一 PreTool 保护也覆盖原生 `head`、`tail` 的所有参数：只要识别到其中一个调用，
整条命令（含 Pipeline、复合命令）就跳过改写。RTK 的 `read --max-lines` 使用结构截断，
可能遗漏 `head` 请求行范围内的函数体；`tail` 按相同原生执行策略保留。显式 `rtk` 调用不受此规则保护。
该规则只控制 PreTool，适用的 PostTool 压缩和文件读取策略不变。
其余 ContentType（如 `stack_trace`、`plain_text`）透传。
Claude Code 2.1.121 及以上版本、Qoder CLI、OpenCode 和 Cosh-NG 能替换实时结果；同时裸
`tokenless` 可从 Shell `PATH` 解析时，其 PostTool 请求才声明恢复可用。缩减或截断结果中的
Marker 会提示模型通过已有 Shell Tool 执行
`tokenless retrieve`。Common Hook 只把成功执行、参数为有效 Hash 或规范 Marker 的单条命令
识别为 Retrieve，其输出由 Core 原样旁路。旧 copilot-shell 及不能替换结果的宿主继续只接受
无损候选。BeforeModel Schema 仍使用独立的 Marker 授权恢复能力。实际 Pipeline、Stash 或 RTK
操作错误由 CLI 以退出码 1 返回，Hook 在进程边界上 fail-open。Common PreTool Hook 通过
Protocol v2 调用 Core，由 Core
执行 RTK；Adapter 按 Tool Call ID 暂存 `output_optimization: "rtk"`，并在对应 PostTool 调用中
消费该状态，由 Core 根据执行回执仲裁。Common Hook 对 RTK 输出已声明 `recovery: none`，
即使确认输出未变，回退也仅接受无损候选。缺少稳定 Tool Call ID 时保持原命令不变；宿主未发送
PostTool 事件时遗留的状态会在后续 PreTool 调用中按 24 小时 TTL 和 1024 个文件上限清理。

Adapter 按宿主信封选择交给 Core 的文本。结构化 Shell 包装中的 `stdout` 或 `stderr` 字符串达到长度
下限（通常 200 字符，Cosh-NG 旧结构化信封为 2000）后才进入文本路由。以下文本槽不受该下限约束，短输出
同样交给 Core：Claude Code Bash 在 `stderr` 为空字符串且 `stdout` 非空时选择 `stdout`，两者都为空时仍按
信封路由；Qoder 原生 Bash 只在干净 completed 且 `stderr` 为空、无辅助/失败字段时选择字符串 `stdout`（包括空值，见路径 4）；Cosh-NG 的 Shell 文本带宿主框架
（捕获不完整时的状态行、`[stderr]` 段、输出截断提示，以及截断提示后的保留或未保留输出行）时按框架拆分，
只把主流交给 Core，并在替换值中原样恢复框架。行尾 `[exit code: N]` 只在 `run_command` 中属于框架；`shell`
仅在捕获不完整时打印退出状态行。`[stderr]` 段从最后一个 `\n[stderr]\n` 标记开始：stdout 自己打印该标记时，主流在
最后一个标记处结束，其余原文保留在 stderr 位置。拆出的流是命令自己的输出，即使能解析为带 `stdout`、
`stderr`、`exit_code` 键的 JSON，也按文本处理，不当宿主信封读取；宿主打印的退出状态行作为 `exit_code`
透传，宿主没有打印时不上报。

**TOON 效果**：对结构化/表格数据可额外节省 30-60%，整体压缩效果 = 响应压缩节省 + TOON 语法消除。例如：原始 JSON 4480 字节，经响应压缩至 625 字节（~86%），再经 TOON 编码进一步缩减。实测表格数据（`[{"id":...}]`）可达到 44% 的 TOON 单独节省。自 toon-format 0.7.0（TOON spec v4.4）起，嵌套 Record 数组与按 ID 建键的对象映射也进入可节省范围，编码形式与版本兼容性见 §9.4。

### 路径 3：Hermes Agent 插件（`transform_tool_result` hook）

```
默认关闭 pre_tool_call RTK（设置 TOKENLESS_HERMES_PRETOOL_RTK=1 时向 Core 发送 Shell 参数并阻止建议重试）
   ↓
工具执行完成并触发 transform_tool_result
   ↓
Adapter 映射 Status、Content Origin、exit_code 和 RTK Wrapper 事实
   ↓
tokenless compress 执行 PostTool 路由与内容域 Pipeline（含可替换失败输出压缩）
   ↓
Core 返回 Applied / Tool Error / Passthrough 等 Disposition
   ↓
Adapter 替换 Applied 输出；其他结果原样透传
```

Hermes Adapter 不再持有 200 字符门禁、JSON 检测、截断阈值、TOON 选择或最终大小仲裁。
当 Shell 失败结果携带非空 `output` 且不存在独立 `error` 字段时，Hermes Adapter 同样提取并
透传 `exit_code`（带 `recovery` 能力），让 Core 对大体积诊断日志执行结构化
压缩（环境错误归因已下线，不会附加 `[tokenless:env]`）。
缩减结果中的 Marker 会提示 Hermes 通过已有 Shell Tool 执行 `tokenless retrieve`；Adapter
根据 `transform_tool_result` 收到的实际 `args.command` 识别成功的单条恢复命令，并让结果绕过
二次压缩。为兼容只支持 Block 的 Hermes 版本，PreTool RTK 仍默认关闭且仅以 opt-in 方式提供
阻止后重试兼容模式，Adapter 不要求 `pre_tool_call modify`。

### 路径 4：Qoder CLI 插件（`PostToolUse` hook）

Qoder 通过原生插件目录 `hooks/hooks.json` 加载 hook，并在运行时展开 `${QODER_PLUGIN_ROOT}`。插件内的 `hooks/run-hook.sh` 再从 ANOLISA adapter 目录定位共享的 `compress_response_hook.py`，无需改写 `~/.qoder/settings.json` 或将机器相关绝对路径写入插件缓存。

Qoder CLI 支持对任意工具使用 `hookSpecificOutput.updatedToolOutput`，因此压缩结果会**替换**原始工具输出，`additionalContext` 仅在显式提供时传递追加上下文（环境错误归因已下线），且响应不再携带 `suppressOutput`（避免 `qodercli` / `qoderclicn` 将 `returnDisplay` 覆盖为 `[Output suppressed by hook]`）。原生 Bash 仅选择字符串 `stdout`（包括较短或为空的值），并仅在 `kind` 缺失或为 `"completed"`、`stderr` 为空且不存在 `returnCodeInterpretation`、`staleReadFileStateHint`、`persistedOutput`、`persistedOutputPath`、`persistedOutputSize`、`backgroundTaskId`、`errorMessage`、`signal`、`error`、`interrupted`、`timedOut`、`isError`、`isImage` 或多模态内容块时回填原对象，因为 `qodercli` 对对象形式的 `updatedToolOutput` 只提取 `stdout`，而 CodeMode 要求 `toolUseResult` 保持 completed 对象；不满足条件时保持透传。`PowerShell` 将符合条件的输出渲染为纯文本（`stdout:`、`stderr:` 与可选 `returnCodeInterpretation`），对非零退出码（与 `result_utils.extract_exit_code` 同源）、`errorMessage`、`staleReadFileStateHint`、后台任务或已落盘/异常状态保持透传。懒加载 `mcp_call` 优先通过 `mcp_context`（其次 `tool_input.toolName`）解析真实工具名并统一保留 `mcp__` 命名空间前缀以维持 `api_response` 路由，仅含遥测字段的 `mcp_list`/`mcp_get`/`mcp_call` 回调直接跳过；含多模态块的 MCP 结果原样透传，纯文本 MCP 内容块数组在将裸字符串省略提示包装为文本块后直接返回原始 JSON 数组，其余通用结构化对象仍序列化为 JSON 字符串。字符串响应可使用更小的 TOON 文本。Marker 中的 `tokenless retrieve` 命令可以通过已有 Shell Tool 执行，成功结果原样旁路。其他不支持输出替换的 agent 才使用 `additionalContext` 回退。

这也意味着原生 Bash 对象中的独立 `stderr` 字段不再压缩或生成检索标记；Hook 返回 `{}`
表示不替换工具结果，不表示给模型返回空文本。Qoder 1.1.78 的真实 Bash 探针中，进程的
stdout/stderr 合并进入 `tool_response.stdout`，`tool_response.stderr` 为空：

| 实际命令 | 原生结果 | 下一次模型请求中的工具文本 |
| --- | --- | --- |
| `printf 'RAW_STDERR\n' >&2` | `stdout="RAW_STDERR"`，`stderr=""` | `RAW_STDERR` |
| `printf 'RAW_STDERR_FAILURE\n' >&2; exit 7` | `stdout="RAW_STDERR_FAILURE"`，`stderr=""`，`exitCode=7` | `Exit code 7` 加原始错误文本 |
| GCC 编译引用未定义符号的 C 文件 | `stdout` 含完整编译诊断，`stderr=""`，`exitCode=1` | `Exit code 1` 加完整编译诊断 |

这些探针使用真实 Qoder CLI 和本地模型端点捕获后续请求，没有付费模型调用。两个失败命令
均未调用 `PostToolUse`。成功命令中，只修改对象的 `stderr` 不改变模型文本；修改 `stdout`
则会替换模型文本。以上是该版本的观测结果，不把手工构造的分离 stderr 信封当作原生载荷。

### 路径 5：Claude Code 插件（`PostToolUse` hook）

通过 `run-hook.sh` 调度器定位共享 hook 脚本，调用 `compress_response_hook.py`。Claude Code 复制插件到版本化缓存目录，因此 `run-hook.sh` 通过 FHS 路径查找共享 hook。

与其他 agent 不同，Claude Code 的 `additionalContext` 是**追加式**的（模型会同时看到原始工具结果和注入内容），因此压缩结果通过 `hookSpecificOutput.updatedToolOutput`（Claude Code >= 2.1.121）**替换**模型可见的工具结果，`additionalContext` 仅保留显式追加信息（环境错误归因已下线）。替换时会回填被压缩剥离的空 schema 字段（如 Bash 的 `stderr`/`interrupted`/`isImage`），保持内置工具输出结构不变；Bash 信封的 `stderr` 为空字符串且 `stdout` 非空时直接选择 `stdout` 文本槽，不限长度，此时信封只有这一个流，`stdout` 也为空时按原信封路由；结构化响应不做 TOON 编码（TOON 为文本格式，会破坏 schema）。Marker 中的 `tokenless retrieve` 命令可以通过 Bash 执行，成功结果原样旁路。旧版本 Claude Code（< 2.1.121）或版本无法探测时 fail-open：直接透传原始结果，不注入重复内容。版本探测结果缓存于 `~/.tokenless/.claude-version`（0600 权限、拒绝符号链接，与其他 hook 状态文件一致），缓存键为 claude 二进制的路径+mtime+大小，升级 Claude Code 后自动失效重探，避免每次 PostToolUse 都启动 node CLI。

### 路径 6：Codex 插件（`PostToolUse` hook）

Codex 的 PostToolUse 不能替换或抑制原始输出。通过 `additionalContext` 追加压缩内容
会同时保留原文，增加模型首轮可见 Payload，因此 Codex Adapter 不运行响应压缩或
TOON；独立脚本 `response-diagnostics` 也已随 `[tokenless:env]` 环境诊断下线改为静默透传。支持的 Shell
命令由 PreToolUse Hook 通过 RTK 在执行前重写（向 Core 申报 `post_tool_replacement: "none"`），工具从源头产生更小的输出。

### 路径 7：DeepSeek Harness 插件（`tools/post-execute`）

DSH 默认关闭 `tools/pre-execute` RTK 重试建议（设置 `rtkEnabled: true` 可按需开启）。
PostTool 阶段，DSH 把可替换的单文本结果——以及非 `isError`、无 `signal`、非 `timedOut` 的
可替换结构化命令失败结果——连同 `exit_code` 和 `replace_output: true`
交给 PostTool Core（环境错误归因已下线）。成功的前台 Shell 结果若在结构化 `result.value` 中带有
`stdout` 与非空 `stderr`，且渲染文本以宿主为这两段流生成的框架（stdout，随后是 `[stderr]` 段）
开头，则只把较长的一段流交给 Core：长度相同时取 `stdout`，`stdout` 为空时即 `stderr`。替换值由压缩后的这段流、
另一段流和渲染文本其后的宿主内容（如 `[exit code: N]`）重新拼成，并且只在整体变短时采用。被截断的流
不交给 Core：`stdout` 被截断时整个结果提交渲染文本，较长的 `stderr` 被截断时同样如此；`stderr` 较短且被
截断时，`stdout` 照常交给 Core，`stderr` 连同它的截断提示原样保留。其余结果仍提交渲染文本。普通成功结果与可替换
结构化失败均声明恢复可用；Marker 中的
`tokenless retrieve` 由已有 Shell Tool 执行后，Adapter 从实际的
`exec.arguments.command` 识别成功的单条恢复命令，并把输出标记为 Retrieve Result，确保
恢复内容不会再次压缩。只有裸 `tokenless` 能从 Shell `PATH` 解析到 Adapter 为 Core 选中的
同一个可执行文件时才声明恢复可用。DSH 会
清除模型 Shell 继承的 `TOKENLESS_*` 环境变量，因此 Adapter 通过 `shellEnv` 发布受控的状态
目录及文件级数据库覆盖，并让 Core 使用相同路径；默认位置为会话工作区下的 `.tokenless`，
且用自忽略 `.gitignore` 防止数据库被暂存。启动 DSH 前设置、且 Shell 沙箱可以访问的绝对
`TOKENLESS_DATA_DIR`、`TOKENLESS_STATS_DB` 或 `TOKENLESS_STASH_DB` 可以覆盖默认路径。
错误、Interrupted、Denied 和不符合严格语法的命令不会伪装成 Retrieve。

### 路径 8：CLI 直接使用

```bash
# 从文件
tokenless compress-response -f response.json

# 从 stdin
cat response.json | tokenless compress-response

# 管道组合
curl -s https://api.example.com/data | tokenless compress-response
```

## 五、压缩前后示例

以下 JSON 以便于阅读的格式展示。截断示例说明未配置 Stash 时的 Bounded 候选；
最终是否采用还取决于完整候选的收益和调用路径的恢复要求。

### 示例 1 — 格式压紧，保留全部字段与空值

输入：
```json
{
  "status": "success",
  "data": { "name": "test", "count": 42 },
  "debug": { "request_id": "abc123", "timing": 0.05 },
  "trace": "GET /api/data 200 OK",
  "metadata": null,
  "tags": [],
  "extra": ""
}
```

输出：
```json
{"status":"success","data":{"name":"test","count":42},"debug":{"request_id":"abc123","timing":0.05},"trace":"GET /api/data 200 OK","metadata":null,"tags":[],"extra":""}
```

`debug`、`trace`、`metadata`、`tags`、`extra` 均保留；省去的是 JSON 的缩进和分隔空白。

### 示例 2 — 字符串截断（R1）

输入（`truncate_strings_at = 20` 为例）：
```json
"This is a very long string that should be truncated"
```

输出：
```json
"This is a very long … (truncated)"
```

默认阈值 4096 个 Unicode 字符，不会截断在多字节 UTF-8 字符中间。

### 示例 3 — 普通数组截断（R3）

输入（`truncate_arrays_at = 3`、`array_tail_preserve = 0` 为例）：
```json
[1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
```

输出：
```json
[1, 2, 3, "<... 7 more items truncated, not stashed>"]
```

默认阈值 32 个元素。默认同时保留末尾 8 个元素（`array_tail_preserve = 8`）：
截断时保留 head + tail，两者之间插入截断标记，中间被丢弃；若 head+tail
能覆盖整个数组，则不截断、不加标记。上例在默认配置下（3 + 8 ≥ 10）会
原样保留全部 10 个元素。

### 示例 4 — 深度截断（R7）

输入（`max_depth = 2` 为例）：
```json
{
  "level1": {
    "level2": {
      "level3": {
        "level4": "deep value"
      }
    }
  }
}
```

输出：
```json
{
  "level1": {
    "level2": {
      "level3": "<object truncated at depth 3>"
    }
  }
}
```

默认阈值 8 层。

### 示例 5 — 递归字符串截断，保留相邻空值（R1）

输入（`truncate_strings_at = 10` 为例）：
```json
{
  "outer": {
    "inner": {
      "long_text": "This is a very long text that should be truncated",
      "null_field": null,
      "number": 42
    }
  }
}
```

输出：
```json
{
  "outer": {
    "inner": {
      "long_text": "This is a ",
      "null_field": null,
      "number": 42
    }
  }
}
```

### 示例 6 — 小型数组保留全部字段（R3）

输入（`truncate_arrays_at = 2`、`array_tail_preserve = 0` 为例）：
```json
[
  {"id": 1, "debug": "remove me", "value": null},
  {"id": 2},
  {"id": 3},
  {"id": 4}
]
```

未配置 Stash 时生成的 Bounded 候选为：
```json
[
  {"id": 1, "debug": "remove me", "value": null},
  {"id": 2},
  "<... 2 more items truncated, not stashed>"
]
```

首个对象的 `debug` 和 `value: null` 保留。该候选比保留全部四项的 Compact JSON 更长，因此最终选择完整的 Compact JSON。少于 33 项，该数组不使用 Record Reduction。

### 示例 7 — Record Reduction（R2）

一个包含 64 个同 Shape Object 的数组，在可恢复路径中最多保留 32 条普通记录；如果第 31 条
含有 `status: "failed"` 或超过 `2σ` 的数值，它即使位于集合中间也会被保留。数组末尾会追加：

```text
32 of 64 records omitted. If needed, run in shell: tokenless retrieve HASH
```

对应 Stash Payload 是缩减前 64 条记录组成的完整 Compact JSON 数组。

`HASH` 代表输出中的完整 24 位 Hash。AgentScope 使用实际静态 Tool 名称，例如
`If needed, call tool tokenless_retrieve with hash_or_marker=HASH`，不要求 Shell。
Schema、字符串、深度、普通数组和 BuildLog 的省略提示使用同一恢复指令格式；只有省略说明
不同。历史 `<<tokenless:HASH>>` 仍可读取，但不再生成。只有完整恢复指令或历史 Marker 能进入
可见性授权集合，孤立 Hash 不能授权。恢复仅在需要时执行，额外开销应独立计入。

## 六、默认配置汇总

| `JsonCompressionConfig` 字段 | 默认值 | 含义 |
|------|-------|-------------|
| `truncate_strings_at` | 4096 | 最大 Unicode 字符数 |
| `truncate_arrays_at` | 32 | 保留的 head 元素数 |
| `array_tail_preserve` | 8 | 保留的 tail 元素数；0 表示仅保留 head |
| `max_depth` | 8 | 最大递归深度 |
| `add_truncation_marker` | true | 为截断内容生成有界标记 |

Rust 调用方应移除 `JsonCompressionConfig.drop_nulls`、`drop_empty_fields` 和
`JsonCompressionContext.preserve_top_level_shape` 的初始化项；这些字段已删除。
字段与空值保留适用于所有输出槽位，不再需要顶层恢复步骤。`json_cleanup` 操作标识继续保留，
表示紧凑序列化，也包括对封装对象或数组的 JSON 字符串信封解包一次。解包会改变顶层
类型，但保留内部 Payload 的值；该操作不代表删除字段。

## 七、Fail-Open 设计

所有集成路径均采用 fail-open 策略：

- **OpenClaw 插件**：Protocol v2 进程失败、非法响应或不能安全重建 Slot 时，Hook 不返回值 → 宿主交付的结果透传（不恢复宿主此前的截断）
- **进程内 Python 适配器**（AgentScope 1.x/2.x、QwenPaw）：工具完成后，Core 错误、无效 SDK 响应或不兼容 Wheel 导致 PostTool 压缩失败时，保留完整宿主响应，包括流式 Chunk、非文本 Block、Metadata 和结果状态；不交付部分压缩结果。取消操作等 `BaseException` 信号继续传播。AgentScope 的双语说明见 [English](../../../docs/developer-guide/en/sdk/tokenless/agentscope.md#completed-tool-results-on-compression-failure) / [中文](../../../docs/developer-guide/zh/sdk/tokenless/agentscope.md#压缩失败时保留已完成的工具结果)。
- **copilot-shell hook**：任何失败点（依赖缺失、压缩失败、输出为空）均 `exit 0` 且不输出 stdout → 原始结果透传
- **CLI**：错误输出到 stderr，调用方可检查退出码决定是否回退

## 八、关键文件路径

| 用途 | 文件路径 |
|------|--------|
| JSON 领域压缩器（JsonCompressor） | `crates/tokenless-compressors/src/json.rs` |
| Build Log 领域压缩器（BuildLogCompressor） | `crates/tokenless-compressors/src/build_log.rs` |
| Tabular 领域压缩器（TabularCompressor） | `crates/tokenless-compressors/src/tabular.rs` |
| Search Results 领域压缩器（SearchResultsCompressor） | `crates/tokenless-compressors/src/search_results.rs` |
| HTML 领域转写器（HtmlExtractor） | `crates/tokenless-compressors/src/html.rs` |
| Browser Snapshot 领域压缩器（BrowserSnapshotCompressor） | `crates/tokenless-compressors/src/browser_snapshot.rs`、`crates/tokenless-compressors/src/browser_snapshot/` |
| Browser Snapshot 内容检测 | `crates/tokenless-runtime/src/post_tool/content/browser_snapshot.rs` |
| Diff 上下文裁剪 | `crates/tokenless-compressors/src/vcs/diff.rs`、`crates/tokenless-compressors/src/vcs/diff/cost.rs` |
| VCS Status 领域压缩器（VcsStatusCompressor） | `crates/tokenless-compressors/src/vcs/status.rs` |
| VCS Status 内容检测 | `crates/tokenless-runtime/src/post_tool/content/vcs_status.rs` |
| VCS Log 领域压缩器（VcsLogCompressor） | `crates/tokenless-compressors/src/vcs/log.rs`、`crates/tokenless-compressors/src/vcs/log/parse.rs` |
| VCS Log 内容检测 | `crates/tokenless-runtime/src/post_tool/content/vcs_log.rs` |
| Mixed Content typed-region 识别与重建 | `crates/tokenless-runtime/src/post_tool/mixed.rs` |
| PostTool Pipeline 与最终仲裁 | `crates/tokenless-runtime/src/post_tool/` |
| Schema 压缩器（SchemaCompressor） | `crates/tokenless-schema/src/schema_compressor.rs` |
| 内容压缩公开 API | `crates/tokenless-compressors/src/lib.rs` |
| CLI 子命令 | `crates/tokenless-cli/src/main.rs` |
| 环境检查 | `crates/tokenless-cli/src/env_check.rs` |
| 统计记录器（SQLite WAL） | `crates/tokenless-stats/src/recorder.rs` |
| 统计记录类型及操作枚举 | `crates/tokenless-stats/src/record.rs` |
| OpenClaw 插件 | `adapters/tokenless/openclaw/index.ts` |
| OpenClaw 插件配置 | `adapters/tokenless/openclaw/openclaw.plugin.json` |
| copilot-shell hook（响应+TOON 流水线） | `adapters/tokenless/common/hooks/compress_response_hook.py` |
| Hermes 插件 | `adapters/tokenless/hermes/__init__.py` |
| Qoder 插件配置 | `adapters/tokenless/qoder/hooks/hooks.json` |
| Claude Code 插件 | `adapters/tokenless/claude-code/hooks/run-hook.sh` |
| Codex 响应诊断 Hook（已硬关闭） | `adapters/tokenless/codex/scripts/response-diagnostics` |
| TOON 编解码器（crates.io toon-format） | `toon-format` crate v0.7.0（TOON spec v4.4） |
| JSON 压缩测试 | `crates/tokenless-compressors/src/json/tests.rs` |
| Build Log 压缩测试与 Fixture | `crates/tokenless-compressors/src/build_log/tests.rs`、`crates/tokenless-compressors/tests/fixtures/build_logs/` |
| Browser Snapshot 压缩测试与 Fixture | `crates/tokenless-compressors/src/browser_snapshot/tests.rs`、`crates/tokenless-runtime/src/post_tool/pipeline/tests/browser_snapshot.rs`、`crates/tokenless-compressors/tests/fixtures/content/browser_*` |
| VCS Status 压缩与管线测试 | `crates/tokenless-compressors/tests/vcs_status.rs`、`crates/tokenless-runtime/src/post_tool/pipeline/tests/vcs_status.rs` |
| VCS Log 压缩与管线测试 | `crates/tokenless-compressors/tests/vcs_log.rs`、`crates/tokenless-runtime/src/post_tool/pipeline/tests/vcs_log.rs` |
| PostTool 集成测试 | `crates/tokenless-runtime/src/entry/tests.rs` |
| TOON spec v4.4 回归测试 | `benchmark/l1-compressor/tests/l1_toon_spec_v44.rs` |
| TOON E2E 测试 | `tests/test-toon-full.sh` |
| 全量测试套件 | `tests/run-all-tests.sh` |

## 九、TOON 压缩与统计验证

### 9.1 TOON 压缩 CLI

短于 500 字符的负载默认原样透传（与 Hook 层阈值一致）；示例中使用
`--min-toon-chars 0` 对短负载强制编码。透传和无收益场景会在 stdout 上
逐字节原样复现输入（不添加、不去除末尾换行符），脚本可直接比较
stdout 与输入来判断是否发生了编码。

```bash
# TOON 编码（JSON → 紧凑二进制文本格式）
echo '{"users":[{"id":1,"name":"Alice"}]}' | tokenless compress-toon --min-toon-chars 0

# TOON 解码（往返验证）
echo '{"name":"test","value":42}' | tokenless compress-toon --min-toon-chars 0 | tokenless decompress-toon

# 附带统计追踪（自动记录到 SQLite 数据库）
tokenless compress-toon -f data.json --agent-id my-agent --session-id sess-001
```

`tests/test-toon-full.sh` 把上面这套契约做成手动 E2E 校验（不是 make 目标）。它驱动
PATH 上的 `tokenless`，因此要求该二进制与本 checkout 同版本（`TOKENLESS_ALLOW_VERSION_SKEW=1`
可放行已安装的旧版本）。场景 1/2 只需要仓库树；场景 3 需要一个启用了 tokenless 插件的
OpenClaw、GNU `timeout`（coreutils，用于给每次模型调用限时），且必须显式设置
`TOKENLESS_TOON_FULL_LIVE=1` 才会真实调用模型。OpenClaw 的状态目录按
`OPENCLAW_STATE_DIR` → `OPENCLAW_HOME` → `~/.openclaw` 解析（与
`adapters/tokenless/openclaw/scripts/` 下的 install/detect 脚本一致），CLI 路径可用
`OPENCLAW_BIN` 覆盖。可选前置条件缺失记为 SKIP，不计入失败；但一旦设置了
`TOKENLESS_TOON_FULL_LIVE=1`，场景 3 的前置条件缺失会直接报错退出，不会以"全部跳过"
的姿态给出绿色结果。

`timeout` 约束的是**每一次** OpenClaw 调用，只读探测（`openclaw plugins list`）也不例外：
缺少 `timeout` 时脚本根本不会发起该调用，探测退化为只查磁盘上的
`<state-dir>/extensions/tokenless` 并在结论里注明"未查询 plugins list"；显式 live 运行则在
探测之前就报错退出，不会卡在探测里。live 模式下 session 查询失败、超时或返回不可解析的内容
一律计为 FAIL，只有"查询成功但没有可复用 session"才保留 SKIP——否则一次什么也没验证的 live
运行会显示 0 failures 并 exit 0。

场景 3 还有一条**既存限制**（早于本次改动，merge base 就存在）：3.1 断言的
`rtk-rewrite` / `schema-compression` / `response-compression` / `toon-compression`
并不是插件当前的输出，`adapters/tokenless/openclaw/index.ts` 打印的是 `pre-tool` /
`post-tool`，且仅在 verbose 开启时打印。重新推导这些断言需要一台启用了 tokenless 插件的
真实 OpenClaw 主机，因此暂按原样保留；脚本中对应位置已就地标注 KNOWN STALE。

```bash
PATH="src/tokenless/target/debug:$PATH" bash src/tokenless/tests/test-toon-full.sh
```

### 9.2 通过统计数据库验证压缩效果

Tokenless 自动将每次压缩操作记录到 `~/.tokenless/stats.db`（SQLite WAL 模式）。四种操作类型均被追踪：`compress-schema`、`compress-response`、`rewrite-command`、`compress-toon`。

```bash
# 查看统计状态
tokenless stats status

# 列出最近 20 条记录
tokenless stats list

# 查看某条记录的压缩前后文本对比
tokenless stats show <id>

# 查看汇总统计（按操作类型分组）
tokenless stats summary
```

统计启用条件：`TOKENLESS_STATS_ENABLED` 环境变量未设为 `0`/`false`，或通过 `tokenless stats enable` 启用。

> **SLS 日志记录（JSONL）**：除 SQLite 统计外，tokenless 默认还会将每次压缩以 SLS JSONL 记录写入 `/var/log/anolisa/sls/ops/tokenless.jsonl`（默认开启）。该文件由 **anolisa SLS 组件统一管理**，tokenless 不创建/删除，仅在文件存在时追加，不存在则跳过。开关字段 `~/.tokenless/config.json` 的 `sls_enabled`（默认 `true`），环境变量 `TOKENLESS_SLS_ENABLED` 优先；输出路径可用 `TOKENLESS_SLS_PATH` 覆盖（须位于 `/var/log/` 或 `/tmp/` 下）。仅记录度量，不含原文/敏感数据。详见 [Tokenless 效果度量 · SLS JSONL](../../../docs/user-guide/zh/tokenless/measuring-savings.md#sls-jsonl)。

### 9.3 压缩效果说明

| 数据类型 | 响应压缩 | 响应压缩+TOON | 说明 |
|---------|---------|--------------|------|
| 完整 JSON | 取决于格式空白 | 取决于所选表示 | 保留全部字段和空值；完整候选节省达到 15% 时直接采用 |
| 可恢复的 Record Array | 取决于记录数和重复度 | 取决于所选表示 | 未达到无损门槛时才缩减；关键记录可突破 32 条基础预算 |
| 简单扁平对象 | 可能无收益 | 取决于字段和值长度 | 两种表示都没有同时减少字符和估算 Token 时透传 |

Schema 压缩不经过本表的响应压缩或 TOON 流程。当前仓库参考 fixture 上的独立 Schema
压缩结果为 47.3%；该数字不是生产范围或任意 Schema
的保证值，实际结果取决于输入结构、description 长度和可移除字段。

### 9.4 TOON 编码形式与版本兼容性（spec v4.4）

Tokenless 静态链接 crates.io 的 `toon-format`，当前为 v0.7.0，实现 TOON spec v4.4。
0.5.0 → 0.7.0 改变了若干编码形式，其中两种新形式是本次升级的收益来源：

| 数据形状 | 0.5.0 输出 | 0.7.0 输出 |
| --- | --- | --- |
| 扁平 Record 数组 | `users[2]{id,name}:` + CSV 行 | 与 0.5.0 相同 |
| 嵌套 Record 数组 | 每条记录展开为缩进块，**大于**紧凑 JSON | `users[2]{id,profile{name,active}}:` + CSV 行 |
| 按 ID 建键的对象映射 | 每个条目展开为缩进块，**大于**紧凑 JSON | `users[2:]{name,active}:` + `键: 值,...` 行 |
| 空对象数组 `[{},{}]` | `items[2]{}:`（**任何版本都无法解码**） | `items[2]:` + 两个 `-` 空行 |
| 空数组 `[]` | `items[0]:` | `items: []` |
| 非 ASCII 键 | 不加引号 | 加引号（`"键名":`） |
| 无需引号的字符串数组元素 | 加引号 | 不加引号 |

嵌套与按 ID 建键两种形状在 0.5.0 下编码结果大于紧凑 JSON，永远通不过 `toon_candidate`
的尺寸门槛，实际退化为 JSON；0.7.0 下它们才真正参与竞争。

**精度限制未变**：TOON 仍无法承载 `1e-400`、`-0.0`、`1.0e3` 这类值，超出 `u64` 范围的整数
字面量也只以 serde_json 已解析成的 `f64` 形式保留。两条 TOON 入口都必须先证明数值保真，才允许
TOON 取代 JSON，但证明方式不同：PostTool JSON 域按 R8 全程携带扫描到的源字面量，直接入口只有
一份 plain `serde_json` 解析结果，字面量在能拿来比较之前就已经丢了，因此它还需要一道编码前的
文本扫描。两道校验都与 TOON 版本无关。

| 入口 | 保真校验 | 不过校验时 |
| --- | --- | --- |
| PostTool JSON 域（`compress-response` / 各 Adapter hook） | R8 的 `ExactValue` 携带源字面量，`toon_candidate()` 要求解码结果在结构、字符串、数值类型与精确十进制值上都与原文档一致 | 保留已压缩的精确 JSON 候选，数字按原拼写输出 |
| 直接 `compress-toon`（CLI、Python/Node SDK 共用 `tokenless-runtime` 的 `compress_toon()`） | 复用 JSON 域解析器确认每个对象内的成员名唯一、数字能精确保留，再对编码结果跑 `decode(encode(v)) == v` 往返校验 | 以 `passthrough` 逐字节原样输出输入 JSON，stderr 提示 `TOON cannot retain this JSON payload exactly` |

两个入口都会原样返回对象内含同名成员的 JSON，保留每次出现的值。

直接入口的闸门是本次升级补上的：0.5.0 下按 ID 建键与嵌套两种形状编不出比 JSON 更短的文本，
带这类数值的载荷根本进不了 TOON；0.7.0 让它们跨过尺寸门槛后，缺闸门就等于把 `1e-400` 静默
写成整数 `0`、把 `-0.0` 写成 `0`、把 `1e3` 写成整数 `1000`。
JSON 域的完整字面量保留已由 R8 落地，与本节互补：R8 保证 JSON 输出保真，这里的闸门保证 TOON
只在自己也保真时才被采纳。

**版本兼容性**：`toon-format` 随二进制静态链接，同一个 `tokenless` 进程内编码与解码始终同版本，
PostTool 自动压缩路径不存在混版问题。混版只出现在 `compress-toon` 的输出被保存后交给另一版本的
`decompress-toon` 时，实测结论如下：

| 方向 | 结果 |
| --- | --- |
| 0.7.0 解码 0.5.0 产出的文档 | 上表中**除 `[{},{}]` 以外**的形状均可解码，且语义与原文档一致 |
| 0.5.0 解码 0.7.0 产出的文档 | 扁平数组、标量、非 ASCII 键与点号键可解码；**嵌套字段组与按键表格两种新头部被拒绝**（`Expected delimiter or '}', found LeftBrace` / `Expected ']', found Colon`） |

**`[{},{}]` 是上表的例外，且升级不会修好它**：0.5.0 把空对象数组编码成 `items[2]{}:`，
0.7.0 的解码器对这份文本仍报 `Empty field name in field list`（本 PR 新增的
`legacy_empty_field_list_document_is_still_rejected` 把这一行为锁进回归测试）。0.7.0 修的是
**编码侧**——它现在产出 `items[2]:` + 两个 `-` 空行，可被两个版本解码；升级前由 0.5.0 落盘的
`items[2]{}:` 属于任何版本都读不回来的文本，依赖旧留存文本的下游必须按解码失败处理，不能假设
"旧版留存文本都可恢复"。

因此**回滚含义是单向的**：把二进制退回 0.5.0 基线后，此前由 0.7.0 生成并留存到外部的
嵌套/按键 TOON 文本将无法解码。Tokenless 自身不回读解码 TOON 文本——Stash 保存的是被裁剪掉的
原始 JSON，统计库中的 after 文本只用于计量——所以常规回滚不受影响；只有把 `compress-toon`
输出落盘并在回滚后再解码的下游流程需要提前处理。
`benchmark/l1-compressor/tests/l1_toon_spec_v44.rs` 以升级前实测捕获的 0.5.0 文档为固定样本，
把"新版本必须仍能读旧文档"与"新头部语法不得漂移"两条约束锁进回归测试。

**Adapter / Hook 契约**：各 Adapter 声明的是 `compress-toon` 能力名，不绑定 TOON spec 版本，
本次升级无需修改任何 manifest 或 hook 脚本。Common Hook 的 Protocol v2 golden 中
`post_tool/bash_array_truncation/cosh-ng` 一项随编码形式变化重新基线化：字符串数组元素不再加
引号，输出由 4808 字符降至 4536 字符，解码后的 JSON 与旧 golden 完全一致。

**编码开销**：spec v4.4 的编码器要先读完整个子树才能选定形式，因此 100 行均匀表格的编码耗时
上升约 13%、嵌套形状约 9%；解码全面变快，仓库参考响应 fixture 的编码 + 解码往返耗时下降约 25%。
详见 §9.3 与 `benchmark/l1-compressor`（`cargo bench --bench l1_toon_latency`）。
