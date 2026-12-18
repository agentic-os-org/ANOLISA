# Policy 崩溃一致性测试

[English](README.md)

本套测试验证 Policy Engine 在 daemon 进程突然退出后的恢复行为。
它运行真实 CLI、UDS 服务、discovery、reconciliation runtime 和 SQLite Repository，
通过受控 AgentSight HTTP mock 控制远端操作。配套 Rust 测试覆盖 Repository/
Reconciler 提交边界；启用可选 `fault-injection` feature 后，还覆盖未提交的 SQL
事务内部边界。普通产品构建不包含 fail-rs 依赖及注入代码。

## 目标与证据边界

| 目标 | 设计原因 | 对应证据 |
| --- | --- | --- |
| 已接受的 assignment 无需用户再次请求即可恢复 | 内存通知和 discovery worker 随崩溃消失，已提交的 Scope 必须继续作为事实来源。 | discovery 恢复及 `scope_saved`/`binding_saved` 窗口 |
| 保留分配标识和策略快照 | 新策略修订通过准入后，自动 Scope 切换到该修订并保留原 ID。每个修订的快照不可变。重启后保留已在该修订上达到 Ready 的 Binding。 | Scope 两次崩溃黑盒场景、Repository 重开契约 |
| 远端 I/O 前持久化清理责任 | Apply 可能远端成功，但响应或本地结果丢失；`UNKNOWN` 表示仍可能需要清理。 | `unknown_saved`、`applied_before_result` 及 Apply/delete 复合窗口 |
| 旧 Apply 结果不能撤销删除意图 | 旧结果版本失效后整笔拒绝，status 与 Deployment 都不更新；保留已有 UNKNOWN。 | 三个复合窗口及 CAS 契约 |
| discovery 停止且最后一个 Binding 删除后才删除 Scope | 提前删除父对象会丢失清理责任；没有匹配实例的 Active Scope 仍需保留以继续发现。 | 两次崩溃间的部分清理、Repository 生命周期契约 |
| 恢复过程中再次崩溃仍能继续 | 重启恢复本身并非原子操作。 | 两次崩溃黑盒场景及 `recovery_saved` |
| 保持 SQLite 跨进程 WAL 锁 | 外部 SQLite reader 不应破坏 SHM 协调或引发 SIGBUS。 | WAL 锁契约、黑盒 `saved()` 的独立只读连接查询 |

故障模型是 **SIGKILL AgentSecCore**，保留同一 SQLite 文件，host boot 不变。
HTTP mock 和目标进程独立存活，除非用例明确终止目标进程。这里不覆盖断电、宿主机重启、
文件系统损坏、AgentSight 重启或真实 eBPF enforcement。
认证也使用 mock：HTTP 服务只检查 Bearer header，不校验 token 的有效性。

恢复不承诺 HTTP exactly-once。结果不确定的 Apply 可以针对同一目标身份幂等重放。
测试明确禁止的是：已持久化 `Ready` 的 Binding 在重启后额外 Apply，以及删除已经取代
Apply 后恢复旧的 Apply。

## daemon 黑盒矩阵

以下生命周期测试与后文存储用例均纳入默认 CI；延期协议缺口复现用例需显式启用。
通过 RPC、已提交 SQLite 状态和 mock HTTP gate 确认杀进程
窗口，不通过产品 failpoint 选择 daemon 内部的精确指令位置。

