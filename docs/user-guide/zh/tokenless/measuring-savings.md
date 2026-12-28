# Tokenless 效果度量

[English](../../en/tokenless/measuring-savings.md)

Tokenless 记录自己处理的 Payload 在压缩前后的大小和估算 Token 数。它回答的是“压缩候选内容缩小了多少”，不是“模型请求或账单减少了多少”。

数据库和 CLI 把大小字段称为“字符”，但当前写入器实际保存 UTF-8 字节长度。统计中的 Token 数使用近似 `ceil(bytes / 4)` 规则，并没有调用模型 Tokenizer。二者都应只作为对比指标。

## 先理解统计范围

Tokenless 可以度量：

- Schema 压缩前后的大小。
- 工具/API 响应压缩前后的大小。
- TOON 编码前后的大小。
- 改写后的 RTK 命令真正执行时，RTK 过滤输出前后的大小。
- active 与 dry-run 模式。
- Session、Agent 和 Tool Use 标识。

Tokenless 不能直接度量：

- 模型生成的输出 Token。
- system prompt 和未经过 Tokenless 的对话历史。
- 提供商最终计费 Token。
- 压缩是否改变了任务质量。
- 追加型 Adapter 是否从最终模型请求中移除了原始结果。

因此上线评估应同时比较统计数据和任务结果质量。

## 查看累计摘要

```bash
tokenless stats summary
```

当前文本输出包含以下结构：

```text
Tokenless Statistics Summary
============================================================
Total Records: ...

Character Savings:
  Before: ...
  After:  ...
  Saved:  ...

Token Savings:
  Before: ...
  After:  ...
  Saved:  ...

Breakdown by Operation:
----------------------------------------
  compress-response: ...
```

输出中的 `Character Savings` 和 `Chars` 是上文说明的、基于字节的兼容字段名。

机器读取使用：

```bash
tokenless stats summary --json
```

摘要默认读取最近最多 10,000 条记录。可限制查询数量：

```bash
tokenless stats summary --limit 1000
```

`--limit` 必须为正整数。`--limit 0` 会在解析阶段以非零退出码被拒绝，行为与 `stats diff --limit` 一致。

普通摘要（`--compare` 使用独立统计口径）基于窗口内成功解码的记录计算压缩节省量，
并从节省总量中排除 dry-run 记录。只有窗口覆盖全部已存压缩记录时，才纳入完整历史的
恢复成本和净节省量。否则，文本输出追加 `Summary window` 提示，JSON 省略可选的
恢复成本及净节省字段，不会将未知成本当作零。

JSON 新增 `summary_scope`：`records_selected` 是排除 dry-run 前成功解码的记录数；
`records_total` 是同一数据库快照内全部已存压缩记录数；`complete` 表示两者相等。
读取器跳过无法解码的记录也会使窗口不完整，即使查询上限已覆盖全部记录。若所有记录
均能解码，将 `--limit` 提高到至少 `records_total` 可覆盖全部保留记录。增大上限会
将更多记录及其负载载入内存。

覆盖字段描述数据库仍保留的压缩记录。自动清理积压时，压缩记录与取回事件的删除进度可能不同。

## 节省率字段定义

Tokenless 的节省率统一遵循“节省量 ÷ 原始未压缩量”的定义，各字段的差别只在统计口径和负值处理。`tokenless stats` 输出的全部百分比字段定义如下：

| 字段 | 来源 | 计算公式 | 负值处理 |
|------|------|----------|----------|
| `chars_saved_percent` | `stats summary --json`（total 与按操作分组） | (before_chars − after_chars) ÷ before_chars × 100% | 钳制：节省量不会低于 0 |
| `tokens_saved_percent` | `stats summary --json`（total 与按操作分组） | (before_tokens − after_tokens) ÷ before_tokens × 100% | 钳制：节省量不会低于 0 |
| `saved_percent` | `stats summary --compare --json` | (baseline_tokens − tokenless_tokens) ÷ baseline_tokens × 100% | 钳制：节省量不会低于 0 |
| `saved_percent` | `stats diff --json`（每条链路和阶段） | (before_tokens − after_tokens) ÷ before_tokens × 100% | 保留：变大的链路或阶段报告负百分比 |

分母为 0 时，所有字段都返回 0%。

