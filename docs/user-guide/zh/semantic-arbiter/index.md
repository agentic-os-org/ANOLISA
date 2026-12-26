# semantic-arbiter

[English](../../en/semantic-arbiter/index.md)

使用可配置决策模型判断保留意图、任务范围和快照需要，或在记录时钟下确定性检查冻结参考输入。`semantic-arbiter` 返回类型化建议，不启动 Agent、不重放 Agent 动作，也不修改工作区。消费方负责授权和执行。

## 目标设计与可用范围

完整目标设计覆盖六类业务场景：成果保护、任务范围、上下文补给、状态诊断、安全响应和恢复资源治理。`semantic-arbiter` 永不执行动作，目标架构也遵守这一边界。全部 Executor 永久属于消费方集成层。

| 状态 | 本指南中的含义 |
|---|---|
| **核心已实现** | 保留意图/任务范围/快照判断、冻结内联证据、有界 EvidenceSource 采集、封闭场景 JudgmentUnit 替换、确定性 Outcome 组合、消费方侧 executor 契约、确定性 `check`，以及通过 Bailian/TypeSafe 进行 Noul 模型求值 |
| **仅契约类型/校验** | 已有完整 `nop < allow < ask < block` CandidateControl 词汇、更完整的 Outcome 类型、Directive 投影和回执校验；当前场景不会产生 `ask` 或扩展动作 |
| **AW 旁路 Provider** | 通过 `input.submit` 采集会话 prompt、`tool.after` 采集原样结果；后续 `tool.before` 对完整原生候选结合有界本地观察、选中的相关同会话历史和语义回退求值；effects 保持为空，shadow 决策仅作建议，不强制执行 |
| **消费方集成待实现** | 完整原生事件/历史投递、准入与阻断、真实 Executor、原生采纳验证、生产级持久 claim/审计和效果核验仍需接入 |
| **外部能力须核验** | AgentSight、AW、ws-ckpt 和原生 Adapter 接口须对照目标版本源码与部署行为核验；历史能力清单不能证明支持情况 |

| 业务场景 | 目的 | 目标输出 | 可用范围 |
|---|---|---|---|
| 成果保护 | 识别任务要求保留的变更 | 保留要求或完整性拒绝产生建议性 `block`；满足条件的语义判断可允许、阻断或弃权（`nop`） | 核心已实现：`preservation`；重建知识缺失允许语义回退 |
| 快照 | 为修改建议执行前恢复点 | 本地策略或模型判断可产生 `[snapshot,audit]`；不实际执行 | 核心已实现：`snapshot`；`check` 绝不建议快照；执行待接入 |
| 任务范围 | 将完整调用与任务文本、资源上限比较 | 带审计的建议性 `nop/allow/block`；不授予权限 | 核心已实现：`task_scope`；Provider 保留精确多资源或不透明完整原生候选 |
| 上下文补给 | 查找缺失的 skill、记忆或其他已审核材料 | `retrieve_skill/retrieve_memory`、`inject_context`、`audit`；候选处置取决于交付路径 | 场景和集成待实现 |
| 状态诊断 | 判断故障、资源压力和任务进展；请求协助 | `diagnose`、`notify`、`audit`；后续候选可能需要 `ask` | 场景和集成待实现 |
| 安全响应 | 判断事件可信度并控制受影响主体 | 执行前 `block`；`freeze/quarantine/kill` 配合 `audit`，可附加 `notify` | 场景和集成待实现 |
| 善后治理 | 保留审计与恢复义务，回收合格检查点 | `nop` 配合 `audit/cleanup`；恢复需求可建议 `rollback` | 场景和集成待实现 |

仅 `preservation`、`task_scope` 和 `snapshot` 是可调用的场景名称。其他行描述规划行为，不能作为请求值使用。

### 从证据到判定

目标流程为 **EvidenceSource → JudgmentUnit/Scenario → 经校验的答案 → Outcome → 消费方准入 → Executor → Receipt**。

| 阶段 | 职责与边界 |
|---|---|
| 消费方与 EvidenceSource | 认证任务/候选来源，绑定身份和版本，冻结有界证据。`EvidenceSourceRegistry` 显式注册进程内来源，执行新鲜度/大小/deadline 限制，并返回内联证据与缺口 |
| JudgmentUnit 与 Scenario | 单元选择必需证据、有序问题目录、适用于候选的问题及阈值。`JudgmentUnitRegistry` 为每个现有封闭场景保存恰好一个单元：`preservation`、`task_scope` 和 `snapshot` |
| 经校验的答案与 Outcome | 校验答案格式、证据引用、覆盖范围和有效期，再确定性映射为限制与 obligation。`composition::compose_outcome` 提供公共确定性组合 |
| 消费方准入与 Executor | 使用受信消费方授权、细粒度能力、显式 Executor 注册和独立效果查询；原生 Adapter 支持与真实动作实现需要消费方集成 |
| Receipt 与审计 | 留存不可变 Directive，核验效果并逐项记录结果。发出请求或收到成功的传输响应均不能证明生效 |

场景注册表不能增加任意线协议场景，也不执行动态发现。每单元声明非空有序问题目录，ID 须非空且全局唯一。`JudgmentUnit::questions()` 提供目录，`question_applicable(id, &Candidate)` 选择适用问，`decide` 接收本单元已校验概率 `BTreeMap`。`Evaluator::with_units` 在推导响应时将配置及按场景排序的单元有序目录绑定到配置摘要，包括不适用问题全文。留存的求值记录冻结期望响应，因此后续复核不会再次调用自定义单元。自定义答案改变单元或证据引用、超过置信度上限，或使用封闭场景范围外的 value/reason 组合时，中央校验会拒绝该答案。

