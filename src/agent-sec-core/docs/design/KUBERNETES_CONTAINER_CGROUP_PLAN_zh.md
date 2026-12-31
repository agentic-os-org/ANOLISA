# AgentSecCore 与 AgentSight 的 Kubernetes 容器 cgroup 身份实施计划

SecCore 在 `shareProcessNamespace: false` 的 Pod 中识别指定的业务容器，取得其 cgroup，并将当前文件策略绑定到该实例。只有 Cedar 的 `SecCore::Cgroup` 主体明确选择 Kubernetes 容器，且与受信部署配置一致，才会派生 `kubernetes_container_cgroup` Scope。

**免挂载登记（2026-12-21）**　SecCore 按 [Sight b3175f5 契约 §4.1](https://github.com/Daydreamer-Li/ANOLISA/blob/b3175f5bde477bd23c977c2bef7a613d49a6c0fc/src/agentsight/docs/design/acs-cgroup-seccore-interface_zh.md#L239-L291) 为 v1 memory 与 v2 unified 接入 `register_observed_cgroup_target`。登记与换代条件见 [V2 README](../../v2/README.md#kubernetes-whole-container-file-policies)。该版 Sight 的免挂载执行端仅支持 v1 memory 和 containerd 完整 ID 目录。远端 ANCK 5.10 的登记和 Cedar 自动部署验收见 §6.7–6.8。下列早期实测使用不同的登记协议。

**联调记录（2026-12-17）**　[SecCore 容器客户端](../../v2/crates/asc-agentsight-client/src/client/cgroup.rs) 直连 enforcer 私有 Unix socket，按 [AgentSight `206e96a78` 的协议](https://github.com/Daydreamer-Li/ANOLISA/blob/206e96a78029faf64c9bed7f11954b2223005430/src/agentsight/docs/design/acs-cgroup-seccore-interface_zh.md) 登记目标、下发文件策略并核验回执。部署条件见 [V2 README](../../v2/README.md#kubernetes-whole-container-file-policies)，读写删实测见 §6.6。§3–4 的 HTTP 扩展是早期设计，§6.4 记录 ACS 协议替身实验，§6.5 记录较早的 `05ea4bb6e` 防删除预览版。两个版本的 cgroup 请求格式不兼容。

**本期通过条件**

1. 在支持的运行时和容量内，目标实例和策略意图稳定、依赖恢复后，SecCore 最终为该实例下发当前策略。允许在容器首次启动和重建后短暂待绑定，窗口内的文件操作可能放行。
2. 只绑定指定容器的当前实例。身份不明时保留待发现状态，禁止猜测 ID、选取同 Pod 的其他容器或扩大到整个 Pod。
3. Policy 创建成功以策略已持久化并可按 ID、revision 查询为准。对外判定保护已生效，以**当前实例、当前期望策略版本**对应的 Binding 的 `status.phase == READY` 为准。

## 1. 用两种身份回答两个问题

| 对象 | 建议保存的身份 | 生效范围和寿命 |
| --- | --- | --- |
| Scope 选择器 | `kind=kubernetes_container_cgroup`、`podUid`、`containerName` | 表达“保护这个 Pod 中名为 agent 的容器”。业务容器重建时沿用；新 Pod UID 是新目标。namespace 和 Pod 名供 API 定位，返回 UID 必须匹配。 |
| Binding 的具体实例 | 同一个 `kind` 与逻辑目标，加完整 `containerId`、执行内核的启动身份、cgroup 层级与 `cgroupId` | 表达这次实际安装到哪里。容器换代或内核重启须重新解析。v2 记录统一层级，v1 记录双方共同使用的控制器（本次为 memory）。 |

以下文件策略通过普通 Policy API 提交，使用 `seccore.system` revision 3。

```cedar
forbid(principal is SecCore::Cgroup,
       action == SecCore::Action::"file.read", resource is SecCore::File)
when { principal has kubernetes && principal.kubernetes.containerName == "agent"
       && resource.path == "/workspace/secret" };
```

PAP 从受信的部署配置补齐 Pod UID。若语句同时指定 `principal.kubernetes has podUid && principal.kubernetes.podUid == "<pod-uuid>"`，该 UID 必须与当前 Pod 一致。缺少配置、容器名或 UID 不符时，该语句显示为未分配，不得回退到进程树或整个 Pod。

单机可将上面的容器谓词换成 `principal has cgroupId && principal.cgroupId == "5690"`。两种条件互斥。单机按内核中非根 cgroup 的完整十进制 ID 查询本机 memory v1 或 unified v2 层级，核验匹配后固定启动 ID 和层级。确认对象消失或内核换代后不自动跟随复用的 ID。登记时省略 Kubernetes 属性。当前 Sight b3175f5 尚缺单机观测登记后端，单机验证范围限于 SecCore 发现、下发契约与失败状态。

相同目标复用 Scope。既有进程 Scope 的分组键和 ID 保持不变。多条语句属于同一 Policy 且选中同一实例时，合并到该 Policy 的一个 Binding。不同 Policy 独立生成 Binding。

**单独跟踪多 Binding 并存。** 当前 Sight 对同一登记只允许一个活动 Binding。后续 Binding 报 `AGENTSIGHT_CGROUP_BINDING_CONFLICT`，不能覆盖当前策略或误报 `READY`。活动策略撤销后，等待中的 Binding 可以重试。多个独立 Binding 同时生效及各自撤销的语义留待双方另行确认。

## 2. 从入口到内核

1. **策略与目标。** 编排层向 `osharness` 注入业务容器名和本 Pod 元数据。镜像自带策略和用户动态策略均走普通 Policy API。daemon 不再根据启动参数导入策略。创建成功只表示 Policy 已保存，Scope 派生、发现和下发异步执行。已持久化的策略在 daemon 重启后重新对账，已删除的策略不恢复。旧版启动导入的手工 Scope 需切换为显式 Cedar 主体，升级时旧 Scope 会进入清理。
2. **监听容器实例。** Scope worker 启动或恢复时，用已有 HTTPS 客户端 GET 本 namespace 的具名 Pod，校验集群 CA 和注入的 Pod UID。先处理已有目标，再从响应的 `metadata.resourceVersion` 开始 watch，带上 `fieldSelector=metadata.name=<实际 Pod 名>`。事件、短 watch 超时、断线或 `410 Gone` 都会触发重新 GET，worker 核实当前状态后从新的 resourceVersion 继续 watch。普通业务容器按名称读 `status.containerStatuses`，原生 sidecar 形式的 osharness 从 `status.initContainerStatuses` 取自身实例。业务容器有 `state.running` 和完整 `containerID` 即可开始发现，无需等待 Pod Ready 或无关 sidecar 就绪。osharness 的 startupProbe 只检查自身能否开始工作。[发现 worker](../../v2/apps/asc-daemon/src/scope_discovery.rs) · [工作区 HTTP 依赖](../../v2/Cargo.toml) · [Kubernetes watch 语义](https://kubernetes.io/docs/reference/using-api/api-concepts/#efficient-detection-of-changes) · [原生 sidecar 启动顺序](https://kubernetes.io/docs/concepts/workloads/pods/sidecar-containers/#sidecar-containers-and-pod-lifecycle)
3. **匹配 cgroup 并生成 Binding。** 对运行中的目标，按 §2.1 从受信的目录句柄或内核快照取得同一实例、同一层级的 cgroup ID。若 Pod 状态先到而内核暂不可见，worker 独立重试，即使此后没有 Pod 事件也能收敛。提交前重读 Pod 核对 UID、运行实例，并按当前 Scope generation 提交。多条策略复用同一实例观测。PAP 按实例和 Policy 幂等创建 Binding，跟踪旧安装的撤销责任。API 超时、权限错误或不完整快照保留已有安装并报告观察失败。防护侧重启后对账持久化意图与 AgentSight 实际安装，按 §4.2 更新相应 Binding。[PAP 恢复与对账](../../v2/crates/asc-pap/src/service.rs) · [SQLite 实例同步](../../v2/crates/asc-policy-repository-sqlite/src/pap.rs)
4. **翻译与执行。** SecCore 将已确认的 Kubernetes 容器实例翻译为通用的 `cgroup_id` 执行目标，沿用原文件策略。AgentSight 在文件 hook 中匹配当前任务所属目标容器及其子 cgroup；用未选中的同 Pod 容器作反例。Host 进程树仍按 PID/domain 执行。执行侧若不认识新目标或不支持该层级，返回不支持及原因。业务独占 PVC 的路径必须按业务挂载视图解析；cgroup 身份本身无法解析文件对象，路径不可验证时不得宣告文件防护成功。[SecCore 翻译器](../../v2/crates/asc-policy-translator-agentsight/src/translate.rs) · [AgentSight 协议](../../../agentsight/crates/enforcement-protocol/src/lib.rs) · [现有内核 domain 查找](../../../agentsight/crates/ebpf-ifc-engine/process.bpf.c)

### 2.1 发现 agent 容器需要哪些权限

| 环境和发现方式 | osharness 启动所需 | 常驻发现进程 | 实测边界 |
| --- | --- | --- | --- |
| ECS，平台显式提供只读 cgroupfs | 读取目标 Pod 的容器目录，无需额外 Linux capability | 零 capability，读取目录句柄 | 已验证 cgroup v2。在上海 ACS，所测试的 QoS 目录 hostPath 被准入拒绝。 |
| 上海 ACS `agentcore`，Kangaroo 5.10.134-013.15.2 | `privileged: false`，`drop: [ALL]`，只加 `BPF`、`PERFMON` | 挂接并映射 ring buffer 后，发现进程将 effective 和 permitted capabilities 都降至零 | 实测锁定内存额度 64 KiB。冷加载同类 raw tracepoint 时，两项单独使用和全不加均返回 `EPERM`。Pod 声明 RuntimeDefault，实际进程显示 `Seccomp: 0`。 |
| 上海 ACS `agentcore`，Lifsea 5.10.134-18.0.13 | 同上，另加 `SYS_RESOURCE` 以提高加载进程的 `RLIMIT_MEMLOCK`。调好额度即可先放弃这一项，再用另两项加载 | 同上，零 capability 读取 | 实测 `Seccomp: 2`。同一诊断程序在 64 KiB、1 MiB、8 MiB 时失败，设置为 unlimited 成功。尚未测得最低可用额度。若运行时已提供合适的额度，加载器可省去提高额度这一步。 |
| 上海 ACS 特权保底 | 仅 osharness 配置 `privileged: true`，使用同一 v1 memory 身份来源 | 可以沿用上述发现路径 | 两种内核均用特权探针认对三个容器。即便特权开启，默认 cgroupfs 也只挂到自身容器。杭州测试集群分别拒绝了特权 Pod 和添加 `BPF`、`PERFMON` 的 Pod。 |

**上海已验证的主动发现。** 诊断程序以仅限具名 Pod 的 `pods/get` 读取状态，核对 Downward API 注入的 Pod UID，取得 agent 和 osharness 各自的完整 `containerID`。osharness 主动触发只读 BPF 探针。探针通过 BTF 找到 v1 memory 控制器，核对调用者的完整容器 ID 和父目录的 Pod UID，在该 Pod 的直接子组内采样容器目录名及 64 位 kernfs ID，再与目标的完整 ID 匹配。业务容器可以一直休眠，全程无需共享 PID、hostPID、hostPath、业务自报或授予服务 `pods/exec`。加载与读取均可放在既有 osharness 中。SecCore 产品的 watch、原生 sidecar 和持续对账结果见 §6.4。[Linux 5.10 cgroup 数据结构](https://github.com/torvalds/linux/blob/v5.10/include/linux/cgroup-defs.h)

**实施边界。** 两个 ACS 样本中，默认 helper 对三个容器均返回 1，v1 memory 层级的 ID 能区分它们。该路径无需挂载 QoS 目录，依赖运行时将两个容器置于可核验的 Pod 直接子组。早期诊断探针单轮最多查看 12 个条目。本次产品实现最多遍历 64 个直接子组，并分别返回目标暂不可见、超出容量和布局不支持。只有完整且唯一匹配时才提交身份。保留具体诊断及待发现意图，避免误撤安装或绑定其他容器。发现探针使用 raw tracepoint，文件防护所需的 BPF-LSM 状态及 hook 挂接另行验收。

## 3. 可拆分交付的工作项

### 3.1 组件改动和复用清单

SecCore 负责发现、持久化、下发和 Binding 状态。下表两项 AgentSight 工作描述联合交付需满足的接口和内核能力。SecCore 可先依 §6.1 通过独立验收。

| 组件 / 负责人 | 本次要改 | 直接复用的逻辑 |
| --- | --- | --- |
| osharness 镜像入口、K8s 编排 | 注入受信目标，按 §5 配置具名 Pod 的 `get`、`watch` 权限和防护侧专用凭据，按平台选择 cgroup 发现方式。镜像提供默认文件策略和发现程序，入口通过普通 Policy API 发布策略。 | 沿用三个服务的进程监督和既有 Policy 管理入口。动态更新继续走授权的 Policy API，容器发现由 daemon 承担。 |
| SecCore 类型和 PAP（`asc-policy-types`、`asc-pap`） | 增加有类型的选择器和具体实例；扩展自动 Scope 分组键、观测输入、目标授权与文件后端校验。 | 沿用 Policy ID/revision、Cedar 文件语句选择、自动 Scope 派生和 generation 校验。Scope、Binding 的公开查询接口继续使用。[自动 Scope](../../v2/crates/asc-pap/src/automatic.rs) |
| SecCore 发现（`asc-daemon`、`asc-daemon-core`） | 实现具名 GET、watch、断线恢复及无事件时的 cgroup 重试，按容器角色读取状态并区分已匹配、暂不可见、观测失败和确认终止。 | 沿用 Scope worker 的启动、停止、恢复和向 PAP 提交观测的入口。PID 分支继续使用既有 procfs 匹配。[worker](../../v2/apps/asc-daemon/src/scope_discovery.rs) · [进程发现](../../v2/crates/asc-daemon-core/src/scope_discovery.rs) |
| SecCore 持久化（`asc-policy-repository`、`asc-policy-repository-sqlite` 及 PAP 仓储边界） | 扩展实例输入、索引和读回校验，迁移 PID 专用唯一键；持久保存新旧实例的接管与撤销责任。 | 沿用 SQLite 事务、重复观测去重、Binding 状态和有版本的迁移。现有 PID 唯一键不能直接用于 cgroup。[表](../../v2/crates/asc-policy-repository-sqlite/src/table.rs) · [同步事务](../../v2/crates/asc-policy-repository-sqlite/src/pap.rs) |
| SecCore 翻译与客户端（`asc-policy-translator-agentsight`、`asc-agentsight-client`） | 扩展带版本的 plan、prepared apply 和重放解码；从已核验实例中取出 `cgroup_id` 填入执行目标，沿用同一文件策略翻译器，比对回执并处理实例替换。 | 复用结构化文件策略 v1、目标 UUID 派生、传输抽象、回执校验和错误分类。旧 PID 请求仍按原格式读写。[计划格式](../../v2/crates/asc-policy-translator-agentsight/src/plan.rs) · [客户端](../../v2/crates/asc-agentsight-client/src/client.rs) · [文件策略类型](../../v2/crates/asc-agentsight-protocol/src/lib.rs) |
| SecCore 对账（`asc-pcp`、`asc-policy-runtime`） | 按实例、期望策略版本和安装记录处理重试与撤销。A 确认终止后可清理 A，B 独立下发。身份未知不能视为退出。同一实例更新失败后的旧版撤销条件见 §4.2。 | 复用持久意图、工作队列、重试、状态版本和晚到结果检查。当前队列按 Binding 串行，须验证跨 Binding 的晚到结果。[PCP](../../v2/crates/asc-pcp/src/reconciler.rs) · [工作队列](../../v2/crates/asc-policy-runtime/src/reconciliation/mod.rs) |
| AgentSight server、coordinator、`enforcement-protocol` | Binding 请求及回执支持 PID 或 cgroup 两种互斥目标，按目标分派预检。查询、替换和撤销应能识别具体安装。 | 复用既有管理通道的鉴权、结构化文件规则、证据订阅和 `ReplacePolicy` 的预期旧状态比较。server 与 enforcer 同步扩展；管理面私有 UDS 的上线要求仍适用。[HTTP 入口](../../../agentsight/src/server/enforcement.rs) · [coordinator](../../../agentsight/src/enforcement/coordinator.rs) · [替换协议](../../../agentsight/crates/enforcement-protocol/src/replacement.rs) |
| AgentSight enforcer、`ebpf-ifc-engine` | 核验本机 cgroup 目标，增加 cgroup 子树到防护 domain 的映射；在目标业务挂载视图执行路径预检；支持退出保活与恢复，旧回执只能清理原安装。 | 复用精确文件/目录树规则、读写删分类、排除项和违规记录。当前 `te_policy_domain(pid)` 只查 PID 映射，且 enforcer 会拒绝第二个活动 Binding，二者均需显式处理。[内核匹配](../../../agentsight/crates/ebpf-ifc-engine/process.bpf.c) · [enforcer](../../../agentsight/crates/agentsight-enforcer/src/actplane.rs) |

Gateway、Sandbox 和凭据授权继续使用原有主体。若共享 Rust 枚举新增分支导致这些调用点需要适配，应明确返回“不支持此目标”，并回归原行为。

### 3.2 实施顺序

| 阶段 | 落点和交付 | 进入下一阶段的依据 |
| --- | --- | --- |
| 1. 身份与持久化 | 在 `asc-policy-types` 定义逻辑选择器和有类型的具体实例。保留旧进程 Binding 的 wire/数据库读取兼容。SQLite 目前把 PID 身份写入必填列、唯一键及读回校验；用版本化迁移区分身份类型，分别保证实例唯一，保留老 Binding ID、revision、待处理状态和撤销责任。 | 老库含 Ready、PendingApply、PendingDelete 记录能升级恢复。相同 Pod 名下的不同 UID、不同实例和两个身份类型不会碰撞。裸 `cgroup_id`、未知类型及 Host 路由测试通过。[表契约](../../v2/crates/asc-policy-repository-sqlite/src/table.rs) · [记录读写](../../v2/crates/asc-policy-repository-sqlite/src/records.rs) · [迁移入口](../../v2/crates/asc-policy-repository-sqlite/src/migration.rs) |
| 2. Kubernetes 发现与 PAP | 在 `ScopeDiscoveryRegistry` 按显式类型选择 §2 的 GET、watch 与 cgroup 解析流程，保留现有进程 worker。扩展 PAP 自动分组键、`ScopeDiscoverySeed`、`ScopeBindingSink` 和数据库事务的实例输入。用来源类型、逻辑目标和 Scope generation 隔离同名或已过期的观测。 | 用发现夹具验证通知去重、换代和错误恢复，再在目标 Pod 形态下验证存量发现、watch 和内核 ID 对照。多个 Policy 可复用观测，连续变更 revision 不会为相同目标和版本重复建 Binding。[PAP 发现契约](../../v2/crates/asc-pap/src/lib.rs) · [自动策略分组](../../v2/crates/asc-pap/src/automatic.rs) |
| 3. SecCore 契约验收 | 让同一文件策略分别绑定 PID 和 cgroup。用 §6.1 的 AgentSight 替身模拟正确、失败及晚到回执，包含业务换代时策略同时修改或撤销。 | SecCore 独立满足三条通过条件。旧 PID 请求兼容，旧服务明确拒绝新目标。真实文件读写删留到联合验收。[客户端](../../v2/crates/asc-agentsight-client/src/client.rs) · [替换契约](../../../agentsight/crates/enforcement-protocol/src/replacement.rs) |
| 4. 联合交付与上线 | 在 sidecar 入口集成目标与默认策略引导，核对具名 Pod 的 `get`、`watch` RBAC 及选定发现路径的权限。部署支持新契约的 AgentSight 后再启用新目标；回退前停止新增目标，核对并撤销已有安装。 | 通过 §6.3 真实文件拦截与隔离验收，按 §6.1 同一口径记录首次启动与重建窗口。 |

## 4. 现有 Binding 接口的 cgroup 执行目标

以下是 §6.4 的 HTTP 替身方案，保留供历史对照。PID 进程树仍走 HTTP，容器使用本文开头链接的 enforcer 私有接口。两条路径保留同一份[结构化文件策略](../../v2/fixtures/clients/agentsight/file-protection-v1.json)。

### 4.1 同一个 Binding 请求，两种执行目标

下面两个 JSON 片段各自只展示请求中的目标字段。原有进程树请求继续发送：

```json
{"root_pid": 4242, "process_start_time": 987654}
```

SecCore 确认业务容器实例后，向同一节点的 AgentSight 发送：

```json
{"cgroup_id": "69140"}
```

两种请求复用现有的 `binding_id`、`agent_id`、可选 `session_id`、`policy_id`、`policy_revision`、`policy_mode` 和策略载荷。对同一份结构化文件策略，`file_protection_policy` 应逐字段相等。Binding ID 仍按具体绑定和版本派生。目标只能选择一种；缺少目标、PID 对不完整、混传或无效 ID 须拒绝。新字段建议以十进制字符串无损传输非零 u64。[现有 PID 请求](../../v2/fixtures/clients/agentsight/file-deletion/apply.request.json)

- **SecCore 负责容器身份。** `kubernetes_container_cgroup` 只出现在 SecCore 的发现和持久化模型里。Pod UID、容器名、container ID、节点启动身份和层级用于核验本次绑定。节点重启、业务容器重建或请求待重放时，SecCore 重新核验实例后再发送。AgentSight 的请求无需携带 Kubernetes 元数据。
- **AgentSight 负责内核执行。** 在 v2 上，`cgroup_id` 指当前执行内核统一层级中的目标。在本次上海 ACS Lifsea 环境，SecCore 从 v1 memory 层级取 ID，enforcer 的文件 hook 也须按该层级匹配当前任务。层级是本机解释 ID 的依据。执行端不能处理该目标时，通过现有安装响应返回错误。两种实现均应约束其已有和新建子组中的任务，以及直接属于该组的任务。由 server 和 enforcer 按目标类型校验，cgroup 分支无需根 PID，PID 分支保留启动时间校验。受保护路径仍须按可信业务挂载视图解析；单凭 cgroup ID 无法确定挂载视图，视图无法核验时应报告原因。

### 4.2 回执与实例换代

Policy 创建成功表示 SecCore 已保存策略，可按 Policy ID 和 revision 查询。调用方判断某个容器实例的文件保护是否已生效时，查询该实例、该 Policy 及期望 revision 对应的 Binding，以其 `status.phase == READY` 为准。[Policy 创建](../../v2/crates/asc-pap/src/service.rs) · [Binding 状态](../../v2/crates/asc-policy-types/src/binding.rs)

AgentSight 回执中的 `request`、`state`、`domain_id` 供 SecCore 更新 Binding 状态。只有回显的 Binding ID、执行目标、策略及 revision 均匹配，且执行侧确认 `enforced` 和有效 domain，SecCore 才能将对应 Binding 置为 `READY`。相同请求重试应幂等；同一 Binding ID 携带不同目标或策略应报冲突。旧服务拒绝 cgroup 请求时，SecCore 显示不兼容，保留部署意图，禁止回退为 PID 或全局防护。[现有回执比较](../../v2/crates/asc-agentsight-client/src/client.rs)

业务容器由 A 重建为 B 时，沿用逻辑 Scope。确认 B 的身份后，在同一轮同步中按当前策略为 B 创建并调度独立 Binding。A 的清理无需等待 B 就绪，B 的派发也无需等待 A 清理成功。后端报告登记或 Binding 冲突时，仅该 Binding 失败，后续重新确认实例后可重试。A 的撤销责任保留到清理成功，A 曾经的 `READY` 不能用于报告 B 已受保护。晚到的 Apply 回执或撤销只作用于原安装。防护侧重启或请求结果未知时，按 Binding ID 核对实际安装，并重新确认当前实例与策略意图后再决定是否下发。

同一实例的新代际确认后，SecCore 按持久化的 `deployments` 逐项清理旧版本。撤销 Binding 时清理全部剩余记录，包括失败或预写 `UNKNOWN` 后可能未发出 Apply 的版本。通过原 v5 UDS 按版本对应的 Binding UUID 调用 `get_binding`。查到记录时，先核对目标和策略，再按原登记 ID、Binding UUID 和代际调用 `detach_cgroup_file_policy`。精确查询或解绑返回 `not_found`，或收到匹配的 `detached` 回执，即确认该项 `Absent`。超时、身份或代际不符等未确认项保留重试，其他项照常清理。

登记释放独立处理。撤销旧 Binding 时，确认旧实例已退出且登记无已提交策略后，才尝试释放查到的登记 ID。`release_cgroup_target` 返回 `not_found` 表示该登记已不存在。旧实例核验或释放失败不改变已确认的策略解绑结果。SecCore 不缓存登记回执，每次下发都完整登记并使用当次核验的结果。没有可查 Binding 时，登记冲突本身不能授权释放。没有后继代际且登记仍有效时，v5 无法排除先前超时的 Apply 在确认不存在后才到达。

同一容器实例更新文件策略时，[cgroup 客户端](../../v2/crates/asc-agentsight-client/src/client/cgroup.rs)在本次更新中先确认新版再清理旧版。若 Binding 进入可恢复的 `APPLY_FAILED`，且部署记录非空、全部早于期望版本，[后台恢复](../../v2/crates/asc-policy-runtime/src/reconciliation/mod.rs)可单独撤销旧 Binding，新版就绪前可能出现防护空窗。

## 5. 运行与扩展边界

- **运行时和层级。** ECS 的只读目录路径受 cgroup 驱动和 QoS 布局影响。上海 ACS 的 v1 memory 主动快照从 osharness 自身向上核对 Pod，再匹配直接子组，无需指定 QoS 类别。已在 BestEffort、Burstable 和 Guaranteed 的三容器 Pod 中核对发现结果。64 项上限的探针在 Lifsea 5.10.134-18.0.13 的 Guaranteed Pod 中实际加载，目标、业务 sidecar、osharness 的 ID（5690、5766、5614）分别与各容器自查一致。目标排第 64 位和超过上限的用例在离线夹具中验证。PodSpec 没有强制两个容器处于这一层级的标准字段，运行时布局与完整容器 ID 的对应关系必须核验。v1 执行侧须使用相同的控制器层级，上游 Linux 5.10 的默认 helper 读取默认层级。以后若增加 Host cgroup 发现，使用独立的目标类型与来源校验。[PodSpec](https://kubernetes.io/docs/reference/kubernetes-api/core/pod-v1/#PodSpec) · [内核 helper 实现](https://github.com/torvalds/linux/blob/v5.10/kernel/bpf/helpers.c#L320-L341)
- **具名 Pod 授权。** 首版在本 namespace 给 osharness 使用的 ServiceAccount 授予 Pod 的 `get` 和 `watch`，用 `resourceNames` 限定实际 Pod 名，watch 请求带相同的名称过滤条件。凭据只投射给防护侧，轮换后重新读取。固定 Pod 名可预置 Role；若由 Deployment 生成名称，交付方须在实际 Pod 名确定后配置对应授权，并以运行时身份验权。共用 ServiceAccount 时，须核对授权合并后的实际范围。单凭 Downward API 注入名称不会生成 RBAC 授权。[Kubernetes 具名资源授权](https://kubernetes.io/docs/reference/access-authn-authz/rbac/#referring-to-resources)
- **实现边界。** Pod 查询返回经过校验的容器实例；cgroup 解析接收该实例并返回带层级的内核身份；PAP 只消费有类型的观测与代际。首版可用 Rust 枚举和普通函数实现。切换通知方式只替换查询触发源，适配新的目录布局只扩展 cgroup 解析；引入新授权主体时才增加身份类型并逐后端审核。
- **身份与执行权限。** 具名 Pod 查询及 ECS 的只读目录解析可用零 Linux capabilities。上海 ACS 的 BPF 路线须分别配置加载权限与常驻读取权限，见 §2.1。业务 Pod spec 与挂载准入须保护身份来源，防止业务访问管理 socket、篡改防护卷、修改内核规则，或移动进程到未受保护的 cgroup。执行 BPF-LSM 的权限、文件挂载视图以及保护连续性分别验收。新类型先限定于 ActPlane 文件后端，其他后端须独立声明支持并验收。

## 6. 验收标准与证据

### 6.1 SecCore 独立验收

用真实 Pod 和防护侧 ServiceAccount 验证监听、权限及内核身份发现。故障和乱序用例可用发现夹具。AgentSight 接口沿用可注入的 `AgentSightTransport` 和 `Wire`，用能记录当前安装的测试替身返回成功、失败或晚到回执。验收同时查询 Policy 和 Binding 的公开状态，核对实际发给替身的请求。替身只通过测试依赖注入，报告标明“SecCore 契约通过”。[测试传输](../../v2/crates/asc-agentsight-client/tests/common/mod.rs) · [现有策略夹具](../../v2/fixtures/clients/agentsight/file-protection-v1.json)

| 必测场景 | 通过判据 |
| --- | --- |
| 先创建 Policy，后启动 agent | agent 尚未运行时，Policy 已可按 ID 和 revision 查询。目标启动后，允许 Binding 尚未生成、处于 `PENDING_APPLY` 或 `APPLYING`。模拟执行失败，应同时查到已创建的 Policy 与 `APPLY_FAILED` 的 Binding。只有当前实例、期望策略版本的 Binding 达到 `READY` 才报告保护生效。 |
| 显式 K8s 目标、缺少配置、Host/PID、裸 cgroup ID | 只有有效的 K8s 类型查询 Pod；缺必填字段在建立发现任务前失败；其余类型对 K8s API 发出 0 次请求。 |
| 原生 sidecar 与具名授权 | 将 osharness 配为 `initContainers` 中 `restartPolicy: Always` 的容器，再启动普通 agent，另一个业务 sidecar 保持未 Ready。实际 ServiceAccount 能 GET、watch 本 Pod，不能读取或监听对照 Pod。agent 进入 Running 且取得完整 ID 后即可绑定。ACS 用例保持独立 PID，未挂载 QoS 目录。 |
| watch 与内核快照的到达顺序 | 初始 GET 能发现早已运行的 agent。模拟断线期间换代、资源版本过期和重复通知，恢复后只绑定当前实例。先给出 Pod Running 状态，再使 cgroup 可见，期间不发新 Pod 事件，最终仍能完成绑定。 |
| 同一文件策略分别绑定 PID、cgroup | 两份请求的 `file_protection_policy` 完全相等。旧 PID 请求保持兼容。容器登记提交 boot ID、层级和十进制 cgroup ID，核对登记返回的完整实例后用 `registration_id` 和预期代际下发策略。实例不符、缺能力或响应未确认时不能报 `READY`。 |
| 换代、冷启动和 ID 复用 | 仅 agent 重建时，B 使用新 Binding；仅 osharness 重启时，重新识别现有 B，同一安装经对账后不重复下发。分别模拟同名 Pod 换 UID、内核换 boot ID、新实例或不同层级返回相同数字 ID，旧 Binding 均不得直接重放或计为当前 `READY`。 |
| 不完整快照、错误与终止 | 将目标置于诊断探针前 12 项之外。支持该容量时须找到目标；超出声明容量或布局不支持时须报告具体原因。API 返回 403、超时或快照不完整均不得误撤原安装。发给整个 Pod、业务 sidecar、其他 Pod 的请求数均为零。确认旧实例终止后只清理旧安装。 |
| 旧版缺能力、回执错实例或错 revision、Degraded、应答丢失 | 旧服务拒绝新目标后无 PID 或全局重试。未经确认的实例或策略版本不能置为 `READY`。模拟“执行侧已安装但回执丢失”，重试通过查询确认，替身记录的安装次数仍为 1。 |
| A 换成 B，同时更新或撤销策略 | 让 B 的 revision 2 成功，再送达 A 的 revision 1 成功回执和旧撤销。最终仅 B 的 revision 2 可作为当前保护，旧操作不能清除 B。另一轮在换代中撤销 Policy 后重启 osharness，不得恢复已撤销策略。另测同一存活实例更新失败，核对旧版撤销和新版生效的时序，期望版本不得误报 `READY`。 |
| 数据升级和进程分支回归 | 旧库内 Ready、PendingApply、PendingDelete 的 PID 记录均能读回并恢复；新类型序列化往返保留完整实例键。旧版 PID 请求、Gateway 凭据和原生 Host 不出现语义变化。 |

**防护窗口的计量。** 对已创建 Policy 的场景，以目标容器实例实际开始运行作为起点，以该实例和期望策略版本的 Binding 首次进入 `READY` 作为终点，包含 kubelet 上报和 SecCore 发现的延迟。首次启动和 agent 重建分开统计。各自报告启动实例总数、达到 `READY` 的样本数及其延迟 P95 和最大值、首次 `READY` 前已退出数、观察结束时仍待绑定或失败数。用独立于 watch 的测试记录核对实例总数，以覆盖未被状态流捕获的短命实例。持续失败须可见；依赖恢复、目标保持稳定时仍须最终收敛。目前没有约定固定秒数阈值。

### 6.2 已有身份发现证据

| 环境 | 已验证的行为与边界 |
| --- | --- |
| 已有远程 ECS 证据 | Alinux4 6.6、Kubernetes 1.35.11、containerd 1.7.34、systemd、cgroup v2、BestEffort。独立 PID 的三容器 Pod 中，防护侧 `CapEff=0`，使用具名 GET 和额外只读 QoS cgroupfs 挂载。目标 ID 首次为 69140，业务容器重建后为 69949，防护侧重启后再次得到 69949。三容器三轮共 9 个 `lsm/file_open` 观测吻合。该实验使用诊断程序，覆盖身份发现；产品策略链路、子组和生产挂载权限尚待验收。 |
| 上海 ACS 主动快照，2026-12-05 | Kangaroo 和 Lifsea 各用非特权三容器 Pod 验证休眠时发现与重建。agent ID 三轮分别为 3687 → 3918 → 3918 和 5690 → 5994 → 5994（初始、仅 agent 重建、仅 osharness 重启）。业务 sidecar 始终为 3764 / 5766。18 个生命周期样本均与各容器独立读取的 memory cgroup inode 吻合。另一组 Kangaroo 对照中，不同 Pod UID 和 boot ID 都出现过 3687。测试容器以 UID 0 运行，具名 GET 与挂接后的发现进程都已降至零 capability。三个容器均在 `spec.containers` 下，只授予具名 GET；原生 sidecar 和 watch 的产品验证见 §6.4。 |

### 6.3 真实 AgentSight 与内核的联合验收

| 场景 | 通过判据 |
| --- | --- |
| Kubernetes 主路径 | 仅显式 Kubernetes cgroup 类型启动查询。目标容器内既有、新建、独立启动及可创建的子 cgroup 进程都受控；未选中的业务 sidecar、osharness 和另一 Pod 访问同一测试对象符合各自策略。覆盖授权动态更新、明确撤销及已有策略保留。 |
| 生命周期和安全 | 分别测试仅业务实例重建、仅防护侧重启、同名 Pod 重建、内核重启和旧回执晚到。使用仅业务侧挂载的 PVC 和私有目录验证文件、目录树的读写删。验证业务 root 不能终止或操纵防护进程、调用 SecCore 或 AgentSight 管理接口、改写节点 BPF 或防护状态卷，受信方仍可动态修改策略。另行记录防护侧停机时既有规则是否持续有效，以及 Pod 删除后的旧安装清理结果。 |
| Host 与 ACS | 原生 Host 的 PID/进程、Gateway 凭据选择、已有 SQLite 恢复均通过回归，Host 路径不读 Pod API。ACS/Lifsea 5.10 先实测可信映射、默认层级区分度、子组匹配、BPF-LSM 激活与文件 hooks；逐项通过后才声明支持相应组合。 |

真机报告记录内核、cgroup 层级、容器运行时、capabilities、实际挂载、每轮 containerID/cgroupID、策略 revision、Binding 状态和执行回执。按 §6.1 单列首次启动与重建窗口内的样本。在当前 Binding 达到 `READY` 后，用精确文件和目录内文件分别验证读、追加写、删，同时采集排除路径、未选容器和策略撤销后的允许对照。期望拒绝的操作一旦成功，即判相应生效用例失败。防护侧停机期间已安装规则的连续性单列测试。只有替身或身份对照的结果仍标记为“真实文件防护待验”。

### 6.4 上海 ACS Lifsea 5.10 实测结果（2026-12-06）

两次在 `agentcore/default` 独立创建三容器 Pod，分别取得不同的 Pod UID 和 boot ID。两次核对的版本均为 `5.10.134-18.0.13.lifsea8.x86_64`。使用本工作树构建的 SecCore daemon 和 v1 memory cgroup 发现程序，对端用实现 AgentSight HTTP 契约的测试服务记录实际收到的请求和当前安装。以下 `READY` 表示该测试服务确认了当前实例和 revision。

| 场景 | 两次运行的结果 |
| --- | --- |
| 发现条件 | `shareProcessNamespace: false`，osharness 为原生 sidecar，以 UID 0、`privileged: false`、`drop: [ALL]` 加 `BPF`、`PERFMON`、`SYS_RESOURCE` 运行，未挂宿主 cgroupfs。核对三个容器各自在 `/sys/fs/cgroup/memory` 读出的 inode。具名 GET/watch 本 Pod 均返回 200，查询对照 Pod 均返回 403。 |
| 首次启动、两次重建 | 先查到 revision 1 的 Policy，此时 Binding 数为 0。每轮业务容器三代依次得到 cgroup 5842、5994、6070，各对应新的实例 Binding。另一业务 sidecar 的 ID 始终为 5918，防护容器起初为 5690。两次运行中，同一组数字出现在不同的内核启动实例，验证了持久身份还需包括 Pod UID、boot ID 与完整 container ID。 |
| 动态更新、失败与恢复 | 对端拒绝 revision 2 时，期望版本的 Binding 显示 `APPLY_FAILED`，对端保留 revision 1。恢复对端应答后，同一实例的 revision 2 进入 `READY`，旧安装被清理。每轮累计四次成功安装，对端记录的目标全部属于指定的业务容器。 |
| 仅重启 osharness、撤销 | osharness 的 cgroup 由 5690 变为 6146，SecCore 认回已运行的目标 6070 和原 Binding，核对安装后没有重复下发。显式撤销后，Binding 和对端安装均清空，再次重启 osharness 后仍为空。 |

从 kubelet 报告的 `state.running.startedAt` 到测试端首次查到该实例的 `READY`，首次启动 2/2 成功，观测值为 1.351、2.190 秒。业务重建 4/4 成功，观测值为 0.956、1.114、2.342、1.096 秒。按最近秩计算，首次启动和重建的 P95 与各自最大值相同，分别为 2.190 秒和 2.342 秒。六个受控实例均可由测试端独立核对，观察结束时均已就绪，首次就绪前退出数为零。起点只有秒级精度，终点包含轮询延时，样本用于记录本次测试的绑定窗口。

**内核文件拦截尚未通过验收。** 两个 Pod 各执行 30 次成功打开文件的操作。各自的 raw tracepoint 都统计到 30 次 `openat`，同一程序对象中的 `lsm/file_open` 均加载、挂接成功，但全局和测试进程的 LSM 回调计数均为 0。两次在容器内均读到空的 `lsm=` 启动参数，均无法读取 active LSM 列表。这些样本只确认了 raw tracepoint 发现链路可用。另一个同版本 Lifsea 实例的 `/proc/config.gz` 显示 `CONFIG_BPF_LSM=y`、`CONFIG_DEBUG_INFO_BTF=y`、`CONFIG_SECURITY_PATH=y`，其默认 `CONFIG_LSM="integrity,selinux,smack,tomoyo,apparmor"` 未包含 `bpf`，实读启动参数也是空的 `lsm=`。容器内的 `/sys/kernel/security` 位于 sysfs，无法从中读出 active LSM 列表。编译选项和加载成功均不能证明文件 hook 已执行。实际文件读、写、删，子 cgroup 的执行覆盖和防护侧退出时既有内核规则的连续性，仍需在 `file_open` 确实触发的 Lifsea 实例上使用真实 cgroup 执行端验收。

**复用现有下发接口的验证。** 在一个新的 Lifsea 5.10 Pod 中，AgentSight 测试替身使用原有健康响应格式。真实 SecCore 向 `POST /api/enforcement/bindings` 发送两次请求，执行目标均为 `cgroup_id="5842"`，与业务容器内核读数一致。第一次成功后 revision 1 的 Binding 为 `READY`。第二次下发 revision 2 时，对端返回 HTTP 422，Binding 显示 `APPLY_FAILED` 和 `AGENTSIGHT_HTTP_422`，对端保留 revision 1。两次均使用原有文件策略格式，请求中仅用 cgroup ID 指定执行目标。本轮验证覆盖 SecCore 下发与回执处理。

本地运行组件的 `make test-rust-v2`，2,563 项通过，36 项按套件标记忽略。另行针对最终修改运行的专项回归覆盖异常 v3 索引升级回滚，以及同一策略以 PID 和 cgroup 为目标时实际发出的文件策略内容逐字段一致。Rust 格式检查、工作区 Clippy、文档构建和原生发现程序构建均通过。

### 6.5 ANCK 5.10 真实 enforcer 联调（2026-12-16）

在远端 Anolis OS 8.10 上运行上游 Kubernetes 1.35.12、containerd 1.7.36 和 `5.10.134-19.3.2.an8.x86_64` 内核。节点保留原 `CONFIG_LSM` 顺序并追加 `bpf`，重启后 active LSM 为 `capability,selinux,bpf`。使用 cgroup v1 memory、cgroupfs 和单节点测试网络。此次结果仅覆盖该组合，ACS Lifsea 的内核执行仍需独立验证。

测试 Pod 内有 agent、另一业务容器和 osharness，三者均为 UID 0，独立 PID 命名空间，未启用特权模式。业务容器去掉全部 capabilities，osharness 仅添加 `BPF`、`PERFMON`、`SYS_RESOURCE` 并将 memlock 上限调为不限。常规容器组未启用 seccomp，原生 sidecar 组显式启用 `RuntimeDefault`。两组均观察到 11 个 LSM 挂载，实测结果如下。

| 场景 | 远端结果 |
| --- | --- |
| 精确文件和同挂载点目录树 | 删除、改名、删除空目录及删除新建的嵌套文件返回 `EPERM`。临时创建的业务子 cgroup 同样受限。排除子树、无关文件和同 Pod 的另一业务容器可正常操作。 |
| 版本更新与撤销 | Cedar 删除规则切换后旧版变为 `superseded`。原生 JSON 的文件和目录多目标策略生效。显式撤销后删除成功。 |
| 读、普通写、混合策略和缺失路径 | 文件和目录的读写能力均未开放，实际可读、可追加。SecCore 拒绝整份不支持的版本。路径无法解析时 enforcer 拒绝新版本。两类失败均显示 `APPLY_FAILED`，上一版防删除仍有效。 |

SecCore 通过具名 Pod GET/watch 和独立 BPF 快照发现容器。测试入口另为 Sight 的启动配置提供可信容器目录及业务文件视图，分别只读挂入本 Pod 的 memory cgroup 目录和含测试工作区的 `emptyDir`，同时只读挂入 securityfs。该配置没有验证独立业务 PVC 的自动解析。

**常规容器组的恢复边界。** 业务容器重建后，SecCore 识别到 cgroup 从 30694 变为 30998。Sight 的启动配置仍指向原实例，登记失败并返回 `target_identity_unavailable`，新实例可以删除文件。重启 osharness 重新生成可信配置后，SecCore 用同一条新实例 Binding 恢复防护。分别重启 enforcer worker 和 SecCore daemon 时，两轮各 400 次改名均被拒绝。整个 osharness 退出时观测到改名成功，恢复后又被拒绝。此版本不保证整个防护容器退出期间持续拦截。

### 6.6 ANCK 5.10 容器读写删与进程树用例对照（2026-12-17）

**结论**　用 cgroup 作为执行域，复跑原进程树的 46 项文件操作，全部符合预期。精确文件和同挂载目录树的 14 种非空读写删组合也通过。这里的读写指普通文件系统调用。已有内存映射、异步 I/O、已经获准的在途操作以及整个防护容器退出期间的连续性不在承诺范围内。

**环境与判据**　沿用 §6.5 的远端 ANCK 节点和三容器配置，使用原生 sidecar、`RuntimeDefault`，关闭 `hostPID` 和 `shareProcessNamespace`。agent 与对照容器均将工作卷的 `workspace` 子目录挂到 `/workspace`。osharness 将整卷只读挂到 `/view`，仅它持有 Pod 状态查询权限和控制 socket。测试入口为 enforcer 提供只读的 Pod memory cgroup 目录和业务文件视图。未验证独立业务 PVC 的自动解析、ACS Lifsea 或 cgroup v2 的实际拦截。

测试使用 SecCore 工作树和未修改的 AgentSight `206e96a78`，构建时启用 `cgroup-file-guard`。主测试的 PID 后端是 Mock，cgroup 持有进程实际加载了 12 个 BPF-LSM 程序。每次检查 Pod UID、containerID、boot ID、memory cgroup ID 和 Binding 版本，关联 SecCore `READY` 与 Sight 同一版本的 `enforced`、`policy_committed=true`、`coverage_ready=true` 及覆盖模式，再由业务进程执行文件操作。拒绝须收到 `EPERM`，允许须操作成功。另查 enforcer 拒绝审计中的 Binding、代际、内核 PID 和操作类型。

| 验收场景 | 实际结果 |
| --- | --- |
| 原进程树矩阵 | 46/46，17 次拒绝、29 次允许。覆盖生效前基线、精确文件、目录中的已有和新增文件、排除子树、无关文件、原进程与新子进程、改名和读写互不影响。撤掉目标规则后恢复放行，另测显式删除整条 Policy。 |
| 独立开关和组合 | 文件、目录树各测读、写、删、读写、读删、写删、读写删。每组对目标、另一类路径、无关路径和排除路径各做读、追加、unlink。168/168，24 次拒绝、144 次允许。 |
| Qoder CLI 和执行域 | 两个真实 Qoder CLI 分别在绑定前后启动本地 stdio MCP 进程，由测试程序直接触发文件操作。两者均在业务 cgroup `58586`，各自对文件和目录成员的 6 个读写删操作均被拒绝，3 个对照操作放行。独立进程和两层子 cgroup 内的进程同样受控。另一容器在同一工作卷上读、追加、改名和删除目录成员成功。 |
| 模型实际调用 | 在 revision 37 下，Qoder CLI 内置 Read 和 Bash 工具启动的 Python 子进程均能读取对照文件，均无法读取受保护文件。另查到同一 Binding、generation 33 的两条读拒绝审计。 |
| 绑定前已打开的文件 | 文件、目录成员共 30 次预期拒绝全部命中，覆盖已有 FD 的读写、定位和向量 I/O、线程读写、追加打开、截断及新建映射。撤掉规则后 36 项操作均成功。绑定前的共享映射仍可读写，另一容器读到修改结果。 |
| 版本替换与拒绝 | 新版生效后旧回执为 `superseded`。混入缺失文件、符号链接、目录成员存在树外硬链接或已有超深子目录时，整版 `APPLY_FAILED`，实测旧版仍有效。原生 JSON 的文件、目录多目标防删除也通过。 |
| 协议对照 | 外层 `protocol_version=5`。携带旧 `command.params.version` 实测返回 `invalid_frame`。读写请求省略模式或指定 `full` 均返回 `unsupported_environment`，旧规则保持生效。SecCore 按能力显式发送 `file_syscalls`，仅删除时沿用默认值。 |

**容器重建**　另起测试 Pod，保持 Policy revision 1，按业务容器重建顺序记录以下结果。测试程序模拟可信部署方原子替换 `AGENTSIGHT_CGROUP_CONFIG` 指向的文件。SecCore 仅负责发现、核验和登记，不能凭 cgroup ID 生成文件视图。

| memory cgroup ID | 可信配置与登记顺序 | 结果 |
| --- | --- | --- |
| 59194 → 59346 | 首次登记失败后，在重试期间发布 | `PENDING_APPLY` 期间访问成功，随后同一 Binding 自动进入 `READY`，两个服务均未重启。 |
| 59346 → 59422 | 测试程序暂停 SecCore，先发布再恢复进程 | 新 Binding 生效，旧实例为 `detached`。 |
| 59422 → 59498 | 在全部五次尝试中保持旧配置 | `APPLY_FAILED`，错误为 `AGENTSIGHT_TARGET_IDENTITY_UNAVAILABLE`，新实例无保护。补齐配置后重启 SecCore，新实例恢复，enforcer 保持运行。 |

**故障与撤销**　使用相同业务容器和策略，约每 30 毫秒各执行一次读取、追加和改名。下表数字为成功次数与采样总数。完整退出时的秒数为本轮首次到末次成功的时间跨度，会受重启调度和采样间隔影响。

| 单独停止的对象 | 读取 | 追加 | 改名 | 恢复结果 |
| --- | --- | --- | --- | --- |
| enforcer worker，持有进程仍在 | 0/180 | 0/180 | 0/180 | 拦截持续，原代际不变 |
| SecCore daemon | 0/180 | 0/180 | 0/180 | 拦截持续，原代际不变 |
| 整个 osharness | 112/480 | 112/480 | 133/480 | 读、追加约 3.4 秒可成功，改名约 4.0 秒可成功。恢复后原 Binding 再次 `READY`，两个存量 MCP 进程再次受控。 |

显式删除 revision 39 的 Policy 后，当前 Binding 消失，enforcer 对应回执为 `detached`。普通进程和两个 MCP 进程共 33 项操作全部放行。重新启动 osharness 后同样 33 项全部放行，未重新导入已删除的策略。

**双后端对照**　另用同一提交启用 `actplane,cgroup-file-guard`，为 PID 后端增加私有可写 bpffs 和只读 tracefs。测试程序直连 enforcer，为 osharness 内的独立测试进程下发 PID 策略，业务容器仍由 SecCore 绑定 cgroup。两个目标分别使用自己的测试文件。两条 Binding 同时为 `enforced`，文件和目录成员的读、追加、删除均实际被拒绝，未命中规则的对照操作成功。撤销 PID 规则后该进程恢复访问，业务 cgroup 仍受保护。本项验证两个执行后端共存，未覆盖同一进程同时匹配两种规则的优先级。

PID 对照只连接 `subscribe_required_violations` 时，首轮拦截后健康检查报告 `security event delivery loss: dropped_events=4`。在新 Pod 同时连接 `subscribe_security_events` 和必需的违规订阅后，PID 后端在拦截前后均报告 `ready=true`。cgroup 单独使用其能力和回执。cgroup 审计查询有容量限制，本次从头重查时收到过 `history_lost=true`，不能以保留的记录数作为拒绝总数。

**额外观察到的 AgentSight 边界**

- 仅配置禁读时，文件和目录成员的 `unlink` 成功，`rename` 却返回 `EPERM`。当前 [改名 hook](https://github.com/Daydreamer-Li/ANOLISA/blob/206e96a78029faf64c9bed7f11954b2223005430/src/agentsight/crates/agentsight-enforcer/bpf/cgroup_file_guard.bpf.c#L299-L319) 同时检查读、写、删。需确认这种额外限制是否符合预期。
- 存在目录树规则时，绑定后在无关目录下新增 65 层子目录，其中的读、写、删也被拒绝。相同路径仅保留精确文件规则后可操作。[目录遍历](https://github.com/Daydreamer-Li/ANOLISA/blob/206e96a78029faf64c9bed7f11954b2223005430/src/agentsight/crates/agentsight-enforcer/bpf/cgroup_file_guard.bpf.c#L150-L197) 超过 64 步后会保守拒绝。
- 禁止写入目录树时，创建并写入新文件被拒绝，但会留下零字节文件。新建目录、列目录及读取元数据可成功。
- 未受控容器把精确文件移走再在原路径创建新文件，旧 inode 仍受保护，新文件可读。重新下发后防护转移到新 inode。目录树内新增文件按目录规则生效。

### 6.7 ANCK 5.10 免挂载 cgroupfs 登记与换代（2026-12-21）

**结论**　使用 SecCore 工作树和未修改的 [Sight b3175f5](https://github.com/Daydreamer-Li/ANOLISA/commit/b3175f5bde477bd23c977c2bef7a613d49a6c0fc)，业务容器重建后可自动恢复文件防护。无需额外挂载 cgroupfs、按实例改写 `AGENTSIGHT_CGROUP_CONFIG` 或重启防护服务。业务容器换代到新 Binding 生效之间，以及整个防护容器退出期间，均可能放行。

**环境**　沿用 §6.5 的远端 ANCK 节点、v1 memory 和 containerd 完整 ID 目录。三个容器均以 UID 0 非特权运行，使用 `RuntimeDefault`，关闭 `hostPID` 和 `shareProcessNamespace`。仅原生 sidecar `osharness` 增加 `BPF`、`PERFMON`、`SYS_RESOURCE`。沿用 §6.6 的只读业务文件视图，工作卷为 `emptyDir`。仅向防护容器只读挂入宿主机 `/sys/kernel/security`，未挂入 bpffs 或 tracefs。去掉该挂载后，本环境的 Sight 无法读取 `/sys/kernel/security/lsm`，启动失败。

**判据**　启动 `cgroup-file-guard`，PID 后端使用 Mock。节点上新增 12 个真实的 cgroup 文件防护 BPF-LSM 程序。按 §6.6 核对实例、Binding、代际及 `file_syscalls` 覆盖回执，并在目标和对照容器实际操作文件。本轮未重复 §6.6 的 46 项进程树对照、Qoder CLI、模型和双后端测试。

| 场景 | 最终镜像实测 |
| --- | --- |
| 精确文件和同挂载目录树 | 两类目标各 7 种读写删组合，按 §6.6 的方法检查 168 项，24 项返回 `EPERM`、144 项成功。仅禁读时，额外测试的改名仍被拒绝。 |
| 子组与文件操作 | 绑定后新建两层 memory 子组，最内层对文件和目录成员的 6 次读、追加、删除均被拒绝。同 Pod 对照容器正常访问。已有 FD、向量和线程读写、截断及新建映射等 30 项均被拒绝，移走对应规则后 30 项均放行。已有共享映射仍可写，禁写目录内创建并写入新文件可能留下空文件。 |
| 身份和换代 | 8 组错误或不支持的登记请求均被拒绝。业务根从 `112394` 变为 `112546`，配置文件和防护进程 PID 不变。新登记从代际 1 开始，旧 Binding 为 `detached`，重放旧解绑不影响新规则。从首次观察到新容器 Running 到首次观察到新 Binding READY 约 1.27 秒，仅为一次采样。 |
| 暂停 SecCore 后重建业务容器 | Sight 查询旧 Binding 返回 `degraded` 和 `coverage_ready=false`。新实例可以读取目标文件。恢复 SecCore 后自动识别新根 `112850`，重新登记并恢复拦截。 |
| 策略更新和撤销 | 新版本含缺失文件时整版失败，原版仍拦截。核对 8 条拒绝审计后删除 Policy，Sight 回执为 `detached`，12 项操作均放行。重启整个防护容器后仍全部放行。 |

**历史复测范围**　首次登记成功后若路径缺失，Sight 拒绝 Apply，尚无 Binding 可查。当时补齐文件并重建业务容器后，旧登记导致 `AGENTSIGHT_REGISTRATION_CONFLICT`，新实例可删除文件。随后使用保存登记回执的实验版本复测，业务根从 `111862` 变为 `112014` 后，SecCore 复核并释放旧登记，新 Binding 进入 `READY`，删除返回 `EPERM`。该结果不适用于当前无缓存客户端。未绑定登记的恢复限制见 §4.2。

**防护进程退出**　约每 35 毫秒各执行一次读、追加和改名。分别重启 Sight worker 和 SecCore daemon 时，每种操作每轮 140 次，均未观测到放行。重启整个 `osharness` 时，读、追加、改名分别成功 67/400、67/400、85/400 次，首次至末次成功分别跨度约 2.34、2.34、2.98 秒。恢复后原 Binding 经新登记重新生效。这些跨度受采样和重启调度影响。

**适用范围**　该版 Sight 的免挂载登记仅支持 v1 memory。按[接口约束](https://github.com/Daydreamer-Li/ANOLISA/blob/b3175f5bde477bd23c977c2bef7a613d49a6c0fc/src/agentsight/docs/design/acs-cgroup-seccore-interface_zh.md#L566)，每个持有进程累计最多登记 8 个根，已释放的根仍计数。本轮未压测该上限，也未验证 ACS Lifsea、免挂载 v2 或独立业务 PVC。

### 6.8 ANCK 5.10 通过 Cedar 创建和更新容器策略（2026-12-21）

沿用 §6.7 的节点和未修改的 Sight b3175f5。SecCore 启动后通过常规 Policy 接口创建、更新和删除策略。本轮使用 `SecCore::Cgroup` 自动派生 Scope，全程未手工创建 Scope 或 Binding。

| 场景 | 实测结果 |
| --- | --- |
| 选择目标 | 显式指定正确 Pod UID 可以拦截。错误 UID、同 Pod 其他容器名及单机选择器均未在业务容器上生效。 |
| 文件规则 | 精确文件和同挂载目录树各 7 种读写删组合，168 项符合预期，24 项返回 `EPERM`、144 项放行。已打开 FD 等 30 项由拒绝恢复为放行，两层子组中 6 项均被拒绝。已有共享映射仍可写。新版本缺失路径时原版仍拦截。 |
| 多份 Policy 命中同一容器 | 两个独立 Binding。第一份 `READY`，第二份 `APPLY_FAILED` 并报告 `AGENTSIGHT_CGROUP_BINDING_CONFLICT`。撤销第一份后，第二份自动重试并生效。并存限制见 §1。 |
| 业务容器重建 | 根 ID 从 `126530` 换到 `126910`，从首次观察到 Running 到新 Binding 为 `READY` 约 2.09 秒。暂停 SecCore 后再次重建，新实例暂时可读，恢复后自动识别 `127138` 并恢复拦截。 |
| 防护侧重启 | 分别重启 SecCore 和 Sight worker，读、追加、改名每轮各 140 次均未观测到放行。整个 osharness 重启时分别放行 100/400、100/400、118/400 次，恢复后重新保护存量实例。数字仅为本轮采样。 |

另在 ANCK 上用只读的完整 memory v1 层级验证单机选择器，模拟 enforcer 核对四个内核身份字段并拒绝登记，Binding 未误报 `READY`。单机真实拦截、v2 内核和 ACS Lifsea 均不在本轮端到端验证范围内。
