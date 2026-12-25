# AgentSight cgroup 文件防护接口

> 适用于启用 `cgroup-file-guard` 的 AgentSight 构建。沿用 enforcer 外层 `protocol_version: 5`，cgroup 请求不含子协议 `version`；`hierarchy` 区分 Linux 层级，旧 PID 接口不变。
>
> 这是面向受信调用方的通用接口。默认通过可信目录对象登记目标，Kubernetes 部署可按 §4.1 使用无额外 cgroupfs 挂载的登记方式。

## 1. 调用流程与职责

调用方负责发现目标根 cgroup、管理实例生命周期并提交策略；AgentSight 在策略有效期间持续执行，自动覆盖根下已有和新建的子 cgroup，无需逐 PID 或逐子组下发。目标重建后必须重新登记。

调用顺序：能力检查 → 登记目标根 → 应用策略 → 查询或更新 → 解绑 → 释放登记。只有返回的实例、绑定、模式和代际均匹配，且状态为 `enforced`、`coverage_ready` 为 `true`，才表示请求范围内生效。

| 角色 | 负责事项 |
| --- | --- |
| 调用方 | 确认目标实例及根 cgroup，生成策略，驱动更新、重新登记、解绑和释放 |
| Sight / enforcer | 核验对象与能力，按根及后代执行策略，报告状态与覆盖缺口；持有者存活时保持防护并恢复工作进程 |
| 部署方 | 提供可信文件视图和所需权限，核实内核及 BPF LSM 的实际执行能力 |

不要求主容器共享 PID namespace、增加权限或降低现有权限。若实际权限允许迁出受控根或修改防护资源，必须报告覆盖缺口，不能承诺任意配置下都安全。

### 1.1 PID 与 cgroup 的调用区别

两种接口复用同一 enforcer UDS 和外层协议 v5，但目标身份、命令及返回不同。由请求命令选择执行链路，不通过 capabilities 开关选择，不自动互相回退。

| 项目 | PID 接口 | cgroup 接口 |
| --- | --- | --- |
| 保护目标 | `root_pid` + `process_start_time` 标识的进程树 | 受信登记的 cgroup 根及已有、新建后代 |
| 能力查询 | 外层 `command.command=health`，无params | 外层 `command.command=cgroup`，子协议 `operation.command=get_capabilities` |
| 能力返回 | `result.Ok.response=health`，读取 `result.Ok.data.capabilities`，同时核对 `ready` 和 `backend` | 外层 `result.Ok.response=cgroup`、内层 `result.Ok.data.response=capabilities`，读取 `result.Ok.data.data` |
| 下发命令 | 外层 `apply_policy_leased` | `cgroup` 子协议内的 `apply_cgroup_file_policy` |
| 下发参数位置 | `command.params.request` 为ApplyPolicy，另带 `command.params.required_subscription_id` | `command.params.operation.params` 为CgroupPolicyRequest，字段见§5 |
| 前置调用 | `subscribe_required_violations` 建立并保持有效证据订阅，再使用其subscription_id下发；无租约的 `apply_policy` 被拒绝 | 先登记真实目标取得registration_id，无需PID证据订阅租约 |
| 成功返回 | `result.Ok.response=applied`，`result.Ok.data` 为PID Binding | 内层 `response=binding`，载荷为CgroupBindingStatus，核对实例、模式、代际及coverage_ready |
| 查询/撤销 | 外层 `list_bindings` / `detach_agent` | 子协议 `get_binding` / `list_bindings` / `detach_cgroup_file_policy` / `release_cgroup_target` |
| 普通读写模式 | ApplyPolicy没有 `coverage_mode`；按PID后端能力判断 | 当前读写须显式 `coverage_mode=file_syscalls`；不是文件kind或Linux权限 |

例如，PID能力查询的command对象是 `{"command":"health"}`；cgroup能力查询是 `{"command":"cgroup","params":{"operation":{"command":"get_capabilities"}}}`。两者共用protocol_version/request_id字段；调用PID时替换整个command对象，不再套cgroup子协议封装。不能把PID的health当作cgroup防护就绪证明。

### 1.2 PID 下发字段定义

以下字段描述现有 `apply_policy_leased`，不改变旧PID接口。`command.params`包含 `request` 对象和 `required_subscription_id`；PID进程号及启动时间须能由所选后端识别，不能直接假定跨容器局部PID等于后端PID。

| 字段路径（相对command.params） | JSON类型 | 定义 |
| --- | --- | --- |
| `required_subscription_id` | string UUID，必填 | 有效required证据订阅的ID，来自仍保持连接的订阅；不是Binding或Session ID |
| `request.binding_id` | string UUID，必填 | 此PID策略绑定的稳定ID |
| `request.agent_id` | string，必填 | 产品Agent身份，不代替PID定位 |
| `request.session_id` | string或null，可省略 | 可选关联元数据，不提供同进程多Session的内核隔离 |
| `request.root_pid` | integer i32，必填 | 后端可识别的根进程号 |
| `request.process_start_time` | integer u64，必填 | `/proc/<pid>/stat`的原始starttime值，用于区分PID复用，不是时间戳 |
| `request.policy_id` / `request.policy_revision` | string，必填 | 策略及不可变版本标识 |
| `request.policy_dsl` | string，缺省为空 | 旧DSL载荷，与非空file_protection_policy二选一，不能同时发送 |
| `request.policy_mode` | string，可省略 | `observe` / `enforce`；使用ActPlane结构化文件防护时必须显式enforce |
| `request.file_protection_policy` | object，可省略 | 结构化文件策略，与§5使用相同schema；类型相同不表示PID/cgroup具有相同执行能力 |

