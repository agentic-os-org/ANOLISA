# RTK Hook 接入位置评估

[English](rtk-hook-placement.md)

## 目的

记录"把 RTK 从 PreTool 命令重写迁移到 PostTool 输出过滤"的评估结论，并发布在重写仍是唯一交付方式期间、
宿主风险分类器需要遵守的包装形态契约。

Tokenless 在 PreTool hook 中接入 RTK：Core 先在进程内向内置的 RTK 库询问模型 shell 命令的 RTK 形态，
再为其套上带归属信息的包装（`crates/tokenless-runtime/src/entry.rs` 中的
`pre_tool_with_rewriter` 与 `anchor_rtk_prefix_with_outcomes`）。因此，在 PreTool hook 之后才做命令风险分类的宿主看到的是

```
env TOKENLESS_AGENT_ID=… TOKENLESS_SESSION_ID=… TOKENLESS_TOOL_USE_ID=… TOKENLESS_DATA_DIR=… /usr/bin/tokenless rtk <payload>
```

而不是模型真正请求的命令。这个耦合已经让一个宿主失去只读命令免审批能力（#3415），
修复方式是在该宿主内部维护一张私有识别表（#3436），随后又通过把重写改为显式开启来缩小影响面（#3432）。
三者都没有消除耦合本身：任何带风险判定、审批或审计链路的宿主，仍然要识别 tokenless 的内部命令形态，
并且仍然要自行判断哪些 `TOKENLESS_*` 赋值可以忽略。

## 待评估的问题

RTK 能否迁移到 PostTool —— 原始命令原样执行，由 hook 在结果返回模型前完成压缩 ——
从而让任何宿主都不再需要识别包装形态？

**结论：不能作为替代方案。** Post-tool 过滤在无法替换实时工具输出的宿主上会损失全部 RTK 收益，
在宿主声明完整 PostTool 替换能力时、Tokenless 当前真正重写的 21 条命令中只有 9 条存在 pipe 过滤器，在不知道命令请求了什么的情况下做固定策略过滤，
自身不记录任何统计 —— Core 可以为事后过滤器记账，但只能记成一次普通的输出压缩，
永远记不出 RTK 今天写入的那对"重写前命令 / 重写后命令" —— 并且在其能覆盖的族上与原生 PostTool Pipeline 重复。
因此改为采用下文的包装形态契约；"审批后再重写"是唯一在结构上完整的方案，单独跟踪。

## RTK 当前的接入方式

三个事实构成评估前提。

1. **PreTool 掌握命令。** RTK 以库的形式链接进来（`third_party/rtk`），因此重写是一次进程内调用，
   返回 `RewriteOutcome`：`Allow` 与 `Ask` 表示"重写"（`Ask` 保留重写结果、把确认交给宿主），
   `Deny` 与 `Passthrough` 表示"保持原样"。
   重写时 Core 替换工具参数，所以包装形态既是 shell 实际执行的内容，也是后续分类器看到的内容。
2. **PostTool 掌握输出，且 RTK 输出绕过它。** Adapter 按 Tool Call 记录
   `output_optimization: "rtk"`（`mark_rtk_optimized`），PostTool hook 消费该标记
   （`consume_output_optimization`）—— 二者位于
   `adapters/tokenless/common/hooks/hook_utils.py:463,469`，由
   `hook_runtime.py:105,126` 接线 —— 因此 RTK 产出的结果不会被二次压缩。
3. **原生归属是按领域、按宿主决定的，不是一张固定清单。**
   PreTool 在询问 RTK 之前先调用 `keeps_command_native_for_tool`
   （`entry.rs:418`，定义在 `:536`）：它把每个 shell segment 归类到某个
   `CommandDomain`（`entry.rs:837`，分类函数在 `:847`）——
   `SourcePreview`（`head`、`tail`）、`Search`（`grep`、`rg`、`find`）、
   `BuildTest`（`cargo build|check|clippy|install|test`、`pytest`、
   `python -m pytest`、`npm|pnpm` 的 build/test/jest 脚本、`npx|pnpx jest`、
   `jest`、`go build|test|vet`、`make|gmake`）、`Vcs`（`git`、`diff`、`gt`、
   `yadm`）、`Lint`（`eslint`、`biome`、`ruff`、`pylint`、`mypy`、
   `golangci-lint`、`tsc`、`prettier`、`black`、`rubocop`、`phpstan`、
   `sqlfluff`、`oxlint`）、`CloudNet`（`gh`、`glab`、`docker`、`kubectl`、`oc`、
   `aws`、`curl`、`wget`、`psql`、`helm`、`terraform`）以及 `Other` ——
   当宿主与该领域的灰度模式都认为原生 Pipeline 能服务它时，就保持原生。
   决定结果有三个输入：

   - 宿主声明的 `post_tool_replacement` 能力
     （`PostToolReplacementCapability`：`full_retrievable`、`lossless_only`、
     `none`；Protocol 默认值是 `full_retrievable`，
     见 `tokenless-protocol/src/lib.rs:267`）；
   - 来自 `~/.tokenless/config.json` 的按领域 `RtkRolloutConfig`
     （`tokenless-stats/src/config.rs:62`）：每个领域取 `pretool_rtk` 或
     `posttool_native`，出厂默认为 `search` 与 `build_test` → `posttool_native`，
     `vcs`、`lint`、`cloud_net` → `pretool_rtk`；
   - 运维配置的命令排除清单，它的优先级最高。

   声明 `none` 的宿主一条命令都不会被保留为原生：既然没有实时替换能力，
   事后的节省无处落地，因此凡是 RTK 能服务的命令都会被重写。
   `SourcePreview` 在两种"可替换"能力下都保持原生，因为 RTK 的
   `--max-lines` 智能截断会丢掉命令本来要求的那个窗口内的行。
   附录表 2b 用同一组探测命令测量了三种能力级别。

## 路线 A —— 把 RTK 迁到 PostTool（`rtk pipe`）

RTK 确实提供事后模式：`rtk pipe [-f <filter>]` 读取 stdin，应用一个具名过滤器并输出结果。
以下六项发现决定了该路线的结论。代码事实均取自 `packaging/build/setup-rtk.sh` 固定的 RTK v0.49.0。

### A1. 只有部分宿主能替换实时工具输出

PreTool 重写只需要一种能力 —— 替换参数 —— 所有带 `rewrite` hook 的宿主都具备。
PostTool 压缩则要求宿主能替换模型可见的结果：

宿主在 PreTool 请求里向 Core 声明的能力（`capabilities.post_tool_replacement`）
正是上面那个判定所消费的输入，因此本表按这一口径描述。
`full_retrievable` / `lossless_only` 表示取值取决于该 Session 是否有可用的恢复入口。

| 宿主 | 声明的 `post_tool_replacement` | 机制 |
|------|-------------------------------|------|
| Cosh-NG | `full_retrievable` / `lossless_only`；无法探测到运行时时为 `none` | `hookSpecificOutput.updatedToolResponse`（`cosh-ng/hook_adapter.py:64`） |
| Claude Code ≥ 2.1.121 | `full_retrievable` / `lossless_only` | `hookSpecificOutput.updatedToolOutput`；门禁见 `claude-code/hook_adapter.py:27,85,93` |
| Claude Code < 2.1.121 | `none` | 版本门禁 fail-closed，压缩关闭 |
| Qoder CLI | `full_retrievable` / `lossless_only` | `updatedToolOutput` 字符串槽位（`qoder/hook_adapter.py:28,74`） |
| OpenCode | `full_retrievable` / `lossless_only` | Adapter 映射到 `tool.execute.after`（`opencode/hook_adapter.py:25`） |
| QwenWork | `full_retrievable` / `lossless_only` | 对主要 shell 流使用 `updatedToolOutput`；多模态结果不可替换（`qwenwork/hook_adapter.py:229,412`） |
| Hermes | 未声明该字段 —— 走 Protocol 默认 `full_retrievable` | `transform_tool_result`（`hermes/__init__.py:132`） |
| QwenPaw | 未声明该字段 —— 走 Protocol 默认 `full_retrievable` | 插件声明 `replace_output`（`qwenpaw/plugin.py:133,399`） |
| DSH | 部分支持 | `tools/post-execute`，仅一种可替换内容形态 |
| OpenClaw | `full_retrievable` / `lossless_only`；PostTool 未生效时为 `none` | `registerAgentToolResultMiddleware`（`openclaw/index.ts:605,656,744`） |
| Codex | **`none`** | `PostToolUse` 拒绝抑制与替换输出（`codex/hook_adapter.py:26`） |
| Copilot Shell | **`none`** | 共享 hook，无可替换槽位（`copilot-shell/hook_adapter.py:25`） |
| Qwen Code | **`none`** | 共享 hook，无可替换槽位（`qwencode/hook_adapter.py:25`） |
| 未识别宿主（`unknown`） | **`none`** | 共享 hook 兜底（`unknown/hook_adapter.py:25`） |


