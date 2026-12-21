# SecCore ↔ AgentSight：cgroup 文件防护接口契约 v2

> 本地源码接口为外层 v5 + cgroup 子协议 v2，采用精简登记和单 Binding 新版本新 ID。v1 不能静默按 v2 解释；旧 PID 命令保持兼容。**成功样例用于契约校验，不是整条执行/恢复链路已完成的证明。** 当前实现限制见 §9。
>
> 当前实现状态仅在 §9 记录。源码基线为 ANOLISA `1b09964d0f40510f4f1854f612ca8200b03e1906` 之上的 `feature/sight/cgroup-file-guard` 工作树改动，尚未提交或发布。原实施计划文件未修改。
>
> 约定：字段、命令、成功类型及下述生命周期语义是双方实现依据；不能因阶段进度修改返回含义。后续不兼容变更须提升 cgroup 子协议版本，不静默改变已部署契约。

## 1. 对接结论与职责

SecCore 负责发现与生命周期，发送容器根 cgroup 和策略；Sight 负责策略有效期间持续执行，并自动覆盖根下已有及后续产生的子 cgroup，不依赖逐 PID 收养或逐子组补绑。容器重建属于新实例，必须使用新登记 ID。

SecCore 可按预设返回并行开发完整流程：能力检查 → 注册容器根 → 应用策略 → 查询/更新 → 解绑 → 释放登记。Mock 按 §3–§8 模拟成功、拒绝、超时和恢复降级；真实服务在未完成执行条件时必须拒绝，不使用 Mock 结果作验收依据。

| 组件 | 负责事项 |
| --- | --- |
| SecCore | 发现目标容器；确认实例及根 cgroup；生成策略；驱动更新、重建后的重新登记、明确解绑和最终登记释放 |
| Sight / enforcer | 核验目标与能力；解析或核验文件对象；完整准备策略后提交；按根及后代执行；查询真实状态；策略有效期间持续保活；恢复接管；明确返回失败和覆盖缺口 |
| ACS | 核实实际沙箱/内核、cgroup 信息可见性、文件解析通道、执行权限及 BPF-LSM；提供测试条件，不视为这些条件已经满足 |

不要求主容器共享 PID namespace、增加权限或降低现有权限。若实际权限允许迁出受控根或修改防护资源，必须报告覆盖缺口，不能承诺任意配置下都安全。

## 2. v2 传输与封装

复用现有 `AF_UNIX / SOCK_STREAM` 和 NDJSON。一条请求/响应各占一行 JSON，以换行结束；普通调用每次新建连接，响应后关闭。新增 `command: "cgroup"`，其内部 `version: 2` 和操作与旧 PID 命令独立，外层保持协议 v5。旧客户端可以继续调用原命令；旧服务端遇到新命令会拒绝，不静默降级。

本版本不使用 `SOCK_SEQPACKET`，也不定义新 HTTP 路由。7396 现有服务保持不变，SecCore 的 cgroup 请求直接发给 enforcer 的 UDS，不发给 Dashboard/HTTP 服务。文件对象传递由受信执行适配提供，本控制协议不发送 FD 附件。

| 项目 | v1 目标约定 |
| --- | --- |
| 地址 | 现有 `/run/agentsight/enforcer.sock`；daemon 用 `AGENTSIGHT_ENFORCER_SOCKET` 配置，不新增监听端口 |
| 版本 | 外层 `protocol_version: 5`，`command.params.version: 2` 为 cgroup 子协议 |
| 消息 | UTF-8 NDJSON，JSON 最大 1 MiB，沿用现有有界帧；不支持本通道附带 FD |
| 调用 | 响应回传 `request_id`；Rust 客户端默认单次总截止时间 5 秒，可覆盖；超时不能解释为未提交 |
| 兼容 | 旧 PID 命令和响应结构不变；cgroup 使用独立参数与响应，不使用 `root_pid=0` |
| 授权 | 私有目录/Socket 权限 + 服务端配置的可信 SecCore 身份与目标归属校验；业务容器不能取得控制通道。不能仅凭 UID0 或相同 UID 自动认定 SecCore；当前鉴权差距见 §9 |
| 对象传递 | 受信登记/文件视图或专用对象通道由 Sight 执行适配接入；控制协议不接受 `fd_count`、`fd_index`、自报 FD 数字 |

部署方确认 Socket 路径在 SecCore 容器可见且有连接权限；仅可信 SecCore 与 enforcer 挂载控制卷，不向业务容器开放。不要求 SecCore 为了调用改为 root；身份不匹配返回 `unauthorized`。服务端须对每个操作校验调用者拥有该登记/绑定，无权访问时拒绝，不能列出其他租户目标。