PID不使用registration_id、expected_generation或coverage_mode；cgroup请求不接受root_pid、process_start_time、agent_id或required_subscription_id。cgroup登记、策略及解绑字段分别见§4、§5、§7。

### 1.3 capabilities 字段的作用域

capabilities是服务返回的实际能力，不是配置开关或Linux权限。cgroup操作能力放在能力载荷的cgroup对象中；PID仍通过原health返回平铺能力，不增加pid分组。

| 字段（相对能力载荷） | 类型 | 含义 |
| --- | --- | --- |
| `cgroup.read` | boolean，缺省false | 所列coverage_modes中的普通读取保护 |
| `cgroup.write` | boolean，缺省false | 所列coverage_modes中的普通写入、追加及截断保护；对应规则ordinary_write |
| `cgroup.delete` | boolean，缺省false | 删除保护总能力；精确文件/目录仍检查各自细分能力 |
| `cgroup.coverage_modes` | string数组，缺省空 | 读写共同支持的覆盖模式；当前仅file_syscalls，缺少full表示不支持完整读写准入 |

普通读写同时检查所需read/write值及file_syscalls在coverage_modes中，再显式下发coverage_mode=file_syscalls。只禁止删除时检查delete及exact_file_delete_protection/directory_tree_delete_protection；coverage_modes不限制仅删除，可继续省略coverage_mode使用full默认值。该列表不是PID/cgroup开关，也不是已下发规则列表。

移除了cgroup原先四个平铺读写能力字段和能力version字段；其他对象、目录、恢复及审计能力保留。旧PID的file_read_protection/ordinary_write_protection仍保持原名和原语义，不能由cgroup能力推断PID能力。未开启执行组件时cgroup操作缺省false、模式为空。

调用方对齐：删除command.params.version；读取result.Ok.data.data.cgroup的新字段；普通读写继续显式file_syscalls。不要同时读取已移除的旧字段。旧带version请求会被拒绝为invalid_frame，不自动解释或回退。

### 1.4 部署配置与调用方参数

| 层次 | 配置/字段 | 当前行为 |
| --- | --- | --- |
| 构建 | Cargo feature `cgroup-file-guard` | 包含cgroup执行组件；不自动加入现有ActPlane发布构建 |
| 启动 | `AGENTSIGHT_CGROUP_CONFIG` | 启用Sight持有者，读取可信cgroup目录、实例归属和业务文件视图；只启动不生成保护规则 |
| 控制地址 | `AGENTSIGHT_ENFORCER_SOCKET` | 指定UDS路径，PID/cgroup命令由同一服务分发 |
| 调用方 | 登记请求 + 策略请求 | 取得registration_id，再指定保护哪些文件和禁止哪些操作 |
| 普通读写范围 | `coverage_mode=file_syscalls` | 当前必须显式发送；省略为full，含读写的full请求拒绝，不自动降级 |
| 文件类型及操作 | `kind`、`protections` | kind选择exact_file/directory_tree；read/ordinary_write/delete为true表示禁止对应操作 |

调用方可在自己的调用封装中默认填入file_syscalls，使业务调用者不必手动填写；这是调用方封装行为，不是当前服务端默认值。不能替已有full请求悄悄改成普通范围。

两种执行链路代码支持在同一服务组合，不必由capabilities二选一。实际交付取决于构建和启动：本联调构建默认PID后端为Mock，cgroup由持有者执行；开启ActPlane构建才使用真实PID后端。不能将本次cgroup验证当作PID与cgroup同时真实防护的验收，也不能靠改变规则或cap值把Mock变为真实后端。

## 2. 传输与封装

复用现有 `AF_UNIX / SOCK_STREAM` 和 NDJSON。一条请求/响应各占一行 JSON，以换行结束；普通调用每次新建连接，响应后关闭。使用 `command: "cgroup"`和内部operation，参数不带version；操作与旧PID命令独立，外层protocol_version保持5。旧客户端可以继续调用原命令；旧服务端遇到新命令会拒绝，不静默降级。

本版本不使用 `SOCK_SEQPACKET`，也不定义新 HTTP 路由。7396 现有服务保持不变，调用方的 cgroup 请求直接发给 enforcer 的 UDS，不发给 Dashboard/HTTP 服务。文件对象传递由受信执行适配提供，本控制协议不发送 FD 附件。

| 项目 | 当前约定 |
| --- | --- |
| 地址 | 现有 `/run/agentsight/enforcer.sock`；daemon 用 `AGENTSIGHT_ENFORCER_SOCKET` 配置，不新增监听端口 |
| 协议 | 仅外层protocol_version=5；cgroup参数和能力载荷不带version，hierarchy独立表示Linux cgroup类型 |
| 消息 | UTF-8 NDJSON，JSON 最大 1 MiB，沿用现有有界帧；不支持本通道附带 FD |
| 调用 | 响应回传 `request_id`；Rust 客户端默认单次总截止时间 5 秒，可覆盖；超时不能解释为未提交 |
| 兼容 | 旧 PID 命令和响应结构不变；cgroup 使用独立参数与响应，不使用 `root_pid=0` |
| 授权 | 私有目录/Socket权限及SO_PEERCRED UID匹配显式trusted_uid；不默认放行UID0。该可信客户端管理本持有者配置的目标，业务容器不能取得控制通道 |
| 对象传递 | 受信登记/文件视图或专用对象通道由 Sight 执行适配接入；控制协议不接受 `fd_count`、`fd_index`、自报 FD 数字 |

