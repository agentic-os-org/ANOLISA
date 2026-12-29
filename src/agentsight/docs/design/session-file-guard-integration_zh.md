# Session 文件防护：单 Runtime 联调接口

> 本文描述源码构建可选的 Session 文件防护能力，供 ActPlane 和 AW 联调使用。它基于已合入的 [cgroup 文件防护](https://github.com/agentic-os-org/ANOLISA/pull/14377) 和 [PID 树策略](https://github.com/agentic-os-org/ANOLISA/pull/14892)，默认构建不启用。

**本接口仅用于单 Runtime 部署：每个 Agent 业务容器根 cgroup 的 `registration_id` 只绑定一次 Runtime 进程生命周期。** 一个 Runtime 可以承载多个 Session；普通 Shell 后代继承会话身份，不另登记。Sight 拒绝在同一登记下换绑另一个 Runtime，即使旧 Runtime 已退出。Runtime 重启须使用新的业务 cgroup 登记并重新交付 FD；本版不支持在原 cgroup 内重启后沿用旧登记，也不支持热切换进程。

Session 使用 #14377 的无挂载 cgroup 登记和文件视图。#14892 的独立 PID 树策略与它共存，用于原有 PID 路径；不把 PID 树 ID 当作会话身份，也不自动把 Session 授权绑定到 PID 树。

**启用条件。** 仅在 holder 上设置 `AGENTSIGHT_SESSION_ENABLED=1` 或 `true`，并同时提供 `AGENTSIGHT_CGROUP_CONFIG` 和 `AGENTSIGHT_SESSION_CONFIG`。旧版联调环境也要补上开关。未设置、空值、`0` 或 `false` 表示关闭，此时只注入 Session 配置路径或预连接 FD 不会启用会话防护。其他非空值无效。显式开启后缺少构建特性或必要配置时启动失败，禁止回退到仅提供 PID 防护的服务。

**主干 AW 自动登记。** 使用专用 AW Service 的 SDK 应用可按[自动登记流程](#自动登记)对接。SecCore 只需登记业务 cgroup 和下发策略。ActPlane 自行生成 `instance_key`，无需第三方准备进程证明或调用 `register_instance`。显式证明模式继续兼容。

## 一个容器基线，多份会话授权

**有策略的会话分别下发，不需要创建多个容器 Binding。** 同一 Runtime 的 A、B 共用一个进程和一张线程表。SecCore 对需要策略的会话分别调用 `session.apply`，使用同一个 `registration_id`；每份策略有自己的 `authorization_id`、版本和期限。无策略的会话不需要下发空黑名单。

| 层级 | 当前接口及下发粒度 |
| --- | --- |
| 容器基线 | 沿用[容器防护接口](cgroup-file-protection-interface_zh.md)的 `apply_cgroup_file_policy`，每个已登记 cgroup 只允许一个活动容器 Binding。新增会话不替换基线，不用旧 PID 接口下发会话策略。 |
| 会话策略 | `session.apply` 一次只提交一个会话的完整黑名单，各会话独立更新、查询、撤销和过期。不接收 `grants`，不按会话自动隔离私有目录。 |
| 执行线程 | AW 只标记实际执行者。Sight 从已核验的进程实例选表，用表中的会话身份查规则。没有跨组件 Slot，也无需逐线程下发策略。会话授权不能放宽已生效的容器基线。 |

## 对接职责

| 参与方 | 对接职责 |
| --- | --- |
| SecCore | 按容器登记和会话身份下发、更新、查询及撤销策略。不参与线程表 FD 交付。 |
| Sight Enforcer | 核验目标与文件视图，创建并持有标记表，安装和执行策略，记录拒绝事件。 |
| AW | 按实际执行线程写入、恢复或清除标记。不写权限表，不从 `session.start/end` 自行授权或撤权。 |

AW 写标时使用与 SecCore 下发一致的会话标识原值；该标识只用于会话归属，不作为 FD 交付通道的鉴权凭证。Python 和 Node.js Runtime 的直连流程见下文。

## SecCore：控制面接口

沿用现有 Unix Stream socket，每连接一条以换行结束的 UTF-8 JSON 请求和一条响应，最大帧 1 MiB。外层 `protocol_version=5`；`cgroup` 参数没有内层 `version`。示例查询：

```json
{"protocol_version":5,"request_id":"00000000-0000-4000-8000-000000000001","command":{"command":"cgroup","params":{"operation":{"command":"session","params":{"command":"get_capabilities"}}}}}
```

响应校验 `request_id`、`result.Ok.response == "cgroup"`、`result.Ok.data.response == "session"`，再读取 `result.Ok.data.data` 内的 `{response,data}`。失败读 `result.Err.code/message`，不解析诊断文字。默认未启用时返回 `file_syscalls=false`、`shell_inheritance=false`，不能回退旧 PID 接口。启用后的能力位也不替代实例或授权回执。

| 会话操作 | `params` | 内层结果 |
| --- | --- | --- |
| `get_capabilities` | 省略 | `capabilities`：`carrier_abi`、`file_syscalls`、`shell_inheritance`、`gaps` |
| `register_instance`（仅显式证明模式） | `registration_id`、`instance_key` | `instance`：`registration_id`、`instance_key`、`carrier_abi`、`coverage_ready` |
| `apply` | 见下表 | `policy`：`request`、`deadline_ns`（有限期限为十进制字符串，随实例有效为 `null`）、`state`、`policy_committed`、`coverage_ready`、`gaps` |
| `get` | `authorization_id` | `policy` |
| `list` | `registration_id` | `policies`：该登记所绑定 Runtime 的授权记录，包括终态 |
| `revoke` | `authorization_id`、`expected_version` | `policy`：Sight 从授权记录找实例，成功时 `state=revoked` |
| `get_audit` | `after_sequence`（首轮为 0）、`limit`（1–64） | `audit`：拒绝事件、`next_sequence`、`oldest_sequence`、`history_lost`、`kernel_errors`、`read_errors`、`audit_ready`；历史有界 |

| `apply` 字段 | 当前候选约定 |
| --- | --- |
| `registration_id` | 单 Runtime 下发使用 `register_observed_cgroup_target` 返回的业务容器登记 UUID。Sight 查找该登记绑定的唯一 Runtime；不是 Pod UID、ECI/ECS 实例 ID，也不是裸 cgroup ID。 |
| `session_key` | 全新会话生命周期使用的唯一键，AW 与 SecCore 使用相同的 UTF-8 原值。拒绝纯空白、控制字符或超过 256 字节的值。 |
| `authorization_id` | 同一实例、同一会话键的稳定非零 UUID。撤销后不能重用键或授权 ID；同名重建用新键和新授权 ID。 |
| `expected_version`、`security_version` | 非负整数；首次期望版本为 0，新版本必须大于期望版本；更新的期望值匹配最后一次对账的版本。 |
| `lifetime`、`valid_until_ms` | 默认 `lifetime=deadline`，须传未来的 Unix 毫秒绝对期限；只有显式 `lifetime=instance` 才可省略期限，且不能同时传截止时间。相同请求重试不续期。 |
| `coverage_mode` | 只接受显式 `file_syscalls`，不自动降级 `full`。 |
| `file_protection_policy` | 可选，复用容器的 `version`、`topology_mode`、`targets` 结构，按会话禁止读、普通写或删除。`exact_file` 定位已核验的文件对象，`directory_tree` 支持例外。一次 Apply 完整替换黑名单；省略此字段或传 `targets: []` 都表示空黑名单。 |

**此分支只支持纯黑名单。** 有效标记的会话在受管目录内，任一层命中禁止规则即拒绝；未命中仍须通过 Linux 原有权限。未标记、标记异常、Runtime 生命周期失效，以及已经记录的策略安装失败、撤销或过期，都不按无策略放行。受管目录不是按会话划分的私有目录。旧版携带 `grants` 的请求会被拒绝。

`session.apply` 和 `session.list` 只用 `registration_id` 定位目标，不接受旧的 Runtime ID 字段。登记和策略回执也不返回 Runtime ID。审计事件用 `registration_id` 标识所属容器登记，无法关联时为 `null`。SecCore 无须保存或解析 Sight 的内部进程标识。

SecCore 不需要计算授权摘要；Sight 返回完整 `request` 供对账。重试须携带同一份请求。同一版本的授权内容发生变化时，Sight 拒绝覆盖。控制 socket 仅对可信控制端开放，授权 ID 不用于鉴权。

### 无策略会话与首次提交

Runtime 登记且 FD 交付确认后，有效会话标记查不到策略记录时，仅受 Cgroup 基线和 Linux 权限约束。不调用 `admit_unconfigured`，也不用下发空黑名单或预留策略版本。SecCore 只在确有策略要提交时调用 `session.apply`；新会话首次提交仍传 `expected_version=0`。

Session 黑名单以 Sight 在内核成功提交为生效点。SecCore 已配置但还没送达的第一份策略，此时不会限制访问；若业务必须在策略生效后才执行，应等 `state=enforced`、`policy_committed=true`、`coverage_ready=true`。Sight 进入安装阶段时先写入阻断状态；失败后该记录继续拒绝，不能当成无策略。协议或版本校验拒绝的请求不进入安装阶段。若容量耗尽或无法写入阻断记录，Sight 会尝试关闭该 Runtime 的无记录放行，不移除已有策略；关闭结果不确定时返回 `commit_indeterminate`，不要继续派发受影响的任务。

### A、B 两个会话如何下发

1. **不挂载 cgroupfs，也不传递 cgroup 目录 FD。** 部署侧给 Sight 配置可信 Pod 和业务文件视图（`observed_kubernetes`），SecCore 用 `register_observed_cgroup_target` 登记同一 Pod 内的 cgroup v1 memory 容器根。按需要安装一份容器基线，保留返回的 `registration_id` 供下发会话策略使用。目标身份须由 Sight 在内核核验；核验失败不回退目录登记。业务文件视图独立于 cgroupfs，仍须由部署侧提供。

   自动模式下，等待 AW 接入，使用 `registration_id` 和业务 `session_key` 调用 `session.apply`。显式证明模式下，先用 `register_instance` 登记 Runtime，交付后以相同参数查询实例就绪状态。两种模式均需要 Runtime 在映射后访问一次受管范围外的普通文件，供内核观察实例。每次下发时 Sight 复核容器登记，拒绝已释放或已换代的目标。
2. SecCore 为 A 下发禁止规则；B 无策略时可不下发。下面的 B 请求仅演示如何显式提交空黑名单。示例假设 `/workspaces/a` 和 `/workspaces/b` 均已在可信实例配置中纳管，目录与实例 ID 都是示例值。发送时每条请求压成一行并以换行结束；示例的固定期限不是部署建议。

A：策略随实例有效，禁止读 `/workspaces/a/private.txt`；其他访问不新增会话限制。

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000002",
  "command": {"command": "cgroup", "params": {"operation": {"command": "session", "params": {
    "command": "apply", "params": {
      "registration_id": "00000000-0000-4000-8000-000000000010",
      "session_key": "example-session-a",
      "authorization_id": "00000000-0000-4000-8000-000000000011",
      "expected_version": 0,
      "security_version": 1,
      "lifetime": "instance",
      "coverage_mode": "file_syscalls",
      "file_protection_policy": {
        "version": 1,
        "topology_mode": "static_at_apply",
        "targets": [{
          "path": "/workspaces/a/private.txt",
          "kind": "exact_file",
          "protections": {"read": true, "ordinary_write": false, "delete": false},
          "exclusions": []
        }]
      }
    }
  }}}}
}
```

B：提交空黑名单，仍受容器基线和 Linux 权限约束。A 的禁止规则不影响 B。

```json
{
  "protocol_version": 5,
  "request_id": "00000000-0000-4000-8000-000000000003",
  "command": {"command": "cgroup", "params": {"operation": {"command": "session", "params": {
    "command": "apply", "params": {
      "registration_id": "00000000-0000-4000-8000-000000000010",
      "session_key": "example-session-b",
      "authorization_id": "00000000-0000-4000-8000-000000000012",
      "expected_version": 0,
      "security_version": 1,
      "valid_until_ms": 1893456000000,
      "coverage_mode": "file_syscalls"
    }
  }}}}
}
```

3. 对需要等待策略生效的会话，核对各自的 `policy` 回执：`state=enforced`、`policy_committed=true`、`coverage_ready=true`，且 `request` 与预期策略匹配。A 的成功回执不能证明 B 的策略已生效。B 无策略时，不需要等一个空策略的回执。
4. 更新 B 时沿用 B 的 `authorization_id`，把 `expected_version` 设为最后一次对账的版本，提交更高的 `security_version` 和 **B 的完整黑名单**，不是增量补丁。撤销 B 用 `session.revoke`，只传 B 的授权 ID 和当前版本；不调用 `detach_cgroup_file_policy`。后续 `session.list` 可按登记查看 A、B 的独立状态。

### SecCore 需要调整什么

- 容器基线继续走原接口；会话授权使用 `registration_id + session_key` 管理，不用容器 Binding 的版本替代会话版本。请先等待该登记上的 Runtime 就绪：没有绑定返回 `not_found`，未就绪不提交授权，已销毁或已释放的登记拒绝下发（`target_stale`）。另一个 Runtime 尝试使用同一登记会返回 `registration_conflict`，不会抢占旧绑定或选择最新进程。
- 超时、`commit_indeterminate` 或提交失败后先 `get` / `list`，不要另造授权 ID，也不要假定旧权限仍然有效。进入安装后失败时可推进已记录版本并保留 `blocked` 状态，避免该会话继续使用旧权限；不撤销其他会话。未撤权时提交完全相同的 `apply` 会查询当前状态；`revoked` 不可用更高版本复活，同名重建须用新 `session_key` 和新授权 ID。
- 对 `expired`、`degraded`、`blocked` 或 `revoked` 不发放执行许可。授权期限由内核检查，不依赖 SecCore 在线。父容器解除前先结束其依赖的会话；AW 不参与策略下发。

### 联调确认：接口复用、文件策略与权限回收

| 问题 | 首版约定 |
| --- | --- |
| 能否复用现有 Apply / Detach？ | 复用同一个 UDS、鉴权和按版本核对的做法。容器继续走 `apply_cgroup_file_policy` / `detach_cgroup_file_policy`，每个根仅一份活动 Binding；会话继续走 `session.apply` / `session.revoke`，不会替换容器 Binding，也不会影响其他会话。SecCore 可以在客户端统一封装，按对象类型分发。容器策略在新版本准备失败时保留旧策略；会话更新一旦使旧授权失效，后续安装失败也不会恢复旧权限。 |
| 能否复用现有文件策略？ | 复用规则结构、路径和对象核验。容器和当前会话的禁止规则叠加，任一层命中就拒绝。两层均未命中也不能绕过 Linux 自身权限。 |
| 如何让授权随实例有效？ | 显式传 `lifetime: instance`，不传截止时间。主动撤销与最后一个 Runtime 线程退出都会使授权失效，包括仍存活的后代。查询已销毁实例的授权返回 `revoked` 和 `session_instance_destroyed`，不接受重新授权；新实例须重新登记。未知状态不能当作已销毁。 |
| 清空后能否重新下发？ | **可以。** 用同一 `authorization_id` 提交更高版本和空黑名单，只清除会话级禁止，容器基线继续生效。后续可以再提交更高版本的完整黑名单，无需换表或重新标记。`session.revoke` 仍是终态；同名重建必须使用新 `session_key` 和新授权 ID。 |

目录例外仅抵消所属的 `directory_tree` 规则：`exact_entry` 匹配指定父目录中的名字，不放行该目录名下的后代；`directory_subtree` 匹配已核验的目录及其后代。其他规则的拒绝仍有效。目标和例外都必须在可信文件视图的已纳管目录内；不能跨挂载、跟随符号链接或跳过无法解析的规则。为避免移动对象改变判权结果，受影响的改名可能被拒绝，即使规则只禁止读。规则和授权共享同一版本及容量预算。

以 A 已生效的版本 1 为例：发送 `expected_version=1`、`security_version=2`，省略 `file_protection_policy` 或传空 `targets`，即可清除 A 的全部会话禁止规则。再发送 `expected_version=2`、`security_version=3` 和完整黑名单可重新限制访问。空黑名单返回 `enforced` 表示更新已生效，不意味着绕过容器基线或 Linux 权限。

更新同一个 `session_key` 的策略时，仍携带该键的排队任务和派生进程也会按新策略判定。如果旧任务不能恢复，应使用 `revoke` 并以新会话键重新下发。清空或终止不表示可回收记录、撤销已获准的在途操作或清除已读数据。

## AW：线程载体 ABI v3（候选）

**当前实现用于本地联调，不是生产交付方式。** 测试夹具设置 `AGENTSIGHT_SESSION_ENABLED=1`，经 `AGENTSIGHT_SESSION_CONFIG` 和 `AGENTSIGHT_SESSION_BOOTSTRAP_FD` 给 Sight 提供实例证明和预连接的私有 `AF_UNIX/SOCK_SEQPACKET` 通道。Sight 通过 `SCM_RIGHTS` 发送一个真实 Map FD 和 JSON `[3,1024,64,instance_status]`。夹具代接收方完成映射结果确认，并回传 `{registration_id,carrier_abi,map_id}`，不附带 FD。回执只确认交付，不代表 Session 策略已生效。下文的直连模式与这个预连接夹具互斥。普通策略控制 socket 不传 FD。

**Agent 容器不需要 eBPF 权限。** Sight 在有权限的一侧创建带 `BPF_F_MMAPABLE` 的 ARRAY。AW 核对登记与 ABI 后，用 `mmap(PROT_READ | PROT_WRITE, MAP_SHARED)` 映射 64 KiB，再用内存原子操作写标，无需调用 `bpf()`、读取 Map 的 `fdinfo` 或挂载 bpffs、cgroupfs。规则表、其他实例的标记表和策略控制 socket 不交给 Agent。交付的 FD 应设为 close-on-exec，映射成功后可关闭原 FD；不要把 FD 或映射交给普通任务。映射失败不得报告就绪，不以增加 Agent 权限作为回退。ABI v3 的身份编码与 v2 不兼容。

Map 有 1024 行，行长 64 字节，固定字段按本机字节序；当前候选实现仅启用 x86_64。用容器内 `gettid()` 取 `TID % 1024`，行号不是身份，必须用完整 `owner` 校验归属。两个不同实例即便本地线程号相同，也各写自己的表。

| 偏移 | 字段 | 语义 |
| ---: | --- | --- |
| 0 | `sequence: u64` | 0 未发布，奇数写入中，非零偶数发布完成。 |
| 8 | `owner: u64` | 容器本地 `TGID << 32 \| TID`。只认领空行；非本线程占有时拒绝进入工具。 |
| 16 | `identity_digest: [u8;32]` | 下述 SHA-256 原始字节，不是 hex 文本。 |
| 48 / 52 | `role: u32` / `state: u32` | 两者均为 1 才是有效工具标记，清空状态为 0。 |
| 56 | `reserved: u64` | 必须为 0。 |

编码：对 `agentsight/session-carrier/v3` 的 ASCII 字节、单个 `NUL`、任务原始 `session_key` 的 UTF-8 字节依次拼接，取 SHA-256。无需传渠道或代次；不要截断、规范化或在恢复旧任务时换成新键。

测试向量：`a` → `5dacff4e83e89fd25a28950a1d0264079d74fb55b466e48631571c805a7e0525`。

写入需要原子认领、按顺序发布奇数、写内容、发布偶数。Sight 仅接受前后相同的非零偶数且完整 owner 匹配的记录。退出或挂起时恢复外层标记，没有外层则先清空状态、再释放 owner；换线程必须在实际 I/O 前重新打标，恢复失败不继续执行。参考写表器 `tests/session_native_live.py` 用于联调，不是 AW 的生产实现。Shell 由 AW 标记实际创建线程、Sight 继承创建时的原身份；常驻服务代执行不属于该继承链。

## 本地复验

在 `src/agentsight` 下，使用支持并启用 BPF LSM 的 Linux 5.10 x86_64 测试机。测试驱动需要可创建合成 cgroup v1 和独立 PID 命名空间，以及加载 BPF 的权限；`session_holder_live.py` 通过 `libseccomp.so.2` 让模拟 Agent 在非 root、零有效能力且禁止 `bpf()` 的条件下接收和写入标记表。不在生产实例上运行。以下测试使用合成数据。前两条 Python 命令使用参考写表器。后两条分别调用主干 AW Python 和 Node.js SDK，测试驱动提供可信进程证明并模拟 SecCore 请求。

将 `AW_SDK` 设为[联调所用的上游版本](https://github.com/agentic-os-org/ANOLISA/tree/30ff87ab0c456c9159cfcc816769195bdf79e06c/src/aw/sdk)中 `src/aw/sdk` 的绝对路径。Node.js 测试需要 Node.js 22 和已构建的 `typescript/dist/tid-carrier.node`。非特权测试进程须能访问 SDK 和解释器的标准库。

```bash
export CARGO_TARGET_DIR="$PWD/../../target/session-validation"
cargo build --locked --offline -p agentsight-enforcer --bin agentsight-enforcer --example session_harness --no-default-features --features mock-backend,cgroup-session-guard
python3.11 crates/agentsight-enforcer/tests/session_native_live.py "$CARGO_TARGET_DIR/debug/examples/session_harness"
python3.11 crates/agentsight-enforcer/tests/session_holder_live.py "$CARGO_TARGET_DIR/debug/examples/session_harness" "$CARGO_TARGET_DIR/debug/agentsight-enforcer"
python3.11 crates/agentsight-enforcer/tests/session_holder_live.py "$CARGO_TARGET_DIR/debug/examples/session_harness" "$CARGO_TARGET_DIR/debug/agentsight-enforcer" --direct --aw-python-src "$AW_SDK/python/src"
python3.11 crates/agentsight-enforcer/tests/session_holder_live.py "$CARGO_TARGET_DIR/debug/examples/session_harness" "$CARGO_TARGET_DIR/debug/agentsight-enforcer" --direct --aw-node-module "$AW_SDK/typescript/dist/tid-carrier.mjs"
```

上述构建仅为独立的 PID 后端选择 `mock-backend`，容器和会话仍使用真实 BPF。若要同时启用 ActPlane PID 后端，将构建特性改为 `actplane,cgroup-session-guard`，给两条直连命令加 `--keep-securityfs`。此时务必在私有挂载命名空间使用独立的 bpffs 和 `/run`、全新的 `ACTPLANE_BPF_PIN_ROOT` 和 `ACTPLANE_PINNED_PROFILE=agent-file-guard`，避免触碰宿主已有的引擎和运行锁。

测试结束时输出结果 JSON 的本地路径；只有全部断言通过且进程以 0 退出才算通过。

## 验证结果与边界

- **已本地验证**：Linux 5.10 x86_64 / cgroup v1。在 Sight 持有进程不挂载 cgroupfs、模拟 Agent 为非 root 且 `bpf()` 被 seccomp 拒绝时，holder 夹具通过实际控制 socket 验证了目标登记、FD 交付、共享映射写标、A/B 同线程切换、容器基线优先、worker 更换后持续执行和审计、有效标记的无策略会话无需准入且仍受容器基线约束、首次安装失败仍拒绝、A/B 没有隐式目录隔离、用空黑名单清除会话级禁止但保留容器级禁止、用更高版本重新下发黑名单且不影响另一个会话、拒绝迟到的撤销请求、真正撤销后拒绝重授，以及父登记释放后拒绝新下发。本地还验证了精确文件的读、写、删除拒绝，目录例外不覆盖其他规则，受限制的文件不能通过改名移入例外子树；主线程先退出时其他线程仍可访问，最后一个线程退出后仍存活的后代失权，随后允许解除父范围。另用内核组件夹具回归同号线程、线程池、Shell 后代、漏标/半写及有限期限到期。
- **Linux 直连验证**。在 `5.10.134-19.2.an8.x86_64` 上，内核组件和预连接夹具分别通过 38 和 58 项检查。主干 AW Python SDK 通过 70 项直连检查，Node.js SDK 通过 29 项直连冒烟检查。两套直连测试均在 ActPlane PID 后端和模拟 PID 后端各跑一次。holder 均不挂载 cgroupfs，模拟 PID 后端还隐藏了 securityfs。两个 SDK 都在非特权、独立 PID 命名空间下接收真实 Map 并写标。测试覆盖同 UID 错误进程、连接方退出、错误登记、错误确认、重复领取、会话切换和文件判权。测试驱动提供可信身份并模拟 SecCore。
- **ACS 传输验证**。在 `5.10.134-18.0.15.lifsea8.x86_64` 的隔离 Pod 中保持 `shareProcessNamespace=false`，使用独立 C 探针。持有端有 BPF 和 PERFMON 能力、锁定内存限额为 64 KiB 时，`memfd` 交付成功，创建 BPF Map 返回 `EPERM`。测试时为持有端加 SYS_RESOURCE 并将进程限额调至 64 MiB 后，非特权接收方通过只读挂载连接，收到真实的 1024 × 64 字节可映射 ARRAY，完成共享写入、持有端读回和确认。未测定最低限额。
- **ACS 钩子验证**。同一探针在 ACS 成功加载并挂接两个 LSM 程序，实际打开文件和查询 `SO_PEERCRED` 后，`file_open` 与 `socket_getsockopt` 回调计数均为 0。对照 Linux 主机两者均为 1。该 ACS 环境尚不能验证连接身份和文件判权，需平台启用并验证这两个钩子。
- **本机连接核验验证**：独立夹具将 BPF LSM 观察到的进程身份关联到服务端实际接收的 socket。同 UID、同本地 PID 的两个客户端中，仅与测试预期进程匹配的一方收到真实 BPF Map FD 并成功映射写入。测试预期身份由夹具提供，不代表生产核验已接入。
- **未覆盖**：真实 AW/SecCore 产品链路、ACS 上的策略执行、全部异步/外部服务、已有 mmap 防护、整个 holder/sidecar 退出后的恢复。本方案不防御同进程任意代码篡改线程表，也不保证同进程共享内存或已读数据隔离。生产开关保持关闭，直到目标环境联调通过。

## AW 与 ActPlane 直连交付 FD（开发验证）

holder 使用 [AW 主干 v3 协议](https://github.com/agentic-os-org/ANOLISA/blob/5bb1c0fd27df89af5ba139047bd3b607ceed15e8/src/aw/sdk/python/src/aw_sdk/sight_session_writer.py) 交付线程表。业务 session ID 若在每个会话生命周期内唯一且符合上文格式，可直接作为 `session_key`。AW 和 SecCore 必须使用相同原值。会话标识只用于查策略，不能证明哪个进程有权领取 FD。

### 自动登记

适用于单个 holder 对接一个可信 AW Service、一个指定 SDK 应用和一个 Runtime 生命周期。AW Service 和应用须在同一 PID namespace 中以相同 UID 运行，holder 可在另一 PID namespace。Runtime 直接位于已登记的 cgroup v1 memory 根中。holder 启动时实际触发并检查 `file_open` 和 `socket_getsockopt` 回调。

1. 先启动 AW Service。将其权限为 `0600` 的管理 socket `aw.sock` 单独绑定挂载到 holder 私有目录，父目录归 holder 所有，组及其他用户不可写。保持整条挂载路径可信。将 `io.sock` 的应用准入限制到指定 Runtime，禁止不可信进程自行登记为同名应用。Status 反映 AW 的准入结果，无法证明应用代码来源。如果无法保障上述边界，使用显式证明模式。
2. 按本文启用条件启动 holder。将 `AGENTSIGHT_SESSION_CONFIG` 指向 holder 所有、权限 `0600` 的 JSON 文件。不要设置 `instances`、`bootstrap_uid` 或 `AGENTSIGHT_SESSION_BOOTSTRAP_FD`。以下示例中的 `aw_target` 对应 AW 配置中的应用名。受管目录由 holder 在业务文件视图中解析。

```text
{
  "runtime_uid": 1000,
  "aw_socket": "/run/holder-private/aw.sock",
  "aw_target": "app",
  "carrier_socket": "/run/agent-sec-core/carrier.sock",
  "managed_directories": ["/workspaces/a", "/workspaces/b"]
}
```

3. SecCore 调用 `register_observed_cgroup_target`，按需安装基线。AW SDK 使用 `availability="required"` 建立 `Instance` 和 `Task`。下面的 Python 调用只需指定 holder 的可信 UID 和载体路径，示例假设 holder 为 root。复用同一 Runtime 的写入器，在任务结束前关闭或按 SDK 生命周期管理。

```python
from aw_sdk.sight_session_writer import SightSessionWriter

writer = SightSessionWriter.from_deployment(
    task=task, socket_path="/run/agent-sec-core/carrier.sock", peer_uid=0
)
# Dispatch only after the required policy is ready.
writer.run_tool_sync(task, session_id, tool)
```

4. ActPlane 在发出 FD 前及收到 ACK 后，通过固定的管理 socket 读取 `aw-service/v1alpha7` 的 `status`。只接受目标名下唯一、就绪且存活的 SDK 应用根实例，忽略子任务。核对 UID、namespace、进程号及启动 tick，复核 AW 服务代次和根实例 ID。内核使用真实 TGID 和原始启动纳秒建表。登记失败、状态歧义、进程换代或查询超时均不能确认就绪。若 holder 与 AW 的 UID 不同，holder 需要允许短生命周期子进程清空附加组并切换 GID、UID 建立管理连接。无需部署独立启动器。
5. SDK 返回后执行一次受管范围外的普通文件访问。SecCore 按上文调用 `session.apply`。交付期间可能收到 `not_found` 或 `unsupported_environment`，仅在已确认父登记有效且启动仍在进行时有限重试同一请求。以策略回执的 `state=enforced`、`policy_committed=true` 和 `coverage_ready=true` 为派发条件。持续失败时暂停派发并查看 holder 日志。管理 socket 在启动时固定到原对象，AW 重启后须重新挂载、重建 holder 并恢复登记与策略。

### 显式证明模式

保留 `instances` 中的 [SessionInstanceProof](../../crates/agentsight-enforcer/src/session_guard/proof.rs)，同时配置 `runtime_uid` 和绝对路径 `carrier_socket`，不设置自动模式的 AW 字段或预连接 FD。SecCore 登记容器后调用 `register_instance`。首次返回 `coverage_ready=false`，确认交付并完成文件探测后再次查询。SDK 可选提供 `registration_id` 和 `instance_key`。预连接测试夹具仍使用 `instances`、`bootstrap_uid` 和专用 FD。

### 两种直连模式共用的 FD 协议

载体 socket 的父目录归 holder 所有，组和其他用户不可写。业务侧只读挂载该目录。策略 socket 与 AW 管理 socket 均保留在私有目录。若同名载体节点已存在，holder 拒绝启动。

1. AW 用 `AF_UNIX/SOCK_SEQPACKET` 连接并核对服务端 UID，等待首包。holder 通过 `SO_PEERCRED` 触发 BPF LSM，核对内核保留的连接进程对象、启动身份、PID namespace、cgroup 域、登记存活性和实际安装的 Map。
2. holder 通过 `SCM_RIGHTS` 发送一个 FD 和 JSON `[3,1024,64,status]`。其中 `status` 包含非零 UUID `registration_id`、`instance_key` 和 `carrier_abi=3`。自动模式的 UUID 由 ActPlane 内部生成，业务无需配置。AW 映射后在同一连接回传 `{"registration_id":"<UUID>","carrier_abi":3}`，关闭连接和收到的 FD。holder 复核连接、登记和回执，确认后拒绝重复领取。
3. 停用前先停止派发、排空任务并关闭写入器。结束受保护实例后再移除直连配置。整个 holder 重启仍无恢复保证。

**验证边界**。Linux x86_64 上的 [自动登记用例](../../crates/agentsight-enforcer/tests/session_aw_live.py) 实际启动主干 AW Service、非特权 Python SDK 和独立 PID namespace 的 holder，以测试客户端模拟 SecCore 控制请求。覆盖未登记、未接纳、同 UID 错误进程、重复领取、会话切换及容器基线。目标 ACS 仍需验证 BPF LSM 回调、锁定内存限额和真实 SecCore 联调。