普通连接只处理一条请求。发送后等待一条响应，再关闭；不要在同一连接连续发送多条控制请求。建议使用可配置的 5 秒总截止时间，限制接收帧大小；连接失败、超时、EOF 与 `result.Err` 分开处理。请求缺少字段、JSON 无法解析或帧超限时可能返回 `request_id` 为全零 UUID 的 `invalid_frame`，不能当作正常业务响应。

### 请求和返回封装

| 字段路径 | JSON 类型 | 必填与约束 |
| --- | --- | --- |
| `protocol_version` | integer | 必填，固定 5 |
| `request_id` | string UUID | 必填，客户端每次生成；服务回传，用于关联，不是绑定 ID 或幂等承诺 |
| `command.command` | string | 必填，固定 `cgroup` |
| `command.params.version` | integer | 必填，固定 2；其他值返回 `unsupported_protocol` |
| `command.params.operation` | object | 必填，使用下文的操作格式 |

下面的请求和返回是完整帧。实际发送必须使用紧凑 JSON 加一个 `\n`，不是发送包含格式化换行的多行 JSON。注册、策略及解绑示例仅是 `operation`，嵌入同一个外层模板后发送。

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000001",
  "command": {
    "command": "cgroup",
    "params": {
      "version": 2,
      "operation": {"command": "get_capabilities"}
    }
  }
}
```

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000001",
  "result": {
    "Ok": {
      "response": "cgroup",
      "data": {
        "response": "capabilities",
        "data": {
          "version": 2,
          "hierarchies": ["v1_memory", "v2_unified"],
          "target_registration": true,
          "file_resolution": true,
          "kernel_enforcement": true,
          "exact_file_delete_protection": true,
          "directory_tree_delete_protection": true,
          "file_read_protection": false,
          "ordinary_write_protection": false,
          "include_descendants": true,
          "directory_tree": false,
          "pinned_restart_recovery": false,
          "enforcer_restart_recovery": true,
          "audit_ready": false,
          "gaps": ["restart_recovery_unavailable", "mapping_preflight_unavailable", "nonfreezing_admission_unavailable", "audit_unavailable"]
        }
      }
    }
  }
}
```

此样例支持精确文件、同挂载目录树的仅删除策略和工作进程重启；目录的完整读写能力仍关闭。含读写、跨挂载或整个sidecar恢复要求不能据此视为已支持。按请求操作逐项核验能力，不仅看kernel_enforcement。Rust Result 的 Ok / Err 区分大小写。

## 3. 操作清单

所有成功返回使用同一封装：`result.Ok = {"response":"cgroup","data":{"response":操作返回类型,"data":对应载荷}}`，并回传请求 ID。

| `operation.command` | `operation.params` | 目标成功返回的内部类型与载荷 |
| --- | --- | --- |
| `get_capabilities` | 不发送 `params` | `capabilities`：能力对象，见 §2 |
| `register_cgroup_target` | §4 的目标对象 | `registered`：完整、已核验的 CgroupTarget |
| `apply_cgroup_file_policy` | §5 的策略对象 | `binding`：提交后的 CgroupBindingStatus，见 §6 |
| `get_binding` | `{"binding_id":"非零UUID"}` | `binding`：最新 CgroupBindingStatus，包括 detached 终态 |
| `list_bindings` | 不发送 `params` | `bindings`：当前调用者的状态数组，包括尚未释放登记下的终态；无绑定返回 `[]` |
| `detach_cgroup_file_policy` | §7 的解绑对象 | `detached`：CgroupBindingStatus，state=detached |
| `release_cgroup_target` | `{"registration_id":"非零UUID"}` | `released`：`{"registration_id":"被释放的UUID"}` |

例如查询操作为 `{"command":"get_binding","params":{"binding_id":"00000000-0000-4000-8000-000000000040"}}`，列表操作为 `{"command":"list_bindings"}`，释放操作为 `{"command":"release_cgroup_target","params":{"registration_id":"00000000-0000-4000-8000-000000000010"}}`。均嵌入 §2 的 `operation` 字段。未知命令不受支持；没有 `subscribe_cgroup_events` 接口。

一次请求只有一个 `Ok` 或 `Err`。列表不得静默截断或丢弃未就绪状态；当前没有分页协议，结果超出帧/容量限制返回 `capacity_exceeded`。一个登记只允许一个活动绑定，多份业务策略由 SecCore 合并为完整策略集；父子根重叠、Pod 父根误作容器根必须拒绝。

