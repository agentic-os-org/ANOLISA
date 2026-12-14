# 工作区快照（ws-ckpt）

ws-ckpt 利用文件系统 COW（Copy-on-Write）快照为 AI Agent 提供工作区检查点和回滚能力，支持安全实验和恢复；实际耗时取决于文件系统、工作负载和运行环境。

---

## 概述

AI Agent 修改代码、配置或数据文件时，误操作代价高昂。ws-ckpt 允许 Agent（和用户）：

- 在风险操作前创建 COW 快照
- 按需回滚到历史检查点
- 比较检查点之间的差异
- 通过插件集成自动创建检查点

---

## 前置条件

- Linux（x86_64 或 aarch64）
- 工作区所在卷使用 btrfs 文件系统（用于原生 COW 快照），或任意文件系统（ws-ckpt 会自动创建 btrfs loop image）
- Agent 运行时：OpenClaw（>= 2026.4.24）或 Hermes（Plugin 模式）

---

## 安装

### 方式一：anolisa CLI（推荐）

```bash
sudo anolisa --install-mode system install ws-ckpt
```

### 方式二：YUM（Alinux，需配置 ANOLISA YUM 源）

```bash
sudo yum install ws-ckpt
```

| RPM | 内容 |
|---|---|
| `ws-ckpt` | 兼容聚合包：对下列三个包的精确 version/release 依赖 |
| `ws-ckpt-core` | CLI、daemon、配置、服务 unit 和生命周期、许可证及文档 |
| `ws-ckpt-plugins` | OpenClaw/Hermes bundle 及检测、注册、卸载脚本；依赖同版本 core |
| `ws-ckpt-skills` | 内置 checkpoint skill；依赖同版本 core |

只需要服务和 CLI 时，选择 `sudo yum install ws-ckpt-core`，按需添加 plugins
或 skills。core 安装会 enable/restart 服务，随后用
`systemctl status ws-ckpt.service` 确认状态。框架插件仍由实际 Agent 用户另行注册。
本地 RPM 通过 `yum install /absolute/path/to/matching-rpms/*.rpm` 在同一事务中
安装或升级，目录内应只放匹配 version/release 的产物集合。

### 方式三：源码编译（开发者）

在 Linux 的仓库根目录执行：

```bash
make -C src/ws-ckpt build
```

可执行文件位于 `src/ws-ckpt/src/target/release/ws-ckpt`。构建完成后，如需安装到系统：

```bash
sudo make -C src/ws-ckpt install
```

---

## 插件安装

**使用 OpenClaw 2026.8.1 至 2026.9.3 时，请在安装插件前**升级到 2026.9.4 或更高版本，
或在 `~/.openclaw/ws-ckpt.json` 中将 `workspace` 设为 OpenClaw 从未登记过的独立项目目录。
如果设置了 `OPENCLAW_STATE_DIR`，请将 `ws-ckpt.json` 放在该目录下。
自动检查点会为所选目录创建快照。

这些版本不支持由 ws-ckpt 接管 OpenClaw 已登记的活动工作区。即使尚未开启
`autoCheckpoint`，插件注册时也可能对默认目录 `~/.openclaw/workspace` 执行
`ws-ckpt init`。原目录被替换为符号链接后，解析出的实际路径会改变，可能导致所有
Agent 回合失败。显式将 `workspace` 设为同一目录也有此风险。其他受支持版本仍按默认方式
初始化工作区，开启 `autoCheckpoint` 后会在回合结束时自动创建快照。

如果回合已因 `workspace path alias points to a different current target` 失败，
请升级到 OpenClaw 2026.9.4 或更高版本，再运行 `openclaw doctor --fix`。
仅在核实新目标仍是原工作区后确认迁移。2026.8.1 至 2026.9.3 的 Doctor 无法修复此别名冲突。

为你的 Agent 运行时安装 ws-ckpt 插件：

```bash
# OpenClaw
ws-ckpt plugin install --runtime openclaw

# Hermes
ws-ckpt plugin install --runtime hermes

# 卸载
ws-ckpt plugin uninstall --runtime openclaw
```

`plugin install` 会先执行 detect 脚本检查前置条件（exit 2 = 缺前置依赖，中止；exit 1 = 未安装但可安装，继续），通过后再执行 install 脚本。脚本位于 `/usr/share/anolisa/adapters/ws-ckpt/<runtime>/`。

对于 Hermes，每次 `plugins enable` 或 `plugins disable` 调用的超时为 30 秒，随后最多再等待 5 秒便强制终止。启用失败或超时时，安装会保留插件链接并告警，待 Hermes 恢复响应后可手动执行 `hermes plugins enable ws-ckpt`。禁用失败或超时时，卸载会告警并继续删除本地插件、配置项及 skill。运行中的 gateway 可能仍需执行 `hermes gateway restart` 才能应用变更。这些时限仅适用于 Hermes CLI 调用，不是整个安装或卸载过程的时限。