Socket须对可信客户端可见且有连接权限，控制卷不向业务容器开放。UID不匹配返回unauthorized；本版不额外识别调用方进程类别，也不提供同持有者内按租户划分的Binding授权。

普通连接只处理一条请求。发送后等待一条响应，再关闭；不要在同一连接连续发送多条控制请求。建议使用可配置的 5 秒总截止时间，限制接收帧大小；连接失败、超时、EOF 与 `result.Err` 分开处理。请求缺少字段、JSON 无法解析或帧超限时可能返回 `request_id` 为全零 UUID 的 `invalid_frame`，不能当作正常业务响应。

### 请求和返回封装

下表限定cgroup请求；PID命令及参数位置见§1.1–§1.2，不发送cgroup的operation。

| 字段路径 | JSON 类型 | 必填与约束 |
| --- | --- | --- |
| `protocol_version` | integer | 必填，固定 5 |
| `request_id` | string UUID | 必填，客户端每次生成；服务回传，用于关联，不是绑定 ID 或幂等承诺 |
| `command.command` | string | 必填，固定 `cgroup` |
| `command.params.operation` | object | 必填，使用下文的操作格式 |

下面的请求和返回是完整帧。实际发送必须使用紧凑 JSON 加一个 `\n`，不是发送包含格式化换行的多行 JSON。注册、策略及解绑示例仅是 `operation`，嵌入同一个外层模板后发送。

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000001",
  "command": {
    "command": "cgroup",
    "params": {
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
          "cgroup": {
            "read": true,
            "write": true,
            "delete": true,
            "coverage_modes": ["file_syscalls"]
          },
          "hierarchies": ["v1_memory", "v2_unified"],
          "target_registration": true,
          "file_resolution": true,
          "kernel_enforcement": true,
          "exact_file_delete_protection": true,
          "directory_tree_delete_protection": true,
          "include_descendants": true,
          "directory_tree": false,
          "pinned_restart_recovery": false,
          "enforcer_restart_recovery": true,
          "audit_ready": true,
          "gaps": ["directory_tree_partially_supported", "restart_recovery_unavailable", "mapping_preflight_unavailable", "nonfreezing_admission_unavailable", "audit_query_bounded"]
        }
      }
    }
  }
}
```

此样例支持精确文件、同挂载目录树的仅删除策略、显式file_syscalls普通读写和工作进程重启；完整读写能力仍关闭。普通读写须选择coverage_mode=file_syscalls并校验对应新能力；跨挂载、已有映射、全部异步入口或整个sidecar恢复不能据此视为已支持。按请求操作逐项核验能力，不仅看kernel_enforcement。Rust Result 的 Ok / Err 区分大小写。

## 3. 操作清单

所有成功返回使用同一封装：`result.Ok = {"response":"cgroup","data":{"response":操作返回类型,"data":对应载荷}}`，并回传请求 ID。

| `operation.command` | `operation.params` | 目标成功返回的内部类型与载荷 |
| --- | --- | --- |
| `get_capabilities` | 不发送 `params` | `capabilities`：能力对象，见 §2 |
| `register_cgroup_target` | §4 的目标对象 | `registered`：完整、已核验的 CgroupTarget |
| `register_observed_cgroup_target`（需显式配置） | §4.1 的通用字段及部署属性 | `registered`：核验后的无挂载目标结构 |
| `apply_cgroup_file_policy` | §5 的策略对象 | `binding`：提交后的 CgroupBindingStatus，见 §6 |
| `get_binding` | `{"binding_id":"非零UUID"}` | `binding`：最新 CgroupBindingStatus，包括 detached 终态 |
| `list_bindings` | 不发送 `params` | `bindings`：当前调用者的状态数组，包括尚未释放登记下的终态；无绑定返回 `[]` |
| `get_cgroup_audit` | `after_sequence`（u64，首次0）、`limit`（1–64） | `audit`：有界拒绝审计页；不修改绑定或代际 |
| `detach_cgroup_file_policy` | §7 的解绑对象 | `detached`：CgroupBindingStatus，state=detached |
| `release_cgroup_target` | `{"registration_id":"非零UUID"}` | `released`：`{"registration_id":"被释放的UUID"}` |

例如查询操作为 `{"command":"get_binding","params":{"binding_id":"00000000-0000-4000-8000-000000000040"}}`，列表操作为 `{"command":"list_bindings"}`，释放操作为 `{"command":"release_cgroup_target","params":{"registration_id":"00000000-0000-4000-8000-000000000010"}}`。均嵌入 §2 的 `operation` 字段。未知命令不受支持；没有`subscribe_cgroup_events`流式接口，拒绝审计使用get_cgroup_audit分页查询。

一次请求只有一个 `Ok` 或 `Err`。列表不得静默截断或丢弃未就绪状态；当前没有分页协议，结果超出帧/容量限制返回 `capacity_exceeded`。一个登记只允许一个活动绑定，多份业务策略由 调用方合并为完整策略集；父子根重叠、Pod 父根误作容器根必须拒绝。

## 4. 注册容器根

本节描述现有 `register_cgroup_target`：请求携带内核、层级和完整对象 ID，`root_level` 可省略。Sight 从可信提供者取得真实目录/容器归属，读取实际层级并核验；同一有效对象重复登记返回原ID，Sight生成新登记ID，不接受自报裸ID代替真实对象。容器重建/内核重启需重新核验。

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

### 4.1 Kubernetes 无额外 cgroupfs 挂载的目标登记

当 sidecar 无法打开业务 cgroup 目录时，可使用 `register_observed_cgroup_target`。此模式支持同一可信 Pod 和文件视图内互不重叠的 `v1_memory` 业务容器根，每个根独立登记且最多有一份活动策略。Sight 与目标须处在同一内核、同一 Pod 的直接子 cgroup 中，支持 `pod<UUID>` 父目录和 containerd 的完整实例 ID 命名。不要求新增 cgroupfs 挂载、共享 PID namespace 或传递 cgroup 目录 FD。非 Kubernetes 部署及 `v2_unified` 仍使用目录对象登记；原有登记和 PID 接口不变。

**调用位置：**沿用 §2 的私有 enforcer Unix Socket（默认 `/run/agentsight/enforcer.sock`，由 `AGENTSIGHT_ENFORCER_SOCKET` 配置），外层 `protocol_version` 为 `5`，`command.command` 为 `cgroup`，不传 `command.params.version`。新操作名放在 `command.params.operation.command`，参数放在 `command.params.operation.params`。不新增 HTTP 路由；实际发送为一行 JSON 加换行。

此模式的完整请求如下；缺少可信核验时，格式合法的请求也只返回 `target_identity_unavailable`：

```text
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000001",
  "command": {
    "command": "cgroup",
    "params": {
      "operation": {
        "command": "register_observed_cgroup_target",
        "params": {
          "kernel_boot_id": "00000000-0000-4000-8000-000000000020",
          "hierarchy": "v1_memory",
          "cgroup_id": "12345678901234567",
          "root_level": 4,
          "additional_attributes": {
            "kubernetes": {
              "pod_uid": "00000000-0000-4000-8000-000000000030",
              "container_id": "containerd://0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
            }
          }
        }
      }
    }
  }
}
```

| 字段 | JSON 类型与取值 |
| --- | --- |
| `kernel_boot_id` | 非零 UUID 字符串，目标所在内核的启动 ID |
| `hierarchy` | 字符串；此模式支持 `v1_memory`，不支持 `v2_unified` |
| `cgroup_id` | 目标根的非零 `u64`，用无前导零的十进制字符串；不传 JSON 数字或 Pod 父根 ID |
| `root_level` | 整数 `1–4095`；与 `cgroup_id` 在同一次观测中取得，不用路径层数推算 |
| `additional_attributes.kubernetes.pod_uid` | Kubernetes 无挂载登记必填，非零 UUID；不用 Pod 名称替代 |
| `additional_attributes.kubernetes.container_id` | Kubernetes 无挂载登记必填，`containerd://` 加完整实例 ID；不传短 ID |
| `additional_attributes.kubernetes.container_name` | 仅具名多卷视图需要，由可信调用方根据实际 Pod 状态独立确认；回包不包含此字段 |