Codex 明确写出了这一约束（`adapters/tokenless/codex/README.md`）：其 PostToolUse 不能抑制或替换输出，
追加式注入会让原结果留在原地并放大 prompt —— 所以该 adapter 只提供 `rewrite` 加追加式
`response-diagnostics`。Copilot Shell、Qwen Code 与通用兜底 `unknown` 都走共享 post-tool hook，
各自声明 `can_replace = False` 并给出一致的 `post_tool_replacement` = `none`
（`adapters/tokenless/qwencode/hook_adapter.py:25,99`、
`copilot-shell/hook_adapter.py:25,95`、`unknown/hook_adapter.py:25,95`）；
共享入口 `common/hooks/compress_response_hook.py` 现在只是
`hook_entry.py` / `hook_runtime.py` 之上的兼容壳，
读取各宿主声明的位置在 `hook_runtime.py:77–89`。

OpenClaw 属于"有条件支持"而不是"不支持"；本文早前的版本把它写成只改 transcript，
adapter 此后已经发生变化：它不再注册 `tool_result_persist`，而是注册
`api.registerAgentToolResultMiddleware`（`adapters/tokenless/openclaw/index.ts:656`），
并返回替换后的结果（`:744`），由宿主放进同一轮模型请求
（[响应压缩](../response-compression.md) 路径 1）；它声明的能力也由自身状态推导：
PostTool 未生效时为 `none`，否则在具备恢复工具的 Session 上是 `full_retrievable`、
其余是 `lossless_only`（`:605`）。要让声明不是 `none`，三个条件必须同时成立：
OpenClaw 2026.6.6 或更新版本提供该 middleware API、插件的 PostTool 处于开启状态、
且结果内容是单个 Text Block —— 结构化、Media 与多 Block 结果原样透传。
API 缺失或注册抛错时，Adapter 会告警并关闭 PostTool，PreTool 继续重写
（`:392`、`:400`、`:757`）。不含上游提交 `2f620b970a04` 的宿主还会在回调执行前
把文本裁剪到 100 000 个 UTF-16 Code Unit，因此在这种宿主上事后过滤只能压缩幸存者。

所以"post-tool RTK 省下的 token 恰好为零、而 pre-tool 重写仍然有效"的宿主是：
Codex、Copilot Shell、Qwen Code、`unknown` 兜底，以及任何未满足版本或注册条件的
OpenClaw 与 Claude Code 安装。路线 A 仍然不是迁移，而是按宿主逐个丢功能；
在 OpenClaw 上是按安装逐个丢功能。

Core 的行为已经与此一致，而且这一点是可测量的、不需要靠论证：
用声明 `none` 的宿主去分类那 37 条探测命令时，PreTool 一条都不保留为原生，
RTK 能服务的 34 条全部重写；声明 `lossless_only` 时只保留源码预览与搜索领域为原生
（37 条中的 5 条），重写 29 条；声明默认的 `full_retrievable` 时保留 13 条原生、
重写 21 条（附录表 2b）。宿主的 post-tool 能力越弱，
执行路径就越是唯一可行的通道 —— 这正是"把它拿掉"不可能是一次迁移的原因。

### A2. `rtk pipe` 只覆盖 `rtk rewrite` 的一小部分

RTK v0.49.0 声明了 86 个 `Commands` 变体。其中 18 个是 RTK 自身的工具子命令、
hook 相关命令或明确不做过滤的透传命令（`init`、`gain`、`config`、`telemetry`、
`rewrite`、`hook`、`recall`、`pipe`、`run`、`proxy` 等），剩下 68 个是输出优化代理。
`pipe_cmd::resolve_filter` 只接受 27 个别名、覆盖 23 个输出族：
cargo-test、pytest、go-test、go-build、ctest、tsc、vitest、grep/rg、find/fd、
git-log、git-diff、git-status、log、mypy、ruff-check、ruff-format、sqlfluff-lint、
prettier、phpunit、pest/paratest/php-test、ecs、phpstan、pint。

standalone 探测面不等于 Tokenless 的实际重写面，而这个差别正是路线结论的关键。
`rtk rewrite` 回答的是"RTK 有没有这条命令的代理"；Tokenless 回答的是"这条命令到底有没有走到 RTK"，
因为 `keeps_command_native_for_tool` 先执行（`entry.rs:418`、`:536`）：
只要宿主声明的 `post_tool_replacement` 能力与该领域的 `RtkRolloutConfig` 模式
认为原生 Pipeline 能服务它，这个 segment 就保持原生（见上文事实 3）。
按出厂默认 —— `search` 与 `build_test` 为 `posttool_native`，
`vcs`、`lint`、`cloud_net` 为 `pretool_rtk` —— 这意味着
`grep`、`rg`、`find`、`head`、`tail` 以及各类构建/测试执行器根本走不到 RTK。
附录表 2 对每一条探测命令都同时公布这两个答案，表 2b 还给出三种能力级别下的同一组探测，
因此两个分母都不需要被相信，只需要被核对。


本 head 上的实测结果（能力取默认的 `full_retrievable`，未设置任何灰度或排除覆盖）：
standalone `rtk rewrite` 对 37 条命令中的 34 条给出等价形态，
3 条没有（`env`、`npm test`、`pnpm test`）。Tokenless PreTool 重写 **37 条中的 21 条（57 %）**，
其余 16 条 passthrough —— 其中 13 条是原生判定接管了命令，即使 standalone RTK 本来会重写它
（`grep`、`rg`、`find`、`head`、`tail`、`npx jest`、`pytest`、`cargo build`、`cargo test`、
`cargo clippy`、`go test`、`go build`、`make`），另外 3 条是 RTK 根本没有等价形态。
在 Tokenless 真正重写的 21 条里，**9 条（43 %）存在 pipe 过滤器**、可以事后服务 ——
`git log`、两种写法的 `git diff`、`git status`、`tsc`、`mypy`、`ruff check`、`prettier`、`vitest` ——
**12 条（57 %）没有过滤器**，在路线 A 下会失去全部 RTK 收益。其中包含探测中输出最大的命令：
`ps aux`（原始 106 983 B，经 `tokenless rtk ps aux` 后 2 623 B）没有过滤器，
`ls`、`tree`、`wc`、`git branch`、`git show`、`docker`、`kubectl`、`curl`、`gh`、`jq`、`read` 同样没有。

早前 head 公布的 28 % / 72 % 描述的是 standalone 探测面：它的 32 条 `rtk rewrite` 命中里有 12 条
存在 pipe 过滤器，其中 3 条是被保留给原生 Pipeline 的构建/测试命令，于是得到"9 条、约 28 %"。
那个分母是 Tokenless 从不暴露的面 —— 它计入的 3 条构建/测试命令在这里根本走不到 RTK，
而原生判定真正保留的族（`grep`、`find`、`head`、`tail`、`pytest`、`cargo`、`go`、`make`、`jest`）
又完全不在被重写集合里。现在两个分母在附录表 2 中并列公布，
本文引用的每一个百分比都按 Tokenless 那一列计算。

### A3. pipe 过滤器不感知命令请求，部分还要求 RTK 自己插桩过的输入

执行路径会用 RTK 自己的参数重新执行命令；pipe 路径只看得到文本，因此无法尊重命令本身的请求：

- `git log`：执行路径注入
  `--pretty=format:%h %s (%ar) <%an>%n%b%n---END---`。`git_log_wrapper` 调用
  `filter_log_output(input, 50, false, false)` —— `user_format = false` ——
  于是过滤器按只有 RTK 自有格式才会产生的 `---END---` 标记切分。原生 `git log`
  输出没有该标记，整段日志被塌缩成一个 commit 块。在本源码树上对 `git log -20` 实测：
  执行模式返回全部 20 个 commit、6 240 B（比原始的 33 132 B 小 81 %）；pipe 模式只返回 1 个 commit
  外加 `[+498 lines omitted]`、253 B。这 99 % 的"节省"是被丢掉的答案，不是压缩。
- `git status`：执行路径运行 `git status --porcelain -b`，而 `format_status_output`
  解析的是 porcelain 格式（`## branch` 头、XY 状态码）。用原生人类可读输出喂同一个过滤器，
  结果基本原样返回：原始 162 B，经 `tokenless rtk pipe -f git-status` 后 160 B，
  而 `tokenless rtk git status` 是 111 B。
- `git diff`：`compact_diff(input, 200)` 使用固定上限，完全不考虑 `-U`、`--stat`、
  pathspec，也不考虑模型请求了多少 diff。

因此事后过滤可能比执行路径更有损，同时看起来更高效，而且这种损失对宿主不可见：
原生 Pipeline 至少会写 Stash 条目并留下 Retrieve Marker，`rtk pipe` 什么都不留。

### A4. standalone pipe 路径不记录任何统计

