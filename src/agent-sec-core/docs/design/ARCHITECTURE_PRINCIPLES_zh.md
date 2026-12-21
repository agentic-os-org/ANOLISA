# AgentSecCore V2 核心架构原则（草案）

设计新需求时，先说明现有架构怎样处理同类问题，准备复用或扩展哪些抽象，哪些约束必须保持。若要改变约束，说明原因、兼容影响和验收方式，同步更新[架构决策与专题契约](AGENT_SEC_RUST_MIGRATION_zh.md#1-文档状态与仓库内权威关系)。开发和评审时沿生产调用核对这些边界，验收时分别验证成功和失败场景。

本文以 [agentic-os-org/ANOLISA 主线 `b09f78077d4b`](https://github.com/agentic-os-org/ANOLISA/tree/b09f78077d4b75790f7cb0e5d4ae88e4e7912a58/src/agent-sec-core/v2) 为基线。V1 契约用于核对兼容行为。下文链接给出已有验收依据，测试替身能验证调用和记账，实际拦截仍需在目标环境验证。

## 1. 服务端确定调用者身份和权限

V2 默认每台主机运行一个系统级 Rust daemon。daemon 装配服务，显式注册的 RPC 交给 `asc-daemon-core` 编排，业务规则由 [Action 和 Policy 运行时](AGENT_SEC_RUST_MIGRATION_zh.md#33-运行时与领域边界)负责。CLI 不得直读 daemon 的数据库，也不得在连接失败时自动转为本地执行，以免绕过授权和审计。

按[身份与查询契约](AGENT_SEC_RUST_MIGRATION_zh.md#32-系统服务身份与查询)，服务端从内核提供的 UDS 对端凭据和可信配置确定角色与查询范围。请求自报的 UID、角色和范围不能扩权。[非 root 策略管理员也只能查询自己的安全事件](../../v2/crates/asc-daemon-handler/src/query.rs)。

## 2. 运行时统一完成动作和审计

通信成功、动作执行成功和安全判定放行是三个独立结果。调用者[断开连接或等待超时](../../v2/apps/asc-daemon/tests/lifecycle_transport.rs)后，不能假定副作用已取消。[Action Runtime](AGENT_SEC_RUST_MIGRATION_zh.md#34-action-runtime-和可观测性) 仍须为已受理的动作收尾，每次调用至多生成一条终态安全事件。审计只写入明确允许的字段，且[独立于遥测开关和导出结果](../../v2/crates/asc-action-runtime/tests/lifecycle.rs)，以免泄露输入或漏审。

## 3. 长期部署对象由 Cedar 主体决定

Policy 描述可复用的规则。Cedar 的 `principal` 条件决定规则适用于谁。策略管理点（PAP）按策略执行点（PEP）选择语句，结合可信映射[自动派生 Scope](CEDAR_PRINCIPAL_POLICY_DEPLOYMENT_zh.md#统一-revision-后的部署约定)，随来源策略更新或撤回。[缺少必要映射](../../v2/crates/asc-pap/tests/automatic_scopes.rs)时报告未分配，不得扩大匹配范围。另开手工分配入口会让部署脱离策略生命周期。

[Scope 与 Binding 契约](POLICY_SCOPE_BINDING_CONTRACT_zh.md)中的手工分配示例仅适用于旧模型和内部接口。公开接口对两者[只提供查询](../../v2/apps/asc-daemon/tests/pap_protocol.rs)。

**分支扩展。** `privilege` 的 `8e77a66ff` 引入 `SecCore::Cgroup` 主体。[Kubernetes 容器](KUBERNETES_CONTAINER_CGROUP_PLAN_zh.md#1-用两种身份回答两个问题)是标识目标 cgroup 的一种方式。Pod UID 和容器名确定选择范围，容器重建后要[重新核验实例并建立独立 Binding](../../v2/crates/asc-policy-repository-sqlite/tests/contracts.rs)。该扩展尚未进入上述主线。

## 4. 长期部署与请求授权各有生效条件

长期部署由协调器把 Binding 的期望落实到 PEP。Policy 保存成功只说明写入已提交。只有当前实例、期望版本的目标均已确认安装，退役目标也已清理，Binding 才能进入 [`READY`](../../v2/crates/asc-pcp/src/state_tests.rs)。

[Sandbox 授权](LINUX_SANDBOX_PEP_DESIGN_zh.md#4-pdp-决策)由决策点（PDP）按每次请求和当前适用策略集求值，无需等待长期部署。读取或装载失败时不得沿用[已撤销的许可](../../v2/apps/asc-daemon/src/authorization.rs)。PEP 核验决定与本次调用的绑定、有效期和[申请权限上限](../../v2/crates/asc-pep-runtime/tests/authorization.rs)，防止旧决定被重放或扩大执行权限。

## 5. Binding 固定策略快照和执行实例

Scope 保存选择条件和已分配的策略快照。Binding 固定其中一份 Policy 的修订、选中片段及具体实例。进程实例由内核启动标识、PID 命名空间、PID 和进程启动时间共同确定。局部观测失败不能当作退出，[PID 复用](../../v2/crates/asc-pcp/tests/agentsight_integration.rs)也不能把旧策略转给新进程。

[重试未发布的候选](CEDAR_PEP_SELECTION_zh.md#4-两种重试分别取哪个版本)要从 PAP 当前策略重新推导。重试已准入的 Binding 则核对任务仍有效，再用[原修订和选中片段](../../v2/crates/asc-pap/tests/automatic_scopes.rs)重新准备。临时读取最新原文会让同一次部署在重试时改变含义。

## 6. 并发写入必须核对意图和状态

Policy 修订标识策略内容，自动 Scope 的内部 `generation` 用于拒绝过期扫描，Binding 修订只随期望规格改变。同一 Binding 的任务串行执行，认领和写回仍须在事务中核对 ID、修订、`status_version` 和完整状态。删除意图可在安装期间提交且不增加规格修订，仅比较修订会让迟到的成功覆盖删除。

[SQLite 条件写](POLICY_SQLITE_PERSISTENCE_DESIGN_zh.md#5-status_version-与条件写)与[并发回归](../../v2/crates/asc-policy-repository-sqlite/tests/contracts.rs)要求整笔拒绝过期结果，含目标观察，保留已登记的清理责任。[早期讨论](BINDING_RECONCILER_DECISIONS_zh.md#任务互斥与新删除意图)允许旧任务单独写回观察的表述不再适用。

## 7. 先持久化部署责任，再修改目标

Binding 的 `spec` 记录期望，Deployment 记录该 Binding 已经或可能影响的目标。Client 准备目标身份和清理参数，协调器先[持久化来源 Binding 修订和目标](BINDING_RECONCILER_DECISIONS_zh.md#持久化时机)，将存在状态记为 `UNKNOWN`。提交失败不得发起修改，否则远端成功、本地崩溃就可能留下无法追踪的部署。

按[恢复契约](BINDING_RECONCILER_RUNTIME_DESIGN_zh.md#82-崩溃窗口)，同一进程内[提交结果不明](../../v2/crates/asc-policy-runtime/src/reconciliation/tests.rs)时先核实原写入。[崩溃重启](../../v2/crates/asc-policy-repository-sqlite/tests/crash_recovery.rs)后从持久记录重建工作，按最新意图核对或幂等重放。通知和内存队列只用于调度。

## 8. 逐个清理退役目标，按回执消账

更新时按 Binding 的期望修订和精确目标身份（`route`、`id`）从 Deployment 确定退役集合，排除当前仍需使用的目标。删除整个 Binding 时覆盖所有剩余 Deployment。每条退役记录沿用原目标和清理参数，交给对应 PEP [逐一幂等清理](BINDING_RECONCILER_DESIGN_AND_IMPLEMENTATION_zh.md#73-delete-单次流程)，无论安装成功、失败、未确认，还是仅预写了 `UNKNOWN`。

只有与该目标匹配的[明确清理回执](../../v2/fixtures/reconciliation/ACCEPTANCE.md#2-固定判定规则)才能消账。[部分成功](../../v2/fixtures/reconciliation/core-cases.json)只移除已确认项，其余保留，即使重试已耗尽。删除意图仍匹配且记录清空后，才能原子移除 Binding。普通 GET 返回 `not_found` 或本地推断未发送都不足以跳过清理，否则迟到的安装可能无人撤销。

**验证缺口。** [本地串行和条件写无法保证远端操作顺序](BINDING_RECONCILER_DESIGN_AND_IMPLEMENTATION_zh.md#74-幂等与远端协作限制)。`privilege` 分支正在用[协议替身](../../v2/crates/asc-agentsight-client/tests/cgroup.rs)验证目标缺失时仍须取得清理确认。[AgentSight 联调版本 `b3175f5`](KUBERNETES_CONTAINER_CGROUP_PLAN_zh.md#42-回执与实例换代)尚缺对应协议。

## 9. 后端能力和失败只影响相关任务

[公共前端](POLICY_FRONTEND_AST_AND_TRANSLATION_zh.md#821-cedar-语义与后端能力)校验 Cedar 源码，各 PEP 选择能消费的片段。只有已经核实的主体条件才能从部署片段移除。Translator 无法表达必要条件时须拒绝对应计划，Client 负责后端协议和运行条件。单个后端的容量、替换顺序或能力限制不能改变公共策略语义。

公共校验通过且存储可写时，[某条执行路径失败](../../v2/apps/asc-daemon/src/reconciliation/mixed_tests.rs)仍应推进其他独立路径，分别记录结果，不能把部分成功报成整体就绪。[单个 Binding 的失败和退避](../../v2/crates/asc-policy-runtime/src/reconciliation/tests.rs)也不得阻塞其他独立 Binding，否则一个目标故障就会拖住无关策略的安装或撤销。

前端设计 §8.3 要求单个条件无法翻译时停止整个 Binding 的下发。这与[混合部署约定](POLICY_FRONTEND_AST_AND_TRANSLATION_zh.md#861-http-注入扩展)及上述回归不一致，不能用它限制独立任务。