OpenClaw 插件要求 OpenClaw >= 2026.4.24。在 2026.2.13 到 <2026.4.24 的版本上，回合结束自动快照不可用；安装会在修改插件或配置前以非零状态退出。请升级到 2026.4.24 或更高版本后重新安装。卸载的配置安全写入下限仍为 2026.2.13。OpenClaw >= 2026.9.1 使用条件配置写入；受支持且低于 2026.9.1 的版本仅在根配置不含 `$include` 时使用普通 JSON 写入，否则安装会在安装插件前中止，并要求升级 OpenClaw。版本无法解析、缺少写入能力或 allowlist 更新失败时，安装同样会中止，避免留下不完整的集成。卸载仍采用 best-effort：本地插件文件会被删除；若不存在安全的配置写入路径，则跳过 plugin unregister 和 allowlist 清理并输出告警。

如果通过 ANOLISA 管理 ws-ckpt 软件包，`anolisa adapter enable ws-ckpt openclaw` 也会为回合结束自动快照设置会话 hook 权限。

独立安装器会通过 `openclaw config set plugins.entries.ws-ckpt.hooks.allowConversationAccess true` 授予会话 hook 访问权限。重启运行中的 gateway 前，安装器会核对 CLI 和 daemon 配置路径均解析到安装目标配置；服务环境字段仅作可选的补充检查。重启可能打断正在执行的 Agent 回合，请在空闲时安装或更新。没有 gateway 运行时，安装会跳过重启并成功退出：授权已保存，下次使用此配置启动时生效，离线 `--local` 自动快照已就绪。若 gateway 正在运行或状态未核实，且无法确认重启目标，则需要手动重启对应实例；错误信息会指出缺失或不匹配的字段及配置路径。

若授权保存后重启失败，安装器会再次检查 gateway 状态。服务已停止或被移除，且没有 gateway 监听时，安装仍会成功退出并提示下次启动生效。配置非法、健康检查超时或 gateway 状态无法核实仍会导致非零退出；插件保持启用，权限也保留在磁盘上。恢复 gateway 服务后，请在空闲时使用相同的 `OPENCLAW_STATE_DIR` 和 `OPENCLAW_CONFIG_PATH` 设置，重新运行 `ws-ckpt plugin install --runtime openclaw`。重装会读取已保存的权限并重试重启。

---

## CLI 命令

| 命令 | 说明 |
|------|------|
| `ws-ckpt init -w <workspace>` | 初始化工作区 |
| `ws-ckpt checkpoint -w <workspace> [-s <snapshot-id>] [-m <message>] [--metadata <json>]` | 创建新检查点。省略 `-s` 时自动生成快照 ID。 |
| `ws-ckpt rollback -w <workspace> -s <snapshot> [--preview] [--json]` | 回滚到指定检查点，可选 JSON 输出 |
| `ws-ckpt rollback -w <workspace> -n <num-ancestors> [--json]` | 回滚 N 个祖先版本 |
| `ws-ckpt list [-w <workspace>] [--orphans] [--format table\|json] [--limit N] [--cursor TOKEN]` | 列出检查点；默认自动翻页 |
| `ws-ckpt diff -w <workspace> -f <from> [-t <to>] [--format text\|json]` | 显示文件变化；省略 `-t` 时与当前工作区比较 |
| `ws-ckpt delete [-w <workspace>] -s <complete-id> [--force]` | 删除指定检查点 |
| `ws-ckpt status [-w <workspace>] [--format table\|json]` | 查看工作区状态 |
| `ws-ckpt cleanup -w <workspace> [--keep 20]` | 清理旧检查点 |
| `ws-ckpt config [-g \| -w <workspace>] [--enable-auto-cleanup] [--auto-cleanup-keep <N\|Nd>]` | 查看/编辑配置 |
| `ws-ckpt plugin install --runtime openclaw\|hermes` | 安装运行时插件 |
| `ws-ckpt plugin uninstall --runtime openclaw\|hermes` | 卸载运行时插件 |
| `ws-ckpt recover (-w <workspace> \| --all) [--force]` | 将工作区恢复为普通目录，或还原中断初始化的备份 |
| `ws-ckpt unregister -w <workspace> [--force]` | 仅在子卷丢失时解除注册；不恢复数据 |
| `ws-ckpt reload` | 重载 daemon 配置 |
| `ws-ckpt daemon [--mount-path ...] [--socket ...] [--log-level ...]` | 启动 daemon 进程 |

在工作区根目录运行 `ws-ckpt diff -w . -f snap-001`，可以比较该快照与当前文件。
在工作区的直接子目录中，使用 `-w ..` 可指定同一个工作区。两种写法都以 CLI 进程的
实际工作目录为准。运行 `ws-ckpt rollback --guarded --json --check -w <registered_path>`
时，请使用完整的注册路径，包括路径末尾用于注册工作区的符号链接。

新建 checkpoint 的 ID 不得包含控制字符（例如换行或制表符）。已有此类 ID 的快照
仍可删除、回滚或 diff。`list` 表格会转义快照 ID、工作区路径和备注中的控制字符及
反斜杠；JSON 保留原始字段值，使用 JSON 转义。`status` 表格和命令回执也会转义
所显示的工作区路径及 ID 中的控制字符和反斜杠。

### 查询大量快照

`list` 内部使用按字节限制的游标分页。不指定 `--limit` 和 `--cursor` 时，CLI 会自动
跟随所有游标，并保持原有输出契约：JSON 输出单个数组，表格输出完整列表。若后续页面
失败，JSON 不会输出不完整数组，并以非零状态退出。

指定 `--limit` 或 `--cursor` 时只读取一页：

