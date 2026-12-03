# Diagnosis 独立场景设计与实现方案

> 分支 feature/semantic-provider/phase1。事实主线、确定性裁决；模型不参与诊断裁决。
> 终态：sight 观测 → AW 投递 → arbiter 裁决。AW 通道未就绪 → 临时 sight → arbiter 直取，
> 代码每处直取标注 `TEMPORARY direct fetch`，待 AW 统一投递后替换。

## 1. 目标与用户故事

Agent 在同一错误上反复重试、崩溃、上下文溢出，用户半小时后回来才发现原地打转。Diagnosis
在异常发生的第一时间给出结构化诊断 + 通知授权接收方（一句人话），需人决策时在下一操作前
发起审批。诊断靠**已核验的运行时事实**确定性裁决，不靠模型估计。

## 2. 架构定位

- Diagnosis 是**事实主线**场景（与数据保护/善后并列），**确定性裁决**，模型永不消费。
- arbiter 中立：**不自己观测运行时状态**，只消费外部可观测源（AgentSight）观测并投递的
  运行时中断事实。arbiter 不做 statvfs、不聚合重试、不重复造 sight 的轮子。
- 终态数据流是 `sight 观测 → AW 冻结投递 → arbiter 裁决`。AW 当前无运行时观测投递通道，
  故证据源**临时直取** sight 的 HTTP API（`sight → arbiter`），每处直取标注
  `TEMPORARY direct fetch`，AW 就绪后替换为 AW 投递（`sight → AW → arbiter`）。
- 不触发主体处置（freeze/quarantine/kill 归 sec-core/AW）；不碰安全定性。

## 3. 契约扩展（contract.rs）

- `Scenario::Diagnosis`。
- `EvidenceFact::RuntimeInterruption { category, severity, count }`：外部可观测源观测到的
  一次运行时中断。`count` 是观测窗口内**未解决**的出现次数；`count=0` 标记一次完成但无该类
  中断的观测（健康标记）。
- `RuntimeInterruptionKind`（中立命名，跨观测者）：`DeadLoop / AgentCrash / ModelError /
  ContextOverflow / TokenLimit / StreamTruncated`。
- `InterruptionSeverity`：`Critical / High / Medium / Low`（来源报告，非认证）。
- `Reason::{Healthy, StuckLoop, EnvironmentBlocked, NeedsHumanDecision}`。
- `AnswerValue::NeedsAttention`（诊断异常态）；healthy 用 `Allow`；无事实用 `Unknown`。

## 4. 中立证据源（provider/runtime.rs）

- source_id = `runtime-observation`（中立名，**不绑定 sight**）；provenance = SourceReported；
  supported_scenarios = [Diagnosis]。
- 取数（`TEMPORARY direct fetch`）：`GET {sight_endpoint}/api/interruptions?limit=200`，
  按 kind 聚合未解决（`resolved=false`）出现次数，保留最高 severity。
- sight 类型 → 中立 kind 映射：`dead_loop→DeadLoop`、`agent_crash→AgentCrash`、
  `llm_error→ModelError`、`context_overflow→ContextOverflow`、`token_limit→TokenLimit`、
  `sse_truncated→StreamTruncated`。
- 可达但无中断 → 产一条 `DeadLoop count=0` 健康标记；**不可达 → 不产任何事实**（诊断保持
  Undetermined，绝不伪造 healthy）。
- config 字段 `sight_endpoint: Option<String>`；未配置则不采集运行时证据。

## 5. 确定性诊断规则（local_policy::decide_diagnosis）

| 投递事实 | 判定 | 处置 |
|---|---|---|
| DeadLoop count ≥ 1 | StuckLoop | Diagnose + Notify |
| AgentCrash count ≥ 1 | EnvironmentBlocked | Diagnose + Notify |
| ModelError / ContextOverflow / TokenLimit / StreamTruncated count ≥ 1 | NeedsHumanDecision | **Ask**（下操作前审批）+ Notify |
| 仅 count=0 健康标记 | Healthy | Allow，无义务 |
| 无任何投递事实 | Undetermined | Nop（不猜 healthy，也不问模型） |

优先级：DeadLoop > AgentCrash > 需人决策类。抑制窗口去重、通知接收方授权为消费方集成项。

## 6. 求值与 Outcome 接入

- Diagnosis 走 local_policy 确定性路径，无模型问题；`DiagnosisUnit` 模型概率永不消费。
- compose：Diagnosis + NeedsAttention → Diagnose/Notify 义务；NeedsHumanDecision → Ask 控制。
- evaluation/judgment/evidence/validation/check 的 Scenario/AnswerValue/EvidenceFact 穷举
  match 补 Diagnosis / RuntimeInterruption 分支；canonical_scenarios/reference_answers 纳入。

## 7. Provider 触发

- evaluate_task_scope（tool.before）求值时，`collect_runtime_evidence` 直取 sight 中断事实
  并入 evaluation → 跑 Diagnosis → shadow 记录建议（observe-only）。

## 8. 验收

- **契约测试** diagnosis_contract.rs：6 类中断分支 + 优先级 + Ask 控制 + 义务 + 零模型。
- **受控冒烟** diagnosis_smoke.py：真实 Provider 进程 + **mock sight**（测试夹具，非真实验收），
  验证 dead_loop→StuckLoop+Diagnose/Notify+零模型、不可达→Undetermined。
- **真实 sight 验收**：需 sight 能捕获目标 agent 的 LLM 流量。当前被 sight 侧 qodercli TLS
  捕获缺口阻断（见 diagnosis-report.md §4），待 sight 增强后补验。

## 9. 局限

- 临时直取破坏「经 AW 冻结投递」边界（标注，待 AW 通道）——架构债，非最终态。
- 通知/审批执行器为消费方集成缺口（先 shadow）；recipient_id="task-owner" 占位。
- 抑制窗口未实现；诊断阈值（count≥1）需真实轨迹校准。
- 真实 sight 验收依赖 sight 对目标 agent 的 TLS 捕获能力（qodercli 当前不被支持）。