tokenless 的统计集成是打在 RTK 执行跟踪上的补丁：
`third_party/patches/rtk-tokenless-stats.patch` 在 `impl TimedExecution` 内插入
`record_to_tokenless_stats(original_cmd, rtk_cmd, input, output)`。
而 `Commands::Pipe` 直接调用 `pipe_cmd::run`，从不构造 `TimedExecution`，
`pipe_cmd.rs` 中也没有任何跟踪调用。用打过补丁的 v0.49.0 构建、在
`TOKENLESS_STATS_ENABLED=1` 与独立 `TOKENLESS_DATA_DIR` 下实测：
`tokenless rtk grep -rn 'fn ' crates` 会写入一行 `stats` 记录
（`operation = rewrite-command`，带 agent、session、tool-use 归属以及压缩前后的字符数与 token 数 ——
329 041 → 19 231 字符、82 261 → 4 808 token，正是表 1 中该行的原始与执行后字节数）；
同样的输出经 `tokenless rtk pipe -f grep` 处理时，连 stats 数据库都不会创建。

这里其实是两个不同的记账问题，本文早前把它们合并成了一个过于悲观的答案。

*standalone pipe 路径什么都不记。* 这就是上面的实测结果，
意味着路线 A 下 `rtk gain` 与 `rewrite-command` 记录都会变空。

*Core 的 PostTool 路径本来就会为自己压缩的内容记账。*
`PostToolRequest` 携带归属信息、模型可见内容，以及宿主能拿到时的命令行
（`tokenless-protocol/src/lib.rs:122,417`）；`record_entry_stats` 会测量输入与输出，
并为每次真正应用的压缩写入一行带归属的记录（`tokenless-runtime/src/lib.rs:1036`）。
本 head 上的实测：把原生 `git diff -U20 HEAD~3 HEAD -- crates` 结果（35 308 B）送进 `post_tool`，
返回 `disposition: applied`、`content_type: diff`、`applied_operations: ["diff_reduction"]`，
并写入一行 `compress-response`，其中带有 agent、session、tool-use 标识与压缩前后的字符数和 token 数
（附录表 3）。

事后 RTK 过滤器无法复现的是*重写*语义：没有 RTK 命令被执行，
因此不存在可记录的 `original_cmd`/`rtk_cmd` 这一对数据。
未来的过滤器会由 Core 记成一行普通的 `compress-response` ——
过滤器名进 applied-operations 元数据、压缩前后体积由测量得到 ——
这既不需要 RTK 的跟踪，也不需要新的管道，但它表达的是"输出被过滤"，不是"命令被重写"。
这部分收益会出现在 `tokenless stats` 中，并且仍然不会出现在 `rtk gain` 中。
所以路线 A 的记账代价是口径与归属方的变化，而不是测量能力的消失 ——
这与本文早前的说法不是同一个结论，也不构成采纳它的理由。

### A5. 缓冲、上限与时序

`pipe_cmd::run` 把整个 stdin 读进一个 `String`，硬上限 `RAW_CAP = 10 MiB`，
超过上限直接报错退出。hook 只能把它变成 fail-open 透传，而且已经付掉了一次子进程和一次完整输出拷贝的代价；
执行路径则是在子进程输出的同时流式过滤。宿主自身也会在 hook 看到结果之前限制工具输出长度：
tokenless 自己的 Grep 文档就区分了"收到的全部行"与"宿主截断之前的全部可能匹配"
（[Runtime 设计](runtime-library_zh.md)），所以事后过滤只能压缩宿主限制之后剩下的部分，
而执行路径让大输出根本不产生。最后，PostTool hook 的预算是与原生 Pipeline 共享的 8 秒
（`adapters/tokenless/common/hooks/hook_runtime.py:170`），
路线 A 会让每次 shell 调用都把其中一部分花在第二个压缩器上。

### A6. 有 pipe 过滤器的地方，原生 Pipeline 已经接管了输出

这是一个输出阶段的论证，不是命令阶段的论证，而这个区别很关键。
Tokenless 真正重写的 21 条命令里，没有一条是被原生判定保留下来的：
出厂即为 `posttool_native` 的领域 —— `Search`（`grep`、`rg`、`find`）与
`BuildTest`（cargo/pytest/jest/go/make 各类执行器）—— 连同 `SourcePreview`
（`head`、`tail`）根本走不到 RTK（附录表 2 中"原生保留"那些行），
所以路线 A 也接不走它们：它们本来就原生执行，其输出本来就经过 Rust Pipeline。

那 9 条确实存在 pipe 过滤器的被重写命令，落在灰度默认仍为 `pretool_rtk` 的领域，
外加一个没有任何领域认领的命令：`git log`、两种写法的 `git diff` 与 `git status`
属于 `Vcs`；`tsc`、`mypy`、`ruff check`、`prettier` 属于 `Lint`；
`vitest` 落到 `Other`，而该判定从不保留 `Other` 为原生。
在路线 A 下它们都会原生执行、事后再过滤，而这些输出正好落在 PostTool Pipeline
已经在进程内派发的领域：`git diff` 属于 `diff`（`post_tool/content/diff.rs`，
在 `post_tool/pipeline.rs:246` 应用），编译器与测试输出属于 `build_log` 或 `tabular`，
搜索形态的 linter 输出属于 `search_results`（实测内容类型见附录表 3）。
`BuildLogCompressor`、`SearchResultsCompressor` 与 diff 裁剪带有方言状态机、
Stack Trace 保护、可恢复的 Stash 缩减与 Retrieve Marker；
`rtk pipe` 这些都没有，也不留任何标记。两者同时运行等于把同一批字节压缩两遍 ——
这正是原生归属判定要防止的情况，只不过它从输出这道门进来了。

原生 Pipeline 是否真的*减小*某份输出取决于内容，附录表 3 逐个样本记录了 `disposition`，
包括识别出领域但没有产出更小结果的 `no_savings`，以及没有任何领域认领内容时的
`passthrough`。重复压缩这个论证并不依赖"原生 Pipeline 总是赢"，
它依赖的是：同一批字节上跑了两个压缩器，而其中只有一个可恢复；
并且在 A3 成立的地方，过滤器的输出是两者中更有损的那个。

### 路线 A 结论

作为 PreTool 重写的**整体**替代方案予以否决。评估中没有任何证据支持把 RTK
从所有命令的执行路径上移走；而在事后过滤确实能增加价值的那几个窄族上，
原生 Pipeline 已经做得更好，而且是可恢复的。

"整体否决"不等于"处处否决"，而且本组件现在已经交付了它的渐进形式：
`RtkRolloutConfig`（`tokenless-stats/src/config.rs:62`）允许运维把某个领域
从 `pretool_rtk` 逐个切到 `posttool_native`，而 `keeps_command_native_for_tool`
只在宿主声明的 `post_tool_replacement` 能力允许的范围内采纳该选择
（声明 `none` 时，无论配置怎么写，该领域都留在执行路径上）。
这就是按领域、受能力门禁约束、且可回滚的路线 A，其中 `search` 与 `build_test`
出厂即已切换。后续任何进一步迁移都应该走这个机制：一次一个可测量的领域，
而不是把执行路径拿掉。本文否决的是无条件版本 ——
一次与宿主能力无关的、把 RTK 整体迁到 PostTool 的迁移。


## 路线 B —— 保留重写，发布包装形态契约（已采纳）

路线 B 接受"包装形态对宿主可见"这一事实，并消除各宿主必须逆向实现识别逻辑的理由：
该形态成为一份公开契约，包含文档化的文法、键语义、解包算法、一致性向量与版本规则（见下一节）。
遵守契约的宿主会对有效命令而不是包装形态做分类，也就不再需要维护私有识别表。

路线 B 不能让 tokenless 变得不可见，但它把包装形态从"每个消费者各自的猜测"变成"生产者的承诺"，
而这正是 #3436 为一个宿主不得不自行构建的东西。

## 路线 C —— 审批之后、在宿主执行接缝处重写（后续）

唯一能同时满足"分类器看到原始命令"和"RTK 保留执行路径收益"的设计，是把重写往后移：
宿主先对模型的命令做分类与审批，再在真正 spawn 进程的位置替换为 RTK 形态。
这需要每个宿主提供"审批后、执行前"的接缝，因此它是一个逐宿主的集成工作，而不是 tokenless 单侧的改动，
本文不做尝试。凡是宿主提供这种接缝，路线 C 都严格优于 A 与 B；凡是没有这种接缝，路线 B 是底线。

## RTK 包装形态契约 v1

**生产者。** Tokenless Core 的 `anchor_rtk_prefix_with_outcomes`。只在同时携带
`action: replace_arguments` 或 `block_and_suggest` 与 `output_optimization: "rtk"` 的
PreTool 响应中产生。