| 测试 | 已确认的前置状态与崩溃窗口 | 预期恢复行为 | 当前结果 |
| --- | --- | --- | --- |
| [`test_scope_recovers_discovery_and_preserves_binding_across_two_crashes`](test_scope_recovery.py) | 没有匹配进程时，将目标策略更新到 revision 2。在首次发现前和进入 Ready 后分别重启。 | 发现的实例绑定 revision 2，第二次重启保留 Binding，撤销 Policy 后清理本地和远端。 | 自动路径待 Linux 验证 |
| [`test_process_exit_during_crash_cleans_binding_and_rematches_only_new_instances`](test_scope_recovery.py) | 在 Apply 前阻塞 health 响应，杀 daemon，并在停机期间结束匹配进程。 | 不向已退出实例发 POST，保留自动分配，发现新实例并在撤销 Policy 后清理。 | 自动路径待 Linux 验证 |
| [`test_delete_then_crash_cleans_apply_committed_before_its_reply`](test_binding_recovery.py) | 远端 Apply 已提交，阻塞 HTTP 响应；撤销来源 Policy 后，Scope 与 Binding 已进入 `Deleting`/`PendingDelete`，Deployment 仍为 `UNKNOWN`；杀 daemon。 | 恢复删除，清理已登记目标，删除 Binding 和 Scope，不额外 POST。 | 自动路径待 Linux 验证 |
| [`test_delete_during_apply_then_crash_cleans_committed_target`](test_binding_recovery.py) | 在协调器执行前阻塞 Apply。撤销来源 Policy，再放行 Apply 到 `after_apply` gate，确认远端已提交后杀 daemon，HTTP 响应仍被阻塞。 | 恢复以 HTTP 204 删除已提交目标，移除 Binding 和 Scope，不额外 POST；禁止崩溃前 DELETE 或恢复时 404。 | 自动路径待 Linux 验证 |
| [`test_late_apply_cannot_outlive_confirmed_scope_cleanup`](test_binding_recovery.py) | 已收到的 Apply 在进入协调器执行前被阻塞。接受删除，杀 daemon 并重启；恢复 DELETE 得到 `binding_not_found`，本地清理完成，再放行旧 Apply。 | 本地确认清理后，旧 Apply 不得留下远端目标。 | **需显式启用的已知失败：延期处理的 AgentSecCore/AgentSight 协议缺口** |
| [`test_partial_scope_cleanup_survives_two_crashes_without_reapplying`](test_binding_recovery.py) | 两个 Binding 已 `Ready`；阻塞两个已提交 DELETE 的响应，杀 daemon；重启后放行一个目标的响应，确认剩余一个 Binding 且 Scope 为 `Deleting`，再次杀进程。 | 第二次恢复清理剩余目标并删除 Scope；POST 仅为最初两次，清理恢复不执行 Apply。 | 自动路径待 Linux 验证 |

### 存储准入与重试恢复

[`test_storage_recovery.py`](test_storage_recovery.py) 增加真实进程验证：

| 测试 | 必须满足的行为 |
| --- | --- |
| `test_unusable_policy_database_rejects_startup_without_losing_responsibility` | 未知 schema、坏 Binding JSON、不安全权限及真实 SQLite 写锁使启动在 UDS/远端 I/O 前失败。保留完整 SQL 数据、schema 版本和文件身份；正常 WAL checkpoint 可改变主文件字节。 |
| `test_shared_sqlite_write_lock_retains_both_results_and_recovers_without_http_replay` | 两个远端 Apply 已提交后，外部 BEGIN IMMEDIATE 阻止结果写入。新 PAP 写入失败、两个 UNKNOWN 结果保留；释放锁后 Ready，不重复 HTTP。读取返回已提交数据或明确 unavailable，不伪报空列表。 |
| `test_pending_retry_budget_resets_in_a_new_daemon_process` | 两次失败后 SIGKILL；同 DB/Binding 新进程获得五次预算，还能经历四次失败后成功。 |
| `test_exhausted_transient_apply_recovers_from_discovery` | 连续五次 HTTP 临时失败后，发现循环把相同进程和版本的 Binding 自动恢复至 Ready。 |
| `test_rejected_binding_survives_restart_and_recovers_with_new_policy_revision` | 重启后保留永久拒绝，另一个实例达到 Ready，更新来源 Policy 后两个实例都绑定新 revision。 |

BUSY 使用真实 SQLite 写锁；真实 READONLY/FULL 分类与 Runtime 错误注入仍分别属于组件验证，
不是实际文件系统故障实验。普通 UID 授权见
[`test_policy_cli_errors_e2e.py`](../e2e/test_policy_cli_errors_e2e.py)；正向授权与拒绝用例需要
允许切换客户端 UID 的 root 环境，只映射 UID 0 的 namespace 不能运行这些用例。

### HTTP gate 与重复运行

[`conftest.py`](conftest.py) 提供四个边界：