```bash
ws-ckpt list -w /home/user/projects/my-project --limit 1000 --format json
ws-ckpt list -w /home/user/projects/my-project --limit 1000 --cursor '<next_cursor>' --format json
ws-ckpt status -w /home/user/projects/my-project --format json
```

`--orphans` 同样使用分页，只返回恢复的 orphan 快照。续翻时必须保持该过滤条件不变。

显式分页的 JSON 是包含 `snapshots` 和 `next_cursor` 的对象。分页按
`(created_at, workspace_id, snapshot_id)` 升序排列。游标是不透明且带版本的，并绑定
原始工作区范围和第一页的上界（第一页观察到的最大键，而非当前时间）。上界之后
的新快照不会混入，位于上界内的并发插入以及
删除仍可能影响后续页。如需无变更的时点列表，应在遍历期间暂停 checkpoint 和 cleanup。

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

### 示例

```bash
# 初始化工作区
ws-ckpt init -w /home/user/projects/my-project

# 创建检查点
ws-ckpt checkpoint -w /home/user/projects/my-project -s snap-001 -m "before refactor"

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

# 清理旧检查点，保留最近 20 个
ws-ckpt cleanup -w /home/user/projects/my-project --keep 20

# 为工作区启用自动清理
ws-ckpt config -w /home/user/projects/my-project --enable-auto-cleanup --auto-cleanup-keep 7d
```

如果 daemon 返回了非预期的响应，文本格式的回滚预览会以非零状态退出，并在 stderr 报错。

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

### cleanup 中断后的快照恢复

重启后，daemon 会删除普通、未 pinned 快照的缺失记录，并修复父子链关系。
Pinned 快照和 guarded evidence 保留 unavailable 状态；`list` 显示缺失标记，
`diff` 返回 `SnapshotNotFound`。当目标 subvolume 已不存在时，`delete` 同样返回
`SnapshotNotFound`，删除普通记录并保留 guarded evidence。Pinned 记录仍需要
`--force`。

磁盘上存在而索引中缺失的快照目录会登记为 **pinned 的恢复孤儿**。
原来的保护状态、消息、metadata、创建时间和祖先关系均未知；显示的时间为恢复时间，
并非原始创建时间。Count/Age 清理会跳过这些快照，创建新 checkpoint 和再次重启后
保护仍然有效。若 ID 仍有 guarded receipt，则不会将身份未经验证的孤儿关联到该 ID。

可以单独查询恢复孤儿，将其与普通 pinned 快照区分；确认不再需要后再显式删除：

```bash
ws-ckpt list -w "/path/to/workspace" --orphans --format json
ws-ckpt delete -w "/path/to/workspace" -s "complete-snapshot-id" --force
```

省略 `-w` 可查询所有工作区的恢复孤儿。JSON 包含完整 `id`、`workspace` 和
`meta.pinned`，表格同样显示保护状态。恢复孤儿在显式删除前会持续占用磁盘空间。

**delete 只接受完整 ID**，带或不带 `-w` 都不会退回短前缀匹配，`--force` 也不例外。
若多个工作区存在相同的完整 ID，必须指定 `-w`。其他命令保留原有前缀匹配能力。
使用 `--orphans` 和精确删除语义时，请同步升级 CLI 和 daemon。

恢复只对账已完成的删除，不会继续执行中断前尚未完成的清理计划；
需要再次运行 `cleanup` 完成普通快照的保留清理。

### 恢复中断的初始化与悬空注册

恢复确认信息由 daemon 提供：别名、父目录软链接和 `..` 会解析到同一个已注册工作区。
提示显示其注册路径和恢复时将删除的快照目录数量，包括尚未记录在索引中的快照。
执行使用已解析的工作区 ID，并再次检查目标和删除集合；若发生变化，请重新运行命令
并确认新的预览。`--force` 跳过交互提示，但仍执行预览与校验。请同步更新 CLI 和
daemon；不支持恢复预览的旧 daemon 无法执行此 CLI 流程。

正常情况下，`recover` 将已注册工作区复制回普通目录，再删除受管子卷和快照。
虽然命令查询阶段会解析 CLI 传入的路径别名，但实际执行文件恢复时要求已注册工作区
的父目录路径全部为真实目录（不含符号链接分量），且在复制与发布期间保持不变；若
已注册路径的任一父目录分量为符号链接，或父目录在恢复过程中发生变更，`recover`
会 fail-closed 中止操作，既不沿符号链接写入，也不删除受管子卷与快照。
如果文件已恢复，但 daemon 无法保存更新后的注册记录，命令会报错退出并保留索引。
解决状态目录的写入问题后，运行 `ws-ckpt unregister -w <workspace>` 完成注销。

当 `init` 把工作区复制到 loop 后端或跨盘后端，以及 `recover` 将工作区复制回来时，只要目标文件系统支持空洞，磁盘镜像等稀疏文件就可以保持较低的实际磁盘占用。原来已分配空间的连续零字节也可能变成空洞。如果应用依赖预分配空间，请在恢复写入前检查副本的实际磁盘占用。

如果初始化被中断，按以下状态处理：