前四个字段是通用必填字段。此登记模式缺少 Kubernetes 扩展属性时返回 `invalid_request`，不降级为目录登记。具名视图缺少容器名时，Sight 在登记前返回 `container_name_required`；可信调用方重新确认同一实例后，可补上已验证的容器名重试一次。错误容器名或 Pod UID 会被拒绝。扩展属性仅用于登记和实例核验，内核执行不读取这些字段。

**回包及策略：**可信核验成功后，沿用 §4 的成功封装：`result.Ok.response` 为 `cgroup`，`result.Ok.data.response` 为 `registered`。载荷 `result.Ok.data.data` 返回核验后的通用字段及部署属性，以及 Sight 分配的 `registration_id`、`include_descendants: true` 和非零 `file_view_generation`。绑定状态的 `target` 使用同一目标结构；旧目录登记和旧绑定回包不变。同一仍有效实例重试返回原登记 ID，容器换代必须重新登记。调用方核对回包后，用 `registration_id` 调 §5 的 `apply_cgroup_file_policy`，不重复传目标字段；普通读写显式传 `coverage_mode: "file_syscalls"`。只有查询或提交回包确认实例、策略、模式和代际匹配，且 `state: "enforced"`、`coverage_ready: true`，才标记防护生效。

**身份与换代：**调用方在探针观测前后复核具名 Pod 的 UID 和容器实例；观测不完整或发现换代时不发送。Sight 必须可信核验同内核、同层级的实际业务根及其存活状态，并在激活策略时保证不会绑定到已换代对象；不能仅凭这些字段或 Kubernetes 状态激活。无法可信确认返回 `target_identity_unavailable`，确认目标已换代返回 `target_stale`，不提交新策略。容器重建且新实例具有不同的、经核验且不重叠的根时，可先登记新根并确认新策略生效，再按 §7 用旧 `registration_id`、`binding_id`、`expected_generation` 精确解绑并释放旧登记。旧解绑或释放失败不阻塞新根登记和策略下发，也不会撤销新策略；调用方需继续对账和重试旧清理。最多保留八个根槽位（含历史根），释放登记不立即回收槽位；容量不足仍返回 `capacity_exceeded`。watch 断线或调用方重启时，先重新查询具名 Pod 并核对已有绑定。提交超时先对账，不视为未提交。