| Gate | 到达时已发生的事情 |
| --- | --- |
| `health` | 已收到 health 请求；延迟响应，使 daemon 尚不能准备并发送 Apply。 |
| `before_apply` | 已收到 Apply POST；协调器操作尚未执行。 |
| `after_apply` | 远端 Apply 已提交，协调器锁已释放；延迟 HTTP 响应。 |
| `after_delete` | 远端删除已提交，协调器锁已释放；延迟 HTTP 响应。 |

Apply 中撤销的用例在创建来源 Policy 前设置两个 Apply gate。先撤销该 Policy，再确认远端
Apply 提交，随后杀 daemon；通过屏障而非 sleep 控制顺序，不声称覆盖恢复清理后才执行
的晚到 Apply。

双目标用例在请求删除前设置两个 DELETE gate。每个 gate 会阻塞所选目标的重复响应，
包括重启 daemon 发出的请求。这样可以保持“部分清理完成”的窗口，不依赖请求顺序，
也不会阻塞无关的协调器操作。

Gate 确认有意义的窗口，但 worker 调度、discovery、HTTP 处理和并发 SQLite reader
仍有竞争。重复运行用于发现这些竞争；它不是失败后自动重试并抹去失败结果。

## SQLite/PCP 精确崩溃矩阵

[`crash_recovery.rs`](../../../v2/crates/asc-policy-repository-sqlite/tests/crash_recovery.rs)
杀掉运行真实 Repository 和 `BindingReconciler` 的子进程，使用测试 Adapter/Client
及独立存活的 TCP mock 账本。测试 wrapper 在选定提交或远端操作之后输出 gate；
父进程确认 gate，再发送 SIGKILL。discovery 同步和恢复由测试 harness 驱动，
不验证 daemon 的启动和 runtime 装配。

创建类窗口恢复后，必须有一个 `Ready` Binding，策略保持原快照；如果崩溃前已创建
Binding，其 ID 必须保持不变。最后显式删除后，Binding、Scope、mock 目标均为空。
删除类窗口则必须继续完成已经接受的删除。

| 窗口 | SIGKILL 前的边界 | 选择原因 |
| --- | --- | --- |
| `scope_saved` | Active Scope 已提交，尚无 Binding。 | assignment 不能依赖 discovery 启动或内存通知。 |
| `binding_saved` | `PendingApply` Binding 已提交，尚未 claim。 | 已提交 Binding 不能依赖内存队列项。 |
| `claim_saved` | `Applying` claim 已提交，尚未登记目标。 | 执行者崩溃不能让 Binding 永久卡住。 |
| `unknown_saved` | Apply I/O 前，目标身份和 `UNKNOWN` 已提交。 | 没有确认结果时也必须保留清理责任。 |
| `applied_before_result` | mock Apply 已提交，本地 Deployment 仍为 `UNKNOWN`。 | 覆盖远端成功、本地观察丢失。 |
| `result_saved` | `Ready` 结果已提交。 | 重启不应重新 Apply 已完成的任务。 |
| `delete_intent` | Scope `Deleting` 已提交，discovery 停止屏障尚未完成。 | 恢复须完成屏障并向所属 Binding 传播删除。 |
| `stop_saved` | discovery 停止标记和 Binding 删除意图已提交。 | 已接受删除不能依赖之后的唤醒通知。 |
| `delete_unknown_saved` | 删除目标以 `UNKNOWN` 登记完成，尚未发出 DELETE I/O。 | 删除 worker 丢失后仍需清理。 |
| `removed_before_result` | mock DELETE 已提交，本地删除结果尚未保存。 | 丢失结果后重复清理必须安全。 |
| `delete_result_saved` | Binding 删除及最后的 Scope 删除已提交。 | 已完成清理在重启后应保持完成。 |
| `recovery_saved` | 先在 `claim_saved` 崩溃；恢复提交 `PendingApply` 后再次杀进程。 | 恢复自身的状态转换也必须承受再次崩溃。 |

另外三个窗口把 **未完成的 Apply 与已接受的 Scope 删除组合起来**，补充分别测试
创建和删除无法覆盖的交错：

