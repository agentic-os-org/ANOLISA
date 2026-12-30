# 操作系统备份与恢复

适用范围：完整系统备份、磁盘镜像、分区快照、系统状态、裸机恢复。

> 适用系统：Alibaba Cloud Linux 4 (ALinux 4) / 纯命令行 / x86_64 / aarch64

---

## 操作前注意事项

- 系统级备份/恢复通常需要 **root 权限**
- 使用 `dd` 对系统盘操作时，须**从 Live 环境或挂载备用根**进行，不能在运行中的系统上直接操作目标分区
- 操作前用 `lsblk` 确认磁盘/分区标识，**绝对不能搞错设备名**
- 恢复操作会**完全覆盖目标磁盘**，无法撤销

---

## 工具选择指南

| 工具 | 适用场景 | ALinux 4 安装方式 |
|---|---|---|
| `restic` | 增量加密备份，支持本地/OSS/SSH | `yum install restic` |
| `tar` | 系统文件打包，无需额外工具 | 预装 |
| `dd` | 原始磁盘/分区镜像 | 预装 |
| LVM 快照 | 逻辑卷即时快照（需使用 LVM） | 预装（`lvm2`） |
| `rsync` | 增量文件同步备份 | `yum install rsync` |

---

## 方法一：restic（推荐——增量加密备份）

### 安装与初始化

```bash
sudo yum install -y restic

# 创建密码文件（比在脚本中硬编码密码安全得多）
# 生成后请妥善保管此文件，丢失密码将无法恢复备份
sudo sh -c 'echo "你的强密码" > /root/.restic-password'
sudo chmod 600 /root/.restic-password

# 在本地初始化备份仓库
sudo restic init \
    --repo /backups/system-repo \
    --password-file /root/.restic-password
```

### 备份整个系统

```bash
# 排除虚拟文件系统和临时目录的内容（/proc /sys /dev /run /tmp 等不含需要备份的持久数据）
# 写成 /proc/* 可保留空目录，恢复后的系统需要这些挂载点
backup_host=${RESTIC_HOST:-$(uname -n)}
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    backup / \
    --host "${backup_host:?无法确定备份主机}" \
    --exclude='/proc/*' \
    --exclude='/sys/*' \
    --exclude='/dev/*' \
    --exclude='/run/*' \
    --exclude='/tmp/*' \
    --exclude='/mnt/*' \
    --exclude='/media/*' \
    --exclude=/lost+found \
    --exclude=/backups \
    --tag "full-system"

# 查看所有快照
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    snapshots

# 查看统计信息
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    stats
```

### 查看系统快照

共享仓库里的最新快照可能来自另一台主机，或来自刚完成的定时任务。
先列出备份路径包含 `/` 的快照，向用户核对**原主机名、时间、标签和快照 ID**。
救援环境的主机名可能与原主机不同。

```bash
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    snapshots --path /
```

### 从 restic 恢复

在同一 Bash 会话中将 `RESTORE_ID` 设为上一步确认的 ID（列表中的唯一短 ID 或完整 ID），
并设置 `RESTORE_SCOPE` 选择恢复范围。不要用 `latest`。目标目录中的已有文件可能被覆盖，
请先核对目录，得到用户确认后再执行。

- `RESTORE_SCOPE=system` 将整个快照恢复到 `/mnt/restore`。
- `RESTORE_SCOPE=etc` 仅将 `/etc` 恢复到 `/tmp/etc-restore` 下。
- `RESTORE_SCOPE=bare-metal` 只用于下方裸机恢复的第 2 步，目标分区须已挂载到 `/mnt`。

```bash
(
    set -euo pipefail
    if [[ ! ${RESTORE_ID:-} =~ ^[0-9a-f]{8,64}$ ]]; then
        echo "请指定已确认的快照 ID（RESTORE_ID）" >&2
        exit 2
    fi
    case "${RESTORE_SCOPE:-}" in
        system) args=(--target /mnt/restore) ;;
        etc) args=(--include /etc --target /tmp/etc-restore) ;;
        bare-metal)
            mountpoint -q /mnt || { echo "请先核对并挂载目标分区到 /mnt" >&2; exit 1; }
            args=(--target /mnt)
            ;;
        *) echo "请设置 RESTORE_SCOPE 为 system、etc 或 bare-metal" >&2; exit 2 ;;
    esac
    sudo restic -r /backups/system-repo \
        --password-file /root/.restic-password \
        restore "$RESTORE_ID" "${args[@]}"
)
```

### 快照清理策略