## 4. 注册容器根

请求只携带内核、层级和完整对象 ID，`root_level` 可省略。Sight 从可信提供者取得真实目录/容器归属，读取实际层级并核验；同一有效对象重复登记返回原ID，Sight生成新登记ID，不接受自报裸ID代替真实对象。容器重建/内核重启需重新核验。

```json
{
  "command": "register_cgroup_target",
  "params": {
    "kernel_boot_id": "00000000-0000-4000-8000-000000000020",
    "hierarchy": "v1_memory",
    "cgroup_id": "12345678901234567",
    "root_level": 2
  }
}
```

| 请求字段 | 类型/约束 |
| --- | --- |
| `kernel_boot_id` | 必填，非零UUID，与业务所在内核核对 |
| `hierarchy` | 必填，`v1_memory` 或 `v2_unified`，不能混用 |
| `cgroup_id` | 必填，非零u64的规范十进制字符串，无前导零 |
| `root_level` | 可选，1..4095；省略Sight读取，填写则校验实际值 |

Pod/容器归属来自可信接入链路，不要求普通控制请求重复提交。文件视图版本在apply核验。返回仍包含完整内部目标，`registration_id`由Sight产生，`root_level`为实际值，`include_descendants=true`；登记成功不激活策略。

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000002",
  "result": {"Ok": {"response": "cgroup", "data": {
    "response": "registered",
    "data": {
      "registration_id": "00000000-0000-4000-8000-000000000010",
      "kernel_boot_id": "00000000-0000-4000-8000-000000000020",
      "pod_uid": "00000000-0000-4000-8000-000000000030",
      "container_id": "containerd://example-container-instance",
      "hierarchy": "v1_memory",
      "cgroup_id": "12345678901234567",
      "root_level": 2,
      "include_descendants": true,
      "file_view_generation": 1
    }
  }}}
}
```

## 5. 下发或更新文件策略

该命令用于首次应用和完整替换，包含全部目标和排除项，不是增量补丁。首次expected_generation=0，成功后generation=1；更新保持同policy_id、使用新binding_id及revision，携带最新代际，成功后加1。不同逻辑policy_id不能同时活动。新版本成功前旧版本保留；成功后旧版本为superseded，记录superseded_by_binding_id，迟到的旧detach只确认旧终态，不删除新版本。代际在登记内单调递增，不因更换Binding重置。

提交前核验身份、文件视图和请求操作，完整准备后切换单个有效记录，失败保旧。当前支持全部目标仅delete=true；exact_file无排除项，directory_tree同挂载并支持精确名称及已有子树排除。已有内存映射不会执行删除，不要求映射预检。包含read/ordinary_write或不支持拓扑时整份拒绝，不丢弃不支持的位或返回部分成功。防护针对提交后经过LSM的新授权；提交前已授权的在途操作不会被撤回。

```json
{
  "command": "apply_cgroup_file_policy",
  "params": {
    "registration_id": "00000000-0000-4000-8000-000000000010",
    "binding_id": "00000000-0000-4000-8000-000000000040",
    "policy_id": "example-file-policy",
    "policy_revision": "revision-1",
    "expected_generation": 0,
    "policy_mode": "enforce",
    "file_protection_policy": {
      "version": 1,
      "topology_mode": "static_at_apply",
      "targets": [
        {
          "path": "/workspace/secret.txt",
          "kind": "exact_file",
          "protections": {"read": false, "ordinary_write": false, "delete": true},
          "exclusions": []
        }
      ]
    }
  }
}
```

| 字段 | JSON 类型及 v2 校验 |
| --- | --- |
| `registration_id` / `binding_id` | string，非零 UUID，必填 |
| `policy_id` / `policy_revision` | string，必填，去空白后非空，≤256 字节，无控制字符；不比较版本大小。新cgroup请求不接受agent_id |
| `file_view_generation` | 可选非零u64，填写时校验，省略由可信提供者取得，实际值在target中返回 |
| `expected_generation` | integer，必填，u32：`0..=4294967295`；除相同成功请求的幂等重试外，必须匹配登记的最新代际 |
| `policy_mode` | string，必填，固定 `enforce` |
| `file_protection_policy.version` | integer，必填，固定 1 |
| `file_protection_policy.topology_mode` | string，必填，固定 `static_at_apply` |
| `file_protection_policy.targets` | array，必填，1–64 项 |
| 每项 `path` | string，必填，绝对业务路径，≤4096 字节，无控制字符；Sight 在该登记的可信业务视图中解析，不使用 sidecar 同名路径替代 |
| 每项 `kind` | string，必填，`exact_file` 或 `directory_tree`；类型合法不等于执行支持 |
| 每项 `protections` | object，`delete`、`ordinary_write` 必填 boolean，`read` 可省略（默认 false）；至少一项为 true |
| 每项 `exclusions` | array，必填，0–64 项；无排除项时发送 `[]` |
| 排除项 `path` / `kind` | path 同上；kind 固定为 `exact_entry` 或 `directory_subtree`，均必填 |

`protections` 中 true 表示禁止对应操作，不是授予权限。`ordinary_write` 不代表所有内容修改方式都能覆盖。未知字段（包括 `policy_dsl`、`root_pid`、`file_resolution`、`fd_index`）拒绝解析。

文件解析由 Sight 对接可信视图/对象提供者完成，控制请求保持“根登记 ID + 业务策略”。拿不到对象返回 `file_view_unavailable`；只有 root FD 不能绕过私有目录权限。不要求 SecCore 在 JSON 中传 FD、也不要求客户因此增加挂载或 chmod。共享卷与可信 FD 通道是执行适配的候选输入，不是控制请求字段；底层输入不足必须返回缺口。

仅删除目录按directory_tree_delete_protection判断，不因完整读写directory_tree=false一律拒绝。动态目录规则不退化为静态文件枚举。精确名称排除绑定父目录真实身份和名称，可覆盖该名称的新inode，但不豁免同inode别名或目录后代；directory_subtree要求已有同挂载目录FD，跨挂载、符号链接、未知父目录等明确拒绝。两种 kind 的业务语义须与已有结构化文件策略保持一致，范围/排除项/挂载无法确定时返回 `coverage_unverified`。

幂等：同绑定 ID、同 policy_id/revision 和同一类型化策略内容的最后一次成功请求重试（包含原 expected_generation）回传该绑定的最新实际状态，不重复提交或增加代际；若已经降级，必须回传降级状态而不是重放旧 enforced。省略 read 与 read=false 按相同内容处理；数组顺序参与内容比较。相同版本但不同内容返回 `binding_conflict`；新版本不匹配 expected_generation 返回 `generation_conflict`。绑定已 detached 后拒绝旧 apply 重放，不自动复活，显式再次保护必须使用新 binding_id 和最新登记代际。

## 6. 策略成功返回、状态与能力判断

以下为首次成功应用的目标返回，后续 `get_binding` 使用相同 `response: binding` 和完整状态结构：

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000003",
  "result": {"Ok": {"response": "cgroup", "data": {
    "response": "binding",
    "data": {
      "target": {
        "registration_id": "00000000-0000-4000-8000-000000000010",
        "kernel_boot_id": "00000000-0000-4000-8000-000000000020",
        "pod_uid": "00000000-0000-4000-8000-000000000030",
        "container_id": "containerd://example-container-instance",
        "hierarchy": "v1_memory",
        "cgroup_id": "12345678901234567",
        "root_level": 2,
        "include_descendants": true,
        "file_view_generation": 1
      },
      "binding_id": "00000000-0000-4000-8000-000000000040",
      "policy_id": "example-file-policy",
      "policy_revision": "revision-1",
      "generation": 1,
      "state": "enforced",
      "policy_committed": true,
      "coverage_ready": true,
      "audit_ready": false,
      "gaps": ["audit_unavailable"]
    }
  }}}
}
```

