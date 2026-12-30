# ws-ckpt 恢复与排障

[English](../../en/ws-ckpt/troubleshooting.md)

服务启动失败、操作中断或恢复工作区后被 Agent 阻断时，可按本页处理。
常规命令用法见[CLI 参考](cli-reference.md)；首次使用请从[快速入门](index.md)开始。

## 服务启动失败

如果 daemon 无法绑定 Unix socket，会退出并报告包含 socket 路径的错误。
请检查配置的路径是否过长，以及该路径是否被目录占用。修复后，
打包的 systemd 服务可按失败重启策略重新启动 daemon。

systemd 服务在失败后等待 10 秒重试，5 分钟内最多启动 4 次（首次启动加 3 次重试）。达到限制后停止自动重启；此限制统计所有启动，不区分恢复失败和配置、环境错误。若每轮失败耗时较长、跨过计数窗口，仍可能继续重试。

先运行 `sudo journalctl -u ws-ckpt -n 100 --no-pager` 查看具体原因。修复原因后，运行 `sudo systemctl start ws-ckpt`。若仍提示启动频率受限，先执行 `sudo systemctl reset-failed ws-ckpt`清除启动计数，再重新启动。

配置非法或存储后端选择有误时，参见[配置](configuration.md)。

### 启动告警：工作区条目处于异常状态

重启时，daemon 仅在注册路径的父目录链全部为真实非 symlink 目录且路径本身缺失
（`ENOENT`）时重建工作区 symlink。如果该路径已存在且处于异常状态（损坏或目标失配的
symlink、普通文件或目录），daemon 会保留磁盘上的现有条目不做修改，并记录以下告警之一：

```text
workspace entry "<workspace>" (<ws_id>) exists in an abnormal state (<reason>); preserving on-disk entry untouched.
workspace entry "<workspace>" (<ws_id>) already exists in an abnormal state; preserving on-disk entry untouched.
```

在条目恢复正常前，该工作区处于悬空状态（定向 `status`、`checkpoint` 和 `rollback`
请求会被拒绝；写监控 watcher 也可能未能挂起，但若异常条目是替换目录，其仍可能挂载
watcher 并使 `workspaces_without_watcher` 为空）。按告警日志中输出的工作区路径、
`<ws_id>` 和期望的 live 子卷路径，执行以下步骤处理：

1. 查看启动告警日志，检查当前磁盘条目并确认期望的 live 子卷目标：

   ```bash
   sudo journalctl -u ws-ckpt -n 100 --no-pager
   ls -ld /path/to/workspace /path/to/expected-subvolume
   ```

2. 确认 `/path/to/workspace` 的各级父目录均为真实目录（而非 symlink），然后根据需要
   二选一处理：

   - **修复 symlink 并继续由 ws-ckpt 纳管**：先创建新的同级备份目录并将异常条目移入
     其中（保留其中可能存在的普通文件或目录数据以便核对，且避免覆盖此前的备份；若任一
     命令失败，请立即停止），重新创建指向已确认 live 子卷的 symlink，重启 daemon，并
     确认定向查询 `ws-ckpt status -w <ws_id> --format json` 执行成功且 `<ws_id>` 未出现
     在 `workspaces_without_watcher` 中：

     ```bash
     backup=$(mktemp -d -- /path/to/workspace.abnormal.XXXXXXXX) && mv -- /path/to/workspace "$backup/entry" && \
       ln -s -- /path/to/expected-subvolume /path/to/workspace && \
       sudo systemctl restart ws-ckpt && \
       ws-ckpt status -w <ws_id> --format json
     ```

   - **退出 ws-ckpt 纳管（会删除全部快照）**：仅当你希望将该工作区还原为独立普通目录
     并删除全部快照时使用。先停止使用该工作区的任务，创建新的同级备份目录并将异常条目
     移入其中（若任一命令失败，请立即停止），再按 `<ws_id>` 执行 `recover`：

     ```bash
     backup=$(mktemp -d -- /path/to/workspace.abnormal.XXXXXXXX) && mv -- /path/to/workspace "$backup/entry" && \
       ws-ckpt recover -w <ws_id>
     ```

## 中断后的恢复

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

**执行 `recover` 前，先停止工作区内的任务，并让进程离开该目录。** `recover` 不检查
工作区内的进程 cwd，恢复可能使这些进程的工作目录失效。请自行核对
（例如 `lsof +D <workspace>` 或 `/proc/*/cwd`）；`--force` 还会跳过包含此风险的交互提示。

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
| 原工作区路径不存在，只剩 `<workspace>.pre-init-bak`，没有历史子卷 | 先运行 `ws-ckpt recover -w <workspace>` 还原备份，再运行 `ws-ckpt init -w <workspace>`。 |
| 原工作区路径是空目录或软链接，且有 `<workspace>.pre-init-bak`，没有历史子卷 | 重新运行 `ws-ckpt init -w <workspace>`，命令会先还原备份，再初始化。 |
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

## 重要注意事项

> **警告**：ws-ckpt 配置的工作区路径**不能**是：
> - 根路径（`/`）
> - daemon mount_path 内部的路径
> - 活跃的挂载点（见下文）
> - Agent 启动目录或其父目录（在 plugin 层校验）
>
> `/`、daemon mount_path 内部路径和活跃挂载点由 daemon 拒绝；Agent 启动目录及其父目录由插件校验。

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

## 常见问题

**Q：文件系统不是 btrfs 怎么办？**
A：ws-ckpt 会在宿主文件系统上创建 btrfs loop image 并进行 loop mount，在任意文件系统类型上提供完整的 COW 快照功能。

**Q：能同时管理多个工作区吗？**
A：可以。每条命令通过 `-w` 指定工作区路径，或通过插件配置管理多个工作区。

**Q：检查点占用多少磁盘空间？**
A：btrfs COW 快照与 live 工作区共享未修改的数据块，创建时不会复制全部文件内容。
后续写入会分配新块，而快照保留旧块；实际占用取决于变更量、元数据和保留历史，
没有固定的百分比保证。应监测后端文件系统的实际使用量，并按需配置保留策略。

[返回快速入门](index.md)