手动备份和下方的定时任务共用仓库。restic 默认按主机和路径分组，清理时可能只保留当天较新的定时快照，删除手动快照。
清理时请指定备份时的主机名、路径和标签。若设置了 `RESTIC_HOST`，请沿用备份时的值。
先预览本机 `/` 的 `full-system` 快照，确认待删除列表后再去掉 `--dry-run` 执行。

```bash
# 保留策略：7 个每日 + 4 个每周 + 3 个每月，同时清理孤立数据块
backup_host=${RESTIC_HOST:-$(uname -n)}
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    forget \
    --host "${backup_host:?无法确定备份主机}" --path / --tag full-system \
    --dry-run \
    --keep-daily 7 \
    --keep-weekly 4 \
    --keep-monthly 3 \
    --prune

# 验证仓库数据完整性
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    check
```

---

## 方法二：tar 全量系统打包

可离线执行。备份端和救援环境都需要支持 `--acls` 和 `--xattrs` 的 GNU tar，文件系统也要支持相应属性。
例如，报表目录通过默认 ACL 限制新文件的访问权限。只保留权限位时，恢复后生成的新报表可能对更多用户可读。

系统运行时，日志等文件常在读取过程中变化。此时 tar 会列出这些文件并返回 1，其余文件已写入归档。
脚本完整读取归档后仍会发布，并以 `[WARN]` 提示。返回 2 及以上或归档无法读完时不发布。
请核对列出的文件：日志通常可以接受，数据库和虚拟机镜像等文件可能前后不一致，应停止写入后重试，或另用数据库导出、LVM 快照备份。

```bash
#!/bin/bash
set -euo pipefail
if [[ -n "${TAR_OPTIONS:-}" ]]; then
    echo "请先核对 TAR_OPTIONS，再为本次备份清空该变量" >&2
    exit 2
fi

TIMESTAMP=$(date +%Y%m%d_%H%M%S)
DEST="/backups/system"
BACKUP_FILE="${DEST}/system_${TIMESTAMP}.tar.gz"
mkdir -p "$DEST"

umask 077
TMP_BACKUP=$(mktemp "${DEST}/.system_${TIMESTAMP}.XXXXXX")
trap '[ -z "$TMP_BACKUP" ] || rm -f -- "$TMP_BACKUP"' EXIT

# 保留访问 ACL、默认 ACL 和应用的 user.* 属性。保留 /proc 等空挂载点。
tar_rc=0
sudo tar -czpf "$TMP_BACKUP" \
    --acls --xattrs --xattrs-include='user.*' \
    --exclude='/proc/*' \
    --exclude='/sys/*' \
    --exclude='/dev/*' \
    --exclude='/run/*' \
    --exclude='/tmp/*' \
    --exclude='/mnt/*' \
    --exclude='/media/*' \
    --exclude=/lost+found \
    --exclude="$DEST" \
    / || tar_rc=$?
if (( tar_rc > 1 )); then
    echo "[FAIL] tar 退出码 $tar_rc，未发布备份" >&2
    exit "$tar_rc"
fi

# 发布前完整读取归档。sudo 失败也会返回 1，空文件不能通过这一步
if [[ ! -s "$TMP_BACKUP" ]] || ! tar -tzf "$TMP_BACKUP" | tail -5; then
    echo "[FAIL] 归档校验失败，未发布备份" >&2
    exit 1
fi

sudo mv -fT -- "$TMP_BACKUP" "$BACKUP_FILE"
TMP_BACKUP=""

echo "系统备份完成：$BACKUP_FILE"
echo "文件大小：$(du -sh "$BACKUP_FILE" | cut -f1)"
if (( tar_rc == 1 )); then
    echo "[WARN] 部分文件在备份期间有变化，请核对上面 tar 列出的文件" >&2
fi
```

### 从 tar 恢复系统

两种 tar 恢复方式都应使用可信归档。恢复的是整个系统，命令用 `--numeric-owner` 按归档中的数字 UID 和 GID 还原属主，
与归档里的 `/etc/passwd`、`/etc/group` 一致。不加该选项时，tar 会按用户名换算成救援环境的 UID，恢复后服务可能读不到自己的文件。
该选项不影响 ACL。ACL 中指定的用户和组只按名称保存，救援环境缺少同名账号时 tar 会警告并跳过这条 ACL，
编号不同时会授权给错误的账号。请先用 `getent passwd` 和 `getent group` 与源系统比对，不一致的 ACL 在进入恢复后的系统后用 `setfacl` 重设。
旧归档未记录的 ACL 和扩展属性无法在解压时补回。
此例只还原 `user.*` 扩展属性，SELinux 标签和文件能力要按目标系统策略另行核对。