| 状态 | 处理方式 |
|------|----------|
| 只有 `<workspace>.pre-init-bak`，没有历史子卷 | 重新运行 `init`；它会先还原备份，再初始化。原路径必须不存在、为空目录或为 symlink。 |
| 未注册，但备份和迁移中的子卷都存在 | 运行 `recover -w <workspace>`，还原完整备份，保留可能不完整或包含较新内容的子卷及快照，并输出位置供检查。随后可以重新 `init`。 |
| 已注册，但 live 子卷已丢失 | `recover` 会明确报告缺失；运行 `unregister -w <workspace>` 解除悬空注册，保留仍存在的恢复资料。 |

恢复备份不会覆盖非空目录或普通文件。若原路径已有其他数据，先检查并移走这些数据。
已注册工作区恢复成功后若仍有 `.pre-init-bak`，会将其归档为
`.pre-init-bak.recovered`（位置已占用时追加数字后缀），保留内容并输出位置，
避免阻断下一次 `init`。若归档失败，提示会列出备份位置，需要先检查并移走备份再初始化。
`recover --all` 只处理已注册工作区；未注册的中断初始化必须通过原工作区路径指定。

```bash
ws-ckpt recover -w /path/to/workspace --force
```

`unregister` 接受已注册的路径或 workspace ID；当 live 子卷仍存在时会拒绝操作。
它不会恢复数据，也不会删除快照或 `.pre-init-bak`。原索引移至
`<state-dir>/indexes/<ws_id>.unregistered`，避免下一次初始化继承旧元数据；若该位置
已被占用，命令会拒绝覆盖。命令会列出实际存在的保留位置，供后续手工恢复或清理使用。
若 daemon 在归档索引后、持久化注销前退出，启动时会先还原该索引及其策略，
再加载仍在注册记录中的工作区。
仅指向缺失子卷的受管 symlink 会被移除，原路径上的其他文件或目录会保留。
若快照或索引归档仍占用旧 ID，下一次初始化会分配新的 ID。

```bash
ws-ckpt unregister -w /path/to/workspace --force
mkdir -p /path/to/workspace
ws-ckpt init -w /path/to/workspace
```

两条命令默认要求交互确认；`--force` 仅跳过确认，不允许覆盖冲突数据，也不会让
`unregister` 接受仍有 live 子卷的工作区。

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

---

## 服务启动失败

如果 daemon 无法绑定 Unix socket，会退出并报告包含 socket 路径的错误。
请检查配置的路径是否过长，以及该路径是否被目录占用。修复后，
打包的 systemd 服务可按失败重启策略重新启动 daemon。

systemd 服务在失败后等待 10 秒重试，5 分钟内最多启动 4 次（首次启动加 3 次重试）。达到限制后停止自动重启；此限制统计所有启动，不区分恢复失败和配置、环境错误。若每轮失败耗时较长、跨过计数窗口，仍可能继续重试。

先运行 `sudo journalctl -u ws-ckpt -n 100 --no-pager` 查看具体原因。修复原因后，运行 `sudo systemctl start ws-ckpt`。若仍提示启动频率受限，先执行 `sudo systemctl reset-failed ws-ckpt`清除启动计数，再重新启动。

## 配置

### Daemon 配置

daemon 配置文件位于 `/etc/ws-ckpt/config.toml`，为系统级 daemon 进程配置。

`backend.btrfs-loop.img_size` 是以 GiB 为单位的整数（1 GiB = 1024³ 字节），
最小值为 **5**，未配置时默认为 **30**。这是配置策略，不代表通用的 btrfs 安全容量保证。
首次创建仍受百分比上限和宿主可用空间约束。镜像大小修改在下次 daemon 重启时生效，
不会通过 reload 调整。