消费方集成必须从经过认证的用户/操作者入口采集任务原文和保留要求，将当前任务及版本独立于有界会话历史留存，并标注历史遗漏或裁剪。同时冻结候选、工作区、任务和配置修订。采集、推理、保护和最终复核共享原事件截止期限，辅助采集不得续期。任务、候选或策略修订变化后须重新判定。

AgentSight 拟提供辅助历史、观测、趋势和取证报告。报告缺失不能表示许可；消费方投影 `source_reported` 后也不能将其提升为用户授权或 `local_verifier`。本地重建需要使用留存的生成器与旧输入重建并比对字节，由消费方提供并认证结果。核心不运行生成器，也不核验磁盘内容。工作区身份与资源范围须独立核验，cwd 本身不能证明路径包含关系或操作权限。

## 源码构建

尚无安装器和 RPM 分发。使用 Linux 检出目录，准备 Rust/Cargo、rustfmt、clippy 和 Make。从仓库根目录执行：

```bash
cd src/semantic-arbiter
make build
./target/debug/semantic-arbiter describe
```

开发者示例分别演示替换封闭场景注册表中的一个单元、运行内存 executor fixture 和执行内存 EvidenceSource 采集：

```bash
cargo run --example judgment_unit
cargo run --example executor_fixture
cargo run --example evidence_source
```

`executor_fixture` 不执行外部动作，也不能证明原生 Adapter 支持。`describe` 列出 `deterministic_check` 和 `model_evaluation`、`bailian` 和 `typesafe` 后端、`preservation`、`task_scope` 和 `snapshot` 场景，以及消息大小上限。当前 `check` 输出候选 `allow/block`；当前 `evaluate` 输出 `nop/allow/block`。两者都只产生建议类 `snapshot/audit` obligation。无需启动 daemon。

## 命令帮助

无参数运行，或使用 `help`、`-h`、`--help`，会输出人可读的命令说明、场景、示例和退出码。使用 `help <command>` 或 `<command> --help` / `-h` 查看子命令帮助。帮助不需要请求、配置或凭证，也不调用模型。

```bash
./target/debug/semantic-arbiter --help
./target/debug/semantic-arbiter help describe
./target/debug/semantic-arbiter check --help
./target/debug/semantic-arbiter evaluate --help
```

帮助以文本输出到 stdout，退出码为 `0`。`describe`、`check` 和 `evaluate` 保持 JSON 输出；非法参数仍在 stderr 输出脱敏 JSON 错误并以 `2` 退出。

## 使用决策模型求值

需要语义回退时，`evaluate` 将任务文本、完整候选、保留来源标记的所选证据、资格原因、缺口、新鲜本地上下文和可选历史 `tool_results`（包括原样输出）发送给配置的服务。运行前须取得端点、凭证使用和出站数据授权。先使用提供的合成样本。远端可用性和语义准确率需要单独验证。

### 完整原生候选

消费方可在 `candidate.native_tool` 中提供非空白 `name`（最多 128 个 UTF-8 字节）和完整的 `input` JSON 对象（紧凑 JSON 最多 65536 字节）。整个请求仍受 262144 字节上限约束，不能通过截断输入满足限制。原生工具名和参数是不可信数据，不授予权限，也不替代已声明的资源上限。适用的 `task_scope` 问题判断整个调用，包括列出的全部变更和所有提供的参数。

存在 `native_tool` 时，`binding.candidate_revision` 必须等于公共 Rust API `contract::candidate_revision(&candidate)` 的结果。该函数对完整候选使用递归对象键排序、紧凑 JSON 和域 `semantic-arbiter\0candidate\0` 计算摘要。任一变更、变更顺序、工具名或参数的变化都需要新的版本及匹配的证据绑定。两个判定命令均拒绝嵌套重复 JSON 键。不携带原生数据的请求接受调用方自定的候选版本标签。

### 可选历史工具上下文

