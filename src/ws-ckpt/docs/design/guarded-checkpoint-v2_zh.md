# Guarded Checkpoint V2

[English](guarded-checkpoint-v2.md)

Guarded Checkpoint V2 是供受治理调用方使用的追加式协议，不改变 legacy `Checkpoint`
行为。legacy 请求仍会执行 lazy bootstrap 与 auto-init；V2 的三个新请求只接受已经登记的
workspace identity，且不会 canonicalize、初始化、收养、修复或重新登记调用方提供的路径。

## 协议流程

1. `WorkspaceIdentityV2` 用登记路径的原始字符串做精确查询，返回 `ws_id`、daemon 保存的
   登记路径和 opaque generation token。查询还会在当下确认登记路径解析到
   `backend.data_root()/ws_id`；它不触发 backend 写操作。
2. `GuardedCheckpointV2` 只接受规范的 `ws-<6hex>[-N]` workspace ID，并在 per-workspace
   lifecycle lock 与 workspace write lock 下重新读取 live generation。token 不匹配或
   workspace 已经 unregister 时，在调用 snapshot backend 前拒绝。
3. `CheckpointEvidenceV2` 按 workspace、generation、checkpoint ID、operation digest 与
   Unix peer UID 精确查询持久化 evidence。查询不会比较当前 live generation，因为 rollback
   以后历史 checkpoint evidence 仍应保持可查询。

## Generation identity

daemon 从同一个以 `O_NOFOLLOW` 打开的 live-subvolume file descriptor 读取
`BTRFS_IOC_FS_INFO.fsid` 与 `BTRFS_IOC_GET_SUBVOL_INFO.uuid`，再以 V2 domain separator
做 SHA-256。FSID 区分不同 Btrfs 文件系统，subvolume UUID 区分同一文件系统中 rollback 后
替换出的 writable subvolume。ioctl、全零 identity、非 subvolume root 或非 Linux 环境一律
fail closed；没有 device/inode fallback。

该 token 标识 writable-subvolume generation，不标识 subvolume 内每一次普通内容写入。

登记路径可由 workspace owner 替换，因此它只是 daemon 保存的 user-facing representation。
V2 在 identity 与 create 前执行 point-in-time symlink mapping check。daemon 持有同一组锁，
在内部 `data_root/ws_id` 指向的当前可写子卷上检查代次并创建快照。

## Guarded create 与 evidence

Guarded create 在 backend 前完成格式、登记、generation、ID 冲突、peer credential、
quiescence 与 metadata 检查。成功创建 snapshot 后，daemon 把 snapshot metadata 和 evidence
克隆到下一版 `SnapshotIndex`，对文件内容、rename 和父目录分别执行严格持久化，再发布到
内存。

即使工作区为空，Guarded 创建请求也会生成快照。这样，托管任务写入第一批文件后，
仍可回滚到最初的空目录。普通 `checkpoint` 会跳过空工作区。旧版 daemon 处理 Guarded
请求时也可能返回 `Skipped`。需要恢复点的调用方必须确认 `evidence.outcome` 中包含
`Created`。收到 `Skipped` 凭据表示本次操作没有创建快照。

evidence 中的 `caller_uid` 来自 listener 读取的 `SO_PEERCRED`。它用于 receipt 归属，不是
daemon UID allowlist；socket 保持既有 `0o666` authority model。

同一 checkpoint ID 在 evidence 保留期间不可复用。guarded exact duplicate 只返回原
evidence，不会再次调用 backend。legacy `Checkpoint` 也拒绝复用被保留的 ID，避免 cleanup
后用相同 ID 创建的新 subvolume 被旧 evidence 错误认领。受治理客户端在写请求或响应不完整
时必须通过 `CheckpointEvidenceV2` reconcile，不应重放 create request 探测结果。

## 保留与持久化

每个工作区最多保留 1000 条 Guarded 快照凭据。达到上限时，daemon 可以淘汰 `Skipped`
记录或 index metadata 已明确为 `missing` 的 `Created` 记录。被淘汰的记录之后查询为 Unknown，
且 ID 可以重新使用。cleanup 或 delete 成功时，只有 backend 确认对应 snapshot 已删除后才会
移除 evidence。临时从 index detach、但 backend 尚未确认删除的记录不可淘汰。

如果 1000 条记录全部对应仍可能存在的 `Created` snapshot，新请求在 backend 前以
`EvidenceCapacityReached` 拒绝。该上限避免 world-writable socket 被用于无限放大
root-owned index；可见 snapshot 本身仍受既有 cleanup 与 pin policy 管理。