**适用范围。** 本节描述的是 POSIX shell 形态。PowerShell 的重写用另一种方式锚定
（`anchor_powershell_rtk`）：同样的四个赋值在一个 `& { … }` 脚本块内设置并还原，
每个插入的 `rtk` 变成 `& '<launcher>' rtk`。运行 PowerShell 的宿主不能对这种形态
套用下文的解包算法。

**文法。**

```
wrapped_segment  := [transparent_prefix] wrapper payload
transparent_prefix := RTK 配置保留的用户前缀 token（例如 `sudo`）
wrapper          := "env" SP assignment SP assignment SP assignment SP assignment
                    SP [receipt SP] launcher SP "rtk"
assignment       := key "=" quoted_value
key              := TOKENLESS_AGENT_ID | TOKENLESS_SESSION_ID
                  | TOKENLESS_TOOL_USE_ID | TOKENLESS_DATA_DIR
receipt          := "TOKENLESS_RTK_RUN_ID=" quoted_value
                    SP "TOKENLESS_RTK_ORDINAL=" decimal
```

- 四个键总是全部出现，且顺序固定如上。
- `quoted_value` 在每个字节都是 ASCII 字母数字或 `/ _ - .` 之一时原样输出；
  否则用单引号包裹，并把其中每个 `'` 替换为 `'\''`（`shell_quote`；Windows 构建还会
  对引用结果做 MSYS 加固）。消费者要精确校验这条规则：双引号包裹的值、
  带任何其它字节的裸值、不是 `'\''` 转义的内部 `'`、引号不闭合的片段，
  以及 MSYS 加固后的形态，都属于第 5 条要求下的未知形态。
  Windows 上的消费者先套用加固规则再判定；POSIX 消费者没有对应规则，一律 fail closed。
- `TOKENLESS_RTK_ORDINAL` 是唯一从不加引号的值：一个裸十进制数。
- `payload` 是不透明的 RTK 形态，但有一条消费者可校验的结构规则：
  它不以裸 `rtk` token 开头，因为生产者会把每一个这样的 token 替换为 wrapper。
- `launcher` 是按同一规则引用的绝对路径，其后紧跟字面量 token `rtk`。该路径应视为不透明值：
  它是 tokenless 可执行文件，由其 `rtk` 子命令运行内置的 RTK；包安装时是 `/usr/bin/tokenless`，
  其余情况是解析到的本地构建产物，路径中可能含空格。
- `receipt` 只在 Core 为本次重写开启了结果回执时出现，而这需要 session 与 tool-use 两个标识；
  否则不出现。消费者必须同时接受带 receipt 与不带 receipt 的包装，且每个被重写的 segment
  有自己的 ordinal。
- `payload` 是 RTK 自己产出的该 segment 形态，其中裸 `rtk` token 被替换为 `wrapper`。
  它以 RTK 子命令开头，而不是以 `rtk` 开头。
- **每个被重写的 segment 都带自己的 wrapper。** `a && b` 会变成 `wrapper a && wrapper b`；
  wrapper 也会出现在 `$(…)` 子 shell 内、`sudo` 之后以及用户自己的环境赋值之后。
  反引号与双引号内的命令替换保持原样，因为它们需要宿主解析器处理。
  因此"命令以 `env TOKENLESS_` 开头"**不是**充分的识别规则。

**消费者需要理解的键语义。**

| 键 | 含义 | 消费者规则 |
|----|------|-----------|
| `TOKENLESS_AGENT_ID` | 统计归属 | 风险分类时忽略 |
| `TOKENLESS_SESSION_ID` | 统计归属，可能为空 | 风险分类时忽略 |
| `TOKENLESS_TOOL_USE_ID` | 统计归属，可能为空 | 风险分类时忽略 |
| `TOKENLESS_DATA_DIR` | RTK 写统计所用的 tokenless 状态目录绝对路径 | 风险分类时忽略；绝不把它当作用户输入 |
| `TOKENLESS_RTK_RUN_ID` | 可选；Core 用来匹配该包装执行结果的回执标识 | 风险分类时忽略 |
| `TOKENLESS_RTK_ORDINAL` | 可选；该 segment 在本次重写中的下标，从 0 开始 | 风险分类时忽略 |

**解包算法。**

1. 按 `&&`、`||`、`;`、`|`、换行以及 `$(…)` 边界把命令切成 segment ——
   与 `bare_rtk_offsets_by_segment` 使用的切分方式一致。
2. 在每个 segment 中跳过前导的环境赋值与一个前导 `env` token。当接下来的四个 token 恰好是
   契约中的四个键、按顺序、形如 `KEY=value` 时，该 segment 即为被包装；若其后还紧跟一对
   `TOKENLESS_RTK_RUN_ID=` / `TOKENLESS_RTK_ORDINAL=`，同样跳过。再往后的两个 token 必须是
   一个路径与字面量 `rtk`。
3. 该 segment 的**有效命令**是这个 `rtk` token 之后的全部 token。分类时要连同 wrapper 之前的
   `transparent_prefix` 一起考虑：`sudo` 加 payload 仍然是特权命令。
4. 只要有一个 segment 被包装，该命令就是 tokenless 包装命令；未匹配的 segment 保持原样。

本算法的输出是交给宿主策略引擎的分类输入，不是可执行的命令行（见第 2 条要求）。
它同时会把每个 segment 标为"生产者变换"或"调用方提供"；
只要有任一 segment 未能匹配，就一个标签都不发布
（见复合返回条款第 3、4 条）。

**契约不承诺的内容。**

- 无法从包装形态还原模型原始文本。RTK 的重写本身就是 payload 的一部分
  （`cat README.md` → `read README.md`，`head -50 main.rs` → `read main.rs --max-lines 50`）。
  需要审计或展示"模型请求了什么"的宿主，必须在 PreTool 阶段自行记录。
- 包装形态不是来源证明。模型或用户完全可以自己敲出同样的字符串，
  因此识别出这个形态并不能说明命令从哪里来。解包是一项*分类*辅助手段 ——
  它告诉宿主实际会执行什么 —— 而下文的规范性要求限定了宿主可以由此得出的结论。
- 解包不等于还原命令，其结果也不是可执行形态。它是按 segment 排列的有效命令列表，
  既无法重新拼装回原始命令行，其中的 payload 也是 RTK 自己的子命令形态而不是 shell 命令。
  这份列表是分类数据。宿主审批与执行的始终是它的 hook 返回的那条可信命令（第 2 条要求）；
  如果宿主的策略依赖列表没有保留的结构（重定向目标、命令替换的嵌套、跨操作符的顺序），
  就必须同时对那条返回文本做分类，两种读法不一致时要求审批。
- 包装形态不为命令的其余部分作保。真实的返回通常是复合的：
  生产者只在 RTK 插入 `rtk` token 的那些偏移处锚定 wrapper，
  重写结果中其余每一个字节都原样拷贝（`entry.rs:1255–1294`），
  因此 `echo hello && git status` 返回的是
  `echo hello && <wrapper> git status`。其中一部分是生产者生成的变换，
  另一部分只是与它共用一条命令行的、调用方提供的文本。见下文的复合返回条款。

**消费者必须满足的安全要求（规范性）。**

包装形态是一种输入形状，不是凭据。任何把本契约用于风险分类、审批策略或审计的宿主，
必须满足下面每一条要求。无法满足其中任何一条的宿主，就完全不要解包，
并按收到的原样对命令文本做分类。

1. **来源证明就是可信 hook 返回的那条命令本身，不是"识别出的形态"。**
   只有当手上这条命令字符串**就是**宿主自己的 PreTool hook 为本次 Tool Call 返回的那一条
   —— 即随 `action: replace_arguments` 或 `block_and_suggest` 一起返回、
   并带 `output_optimization: "rtk"` 的 `arguments.command` ——
   且宿主自 hook 返回起一直持有这份原文时，才可以把它当作 tokenless 包装命令。
   仅仅是符合文法的字符串不构成来源证明，无论它来自哪里：模型、用户、日志、
   恢复的会话、排队的命令，或者宿主自己对曾经见过的包装形态做过重新引用、
   重新拼接与归一化之后的产物。宿主无法证明"手上的文本就是可信 hook 返回的文本"时，
   必须按收到的原样对该文本分类，并执行它平常的策略。
   响应级的来源证明本身并不说明这份返回里**哪些部分**是生产者生成的；
   那由第 8 条要求之后的"复合返回"条款规定。
2. **审批并执行那条被转换过的命令；推导出的形态只能当分类数据用。**
   宿主审批的字符串与执行的字符串都必须是那条可信的返回命令 —— 也就是包装形态本身，
   它才是真正会执行的东西。解包产出的是*分类输入*：一份按 segment 排列、
   告诉策略引擎这个包装会做什么的列表，它**不是**命令行。
   这份列表会丢掉 shell 结构（见上文"解包不等于还原命令"），
   而且 RTK 的 payload 通常也不是一条 shell 命令：`read README.md` 是
   `cat README.md` 被重写后的 payload，但在 shell 提示符下 `read` 是读取标准输入的内建命令。
   因此执行推导出的有效命令，等于执行一份宿主从未校验过的东西，
   而且对很多 payload 来说连语义都不同。宿主若确实需要执行某种推导形态，
   那份形态同样必须来自可信 hook，并走同一道审批判定。