重启对账 loop 镜像大小时，如果失败发生在现有镜像仍确认处于挂载状态期间（例如缩容卸载前
或在线扩容调整失败），daemon 会记录告警并继续以当前镜像大小启动。如果缩容在卸载镜像之后
失败，或对账失败后挂载缺失、挂载状态无法核验，daemon 会中止启动（fail closed），而不会
在未挂载目录或暴露的下层挂载上继续运行。此时应保留现有镜像文件，查看日志并修复所报告的
原因（见[服务启动失败](#服务启动失败)），然后再重启服务。

配置文件非法时 daemon 停止启动，不会用默认值替换其他设置。CLI 在保存前校验
更新后的完整配置，非法更新不会改写原文件。修复旧配置中的越界值而保留其他设置，例如：

```bash
ws-ckpt config -g --img-size 30
```

TOML 语法或字段类型错误仍需手工修正。daemon 未运行时，合法的修正会保存到文件，
但 CLI 可能因无法核验 daemon 配置而以非零退出。重启前修复所有非法字段，并按工作区
及保留历史的实际需求选择镜像容量。

不存在用户侧全局配置文件。插件各自的自动检查点行为在下文单独配置。

### 存储后端选择

如需指定某个原生 btrfs 文件系统，编辑 `/etc/ws-ckpt/config.toml`：

```toml
[backend]
type = "btrfs-base"

[backend.btrfs-base]
btrfs_mount = "/data"
```

`btrfs_mount` 是绝对路径的**挂载点**，不是设备或数据目录。该目录必须已经存在，
在 `/proc/mounts` 中有精确匹配项，文件系统为 btrfs，并以读写方式挂载。
daemon 还会检查实际文件系统类型和只读标志。数据存放在 `/data/ws-ckpt-data`，
不要把此子目录填入配置。指定路径不存在、未挂载、不是 btrfs 或只读都会报错，
即使系统还有其他可用 btrfs 挂载也不会自动替换。

后端类型和存储位置分别选择：

- `[backend] type = "auto"` 沿用 `/var/lib/ws-ckpt/state.json` 中记录的后端类型。
  显式指定 `btrfs-base` 或 `btrfs-loop` 会在重启时覆盖该类型。
- BtrfsBase 的位置优先级为：显式 `btrfs_mount` > 由持久化 `data_root` 推导的挂载点。
  只有新选择后端、没有可恢复的 BtrfsBase 根目录时才检测。首次 `auto` 安装指定
  挂载点也会选用 BtrfsBase；已有 BtrfsLoop 安装在类型仍为 `auto` 时不会因此切换。
- 首次检测按内核挂载表顺序选择第一个可写的物理 btrfs 挂载，排除 loop 设备。
  存在多个候选时，日志列出所有设备、挂载点及最终选择，并建议显式指定。
  检测使用一次读取的挂载表，同一路径有多层挂载时以最后一个精确项为准。
  实时验证失败的候选会按顺序跳过；全部不合格时，首次 `auto` 安装使用 BtrfsLoop。

重启时，记录的 BtrfsBase 挂载点必须仍在原路径挂载。把它移动到其他位置，
不会触发自动寻找新位置。这里识别的是路径，不是文件系统 UUID 或设备：
同一路径改挂另一文件系统，由操作者负责确认。旧 manifest 将数据目录同时写入
两个路径字段的格式仍受支持，恢复依据是 `data_root`。

修改显式挂载点表示有意切换根目录，会警告但不会作为隐式漂移拒绝。
显式切换后端类型同样不会接管旧后端数据。两种情况下，旧快照都不再可见，
启动时的 reconciliation 可能清除 `/var/lib/ws-ckpt/indexes` 中未 pinned 的快照记录。
**切回原位置不会恢复已清除的记录**，消息、创建时间和父子链均会丢失；原位置上仍存在的
快照子卷会作为 pinned 的[恢复孤儿](#cleanup-中断后的快照恢复)重新出现，不参与自动清理，
需用 `ws-ckpt list --orphans` 查看并显式删除。有意切换前应停止 daemon，备份 manifest、
索引和快照数据。此设置不会迁移任何数据。

CLI 与 daemon 应使用同一构建版本一同升级；reload 回复包含扩展后的后端配置。
升级或修改后端设置后，执行 `sudo systemctl restart ws-ckpt`。
`ws-ckpt reload` 会提示挂载点配置有变化，但重启前继续使用原根目录。
`ws-ckpt daemon --mount-path` 只配置 BtrfsLoop，不选择 BtrfsBase 文件系统。
配置格式错误或无法读取 `state.json` 会中止启动，不会默默使用默认后端。
应先修复配置或恢复原挂载和状态，再重试；删除 manifest 会重新选择后端，不是恢复步骤。

### OpenClaw 插件配置

```json
// ~/.openclaw/ws-ckpt.json
{
  "autoCheckpoint": true,
  "workspace": "/home/user/projects/my-project"
}
```

将 `workspace` 设为工作区路径或已注册的工作区 ID。
使用默认目录 `~/.openclaw/workspace` 前，请查看[OpenClaw 版本限制](#插件安装)。

如果更新保存了新目标并返回初始化警告，配置仍会显示新目标。新工作区就绪前，
未指定工作区的创建检查点、回滚、回滚预览和删除快照操作会报错，插件也会跳过自动检查点。
显式传入 `workspace` 的操作仍使用指定目标。工作区初始化仍在进行或已失败时，
`ws-ckpt-list`、`ws-ckpt-diff` 和 `ws-ckpt-status` 也会报告配置的默认工作区未就绪。
如果插件注册或环境检查失败，这些工具会提示插件不可用。

解决警告所报告的问题后，在目标目录之外的会话中，请 Agent 将默认工作区重新设为同一路径或 ID。
例如，可以说「请把默认工作区重新设为 `/projects/b`」。Agent 会重试初始化，成功后即可恢复默认操作。

自动检查点已启用且默认工作区就绪时，OpenClaw 每轮结束都会解析配置中的工作区 ID，
即使没有待处理的回滚跳过记录。查询失败时，OpenClaw 会记录错误并跳过本轮检查点。

OpenClaw 和 Hermes 同步 `cronSchedules` 时，会管理使用插件生成的快照 ID、消息和 cron 元数据的条目。给手动设置的夜间任务指定自己的快照 ID 或消息，就可以在同一工作区保留独立的快照计划。

定时快照支持路径中含 `%` 的工作区。但如果路径里 `%` 前紧跟字面量反斜杠（例如
`/data/a\%b`），这是永久限制：cron 会吞掉 `%` 前的反斜杠，任何 crontab 行都无法把
该路径原样传给 `ws-ckpt`。为这类工作区添加或设置定时计划会失败，重试也无效；请重命名
目录，或改用 `%` 前没有反斜杠的路径。删除计划仍然可用：把 `cronSchedules` 设为空列表
或迁移到其他工作区时，插件会删除它为该路径生成的条目，并保留其他 crontab 行。如需手动
清理，执行 `crontab -e`，删除该路径对应的 `ws-ckpt checkpoint -w` 行；crontab 中 `%`
前的反斜杠会显示为两个（`-w '/data/a\\%b'`）。

### Hermes 插件配置

Hermes 同步计划时，从 Agent 的 `PATH` 查找 `ws-ckpt`，并将可执行文件的绝对路径
写入 crontab。使用自定义安装前缀时，先将其 `bin` 目录加入该 `PATH`。
如果找不到 CLI，同步失败并保留现有 crontab；删除计划不要求程序仍已安装。

```bash
hermes config set plugins.ws-ckpt.workspace /home/user/projects/my-project
```

### 回滚后的自动检查点

插件成功执行非预览回滚后，仅跳过被恢复工作区在下一次轮次结束时的自动检查点。
例如，显式回滚工作区 B 后，配置中的工作区 A 仍会正常创建自动检查点。
如果在 hook 执行前切换工作区，仅当 hook 实际操作的是本轮已恢复的工作区时才会跳过。
匹配的轮次结束 hook 会清除待消费的跳过记录，即使自动检查点已关闭或插件不可用。
预览和失败的回滚不会设置跳过记录。

OpenClaw 将回滚工具绑定到宿主提供的 `sessionKey`；工具工厂还提供 `sessionId` 时，
会同时绑定该标识。其他会话的 `agent_end` 不会消费这份状态。OpenClaw 2026.2.13 的
工具工厂不提供 `sessionId`，因此兼容路径仅使用 `sessionKey`，无法区分复用该 key 的重置。
新版上下文带有 `sessionId` 时可区分这些会话实例。宿主没有提供 `sessionKey` 时，回滚仍可执行，
但不会设置跳过记录；缺少会话身份的 hook 也不会清除其他会话的记录。工具工厂不提供 `runId`，
所以本机制不区分同一会话内的并发运行。待消费状态保留在内存中，直到匹配的轮次结束或插件进程退出。

Hermes 将回滚工具绑定到宿主传给工具 handler 和 `on_session_end` 的 `session_id`。
其他会话的轮次结束不会消费这份状态；没有 `session_id` 的轮次结束也不会清除其他会话的记录。
Hermes 自 2026.6.19 起向工具 handler 传递 `session_id`；更早的版本上回滚仍可执行，
但不会设置跳过记录，下一次轮次结束时正常创建自动检查点。待消费状态保留在内存中，
直到该会话的下一次轮次结束或插件进程退出。

回滚可以使用工作区 ID 或注册路径。没有路径分隔符的参数（`.` 和 `..` 除外）会在非预览回滚前
通过 `ws-ckpt status -w <selector> --format json` 解析。查询失败时插件会跳过回滚。
请检查 daemon 状态，或改用注册的绝对路径。

启用自动检查点后，Hermes 会在会话开始和每次轮次结束时解析配置中的工作区。如果未配置工作区、工作区无法解析，或当前目录位于该工作区内，Hermes 会跳过这一次快照并记录原因。裸工作区 ID 始终按 ID 处理。下次触发 hook 时会重新检查。daemon 恢复工作区解析且当前目录位于工作区外后，自动快照会恢复，无需重启 Hermes。

经典 CLI 的终端可显示跳过诊断。Gateway 用户可查看网关日志，也可用 `ws-ckpt-config view` 查询当前进程是否启用了自动检查点。手动配置的 `autoCheckpoint: false` 会继续保持关闭。

使用注册路径可跳过工作区 ID 查询。查询和实际操作是独立的 daemon 请求，工作区可能在两者之间被注销或重新注册。

使用路径时，请使用工作区的注册路径，包括路径末尾的符号链接，而不是链接所指向的当前快照目录。
父目录别名和等价路径写法仍表示同一个注册路径。

### Hermes 快照列表分页

快照历史较大时，使用现有 `ws-ckpt-list` 工具请求有数量上限的第一页，
之后按需读取下一页：

```json
{"limit":20}
```

成功响应为 JSON 字符串，内容是
`{"success":true,"snapshots":[...],"next_cursor":"..."}`。将返回的游标原样传入下一次调用：

```json
{"limit":20,"cursor":"<next_cursor>"}
```

只有 `next_cursor:null` 表示遍历结束。短页或空页仍可能带有续页游标。
续页期间保持配置的工作区不变。`limit` 必须是 1 至 10000 的整数；布尔值、
小数、字符串和显式 null 均无效。`cursor` 必须是非空字符串，显式 null 无效。
仅传游标时沿用 CLI 的默认页大小 1000。

两个键都不传时，`{}` 保留完整表格及原有
`{"success":true,"output":"..."}` 响应。显式分页只执行一次 CLI 调用，
返回 `snapshots` 和 `next_cursor`，不添加 `output` 包装，也不自动遍历。
分页需要支持该功能的 CLI 和匹配的 daemon；这里不指定未经验证的最低发行版本。
CLI 缺失、不支持参数、游标无效或跨工作区、daemon 故障、超时及分页输出格式异常，
均返回 `{"success":false,"error":"..."}`，不会重试完整列表。

每个快照对象均原样保留，包括嵌套 `meta`、未知字段、`detail:"summary"`
和 `omitted_fields`；省略的字段保持不存在。`elapsed_secs` 等 CLI 顶层附加字段
会被忽略。条目数量上限不取代 daemon 的字节预算，因此仍可能出现摘要条目和短页。
分页沿用快照列表的升序及弱一致性：创建或删除快照期间，列表不是固定时间点的视图。
此选项不修改 checkpoint/rollback 状态或插件配置。OpenClaw 的列表工具保持原行为。

### CLI 配置

配置分两层：**全局**（`/etc/ws-ckpt/config.toml`，daemon-wide 默认值）与**局部**（per-workspace `policy.toml` 覆盖）。`ws-ckpt config` 不带 scope 时打印只读概览；`-g` 查看/修改全局；`-w` 仅可覆盖 `auto_cleanup` 与 `auto_cleanup_keep`，其余字段（interval / image / health check）为 daemon-wide，只能通过 `-g` 设置；`-w <workspace> --reset` 删除该工作区的覆盖，回退到沿用全局。

设置 `ws-ckpt config -g --health-check-interval 0` 会关闭周期健康诊断。daemon 仍以
默认的 300 秒间隔刷新 advisory 缓存，并在工作区或全局配置变更后刷新。CLI 告警为尽力而为：在尚无完整样本或上次成功
样本超过 600 秒时，CLI 会跳过告警。

```bash
# 启用自动清理，保留 7 天内的检查点
ws-ckpt config -w /home/user/projects/my-project --enable-auto-cleanup --auto-cleanup-keep 7d

# 全局配置
ws-ckpt config -g --enable-auto-cleanup --auto-cleanup-keep 20
```

全局配置文件的读取方是 daemon，因此 `config -g` 不止于写文件：写入 `/etc/ws-ckpt/config.toml` 后，它会请求 daemon 重载，并把 daemon 实际加载到的配置与刚写入的逐项比对。只要有任何不一致，命令会列出每个差异字段并以非零退出，而不是报成功。如果连接在收到回复前断开，本地配置文件已经保存。命令会以非零状态退出，提示无法确认 daemon 是否已加载这些设置。

这一点在 Kubernetes sidecar 部署中尤其重要：CLI（app 容器）与 daemon 运行在不同容器、各自独立的文件系统里。需把 `/etc/ws-ckpt` 挂到两容器共享的卷上（`emptyDir` 即可）；否则每一条 `config -g` 设置都会静默停留在 daemon 的内置默认值。随附的 `k8s-sidecar-example.yaml` 已经接好了这个共享卷。

---

## 重要注意事项

> **警告**：ws-ckpt 配置的工作区路径**不能**是：
> - 根路径（`/`）
> - daemon mount_path 内部的路径
> - 活跃的挂载点（见下文）
> - Agent 启动目录或其父目录（在 plugin 层校验）
>
> 这些约束由 daemon 代码强制执行。使用无效路径将被拒绝。

### 工作区根目录不能是挂载点

初始化工作区时会把原目录改名后作为备份，而 `rename(2)` 对「自身是挂载点」的目录会返回
`EBUSY`。这与文件系统类型无关，不只是 FUSE。

最常见的情况是 in-place 模式的 SkillFS 挂载 —— 此时 source 和 mountpoint 是同一个目录。
先卸载再操作：

```bash
skillfs stop /path/to/workspace      # in-place SkillFS 挂载
fusermount3 -u /path/to/workspace    # 其他 FUSE 挂载
```

该约束作用于 `init`，以及在未纳管路径上首次执行的 `checkpoint`（会自动初始化）。工作区
初始化完成之后，后续的 `checkpoint`、`rollback`、`list`、`diff` 都不受影响。

被拒绝的只有工作区根目录本身。工作区**内部**的嵌套挂载不会阻止 `init`，但结果通常不是
你想要的：挂载会留在 `init` 改名移走的备份目录上，新工作区里只有挂载内容的普通副本 ——
后续写入落在副本上而不是挂载的文件系统里，两边会静默分叉。初始化前先卸载嵌套挂载，
或让挂载点保持在工作区目录树之外。

### 回滚 OpenClaw 工作区可能触发安全阻断

OpenClaw 会把工作区 setup 状态记录在工作区之外。恢复较旧快照后，工作区内容可能与
OpenClaw 近期状态不一致，此时 OpenClaw 会停止运行，而不是重新种入文件：

```
WorkspaceVanishedError: OpenClaw workspace appears to have disappeared ...
Refusing to reseed BOOTSTRAP.md over a recently attested workspace.
```

一次 agent 对话成功后，建议立即创建并记录一个基线 checkpoint：

```bash
ws-ckpt checkpoint -w /path/to/workspace
```

相比首次成功对话之前的快照，恢复时应优先选择这个 checkpoint，或之后已经用 agent 验证过的
checkpoint。OpenClaw 会把工作区内容与版本相关的 setup 状态组合判断。任何单个文件
（包括 BOOTSTRAP.md）的存在都不能单独证明快照一定会被接受。恢复后，运行使用该工作区的
OpenClaw agent，确认不再出现 `WorkspaceVanishedError` 即可；后续 provider、凭据或 runtime
错误应单独处理。

以下恢复步骤只适用于已经复现的版本。其他 OpenClaw 版本应使用该版本自带的恢复说明，不要
根据相邻版本推断。

- OpenClaw 2026.7.1（使用文件存储 attestation）：删除该工作区的
  attestation 文件。首先从 agent 的启动命令、service 或部署配置中取得该 agent 进程实际
  使用的 effective home 与状态目录。不要根据恢复 shell 的 `$HOME` 猜测，也不要通过扫描
  `.openclaw*` 目录推断。例如，以
  `OPENCLAW_HOME=/srv/oc openclaw --profile team ...` 启动的 agent 通常使用 `/srv/oc` 和
  `/srv/oc/.openclaw-team`；显式配置的 `OPENCLAW_STATE_DIR` 优先级更高。

  以下命令会提示输入这三个准确的绝对路径，只检查已验证版本使用的三个位置，并仅删除带有
  OpenClaw attestation marker 的文件；如果没有删除任何有效记录，命令会失败退出：

  ```bash
  IFS= read -r -p 'Workspace path used by the agent: ' WS
  IFS= read -r -p 'Effective OpenClaw home: ' OC_HOME
  IFS= read -r -p 'Effective OpenClaw state directory: ' OC_STATE_DIR
  node - "$WS" "$OC_HOME" "$OC_STATE_DIR" <<'NODE'
  const crypto = require("crypto");
  const fs = require("fs");
  const path = require("path");

  const HEADER = "openclaw-workspace-attestation:v1\n";
  const MAX_BYTES = 2048;
  const [workspaceInput, homeInput, stateDirInput] = process.argv.slice(2);
  const inputs = [workspaceInput, homeInput, stateDirInput];
  if (inputs.some((value) => !value || !path.isAbsolute(value))) {
    console.error("Workspace, effective home, and state directory must be absolute paths.");
    process.exit(1);
  }

  const workspace = path.resolve(workspaceInput);
  const home = path.resolve(homeInput);
  const stateDir = path.resolve(stateDirInput);
  const hash = crypto.createHash("sha256").update(workspace).digest("hex");
  const targets = [...new Set([
    path.join(stateDir, "workspace-attestations", `${hash}.attested`),
    path.join(home, ".clawdbot", "workspace-attestations", `${hash}.attested`),
    `${workspace}.attested`,
  ])];

  let removed = 0;
  let failed = false;
  for (const target of targets) {
    let stat;
    try {
      stat = fs.lstatSync(target);
    } catch (error) {
      if (error.code === "ENOENT") {
        console.log(`not present: ${target}`);
      } else {
        failed = true;
        console.error(`FAILED: ${target} (${error.message})`);
      }
      continue;
    }

    if (!stat.isFile() || stat.size > MAX_BYTES) {
      console.log(`skipped: ${target} (not an OpenClaw attestation file)`);
      continue;
    }

    let content;
    try {
      content = fs.readFileSync(target, "utf8");
    } catch (error) {
      failed = true;
      console.error(`FAILED: ${target} (${error.message})`);
      continue;
    }
    if (!content.startsWith(HEADER)) {
      console.log(`skipped: ${target} (not an OpenClaw attestation file)`);
      continue;
    }

    try {
      fs.unlinkSync(target);
      removed += 1;
      console.log(`removed: ${target}`);
    } catch (error) {
      failed = true;
      console.error(`FAILED: ${target} (${error.message})`);
    }
  }
  if (failed || removed === 0) {
    if (removed === 0) {
      console.error("No valid attestation record was removed; verify all three input paths.");
    }
    process.exit(1);
  }
  NODE
  ```

  删除后，运行使用该工作区的 OpenClaw agent。如果仍被阻断，应核对三个输入值，而不是继续
  删除其他状态目录。

- OpenClaw 2026.8.1（使用 SQLite 存储 attestation）：不要修改 SQLite 数据库，也不要依赖
  其私有 schema。回滚到一次成功 agent 对话后创建的 checkpoint，然后重试 agent：

  ```bash
  ws-ckpt rollback -w /path/to/workspace -s <known-good-snapshot-id>
  ```

  如果没有已知可用的 checkpoint，目前没有能够立即、无破坏地只解除这个工作区阻断的命令。
  错误信息还会提到 `openclaw reset --scope full`，但该命令会删除所有 agent workspace 和
  整个 OpenClaw 状态目录，包括凭据、会话及已安装的 plugin，因此不建议用于本场景。

---

## 自然语言用法（Agent 驱动）

安装 ws-ckpt skill 后，Agent 可通过自然语言操作检查点：

| 意图 | 示例表达 |
|------|----------|
| 创建检查点 | "保存工作区"、"开始前先做个快照" |
| 回滚 | "撤销所有修改"、"恢复到上一个好的状态" |
| 列出检查点 | "显示所有保存的状态"、"列出我的检查点" |
| 差异对比 | "上次保存后改了什么？" |

---

## 常见问题

**Q：文件系统不是 btrfs 怎么办？**
A：ws-ckpt 会在宿主文件系统上创建 btrfs loop image 并进行 loop mount，在任意文件系统类型上提供完整的 COW 快照功能。

**Q：能同时管理多个工作区吗？**
A：可以。每条命令通过 `-w` 指定工作区路径，或通过插件配置管理多个工作区。

**Q：检查点占用多少磁盘空间？**
A：使用 btrfs COW 时，仅存储变更的块。每个检查点的典型开销 < 工作区大小的 5%。
