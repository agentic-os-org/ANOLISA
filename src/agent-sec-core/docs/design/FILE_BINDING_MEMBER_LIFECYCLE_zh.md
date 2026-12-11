# 文件 Binding 受管成员生命周期（目标语义）

状态：提案草案，尚未实现。上游 Issue
[agentic-os-org/ANOLISA#10535](https://github.com/agentic-os-org/ANOLISA/issues/10535)。

本文用 `[CURRENT]` 标注仓库当前行为，用 `[TARGET]` 标注本提案要求、但代码尚未实现的行为。
除明确标注的目标语义外，现状描述均以本仓库代码为准。关联实现
[#10506](https://github.com/agentic-os-org/ANOLISA/pull/10506)（Lua-LSM PEP 后端）与
[#10172](https://github.com/agentic-os-org/ANOLISA/pull/10172)（发现/采纳缺口修复）。

## 1. 范围

文件策略后端（Lua-LSM、AgentSight）在**自动发现**路径上的 Binding 退役与部署回收：

- 根进程退出（或被重新托管到树外）后，仍受同一 Binding 约束的存活后代。
- 受管进程集合清空之后，SecCore 回收 Binding 与后端部署的时机。
- Binding 部署状态与运行时进程成员观测的协调。

不在本文范围：Gateway 凭据路由、sandbox 授权、Policy Template 删除后的快照语义。
显式删除 Scope 的既有顺序（[Policy Template、Scope 与 Binding 生命周期契约](POLICY_SCOPE_BINDING_CONTRACT_zh.md#31-scope-删除与清理顺序)）
仍是权威定义，本文只说明其与自动路径的区别。

## 2. 术语

- **发现实例**：procfs 扫描中与 Scope 选择条件匹配、并作为根进程出现的进程身份
  （boot ID、PID namespace、PID、start time）。只有它进入 `sync_observed_instances`。
- **受管成员**：后端已为该 Binding 施加文件策略、且仍存活的任务。fork 继承成员身份，
  exec 保留身份；成员可以位于原根进程树之外（reparent、`setsid`、重新托管）。
- **成员观测**：后端回答“该 Binding 的受管成员集合是否为空”。这是内核或 enforcer
  的事实，不是 procfs 扫描的结论。
- **回收**：删除后端部署（模块卸载、domain 撤销）并移除本地 Binding 记录。

发现实例与受管成员不是同一个集合。发现发生在后端部署之前：新发现的进程可能尚未部署，
也可能处于 `PendingApply`/`Applying`/`ApplyFailed`，并不必然已是受管成员。反过来，
已部署 Binding 的根进程是成员，但成员不必再作为发现实例出现，这正是当前缺口的根源。
因此，成员保留判断必须以**既有 Binding 的部署目标**为对象，不能用保留结果反向扩写发现
实例或准入集合。

## 3. 现状 `[CURRENT]`

| 环节 | 当前行为 | 位置 |
| --- | --- | --- |
| 扫描 | 每 2s 扫描 procfs；完整扫描以本轮观察集合为准；boot ID 不匹配的实例被丢弃 | `v2/apps/asc-daemon/src/scope_discovery.rs`（`SCAN_INTERVAL`、seed 的 `retain`） |
| 提交 | 每轮扫描调用 `sink.sync_observed_instances(scope, instances, uids, generation)`；实例集合不持久化 | `v2/crates/asc-pap/src/service.rs`（`ScopeBindingSink`） |
| 退役判定 | 已有 Binding 的进程不在本轮实例集合中即 `retire`，置 `PendingDelete`；`retire` 跳过已在删除流程中的 Binding | `v2/crates/asc-policy-repository-sqlite/src/pap.rs`（`reconcile_existing`、`retire`） |
| 回收 | Reconciler 按 route 分组调用后端 `delete`，只在目标观测为 Absent 时记为成功 | `v2/crates/asc-pcp/src/reconciler.rs` |
| Lua-LSM 成员 | 根注册后标记已有后代；`task_alloc` 为范围内父任务的子进程标记成员；`bprm_check_security` 在 exec 时保留；未标记进程仅在原根任务仍存活时按祖先链归属 | `v2/crates/asc-lua-lsm-protocol/src/file_protection.lua` |
| Lua-LSM 计数 | `member()` 首次标记时递增模块内 `ever`；`task_free` 对已标记任务递增 `exited`；`complete/<epoch>` 交接已用 `ever`/`exited` 作原子栅栏 | 同上 |
| Lua-LSM 卸载 | 模块卸载后，仍存活的后代失去该 Binding 的保护 | `v2/crates/asc-lua-lsm/README_zh.md`、`README.md` |
| AgentSight | 按 domain 采纳/撤销；enforcement-protocol 的 Binding 没有成员计数或存活查询 | `src/agentsight/crates/enforcement-protocol/src/lib.rs` |
| 显式删除 | `finish_scope_discovery` 退役该 Scope 的全部 Binding，不经过 discovery 实例门控 | `pap.rs`（`begin_scope_delete`、`finish_scope_discovery`） |

结论：根进程退出后，存活后代仍是后端成员，但不再是发现实例。发现侧把“根不再出现”
直接解释为“无需保护”，随后卸载模块或撤销 domain。这与 Issue 目标 (a) 冲突；而目标
(b) 所要求的“后端确认受管集合为空后再回收”目前没有观测入口。Scope 保持 Active、
Binding 暂时为空不删除 Scope 的既有契约（契约 §3）只覆盖了 Scope 记录，没有覆盖
后端部署。

## 4. 目标语义 `[TARGET]`

**R1 根退出不撤销保护。** 自动发现不再观察到根进程后，只要后端报告该 Binding 仍有
受管成员，就不得删除其后端部署。存活成员继续按 Binding 保存的策略快照执行文件策略；
其 fork/exec 后代继续继承成员身份。

**R2 回收以成员清空为准。** 删除后端部署之前，后端必须报告受管成员集合为空（按每个
可部署目标分别判定）。发现实例集合不是该判断的依据，局部扫描失败也不能当作集合清空。

**R3 观测结果与失败方向。** 后端回答限定为四种：

| 结果 | 含义 | 自动路径动作 |
| --- | --- | --- |
| `Live` | 仍有受管成员 | 保留部署，Binding 不进入 `PendingDelete` |
| `Empty` | 受管成员集合为空 | 允许退役与回收 |
| `Unsupported` | 后端没有可核对的原子排空能力（当前包括 AgentSight） | 维持 `[CURRENT]` 自动回收，并在 Binding 诊断与日志中标注“后端不支持成员观测”；不得记作满足 R1/R2 |
| `Unavailable` | 观测本身失败（控制面错误、超时、目标不可达） | 保留部署并重试；不得当作 `Empty` |

混合目标（一个 Binding 有多个部署目标/route）按以下顺序聚合：任一目标 `Live` → 保留；
无 `Live` 但存在 `Unavailable` → 保留并重试；其余（全部为 `Empty` 或 `Unsupported`）→
允许回收。`Unsupported` 不得被记作满足 R1/R2。

**R4 显式撤回不受 R2 约束。** Scope 删除、管理员清理、本地证据失效仍立即撤回：先接受
删除意图，再停止发现、撤销后端部署并回收记录。此时存活成员会失去保护，文档与诊断须
明确这一点。R2 只门控自动发现路径。显式删除也不得因成员存活而回滚为保留。

**R5 重启与守护进程停止。** 停止 SecCore 时后端部署继续运行。同一 boot 内重启从**全部
非删除状态**的 Binding（`PendingApply`、`Applying`、`Ready`、`ApplyFailed`）重建 discovery
seed，保留的 Binding 维持原 phase，不强制为 `Ready`；中断的 apply/delete 按既有重试预算
恢复。boot ID 变化（旧 boot 身份）按既有规则退役，旧 boot 实例不参与保留判断；PID 复用
不得让新进程被当作旧实例重新采纳。保留只适用于与当前 boot 实例或当前部署记录匹配的
Binding 及其 revision/部署目标；in-flight 或部分失败的部署在恢复后重新观测，期间观测
不可靠时按 `Unavailable` 保留。

**R6 状态机不变。** 保留只改变 `retire` 的前置条件，不新增 phase，不跳过
`PendingDelete → Deleting → Deleted`。保留期间 Binding 维持既有状态，诊断字段/日志记录
保留原因与观测结果；保留不是失败，不消耗 Reconciler 重试预算。

**R7 有界性与原子性。** 观测只在根进程从本轮实例集合中消失、且该 Binding 仍有可核对的
部署目标时发起，正常路径没有额外内核调用。`Empty` 结论必须来自后端同一实例上的**原子
排空证明**：证明成立时后端同时进入“拒绝新增成员”状态，使空集在卸载前保持有效；仅把一次
普通查询放在卸载附近不构成安全保证。证明失败、读数变化或能力不明时一律保留并重试。
自动路径每 2s 复核，不引入无界等待；失败方向优先保留保护（`Unavailable` → 保留），
部署泄漏由显式删除兜底。

## 5. 后端观测契约 `[TARGET]`

### 5.1 Lua-LSM

新增控制命令 `drain`（无参数），替代早先“只读 `alive`”的提法。它必须在同一模块实例上
给出**原子排空证明**，而不是任意两次独立读数：

- 读 `ever` → 读 `exited` → 再读 `ever`（与 `complete/<epoch>` 相同的双端栅栏）。
- 前后 `ever` 不等，或 `ever != exited` → `EAGAIN`/`ESRCH`，不进入排空态；调用方按
  `Live`/`Unavailable` 保留并重试。典型反例：读 `ever=1` 后有成员 fork（`ever=2`）、
  父任务退出（`exited=1`），朴素实现会误报空集；双端栅栏必须拒绝该样本。
- 栅栏相等且 `ever == exited` → 模块置为“已排空”并返回 ACK。已排空状态下
  `seed_root`、`seed`、`member`、`root_candidate` 等**成员生产者**一律拒绝，直到模块
  卸载或被替换；此后唯一有效动作是 unregister。
- 因为排空只在“没有存活成员”时成立，此时不存在可 fork 的受管父任务；未标记进程本来
  也不受该 Binding 保护。因此“已排空”不会让任何受管后代失去继承。若 unregister 失败，
  模块保持已排空并重试卸载，期间没有成员需要保护。

Client 映射：ACK → `Empty` 且绑定当前模块实例；`ESRCH`/`EAGAIN` → `Live`（仍有成员）
或 `Unavailable`（栅栏无效），两者都保留；目标不可达、模块名缺失回读失败 → `Unavailable`，
不得映射为 `Empty`。

能力判定不得把“任意未知命令错误”当作 `Unsupported`。Client 以已保存的部署记录（模板
revision/源码摘要/实例标识）判定该实例是否具备 `drain`：记录明确为旧 revision → 
`Unsupported`；记录支持但调用失败、错误码不唯一（如 `EIO` 或普通打开成功）→
`Unavailable`。观测以模块实例为单位，不跨实例比较计数；卸载/重载后计数清零。模板需要
Lua 5.1 单元测试覆盖双端栅栏、并发 fork/exit、排空后成员生产者被拒绝，以及未知命令
与能力不匹配的映射。

### 5.2 AgentSight

现状没有逐 Binding 的成员查询，也没有服务端区分“自动退役”和“显式撤回”，因此在具备
下述契约前保持 `Unsupported`（维持 `[CURRENT]`）。

目标契约分两层，必须同时成立才启用自动保留：

- **意图区分**：Reconciler 的删除请求携带来源意图 `AutomaticRetirement`（Scope 仍
  Active，由 discovery 退役门控发起）或 `ExplicitRevocation`（Scope 删除/管理员撤回）。
  该意图由 daemon 从持久化的 Scope/Binding 状态构造，**不接受调用方自带字段**；显式
  撤回仍由已有的 Scope 删除授权保证。
- **协议与客户端**：`DetachAgent` 增加意图或等价的“预期空集证明”字段；enforcer 对
  `AutomaticRetirement` 在 domain 仍有存活成员时拒绝（返回冲突），Reconciler 将其按
  可重试保留处理；`ExplicitRevocation` 始终执行。这需要修改 enforcement-protocol、
  Client 与 Reconciler，推翻本文早先“不改变后端协议”的限制。
- 查询/撤销失败或能力不匹配 → `Unavailable`/`Unsupported`，保留并重试；不得用客户端
  在撤销前的一次普通查询替代服务端原子性。

可选择的最小实现是仅 PAP 侧门控（不启用 AgentSight 自动保留，保持 `Unsupported`）；
一旦选择服务端强制，就必须同时交付上述意图与协议变更，不能只增加无条件 veto。

### 5.3 路由与装配

按 route 独立回答，聚合规则见 R3。正式构建没有原生 Lua-LSM Client 时，既有
`RECONCILE_TARGET_UNAVAILABLE`（无法执行删除）与成员观测 `Unavailable` 是不同事实，
不得互相替代。观测实现由 daemon 装配注入 PAP；未注入时等价于 `Unsupported`，保持现状。

## 6. 与状态机、契约的关系

**发现/准入与保留是两个决策。** 保留不得通过把缺失进程重新并入共享实例集合来实现：
`sync_observed_instances` 的实例集合同时驱动 `reconcile_existing`（`pap.rs:433-486`、
`797-809`）和新 Binding 的创建，向其中注入合成进程会让同一进程的另一条 Binding 无法
按自身观测退役，甚至在后续 Scope 快照下凭空创建新 Binding。

- 准入保持真实：只有 procfs 本轮真实匹配的实例进入发现集合；保留判断不改写它。
- 退役按 Binding 逐个判定：对“根进程本轮缺失”的**每一条**既有 Binding，以其自身
  Binding ID/revision/部署目标为键调用成员观测。`Live`/`Unavailable` 时仅跳过该条
  Binding 的 `retire`，它维持原 phase；共享同一进程的 Binding A=`Live`、B=`Empty`/
  `Unsupported` 时，B 仍独立退役。仅保留后代存活、不再是发现实例的进程**不会**成为
  新 Policy Binding 的准入输入。
- 实现位置在 repository 的 `reconcile_existing`/`retire` 附近：新增按 Scope 列既有
  Binding（含部署目标，只读）后，在单条 Binding 退役前插入观测结果；不新增持久化字段。
  该门控本身不改变 Reconciler 或后端协议；只有 §5.2 选择服务端强制时才需要协议变更。
- 每 2s 扫描自然复核保留；重启后 seed 从全部非删除状态 Binding 重建（见 R5），
  不依赖内存状态。旧 boot 身份不参与保留。
- `POLICY_SCOPE_BINDING_CONTRACT_zh.md` §3 的“Active Scope 不因实例退出、Binding 暂时
  清空而删除”保持不变；本文补充的是“Binding 部署也不因根实例退出而回收”。
- Issue 目标 (c) 的“部署状态与运行时成员观测协调”由本节定义：部署状态（Binding
  lifecycle）不新增状态，成员观测是按 Binding 退役前的前置事实；部署中的 phase 保留
  原值，恢复后重新观测。

## 7. 验收矩阵 `[TARGET]`

真机用例要求专用 Lua-LSM 主机（具备 `CAP_MAC_ADMIN`、可写
`/sys/kernel/security/lua`）；macOS CI 只能执行 U1/U2 与合成 procfs 用例。

| ID | 场景 | 步骤 | 期望 |
| --- | --- | --- | --- |
| L1 | 根退出、后台 worker 存活 | root 注册后 fork 后台 worker 并退出；等待完整扫描；worker 读/写受保护文件；worker 再 fork 子进程 | 访问仍被拒绝；`drain` 返回 `Live`（拒绝排空）；Binding 保持 `Ready`，不进入 `PendingDelete` |
| L2 | 成员清空后回收 | 终止 worker 及其后代；等待下一轮扫描 | `drain` ACK；Binding 经 `PendingDelete → Deleting → Deleted`；模块名回读消失；范围外对照可写 |
| L3 | 重新托管 | worker `setsid`/reparent 到树外后 root 退出 | 仍受同一策略约束；子进程继承 |
| L4 | 显式删除优先 | 成员存活时删除 Scope | 立即撤回，成员失去保护；不因 R2 保留，不回滚 |
| L5 | 排空竞态（真实文件操作） | worker 持续读/写受保护文件，并在退役期间反复 fork；注入 `ever`/`exited` 交错 | 一旦自动退役完成，不得存在仍存活的受管 worker/后代；只要存在这样的成员，Binding 必须保留、模块必须仍在执行策略；观察不到“成功但成员失去保护” |
| L6 | 同一 boot 重启 | 成员存活时重启 daemon | seed 从非删除状态 Binding 重建；原 phase/保留原因保留；扫描后仍受保护 |
| L7 | 旧 boot 清理 | 成员存活时重启主机（boot ID 变化） | 旧 boot 实例按既有规则退役，不参与保留；新 boot 不误保留旧部署 |
| L8 | PID 复用与部署中状态 | 根退出后复用其 PID；另一 Binding 处于 `PendingApply`/`Applying`/`ApplyFailed` | 复用 PID 不被当作旧实例；in-flight Binding 恢复后重新观测，观测不可靠时保留并重试 |
| A1 | AgentSight 成员存活（契约启用后） | 根退出、domain 内进程存活；自动退役 | enforcer 拒绝 `AutomaticRetirement`；Binding 保留 |
| A2 | AgentSight 清空 | 进程全部退出 | 自动 detach 成功，Binding 回收 |
| A3 | AgentSight `Unsupported` 回归 | 未交付意图/查询契约的 enforcer | 行为与 `[CURRENT]` 一致，诊断标注不支持，不声称满足 R1/R2 |
| A4 | AgentSight 显式删除（真实成员存活） | 成员存活时删除 Scope | `ExplicitRevocation` 成功撤销 domain；成员失去保护；不因成员存活被拒绝 |
| U1 | PAP 逐 Binding 保留 | fake 后端：同一进程上 Policy A=`Live`、B=`Empty`/`Unsupported`；保留期间新增 Policy；显式删除路径 | A 保留、B 独立退役；保留后代不创建新 Binding；显式删除不调用观测 |
| U2 | Lua 模板 | Lua 5.1：双端栅栏下并发 fork/exit（含 `ever` 前后不等样本）、排空后成员生产者被拒绝、未知命令/能力不匹配映射 | 变化样本不得返回 `Empty`；仅栅栏相等且 `ever==exited` 才 ACK；能力不明按 `Unavailable` |

## 8. 实施阶段

1. P1：Lua-LSM `drain`（双端栅栏 + 排空态）、Client 能力判定与 Lua 5.1/Client 单元测试
   （不改变行为）。
2. P2：PAP 逐 Binding 退役门控、repository 按 Scope 列 Binding、聚合单元测试；默认
   `Unsupported`，与当前行为等价。
3. P3：daemon 装配 Lua-LSM 观测；AgentSight 若选择服务端强制，交付删除意图、
   enforcement-protocol/Client/Reconciler 变更与 enforcer 拒绝自动非空 detach。
4. P4：专用主机执行 L1–L8、A1–A4。
5. P5：把 `[TARGET]` 转正为 `[CURRENT]`，同步契约与 README。

各阶段可独立合入；P2 在 P3 之前合入不改变线上行为。

## 9. 风险与失败方向

- **部署泄漏优先于保护泄漏**：自动路径观测失败时保留部署；兜底是显式删除 Scope，诊断
  必须可见，避免“保留”变成静默悬挂。
- **计数只能按模块实例解释**：卸载/重载清零；跨实例比较会误判。观测绑定部署目标中
  记录的实例标识；已排空模块在卸载失败时保持拒绝新增成员，避免空集结论失效。
- **AgentSight 原子性**：客户端查询与撤销之间的窗口无法由一次邻近查询弥补；未交付
  删除意图与服务端拒绝前保持 `Unsupported`，不宣称 R1/R2。
- **性能**：观测只在根进程缺失时触发；正常扫描路径零额外调用。保留不进入 Reconciler
  重试预算，因此不会因根缺失反复重试删除。

## 10. 关联

- Issue #10535；PR #10506（Lua-LSM 后端）；#10168 / #10172（采纳缺口）。
- [DPROC-LUA-LSM-001](DAEMON_PROCESS_DEPLOYMENT_CONTRACT_zh.md#lua-lsm-文件后端接线dproc-lua-lsm-001)。
- [Policy Template、Scope 与 Binding 生命周期契约 §3/§3.1](POLICY_SCOPE_BINDING_CONTRACT_zh.md#31-scope-删除与清理顺序)。
- [Lua-LSM 后端说明](../../v2/crates/asc-lua-lsm/README_zh.md)。