从 Live 环境执行。先把刚格式化的目标盘挂载到 `/mnt/newroot`。归档通过完整校验后才会写入，目标盘未挂载时也会停止。解压中途失败时，不要继续安装引导，请重新格式化目标盘后再试。

```bash
# 挂载目标磁盘（如恢复到新盘）
# sudo mkfs.xfs /dev/vda1
# sudo mount /dev/vda1 /mnt/newroot
(
    set -o pipefail
    if [[ -n "${TAR_OPTIONS:-}" ]]; then
        echo "请先核对 TAR_OPTIONS，再为本次恢复清空该变量" >&2
        exit 2
    fi
    BACKUP="/backups/system/system_20240315_143022.tar.gz"
    TARGET="/mnt/newroot"
    mountpoint -q -- "$TARGET" || { echo "目标盘未挂载：$TARGET" >&2; exit 1; }
    sudo test -s "$BACKUP" && sudo tar -tzf "$BACKUP" | LC_ALL=C awk 'END { if (!NR) exit 1 }' || {
        echo "归档校验失败或没有可恢复的条目，未写入目标盘" >&2
        exit 1
    }
    sudo tar -xzpf "$BACKUP" --numeric-owner --acls --xattrs --xattrs-include='user.*' -C "$TARGET" || {
        echo "解压失败，目标盘上的系统不完整，请重新格式化后再试" >&2
        exit 1
    }
    echo "系统文件已恢复到 $TARGET"
)

# 恢复后重装 GRUB 引导（见下方裸机恢复章节）
```

---

## 方法三：dd 磁盘镜像

适合：完整磁盘克隆、更换硬件

**dd 直接操作块设备，写错目标会不可逆地销毁数据。执行前必须：**
1. **从救援环境操作**，不要在运行中的系统上 dd 自己的系统盘
2. **用 `lsblk` 确认源和目标设备名**，让用户二次确认
3. **确保目标设备没有被挂载**

将下面的备份和恢复示例分别作为 Bash 脚本运行。备份前确认 `/backups` 位于源盘之外，可写且有空间同时存放旧镜像和临时文件。校验会额外完整读取一次压缩包。

```bash
#!/bin/bash
set -euo pipefail

# 第一步：查看磁盘分区信息，确认设备名
lsblk -b
sudo fdisk -l

# 第二步：让用户确认后再执行
IMAGE="/backups/disk_vda_$(date +%Y%m%d).img.gz"
echo "请确认以下信息："
echo "  源设备：/dev/vda"
echo "  目标文件：$IMAGE（校验成功后替换同名镜像）"
echo "输入 YES 继续（区分大小写）："
read -r CONFIRM
if [ "$CONFIRM" != "YES" ]; then
    echo "已取消"
    exit 0
fi

# 第三步：备份整块磁盘（含分区表）
# 在同一目录暂存。dd 写入管道，压缩文件由 gzip 写入。
PART=$(mktemp "$IMAGE.part.XXXXXXXX")
trap 'rm -f -- "$PART"' EXIT
sudo dd if=/dev/vda bs=4M status=progress | gzip > "$PART"
BYTES=$(gzip -dc -- "$PART" | wc -c)
if [ "$BYTES" -eq 0 ]; then
    echo "源盘未读出数据，保留原镜像" >&2
    exit 1
fi
sync "$PART"
mv -T -- "$PART" "$IMAGE"
trap - EXIT
echo "备份完成，镜像 $IMAGE 解压后为 $BYTES 字节。请记录源盘容量供恢复时核对。"
```

### dd 恢复

先完整解压并统计字节数，确认压缩包可读且镜像非空。将字节数与备份时的源盘容量核对，确认目标盘容量足够。写入期间不要改动镜像。写入一旦开始，中途失败也无法自动回滚。

```bash
#!/bin/bash
set -euo pipefail

IMAGE=/backups/disk_vda_20240315.img.gz
BYTES=$(gzip -dc -- "$IMAGE" | wc -c)
if [ "$BYTES" -eq 0 ]; then
    echo "镜像为空，停止恢复" >&2
    exit 1
fi

# 恢复前再次确认目标设备——此操作会完全覆盖目标磁盘，不可逆
lsblk -b
echo "即将把 $IMAGE（$BYTES 字节）恢复到 /dev/vdb，该磁盘所有数据将被覆盖"
echo "输入 YES 继续："
read -r CONFIRM
if [ "$CONFIRM" != "YES" ]; then
    echo "已取消"
    exit 0
fi

gzip -dc -- "$IMAGE" \
    | sudo dd of=/dev/vdb bs=4M status=progress conv=fsync
```