状态字段全部必填；target 必须回传完整登记，绑定 ID、策略 ID/revision 和代际必须对应本请求。普通更新仍返回 binding，代际在成功提交后才推进。审计不可用单独报告，不改变已确认的内核拦截；只有审计缺口不能把整个防护伪报为失败或要求解绑。

| state | policy_committed | coverage_ready | 含义与客户端处理 |
| --- | --- | --- | --- |
| `registered` | false | false | 预留状态类型；仅注册返回 registered target，不创建可查询的假 binding |
| `enforced` | true | true | 请求范围内的持续执行已确认，SecCore 可标记保护生效 |
| `committed_partial` | true | false | 恢复/对账发现只有部分保证，不能作为普通 apply 成功验收 |
| `degraded` | 以实际核验为准 | false | 已有保护保证下降；保留能维持的内核策略并告警，不自动撤销 |
| `detached` | false | false | 已确认撤销根及全部后代上的该绑定 |

coverage_ready 表示本次所需文件范围与执行入口已经核验，不表示任意系统调用全覆盖。audit_ready=false 时 gaps 必须包含审计缺口。身份复核失败、迁出范围或恢复保证下降返回真实 degraded/committed_partial 状态；不能保留旧 enforced 旗标欺骗调用方。

能力查询的读取路径为 `result.Ok.data.data`；分别校验 `result.Ok.response=cgroup` 与 `result.Ok.data.response=capabilities`。