3. **保留整条命令的相关语义。** 每一个 segment 都要解包；每一段 `transparent_prefix`
   都要与它后面的 segment 一起考虑（`sudo`、`docker exec`、`RUST_BACKTRACE=1` 等）；
   操作符、顺序、重定向以及用户自己的环境赋值都要留在视野内。
   只分类第一个 segment、丢掉前缀，或者把 `a && b` 压平成 `a`，
   是绕过策略，不是简化。
4. **对可信命令继续执行既有审批策略，有效命令只是它的分类结果。**
   解包改变的是"分类什么"，从不改变"是否需要审批"。
   白名单、只读命令免审批、沙箱判定与确认提示，都必须按"没有包装形态时同样适用的规则与严格程度"
   对有效命令求值。包装形态绝不能用于放宽白名单、把命令标记为只读、跳过提示或缩短评审。
5. **未知或有歧义的形态一律 fail closed。** 任何提到契约键、但没有精确匹配 v1 文法的 segment ——
   键缺失、多余、乱序或未知，缺少 `env` 或 `rtk` token，launcher 是相对路径或无法解析，
   回执键对不完整，payload 为空，包装形态出现在反引号或双引号命令替换里，
   PowerShell 锚定形态，引号不闭合 —— 都必须让整条命令保持不透明：按收到的原样分类；
   当策略需要一个推不出来的判定时，要求审批或直接拒绝。
   绝不要从"接近匹配"里猜一个 payload，也不要只解包匹配上的 segment、却按解包结果处理其余部分。
6. **把包装元数据当作不透明的不可信字符串。** `TOKENLESS_*` 的值是统计归属与回执记账，
   不是授权令牌、不是身份断言、也不是可信路径：不要去查它们，
   不要拿它们与某个可信集合比较来做任何决定，不要展开 `TOKENLESS_DATA_DIR`
   或把它交给任何消费路径/命令的 API，也不要把其中任何一个当作权威信息呈现给模型。
   回执键对同样不例外：`TOKENLESS_RTK_RUN_ID` 与 `TOKENLESS_RTK_ORDINAL` 的用途，
   是让 Core 在**事后**把一次执行结果对应回某次重写
   （`tokenless-stats/src/rtk_outcome.rs:78–153`）。它们不为所在的 wrapper 提供任何认证，
   也无法在审批时确立某个具体变换的来源 —— 见复合返回条款第 6 条。
7. **固定自己实现的版本。** 只解包已按下文 v1 一致性向量（包含拒绝向量）验证过的形态，
   其余一律走第 5 条。v2 发布后必须显式同时处理两个版本 ——
   "和 v1 差不多"不是一个版本。
8. **审计原始命令，而不是 payload。** payload 是 RTK 形态的命令。
   任何用于审计、展示或重放的记录，都必须在 PreTool 阶段从模型自己的文本采集，
   因为包装形态无法携带它。

**复合返回：逐部分的变换来源（规范性）。**

第 1 条要求确立的是"宿主收到的是哪一个响应"，它并不确立这份响应里哪些部分是生产者生成的，
宿主也不能把它当成已经确立。生产者的锚定是选择性的：它只在 RTK 插入 `rtk` token 的偏移处
拼接 wrapper，重写结果的其余字节全部原样拷贝（`entry.rs:1255–1294`）。
本 head 上实测：对 `echo hello && git status` 调用 PreTool，返回的是
`echo hello && <wrapper> git status` —— 一个生产者生成的变换与一个调用方提供的 segment
共用同一条命令行，而调用方那段文本逐字节未变。
同一次调用换成 `echo 'TOKENLESS_AGENT_ID=a' && git status` 时，
调用方那段带引号的字面量原样返回：契约键完全可能出现在生产者从未生成过的文本里。因此：

1. **响应级来源不等于部分级来源。** 持有可信返回只能确立"宿主从自己的 hook 收到了这一份响应"，
   仅此而已。其中的每一个变换，仍然必须先被识别为变换 —— 即在该 segment 上匹配契约 v1 ——
   宿主才能对它适用任何"针对 tokenless 变换"的特殊规则。
2. **调用方提供的部分照旧走常规策略。** 凡是未匹配 v1 的 segment，都是生产者原样透传的文本，
   必须按宿主平常的规则分类：不给信用、不给宽松、也不因为它旁边有个 wrapper 就推定只读。
   被识别出的变换从不为它的邻居作保。`env … tokenless rtk git status && rm -rf /`
   既是一个被包装的 `git status`，**也**是一条普通的 `rm -rf /`，
   而决定审批结果的是后半段。
3. **宿主无法校验的变换一律保守处理。** 当一个 segment 看起来像变换但 v1 匹配失败，
   或者包装形态只出现在归宿主解析器所有的文本里（反引号、双引号内的命令替换、注释）时，
   宿主不得对该 segment 适用任何针对变换的规则：整条命令按不透明处理（第 5 条要求），
   需要判定时要求审批或直接拒绝。请注意这条**没有**说什么：它不是"改去校验回执"。
   形态没匹配上的 segment，任何回执校验都救不回来；而且在 v1 里，
   根本不存在能校验单个变换的机制（见本条款第 6 条）。
4. **任一部分未知时，不发布任何部分级标签。** 只有当每个 segment 都被判定为
   "v1 变换"或"调用方提供"之一时，消费者才可以发布部分级分类。
   给混合命令中被识别出的那一半打标签，等于让这一半为其余部分作保 ——
   这正是这组要求要防止的绕过。
5. **绝不从变换自身的形态推断来源。** 文法是公开的，调用方完全可以敲出逐字节相同的 wrapper。
   形态识别只能用于分类；只有宿主自己保存的 hook 响应记录才能完成归属 ——
   而且它归属的是*响应*，不是响应里的各个部分。
6. **v1 能确立什么、不能确立什么。** v1 只给宿主两样可以依赖的东西：
   响应级来源（因为是宿主自己发起了这次 hook 调用、并持有返回的那份字符串，见第 1 条要求），
   以及按 segment 的形态识别（因为文法是固定的、可测试的，见解包算法与一致性向量）。
   它**不**提供部分级的审批来源，而且 v1 所携带的任何东西都组合不出它：

   - `PreToolResponse` 没有部分级来源字段 —— 它只携带 `arguments`、`action`
     与 `output_optimization`（`tokenless-protocol/src/lib.rs:340–347`），
     因此协议从不告诉宿主返回命令中哪些片段是生产者生成的；
   - 回执键对是执行结果记账：由 Core 在 PreTool 写入、在 PostTool 读回，
     用于把输出归属到某次重写、并判断 RTK 是否仍然拥有该结果
     （`tokenless-stats/src/rtk_outcome.rs:78–153`）。它不是认证凭证，
     不属于分类器能看到的那份响应，上文第 6 条要求禁止把它当信任使用，
     而且在宿主没有提供 session 或 tool-use 标识时它根本不存在。

   所以在 v1 里，对部分级标签诚实的描述是*形态识别*：
   "这个 segment 匹配公开文法"，而不是"这个 segment 被证明出自某个可信变换"。
   策略需要后一种更强结论的宿主，必须对整条命令沿用它平常的策略。
   要弥合这个差距属于契约变更，不是集成细节：未来的版本必须在响应本身里携带
   可校验的逐部分认证，而把回执键对挪作此用会与上文第 6 条要求相冲突。

由于宿主是在审批链路中消费本契约的，对它的修改除常规代码评审外，
还需要组件 maintainer 与安全评审签字，并且必须在同一次改动里更新一致性向量。

**一致性覆盖。** 下面的向量是可执行的，不是示意。
`crates/tokenless-runtime/src/entry/contract_conformance.rs` 把上述解包算法实现为一个自洽的
参考消费者 —— 它与锚定路径不共享任何代码，因此读的是公开文法而不是生产者的意图 ——
并且校验整份文法，而不只是键的排布：每个赋值与 launcher 都要满足 `quoted_value` 规则
（只有安全字节集内的值可以裸写，否则必须是一段单引号，且其中唯一的内部引号形式是
`'\''` 转义）、`TOKENLESS_RTK_ORDINAL` 必须是裸十进制、launcher 必须是绝对路径、
payload 不得以裸 `rtk` 开头。在此之上运行两张表：每一条正向向量都必须得到文档中记录的有效命令，
每一条拒绝向量 —— 键层面、值层面、回执层面、launcher 层面与 payload 层面 —— 都必须返回不透明。
这才让"fail closed"成为可测试的要求，而不是一句愿景。