---

## 方法四：LVM 快照（适用于 LVM 环境）

若根分区在 LVM 逻辑卷上，可创建即时快照，不影响系统运行。
脚本从只读挂载点打包文件，保留访问 ACL、默认 ACL 和 `user.*` 扩展属性。
备份端和救援环境都需要支持 `--acls` 和 `--xattrs` 的 GNU tar，快照中的文件系统和恢复目标也要支持这些属性。
按方法二恢复时，属主按数字 UID 和 GID 还原，ACL 中指定的用户和组仍需核对。
旧版脚本生成的归档仍可解压，但未记录的 ACL 和扩展属性无法从归档中恢复。

```bash
# 查看当前 LVM 卷组和逻辑卷
sudo lvs
sudo vgs

# 唯一实现见 scripts/lvm_snapshot_backup.sh：创建只读快照、只读挂载并 tar 备份，
# 仅在 tar 成功后发布 0600 归档，退出或收到 HUP/INT/TERM 时终止 tar 并清理临时文件、挂载点和快照，保留失败或中断退出码
sudo bash scripts/lvm_snapshot_backup.sh
```

不带参数运行脚本才会启动备份。单独传入 `-h` 或 `--help` 可查看帮助。传入空字符串、多余参数或其他选项时，脚本以状态码 `2` 退出，不创建备份目录或快照。

`BACKUP_DIR` 以 `-` 开头（如 `-backups`）时仍按目录名处理：脚本在 `mkdir`、`mktemp` 前传入 `--`，归档照常写入该目录并输出对应路径。

> 如果脚本在 `lvcreate` 或 `mount` 运行期间收到中断信号，会等当前命令返回，按成功完成的步骤清理后以中断状态退出。创建快照失败时不会移除同名卷，挂载失败时不会卸载挂载点。
>
> 如果 `blkid` 探测失败，脚本会在挂载前停止，尝试移除快照并保留 `blkid` 的退出码。如果探测成功但文件系统类型为空或仅含空白字符，脚本也会停止并尝试移除快照，退出码为 `1`。
>
> 脚本按 `blkid` 结果选择挂载选项（XFS 用 `ro,nouuid`，ext4 用 `ro`），挂载失败不会生成空备份；归档先写入备份目录内权限为 `0600` 的临时文件，`tar` 成功后以不覆盖已有文件的方式发布到最终文件名；目标文件已存在时发布失败并保留旧归档，临时文件会被清理，`tar` 失败时也会删除临时文件，不会留下半成品归档；收到 `HUP`/`INT`/`TERM` 中断信号时会先终止并等待 `tar` 退出，再清理临时文件、卸载挂载点并移除快照，以 `129`/`130`/`143` 退出；`umount` 失败时保留快照并打印快照路径，`lvremove` 失败时同样打印快照路径，退出码保持为失败命令或中断信号的退出码。

---

## /etc 配置目录单独备份

系统配置改动频繁，建议单独高频备份 `/etc`：

```bash
#!/bin/bash
set -euo pipefail
if [[ -n "${TAR_OPTIONS:-}" ]]; then
    echo "请先核对 TAR_OPTIONS，再为本次备份清空该变量" >&2
    exit 2
fi

DEST="/backups/etc"
KEEP_DAYS=60
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_FILE="${DEST}/etc_${TIMESTAMP}.tar.gz"

mkdir -p "$DEST"

umask 077
TMP_BACKUP=$(mktemp "${DEST}/.etc_${TIMESTAMP}.XXXXXX")
trap '[ -z "$TMP_BACKUP" ] || rm -f -- "$TMP_BACKUP"' EXIT

sudo tar -czf "$TMP_BACKUP" /etc

sudo mv -fT -- "$TMP_BACKUP" "$BACKUP_FILE"
TMP_BACKUP=""

echo "[OK] /etc 备份完成：$(du -sh "$BACKUP_FILE" | cut -f1)"

find "$DEST" -name "etc_*.tar.gz" -mtime +"${KEEP_DAYS}" -delete
```

---

## 裸机恢复完整流程

恢复到新服务器时按此顺序操作。任一步失败都应停止，先排查原因。

1. 在救援环境中用 `lsblk -f` 核对目标分区。只有确定需要新建文件系统并得到用户确认后才能格式化。
   将目标分区挂载到 `/mnt`（例如 `sudo mount /dev/vda1 /mnt`），用 `findmnt /mnt` 核对实际设备。
2. **只选一种来源**恢复系统文件，成功后核对 `/mnt/etc` 等内容再继续。

### 方式 A：从 tar 归档恢复系统文件