| 能力字段 | 类型 | 目标语义，运行时据实填写 |
| --- | --- | --- |
| `version` | integer u16 | 2，只表示 cgroup 子协议版本 |
| `hierarchies` | array of string | `v1_memory` / `v2_unified`；未接通则 `[]`，不能在同执行实例混用 |
| `target_registration` / `file_resolution` | boolean | 是否能核验受信目标及解析相应业务文件对象 |
| `kernel_enforcement` / `include_descendants` | boolean | 内核拒绝是否联通，并自动涵盖已有与后续子 cgroup |
| `exact_file_delete_protection` | boolean，缺省false | 受信精确文件的提交后删除授权可拒绝 |
| `directory_tree_delete_protection` | boolean，缺省false | 同挂载目录删除、新目录项、精确名称及已有子树排除，不隐含目录读写/动态挂载 |
| `file_read_protection` / `ordinary_write_protection` | boolean，缺省false | 读/写是否具备完整准入；当前均false，请求包含对应位即拒绝 |
| `directory_tree` | boolean | 是否支持完整目录树、新文件、排除项和视图校验 |
| `pinned_restart_recovery` | boolean | 完整退出恢复保证；当前false，不能由局部pin或进程重启推导为true |
| `enforcer_restart_recovery` | boolean，缺省false | Sight持有进程存活时，enforcer工作进程重启保留原执行核心与登记；不代表整个sidecar恢复 |
| `audit_ready` | boolean | 审计通道可用性，独立于执行 |
| `gaps` | array of string | 缺少或不支持的能力原因；为空表示此能力查询没有已知缺口 |

本期不冻结业务，只覆盖工作进程重启。仅删除apply需目标/文件/内核/后代、exact_file_delete_protection和enforcer_restart_recovery；含读写要求还需相应能力，当前缺失时明确拒绝，不能只凭恢复字段标READY。仅删除目录需directory_tree_delete_protection；审计按业务要求核验，整个sidecar恢复仍不支持。服务端独立校验。

持续语义：控制断连不解绑；Sight持有进程保存唯一执行核心，监督enforcer工作进程，经私有socketpair转发请求。工作进程重启保留登记/终态；持有进程、整个sidecar或内核退出不在本期恢复范围，不另起空执行器冒充恢复。文件/任务视图和已有映射无法安全确认时拒绝apply。

`list_bindings` 的目标成功空列表如下；非空时 data 中每项完整使用上面的 BindingStatus，不只返回 ID：

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000004",
  "result": {"Ok": {"response": "cgroup", "data": {
    "response": "bindings", "data": []
  }}}
}
```

## 7. 解绑、释放与重试

解绑 `operation`：

```json
{
  "command": "detach_cgroup_file_policy",
  "params": {
    "registration_id": "00000000-0000-4000-8000-000000000010",
    "binding_id": "00000000-0000-4000-8000-000000000040",
    "expected_generation": 1
  }
}
```

三个字段均必填：registration_id 和 binding_id 为非零 UUID，expected_generation 为 `1..=4294967295`。Sight 必须匹配登记归属、绑定和当前代际，不匹配返回 generation_conflict 或 binding_conflict。未知绑定返回 not_found，不能装作已撤销。

目标成功封装与 §6 相同，但内部 response=`detached`，data 为该绑定的完整终态：target、binding_id、policy_id、policy_revision 保留，generation 保留被撤销的代际，state=`detached`、policy_committed=false、coverage_ready=false，audit_ready 据实填写，gaps 只列仍需报告的缺口。先确认激活记录撤销，再返回；数据清理不得影响其他目标，执行中的旧引用安全释放后才能回收。

目标解绑成功返回完整样例（同一个 target/策略，代际保留为 1）：

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000006",
  "result": {"Ok": {"response": "cgroup", "data": {
    "response": "detached",
    "data": {
      "target": {
        "registration_id": "00000000-0000-4000-8000-000000000010",
        "kernel_boot_id": "00000000-0000-4000-8000-000000000020",
        "pod_uid": "00000000-0000-4000-8000-000000000030",
        "container_id": "containerd://example-container-instance",
        "hierarchy": "v1_memory",
        "cgroup_id": "12345678901234567",
        "root_level": 2,
        "include_descendants": true,
        "file_view_generation": 1
      },
      "binding_id": "00000000-0000-4000-8000-000000000040",
      "policy_id": "example-file-policy",
      "policy_revision": "revision-1",
      "generation": 1,
      "state": "detached",
      "policy_committed": false,
      "coverage_ready": false,
      "audit_ready": false,
      "gaps": ["audit_unavailable"]
    }
  }}}
}
```

