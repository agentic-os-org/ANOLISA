# ws-ckpt CLI 参考

[English](../../en/ws-ckpt/cli-reference.md)

首次创建检查点，请从[快速入门](index.md)开始。本页介绍命令语法、独立示例、分页和机器可读输出。
恢复操作步骤见[恢复与排障](troubleshooting.md)。

## CLI 命令

| 命令 | 说明 |
|------|------|
| `ws-ckpt init -w <workspace>` | 初始化工作区 |
| `ws-ckpt fork -w <workspace> -s <snapshot> --destination <path>` | 创建独立工作区 |
| `ws-ckpt workspace list` | 列出工作区及来源 |
| `ws-ckpt tree -w <workspace> [-s <snapshot>] [--all]` | 查看工作区或本地快照树 |
| `ws-ckpt promote -w <fork> [--prune-root] [--dry-run]` | 标记保留结果，可选择剪枝 |
| `ws-ckpt workspace delete -w <fork> [--dry-run]` | 删除一个分叉及其检查点 |
| `ws-ckpt checkpoint -w <workspace> [-s <snapshot-id>] [-m <message>] [--metadata <json>] [--json]` | 创建新检查点。省略 `-s` 时自动生成快照 ID。 |
| `ws-ckpt checkpoint --guarded --json -w <path-or-id> [--check\|--result]` | 查询登记身份，按指定代次创建快照，或回查执行凭据。 |
| `ws-ckpt rollback -w <workspace> -s <snapshot> [--preview] [--json]` | 回滚到指定检查点，可选 JSON 输出 |
| `ws-ckpt rollback -w <workspace> -n <num-ancestors> [--json]` | 回滚 N 个祖先版本 |
| `ws-ckpt list [-w <workspace>] [--orphans] [--reverse] [--format table\|json] [--limit N] [--cursor TOKEN]` | 列出检查点；默认自动翻页 |
| `ws-ckpt diff -w <workspace> -f <from> [-t <to>] [--format text\|json]` | 显示文件变化；省略 `-t` 时与当前工作区比较 |
| `ws-ckpt delete [-w <workspace>] -s <complete-id> [--force]` | 删除指定检查点 |
| `ws-ckpt status [-w <workspace>] [--format table\|json]` | 查看工作区状态 |
| `ws-ckpt cleanup -w <workspace> [--keep 20] [--preview]` | 清理旧检查点，或预览将清理哪些 |
| `ws-ckpt config [-g \| -w <workspace>] [--enable-auto-cleanup] [--auto-cleanup-keep <N\|Nd>]` | 查看/编辑配置 |
| `ws-ckpt plugin install --runtime openclaw\|hermes` | 安装运行时插件 |
| `ws-ckpt plugin uninstall --runtime openclaw\|hermes` | 卸载运行时插件 |
| `ws-ckpt recover (-w <workspace> \| --all) [--force]` | 将工作区恢复为普通目录，或还原中断初始化的备份 |
| `ws-ckpt unregister -w <workspace> [--force]` | 仅在子卷丢失时解除注册；不恢复数据 |
| `ws-ckpt reload` | 重载 daemon 配置（需 root 权限） |
| `ws-ckpt daemon [--mount-path ...] [--socket ...] [--log-level debug\|info\|warn\|error]` | 启动 daemon 进程。默认日志级别为 `info`，其余取值会在启动前被拒绝。 |