先按上文“从 tar 恢复系统”核对 ACL 中的用户、组和文件系统要求，替换为已确认的归档路径。未显示 `[OK]` 时请停止。成功后跳过方式 B。

```bash
(
    set -o pipefail
    if [[ -n "${TAR_OPTIONS:-}" ]]; then
        echo "请先核对 TAR_OPTIONS，再为本次恢复清空该变量" >&2
        exit 2
    fi
    mountpoint -q /mnt || { echo "请先核对并挂载目标分区到 /mnt" >&2; exit 1; }
    BACKUP="/backups/system/system_20240315_143022.tar.gz"
    sudo test -s "$BACKUP" && sudo tar -tzf "$BACKUP" | LC_ALL=C awk 'END { if (!NR) exit 1 }' || {
        echo "归档校验失败或没有可恢复的条目，未写入目标盘" >&2
        exit 1
    }
    sudo tar -xzpf "$BACKUP" --numeric-owner --acls --xattrs --xattrs-include='user.*' -C /mnt && echo "[OK] 系统文件已恢复"
)
```

### 方式 B：从 restic 快照恢复系统文件

按上文“查看系统快照”和“从 restic 恢复”操作，指定已确认的 `RESTORE_ID` 和
`RESTORE_SCOPE=bare-metal`。若命令失败，请检查目标盘上的部分恢复结果，停止后续操作。

### 挂载虚拟文件系统并进入 chroot

确认所选来源恢复成功并核对目标盘后再继续。

```bash
# 3. 挂载虚拟文件系统（chroot 前必须）
# 旧备份可能不含这些空目录，先补齐
sudo mkdir -p /mnt/{proc,sys,dev,run,tmp,mnt,media}
sudo chmod 1777 /mnt/tmp
sudo mount --bind /proc /mnt/proc
sudo mount --bind /sys /mnt/sys
sudo mount --bind /dev /mnt/dev
sudo mount --bind /run /mnt/run

# 4. chroot 进入恢复的系统
sudo chroot /mnt
```

确认已进入恢复的系统后，在 chroot 内操作。请按实际启动方式和已确认的磁盘调整引导命令。

```bash
# 5. 检查并修复 /etc/fstab（磁盘 UUID 可能已变）
blkid
cat /etc/fstab
vi /etc/fstab

# 6. 重装 GRUB 引导
grub2-install /dev/vda
grub2-mkconfig -o /boot/grub2/grub.cfg
```

7. 用 `exit` 退出 chroot，回到救援环境后再卸载。

```bash
sudo umount /mnt/proc /mnt/sys /mnt/dev /mnt/run
sudo umount /mnt
```

8. 确认卸载成功后再重启。

---

## 磁盘空间检查（备份前必做）

```bash
# 查看备份目标磁盘剩余空间
df -h /backups

# 估算系统占用大小（排除虚拟文件系统）
sudo du -sh / \
    --exclude=/proc \
    --exclude=/sys \
    --exclude=/dev \
    --exclude=/tmp \
    2>/dev/null

# 查看各目录大小，定位大文件
sudo du -h --max-depth=2 / \
    --exclude=/proc \
    --exclude=/sys \
    2>/dev/null | sort -rh | head -20
```

---

## 自动化系统备份脚本

```bash
#!/bin/bash
set -euo pipefail
trap 'echo "[FAIL] 系统备份在第 $LINENO 行失败"; exit 1' ERR

export RESTIC_REPOSITORY="/backups/system-repo"
export RESTIC_PASSWORD_FILE="/root/.restic-password"
backup_host=${RESTIC_HOST:-$(uname -n)}

# 执行备份
restic backup / \
    --host "${backup_host:?无法确定备份主机}" \
    --exclude='/proc/*' \
    --exclude='/sys/*' \
    --exclude='/dev/*' \
    --exclude='/run/*' \
    --exclude='/tmp/*' \
    --exclude='/mnt/*' \
    --exclude='/media/*' \
    --exclude=/lost+found \
    --exclude="$RESTIC_REPOSITORY" \
    --tag "scheduled"

# 只对本机根目录的 scheduled 快照应用保留策略
restic forget \
    --host "$backup_host" --path / --tag scheduled \
    --keep-daily 7 \
    --keep-weekly 4 \
    --keep-monthly 3 \
    --prune

# 验证仓库完整性
restic check

echo "[OK] 系统备份完成：$(date)"
```

加入定时任务（root 的 crontab）：

```bash
sudo crontab -e
# 每周日凌晨 3 点执行系统备份
0 3 * * 0 /root/os_backup.sh >> /var/log/os_backup.log 2>&1
```