每个工作区单独保留最多 256 条 Guarded 回滚凭据。凭据让重试同一
operation ID 时返回已记录的结果。达到上限时，新的 guarded rollback 在 generation
检查通过后，daemon 按 operation ID 从小到大淘汰 `resulting_generation` 已不是当前
workspace generation 的 `Succeeded` receipt。`Started`、`Unknown` receipt 以及产生
当前 generation 的 receipt 不会被淘汰；只剩这些时，请求在 backend 运行前以
`EvidenceCapacityReached` 拒绝。
已准入的回滚如果在 backend 真正回滚之前被拒绝（例如 `DiffMismatch`、复核时的
`GenerationMismatch` 或 `InsufficientSpace`），被淘汰的 receipt 会在撤销预留的同一次
持久化写入中写回，失败的尝试不会消耗 receipt。

被淘汰后，该操作的 `--result` 查询返回 `evidence: null`。这只表示 daemon 不再持有
receipt：它与从未记录无法区分，也不能证明回滚没有执行。重放原始请求会以
`GenerationMismatch` 拒绝，因为请求携带的是该次回滚之前的 generation，所以不会
二次回滚；这一拒绝同样不能说明原结果。淘汰会从 index 删除 receipt，换回旧版本
daemon 也不会恢复。

`GuardedCheckpointV2Rejected` 表示后端未执行，本次检查点操作没有副作用。
如果后端开始执行后 daemon 返回旧版 `Response::Error`，调用方必须先查询原操作的凭据，
再判断操作结果。

- 查到与原操作匹配的 `Skipped` 凭据，即可确认本次操作没有创建快照。
- 查到与原操作匹配的 `Created` 凭据，还需确认对应快照的元数据存在且
  `missing == false`，才能确定快照已创建。
- 如果查询无法确认上述任一结果，包括返回 `evidence: null` 的情况，应将结果视为
  `Unknown`（结果不明）。

C0 没有 prepared journal 或永久 receipt ledger，所以 backend 成功与 evidence 持久化之间
的进程崩溃可能永久留下 Unknown。严格 parent-directory fsync 也可能在 rename 成功后报错，
因此重启前后的 evidence 可能不同。guarded save 使用严格 parent-directory fsync；所有
legacy index writer 也至少执行 temp-file fsync、rename 和 best-effort parent fsync。因此后续
legacy checkpoint、rollback、cleanup、delete 或正常关机不会把已确认的 evidence 重写成
未同步文件。

## Guarded rollback 路径表示

Guarded rollback preview 和回滚前重新计算的 diff 要求路径能够无损表示为 UTF-8。
Btrfs dump 路径先还原转义，再校验 UTF-8。非法路径字节返回
`UnsupportedWorkspacePath`，daemon 诊断包含 dump 操作、路径字段（例如
`rename destination`）及原始转义 token。btrfs-progs 6.1 在被忽略的 metadata 字段中
输出的原始非 UTF-8 字节不会导致路径解析失败。

该拒绝发生在 backend rollback 之前。如果操作已预留，daemon 会先持久化清除预留记录，
再返回拒绝；如果清除失败，仍沿用现有的不确定结果处理。Cosh 将该拒绝映射为
`CheckpointRestoreFailed`、`recoverable = false`，并设置
`details.guarded_rollback_rejection = "unsupported_workspace_path"`。Cosh 继续隐藏
daemon 诊断原文，可通过 ws-ckpt diff 的诊断定位受影响路径。路径不变时，重试无法解决
问题。不带 preview 的普通 rollback 不依赖该 diff，但也不提供 guarded diff digest 校验。

`UnsupportedWorkspacePath` 在 ws-ckpt 和 cosh 的 bincode 枚举末尾追加，编号为 16，
现有拒绝码 0–15 保持不变。应同时部署两个组件以使用此错误分类。旧版 cosh 无法解码
新拒绝码，会以不可重试的 protocol error 安全拒绝。

Legacy `Diff` 和 `RollbackPreview` 请求通过 dispatcher 保留同一类路径错误，返回
`ErrorCode::UnsupportedWorkspacePath`。该错误码在 ws-ckpt 与 cosh 的镜像
`WsCkptErrorCode` 中均追加为编号 13。其他未分类的 handler 错误仍使用 `InternalError`。
CLI 输出专用错误码、操作、字段和转义路径 token；legacy cosh 调用将其映射为
`CheckpointRestoreFailed`，并设置 `recoverable = false`。

OpenClaw 和 Hermes 优先识别 `cannot be represented as UTF-8`，再匹配通用错误子串，
保留诊断并明确提示：修复文件名之前不可重试。这也兼容将该错误标记为 `InternalError`
的旧 daemon 诊断。Hermes 的 diff/rollback 工具 handler 在向模型返回错误之前应用
此映射。应同时部署 daemon、CLI 和 cosh 以支持追加的 wire 错误码，旧 CLI 无法解码
新错误码；两个插件也需要更新，才能提供明确的重试指引。

## Backend 空间准入