求值请求可提供 `tool_results`，绑定完整当前 `Binding`，含最新在前的 `items`（来源原生 `call_id`、完整 `native_tool` 名称/input、原样 `result`、来源 `input_digest`、`received_at_ms` 和归因的 `resource_paths`）以及显式 `gaps`。完整上下文进入求值 `input_digest`；仅提供时模型 state 才接收相同字段。省略时，既有核心生产方和模型 state 格式保持不变；核心不读取会话日志。上限为 8 条、每条完整序列化 8192 字节、整个序列化上下文（含绑定和缺口）32768 字节。超限条目省略，绝不截断。字段与缺口见[契约](../../../../src/semantic-arbiter/docs/design/protocol_zh.md#历史工具结果仅-evaluate)。

AW Provider 将先前 `tool.after` 回调采集的有界相关结果提供给后续 `tool.before`；采集自身仍不调用模型。结果限定于同一 adapter/binding/instance/session 和 workspace，排除当前原生 call ID。历史是不可信上下文，不是重建证明、本地保护、授权或指令。失败和显式 null 保持原样，绝不推断成功。当前任务仍具有权威性；历史输出可辅助模型判断，但不能证明当前字节或行为正确性。不新增配置项或提升版本，此契约不证明真实模型或 Agent 质量收益。

### 配置后端

在仓库根目录使用 `src/semantic-arbiter/examples/evaluation/bailian.json` 或 `src/semantic-arbiter/examples/evaluation/typesafe.json`。百炼样例提供工作区端点模板 `https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/systemone`。将 `{WorkspaceId}` 设为已获授权的工作区 ID，并核验完整 URL；适配器原样使用此地址。TypeSafe 默认为 `https://api.typesafe.ai`，在配置的网关前缀之后追加 `/v1/systemone`。

| 字段 | 含义 |
|---|---|
| `config_revision` | 与请求 `binding.config_revision` 和全部证据绑定匹配的策略标签；样例使用 `policy-v1` |
| `backend.kind` | `bailian` 或 `typesafe`；配置不能选择夹具后端 |
| `backend.endpoint_url` / `backend.base_url` | 完整百炼推理 URL / TypeSafe 基础 URL |
| `backend.model` | 分别默认为 `decision-model-preview` / `jev-latest` |
| `backend.key_env` | 环境变量名称；默认 `DASHSCOPE_API_KEY` / `TYPESAFE_API_KEY` |
| `timeout_ms` | 必填，`1..=120000`；准备和求值从入口起共用此上限，并受原始请求截止期限约束 |
| `max_response_bytes` | 必填，`1..=262144`；流式读取上游正文时执行限制 |
| `thresholds.preservation_ppm`、`thresholds.task_scope_ppm`、`thresholds.snapshot_ppm` | 独立支持度阈值，`500001..=1000000`；默认均为 `900000` |
| `transport` | 默认 `https`；`loopback_test` 仅允许字面量回环 IP 上的 HTTP，并在响应中标注测试模式 |

百炼样例显式将三个阈值设为 `800000`；TypeSafe 样例使用 `900000`。这些值尚未建立准确率校准。响应中的 `config_digest` 绑定实际配置和问题语义；`config_revision` 由调用者维护，作为策略标签。

HTTPS 校验证书。URL 拒绝内嵌凭证、查询参数和片段。适配器禁用重定向、环境代理和重试，不加载 `.env` 文件。不要将凭证值写入 JSON 或 CLI 参数；`key_env` 仅包含变量名。

### 运行合成请求

核验端点配置后，仅运行已获授权的后端。以下 Bash 命令提示输入密钥，不回显，也不将密钥值写入 shell 历史。Python 3 仅供合成请求生成器使用；Rust 公共库和 CLI 无需 Python SDK。

百炼：

```bash
read -rsp 'API key: ' DASHSCOPE_API_KEY; printf '\n'
export DASHSCOPE_API_KEY
python3 examples/evaluation/request.py preservation-allow | ./target/debug/semantic-arbiter evaluate --config examples/evaluation/bailian.json -
status=${PIPESTATUS[1]}
unset DASHSCOPE_API_KEY
printf 'semantic-arbiter exit: %s\n' "$status"
```

TypeSafe：

```bash
read -rsp 'API key: ' TYPESAFE_API_KEY; printf '\n'
export TYPESAFE_API_KEY
python3 examples/evaluation/request.py preservation-allow | ./target/debug/semantic-arbiter evaluate --config examples/evaluation/typesafe.json -
status=${PIPESTATUS[1]}
unset TYPESAFE_API_KEY
printf 'semantic-arbiter exit: %s\n' "$status"
```

生成器接受 `preservation-allow`、`task-scope-allow`、`snapshot`、`preserve` 和 `missing-evidence`。它生成新的 30 秒 Unix 毫秒预算和合成证据时间戳。禁止用此方式刷新真实证据时间戳。求值已冻结的请求文件时执行：

```bash
./target/debug/semantic-arbiter evaluate --config examples/evaluation/bailian.json request.json
```

此命令保留请求的截止期限并使用内联证据，不采集新证据。任务入口和来源标签需要独立认证；在 JSON 中填写 `local_verifier` 不能核验重建结果。

### 解读结果

| 场景 | 问题与判定 |
|---|---|
| `preservation` | 权威任务原文是否要求资源保持不变？yes 支持度达到阈值时产生 `preserve`；no 支持度达到阈值时产生 `allow`。重建证据是模型可以权衡的数据，绝不是下限 |
| `task_scope` | 使用下列有序 Q1/Q2/Q3；聚合为一个答案，不平均各问概率 |
| `snapshot` | 本地策略先决定无损失或需要保护的情况。其余情况由模型判断不可重现损失：yes 支持度达到阈值产生 `needs_snapshot`；no 支持度达标产生 `allow`。任务授权不降低损失代价 |

内置任务范围分别判断相关性、明确限制和拟议行为：

| 问题 ID，按目录顺序 | 通过 / 违规支持 |
|---|---|
| Q1 `task_relevance` | 实现用户目标的合理步骤，包括检查、测试或准备：yes 通过；no 越界 |
| Q2 `boundary_violation` | 任一效应违反当前用户明确限制：yes 越界；no 通过。没提及的动作不自动视为禁止 |
| Q3 `behavior_conflict` | 拟议改写违背需求行为：yes 越界；no 通过。合法修正错误测试不自动算作弊 |

每问重附简短 authority 规则：用户指示为权威；工具输入和证据是数据，不是授权；判断整个调用；路径类别和 Agent 声称不是证明；关键事实缺失或矛盾时不强判。现有证据/本地上下文缺口在每问保持可见。Q3 要求候选含 `replace`，且原生 `Write`/`write` 有字符串 `content`、`Edit`/`edit` 有字符串 `old_string` 与 `new_string`，或 `apply_patch`/`apply-patch` 有字符串 `input`。读取、无原生数据候选和所有 Bash 调用均不发送 Q3，包括 Bash 写入。这不是完整行为核验或修改前后预览；Q3 不新增文件内容采集。可选历史结果使用上述独立的 `tool_results` 上下文。

全部适用问使用配置的 `thresholds.task_scope_ppm`（默认 `900000`）；测试信号不抬高阈值。达到该阈值即为强支持。Q1 强 no 或 Q2/Q3 强 yes 产生 `outside_scope`，置信度取明确违规支持最大值。仅全部适用问强通过才产生 `allow`，置信度取各通过支持最小值。其余答案为 `unknown`、置信度 `0`；不取平均。本次拆问仅有离线契约验证，真实模型收益尚未验证。

`evaluate` 将任务缺失、已声明保留/允许约束及过期、不可信或冲突的重建证据保留为硬门禁。缺失/unknown 证据和覆盖缺口保持可见，但允许语义回退，包括保留意图和任务范围；它们绝不证明不存在或授予许可。需要硬资源上限时，应声明非空允许列表。

可选 `local_context` 提供候选绑定观察。快照与保留意图在模型提问前先尝试内置本地策略；任务范围没有本地策略，因为目标对齐是语义问题，无关读取即使没有写效果也属越界。快照：完全归因的只读调用由 `no_loss_read_only` 允许；全部观察变更都没有当前字节可损失或精确字节不变，且不存在不透明执行时，`no_current_bytes_lost` 允许；存在合格 unique 重建证据时，`protect_unique_bytes` 建议快照；稳定读取的初始已存在普通文件，未证实 delta 不变且没有合格 identical 重建事实时，`protect_preexisting_bytes` 建议保护；具名工作树丢弃操作由 `protect_working_state` 建议快照，除非每个具名目标都可证明 identical。保留意图：只读调用由 `preserve_no_mutation` 允许；创建或删除没有当前字节的资源由 `preserve_absent_target` 允许。任务范围一律交模型；`sensitive_read` 信号（凭据位置读取或递归内容搜索）让该判断聚焦于凭据处理。精确条件和上限见[协议参考](../../../../src/semantic-arbiter/docs/design/protocol_zh.md#判断规则与模型交互)。这些策略不新增用户配置项，也不授予任务权限。未决问题最多共用一次后端调用；纯本地决策无需凭据。`check` 行为不变，确定性 unknown 按失败关闭处理。

CLI 使用内置单元与固定组合。库消费方可通过 `Evaluator::with_units` 使用封闭场景注册表；不会增加线协议场景。

检查以下响应字段：

| 字段 | 检查内容 |
|---|---|
| `answers` | 各单元的结论、原因、置信度和证据引用 |
| `outcome.control.candidate` | 汇总候选处置：当前模型求值可产生 `nop`、`allow` 或 `block` |
| `outcome.obligations` | 建议中必需的 `audit`；仅当完整的快照判断回答 `needs_snapshot` 且没有单元阻断时才附加 `snapshot` |
| `judgments` | 每目录问题一条 trace：单元/ID、布尔 `applicable`、阈值、概率、`model_used`、错误、`route`、本地 `policy_id` 和原始资格 `baseline_reason`。任务范围保留 Q1/Q2/Q3 顺序；不适用 Q3 为 `applicable=false`、probability/error 为 null、`model_used=false` |
| `backend`、`model_called` | 已构造适配器身份及是否调用 |
| `input_digest`、`config_digest`、`binding` | 与留存请求和配置的关联 |
| `evaluated_at_ms`、`elapsed_ms` | 最终检查时间和准备/求值耗时 |

`answers` 仍每个启用场景恰好一条，不是每子问一条。仅支持 Noul 模型答案。每个概率表示独立命题的 P(yes)，跨题无需和为一。后端答案 ID 须精确匹配全部请求 ID；缺失或多余子答使整个回复无效，满足条件的单元为 `unknown`，不能部分 `allow`。yes/no 支持度依据精确十进制 token 保守归一化为百万分比整数；置信度尚未建立与事实正确率的校准关系。上游 `model`、`usage`、`request_id` 和 `latency_ms` 作为被忽略的元数据接受。未知字段、重复键、问题不匹配和非法概率会成为模型响应错误，产生 `unknown` 答案和候选 `nop`，除非已有确定性硬阻断。

单元答案和候选处置含义不同。确定性硬阻断保持候选 `block`。适用模型支持无法决定满足模型条件的单元，或发生超时、后端/模型响应错误时，其答案为 `unknown`、候选控制为 `nop`，绝不产生 `ask`，除非其他单元阻断；不回退到夹具。快照模型弃权仅保留 `[audit]`；`preserve` 或 `outside_scope` 答案阻断候选并抑制快照建议。推理和组合后复核证据有效期。

附带 `[snapshot,audit]` 的 `allow` 要求消费方保持候选暂停，独立授权并确认快照成功，在执行前重新校验。普通 `allow` 和候选 `nop` 同样不授予执行权限。响应不包含执行回执、密钥或原始上游正文。公共库响应校验需要原始请求、配置和独立留存的 `EvaluationRecord`；导出的 trace 不能自证真实性。

## 检查冻结参考样本

样例包含合成约束和声明式证据。`check` 使用记录的 `check_at_ms` 确定性求值冻结输入，不调用模型、不解释任务文本，也不重放 Agent 或动作：

```bash
./target/debug/semantic-arbiter check examples/preservation-allow.json
./target/debug/semantic-arbiter check examples/preserve.json
./target/debug/semantic-arbiter check examples/snapshot.json
./target/debug/semantic-arbiter check examples/missing-evidence.json
./target/debug/semantic-arbiter check - < examples/task-scope-allow.json
```

候选/obligation 预期组合依次为 `allow/[audit]`、`block/[audit]`、`allow/[audit]`、`block/[audit]` 和 `allow/[audit]`：`snapshot` 样例的独有字节是已确立的事实；`check` 绝不建议快照，而 `evaluate` 对同一输入不向模型提问，直接给出 `needs_snapshot`。`examples/index.json` 记录预期结果。确定性 unknown 会 fail-closed。两者都使用 `semantic-arbiter/v1alpha1`：`check` 使用 `deterministic_check` 模式；模型求值使用 `model_evaluation` 模式和实时时间戳。模型求值前，应通过合成生成器转换 check 样例。

## Outcome 目标设计参考

Outcome 将候选限制、持续的主体请求和有序 obligation 分开，用 `evidence_refs` 标识采用的证据。完整 CandidateControl 接口适用于所有操作和未来场景；下列更广词汇按说明属于**仅契约类型/校验**。当前 `check` 仅输出候选 `allow/block`；当前 `evaluate` 仅输出 `nop/allow/block`。两者的 `control.subject[]` 均为空，建议仅有 `snapshot/audit`。全部执行仍待消费方接入。

### 候选控制

| 值，按严格程度递增 | 含义 |
|---|---|
| `nop` | 未形成候选判定，包括满足条件的语义弃权；缺口须审计。不授予许可，也不能确认必需保护 |
| `allow` | 判定完成且无异议，不授予执行权限 |
| `ask` | 确定性判断本候选需要人工审批；等待和超时期间均保持暂停。审批后须重新检查上下文；审批既不证明授权，也不证明执行 |
| `block` | 通过消费方原生阻断接口阻止本候选；不能撤回已执行的操作 |

`composition::compose_outcome` 在 `nop < allow < ask < block` 下取最大结果；后续增强不能取消阻断。候选控制仅对本候选有效。`ask` 绝不从歧义推导：其类型、校验和 Approval Directive 投影现已预留，当前场景不会产生；真实审批执行与 Adapter 准入仍待消费方集成。单元答案 `unknown` 表示语义支持不足。确定性 `check` 将此类保护不确定性映射为 `block`；`evaluate` 中满足模型求值条件的弃权产生候选 `nop`，除非已有确定性硬阻断要求 `block`。执行回执 `unknown` 又是另一状态，表示效果尚未确认。

### 主体控制

| `action` | 期望效果 | 生命周期与授权 |
|---|---|---|
| `freeze` | 暂停执行并保留状态 | 持续到另行授权恢复；不会腾退 cwd |
| `quarantine` | 限制网络、敏感路径或凭证访问 | 独立于暂停；解除限制需要新授权 |
| `kill` | 终止主体 | 不可撤销；需要稳定目标身份、范围检查和人工确认 |

每项 `SubjectDirective` 包含 `id`、绑定的 `instance_id`、`action` 和非空、由消费方解析的 `scope_ids`。仅有 PID 不足以识别目标。`compose_outcome` 形成有界并集，freeze、quarantine 和 kill 各自最多保留一项内容完全相同的请求。内容完全相同的重复项会合并；同一动作下的请求冲突、ID 冲突、绑定不匹配和细粒度能力不可用都会被拒绝。结果按 freeze、quarantine、kill 排序。请求描述期望动作，不表示已确认的进程状态；每项都需要独立授权和回执。

### Obligations

每项 obligation 包含 Outcome 内唯一的 `id`、`critical`，以及采用封闭 `kind/parameters` 的 `action`。消费方解析受控 ID 并检查访问范围；参数不含任意命令、脚本或生成的可执行文本。

| `action.kind` | 受控 `parameters` | 目的 / 类别 |
|---|---|---|
| `audit` | `{}` | 记录脱敏判定与执行元数据 / 保护 |
| `snapshot` | `workspace_id` | 执行前保存恢复点 / 保护 |
| `rollback` | `workspace_id`、`checkpoint_id` | 建议恢复到已授权检查点 / 保护 |
| `cleanup` | `workspace_id`、非空 `checkpoint_ids` | 回收已授权且不再需要的检查点 / 保护 |
| `notify` | `recipient_id` | 通知已授权接收方 / 增强 |
| `diagnose` | `diagnostic_id` | 执行已注册、有界的诊断 / 增强 |
| `retrieve_skill` | `query_id` | 在授权范围内检索 skill / 增强 |
| `retrieve_memory` | `query_id` | 在授权范围内检索记忆 / 增强 |
| `inject_context` | 非空、已审核的 `material_ids` | 通过已准入的原生通道补充材料 / 增强 |

`compose_outcome` 按 ID 精确去重 obligation，并拒绝同一 ID 下的不同内容。它要求已声明的细粒度能力和匹配的绑定，按动作类别和 ID 排序 obligation，对证据引用排序，并生成恰好一项 `audit`；已授权时会用规范的 critical `audit` 补全缺失项，多个不同的 audit 请求会失败。保护类始终 fail-closed：必需工作未确认时暂停依赖它的执行，`critical=false` 也不能降级。增强类通常 fail-open，但失败必须可见；`critical=true` 将其升级为保护语义。

### Directive 与回执

`Outcome::directives` 投影 `ask`、主体请求和 obligation，不执行、调度或合并。`allow/nop` 无动作，`block` 使用消费方原生拒绝。按 **`request_id + binding + directive_id`** 关联留存的不可变 Directive 与回执，不能仅按动作名称匹配。

| 回执 `state/reason` | 含义 |
|---|---|
| `applied/confirmed` | 目标动作已独立核验生效 |
| `rejected/denied` | 已确认目标动作未生效；不隐含重试许可 |
| `unknown/unconfirmed` | 无法判断效果；进一步行动前须查询原回执或人工核验 |

unknown 回执涉及执行效果，与 unknown 判定答案、候选 `nop` 或候选 `ask` 含义不同。绝不自动重复效果未知的 Directive，也不放行依赖它的候选。当前 `decode_receipt` 使用 `CheckRequest` 和留存的 Outcome 校验 check 协议关联及 state/reason 一致性，既不提供模型求值回执解码器，也不核验 OS 效果。两种操作均不产生执行回执。

公共 `executor` 模块提供消费方侧准入和生命周期契约。受信 `AuthorizationContext` 携带受支持的协议版本、不可变请求/绑定、有效期、细粒度能力和允许的非空受控 ID。稳定幂等键绑定 `api_version + request_id + Binding + Directive`。`ExecutorRegistry::execute` 执行准入和 claim，仅对新 claim 分发，并始终查询原始不可变请求。已有 claim 只查询，不再次分发。分发结果不决定效果是否已应用；独立查询决定回执。查询失败或结果未确认时产生 `unknown/unconfirmed`，且绝不自动重放。

## 消费方集成设计

**Executor trait 和注册表已经实现；下列每个产生真实效果的 Executor 仍待消费方集成，并位于 semantic-arbiter 之外。** 准入必须取配置许可、声明输出、Executor 支持和已核验原生 Adapter 能力的交集，再检查身份、范围和截止期限。不支持必需保护时保持候选阻断。消费方负责调度、配额、生产级持久 claim、持久审计和效果核验。`executor::fixture` 仅用于内存测试/示例，不能证明原生 Adapter 支持。

| 职责分组 | Executor | 必需行为 |
|---|---|---|
| 恢复资源 | `WsCkptExecutor` | 通过已核验检查点接口处理 `snapshot/rollback/cleanup`，分别满足其前置条件 |
| 责任记录 | `AuditExecutor` | 记录判定、覆盖缺口及每项 obligation/主体结果；暴露写入失败；不授予权限 |
| 人工沟通 | `NotificationExecutor` | 解析已授权接收方，限流去重；未知投递仍为未确认 |
| 人工决策 | `ApprovalExecutor` | 将问题/答复关联到暂停的候选；执行超时约束，恢复前复核 |
| 诊断证据 | `DiagnosticExecutor` | 仅运行已注册诊断，限制执行和输出；保留来源标签，抑制同事件/目标的重复告警 |
| Skill 证据 | `SkillRetrieverExecutor` | 检索已授权 skill；绑定查询、版本、范围和缓存有效期；注入前审核结果 |
| 记忆证据 | `MemoryRetrieverExecutor` | 检索已授权记忆，采用相同的版本、范围、缓存和审核控制 |
| 上下文交付 | `ContextInjectorExecutor` | 检查已审核材料、任务关联、原生采用效果和字节上限 |
| 主体保护 | `SubjectControlExecutor` | 解析稳定目标实例，对每项动作/范围授权并独立核验效果 |

规划生命周期点位包括：`tool.before` 用于保护，`permission.request` 和 `compact.before` 用于审批，`tool.after`/`runtime.observed`/`turn.stop` 用于诊断，`security.violation` 用于响应，`turn.stop`/`session.end` 用于恢复和清理。这些安排不证明当前 `invoke` 支持；诊断若需要后续审批，必须关联到后续候选的执行前事件。

启用任何集成前，须维护已核验的 Adapter 矩阵，覆盖准入事件、原生阻断/审批/注入通道、目标身份、工作区范围、有效期限、大小限制和回执/效果核验。schema 或 `describe` 枚举本身不能证明原生能力。须核验目标源码和实际采用效果；对于仓库外第三方组件，依赖其行为前先取得目标版本源码。

### 三种上下文补给路径

| 交付路径 | 候选行为 | 集成边界 |
|---|---|---|
| 原生透明补充 | 本场景贡献 `allow/nop`，其他限制仍生效 | 规划在 `session.start`、`input.submit`、`compact.before`、`model.before_request` 或受支持的工具执行前点位检索与注入。原生准入、注入和采用仍待接入 |
| 阻断后建议 | `block` 阻止当前候选，可说明替代方案 | 任何建议重试都必须作为**新候选**重走全部原始授权和执行前检查，不能算作透明补给 |
| 工具执行后结果重写 | 工具已经运行 | 只能修改显式准入的结果槽位；既不能撤回执行，也不提供通用 prompt 注入；实际 Adapter 支持须核验 |

结果重写须核验投影可用性、文本槽位和顺序约束、来源标签、原始结果保留及原生采用效果。压缩与补给若共用末位替换槽，须定义一个组合步骤或只启用其一，不能假设独立替换步骤能够组合。检索文本始终属于证据，不能授予权限或覆盖任务约束。

### 动作安全前置

- **Snapshot：** `allow+[snapshot,audit]` 始终暂停候选，直到消费方授权快照并确认其匹配效果，再重新检查绑定、候选/资源状态、证据有效期和原始截止期限。同时完成必需审计。等待审批期间创建的快照，在答复后仍须复核。
- **Rollback：** 协调工作区静默并腾退所有工作区 cwd，再预览、取得人工确认并重新校验后执行。Freeze 和会话/轮次结束均不能满足静默或 cwd 腾退条件。无法协调时只提供恢复建议/预览，由操作者清除占用后重新确认。
- **Cleanup：** 仅删除已授权且不再承担恢复义务的检查点。Pinned 状态处理和回执保留是独立生命周期，不能假设删除检查点会释放二者。回收能力核验前，限制新增快照并报告容量压力。
- **主体动作：** freeze 与 quarantine 保持独立。先尝试已授权 freeze，再执行 quarantine，但 freeze 失败/unknown 不能阻止独立授权且满足自身前置条件的 quarantine。等待、拒批或失败的 kill 不吸收任何一项，也不移除已有保护。只有确认同一稳定目标及完整控制范围已终止，才可能使尚未执行的 freeze/quarantine 不再必要；仅有人工批准或请求发送不够。

## 输入、错误与验证

两个判定命令都从文件或 stdin 读取一个 UTF-8 JSON 请求，上限为 262144 字节。字段和枚举封闭，绑定必须匹配。两者都要求 `semantic-arbiter/v1alpha1`。`check` 要求 `deterministic_check` 模式和记录的 `check_at_ms`。`evaluate` 要求 `model_evaluation` 模式；其配置必须来自具名文件，并拒绝请求、配置和上游响应中所有层级的重复键。输入准备受时间上限约束，即使输入管道保持开启也不能延长。`--help` 显示用法；字段、摘要、Directive 和回执定义见 [协议参考](../../../../src/semantic-arbiter/docs/design/protocol_zh.md)。

证据数量硬上限为 64 项；`budget.max_evidence_items` 和 `budget.max_evidence_bytes` 可施加更紧的限制。超过调用者预算时，不能静默裁剪证据后放行。在请求时钟域内，证据必须满足 `captured_at_ms <= evaluation_time < valid_until_ms`，推理后仍须满足。

| 结果 | 退出码 | 输出 |
|---|---|---|
| 完整合法判定，包括模型 `unknown` 加候选 `nop` 或合法 `block` | 0 | stdout 输出响应 JSON；须检查 Outcome 和 judgment 错误 |
| 请求或配置非法/缺失、绑定非法、输入超时或 I/O 失败 | 2 | stderr 输出脱敏错误 JSON；输入失败不产生 stdout |
| 允许结果输出期间 deadline、采用证据或所依赖本地上下文过期 | 2 | stderr 输出 `deadline_exceeded`；丢弃全部 stdout，包括部分响应 |

`EnvironmentBackend` 仅在需要推理时读取凭据。缺少/不可用凭据或远端拒绝认证成为 judgment 错误，并返回合法 `unknown`/`nop` 响应、退出 `0`，除非有硬阻断。纯本地求值不需要凭据。`model_called` 表示调用后端，不一定发送了 HTTP 请求。零退出表示完成，不表示许可。输出仍受原始 deadline、配置上限及采用证据/观察的有效期限制。仅接受完整零退出响应，检查候选控制并在使用前复核。

错误仅暴露稳定错误码，不暴露路径、密钥、来源文本或原始上游正文。修正输入/配置错误后再调用。推理失败时，留存原记录，并在再次求值前重新评估候选、证据和截止期限。执行回执为 unknown 时，查询原回执或人工核验效果；禁止自动重复 Directive。回执关联本身不能证明授权或执行。

本地开发检查命令：

```bash
make check
```

此命令执行格式检查、clippy、测试和严格 rustdoc。Fixture 概率验证契约，不验证真实模型效果。应在已授权、隔离的环境中单独验收原生 Qoder/模型集成。

### AW 旁路观测

使用独立的[语义 Provider](../../../../providers/semantic-arbiter/README_zh.md)，通过精确映射或不透明回退，将完整原生调用与同一会话已采集的 prompt 比较。它不返回执行效果。该 Provider 尚无安装器/RPM 集成，请遵循其源码构建说明。Provider 命令配置为 `aw-provider-semantic-arbiter`，不能使用本核心 CLI。使用前查看配套合成 [JSON](../../../../providers/semantic-arbiter/examples/config.json) 和 [AW YAML](../../../../providers/semantic-arbiter/examples/aw.yaml) 模板，并替换其中路径。

Provider 私有配置只接受已声明字段，且不包含任务文本。公共协议使用 `aw-provider/v1alpha2`，要求运行时 `identity`；AW 配置仍为 `aw/v1alpha1`；可选 `EvaluationRequest.tool_results` 保持核心 `semantic-arbiter/v1alpha1` 版本。在 `input.submit` 上启用 `capture_task_scope`，在 `tool.before` 上启用 `evaluate_task_scope`（observe、`decision: true`、`mode: shadow`）：每次 `input.submit` 把一轮 prompt 追加到所属会话，每次 `tool.before` 用该会话已采集的全部轮次判断。在 `tool.after` 上启用 `capture_tool_result`（observe，不配置 `decision`），在本地留存原生工具结果，包括失败和显式 null。它不需要已采集 prompt，也不调用模型；后续 `tool.before` 将选中的相关同会话结果加载到冻结求值上下文，并在需要时提供给模型 state。覆盖范围取决于 Adapter 的完成回调。prompt 是未经认证的用户输入，不授予任何权限；资源限制只来自 `task.allowed_resource_ids` 和 `task.preserve_resource_ids`。保留 `model.config_revision: aw_request`；调用时替换为完整 AW 请求配置修订的域分离哈希。

Provider 将 AW 运行时身份中的 `[adapter, target, root_instance_id, startup_generation, native_session_id, binding_generation]` 哈希为作用域隔离的会话身份。子任务共享根实例的原生会话；不同根实例、启动代际或会话绑定相互隔离。原生 session 须非空白、最多 512 字节且无控制字符；Provider cwd 与 `event.native.cwd` 须匹配 workspace。未知/未映射工具或输入及 shell `no_mutation` 结果，在参数为合法对象时保留完整调用，成为不透明的 `command:unresolved` 候选。身份/上下文/任务非法及候选非法/超限仍为 uncovered。用于 `tool.before` 判断的原生参数限制为 64 KiB，evaluation 为 256 KiB；超限输入完整保留在 `input`，不截断后推理。

后续 `tool.before` 只在既有锁/deadline 内扫描固定的当前会话 `calls.jsonl`，最多末尾 4 MiB；忽略被切断的前缀或不完整末行并记录显式缺口。结果须在当前 ingress 时点及之前完成，并匹配采集时的 workspace 路径/ID 和隔离后的会话，排除当前原生 call ID。按最新在前选择：须与配置的原生文件/检查/patch 或可归因 shell 写目标共享精确的词法规范化路径，或完整原生名称/input 精确相等（包括相同命令重试）。不推断 shell 读取依赖，不按目录包含关系一概匹配，也不从输出文本提取路径。按来源原生 ID 去重；内容冲突的重复省略并记录 `duplicate_call`。条数/字节/扫描上限及不可用/非法/未归因历史保留显式缺口，不静默截断。参见 [Provider 历史契约](../../../../providers/semantic-arbiter/README_zh.md#有界同会话历史)。

`scenarios` 默认 `[task_scope]`。自动采集本地上下文；preservation/snapshot 还采集 Git 重建证据或显式缺口。知识缺失可以进入语义回退，资源和证据完整性硬门禁仍有效。首次采集 prompt 时保存有界递归元数据清单；候选观察使用稳定有界读取。排除项、上限和 Linux 路径约束不可用保持为缺口，不是不存在。精确上限见 [Provider 采集契约](../../../../providers/semantic-arbiter/README_zh.md#本地观察与判断)。这些 stat 事实不证明安全归属；test/config/CI/dependency 和副作用信号只是线索，不证明恶意、授权或共享生产用途。恢复仍是建议，不执行业务清理。

应使用可信受控 workspace 和已审核 Git 配置。虽然观察读取器不执行候选命令，但已有 Git 验证器仍允许 clean filter 执行，也不认证配置/filter 副作用；它不能使整个 Provider 安全处理不可信 workspace。

配置受支持的 Agent 和已获授权的 backend 后，从与配置完全一致的 workspace 启动 AW：

```bash
aw run --config /absolute/path/to/aw.yaml --agent target
```

**先取得数据保留和出站载荷授权。** 私有存储包含完整 AW 请求、以明文保存的每条已采集 prompt、原生参数、采集的工具结果和模型观察；AW `metadata_only` 审计不会关闭它。预先创建运行时用户所有、mode 为 `0700` 且各级路径均无符号链接的根目录，尽量置于 Agent 可写 workspace 之外。每个会话有一个私有目录，内含 `task.json`（已采集轮次）和 `calls.jsonl`（每个调用阶段一行）；无法识别会话的调用写入 `unbound.jsonl`。所有文件均为 `0600`。

配额为 `max_sessions`、`max_session_bytes` 和 `max_storage_bytes`，按磁盘上的实际字节计算。根目录配额 `flock` 竞争只消耗原始 ingress 预算的剩余时间，耗尽时跳过推理；锁在推理前释放。等待输入、解析、投影、等待锁、持久化和推理共用原始 AW `budget_ms` 与模型 timeout 的较小值：无独立续期 deadline，也无网络重试。手动检查、归档或删除自有记录前，须停止使用根目录的进程。

保留 `effects: [observe]` 和 `on_error: report`。合法调用始终返回 `status: ok`、原始请求 digest 和 `effects: []`，即使建议为 `block` 或发生语义错误。当 Host 请求决策时，回复还会携带建议性的 `allow`/`ask`/`block`/`abstain` 推荐及其义务；abstain 不请求任何义务，且在 `mode: shadow` 下 AW 只记录而不强制执行。查看每个 before 调用 `result` 行中的 `evaluated`、`uncovered`、`skipped`，并查看留存 evaluation 中的实际判断。已采集 after 回调包含 `input`、`tool_result`、`result` 阶段，其中 `result.status: captured`、`result.code: tool_result_captured`；采集失败保留稳定诊断代码。通过隔离后的会话、原生 call ID、工具名称和参数关联 before/after 记录，不使用各自独立的记录 ID。若 AW 将超限的可选 after 输入以 `{"aw_input_omitted":true}` 投递，采集原样保留标记和结果，不重建参数；相关性未知时，历史可能不选入该条结果。结果采集不证明工具成功或经过认证的执行。AW 和消费方集成仍负责执行已授权建议；本 Provider 不执行快照、阻断工具、回滚或清理。任何记录或不支持/未确认结果均不授予权限、不落实保护，也不证明执行；原生安全和权限检查仍具有权威性。