**部署侧配置：**在 `AGENTSIGHT_CGROUP_CONFIG` 指定的私有文件中保留 `version: 1` 和 `trusted_uid`，用 `observed_kubernetes` 对象替代 `targets`，两者不得混用。`observed_kubernetes` 包含 `pod_uid`（部署侧可信 Pod UID）、`view`（共享业务文件视图在 Sight 中的绝对路径）、`file_view_generation`（非零整数）。不接受请求指定文件视图，不支持该模式的 `pin_directory` 或整个 sidecar 重启恢复。检查、提交前复核和查询都在 Sight 内完成；探针最多检查 64 个直接子 cgroup，遍历不完整、目标归属无法核验或对象已换代时拒绝。已有规则不按 Kubernetes 字符串拦截。

**多卷文件视图：**可信部署可用 `views` 替代 `view`，并提供 `workload_mounts` 和二选一的目标选择字段：`container_name`（同一 Pod 内的固定业务容器名，允许换代）或 `container_id`（只授权指定实例）。`workload_mounts` 列出业务容器除 `/` 外的实际挂载边界，包括未镜像的挂载。每个 `views` 条目包含业务挂载路径 `business_path`、Sight 侧绝对挂载路径 `local_path`，以及可信部署从业务侧实际使用的卷根独立取得的 `device`（`st_dev`）和 `inode`（`st_ino`）。两端必须挂载同一卷及同一实际子路径；Sight 检查本地根对象与工作负载对象身份一致，且是独立的只读挂载点。策略请求仍只填写业务绝对路径，不填写 sidecar 路径或 FD。

具名配置要求部署侧与容器运行时保证同一 Pod、同一业务容器名在整个 FileView 生命周期内实际卷根、子路径和挂载拓扑不变。受信调用方必须通过可信 Pod 状态确认容器名与目标实例的关联，Sight 不从容器名推导 cgroup 或反向推导挂载。仅该容器实例换代时，SecCore 重新登记新实例和根 cgroup，再下发策略；Sight 持有者和 `file_view_generation` 不变。若实际挂载变更，部署侧应重建 Pod 并完整部署防护；旧视图不跨 Pod 复用。

一份 Binding 可以包含分属多个挂载的目标。Sight 对每个目标在全部业务挂载中按路径组件选择最长前缀；若选中的挂载没有视图，或目录树下还有独立挂载，拒绝整个新策略并保留旧策略。单个目录树不会跨挂载；镜像不可见的文件不会回退到任何本地同名路径。不支持多卷视图的热更换。回退时恢复已有的单 `view` 配置并重启持有者；持有者重启后重新登记并应用策略，不假定旧 Binding 自动恢复。

**验收边界：**本地 Linux 5.10 cgroup v1 在隐藏 Sight 的 cgroupfs、隔离 PID namespace 的条件下，经实际 UDS 登记并验证了业务根及后代读、写、删真实拒绝、非目标放行、目标销毁与重新登记。启动时验证 BPF LSM 的 `file_open` 回调实际触发；这项检查不是 ACS 实机防护验收。`target_registration: true` 仍不区分登记模式；旧服务拒绝新操作或可信核验不可用时，报告不可用，不自动回退到旧登记或 PID 接口。

## 5. 下发或更新文件策略

该命令用于首次应用和完整替换，包含全部目标和排除项，不是增量补丁。首次expected_generation=0，成功后generation=1；更新保持同policy_id、使用新binding_id及revision，携带最新代际，成功后加1。不同逻辑policy_id不能同时活动。新版本成功前旧版本保留；成功后旧版本为superseded，记录superseded_by_binding_id，迟到的旧detach只确认旧终态，不删除新版本。代际在登记内单调递增，不因更换Binding重置。

提交前核验身份、文件视图和请求操作，完整准备后切换单个有效记录，失败保旧。支持显式file_syscalls普通读写，以及文件/同挂载目录仅删除；full含read/ordinary_write或不支持拓扑时整份拒绝，不丢弃不支持的位。exact_file无排除项，directory_tree支持精确名称及已有子树排除。防护针对提交后经过LSM的新授权；提交前已授权的在途操作不会被撤回。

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