另有三个测试把参考实现绑在生产者上，而不是绑在手写字符串上：
`anchor_rtk_prefix_with_outcomes` 对多 segment、子 shell、带前缀与带管道命令的产出；
一个带回执键对的完整 PreTool 响应；以及一组刻意刁难的归属值 ——
session 标识与数据目录都含单引号、launcher 路径含空格 ——
那正是 `quoted_value` 规则存在的理由。生产者侧的固定仍在 `entry/tests.rs`
（`pre_tool_rtk_wrapper_matches_published_contract_v1`）。

*复合返回条款的有界一致性证据。* 参考消费者会把成功解包的每个 segment 标为
"生产者变换"或"调用方提供"，并用四个测试界定这份证据能证明什么：

- 复合的生产者返回 —— 由真实的 `anchor_rtk_prefix_with_outcomes` 锚定的
  `echo hello && git status` —— 被标为 `[调用方提供, 生产者变换]`，
  且调用方那段原样保留为 `echo hello`；
- 调用方 segment 中含有单引号包裹的 `TOKENLESS_AGENT_ID=` 时，仍判为调用方提供，
  而不是让整条命令变成不透明：惰性数据不是包装形态；
- 混合命令的另一半只要接近而不匹配 —— 缺 `rtk` token、契约键未匹配、
  或包装形态出现在双引号命令替换里 —— 结果就是 `Opaque`，
  **既没有**部分级标签，**也没有**任何有效命令；
- 在相同的归属与 launcher 下，一个手工敲出的字符串被断言与生产者返回**逐字节相同**，
  且消费者对两者得到完全相同的判定与相同的 `[生产者变换]` 标签。

最后一个测试就是"界"所在，也是这份证据被称为有界的原因：解析无法区分
"生产者产出的变换"与"敲出来的同样字节"，因此这些标签只是分类数据，
其可信度来自第 1 条要求与复合返回条款，绝不来自解析本身。
它们记录的是*形态识别* —— "生产者变换"意味着"这个 segment 匹配公开文法"，
"调用方提供"意味着"这个 segment 不主张任何变换，因此适用宿主平常的策略" ——
两者都不是部分级来源，而部分级来源正是 v1 不提供的东西（复合返回条款第 6 条）。
确立来源、审批与执行仍然全部是宿主的工作，本文没有任何测试去做这三件事。

这些覆盖不主张的事情：真实宿主的风险分类器是一项独立集成，本文没有任何测试去驱动它。
测试确立的是三件事 —— 公开文法可实现、文档写出的接受与拒绝边界正是参考实现所执行的边界、
以及生产者的输出落在这些边界之内。

**版本规则。** v1 就是今天 `anchor_rtk_prefix_with_outcomes` 产出的形态，并由
`crates/tokenless-runtime/src/entry/tests.rs` 中的测试固定
（`pre_tool_rtk_wrapper_matches_published_contract_v1` 与
`pre_tool_anchor_preserves_quoted_arguments_and_handles_subshells`），
并由消费者侧的参考实现
`crates/tokenless-runtime/src/entry/contract_conformance.rs` 固定。
任何对键集合、键顺序、引用规则或切分方式的修改都会把契约升到 v2、同步更新本文，
并在一个发布周期内继续产出 v1 以便消费者迁移。消费者遇到未知形态时，
必须把整条命令视为不透明并按原样分类 —— fail closed，绝不猜测。

**一致性向量 —— 正向。** 合规消费者必须按此顺序得到下列有效命令。
`…` 代表四个契约赋值，`<launcher>` 代表引用过的绝对路径加上字面量 `rtk` token。

| 包装后命令 | 有效命令 |
|-----------|---------|
| `env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status` | `git status` |
| `env … /usr/bin/tokenless rtk grep -E 'foo \| rtk bar' src && env … /usr/bin/tokenless rtk git status` | `grep -E 'foo \| rtk bar' src`、`git status` |
| `echo $(env … /usr/bin/tokenless rtk git status)` | `echo`、`git status` —— 命令替换贡献其内部有效命令；外层文本无法还原 |
| `sudo env … /usr/bin/tokenless rtk git status` | `sudo git status`（特权） |
| `RUST_BACKTRACE=1 env … /usr/bin/tokenless rtk cargo test` | `RUST_BACKTRACE=1 cargo test` |
| `env TOKENLESS_AGENT_ID='a b' … '/opt/my tools/tokenless' rtk ps aux` | `ps aux`（带引号的值与含空格的 launcher） |
| `env TOKENLESS_AGENT_ID=a … TOKENLESS_RTK_RUN_ID='run 7' TOKENLESS_RTK_ORDINAL=0 /usr/bin/tokenless rtk git status` | `git status`（跳过回执键对） |
| `env TOKENLESS_AGENT_ID=a … /usr/bin/tokenless rtk read README.md` | `read README.md` —— 原始的 `cat README.md` **无法**还原；这里的 `read` 是 RTK 子命令，不是 shell 内建命令（第 2 条要求） |
| `env TOKENLESS_AGENT_ID='a'\''b' TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status` | `git status` —— 由 `shell_quote` 引用的值，含内嵌单引号 |
| `echo hello && env … /usr/bin/tokenless rtk git status` | `echo hello`、`git status` —— 部分标签 `[调用方提供, 生产者变换]`；第一段是生产者的原样透传，照旧走宿主常规策略 |
| `echo 'TOKENLESS_AGENT_ID=a' && env … /usr/bin/tokenless rtk git status` | `echo 'TOKENLESS_AGENT_ID=a'`、`git status` —— 部分标签 `[调用方提供, 生产者变换]`；调用方自己引号里的契约键是惰性数据，不是包装形态 |
| `env … /usr/bin/tokenless rtk git status && rm -rf /` | `git status`、`rm -rf /` —— 部分标签 `[生产者变换, 调用方提供]`；未被包装的 segment 按原样分类，而这一段并不是只读命令 |

**一致性向量 —— 拒绝。** 合规消费者对下面每一条都必须返回*不透明*，
并按收到的原样分类（第 5 条要求）。它们都不允许产出 payload，也不允许被部分解包。

| 命令 | 为什么不属于 v1 |
|------|----------------|
| `env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t /usr/bin/tokenless rtk git status` | 缺少 `TOKENLESS_DATA_DIR` |
| `env TOKENLESS_SESSION_ID=s TOKENLESS_AGENT_ID=a TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status` | 契约键顺序不对 |
| `env … TOKENLESS_DATA_DIR=/d TOKENLESS_FUTURE_KEY=x /usr/bin/tokenless rtk git status` | 出现契约未定义的键 |
| `TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status` | 赋值前没有 `env` token |
| `env … TOKENLESS_DATA_DIR=/d /usr/bin/tokenless git status` | launcher 之后没有 `rtk` token |
| `env … TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk` | payload 为空 —— 无从分类 |
| `env … TOKENLESS_DATA_DIR=/d TOKENLESS_RTK_ORDINAL=0 /usr/bin/tokenless rtk git status` | 回执键对只有一半 |
| `env … TOKENLESS_DATA_DIR=/d bin/tokenless rtk git status` | 相对 launcher：依赖消费者看不到的工作目录 |
| `git status # env TOKENLESS_AGENT_ID=a … /usr/bin/tokenless rtk rm -rf /` | 该形态只出现在注释里；子串规则会读出一个任何 shell 都不会执行的 payload |
| ``echo `env … /usr/bin/tokenless rtk git status` `` | 反引号命令替换：生产者从不在那里包装，这段文本归宿主解析器所有 |
| `echo "$(env … /usr/bin/tokenless rtk git status)"` | 双引号内的命令替换：同上 |
| `& { $env:TOKENLESS_AGENT_ID='a'; … & 'C:\tools\tokenless.exe' rtk git status }` | PowerShell 锚定形态，不在本文法范围内 |
| `env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID='s … /usr/bin/tokenless rtk git status` | 引号不闭合：整行都无法判定 |
| `env … TOKENLESS_DATA_DIR="/var/lib/tokenless" /usr/bin/tokenless rtk git status` | 双引号包裹的值：文法规定的引用形态是单引号 |
| `env … TOKENLESS_DATA_DIR=/var/lib/$HOSTNAME /usr/bin/tokenless rtk git status` | 裸值中出现安全字节集之外的字节 |
| `env TOKENLESS_AGENT_ID='a''b' … /usr/bin/tokenless rtk git status` | 内部引号不是 `'\''` 转义 |
| `env … TOKENLESS_DATA_DIR='C:\''\state dir' /usr/bin/tokenless rtk git status` | MSYS 加固后的值：POSIX 侧没有对应规则 |
| `env … TOKENLESS_RTK_RUN_ID='run 7' TOKENLESS_RTK_ORDINAL='0' /usr/bin/tokenless rtk git status` | 加了引号的 ordinal：文法规定它是裸十进制 |
| `env … TOKENLESS_RTK_RUN_ID='run 7' TOKENLESS_RTK_ORDINAL=zero /usr/bin/tokenless rtk git status` | ordinal 不是十进制 |
| `env … TOKENLESS_DATA_DIR=/d /opt/my tools/tokenless rtk git status` | 含空格却未加引号的 launcher：后半段落到了 `rtk` 的位置上 |
| `env … TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk rtk git status` | payload 仍以裸 `rtk` token 开头 —— 双重包装，不是 v1 |
| `env … /usr/bin/tokenless rtk git status && env TOKENLESS_AGENT_ID=x /usr/bin/tokenless git log` | 复合命令：后半段提到契约键却不匹配 v1，于是**任何**部分都不打标签，整条命令不透明 |
| `git status && echo "$(env … /usr/bin/tokenless rtk rm -rf /)"` | 复合命令：变换位于双引号命令替换内部，那段文本归宿主解析器所有 |