| 窗口 | 崩溃时持久化状态 | 必须达到的恢复结果 |
| --- | --- | --- |
| `compound_delete_intent` | 远端 Apply 已提交；Scope `Deleting`，Binding 仍为 `Applying`，Deployment `UNKNOWN`。 | 完成 discovery 停止，清理目标。 |
| `compound_pending_delete` | 远端 Apply 已提交；Scope `Deleting`，Binding `PendingDelete`，Deployment `UNKNOWN`。 | 继续删除，不再次 Apply。 |
| `compound_result_superseded` | 旧 Apply 结果已被整笔拒绝，Binding 仍为 `PendingDelete`，Deployment 仍为 `UNKNOWN`。 | 按已有责任清理目标，不再次 Apply。 |

每个复合用例还断言远端操作序列严格为 `apply, delete`。
这些 wrapper 场景用两个父测试覆盖 **12 + 3 个窗口**。Rust 还会收集 `crash_child`
辅助测试和下述 SQL case，因此测试项数不等于崩溃窗口数。

单元测试
[`sigkill_before_discovery_commit_rolls_back_pin_and_all_bindings`](../../../v2/crates/asc-policy-repository-sqlite/src/tests.rs)
另在生产 discovery 事务 COMMIT 前杀子进程，验证 PID pin/Binding 及 200 个实例批次
均不部分保留，重开后可重新准入。该 gate 仅编入 cfg(test)，不进入 daemon binary。

### 可选白盒事务矩阵

[`fault_points.rs`](../../../v2/crates/asc-policy-repository-sqlite/tests/crash_recovery/fault_points.rs)
提供六组配对场景，覆盖十个事务窗口。每组均有独立命名的 `baseline_*` 测试，
使用相同准备和 Repository 操作，不配置 failpoint，也不杀子进程。baseline 在默认
feature 和启用 `fault-injection` 时均运行；六个 crash 变体需要启用该 feature。
两种模式分别检查预期事务状态，并共享重放、收敛和清理断言。

crash 变体复用原有子进程、SIGKILL、真实 Repository/Reconciler 和远端账本。
仅子进程配置 fail-rs callback：
到达断点后确认边界并暂停，父进程杀掉子进程。不以 panic、注入错误或正常事务回滚
代替进程死亡。

Scope 准入与实例同步是两个事务。已提交 Scope 尚无 Binding 是合法状态；要求一起
提交的是同一次实例同步事务中的 pin 与 Binding 改动。

| 窗口 | SIGKILL 前的边界 | 恢复要求 |
| --- | --- | --- |
| `sql_scope_inserted` | Scope 已 INSERT，准入尚未提交。 | 不保留 Scope 或 Binding；此前 Policy 提交保留。恢复不能发现未接受的 assignment。 |
| `sql_instances_pinned` | PID pin 已 UPDATE，尚未插入 Binding。 | pin 和 Binding 展开回滚；已提交的 Active Scope 保留。 |
| `sql_instances_binding_inserted` | 两个策略 Binding 中第一个已插入。 | 不保留部分展开。恢复后恰有两个 Ready Binding；再次重启保持身份且不再 Apply。 |
| `sql_discovery_stopped` | 停止标记已更新，尚未退休 Binding。 | 标记与退休回滚；此前提交的 Scope 删除意图保留并在恢复后完成。 |
| `sql_discovery_binding_retired` | 两个 Binding 中第一个已退休。 | 两个 Binding 原快照和版本保留，停止标记未设置；恢复后删除两者且不 Apply。 |
| `sql_cas_state_saved` | Binding 状态已保存，尚未执行 write receipt SQL。 | 状态、版本、Deployment、receipt 一起回滚。重放原写入只应用一次。 |
| `sql_cas_after_transaction` | CAS 已提交，尚未向调用者返回结果。 | 状态与对应 digest/receipt 保留。同一写入重放返回 `AlreadyApplied`，不再次增加版本。 |
| `sql_unknown_state_saved` | Apply claim 已提交；UNKNOWN 已写入但事务未提交。 | Applying 保留，但无 Deployment 或远端 Apply。恢复后执行一次 Apply，再次重启不重复。 |
| `sql_binding_deleted` | 最后一个 Binding 已 DELETE，尚未执行 Scope 最终删除 SQL。 | 回滚后 Binding、Deleting Scope 及 UNKNOWN 清理责任均保留。恢复可能重复 Delete。 |
| `sql_scope_finalized` | 最后一个 Binding 和 Scope 已删除，事务尚未提交。 | 回滚后两者及清理责任均保留；恢复删除两者及远端目标。 |

