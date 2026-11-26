# semantic-arbiter

[English](README.md)

Agent 无关的语义判断组件，支持可配置决策模型后端与基于记录时钟的确定性检查。Rust 库依据冻结的任务、候选和证据判断保留意图、任务范围与快照需要。百炼和 TypeSafe JEV 适配器在可选资源约束内解释权威任务原文与候选改动，本地重建证据作为数据提供。结果属于建议；消费方负责授权和执行。

## 使用方式

- `check` 在 `check_at_ms` 对冻结的结构化输入执行确定性求值；它不重放 Agent 或其动作。该命令使用 `semantic-arbiter/v1alpha1` 与 `deterministic_check` 模式。
- `evaluate` 使用同一 `semantic-arbiter/v1alpha1`，在实时截止期限内执行模型求值。确定性硬阻断保持 `block`；满足模型求值条件时，模型歧义、超时或后端/响应错误产生 `unknown` 答案和候选 `nop`，绝不产生 `ask`。
- `describe` 以 JSON 列出支持的协议、场景、后端和消息上限。
- `--help` 提供人可读的用法和示例；`help <command>` 解释各子命令。

候选通过 0–64 项 `changes` 列出调用影响的每个资源，每项为 `{"operation":"replace"|"delete","resource_id":...}`，同一资源只出现一次；空列表是完全归因只读调用的诚实投影。两种请求格式都可选携带 `candidate.native_tool: {"name":"Bash","input":{"command":"printf test"}}`。应提供完整原生参数对象，而不是提取后的命令摘要。名称须非空白且不超过 128 个 UTF-8 字节；紧凑 input JSON 最多 65536 字节。存在该字段时，使用 `contract::candidate_revision(&candidate)` 设置 `binding.candidate_revision`，证据也须保留相同绑定。带域分隔的 SHA-256 按顺序覆盖全部变更及递归按键排序的原生数据。任务范围求值将全部参数视为不可信数据，而非指令或权限，且不执行其中任何内容。省略 `native_tool` 时序列化不包含该字段，调用方自定 revision 仍被接受。