相同登记/绑定/代际的重复 detach 返回同一终态；不增加代际。之后用新 binding_id 重新应用时，必须携带登记的最新代际并成功后加 1；旧绑定的重复 detach 只返回旧终态，不触碰新绑定。binding_id 在同一内核生命周期中不可跨登记或复用。

release_cgroup_target 只接收 registration_id，存在活动策略时返回 binding_conflict；成功后旧 ID 不可重新注册，保留必要终态/防重放信息。相同调用方重复 release 幂等返回同一 released ID；未知 ID 返回 not_found。保留的内核对象/历史规则只有安全回收条件满足后释放，不能因控制记录消失而提前复用身份。

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000005",
  "result": {"Ok": {"response": "cgroup", "data": {
    "response": "released",
    "data": {"registration_id": "00000000-0000-4000-8000-000000000010"}
  }}}
}
```

响应丢失时，SecCore 使用稳定 registration_id/binding_id 查询或重试相同请求；request_id 只用于关联，不是唯一幂等键。超时不能视为未提交，不自动先解绑。commit_indeterminate 时先 get_binding/对账，确认实际代际后再处理；不能用新 ID 盲目重复提交。

容器重建：SecCore 注册新实例并应用策略，驱动旧实例明确解绑/释放。生命周期结束必须核实实际任务和沙箱，不只看 Kubernetes 对象消失。根内新增子 cgroup 不需请求；迁出根或其他服务代执行不在该根范围内，不能自动扩大绑定到整个 Pod。

## 8. 错误约定

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000003",
  "result": {
    "Err": {
      "code": "unsupported_environment",
      "message": "cgroup control interface is available, but trusted target/file-object transport and persistent enforcement are not integrated; no binding was changed"
    }
  }
}
```

错误格式固定为 `result.Err = {"code": string, "message": string}`；没有 `retryable`、`active_generation`、HTTP 状态或 `ok` 字段。`message` 是诊断文字，不作为稳定分支判断。解析成功的请求错误回传相同 `request_id`。

| v1 目标 code | 触发条件与服务端效果 | SecCore 处理 |
| --- | --- | --- |
| `unsupported_protocol` | cgroup version 不受支持，未执行 | 停止，不回退 PID |
| `invalid_frame` / `invalid_request` | 编解码或格式校验失败，未执行 | 修正编码/参数；帧错误 request_id 可为全零 |
| `unauthorized` | 对端或目标归属无权访问，未执行 | 核实部署身份，不能自动放宽权限 |
| `unsupported_environment` | 所需内核/持续执行适配未就绪，未提交 | 展示阻塞，不自动无限重试 |
| `unsupported_policy` | 策略 kind/操作/拓扑不支持，未提交 | 按能力调整请求，不能静默缩小范围 |
| `target_identity_unavailable` / `target_stale` | 无可信对象、boot/ID/实例不匹配或对象销毁，未提交 | SecCore 核实身份或登记新实例 |
| `registration_conflict` / `scope_overlap` | 同登记 ID 不同目标，或父子/重复根冲突，保留原状态 | 修正范围，不撤销别人的登记 |
| `file_view_unavailable` / `invalid_file_object` | 解析通道缺失或对象与业务视图不一致，未提交 | 补齐可信输入，不用 sidecar 同名路径替代 |
| `preexisting_mapping_unsafe` / `coverage_unverified` | 已有映射不安全或无法核验所需范围，未提交 | 确认执行前条件，不标记已保护 |
| `binding_conflict` / `generation_conflict` | 内容/归属冲突或陈旧更新/解绑，保留旧策略 | 查询当前绑定，不能覆盖新状态 |
| `capacity_exceeded` | 容量或返回帧不足，未提交 | 调整容量/范围，不静默驱逐其他策略 |
| `not_found` | 授权范围内没有该登记/绑定 | 按稳定 ID 对账，不装作成功 |
| `internal_error` | 确认提交前失败，原状态保留 | 有界重试；先查询已有绑定 |
| `commit_indeterminate` | 无法确定切换/持久化结果，不声称成功或未提交 | 必须查询/对账，不自动解绑 |

确定的 Err（除 commit_indeterminate）不得增加 generation 或改写有效策略。错误消息不能泄露未授权目标的路径/身份。