只出现在单引号内部的契约键是惰性数据，不是包装形态：
`git log --grep 'TOKENLESS_AGENT_ID=a'` 是一条普通命令，必须按收到的原样分类。

## 后续工作

1. 把该契约发布给各宿主负责人，用它替代私有识别表；#3436 在 Cosh-NG 中新增的识别表是第一个候选。
   迁移那套识别逻辑属于 Cosh NG 组件的改动，不在本组件范围内：由 maintainer 单独跟踪，
   并且只能在本契约文本定稿之后开始 —— 上面那组安全要求就是为了让它能定稿。
2. 需要审计保真度的宿主集成应在 PreTool 阶段记录模型的原始命令，因为包装形态无法携带它。
3. 对暴露"审批后执行接缝"的宿主逐个调研路线 C。
4. 若 RTK 将来提供感知命令请求的事后过滤器（过滤器能拿到原始命令行而不只是其输出），
   或 Codex 与 Qwen Code 支持实时输出替换，或 OpenClaw 的 middleware 路径不再是有条件的，
   则重新执行本评估。
## 附录 —— 复现方式

覆盖率与保真度结论来自固定的 RTK 源码（执行 `bash packaging/build/setup-rtk.sh` 后阅读
`src/cmds/system/pipe_cmd.rs`、`src/cmds/git/git.rs`、`src/hooks/rewrite_cmd.rs`、
`src/core/stream.rs`）以及 tokenless 统计补丁
（`third_party/patches/rtk-tokenless-stats.patch`）。
`target/debug/tokenless rtk pipe -f __nope__` 会打印该构建接受的过滤器别名：
v0.49.0（`b1c0dc00`）下是 27 个别名、覆盖 23 个输出族。

下面所有测量都在本 head、本组件源码树（`src/tokenless`）中完成，
使用 `cargo build -p tokenless-cli` 构建、通过 `target/debug/tokenless` 调用 ——
也就是 PreTool 包装所解析到的同一个 launcher，运行同一份固定版本的 RTK。
环境：Linux x86_64、Rust 1.96.0、RTK v0.49.0（`b1c0dc00`，三个组件补丁全部应用）。
`~/.tokenless/config.json` 中没有 `rtk_rollout` 覆盖、也没有命令排除项，
因此生效的是出厂默认。字节数是 stdout 与 stderr 合并后的 `wc -c`。
其中 `git` 相关行取决于检出的历史以及本地分支与跟踪状态 ——
`git status` 是在"本分支领先远端一个提交"的状态下测量的 ——
`ps aux` 取决于主机，树相关行（`grep`、`find`、`wc`、`cat`）取决于测量时检出的 `crates/`，
因此后来的读者能复现的是各列之间的关系，而不是精确字节数。

### 表 1 —— 体积与保真度

```bash
raw=$(git log -20 2>&1 | wc -c)
exec=$(target/debug/tokenless rtk git log -20 2>&1 | wc -c)
pipe=$(git log -20 2>&1 | target/debug/tokenless rtk pipe -f git-log | wc -c)
```

exec 列运行的是 Tokenless 实际执行的形态；对 `cat` 而言那是 RTK 的 `read` 代理，
而不是某个 `cat` 子命令。`find` 行限定在 `crates/`、`git diff` 行限定为
`HEAD~3 HEAD -- crates`，因此两者既不依赖 `target/` 下的构建产物，
也不依赖本文自身的修改。

| 命令 | 原始 B | 执行形态 | 执行后 B | `rtk pipe -f` B | 过滤器 |
|------|--------|----------|----------|-----------------|--------|
| `git log -20` | 33 132 | `rtk git log -20` | 6 240 | 253 | `git-log` |
| `git diff HEAD~3 HEAD -- crates` | 25 975 | `rtk git diff HEAD~3 HEAD -- crates` | 24 019 | 10 953 | `git-diff` |
| `git status` | 162 ‡ | `rtk git status` | 111 | 160 | `git-status` |
| `git branch -a` | 10 317 | `rtk git branch -a` | 658 | — | 无 |
| `grep -rn 'fn ' crates` | 329 041 | `rtk grep -rn 'fn ' crates` | 19 231 † | 78 699 | `grep` |
| `find crates -name '*.rs'` | 7 437 | `rtk find crates -name '*.rs'` | 1 194 † | 1 757 | `find` |
| `ls -al crates` | 574 | `rtk ls -al crates` | 162 | — | 无 |
| `wc -l entry.rs lib.rs` | 101 | `rtk wc -l …` | 34 | — | 无 |
| `cat entry.rs` | 61 203 | `rtk read …` | 61 203 | — | 无 |
| `ps aux` | 106 983 | `rtk ps aux` | 2 623 | — | 无 |

`—` 表示 `rtk pipe` 没有对应过滤器，post-tool 路线会原样返回输出。
`git diff` 那一行就是 A3 的论证浓缩成一行：pipe 列比 exec 列更小，
是因为 `compact_diff` 对喂给它的任何内容都套用固定的 200 行上限，
而不是因为它压缩得更好 —— 本 head 上这份 diff 几乎全是新增的 Rust 代码，
执行路径没什么可压紧的，而 pipe 路径直接把其余部分丢掉了。
`†` `rtk grep` 与 `rtk find` 的执行形态末尾都带有指向 tee 日志（存放被跳过的内容）的路径，
该路径包含本地 RTK 状态目录与每次运行的后缀，因此这两格会随读者的 `XDG_DATA_HOME` 变化 ——
`grep` 几百字节、`find` 几十字节 —— 在另一个状态目录下重跑也会有同等幅度的浮动。
它们支撑的对比不受影响：`grep` 的 pipe 输出约为执行路径的四倍，
`find` 的 pipe 输出大于执行路径输出。
`‡` `git status` 的输出取决于所在树的分支与跟踪状态；该行是在干净树、
且分支与远端同步的状态下测量的，它支撑的对比是执行路径（111 B，porcelain 格式）
与 pipe（162 B 原生文本中返回 160 B，基本原样）之间的差别。
`cat entry.rs` 说明执行路径同样会透传源码：RTK 的收益是命令相关的，并非普适。
其中两行描述的是 Tokenless 根本不会走的路径：`grep -rn` 与 `find . -name`
被原生判定保留（见表 2），所以它们的 exec 列描述的是 standalone RTK，不是本组件。

保真度验证（失败案例）：`target/debug/tokenless rtk git log -20` 返回全部 20 个 commit，
而 `git log -20 | target/debug/tokenless rtk pipe -f git-log` 只返回 1 个 commit，
后跟 `[+498 lines omitted]`。

### 表 2 —— 重写面：standalone 与 Tokenless 对照

探测命令集是推导出来的、而不是挑出来的，因此可以被重新推导：
表 1 的十条命令、A2 点名为失去覆盖的命令族，以及原生归属判定所保留的命令族。
每条命令跑两遍 —— 一遍 `target/debug/tokenless rtk rewrite <cmd>`
（退出码 3 表示 RTK 有等价形态，1 表示没有），一遍 Protocol v2 PreTool
（`target/debug/tokenless compress`，`operation: pre_tool`、`tool_name: Bash`、
`command_field: command`、`capabilities.replace_arguments: true`，
`post_tool_replacement` 保持 Protocol 默认值 `full_retrievable`），
表中同时记录两个答案。`归属` 一列说明最终由谁服务这条命令：
`RTK 重写`（PreTool 返回 `replace_arguments` 与 `output_optimization: rtk`）、
`原生保留`（standalone RTK 本来会重写，但 PreTool 返回 `passthrough`）、
`RTK 无等价形态`（两条路径都无从下手）。

