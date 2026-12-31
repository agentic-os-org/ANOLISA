# ACS 容器文件防护方案 B · 由 SecCore 提供可信 cgroup 快照

2026-12-21 联调稿。SecCore 按 [Sight b3175f5 契约 §4.1](https://github.com/Daydreamer-Li/ANOLISA/blob/b3175f5bde477bd23c977c2bef7a613d49a6c0fc/src/agentsight/docs/design/acs-cgroup-seccore-interface_zh.md#L239-L291) 适配免挂载登记。该版 Sight 仅在 v1 memory、同 Pod 下以完整容器 ID 命名的直接子组支持免挂载核验，已在远端 ANCK 5.10 验证。ACS 和免挂载 v2 未验收。§4 和 §9 中的真实目录登记仍适用于已有的挂载路径。

同一 Pod 内，`osharness` 运行 SecCore 和 AgentSight enforcer。SecCore 通过 Kubernetes API 和 eBPF 探针确认业务容器实例，Sight 通过私有 Unix Socket（UDS）接收登记并执行文件策略。方案 B 无需额外挂载宿主机 cgroupfs，也无需共享 PID 命名空间。**Sight 仍需可信的业务文件视图**，用于将策略路径解析为真实文件对象。

**首版每个 Sight 实例保护一个业务容器根及其全部已有和新建子 cgroup。** 多层嵌套子组自动沿用根策略，SecCore 无需逐个登记。Pod 父组、业务 sidecar 和 `osharness` 不在保护范围内。首版暂不支持为某个子组单独追加规则或设置豁免。迁出目标根的进程和外部服务代执行的操作不在该根的覆盖范围内。

## 一、SecCore 发现与复核

SecCore 免挂载探针支持 `v1_memory` 和 `v2_unified` 两种层级。memory 控制器在单独的 v1 层级时选用它，其他情况下使用任务的统一层级。一个执行实例只使用一个层级。保留 `ContainerIdentity`、Binding 唯一键和 SQLite 结构。登记前 `resolve_current(expected)` 复核实例并返回登记依据。

1. 使用 Pod UID 和容器名选择业务容器。具名 Pod GET 取得业务容器与 `osharness` 的完整运行时 ID。watch 负责触发复核，监听中断后先重新 GET 并获取快照。
2. 探针核对 `osharness` 和 Pod 父组，匹配直接子组中的唯一目标。支持 containerd 的完整 ID 和 systemd 的 `cri-containerd-<id>.scope`。**同一次内核观测读取目标的 64 位 cgroup ID 和实际 root_level**。布局无法核验、超过 64 个直接子组、扫描不完整或匹配不唯一时，不登记新目标。
3. 观测后重读 Pod，核对 Pod UID 和两个容器实例 ID。登记和策略提交前复核当前实例。暂时无法确认时不得把观测失败当作退出。策略更新失败后的撤销与重试见第四节。

探针返回层级、`cgroup_id` 和 `root_level`。SecCore 无需采集或传递完整祖先链。例如，登记的业务根 ID 为 5690，深度为 4。深度为 6 的子组进程访问文件时，Sight 的内核程序检查该进程在第 4 层的祖先 ID 是否为 5690。新建子组无需重新下发策略。

## 二、register_observed_cgroup_target 登记保护对象

### 请求和回执

通过 enforcer 私有 UDS 发送 v5 请求，`command.params.operation.command` 为 `register_observed_cgroup_target`。下例展示 `operation.params`。前四项描述内核对象，Kubernetes 场景还必须在 `additional_attributes.kubernetes` 提供两个实例字段。原 `target_registration` 能力位无法证明对端支持新命令。对端拒绝时报告不可用，不自动回退。指定只读 v2 目录的部署沿用 `register_cgroup_target`。

```json
{
  "kernel_boot_id": "00000000-0000-4000-8000-000000000020",
  "hierarchy": "v1_memory",
  "cgroup_id": "5690",
  "root_level": 4,
  "additional_attributes": {
    "kubernetes": {
      "pod_uid": "00000000-0000-4000-8000-000000000030",
      "container_id": "containerd://0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    }
  }
}
```

| 字段 | 来源和约束 |
| --- | --- |
| `kernel_boot_id` | 目标所在内核的启动 ID，Sight 核对本机启动实例 |
| `hierarchy` | 取 `v1_memory` 或 `v2_unified`，发现与拦截必须使用同一层级 |
| `cgroup_id` | 业务容器根的完整 64 位 ID，以十进制字符串传递，禁止使用 Pod 父组 ID |
| `root_level` | 与 ID 同次观测的内核绝对层级，沿用契约 §4 的 1 至 4095 范围 |
| `additional_attributes.kubernetes.pod_uid` | Kubernetes Pod 实例 UID，Pod 名不能代替 |
| `additional_attributes.kubernetes.container_id` | 完整的 `containerd://…` 实例 ID，容器名和短 ID 均不可替代 |

登记回执及后续 Binding 的 `target` 均使用 `ObservedCgroupTarget`，保持相同的嵌套实例字段。旧目录登记仍使用平铺字段。Sight 签发 `registration_id`，回显实例身份、`root_level`、`include_descendants=true` 和 `file_view_generation`。同一实例、同一文件视图重复登记时复用尚未释放的 ID。容器重建后使用新登记 ID。**登记成功不激活文件策略。**

### Sight 后端

1. 保留原 FD 登记方式。方案 B 接受受信 SecCore 的观测结果，免去在 `AGENTSIGHT_CGROUP_CONFIG` 中逐实例预配置 cgroup 目录的要求。SecCore 无需传递或长期持有 cgroup 目录 FD。Sight 可先于业务容器启动。私有配置保留 `version: 1` 和 `trusted_uid`，用 `observed_kubernetes` 指定受信 `pod_uid`、业务文件视图根 `view` 和正整数 `file_view_generation`，不能同时设置 `targets` 或 `pin_directory`。
2. Sight 负责核验同内核、同层级的实际业务根及其存活状态，确保激活时目标未换代。六个字段和 Kubernetes 状态不足以单独证明存活。Sight 使用独立的 raw tracepoint 探针，从自身 memory 控制器的父组重新查找业务根，校验 ID 和层级，并记录 `self.serial_nr` 和祖先链用于后续存活复核。该版识别 `pod<UUID>/<64 位十六进制容器 ID>`，不支持 systemd slice 命名。无法核验时返回 `target_identity_unavailable`，确认换代时返回 `target_stale`，两种情况都不提交新策略。
3. 保留可信业务文件视图及其代际。由 Sight 管理该视图，无法确认时拒绝下发，不得用防护容器内的同名路径代替。

## 三、ApplyCgroupFilePolicy 下发文件策略

### 请求和回执

每次下发和重放都先完整登记，核验本次响应中的实例和文件视图。Apply 引用本次返回的 `registration_id` 和 `file_view_generation`，无需在 Apply 内重复发送快照。更新时保持同一 `policy_id`，使用新 revision 和由 SecCore Binding ID、Binding revision 派生的新 `binding_id`。`expected_generation` 首次为 0，后续使用已确认的代际。

单根决定覆盖哪些进程。[契约 §3](https://github.com/Daydreamer-Li/ANOLISA/blob/b3175f5bde477bd23c977c2bef7a613d49a6c0fc/src/agentsight/docs/design/acs-cgroup-seccore-interface_zh.md#L191) 还单独限制每个登记只允许一个活动 Binding。一份文件策略可包含多个目标。若业务需要同时配置多份独立策略，按该契约应由 SecCore 合并后完整下发。

```json
{
  "registration_id": "00000000-0000-4000-8000-000000000010",
  "binding_id": "00000000-0000-4000-8000-000000000040",
  "policy_id": "example-file-policy",
  "policy_revision": "1",
  "expected_generation": 0,
  "policy_mode": "enforce",
  "coverage_mode": "file_syscalls",
  "file_view_generation": 1,
  "file_protection_policy": {
    "version": 1,
    "topology_mode": "static_at_apply",
    "targets": [
      {
        "kind": "directory_tree",
        "path": "/workspace/secrets",
        "protections": {
          "read": true,
          "ordinary_write": true,
          "delete": true
        },
        "exclusions": []
      }
    ]
  }
}
```

### Sight 后端与 SecCore 回执复核

1. Sight 核验登记存在且未释放、Binding 幂等性、策略版本及预期代际。保留能力检查、文件视图代际核验和文件对象解析。示例显式选择 `file_syscalls`，不承诺覆盖已有内存映射、全部异步 I/O 或此前已授权的在途操作。
2. 方案 B 下，提交、状态查询和恢复均不依赖 cgroup 目录 FD 校验存活。Sight 负责核验登记和内核规则的一致性。文件策略本体、规则原子切换和 BPF-LSM 文件拦截逻辑保持不变。内核规则缺失、代际不符或执行资源失效时如实报告降级。
3. SecCore 在提交前确认实例仍匹配。收到回执后再次复核，若期间发生换代，旧回执不得使新实例进入 READY。两次复核仍不能消除最后一次观测与内核提交之间的时间窗口。

## 四、就绪与容器换代

只有当前实例、登记、Binding、策略版本、覆盖模式和代际均匹配，且 Sight 返回 `enforced`、`policy_committed=true`、`coverage_ready=true` 时，SecCore 才将相应 Binding 标记为 READY。策略创建、目标登记及文件实际拦截分别验证。

- **策略更新**时，客户端在同一次更新中先确认新代际，再清理旧版。若 Binding 进入可恢复的 `APPLY_FAILED`，且持久化的部署记录非空、全部早于期望版本，后台恢复可单独撤销旧 Binding。新版本就绪前可能出现防护空窗。仅撤销策略时，仍然存活的容器登记可以保留。
- **实例换代**需要重新发现、登记并下发。旧绑定按旧 `registration_id`、`binding_id` 和 `expected_generation` 精确解绑，确认无活动绑定后释放旧登记。禁止按容器名覆盖旧登记。仅凭 Pod 对象消失不足以证明旧任务已经退出。
- **恢复**时重新核对当前实例和实际规则。正常运行不新增周期性 Binding 查询。整个 `osharness` 退出期间的连续防护不在首版保证范围内。

**换代顺序。** 旧 Binding 的撤销和新 Binding 的下发独立调度。若首次登记后、提交前已确认换代且还没有任何代际，SecCore 可在本次调用内释放刚核验的旧登记。后端限制单根时，新实例可能需要等旧登记释放后才能成功登记。换代至新 Binding 就绪之间可能出现防护空窗，验收时记录时长。

**登记冲突。** SecCore 不缓存登记回执。首次登记回包丢失或首次 Apply 被拒绝时，Sight 可能已签发登记 ID 且尚无 Binding 可查。v5 不能通过 Binding 查询找回这种登记，冲突响应也不能证明归属。SecCore 返回 `AGENTSIGHT_REGISTRATION_CONFLICT`，不按名称释放或解绑。后续重新确认实例后可以重试登记，旧登记仍占用时冲突可能持续。Sight b3175f5 每个持有进程累计最多登记 8 个根，已释放的根仍计数。

## 五、osharness 权限与平台条件

如果 `osharness` 已具备 Sight 文件防护使用的 `BPF`、`PERFMON` 和足够的锁定内存额度，**增加快照发现无需新增 Linux capability**。SecCore 探针与 Sight 各自的加载进程都要实际获得相应权限。业务容器无需增加权限。

| 环节 | 部署要求 |
| --- | --- |
| SecCore 快照 | 加载 raw tracepoint 需要 `BPF`、`PERFMON`、可读 BTF 和运行时放行相应 BPF 操作。探针挂接并完成映射后，采集进程可放弃加载权限 |
| Sight 文件拦截 | 同样需要 `BPF`、`PERFMON` 和 BTF。enforcer 必须能读取 `/sys/kernel/security/lsm`，活动 LSM 列表须包含 `bpf`。免挂载模式在启动时实测 `file_open` 回调。运行时的 seccomp 配置须允许所用操作 |
| 锁定内存 | 若 `RLIMIT_MEMLOCK` 硬上限过低，需要 `SYS_RESOURCE` 提高上限。平台预设足够额度时可省去这项权限。最低可用额度仍待实测 |
| Kubernetes 发现 | 仅向 `osharness` 投射 API 凭据。ServiceAccount 对本 namespace 的目标 Pod 需要 `get`、`watch`。用 `resourceNames` 限定实际 Pod 名，watch 带 `metadata.name` 选择器 |
| 控制通道 | 仅允许受信 SecCore 访问 enforcer 私有 UDS。控制卷不挂给业务容器。两个容器均使用 UID 0 时，仅靠 UID 校验无法区分调用方 |

下例沿用此前 Lifsea 发现测试的 `osharness` 配置。快照发现无需 `privileged: true`、`SYS_ADMIN`、`SYS_PTRACE`、`hostPID` 或 cgroupfs 的 `hostPath`。示例中的 UID 为测试选择，`SYS_RESOURCE` 按锁定内存额度决定是否保留。

```yaml
securityContext:
  runAsUser: 0
  privileged: false
  capabilities:
    drop: ["ALL"]
    add: ["BPF", "PERFMON", "SYS_RESOURCE"]
```

参考 [Linux 5.10 BPF 加载权限](https://github.com/torvalds/linux/blob/v5.10/kernel/bpf/syscall.c#L1960-L2025)、[资源上限调整](https://man7.org/linux/man-pages/man2/getrlimit.2.html)和 [Kubernetes 具名资源授权](https://kubernetes.io/docs/reference/access-authn-authz/rbac/#referring-to-resources)。

## 六、已有证据与 ACS 验收

[既有测试记录](KUBERNETES_CONTAINER_CGROUP_PLAN_zh.md) §2.1、§6.4 记录了上海 ACS Lifsea 5.10 上免挂载发现及具名 Pod 授权成功。两次测试中 `lsm/file_open` 回调计数均为 0，尚未证明文件拦截生效。§6.5–6.6 的 ANCK 5.10 真实读写删测试使用了只读 cgroup 目录和业务文件视图。§6.7 记录去掉只读 cgroup 目录后的 ANCK 结果。方案 B 仍需在 ACS 上独立验收。

| 场景 | 验收标准 |
| --- | --- |
| 不额外挂载 cgroupfs | 核对六字段登记指向业务容器根。实例不匹配、观测不完整或误选 Pod 父组时不安装新规则 |
| 根、已有及新建子组 | 在根、已有子组、绑定后创建的多层子组分别执行文件及目录成员的读、普通写、删除。命中规则的操作被拒绝，未命中操作成功 |
| 同 Pod 对照 | 业务 sidecar 对同一测试对象的对应操作正常通过。旧规则不能误拦其他实例 |
| 提交窗口内重建 | 在复核后、策略生效前重建业务容器。新实例使用新登记，旧回执不能使其就绪。新 Binding 就绪后实测拦截 |
| 旧解绑延迟到达 | 对旧登记重放解绑，不改变新 Binding 的代际及实际拦截结果 |
| watch 中断后恢复 | 重新核对当前实例，能发现中断期间的换代。临时观测错误不撤销已生效的保护 |
| 业务文件视图不可用 | 拒绝下发并报告视图缺口，不以同名路径替代，不标记新 Binding 为 READY |