每次重开数据库均执行 `quick_check` 和 `foreign_key_check`。失败时保留临时目录并
输出路径，包括 DB、仍存在的 WAL/SHM 文件及远端账本。事务内 callback 不会重入
Repository。这些测试不在 SQLite 的 WAL 写入/fsync 实现内部注入故障，也不覆盖断电。

最终清理在同一事务中移除 Binding 并最终删除 Scope，没有更早提交的空 Deployment
快照。因此两个移除窗口均断言：即使远端目标已经不存在，回滚后仍保留 Deleting
Binding、status version 5，以及一个 UNKNOWN Deployment、`lastConfirmed=PRESENT`。
恢复时重复 Delete，一起移除 Binding 和 Scope，再次重启不产生额外 I/O。测试验证
清理责任保留，不假设远端删除恰好执行一次。

父场景在整个生命周期共享标准库 mutex，包括 Repository 准备与资源释放。若不
串行化，另一个测试启动的子进程可能继承尚未关闭的数据库租约 FD；即便设置
`CLOEXEC`，也要到 exec 才关闭，从而在立即重开数据库时造成假的 `AlreadyOpen`。
场景间串行化保留各场景内部的 Apply/删除交错。失败场景先释放自己的资源，再释放
guard；后续场景恢复 poisoned mutex，仍会继续执行。没有添加重试或放宽租约检查。

完整 feature 套件十五项收集测试：六个 baseline、覆盖十个白盒窗口的六个 crash
变体、原有两个父测试和子进程 helper。baseline 失败指向正常操作、fixture 或环境
问题；baseline 通过而 crash 失败，可将排查范围缩小到中断、恢复或注入路径，
但不能仅凭这一结果认定是产品缺陷。旧观察写入现已不可达，删除了该事务内
断点，改由 `compound_result_superseded` 验证整笔拒绝后 UNKNOWN 与删除意图保留。

## 存储故障与 Runtime 组合回归

[`storage_faults.rs`](../../../v2/apps/asc-daemon/tests/reconciliation/storage_faults.rs)
使用真实 SQLite、PCP、Adapter 与多 worker runtime，在 Repository 端口模拟写前 I/O
失败或提交后 `OutcomeUnknown`。它是组件故障测试，不是 SIGKILL 或真实磁盘故障测试；
重启分支关闭 runtime、释放 Repository 后重新打开同一数据库。

四个写入边界（claim、UNKNOWN 登记、Apply 结果、最终删除）分别覆盖提交前/后和
运行中恢复/重开数据库，共十六项。受阻 Binding 的存储写入连续失败六次；另一 Binding
仍须达到 Ready。Scope 删除不发入队通知，恢复后必须清空其 Binding/Scope；断言原
write ID 重放、无额外 Apply，以及只在重启丢失 DELETE 结果时重复清理。

另外四项使用默认四次自动重试预算，缩短定时器：先让旧 Apply 遇到四次可重试远端
失败，再叠加结果写入失败和 Scope 删除；分别验证运行中恢复、重开 DB、正常通知和
新 Delete 首次失败后仍能重试。旧结果取消后 UNKNOWN 不变，新 Delete 不继承旧预算。

## 相关契约与已知缺口

- [`contracts.rs`](../../../v2/crates/asc-policy-repository-sqlite/tests/contracts.rs)
  覆盖 CAS/ABA 冲突、旧 Apply 观察与新删除交错、Scope 原子最终删除、快照准入、
  重开恢复、WAL 锁保持，以及不安全 DB/sidecar 拒绝。这些不全是 SIGKILL 测试。
- [`endpoint_recovery.rs`](../../../v2/crates/asc-policy-repository-sqlite/tests/endpoint_recovery.rs)
  验证持久化清理目标在 endpoint 改变后拒绝发送 I/O、保留责任；恢复原 endpoint、
  轮换 token 后清理成功。它使用 close/reopen，不杀进程。

