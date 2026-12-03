# Diagnosis 独立场景工作报告

> 分支 feature/semantic-provider/phase1 · 设计文档 diagnosis-design.md
> 数据流终态：sight 观测 → AW 投递 → arbiter 裁决；AW 未就绪 → 临时 sight → arbiter 直取。

## 1. 设计思路

### 1.1 问题与定位

用户故事：Agent 在同一错误上反复重试、崩溃、上下文溢出，用户半小时后回来才发现原地打转。
架构把**状态诊断**列为与数据保护、善后并列的**事实主线**场景——靠已核验事实确定性裁决，
不靠模型估计。这避开漂移实验暴露的模型弱点：检测「原地打转/崩溃/溢出」靠运行时硬事实，
比识别精巧作弊可靠得多。因此 Diagnosis **确定性规则为主，模型不参与裁决**。

### 1.2 重构动机：不重复造 sight 的轮子

初版实现由 provider 自己观测运行时状态（statvfs 磁盘水位、tool.after 重试聚合、sight 进程
健康端点）。这与 sight 的观测职责**踩脚**：arbiter 是中立裁决组件，不该自己造观测轮子。

按「sight 观测 → AW 投递 → arbiter 裁决」的终态方向重构：arbiter **只消费 sight 观测到的
运行时中断事实**，不再自己观测。AW 当前无运行时观测投递通道，故临时由证据源直取 sight 的
`/api/interruptions`（`sight → arbiter`），每处直取标注 `TEMPORARY direct fetch`，AW 就绪后
替换为 AW 统一投递。

### 1.3 确定性规则

| 投递事实 | 判定 | 处置 |
|---|---|---|
| DeadLoop count ≥ 1 | StuckLoop | Diagnose + Notify |
| AgentCrash count ≥ 1 | EnvironmentBlocked | Diagnose + Notify |
| ModelError / ContextOverflow / TokenLimit / StreamTruncated | NeedsHumanDecision | **Ask** + Notify |
| 仅 count=0 健康标记 | Healthy | Allow，无义务 |
| 无任何投递事实 | Undetermined | Nop（不猜 healthy，也不问模型） |

## 2. 实现效果

### 2.1 核心（src/semantic-arbiter）

- `Scenario::Diagnosis`；`EvidenceFact::RuntimeInterruption{category, severity, count}`；
  `RuntimeInterruptionKind`（DeadLoop/AgentCrash/ModelError/ContextOverflow/TokenLimit/
  StreamTruncated）；`InterruptionSeverity`。
- `Reason::{Healthy, StuckLoop, EnvironmentBlocked, NeedsHumanDecision}`；
  `AnswerValue::NeedsAttention`。
- `local_policy::decide_diagnosis` 确定性裁决（DeadLoop > AgentCrash > 需人决策）；
  `DiagnosisUnit` 模型概率永不消费；`outcome::compose` 对 NeedsAttention 产 Diagnose + Notify，
  NeedsHumanDecision → Ask。
- 补全各穷举 match 分支（check/evaluation/judgment/evidence/validation/outcome）。
- **移除**初版的 ExecutionState/ResourceLevel/ProgressSignal/ResourceKind（自观测事实）。

### 2.2 Provider（providers/semantic-arbiter）

- `runtime.rs` 重写为 sight 客户端：中立 `RuntimeObservationSource`（source_id=runtime-observation，
  provenance=SourceReported）；`fetch_interruptions` 直取 `/api/interruptions`，按 kind 聚合
  未解决次数 + 最高 severity；sight 类型映射到中立 kind；可达空→count0 健康标记，不可达→无事实。
- `evaluate.rs::collect_runtime_evidence` 用 `config.sight_endpoint` + `fetch_interruptions`；
  **移除** tool.after 重试聚合与 statvfs。
- config 字段 `runtime_health_endpoint` → `sight_endpoint`。

### 2.3 质量门禁（alinux4 容器，stable 工具链）

- 核心 17 测试套件、Provider 10 测试套件全绿（含 6 个 Diagnosis 契约测试）。
- clippy `--all-targets -D warnings` 双 crate 通过；cargo fmt --check 双干净。
- 注：1.97.1 工具链 clippy 组件因并发 rustup 竞争损坏（missing manifest），改用 stable。

## 3. 验收用例与效果

### 3.1 契约测试（diagnosis_contract.rs，6 例全过）

dead_loop→StuckLoop+Diagnose/Notify+零模型；agent_crash→EnvironmentBlocked；
context_overflow→NeedsHumanDecision+Ask；count0→Healthy 无义务；无事实→Undetermined；
DeadLoop 优先于 ModelError。`NoModelBackend` 一旦被调用即 panic，证明诊断零模型。

### 3.2 受控冒烟（diagnosis_smoke.py，真实 Provider 进程 + mock sight）

```
diagnosis answer: needs_attention stuck_loop
obligations: ['diagnose', 'notify', 'audit']
PASS: sight dead_loop delivered -> StuckLoop diagnosed, no model call
PASS: unreachable source -> Undetermined (not fabricated healthy)
```