`saved_percent` 出现在两种 Schema 中，基础公式相同，但统计口径与符号处理不同：`--compare` 的值由两次运行的总量（`baseline_tokens` 与 `tokenless_tokens`）计算，Token 增加时钳制为 0%；`stats diff --json` 则为每条链路和每个阶段各报告一个 `saved_percent`，由该对象自身的 `before_tokens` 与 `after_tokens` 计算，允许为负。示例：before=100、after=150 Token 时，`--compare` 报告 0%，`stats diff` 报告 -50%。

文本输出中的 `Saved: N tokens (X%)` 对应 `tokens_saved_percent`：分母是同一批记录 `before_tokens` 之和，即原始未压缩大小，而不是会话总消耗，也不是任何提供商侧缓存指标。

> `tokenless-stats` 不会输出 `savings_rate`、`cached_tokens`、`total_cached_tokens` 字段，也不采集模型提供商的 prompt-cache 命中数据。如果其他工具的报告里出现按 `cached_tokens ÷ total_tokens` 计算的 `savings_rate`，该数字描述的是提供商侧 prompt-cache 命中占比，不代表 Tokenless 压缩节省，也不是 `tokenless-stats` 产出的。

## 查看单条记录

列出最近记录：

```bash
tokenless stats list
tokenless stats list --limit 50
```

输出中的 `[ID:<n>]` 是记录 ID。查看某次压缩的完整前后文本：

```bash
tokenless stats show <record-id>
```

解释该记录的估算节省和内容变化：

```bash
tokenless stats diff <record-id>
tokenless stats diff <record-id> -U 5
tokenless stats diff <record-id> --json
```

当两端都是合法 JSON 时，`diff` 会在展示前对对象 key 排序，因此只改变 key 顺序的差异不会显示；存储内容本身不会被修改。需要查看原始 Payload，或 diff 提示内容缺失、过大时，使用 `stats show`。

分析一个 Session 内可确认衔接的端到端阶段：

```bash
tokenless stats diff --session <session-id>
tokenless stats diff --session <session-id> --sort time
tokenless stats diff --session <session-id> \
  --tool-use-id <tool-use-id>
```

Session 总览只包含指标。tool-use 报告会显示内容差异；只有 session/tool-use ID 相同，并且上一阶段存储的输出与下一阶段输入完全一致时，连续的 active 阶段才会串联。断开的阶段、dry-run 记录及缺少 tool-use ID 的记录保持独立，避免重复计算中间输入。

对于 dry-run 记录，`after` 表示预测压缩大小，`emitted` 仍是原始 `before` 大小。无估算节省的操作不会入库，因此 Session 报告只覆盖节省记录。

> 本地统计包含完整工具文本。不要把 `stats show` 输出粘贴到公开 Issue、共享日志或不受信任的聊天中。详见[配置与数据隐私](configuration-and-privacy.md)。

## 为什么没有记录

以下情况不会新增统计记录：

- 压缩后估算 Token 数没有下降。
- `stats_enabled=false` 或 `TOKENLESS_STATS_ENABLED=0`。
- Adapter 没有启用或旧 Agent 会话尚未重启。
- Hook/Plugin 无法找到 `tokenless`。
- 输入没有经过 Tokenless 支持的 Hook。

追加型 Adapter 即使让宿主保留了原始结果，也可能产生统计记录。Codex 避免了这种歧义：宿主无法替换原始输出，因此其 PostToolUse Hook 不执行压缩，也不记录响应候选。Codex 的节省应通过 RTK 重写记录衡量。

先运行：

```bash
tokenless stats status
anolisa adapter status tokenless
```