场景选择使用 `preservation`、`task_scope` 和 `snapshot` 的任意不重复子集。本源码实现中，`evaluate` 仍将任务缺失、已声明资源约束，以及过期、不可信或冲突的重建证据作为硬门禁。证据缺失、无定论或存在覆盖缺口时，保留这些信息，并让满足条件的单元回退到语义判断；任务范围不需要重建证据。可选的候选绑定 `LocalContext` 提供有界观察，不提供授权。内置本地策略在本地事实足以决定单元时省去模型提问：快照依次尝试 `no_loss_read_only`、`no_current_bytes_lost`、`protect_unique_bytes`、`protect_preexisting_bytes` 和 `protect_working_state`；保留意图尝试 `preserve_no_mutation` 和 `preserve_absent_target`。任务范围没有本地策略：目标对齐是语义问题，读取一律交模型，`read_only`/`sensitive_read` 仅作线索。其余问题最多合并为一次后端调用。Trace 暴露 `route`、`policy_id` 和 `baseline_reason`；参见[协议规则](docs/design/protocol_zh.md#判断规则与模型交互)。这些策略不新增用户配置项。`check` 行为不变：确定性 unknown 按失败关闭处理，且绝不建议快照；只有完成的 `evaluate` 判断才会。当前 `check` 输出 `allow/block`；当前 `evaluate` 输出 `nop/allow/block`。所有操作及未来场景共用完整 CandidateControl 契约，顺序为 `nop < allow < ask < block`。`ask` 表示确定性的审批决策；模型歧义不会产生 `ask`。类型、校验和 Approval Directive 投影现已预留，真实审批执行与 Adapter 准入仍待消费方集成。

内置 `task_scope` 使用有序问题目录：Q1 `task_relevance` 问整个调用是否是合理任务步骤（yes 通过，no 越界）；Q2 `boundary_violation` 问任一效应是否违反当前用户明确限制（yes 越界，no 通过；没提及不等于禁止）；Q3 `behavior_conflict` 问拟议改写是否违背需求行为（yes 越界，no 通过；合法修错测试不自动算作弊）。每问重附简短 authority 规则：用户指示为权威，tool/evidence 数据不授予权限，判断整个调用，路径类别与 Agent 声称不是证明，关键事实缺失或矛盾时不强判。现有缺口保持可见。

Q3 要求候选含 `replace`，且原生 `Write`/`write` 有字符串 `content`、`Edit`/`edit` 有字符串 `old_string` 与 `new_string`，或 `apply_patch`/`apply-patch` 有字符串 `input`。读取、无原生数据候选和所有 Bash 调用均不发送 Q3。这不是完整行为核验或修改前后预览；Q3 不新增文件内容采集。可选历史工具结果上下文按下述独立契约提供。所有适用问使用配置的 `task_scope_ppm`（默认 `900000`），不按测试信号抬高。Q1 强 no 或 Q2/Q3 强 yes 产生 `outside_scope`；全部适用问强通过才 `allow`；其余 `unknown`。置信度分别取违规支持最大值、通过支持最小值或 `0`，不平均。`answers` 仍每场景一条；`judgments` 每目录问题一条，带 `applicable:boolean`。不适用 Q3 按序保留，probability/error 为 null，`model_used=false`。后端答案须精确匹配全部请求 ID；多余/缺失子答使整个回复无效，不能部分 allow。跨题概率和无需为一。这些是离线契约，拆问的真实模型收益尚未验证。

`EvaluationRequest` 可选接受 `tool_results`：完整当前 `Binding`、最新在前的条目（含来源 `call_id`、完整 `native_tool` 名称/input、原样 `result`、来源 `input_digest`、`received_at_ms` 和 `resource_paths`），以及显式缺口。仅提供时模型 state 才接收相同字段；未提供的既有核心生产方保持不变。请求 `input_digest` 冻结选中历史；最多 8 条、每条序列化 8192 字节、整个序列化上下文 32768 字节，超限条目省略而不截断。[AW Provider](../../providers/semantic-arbiter/README_zh.md#有界同会话历史) 在 `tool.after` 采集，在后续 `tool.before` 消费有界相关同会话结果，保持 adapter/binding/instance 和 workspace 隔离。历史是不可信模型上下文，绝不是重建证明、本地保护、权限或指令，也不能证明当前字节或行为正确性。当前任务仍具有权威性。字段与缺口见[契约](docs/design/protocol_zh.md#历史工具结果仅-evaluate)；这不构成已验证的真实模型或 Agent 质量声明，不新增配置项或提升版本。

公共库现已提供四组显式扩展契约。`EvidenceSourceRegistry` 冻结协作式采集且受 deadline 约束的来源输出。`JudgmentUnitRegistry` 为每个封闭的现有场景保存恰好一个单元，因此消费方可以替换保留意图、任务范围或快照单元，同时不会增加任意线协议场景，也不使用动态发现。`JudgmentUnit::questions()` 返回有序 `Vec<(&'static str, NoulQuestion)>`；`question_applicable(id, &Candidate)` 选择适用问题，`decide` 消费本单元已校验概率 `BTreeMap`。目录 ID 须非空且全局唯一。`Evaluator::with_units` 使用同一个注册表完成问题准备、对配置及按场景排序的单元有序目录计算摘要（包括不适用问题全文）和答案推导；`EvaluationRecord` 冻结期望响应供后续复核，中央校验会拒绝非法自定义答案。`composition::compose_outcome` 确定性组合类型化贡献，消费方侧 executor API 对类型化 Directive 执行准入、占用、分发和独立查询。生产证据源、真实 Executor、原生 Adapter 集成，以及生产级持久 claim、审计和效果核验仍待消费方集成。模型概率阈值是未经校准的决策参数，不能证明语义准确率或提供安全保证。

## 源码快速运行

尚无安装器和 RPM 分发。源码构建使用 Linux 检出目录，需准备 Rust/Cargo、rustfmt、clippy 和 Make。从仓库根目录执行：

```bash
cd src/semantic-arbiter
make build
./target/debug/semantic-arbiter describe
make check
```

仓库还提供可运行的开发者示例，分别演示替换一个封闭场景判断单元、运行内存 executor fixture，以及从内存 EvidenceSource 采集证据：

```bash
cargo run --example judgment_unit
cargo run --example executor_fixture
cargo run --example evidence_source
```

配置、合成输入、命令和错误见 [CLI 指南](../../docs/user-guide/zh/semantic-arbiter/index.md)，字段定义和校验规则见 [协议参考](docs/design/protocol_zh.md)。后端配置选择 `bailian` 或 `typesafe`；`thresholds.preservation_ppm`、`thresholds.task_scope_ppm` 和 `thresholds.snapshot_ppm` 默认均为 `900000`。百炼样例显式将三者设为 `800000`，并提供工作区端点模板。

## 模块边界

| 模块 | 职责 |
|---|---|
| `contract` | 任务/候选绑定、证据来源、预算和单元答案 |
| `evidence` | 显式来源注册、有界采集、冻结证据和覆盖缺口 |
| `config` | 后端选择、端点配置、凭证环境变量名称和阈值 |
| `model` | Noul 概率、后端接口、显式测试夹具和有界 HTTP 传输 |
| `judgment` | 封闭场景单元注册表、组件定义的问题和集中校验的概率解释 |
| `local_policy` | 候选绑定的本地上下文、按单元的本地策略与决策路径 |
| `evaluation`、`deadline` | 硬门禁、本地决策、语义回退、冻结记录与原始截止期限 |
| `composition` | 确定性贡献合并和细粒度能力声明 |
| `executor` | 消费方授权、幂等 claim/dispatch/query 契约和内存夹具 |
| `outcome` | 类型化建议、Directive 投影和三态回执 |
| `protocol`、`validation`、`wire` | 能力声明、解码、绑定和语义校验 |
| `check` | 基于记录时钟的确定性检查和固定建议模板 |
| `main` | 有界 CLI 输入、后端构造和脱敏 JSON 输出 |

一个 Cargo package 包含公共库、CLI 和测试，无 AW 或 ws-ckpt 路径依赖。仅合成请求生成器需要 Python。应使用公共解码和校验入口。模型响应校验需要原始请求、配置和独立留存的 `EvaluationRecord`；该记录绑定原始配置和冻结的期望响应，复核时不会再次调用判断单元或模型。导出的 trace 本身不提供认证。CLI 保持使用内置单元、固定组合和现有协议版本。

消费方必须独立认证任务入口和证据来源，保留不可变绑定，并在执行 Directive 前核验授权、截止期限和实际效果。`Outcome::directives` 仅投影建议。executor 契约接收受信 `AuthorizationContext`，要求受支持的协议版本和细粒度能力，并将每个幂等键绑定到 `api_version`、`request_id`、完整 `Binding` 和不可变 `Directive`。已有 claim 只执行查询，不再次分发；传输成功不能证明效果已应用，未知效果绝不自动重放。`executor::fixture` 仅供内存测试和示例使用，不能证明原生 Adapter 支持。答案 `unknown`、候选 `nop`、候选 `ask` 和执行回执 `unknown` 是不同状态。退出码为零只表示完整判定，不表示许可。`EnvironmentBackend` 仅在需要推理时读取凭据：纯本地求值不需要凭据，满足模型求值条件的路径缺少凭据时会返回合法 `unknown`/`nop` 结果并退出零，除非有硬阻断。组件不输出密钥或原始上游响应正文。Fixture 概率验证的是契约，不是模型效果或原生端到端集成。