mock sight 投递 dead_loop → StuckLoop + Diagnose/Notify + model_called=false；源不可达 →
Undetermined（不伪造 healthy）。**mock 是测试夹具，非真实 sight 验收。**

### 3.3 真实 sight 验收（a4 eBPF 主机）——被 sight 捕获缺口阻断

容器不满足 eBPF（procmon execve tracepoint attach 返回 NULL），按约定上 a4 服务器（内核 6.6、
BTF、eBPF 可用）。在 a4 部署重构 provider + 当前 aw + sight trace/serve，逐项核实：

**发现层（已修复）**：a4 sight 0.13.1 的 `/etc/agentsight/config.json` `cmdline.allow` 缺
qoder 规则（QwenCode=`qwen*` 不匹配 qodercli）→ 不被发现。加 `{"rule":["*qoder*"],
"agent_name":"Qoder"}` 后，trace 真实日志出现 `Attached to agent: Qoder (pid=…)`。

**捕获层（sight 能力缺口，确证）**：发现之后每个 qodercli 进程仍报真实 WARN
`[attach_process] pid=…: no SSL libraries found in maps`，`http_records=0`、`/api/sessions=[]`、
`/api/interruptions=[]`。活库实证：`agentsight.db` http/token/audit 全 0、`genai_events=0`、
`interruption_events=0`。

仓库源码核实（src/agentsight）：
- `AGENTS.md` 关键路径 #2：`procmon Exec → AgentScanner::on_process_create → Probes::attach_process`
  ——SSL 捕获由 agent 发现 gating。
- `sslsniff.rs:566-589`：maps 无动态 libssl 时走 `probe_exe_static_ssl`（注释支持 Bun 二进制），
  三级回退 = 符号表 → offset 表 → BoringSSL marker/prologue 扫描。
- qodercli 1.1.86 实证为 Bun 打包、**静态链接 BoringSSL**（ldd 无动态 libssl，strings 见
  OPENSSL_internal/ERR_OSSL）。三级回退全不匹配 → 返回 None → 不挂 uprobe → 0 捕获。
  codex 有专门 `codex_offsets` 条目才能捕获，qodercli 没有。

**诚实结论**：sight 发现得到 qodercli，但**捕获不到它的 LLM 流量**，产生不了 genai/interruption
数据供 arbiter 消费。**真实 sight 诊断数据没有拿到**，诊断路径目前只有 mock 冒烟验证，没有真实
sight 数据验收。这是 sight 侧 TLS 捕获能力缺口，**与 arbiter 重构无关**；全程用真实日志与源码
核实，未捏造数据。

附带独立问题（不影响上述结论）：a4 qodercli 任务被自身权限提示挡住（Edit/Bash 被拒），本轮
arbiter records 为空——测试 harness 问题，即便修好也绕不过 sight 捕获缺口。

## 4. 当前局限性与缺陷

1. **临时直取破坏中立边界**：runtime-observation 直取 sight API，而非经 AW 冻结投递。已标注
   TEMPORARY，待 AW 通道。架构债，非最终态。
2. **真实 sight 验收被阻断**：sight 0.13.1 不支持 qodercli 的 Bun 静态 BoringSSL 捕获，拿不到
   真实中断数据。需 sight 增强（提 qodercli SSL offset 或扩展 BoringSSL marker/prologue）后补验。
3. **通知/审批执行器是消费方缺口**：Diagnose/Notify/Ask 目前仅 shadow 记录；AW 无通知通道、
   无原生审批接口。recipient_id="task-owner" 占位。真正落地需消费方集成。
4. **抑制窗口未实现**：同问题去重防打扰尚未做，连续诊断会重复产义务。
5. **阈值未校准**：count≥1 是经验值，需真实轨迹校准检出率/误报率。
6. **实现层作弊仍盲区**：Diagnosis 管执行状态（卡住/崩溃/溢出），不管规格博弈。
7. **工具链环境债**：1.97.1 clippy 组件损坏，用 stable 替代。

## 5. 下一步改进计划

1. **sight 支持 qodercli TLS 捕获**（真实验收前提）：用 `scripts/extract-codex-offsets.py` 提
   qodercli 1.1.86 的 SSL offset，或扩展 BoringSSL marker/prologue 覆盖其 Bun 变体；之后在 a4
   补真实 qodercli+aw+arbiter+sight 诊断验收。
2. **AW 统一投递通道**：把运行时中断观测纳入 AW 冻结证据投递，移除临时直取，恢复 arbiter 中立
   边界（sight → AW → arbiter）。最高优先级架构项。
3. **通知/审批执行器**：消费方注册 NotificationExecutor（授权接收方+通道）与原生审批接口，
   让 Diagnose/Notify/Ask 脱离 shadow。
4. **抑制窗口**：实现 (session, 问题指纹, 时间窗) 去重防打扰。
5. **阈值校准 + 更多真实卡住 case**：用真实轨迹校准；设计易卡住任务统计检出率/误报率。