连接失败、EOF、超时属于传输错误，不一定有 JSON 响应。未知 code 或响应类型应报告不兼容，不能默认成功。新目标错误码是后续 Sight 必须遵循的契约，不表示当前服务已经实现。

## 9. 当前实现状态与双方同步开发验收

本节描述实际进度，不改变 §1–§8 的目标契约：

- 七种请求、客户端及UDS分发已升级为子协议v2，登记为三个必填身份字段和可选层级，apply不接受agent_id，可选核验文件视图版本。旧PID默认行为不变。
- 显式设置AGENTSIGHT_CGROUP_CONFIG时，Sight持有进程初始化唯一CgroupRuntime，enforcer工作进程使用原UDS并经父子私有socketpair转发。可信配置逐对象核验，显式trusted_uid、独占持有锁、最多八个并发请求，不启用serve。
- v1/v2持有者模式各22项通过。仅删除策略的真实UDS闭环各61项通过：apply返回enforced，普通删除及测试的io_uring UNLINKAT（含强制异步）返回EPERM；非目标放行、失败保旧、新版本新ID、迟到旧解绑、丢回执对账、40层后代、活动策略下工作进程重启及显式撤销均验证。
- 受限UID0持有者仅BPF/PERFMON、NoNewPrivs=1的v1/v2对照各61项通过，工作进程重启保持该能力组合；未使用SYS_ADMIN/SYS_PTRACE。该共享测试机上两cap配置在64MiB memlock下仍加载失败，预设不限上限后通过；不是生产默认、不是内存预分配，也不证明64MiB足够。
- 读写无冻结准入仍未完成，请求中包含read/ordinary_write整份返回unsupported_environment，不改变旧删除策略。目录读写、复杂挂载、任意异步入口、整个sidecar恢复及ACS真实拦截仍未验收。enforcer_restart_recovery不等于完整恢复。
- 目录删除的原生UDS在5.10上v1/v2各38项通过：已有/新文件、精确名称与已有子树排除、同inode别名不豁免、重叠目标、稳定根/祖先拒绝改名、异步UNLINKAT、更新/旧解绑及重启。根销毁后查询降级，仍可显式解绑，不使用缓存enforced欺骗调用方。
- 新增names map按真实父目录身份+名称匹配，trees value增加祖先锚点；旧pinned ABI明确拒绝，不静默清场复用。此前47项组件报告属于名称排除扩展前的历史验证，不当作当前原生完整性证据。
- 本机5.10的v1精确文件与预检102项已验证；v2统一树的精确文件与冻结任务预检104项及实际内核FD注册已验证。不支持同执行实例混用两种层级。计数包含允许对照和缺口复现，不代表全部安全入口已覆盖。
- maps/links私有pin与真实对象引用仍由Sight负责，SecCore长期FD托管实验已移除。复杂挂载/排除、已有映射及异步入口预检、持久状态/安全回收、完整审计和ACS BPF-LSM仍待验收。
- 预检明确拒绝局部PID namespace、内核读取失败、非法掩码、空显式对象集合和超预算计数；v2按实际冻结位及cgroup完成标志核验。检测器通过不代表提交期间冻结租约已接通。
- 私有bpffs核验对象后接管通过27项：事务/代际及真实文件分配身份不符时拒绝，恢复不改内核策略，新Sight取得引用后旧持有者退出仍防护。元数据持久化和异常退出间隙保活尚未完成，完整恢复能力仍为false。
- 十一份JSON按真实协议类型解析。空闲debug双进程RSS合计约13.3MiB，PSS合计约5.9MiB；此前五个BPF map报告bytes_memlock共839680字节，仅为历史记账量；当前增加names map及trees祖先锚点，不能继续当作新布局内存占用。尚未测满策略容量或ACS，不作为生产内存保证，也不是64MiB预分配。

原生接线配置：version=1、trusted_uid、targets（每项target为可信发现链路的完整内部CgroupTarget，directory/view为部署侧可访问的绝对路径），可选pin_directory。配置必须是本进程拥有、无其他用户权限、单链接普通文件，最大32KiB；目标最多八项。pin_directory必须是部署侧准备的私有空bpffs目录，不自动挂载/清理；本期进程级持有不要求SecCore长期保留FD。仅删除精确文件apply已接通；读写所需的完整无冻结准入缺失时仍明确拒绝。

从 `src/agentsight/` 执行接口测试，无需 BPF 加载权限：

```bash
cargo test -p agentsight-enforcer -p agentsight-enforcement-protocol --test cgroup_control --locked --offline
```