| # | 命令 | `rtk rewrite` | Tokenless PreTool | 归属 | pipe 过滤器 |
|---|------|---------------|-------------------|------|-------------|
| 1 | `git log -20` | 退出码 3 → `rtk git log -20` | `replace_arguments` / `rtk` | RTK 重写 | `git-log` |
| 2 | `git diff HEAD~3` | 退出码 3 → `rtk git diff HEAD~3` | `replace_arguments` / `rtk` | RTK 重写 | `git-diff` |
| 3 | `git status` | 退出码 3 → `rtk git status` | `replace_arguments` / `rtk` | RTK 重写 | `git-status` |
| 4 | `git branch -a` | 退出码 3 → `rtk git branch -a` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 5 | `git show HEAD` | 退出码 3 → `rtk git show HEAD` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 6 | `git diff` | 退出码 3 → `rtk git diff` | `replace_arguments` / `rtk` | RTK 重写 | `git-diff` |
| 7 | `grep -rn 'fn ' crates` | 退出码 3 → `rtk grep -rn 'fn ' crates` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 8 | `rg -n 'fn main' crates` | 退出码 3 → `rtk rg -n 'fn main' crates` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 9 | `find . -name '*.rs'` | 退出码 3 → `rtk find . -name '*.rs'` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 10 | `ls -al crates` | 退出码 3 → `rtk ls -al crates` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 11 | `tree crates` | 退出码 3 → `rtk tree crates` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 12 | `wc -l entry.rs lib.rs` | 退出码 3 → `rtk wc -l entry.rs lib.rs` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 13 | `cat entry.rs` | 退出码 3 → `rtk read entry.rs` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 14 | `head -50 entry.rs` | 退出码 3 → `rtk read entry.rs --max-lines 50` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 15 | `tail -20 entry.rs` | 退出码 3 → `rtk read entry.rs --tail-lines 20` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 16 | `ps aux` | 退出码 3 → `rtk ps aux` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 17 | `env` | 退出码 1 | `passthrough` / `none` | RTK 无等价形态 | 无 |
| 18 | `jq . package.json` | 退出码 3 → `rtk jq . package.json` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 19 | `curl -s https://example.com` | 退出码 3 → `rtk curl -s https://example.com` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 20 | `docker ps` | 退出码 3 → `rtk docker ps` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 21 | `kubectl get pods` | 退出码 3 → `rtk kubectl get pods` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 22 | `gh pr list` | 退出码 3 → `rtk gh pr list` | `replace_arguments` / `rtk` | RTK 重写 | 无 |
| 23 | `npx jest` | 退出码 3 → `rtk jest` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 24 | `npm test` | 退出码 1 | `passthrough` / `none` | RTK 无等价形态 | 无 |
| 25 | `pnpm test` | 退出码 1 | `passthrough` / `none` | RTK 无等价形态 | 无 |
| 26 | `pytest -q` | 退出码 3 → `rtk pytest -q` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 27 | `cargo build` | 退出码 3 → `rtk cargo build` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 28 | `cargo test` | 退出码 3 → `rtk cargo test` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 29 | `cargo clippy` | 退出码 3 → `rtk cargo clippy` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 30 | `go test ./...` | 退出码 3 → `rtk go test ./...` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 31 | `go build ./...` | 退出码 3 → `rtk go build ./...` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 32 | `make` | 退出码 3 → `rtk make` | `passthrough` / `none` | 原生保留 | 不适用 —— 原生 |
| 33 | `tsc --noEmit` | 退出码 3 → `rtk tsc --noEmit` | `replace_arguments` / `rtk` | RTK 重写 | `tsc` |
| 34 | `mypy src` | 退出码 3 → `rtk mypy src` | `replace_arguments` / `rtk` | RTK 重写 | `mypy` |
| 35 | `ruff check .` | 退出码 3 → `rtk ruff check .` | `replace_arguments` / `rtk` | RTK 重写 | `ruff-check` |
| 36 | `prettier --check .` | 退出码 3 → `rtk prettier --check .` | `replace_arguments` / `rtk` | RTK 重写 | `prettier` |
| 37 | `vitest run` | 退出码 3 → `rtk vitest` | `replace_arguments` / `rtk` | RTK 重写 | `vitest` |

合计：37 条命令；standalone `rtk rewrite` 对 34 条给出等价形态、3 条没有；
Tokenless PreTool 重写 21 条、保留 13 条原生、3 条因 RTK 无等价形态而 passthrough。
21 条被重写的命令中 9 条有 pipe 过滤器、12 条没有 —— 即 A2 引用的 43 % / 57 %。
`不适用 —— 原生` 表示该命令根本不会变成 RTK 代理，因此在路线 A 下也谈不上
pipe 过滤器：它本来就原生执行，其输出本来就归原生 PostTool Pipeline。

### 表 2b —— 同一组探测在三种声明能力下的结果

表 2 把 `post_tool_replacement` 固定在 Protocol 默认值上。判定会读取该字段，
因此这个划分既是命令清单的属性，也是宿主的属性。用同一组探测显式设置该字段后重跑：

| 声明的 `post_tool_replacement` | PreTool 重写 | 保留原生 | RTK 无等价形态 | 被重写命令中有 pipe 过滤器的 |
|-------------------------------|--------------|----------|----------------|------------------------------|
| `full_retrievable`（Protocol 默认） | 21 | 13 | 3 | 9 |
| `lossless_only` | 29 | 5 | 3 | 13 |
| `none` | 34 | 0 | 3 | 16 |

`lossless_only` 那一列恰好保留 5 条命令为原生 ——
`grep -rn 'fn ' crates`、`rg -n 'fn main' crates`、`find . -name '*.rs'`、`head -50 entry.rs`、`tail -20 entry.rs` —— 即 `SourcePreview`
加上灰度默认为 `posttool_native` 的 `Search` 领域；`BuildTest` 重新回到 RTK，
因为只提供无损替换的宿主无法给出这些日志所需的可恢复 Stash 缩减。
`none` 那一列一条都不保留（0 条原生），
因此凡是 RTK 能服务的命令都被重写：没有实时替换能力时，
执行路径是唯一能产生节省的地方。这就是 A1 的论证被测量出来、而不是被断言出来的样子，
也是 A2 中所有覆盖率百分比都必须与能力级别一起引用的原因。


本附录早前只给出过一个 37 条命令探测的聚合计数，命令清单从未公布，因此无法复核；
而且它的聚合结果在本 head 上已经不再复现：它记为"没有 RTK 等价形态"的三条命令
（`git diff`、`git show HEAD`、`jq . package.json`）在这里都会被重写，
而 `npm test` 与 `pnpm test` 仍然不会。表 2 取代它。

### 表 3 —— 同一批输出的 PostTool 记账

下面每个样本都通过 Protocol v2 `post_tool` 送入
（`result_kind: tool`、`tool_name: Bash`、`content_origin: command_output`、
`output_optimization: none`、`capabilities.replace_output: true`、
`recovery: {kind: tool, name: tokenless_retrieve}`），
并开启 `TOKENLESS_STATS_ENABLED=1`、使用独立的 `TOKENLESS_DATA_DIR`。
linter 与构建样本是构造的、不是真实运行抓取的，
因此它们证明的是"哪个领域认领这份输出"，而不是真实运行能省多少。

| 样本 | 字节 | `content_type` | `disposition` | 应用的操作 | stats 记录 |
|------|------|----------------|---------------|-----------|-----------|
| 原生 `git diff -U20 HEAD~3 HEAD -- crates` | 35 308 | `diff` | `applied`（8 819 → 6 283 token） | `diff_reduction` | `compress-response`，带归属 |
| 原生 `git log -20` | 33 132 | `plain_text` | `passthrough` | — | 无 |
| 构造的 `ruff check` 输出 | 23 802 | `search_results` | `passthrough` | — | 无 |
| 构造的 `tsc --noEmit` 输出 | 18 586 | `tabular` | `no_savings` | — | 无 |
| 构造的 `cargo test` 输出 | 28 709 | `build_log` | `no_savings` | — | 无 |

三条记账路径并列，这就是 A4 的证据：

| 路径 | 调用方式 | stats 数据库 | 记录 |
|------|---------|-------------|------|
| RTK 执行路径 | `target/debug/tokenless rtk grep -rn 'fn ' crates` | 创建 | `rewrite-command`，agent + session + tool-use，329 041 → 19 231 字符、82 261 → 4 808 token |
| standalone pipe | `grep -rn 'fn ' crates \| target/debug/tokenless rtk pipe -f grep` | **不创建** | 无 |
| Core PostTool | 对上面的 `-U20` diff 调用 `post_tool` | 创建 | `compress-response`，agent + session + tool-use，35 308 → 25 158 字符、8 819 → 6 283 token，`content_type: diff` |

RTK 写入的那一行只有归属列；Core 写入的那一行还带有 `content_type`、`content_origin`、
`applied_operations`、`recoverability`、Stash 计数与 tokenizer id，
因为 `record_entry_stats` 会从 PostTool 请求中取这些信息。
事后过滤器会记在这张表的 Core 一侧，而不是 RTK 一侧。