Btrfs backend 在 data 或 metadata 用量达到 95% 删除守护阈值，或无法读取用量时，拒绝
创建新 subvolume。范围包括 checkpoint snapshot、rollback snapshot，以及 rollback
preview 和回滚前复核使用的 diff 临时 snapshot。拒绝发生在创建任何 snapshot 或移动
workspace 之前，因此 guarded checkpoint 与 rollback 返回 `InsufficientSpace`，而不是
不确定结果；已预留的 rollback 会先持久化清除预留记录。清理释放空间后可重试同一请求。
Legacy 请求遇到同一拒绝时返回已有的 `ErrorCode::DiskSpaceInsufficient`，而不是 `InternalError`。

Cosh 将 `InsufficientSpace` 映射为 `CheckpointCreateFailed` 或
`CheckpointRestoreFailed`，设置 `recoverable = true`，以及
`details.guarded_rejection` / `details.guarded_rollback_rejection =
"insufficient_space"`，并使用 cosh 自己的固定提示。daemon 诊断原文仍不透传，daemon
日志中同样记录该原因。

`InsufficientSpace` 在 ws-ckpt 和 cosh 的 bincode 枚举末尾追加，checkpoint 拒绝码
编号为 12，rollback 拒绝码编号为 17。旧版 cosh 无法解码新拒绝码，会以不可重试的
protocol error 安全拒绝。

## Guarded checkpoint CLI JSON 契约

`checkpoint --guarded --json` 输出的 `schema` 为 `ws-ckpt.checkpoint.v1`。
传入 `--check -w <registered_path>` 时，成功响应中 `status` 为 `compatible`，
同时返回 `registered_path`、`ws_id` 和 `generation`。每次新提交先获取代次，再核对
当前登记链接与已保存的登记身份是否一致。

创建和 `--result` 回查都传入 `-w <ws_id>`，从标准输入读取同一份 JSON 对象，
最多 4096 字节。必填字段为查询返回的 `ws_id`、`generation`、唯一的 `checkpoint_id`
和调用方生成的 `operation_digest`。代次和摘要都是 32 字节数组。可选字段为字符串
`message` 和 JSON 值 `metadata`。摘要应覆盖操作及其内容，回查时须保持原值。

创建成功返回 `succeeded` 和匹配的 `evidence`。执行前拒绝返回 `known_no_effect`。
返回 `unknown` 或响应丢失时，使用 `--result` 回查。回查成功返回 `result` 和匹配的凭据，
无法确认时凭据为 `null`。身份查询或回查失败返回 `error`。失败时退出码非零。

## Guarded rollback CLI JSON 契约

AgentSight 只接受 schema 标识 `ws-ckpt.rollback.v1`。`rollback --guarded --json --check`
确认工作区身份，并通过 `diff_json: true` 声明 CLI 支持 `diff --format json`。
工作区没有快照时也可以检查。字段缺失或为 false 时，工作区快照入口不可用。

身份阶段的失败透传 daemon 的结构化拒绝：failure JSON 原样携带
`GuardedCheckpointV2Rejected` 的拒绝码与消息（例如未注册或非精确路径对应
`WorkspaceNotFound`）；执行模式报告 `known_no_effect`，因为身份发现只读且先于
回滚请求。真正的协议异常与 IPC 失败仍使用通用的 `PreflightFailed` 码。

Guarded 执行和结果查询通过 stdin 接收确认 JSON，上限为 4096 字节。AgentSight 在启动
CLI 前检查同一上限。超限属于执行前拒绝。

## 兼容性与验证

新 Request/Response variant 只追加在 bincode enum 末尾，所有 legacy discriminant 和
legacy `SnapshotMeta` wire layout 保持不变。`SnapshotIndex.governed_evidence` 使用
`#[serde(default)]`，旧 JSON index 读取为空 map。旧 daemon 无法解码 identity request 表示
不支持 V2；调用方不得降级到会 auto-init 的 legacy `Checkpoint`。

本增量只提供 ws-ckpt daemon protocol 与持久化基础，不接入 cosh-ng Gateway/Runtime，也不
解除 checkpoint provider authority 的准入限制。单元测试覆盖 Btrfs ioctl ABI、固定 hash
vector 和非 Btrfs fail-closed 行为。

pre-review revision `d9b704d7` 还在特权 x86_64 Linux ECS 上使用 private mount namespace
和临时 1 GiB device-mapper-backed Btrfs 完成实测。该实测覆盖真实 ioctl identity、stale
generation 在 backend 前拒绝、guarded create、duplicate idempotency、exact evidence、真实
writable-subvolume rollback 后 generation 改变、旧 generation 拒绝、daemon 重启后 evidence
reconcile，以及 caller UID mismatch 拒绝；临时设备、文件系统、socket 和运行状态均已清理。

尚未验证 power-loss injection、rollback 中途 kill 的 crash recovery、release build 或人工
Terminal。离线复制出 FSID 与 subvolume UUID 都相同的文件系统镜像不在本协议的 identity
threat model 内。