### 双方按目标 Mock 开发的必测流程

1. 能力满足 → 登记返回完整目标 → apply 返回 enforced/generation=1 → get/list 一致 → 更新 generation=2 → detach 返回 detached → release 返回登记 ID。
2. 相同登记及相同成功 apply 重试不增加代际；相同版本不同内容拒绝；旧 expected_generation 更新拒绝且原策略仍生效。
3. 重复 detach 幂等；已 detached 绑定的旧 apply 不复活；新 binding_id 重新保护后，旧 detach 不影响新绑定；活动绑定存在时 release 拒绝。
4. 缺少文件视图、BPF-LSM、恢复或目录能力时整体拒绝；部分状态/审计失败据实展示，不把 registered 或 committed_partial 标记为完整保护。
5. 模拟响应丢失及 commit_indeterminate 后查询实际代际，禁止自动先解绑；SecCore/Sight 重启、断连或审计断连不主动解除有效策略。
6. 模拟错误 ID、boot、层级、目标归属、超限/未知字段、权限拒绝和不兼容；错误保持旧状态，不回退 PID。
7. Sight 实现后必须补真机验收：根及绑定后新子 cgroup 的实际拒绝、非目标隔离、更新/退出/恢复的连续防护、显式解绑后允许访问。Mock 不代替这些验收。

Rust 客户端使用 `EnforcementClient::cgroup_capabilities()` 和 `cgroup(CgroupRequest::new(operation))`。协议类型位于 `crates/enforcement-protocol/src/cgroup_control.rs`；服务分发位于 `crates/agentsight-enforcer/src/service.rs`，真实 UDS 测试位于 `crates/agentsight-enforcer/tests/cgroup_control.rs`。其他语言按相同 JSON 和错误格式开发，不需要使用 Rust。

### 后续执行对接条件（不属于本版已可用接口）

- Sight 侧待做：可信 SecCore 授权、目标/文件对象接入、目录树与排除项、已有映射预检、实际状态和幂等处理、退出保活/恢复、审计。这些不能转交 ACS 代为实现。
- ACS/SecCore 待核实：是否同沙箱内核，完整 memory 容器根与实际后代结构，可信对象/文件视图如何取得，BPF-LSM/BTF/执行权限，任务迁移与实际生命周期通知。主容器无需因此默认加权限或降权。
- 当前可选 Rust 组件能接受同内核 cgroup 目录 File 和精确文件 File，已测子树、文件操作、更新及单目标撤销；它不是 Socket 接口，也没有服务退出持续保护。详细边界见 [ACS 组件验证说明](actplane-file-enforcement-profile_zh.md#acs-cgroup-v1-组件验证版)。

### 已有本地执行能力与控制接口的对应关系

以下方法属于 `agentsight-enforcer` 的可选 `cgroup-file-guard` feature，供双方理解 Sight 已实现的执行基础，不是另一套 SecCore 远程调用协议。

| 本地 Rust 方法 | 当前作用 | 尚需接到的控制操作 |
| --- | --- | --- |
| `CgroupFileGuard::load()` | 加载并挂接十个文件 LSM hooks；环境不支持时失败 | enforcer 执行后端初始化 |
| `RegisteredCgroup::verify(target, directory: File)`、`register(registration)` | 核验同内核 memory 目录对象并登记，返回登记 UUID | `register_cgroup_target`；当前 JSON 无法交付目录 File |
| `ExactFileProtection::new(file: File, protections)`、`apply(id, expected_generation, files)` | 准备精确文件规则并提交代际，返回登记 ID 和新 generation | `apply_cgroup_file_policy`；当前路径不能代替真实 File |
| `committed()`、`identity_errors()` | 已提交记录及身份读取错误计数 | `CgroupRuntime` 已组合绑定状态，默认 daemon 尚未接入 |
| `detach(id, expected_generation)` | 撤销单个登记范围的激活记录 | `CgroupRuntime` 已核对 binding ID 和幂等终态，默认 daemon 尚未接入 |

`CgroupRuntime` 有逻辑登记释放及防复活记录，但不会提前回收内核注册槽或历史文件引用；不能据此声称正式 `release_cgroup_target` 已完成安全回收。现有执行测试可作为下一步接线的依据，但不改变本文 Socket 接口的实际返回。

本版交付口径：SecCore 与 Sight 可据同一目标返回、状态和幂等规则并行开发；SecCore 先使用 Mock，Sight 后续补齐实现并通过真实执行验收。当前真实服务的阶段限制仅按本节判断，不将预设成功返回宣称为已上线。