继续参阅[启用后没有产生统计记录](troubleshooting.md#启用后没有产生统计记录)。

## 运行仓库参考负载

源码树提供了确定性的 fixture，用于比较不同 Tokenless 版本的压缩行为。在 Linux 上，
进入 ANOLISA 源码中的 `src/tokenless/benchmark/l1-compressor` 后运行：

```bash
cargo run --release --locked --bin compression_rate -- --json
```

报告使用仓库内置的
`src/tokenless/benchmark/l1-compressor/fixtures/tool_response.json` 和
`src/tokenless/benchmark/l1-compressor/fixtures/schema_search.json`，并应用当前检出源码的
默认压缩配置。fixture 由 `python/gen_fixtures.py` 生成，不含随机数、逐字节可复现。
保留值的实现（commit `daf42d758`，PR #8814）产生以下参考快照。fixture 字节与
Tokenless 0.8.2（`a30575361`）的快照保持一致。紧凑响应现在用于验证内容保留：全部
20,813 字节原样保留，JSON 单独节省率从删除诊断字段时的 36.3% 降为 0.0%。该快照同时
包含 `toon-format` 0.7.0（TOON spec v4.4）升级，只有 TOON 相关行上升：对未压缩的
canonical 响应做 TOON 编码的节省率从 17.0% 升到 17.6%，full_stack 从 18.8% 升到
19.5%。另一个压缩率回归用例将同一组值格式化后输入，验证真正的格式压缩且无遗漏；
专项测试覆盖记录缩减以及字符串、数组和深度限制。

当前源码报告的主指标位于 `component_domains`，使用 `o200k_base`。
历史 bytes/4 快照只是 `legacy_estimates` 下的辅助估算；路径调整不会重新测量
或将原快照数值重标为新口径。

可选的 Headroom 单组件比较先导出私有样本：
`cargo run --release --locked --bin component_cases -- --output reports/components.json`。
`assets/worker/headroom_components.py` 可通过 `--fact-checker` 指定该
`component_cases` 二进制，或自动查找 `target/release/component_cases`。
它通过私有 stdin 调用 `--check-facts-stdin`，共用包括 Unicode 属性在内的
Rust 正则规则，stdout 只输出检查成绩。缺少检查器支持时，受影响行明确记为未验证，
不归咎于比较产品。搜索检查保留文件路径/行号身份，仅规范化命中正文。
仅 Token 数相等不能证明候选与 Runtime 的输出相同。

| JSON 字段 | 独立测试阶段与输入 | 节省率 |
|---|---|---:|
| `legacy_estimates.canonical.response.savings_pct` | 对 canonical 响应执行响应压缩 | 0.0% |
| `legacy_estimates.canonical.schema.savings_pct` | 对 canonical Schema 执行 Schema 压缩 | 47.3% |
| `legacy_estimates.canonical.response.toon_only_savings_pct` | 对未压缩的 canonical 响应执行 TOON 编码 | 17.6% |
| `legacy_estimates.canonical.schema.toon_only_savings_pct` | 对未压缩的 canonical Schema 执行 TOON 编码 | -2.3% |

同一份报告还保留两个 canonical fixture 的叠加估算（`legacy_estimates.stacking.configs`），
分母是二者合并后的基线（5,551 估算 Token），因此单项行会低于上面的独立节省率：

| 配置 | 运行内容 | 节省率 |
|---|---|---:|
| `response_only` | 仅响应压缩 | 0.0% |
| `schema_only` | 仅 Schema 压缩 | 3.0% |
| `schema_response` | Schema + 响应叠加 | 3.0% |
| `response_toon` | 响应压缩 + TOON | 16.5% |
| `toon_only` | 对原始 Payload 仅做 TOON 编码 | 16.3% |
| `full_stack` | Schema + 响应 + TOON | 19.5% |

含 TOON 的叠加行是不做门控的度量（benchmark 无条件执行 TOON 编码）；部署中的
Runtime 只在 TOON 能减少估算 Token 数时才采用它，因此部署结果与这些行可能略有
差异。TOON 独立测试出现负数，表示编码后反而变大。Active 模式下，Runtime 会在
候选结果没有减少估算 Token 数时输出原始 JSON。快照数字只属于测量时的确切 commit；
压缩率随版本演进，升级后请重新运行报告，引用数字时注明 commit 或版本。

如需完整的质量/对抗测试加本报告（跳过 criterion 性能基准，约需几分钟），在同一
目录运行 `./run-benchmarks.sh --quick`。

这是一组回归参考负载，不是承诺的生产压缩率范围。响应 fixture 是特意构造的、已经
紧凑序列化的合成数据。`legacy_estimates` 快照只使用一个响应和一个 Schema，
以近似 `ceil(bytes / 4)` 规则估算；当前 `component_domains` 使用真实 Tokenizer
覆盖多个内容域。两者都不认证 Adapter 行为以及工具数据在完整
会话中的占比。因此，这组结果只用于确认同一源码版本的行为是否相近；评估真实工作
负载时，应使用有代表性的自有 Payload，并执行下文的 dry-run 双跑。详细口径见
[benchmark 方法与限制](../../../../src/tokenless/benchmark/l1-compressor/README.md#methodology)。

## 用 dry-run 做双跑对比

dry-run 会计算压缩结果和预测节省，但向调用方返回原文。要对同一输入做最小可重复对比：

```bash
TOKENLESS_COMPRESSION_ENABLED=0 \
  tokenless compress-response -f response.json \
  --session-id baseline-run

TOKENLESS_COMPRESSION_ENABLED=1 \
  tokenless compress-response -f response.json \
  --session-id active-run

tokenless stats summary --compare baseline-run active-run
```

机器读取：

```bash
tokenless stats summary \
  --compare baseline-run active-run \
  --json
```

注意：

- `--compare` 必须提供恰好两个 Session ID，顺序为 baseline、active。
- 任一 Session 没有记录时，命令以错误退出，而不是报告 0% 节省。
- `--limit` 必须为正整数。`--limit 0` 会在解析阶段被拒绝，而不会被误报为 Session 缺失。
- baseline 应为 dry-run，active 应为真实压缩；模式不匹配时 CLI 会告警。
- 对真实 Agent 任务做对比时，应尽量使用相同输入、工具版本和环境。
- dry-run 仍会把压缩前后文本写入本地统计数据库。
- dry-run 不创建 Stash 条目，也不会关闭 RTK 重写。RTK 写入的记录没有显式 mode，读取时按 active 处理，因此可能触发基线模式警告。

## 正确解释节省率

各百分比字段的定义见[节省率字段定义](#节省率字段定义)。`stats summary` 中的压缩率只针对 Tokenless 经手的 Payload。估算会话总体收益时，可以使用：

```text
总体估算节省率
= Tokenless Payload 压缩率 × 工具 Payload 占会话总 Token 的比例
```

例如，Payload 压缩率为 60%，但工具 Payload 只占会话总 Token 的 20%，则总体估算收益约为 12%。这个结果仍不是提供商账单保证值。

## 压缩率的适用场景

压缩率取决于 Payload 中有多少可移除内容，不同场景差异很大：

- **收益高**：返回大量统一结构记录的工具（列表、表格、搜索结果），含大量格式空白或重复结构开销的 JSON，或描述冗长的 Schema。
- **收益中等**：Shell 输出只有超过 Layer 2 阈值（字符串 65,536 字符、数组头部窗口 128 项、深度 8）的部分才会被截断；未超过时，改变 Payload 的主要是无损格式压紧和记录缩减（至少 33 条记录的对象数组）。
- **收益接近零**：短于 200 字符最小门禁的响应；已足够紧凑、没有冗余的 JSON；任何没有变小的输入（尺寸保护会保留原文）。
- **不参与压缩**：内容读取类工具输出（Read/Glob/Grep 及别名，原生 Grep 的搜索路径共享窄例外除外）和文件内容类结果。构建/测试日志、CSV/TSV 表格和受支持的 API 搜索结果列表有各自的压缩器；Git Diff 压缩在输出可文本替换时默认开启（`TOKENLESS_DIFF_COMPRESSION_ENABLED=0` 关闭）：Stage 1 无需恢复即可无损剥离无歧义外围展示 ANSI（外围清理后仍含残余 SGR 的带色 Git Diff——含默认 `+` sign-split 帧——在无恢复时整份原样透传），Stage 2 则需 Stash 恢复能力以清理全 hunk 一致的 Git `+` sign-split、按单文件 Stash 折叠高体积低信噪文件段，并在去 ANSI 后非折叠代码达到 `>= 1,500` Token 且净多省 `>= 250` Token 时裁剪未变更上下文；来自命令输出的标准英文 `git status` 默认启用 Stage 1 无损压紧且无需 Stash 与恢复能力（`TOKENLESS_VCS_STATUS_ENABLED=0` 关闭并将 wire 标签回退为 `plain_text`）；来自命令输出的标准 `git log` / `git show --stat` 默认启用两阶段压缩（`TOKENLESS_VCS_LOG_ENABLED=0` 关闭并将 wire 标签回退为 `plain_text`）：中小型日志（`<= 10` 条 commit 或 Stage 1 `< 1,500` Token）或无恢复宿主走零 Stash 无损 Stage 1，大型日志且相对 Stage 1 净多省 `>= 500` Token 时进单 Key Stash Stage 2 折叠散文正文并保留完整 SHA、`Merge:` 父提交、主题、关键 trailer 与全部文件名；来自命令输出或 API 响应的完整 HTML 文档默认转写为 Markdown，`TOKENLESS_HTML_EXTRACTION_ENABLED=0` 关闭；来自命令输出或 API 响应的 Playwright MCP 无障碍快照默认无损重编码为 TSV 记录表，`TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` 关闭（chrome-devtools-mcp uid 快照仅识别、原文直通）；混合工具输出通过 `TOKENLESS_MIXED_CONTENT_ENABLED` 显式开启 typed-region 压缩；其他纯文本、Stack Trace 和源码目前原样透传。

参考数字总是属于测量时的确切 commit——可复现负载、当前快照及其限制见上文[运行仓库参考负载](#运行仓库参考负载)。实际会话收益还需乘以工具 Payload 占会话总 Token 的比例，见[正确解释节省率](#正确解释节省率)。完整触发规则见[用户手册 · 压缩的触发条件与阈值](index.md#压缩的触发条件与阈值)。

## AgentSight 本地展示

AgentSight 的 Token savings 页面可以只读聚合 `~/.tokenless/stats.db`。两者由同一用户运行，且 AgentSight 能访问该数据库时，不需要通过 SLS 才能看到本地 Tokenless 统计。

安装后可先确认：

```bash
test -r ~/.tokenless/stats.db
```

AgentSight 的安装和 Dashboard 使用方式见[AgentSight 用户指南](../agentsight/index.md)。

## SLS JSONL

SLS 是独立的外部采集通道，不是 AgentSight 读取本地统计的前置条件。

默认行为：

- `sls_enabled=true`。
- 默认目标为 `/var/log/anolisa/sls/ops/tokenless.jsonl`。
- Tokenless 只在目标文件已经存在时追加；不存在时静默跳过。
- 文件由 ANOLISA SLS/Logtail 设施创建、轮转和删除。
- SLS 记录只包含度量与标识，不包含压缩前后的原文。
- 每条记录带 `tokenless.compression.mode`：输出压缩结果时为 `active`；输出原文、节省量只是预测值时为 `dry-run`。统计节省总量时应像 `stats summary` 一样排除 `dry-run` 记录。该字段出现之前写入的旧记录没有这个键，缺失时应按 `active` 处理，不要直接丢弃该行，以免少算历史节省量。
- 当 Agent 宿主或 Adapter 向 Tokenless 的运行环境注入 W3C `traceparent` 时，记录还会带上 `tokenless.trace_id` 和 `tokenless.span_id`，AgentLoop 这类可观测后端因此可以把节省量归因到产生它的 trace。该变量不会被自动写入 —— OpenTelemetry 只在进程内 carrier 中保存 active span —— 因此启动方没有注入可用 trace context 时这两个字段不会出现。
- 随包提供的 RTK 统计写入器只把 `rewrite-command` 记录写入本地 SQLite，不会调用 SLS Writer。

自定义测试文件：

```bash
touch /tmp/tokenless-sls.jsonl
TOKENLESS_SLS_ENABLED=1 \
TOKENLESS_SLS_PATH=/tmp/tokenless-sls.jsonl \
  tokenless compress-response -f response.json

tail -n 1 /tmp/tokenless-sls.jsonl | jq .
```

把一次运行与启动方所在的 trace 关联起来。示例直接在命令行写入该变量，宿主或 Adapter 在启动 Tokenless 前需要做的正是这件事：

```bash
touch /tmp/tokenless-sls.jsonl
TRACEPARENT=00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01 \
TOKENLESS_SLS_ENABLED=1 \
TOKENLESS_SLS_PATH=/tmp/tokenless-sls.jsonl \
  tokenless compress-response -f response.json

tail -n 1 /tmp/tokenless-sls.jsonl | jq '."tokenless.trace_id", ."tokenless.span_id"'
```

`TOKENLESS_SLS_PATH` 必须位于 `/var/log/` 或 `/tmp/` 下。生产 SLS endpoint、认证和 Logtail 配置属于平台运维配置，不在 Tokenless 用户指南中展开。

## 清理统计

先确认不再需要历史对比：

```bash
tokenless stats clear --yes
```

这会清空统计记录，但不会禁用后续记录。停止新增记录：

```bash
tokenless stats disable
```

`stats disable` 只关闭本地 SQLite 统计，不会关闭 SLS。完整开关关系见[配置与数据隐私](configuration-and-privacy.md)。