| 字段 | JSON类型及校验 |
| --- | --- |
| `registration_id` / `binding_id` | string，非零 UUID，必填 |
| `policy_id` / `policy_revision` | string，必填，去空白后非空，≤256 字节，无控制字符；不比较版本大小。新cgroup请求不接受agent_id |
| `file_view_generation` | 可选非零u64，填写时校验，省略由可信提供者取得，实际值在target中返回 |
| `expected_generation` | integer，必填，u32：`0..=4294967295`；除相同成功请求的幂等重试外，必须匹配登记的最新代际 |
| `coverage_mode` | string，schema可省略但当前普通读写必须显式发送file_syscalls；省略为full，full含读写拒绝，未知值拒绝；不是PID/cgroup后端选择 |
| `policy_mode` | string，必填，固定 `enforce` |
| `file_protection_policy.version` | integer，必填，固定 1 |
| `file_protection_policy.topology_mode` | string，必填，固定 `static_at_apply` |
| `file_protection_policy.targets` | array，必填，1–64 项 |
| 每项 `path` | string，必填，绝对业务路径，≤4096 字节，无控制字符；Sight 在该登记的可信业务视图中解析，不使用 sidecar 同名路径替代 |
| 每项 `kind` | string，必填，`exact_file` 或 `directory_tree`；类型合法不等于执行支持 |
| 每项 `protections` | object，`delete`、`ordinary_write` 必填 boolean，`read` 可省略（默认 false）；至少一项为 true |
| 每项 `exclusions` | array，必填，0–64 项；无排除项时发送 `[]` |
| 排除项 `path` / `kind` | path 同上；kind 固定为 `exact_entry` 或 `directory_subtree`，均必填 |

普通读写联调：在上面的params中显式加`"coverage_mode":"file_syscalls"`，把protections改为`{"read":true,"ordinary_write":true,"delete":false}`。对应的cgroup.read/cgroup.write须为true，cgroup.coverage_modes须包含file_syscalls。覆盖普通文件open、read/pread/readv、write/pwrite/writev、追加、O_TRUNC及truncate/ftruncate，包括策略安装前已打开的FD；目录枚举和无关属性操作不按内容读写拒绝。新建目录中的普通文件按运行时边界判断。旧服务端不认识新字段时拒绝，不能回退成另一种模式。

**省略coverage_mode的行为：**服务按full处理。策略中任一目标包含read=true或ordinary_write=true，当前整份请求返回unsupported_environment，不提交新规则、不增加generation，已有策略保留；即使同一请求还包含delete=true，也不会只执行删除部分。全部目标仅禁止删除时可省略该字段，但仍须满足对象、拓扑和能力校验。普通读写调用必须显式发送`"coverage_mode":"file_syscalls"`，服务不会根据protections自动选择此模式。本文仅说明现有行为，不修改服务端默认值。

file_syscalls不承诺已有内存映射、全部异步入口、提交前已授权的在途操作；对应gaps在状态中返回。内核可能同时限制部分新映射入口，但不等于完整映射保证。

`protections` 中 true 表示禁止对应操作，不是授予权限。`ordinary_write` 不代表所有内容修改方式都能覆盖。未知字段（包括 `policy_dsl`、`root_pid`、`file_resolution`、`fd_index`）拒绝解析。

文件解析由 Sight 对接可信视图/对象提供者完成，控制请求保持“根登记 ID + 业务策略”。拿不到对象返回 `file_view_unavailable`；只有 root FD 不能绕过私有目录权限。不要求 调用方在 JSON 中传 FD、也不要求客户因此增加挂载或 chmod。共享卷与可信 FD 通道是执行适配的候选输入，不是控制请求字段；底层输入不足必须返回缺口。