协议缺口在于**过早解除清理责任**：AgentSecCore 把 `binding_not_found` 当成 `Absent`，
但 AgentSight 不会为未知 ID 持久化删除屏障，旧 Apply 仍可能在 DELETE 之后执行。
本地 `UNKNOWN` 记账和 CAS 无法约束 daemon 崩溃前远端已接受工作的执行顺序。
协议修复延期到当前 PR 之外；复现用例保留原有安全断言，默认 skip，设置
`ASC_TEST_DEFERRED_PROTOCOL=1` 后启用并仍会失败。默认 CI 场景通过不代表协议缺口已修复。

每次运行在对应 PR/CI 记录被测源码版本、命令、环境、结果和跳过项。
旧版本测试数量及 PASS 不证明当前覆盖，也不证明超出本故障模型的生产崩溃安全。

## 运行与诊断

使用 Linux，以及项目的 Python 3.11.6 和 pytest 环境。从 `src/agent-sec-core` 构建，
然后在 root 测试环境中运行 daemon 测试：

```bash
(cd v2 && cargo build --locked -p asc-daemon -p asc-cli)
PATH="$PWD/v2/target/debug:$PATH" agent-sec-cli/.venv/bin/python -m pytest tests/v2/crash_consistency -v
```

Mock 绑定 `127.0.0.1:7396`，须在测试环境停止占用该端口的服务。测试共享此地址，
必须串行执行。fixture 使用 `/var/log/sysak/.agentsight/.dashboard_token`，
保留已有 token，仅删除自己创建的 token。SQLite、socket、日志和复制的目标可执行
文件位于 pytest 临时目录。优先在一次性 root 容器中运行，避免使用已安装系统 daemon
所在的环境。

以下命令分别运行五个默认场景（明确显示延期用例被 deselect），以及显式启用原有
协议缺口安全断言：

```bash
PATH="$PWD/v2/target/debug:$PATH" agent-sec-cli/.venv/bin/python -m pytest tests/v2/crash_consistency -k 'not late_apply' -v
ASC_TEST_DEFERRED_PROTOCOL=1 PATH="$PWD/v2/target/debug:$PATH" agent-sec-cli/.venv/bin/python -m pytest tests/v2/crash_consistency/test_binding_recovery.py -k late_apply -v
```

将第一条命令作为独立运行重复执行，记录每次结果。默认完整套件会将协议复现用例报告为 skip。
配套 Rust 检查也从同一组件目录运行：

```bash
(cd v2 && cargo test --locked -p asc-policy-repository-sqlite)
```

排查 baseline 失败时，可使用默认 feature，在不注入故障时单独运行同一组 SQL 场景：

```bash
(cd v2 && cargo test --locked -p asc-policy-repository-sqlite --test crash_recovery baseline_ -- --nocapture)
```

启用注入点后，在同一套件中运行配对的 baseline 与 crash 测试。构建产物与普通
daemon/打包产物分开。发布构建不要启用 `fault-injection` 或使用 `--all-features`：

```bash
(cd v2 && cargo test --locked -p asc-policy-repository-sqlite --features fault-injection --test crash_recovery --target-dir target/fault-injection -- --nocapture)
```

现有 Source Build workflow 在 Ubuntu 22.04 和 Alinux4 中通过
`Run V2 policy crash consistency tests` step 执行上述命令，同时运行 baseline 与 crash
变体。Rust 分别报告每个变体，断言失败后仍运行其余测试；任一变体失败都会使套件失败。
Python V2 E2E 命令不会收集这些 Rust 测试，raw/RPM 发布构建保持关闭故障注入。

设置 `ASC_CRASH_DAEMON_LOG=debug` 启用 daemon 诊断，fixture 不改变 CLI stderr 契约。
Teardown 在每个用例临时目录中保存 `daemon-N.stderr.log` 和 `daemon-N.stdout.log`，
并在捕获输出中打印 daemon 退出码、HTTP 轨迹。关联 Scope/Binding ID、目标 ID、CAS
版本及已输出的 OTel trace/span ID。SIGKILL 可能丢失缓冲日志；应通过已提交 SQLite
状态和 mock 操作轨迹确定实际到达的边界。先区分意外退出、屏障超时和恢复断言失败，
再决定修改产品代码还是测试断言。