普通检查点遇到空工作区会跳过创建，退出码仍为 0。可通过
[`checkpoint --json`](#检查点的-json-输出) 判断是否创建了快照。

`-w` 选择器接受绝对路径、相对路径或生成的工作区 ID。只有符合生成 ID 格式
（`ws-` 后跟六位小写十六进制数字，可带 `-2` 这样的碰撞后缀）的名称才按 ID
查找；其余裸名称（包括 `ws-project`）都以 CLI 进程的工作目录为基准按相对
路径解析。`init` 只接受目录路径。

在工作区根目录运行 `ws-ckpt diff -w . -f snap-001`，可以比较该快照与当前文件。
在工作区的直接子目录中，使用 `-w ..` 可指定同一个工作区。两种写法都以 CLI 进程的
实际工作目录为准。对于 `checkpoint --guarded --json --check` 和
`rollback --guarded --json --check`，`-w grel` 与 `-w ./grel` 都以 CLI 进程的
当前目录解析。解析结果必须匹配注册路径，包括路径末尾用于注册工作区的符号链接。
单独的 `-w .` 和 `-w ..` 沿用 CLI 的物理目录解析，不会自动发现已注册工作区的锚点。
解析后仍含父目录分量的路径（例如 `-w ./..`）会被拒绝。绝对路径选择器原样传递。
后续 guarded rollback 的预览或执行请使用检查返回的 `registered_path`。
guarded checkpoint 的创建和 `--result` 仍要求传入返回的工作区 ID。

守护进程在 IPC 套接字上按 Unix 对端 UID 强制鉴权：root（UID 0）拥有全部权限，
非 root 调用者只能操作自己属主的工作区，且不能重载全局 daemon 配置
（`ReloadConfig` / `ReloadGlobalConfig`）。只读的静态命名空间元数据与全局配置查询（`list`、`--orphans`、分页列表、
`status`、`ws-ckpt config`、`Config` 与 `ConfigOverview`）对本地非 root 用户
保持可读；变更活动读取（`diff`、`rollback-preview` 及 V2 guarded preview）、
全部写操作以及全局 `delete` 解析仍按调用者属主严格隔离。对于尚未注册的路径（`init`、自动初始化 `checkpoint` 及未注册
`recover`），非 root 调用者不能传入符号链接路径，且必须同时拥有工作区目录及其
直接父目录的所有权（若工作区位于 `/tmp`、`/srv` 等 root 属主共享父目录下，请先
建立用户属主的父目录或以 root 执行初始化）。已注册工作区在初始化落盘时即持久化
记录属主 UID，即使重启或故障后 live 子卷缺失，原属主仍可执行 `recover` 与
`unregister`。升级前尚未记录 `owner_uid` 的旧索引在启动恢复时会尝试从 live
工作区回填并立即写盘；若启动落盘失败（回填值暂仅留在内存中）且在后续写盘前异常
退出同时 live 子卷丢失，工作区会默认拒绝非 root 访问，仍需由 root 管理员执行
恢复或注销。请同步升级 daemon、CLI 与 `cosh` 以兼容 `ErrorCode::PermissionDenied`。

新建 checkpoint 的 ID 不得包含控制字符（例如换行或制表符）。已有此类 ID 的快照
仍可删除、回滚或 diff。`list` 表格会转义快照 ID、工作区路径和备注中的控制字符及
反斜杠；JSON 保留原始字段值，使用 JSON 转义。`status` 表格和命令回执也会转义
所显示的工作区路径及 ID 中的控制字符和反斜杠。

配置作用范围、保留策略和重载行为见[CLI 配置](configuration.md#cli-配置)；
插件安装见[Agent 接入](framework-integration.md#插件安装)。

### 示例

下面的命令是相互独立的单条示例，并非需要按顺序执行的完整脚本。
`snap-001`、`snap-002` 等快照 ID 仅为示意，使用时请替换为实际的快照 ID。

`init` 只接受目录路径。相对路径以调用者当前工作目录为基准，因此 `ws-abc123`
这样的裸名称仍是路径，不是注册表 ID。对已注册路径再次执行 `init` 会返回
`AlreadyInitialized`，不会迁移或替换现有工作区。

```bash
# 初始化工作区
ws-ckpt init -w /home/user/projects/my-project

# 创建检查点
ws-ckpt checkpoint -w /home/user/projects/my-project -s snap-001 -m "before refactor"

# 自动生成快照 ID，以 JSON 格式返回创建结果
ws-ckpt checkpoint -w /home/user/projects/my-project --json

# 指定快照 ID、消息和元数据，以 JSON 格式返回创建结果
ws-ckpt checkpoint -w /home/user/projects/my-project -s snap-002 -m "before edit" --metadata '{"source":"cli"}' --json

# 列出检查点
ws-ckpt list -w /home/user/projects/my-project

# 比较两个快照的差异
ws-ckpt diff -w /home/user/projects/my-project -f snap-001 -t snap-002

# 回滚到指定检查点
ws-ckpt rollback -w /home/user/projects/my-project -s snap-001

# 预览回滚（不实际执行）
ws-ckpt rollback -w /home/user/projects/my-project -s snap-001 --preview

# 以 JSON 格式预览回滚
ws-ckpt rollback -w /home/user/projects/my-project -s snap-001 --preview --json

# 预览将清理哪些检查点
ws-ckpt cleanup -w /home/user/projects/my-project --keep 20 --preview

# 清理旧检查点，保留最近 20 个
ws-ckpt cleanup -w /home/user/projects/my-project --keep 20

# 为工作区启用自动清理
ws-ckpt config -w /home/user/projects/my-project --enable-auto-cleanup --auto-cleanup-keep 7d
```

如果 daemon 返回了非预期的响应，文本格式的回滚预览会以非零状态退出，并在 stderr 报错。

### 预览手动清理

`cleanup` 保留最新的 `--keep` 个未固定快照。它不会删除固定快照，并会跳过存储已经缺失的
条目。创建时间相同的快照按 ID 排序。

加上 `--preview` 可以只查看结果，不删除任何快照。输出包括：

- 将删除的快照数量，以及其中最旧的至多 20 个 ID
- 将保留的未固定快照数量，以及其中最旧的一个
- 跳过的固定快照和缺失条目的数量

预览只反映当时的快照。之后执行清理时会重新选择，新建、删除或新固定的快照都可能改变结果。

预览需要更新 CLI 和 daemon。遇到旧版 daemon 时，命令会以非零状态退出，不删除任何快照。
预览不涉及定期清理。

### 从快照创建独立工作区

`fork` 将某个快照复制为一个拥有独立可写子卷的新工作区。源工作区与 fork 之后的写入
互不可见。分叉自带一个固定保留的 `fork-initial` 检查点，供回滚到起始状态。

```bash
# 从快照派生新工作区；父目录必须存在，目标路径必须不存在
ws-ckpt fork -w /home/user/projects/my-project -s snap-001 \
  --destination /home/user/projects/my-project-variant

# JSON 输出，包含来源工作区与来源快照
ws-ckpt fork -w /home/user/projects/my-project -s snap-001 \
  --destination /home/user/projects/my-project-variant --format json

# 查看某工作区周边的 fork 来源树
ws-ckpt tree -w /home/user/projects/my-project-variant

# 一直追溯到根并展示全部后代
ws-ckpt tree -w /home/user/projects/my-project-variant --all --format json
```

`--destination` 始终按路径解析，包括 `ws-abcdef` 这样的名称。
相对路径以 CLI 的当前目录为起点。若目标路径无法用 UTF-8 表示，
或使用相对路径时当前目录无法用 UTF-8 表示，CLI 会拒绝请求。

分叉继承来源工作区记录的属主 UID。非 root 调用者必须拥有来源工作区和目标路径的
父目录，标记、剪枝或删除分叉时还须拥有同一棵树中的所有已注册工作区。
`workspace list` 与 `tree` 按照与 `status` 相同的规则提供静态元数据。

每个 fork 会在新工作区的快照索引旁写入 `fork-origin.json` 记录来源。`tree` 读取这些
记录，默认展示目标、其父节点、兄弟节点和直接子节点；`--all` 展示根之下的整棵树。
来源记录无法读取或来源成环时，查询会报错。
移除某个被其他 fork 记录为来源的工作区时，这些 fork 会改指向该工作区自身的来源，
链条保持连通，`tree --all` 仍能到达它们；被移除的一跳保留在记录中，`tree` 依然会显示。
同一快照的并发 fork 是受支持的：同一个目标路径只会有一个 fork 成功，失败的 fork
不会触碰胜出者的注册。

目标路径只在工作区准备完成之后才出现，因此解析到它的进程不会看到半成品；在发布之前
失败的 fork 只删除还没有任何人能写入的数据。成功时，`--format json` 输出包含
`elapsed_secs` 的单个对象。

如果目标路径已可见，但 daemon 无法保存注册信息，`fork` 会报错退出并给出工作区 ID。
请保留软链接和数据，排除提示的存储故障后重启 daemon。只要目标仍直接指向预期的
工作区，daemon 就会根据索引旁的 `fork-pending.json` 恢复原有 ID。即使 daemon
在返回结果前中断，重启时也会执行这项检查。重试前请先用
`ws-ckpt status -w <destination>` 核实注册状态。如果软链接缺失或指向其他位置，
daemon 会保留待恢复的 fork，不改动目标路径。请查看 daemon 日志，核实原始链接目标后
再恢复链接并重启。

### 保留分叉结果或清理候选工作区

通过 `ws-ckpt workspace list --format json` 找到工作区 ID，再用
`ws-ckpt status -w <id> --format json` 核对来源快照、快照是否可用、重连前的父节点
以及当前保留标记的时间。`tree -w <id> -s fork-initial --all` 显示该工作区内部的快照树，
包括当前 head 和初始检查点。加上 `--format json` 可以获取结构化结果。
分叉只隔离文件，不隔离进程、内存和外部副作用。

只有索引中的来源快照仍与记录的 Btrfs 子卷 UUID 一致时，`source_available`
才为 true。删除后重建同名快照不会恢复原来的身份。缺少 UUID 的旧记录会显示
false。只要分叉自己的 `fork-initial` 检查点仍在，就可以回滚到该检查点。

只有本地检查点的 Btrfs UUID 与创建分叉时记录的起点 UUID 一致，快照树才会显示
`initial: true`。强制删除 `fork-initial` 后重建的同名快照显示 false。
如果本地起点 UUID 缺失或无法核验，该标记也为 false。

以下示例独立使用。将 `FORK_ID` 设为已注册分叉的 ID，先停止使用相关工作区的进程，
并备份需要保留的结果。

```bash
ws-ckpt promote -w "$FORK_ID"
ws-ckpt promote -w "$FORK_ID" --prune-root --dry-run --format json
ws-ckpt workspace delete -w "$FORK_ID" --dry-run --format json
```

单独执行 `promote` 会替换整棵树的保留标记，重复标记同一工作区会保留首次标记时间。
删除单个分叉会移除其可写数据和本地检查点，直接子节点会重连到它的父节点。
剪枝只保留本次显式指定的分叉，即使之前标记了另一个分叉。选中的工作区将移至原始
入口，旧根最后清理。两个入口必须位于支持原子交换的同一文件系统上。

从接回原目录的分叉再次创建候选工作区后，可以用该分叉的 ID 或原目录路径
再次执行 `promote -w <ID或原路径> --prune-root`。照常预览并确认新计划后，
只清理其他候选工作区，保留已有的 ID、入口和检查点，跳过路径交换。
普通的原始工作区仍不能作为剪枝保留对象。

通过 `recover` 将原根恢复为普通目录后，仍可预览并删除任意层级中没有子节点的分叉。
例如在 `R → B → C` 中，删除 C 不会改动 B 或已恢复的目录 R。剪枝需要原根仍处于注册状态。

**删除不可撤销。** 核对预览中的 ID 和路径，确定要执行时去掉 `--dry-run` 并在提示时
输入 `DELETE`。在自动化任务中，用 `--confirm` 传入已核对的 JSON 预览中的
`plan.digest`。计划变化后需要重新预览。若执行中断，请保留状态目录、软链接和子卷，
修复报错后重启 daemon 以续做原计划。等计划完成后再降级。重启不能找回已删除的数据。
删除待恢复期间，计划锁定的工作区会拒绝新的 guarded 检查点和回滚写入。
只要工作区仍然注册，就可以用 `--result` 查询已有回执。

若记录的剪枝或单个分叉删除计划无法完成，daemon 会锁定受影响的树和路径，
包括已注销分叉的原路径和已经重连至其父节点的子分叉。其他树仍可使用。
在 `workspace list` 或 `status` 中查看已注册工作区的 `recovery pending` 提示。
使用 `--format json` 时，列表中的字段为 `workspaces[].recovery_pending`，
状态中的字段为 `workspaces[].provenance.recovery_pending`。缺少 `provenance`
表示状态查询未能确认恢复情况。请查看 daemon 日志中的路径。若旧分叉路径被新文件占用，
将文件移至安全位置，保留恢复记录并重启 daemon。确认标记已清除后再继续写入。
无法读取恢复记录或无法确认恢复范围时，daemon 仍可能拒绝启动。

### 检查点的 JSON 输出

`ws-ckpt checkpoint --json` 向 stdout 输出一个 JSON 对象。不带 `--guarded` 时，
CLI 不从标准输入读取操作。创建成功时，返回实际创建的快照 ID。

```json
{
  "created": true,
  "elapsed_secs": 0.214,
  "schema": "ws-ckpt.checkpoint.v1",
  "snapshot_id": "snap-002",
  "status": "succeeded"
}
```

空工作区跳过创建时，退出码同样为 0。使用快照前请先检查 `created`。
跳过时返回 `reason`，不包含 `snapshot_id`。

```json
{
  "created": false,
  "elapsed_secs": 0.203,
  "reason": "Empty workspace, no snapshot created.",
  "schema": "ws-ckpt.checkpoint.v1",
  "status": "skipped"
}
```

| `status` | `created` | 退出码 | 含义 |
|---|---|---|---|
| `succeeded` | `true` | 0 | `snapshot_id` 是实际创建的快照 ID，包括自动生成 ID 冲突后重试成功的情况。 |
| `skipped` | `false` | 0 | 已跳过，未创建快照。原因见 `reason`。 |
| `known_no_effect` | `false` | 1 或 2 | 未创建新快照。参数解析失败退出 2，metadata 无效、显式 ID 重复或连接失败退出 1。 |
| `unknown` | `null` | 1 | 无法确认是否创建，例如响应丢失。重试前请先用 `list` 核对。 |

失败时返回 `code` 和 `message`。结果只说明快照是否创建，daemon 可能已自动初始化工作区。
只有 guarded 模式支持 `--check` 和 `--result`。

### 按工作区代次创建快照

自动化调用先用准确的登记路径执行 `ws-ckpt checkpoint --guarded --json --check -w <registered_path>`。
创建和 `--result` 回查时，向 `-w` 传入返回的工作区 ID，两次都从标准输入读取
[同一份 JSON 请求](../../../../src/ws-ckpt/docs/design/guarded-checkpoint-v2_zh.md#guarded-checkpoint-cli-json-契约)。
创建时子卷代次已变化，daemon 会拒绝请求。创建响应丢失时，先用 `--result` 回查凭据。

使用 `--guarded` 时，任务可以为空工作区创建快照，以便日后回滚到空目录。
请查看 `evidence.outcome.Created.snapshot_id` 确认快照 ID。旧版 daemon 即使返回
`status` 为 `succeeded`，`evidence.outcome` 中也可能包含 `Skipped`，表示本次操作没有创建快照。

每个工作区最多保留 1000 条 Guarded 快照凭据。全部名额被有效快照占用时，创建会返回
`EvidenceCapacityReached`。清理前请先核对需要保留的快照。例如，
`ws-ckpt cleanup -w <workspace> --keep 100` 会清理整个工作区较旧且符合条件的快照，
其中也可能包括手动快照，可先加 `--preview` 核对。定期清理默认关闭，默认间隔为 24 小时，打点频繁时可能在两次清理之间达到上限。

### 查询大量快照

`list` 内部使用按字节限制的游标分页。不指定 `--limit` 和 `--cursor` 时，CLI 会自动
跟随所有游标，并保持原有输出契约：JSON 输出单个数组，表格输出完整列表。若后续页面
失败，JSON 不会输出不完整数组，并以非零状态退出。

指定 `--limit` 或 `--cursor` 时只读取一页：

```bash
ws-ckpt list -w /home/user/projects/my-project --limit 1000 --format json
ws-ckpt list -w /home/user/projects/my-project --limit 1000 --cursor '<next_cursor>' --format json
ws-ckpt list -w /home/user/projects/my-project --reverse --limit 20 --format json
ws-ckpt status -w /home/user/projects/my-project --format json
```

`--orphans` 同样使用分页，只返回恢复的 orphan 快照。续翻时必须保持该过滤条件不变。

显式分页的 JSON 是包含 `snapshots` 和 `next_cursor` 的对象。默认按
`(created_at, workspace_id, snapshot_id)` 从旧到新排列。加 `--reverse` 可从最新开始，
使用倒序游标续翻时也要带上该参数。倒序需要更新 CLI 和 daemon。
不透明游标会绑定工作区范围、顺序和首轮查询在该方向上观察到的末端键。
超出该边界的新快照不会混入，剩余范围内的并发插入和删除仍可能影响后续页。
如需无变更的时点列表，应在遍历期间暂停 checkpoint 和 cleanup。

Daemon 在各查询工作区的内存有序索引中直接定位到游标之后，不再每页重新扫描全部快照。
该顺序在启动时重建，并随快照变化维护；额外内存与快照数量成正比。
仅查询 orphan 时，仍可能检查剩余范围内的非 orphan 键。列表不读取快照文件内容，
也不承诺固定延迟。页面目标约为 1 MiB，且不会超过
16 MiB IPC 帧上限。如果单条记录的可选 `message` 或 `metadata` 会导致超限，该记录会以
`detail: "summary"` 和 `omitted_fields` 返回。保留的 `created_at`、`pinned`、`missing`
仍位于 `meta` 下，与完整记录一致；省略字段缺席，不返回 null。快照仍可通过 ID 操作。
查询数量或健康状态
应使用 `status`。`cleanup --keep N` 可以缩减历史，但会删除旧的未固定快照。分页需要
新版 daemon；旧的非分页请求保持兼容。

### 回滚的 JSON 输出

`ws-ckpt rollback --json` 向 stdout 输出一个 JSON 对象。只有传入
`--preview` 才会预览回滚效果。成功回滚时返回工作区 ID 和实际恢复到的完整快照 ID。

```json
{
  "elapsed_secs": 0.012,
  "schema": "ws-ckpt.rollback.v1",
  "snapshot_id": "snap-001",
  "status": "succeeded",
  "workspace": "ws-abc123"
}
```

传入 `--preview` 时，结果含 `status: "preview"`、`snapshot_id` 和文件级
`changes`。执行失败时退出码非零，JSON 区分确定未执行（`known_no_effect`）
和结果未知（`unknown`），并返回 `code` 和 `message`。

集成需要在执行前确认完整快照和预览内容时，使用 `rollback --guarded --json`。
传入 `--check -w <registered_path>` 可检查该工作区的守护进程兼容性，成功时返回
`status: "compatible"`。guarded 模式的 `--preview` 接受工作区注册路径和完整快照
ID，另外返回 `ws_id`、`registered_path`、`generation` 和 `diff_digest`。
执行 guarded 回滚时，从 stdin 的 JSON 对象读取 `ws_id`、`generation`、
`diff_digest`、`operation_id` 和 `operation_digest`。传入 `--result -w <ws_id>`
和同一份 stdin JSON 即可查询持久化结果。结果含 `status: "result"` 和
`evidence`，后者可能为 `null`。
`evidence` 为 `null` 不能证明该回滚没有执行。每个工作区最多保留 256 条回滚
receipt；新的 guarded 回滚需要空位时，daemon 会淘汰结果 generation 已不是当前
generation 的成功 receipt，因此早已被后续回滚取代的旧操作之后可能查询为 `null`。
重放这条原始请求会以 `GenerationMismatch` 拒绝，同样不能据此判断原结果。
Started 和 Unknown receipt 不会被淘汰；只剩它们和产生当前 generation 的 receipt
时，新的 guarded 回滚以 `EvidenceCapacityReached` 拒绝。详见
`src/ws-ckpt/docs/design/guarded-checkpoint-v2_zh.md` 的「保留与持久化」。

### diff 输出标记

默认仍为文本输出。程序读取文件变化时可使用 JSON：

```bash
ws-ckpt diff -w /home/user/projects/my-project -f snap-001 --format json
```

成功时只输出一个 JSON 对象，包含 `changes` 和 `elapsed_secs`。每项变化沿用已有
`path`、`change_type`（`Added`、`Modified`、`Deleted` 或 `Renamed`）和 `detail`
（字符串或 `null`）；没有差异时返回 `"changes": []`。路径和重命名说明按 JSON
规则转义，解码后的值保持不变。这里只返回文件变化列表，不包含逐行内容差异。
比较方向为 `-f` 到 `-t`；省略 `-t` 时为 `-f` 到当前工作区。失败时退出码非零，
诊断写入 stderr，stdout 不输出成功 JSON；读取 `changes` 前应先检查退出码。

| 标记 | 含义 | 颜色 |
|------|------|------|
| `+` | 新增文件/目录（Added） | 绿色 |
| `-` | 删除文件/目录（Deleted） | 红色 |
| `M` | 内容修改（Modified） | 黄色 |
| `R` | 重命名（Renamed） | 青色 |

> diff 内置智能解析器，自动将 btrfs 底层的临时 inode 引用（如 `o261-118-0`）解析为真实文件路径，并对同一文件的多个操作去重合并。预览回滚（`rollback --preview`）使用相同的标记含义。

[返回快速入门](index.md)