仅删除目录按directory_tree_delete_protection判断，不因完整读写directory_tree=false一律拒绝。动态目录规则不退化为静态文件枚举。精确名称排除绑定父目录真实身份和名称，可覆盖该名称的新inode，但不豁免同inode别名或目录后代；directory_subtree要求已有同挂载目录FD，跨挂载、符号链接、未知父目录等明确拒绝。两种 kind 的业务语义须与已有结构化文件策略保持一致，范围/排除项/挂载无法确定时整份拒绝，不缩小策略。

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
      "audit_ready": true,
      "gaps": ["audit_query_bounded"]
    }
  }}}
}
```

状态增加coverage_mode：file_syscalls请求必须返回同值；旧full响应可省略，省略按full解释。除此之外，状态字段全部必填；target 必须回传完整登记，绑定 ID、策略 ID/revision 和代际必须对应本请求。普通更新仍返回 binding，代际在成功提交后才推进。审计不可用单独报告，不改变已确认的内核拦截；只有审计缺口不能把整个防护伪报为失败或要求解绑。

| state | policy_committed | coverage_ready | 含义与客户端处理 |
| --- | --- | --- | --- |
| `registered` | false | false | 预留状态类型；仅注册返回 registered target，不创建可查询的假 binding |
| `enforced` | true | true | 请求范围内的持续执行已确认，调用方可标记保护生效 |
| `committed_partial` | true | false | 恢复/对账发现只有部分保证，不能作为普通 apply 成功验收 |
| `degraded` | 以实际核验为准 | false | 已有保护保证下降；保留能维持的内核策略并告警，不自动撤销 |
| `detached` | false | false | 已确认撤销根及全部后代上的该绑定 |

coverage_ready 表示本次所需文件范围与执行入口已经核验，不表示任意系统调用全覆盖。audit_ready=false 时 gaps 必须包含审计缺口。身份复核失败、迁出范围或恢复保证下降返回真实 degraded/committed_partial 状态；不能保留旧 enforced 旗标欺骗调用方。

能力查询的读取路径为 `result.Ok.data.data`；分别校验 `result.Ok.response=cgroup` 与 `result.Ok.data.response=capabilities`。

| 能力字段 | 类型 | 目标语义，运行时据实填写 |
| --- | --- | --- |
| `cgroup` | object | 操作能力及读写覆盖范围，字段定义见§1.3；无version字段 |
| `hierarchies` | array of string | `v1_memory` / `v2_unified`；未接通则 `[]`，不能在同执行实例混用 |
| `target_registration` / `file_resolution` | boolean | 是否能核验受信目标及解析相应业务文件对象 |
| `kernel_enforcement` / `include_descendants` | boolean | 内核拒绝是否联通，并自动涵盖已有与后续子 cgroup |
| `exact_file_delete_protection` | boolean，缺省false | 受信精确文件的提交后删除授权可拒绝 |
| `directory_tree_delete_protection` | boolean，缺省false | 同挂载目录删除、新目录项、精确名称及已有子树排除，不隐含目录读写/动态挂载 |
| `directory_tree` | boolean | 是否支持完整目录树、新文件、排除项和视图校验 |
| `pinned_restart_recovery` | boolean | 完整退出恢复保证；当前false，不能由局部pin或进程重启推导为true |
| `enforcer_restart_recovery` | boolean，缺省false | Sight持有进程存活时，enforcer工作进程重启保留原执行核心与登记；不代表整个sidecar恢复 |
| `audit_ready` | boolean | 拒绝审计通道当前正常，独立于执行；内核丢失/格式或版本关联失败时false，不代表永久或无丢失存档 |
| `gaps` | array of string | 缺少或不支持的能力原因；为空表示此能力查询没有已知缺口 |

本期不冻结业务，只覆盖工作进程重启。仅删除apply需目标/文件/内核/后代、exact_file_delete_protection和enforcer_restart_recovery；含读写要求必须按coverage_mode核验对应能力；file_syscalls只对声明的普通调用范围标READY，full缺能力时仍拒绝，不能只凭恢复字段标READY。仅删除目录需directory_tree_delete_protection；审计按业务要求核验，整个sidecar恢复仍不支持。服务端独立校验。

持续语义：控制断连不解绑；Sight持有进程保存唯一执行核心，监督enforcer工作进程，经私有socketpair转发请求。工作进程重启保留登记/终态；持有进程、整个sidecar或内核退出不在本期恢复范围，不另起空执行器冒充恢复。文件视图未知时拒绝apply；full读写的映射准入不完整时拒绝。file_syscalls不提供映射保证，也不把无锁扫描当作安全证明。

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
      "audit_ready": true,
      "gaps": ["audit_query_bounded"]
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

响应丢失时，调用方使用稳定 registration_id/binding_id 查询或重试相同请求；request_id 只用于关联，不是唯一幂等键。超时不能视为未提交，不自动先解绑。commit_indeterminate 时先 get_binding/对账，确认实际代际后再处理；不能用新 ID 盲目重复提交。

容器重建：调用方注册新实例并应用策略，驱动旧实例明确解绑/释放。生命周期结束必须核实实际任务和沙箱，不只看 Kubernetes 对象消失。根内新增子 cgroup 不需请求；迁出根或其他服务代执行不在该根范围内，不能自动扩大绑定到整个 Pod。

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

| 当前code | 触发条件与服务端效果 | 调用方处理 |
| --- | --- | --- |
| `invalid_frame` / `invalid_request` | 编解码或格式校验失败，未执行 | 修正编码/参数；帧错误 request_id 可为全零 |
| `unauthorized` | 对端或目标归属无权访问，未执行 | 核实部署身份，不能自动放宽权限 |
| `unsupported_environment` | 所需内核/持续执行适配未就绪，未提交 | 展示阻塞，不自动无限重试 |
| `unsupported_policy` | 策略 kind/操作/拓扑不支持，未提交 | 按能力调整请求，不能静默缩小范围 |
| `target_identity_unavailable` / `target_stale` | 无可信对象、boot/ID/实例不匹配或对象销毁，未提交 | 调用方核实身份或登记新实例 |
| `registration_conflict` / `scope_overlap` | 可信配置替换已保留的实例/视图/授权，或父子/重复根冲突，保留原状态 | 修正配置或范围，不先解绑 |
| `file_view_unavailable` / `invalid_file_object` | 文件视图不可用、对象类型不符或读取失败，未提交 | 补齐可信输入，不用sidecar同名路径替代 |
| `binding_conflict` / `generation_conflict` | 内容/归属冲突或陈旧更新/解绑，保留旧策略 | 查询当前绑定，不能覆盖新状态 |
| `capacity_exceeded` | 登记、规则、引用、元数据或请求容量不足，未提交 | 调整容量/范围，不静默驱逐其他策略 |
| `not_found` | 授权范围内没有该登记/绑定 | 按稳定 ID 对账，不装作成功 |
| `internal_error` | 确认提交前失败，原状态保留 | 有界重试；先查询已有绑定 |
| `commit_indeterminate` | 无法确定切换/持久化结果，不声称成功或未提交 | 必须查询/对账，不自动解绑 |

确定的 Err（除 commit_indeterminate）不得增加 generation 或改写有效策略。错误消息不能泄露未授权目标的路径/身份。

连接失败、EOF、超时属于传输错误，不一定有 JSON 响应。未知code或响应类型应报告不兼容，不能默认成功。

## 9. 当前实现状态与双方同步开发验收

本版为feature/sight/cgroup-file-guard分支的普通拦截交付，使用本文无子协议编号的cgroup结构，不代表完整读写准入或正式ACS发布。

### 拒绝审计查询与容量

本版已接通内核拒绝事件→Sight版本关联→原生UDS查询。operation为`{"command":"get_cgroup_audit","params":{"after_sequence":0,"limit":64}}`，成功内部response为audit，载荷包含events、next_sequence、oldest_sequence、history_lost、kernel_dropped、malformed_events。读取后以next_sequence续读；空页保持游标，超前游标返回invalid_request，不能把响应超时当未发生事件。

events逐项回传sequence、registration_id、binding_id、policy_id、policy_revision、generation、timestamp_ns（monotonic十进制字符串）、cgroup_id（十进制字符串）、inode（十进制字符串）、device、object_generation、kernel_pid/kernel_tid、operation（read=1/write=2/delete=4组合）、error（本版EPERM=1）、parent_identity。新目录项无inode时parent_identity=true表示父目录对象。事件由内核真实拒绝生成，包含旧版本，不从调用请求伪造；不记录文件内容或不可信路径字符串。kernel_pid/kernel_tid是内核初始PID namespace编号，不作为跨容器认证依据。

内核ring为16KiB，Sight保留最近128项，每次消费最多128项，每页最多64项。history_lost表示游标落在已淘汰历史前；kernel_dropped或malformed_events非零时audit_ready=false，但不撤销文件规则或改generation。授权与控制通道相同，worker重启保留缓存/游标；整个持有者退出不保证审计历史。audit_query_bounded明确本版只做有界拒绝记录，不记录所有允许访问或自动永久存档。需要持久审计时调用方主动分页保存并监测缺口，不能只看audit_ready；要求无丢失完整历史的场景本版不满足。

### 已实现功能与能力边界

已实现：file_syscalls普通读写、已有FD和截断；精确文件/同挂载目录删除与排除；单Binding原子更新、失败保旧和旧解绑隔离；查询/解绑/释放；配置驱动的容器重建登记；持有者存活时worker重启保留；有界拒绝审计。

| 未实现或限制 | 当前行为 |
| --- | --- |
| 完整读写安全准入 | cgroup.coverage_modes不包含full，full读写请求拒绝；已有映射仍可能直接访问 |
| 其他文件入口/此前已授权操作 | 全部异步、未列出的ioctl/特殊文件系统操作不保证覆盖；已授权操作、已读数据及已完成修改不能追回 |
| 整个持有者/sidecar退出连续性 | 不保证持续防护或恢复；pin不能代替完整对象和状态恢复 |
| 任意文件拓扑 | 跨挂载、符号链接、特殊文件及目录既有硬链接拒绝；精确对象被替换或身份变化后须重新apply，不自动跟踪；文件祖先最多64层，超深/未知身份保守拒绝 |
| 自动安全回收/无限更新 | 8根含历史根、256条Binding记录；规则/边界和持有引用各4096，历史代际计入，策略元数据512KiB，满容量拒绝 |
| 保护范围以外 | 迁出根、外部服务代执行及同进程多Session不自动覆盖；业务不能访问或篡改控制资源 |
| 审计和性能保证 | 有界拒绝记录，不包含全部允许访问或永久无丢失存档；不承诺零开销或未验证的生产性能 |

### 容器重建与部署

容器重建问题已修复：可信接入方原子更新同路径私有配置，再登记新cgroup身份，无需重启Sight。配置错误保持旧防护，已释放ID不复活；只有裸新ID、没有可信对象时仍拒绝。

使用现有UDS及外层protocol_version=5，cgroup只传operation。AGENTSIGHT_CGROUP_CONFIG启用Sight持有者及enforcer worker，不启动serve，不冻结业务，不要求主容器增加权限。Sight需要BPF/PERFMON、可用BPF-LSM/BTF及经部署验证足够的memlock。以上功能已在本机Linux5.10 v1/v2验证，ACS部署需独立验收。旧pins缺当前map/钩子或ABI不符时拒绝接管，不自动清场。

原生接线配置：version=1、trusted_uid、targets（每项target为可信发现链路的完整内部CgroupTarget，directory/view为部署侧可访问的绝对路径），可选pin_directory。配置必须是本进程拥有、无其他用户权限、单链接普通文件，最大32KiB；目标最多八项。pin_directory必须是部署侧准备的私有空bpffs目录，不自动挂载/清理；本期进程级持有不要求调用方长期保留FD。默认仅删除及显式file_syscalls普通读写apply已接通；full读写所需的完整无冻结准入缺失时仍明确拒绝。新增inode_setattr只检查内容尺寸，不拒绝无关属性；旧pins缺少新钩子时拒绝接管，不清场。

从 `src/agentsight/` 执行接口测试，无需 BPF 加载权限：

```bash
cargo test -p agentsight-enforcer -p agentsight-enforcement-protocol --test cgroup_control --locked --offline
```

Rust 客户端使用 `EnforcementClient::cgroup_capabilities()` 和 `cgroup(CgroupRequest::new(operation))`。协议类型位于 `crates/enforcement-protocol/src/cgroup_control.rs`；服务分发位于 `crates/agentsight-enforcer/src/service.rs`，真实 UDS 测试位于 `crates/agentsight-enforcer/tests/cgroup_control.rs`。其他语言按相同 JSON 和错误格式开发，不需要使用 Rust。
