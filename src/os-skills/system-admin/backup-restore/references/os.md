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
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    backup / \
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

### 从 restic 恢复

```bash
# 列出可用快照，找到目标快照 ID
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    snapshots

# 恢复最新快照到指定目录
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    restore latest --target /mnt/restore

# 恢复指定快照（用快照 ID 前 8 位即可）
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    restore abc12345 --target /mnt/restore

# 仅恢复指定目录（例如只恢复 /etc）
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    restore latest --include /etc --target /tmp/etc-restore
```

### 快照清理策略

```bash
# 保留策略：7 个每日 + 4 个每周 + 3 个每月，同时清理孤立数据块
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    forget \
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

适合：无需额外工具、离线环境

```bash
#!/bin/bash
set -euo pipefail

TIMESTAMP=$(date +%Y%m%d_%H%M%S)
DEST="/backups/system"
mkdir -p "$DEST"

# -p 保留文件权限；用 /proc/* 只排除目录内容，保留恢复时需要的挂载点
sudo tar -czpf "${DEST}/system_${TIMESTAMP}.tar.gz" \
    --exclude='/proc/*' \
    --exclude='/sys/*' \
    --exclude='/dev/*' \
    --exclude='/run/*' \
    --exclude='/tmp/*' \
    --exclude='/mnt/*' \
    --exclude='/media/*' \
    --exclude=/lost+found \
    --exclude="$DEST" \
    /

echo "系统备份完成：${DEST}/system_${TIMESTAMP}.tar.gz"
echo "文件大小：$(du -sh "${DEST}/system_${TIMESTAMP}.tar.gz" | cut -f1)"

# 验证归档可读性
tar -tzf "${DEST}/system_${TIMESTAMP}.tar.gz" | tail -5
```

### 从 tar 恢复系统

从 Live 环境（或挂载目标盘后）执行：

```bash
# 挂载目标磁盘（如恢复到新盘）
# sudo mkfs.xfs /dev/vda1
# sudo mount /dev/vda1 /mnt/newroot

sudo tar -xzpf /backups/system/system_20240315.tar.gz -C /mnt/newroot

# 恢复后重装 GRUB 引导（见下方裸机恢复章节）
```

---

## 方法三：dd 磁盘镜像

适合：完整磁盘克隆、更换硬件

**dd 直接操作块设备，写错目标会不可逆地销毁数据。执行前必须：**
1. **从救援环境操作**，不要在运行中的系统上 dd 自己的系统盘
2. **用 `lsblk` 确认源和目标设备名**，让用户二次确认
3. **确保目标设备没有被挂载**

```bash
# 第一步：查看磁盘分区信息，确认设备名
lsblk
sudo fdisk -l

# 第二步：让用户确认后再执行
echo "请确认以下信息："
echo "  源设备：/dev/vda"
echo "  目标文件：/backups/disk_vda_$(date +%Y%m%d).img.gz"
echo "输入 YES 继续（区分大小写）："
read -r CONFIRM
if [ "$CONFIRM" != "YES" ]; then
    echo "已取消"
    exit 0
fi

# 第三步：备份整块磁盘（含分区表）
# bs=4M 提高吞吐，conv=fsync 确保数据落盘
sudo dd if=/dev/vda bs=4M status=progress conv=fsync \
    | gzip > "/backups/disk_vda_$(date +%Y%m%d).img.gz"
```

### dd 恢复

```bash
# 恢复前再次确认目标设备——此操作会完全覆盖目标磁盘，不可逆
lsblk
echo "即将恢复到 /dev/vdb，该磁盘所有数据将被覆盖"
echo "输入 YES 继续："
read -r CONFIRM
if [ "$CONFIRM" != "YES" ]; then
    echo "已取消"
    exit 0
fi

gunzip -c /backups/disk_vda_20240315.img.gz \
    | sudo dd of=/dev/vdb bs=4M status=progress conv=fsync
```

---

## 方法四：LVM 快照（适用于 LVM 环境）

若根分区在 LVM 逻辑卷上，可从只读快照归档。先用 `sudo lvs` 和 `sudo vgs` 核对源卷和可用空间。
按写入量和备份时长调整示例中的 `5G`，快照空间写满会使快照失效。
确认 `/mnt/snap` 供本次备份独占，目标目录 `/backups/system` 有足够空间且没有同名归档。
将下面的完整代码块保存为独立脚本，用 Bash 执行。XFS 快照与原卷的 UUID 相同，挂载时需加 `nouuid`，ext4 只用 `ro`。

```bash
#!/bin/bash
set -euo pipefail

source_lv=/dev/aliyun_vg/root
snapshot="${source_lv%/*}/root_snap"
mount_dir=/mnt/snap
dest=/backups/system
created=0
mounted=0
keep_snapshot=0
defer_signal=0
pending_signal=0

on_signal() {
    pending_signal=$1
    if (( defer_signal )); then
        return 0
    fi
    exit "$pending_signal"
}

prepare_mount_dir() {
    local rc=0
    if [[ ! -d "$mount_dir" ]]; then
        sudo mkdir "$mount_dir"
        return
    fi
    mountpoint -q "$mount_dir" || rc=$?
    case $rc in
        32) return 0 ;;  # util-linux confirmed this is not a mount point.
        0) printf '%s is already mounted\n' "$mount_dir" >&2; return 1 ;;
        *) return "$rc" ;;
    esac
}

mount_source_state() {
    # 0: mounted from this snapshot, 1: confirmed not mounted, 2: unknown.
    local source
    command -v findmnt >/dev/null 2>&1 || return 2
    if ! source=$(findmnt -n -o SOURCE --mountpoint "$mount_dir" 2>&1); then
        [[ -z $source ]] && return 1
        return 2
    fi
    [[ $source == "$snapshot" ]] && return 0
    return 2
}

mount_snapshot() {
    local fs_type opts=ro rc=0 state
    fs_type=$(sudo blkid -o value -s TYPE "$snapshot") || rc=$?
    if (( rc )) || [[ -z $fs_type ]]; then
        printf 'Cannot determine filesystem type for %s\n' "$snapshot" >&2 || :
        return "$((rc ? rc : 1))"
    fi
    if [[ $fs_type == xfs ]]; then
        opts=ro,nouuid
    fi
    defer_signal=1
    rc=0
    sudo mount -o "$opts" "$snapshot" "$mount_dir" || rc=$?
    if (( rc == 0 )); then
        mounted=1
    elif (( pending_signal )); then
        state=0
        mount_source_state || state=$?
        case $state in
            0) mounted=1 ;;
            1) ;;
            *)
                keep_snapshot=1
                printf 'Mount state for %s at %s is unknown. Keeping %s\n' \
                    "$snapshot" "$mount_dir" "$snapshot" >&2 || :
                ;;
        esac
    fi
    defer_signal=0
    if (( pending_signal )); then
        exit "$pending_signal"
    fi
    return "$rc"
}

archive_snapshot() {
    local stamp
    stamp=$(date +%Y%m%d)
    sudo tar -czf "$dest/system_snap_$stamp.tar.gz" \
        --exclude="$mount_dir/proc" --exclude="$mount_dir/sys" \
        -C "$mount_dir" .
}

cleanup_snapshot() {
    local backup_rc=$1 cleanup_rc=0
    trap - EXIT
    trap '' HUP INT TERM
    set +e  # A failed diagnostic must not replace the saved status.
    if (( mounted )); then
        sudo umount "$mount_dir" || cleanup_rc=$?
    fi
    if (( cleanup_rc )); then
        printf 'umount failed (%d) at %s. Keeping %s\n' \
            "$cleanup_rc" "$mount_dir" "$snapshot" >&2
    elif (( keep_snapshot )); then
        printf 'Keeping %s; verify its mount state before removing it\n' \
            "$snapshot" >&2
    elif (( created )); then
        sudo lvremove -f "$snapshot" || {
            cleanup_rc=$?
            printf 'lvremove failed (%d). Check %s\n' "$cleanup_rc" "$snapshot" >&2
        }
    fi
    exit "$((backup_rc ? backup_rc : cleanup_rc))"
}

trap 'cleanup_snapshot "$?"' EXIT
trap 'on_signal 129' HUP
trap 'on_signal 130' INT
trap 'on_signal 143' TERM

sudo lvs
sudo vgs
prepare_mount_dir
sudo mkdir -p "$dest"
defer_signal=1
rc=0
sudo lvcreate -L 5G -s -n "${snapshot##*/}" "$source_lv" || rc=$?
if (( rc == 0 )); then
    created=1
elif (( pending_signal )) && sudo lvs "$snapshot" >/dev/null 2>&1; then
    created=1
fi
defer_signal=0
if (( pending_signal )); then
    exit "$pending_signal"
fi
if (( rc )); then
    exit "$rc"
fi
sudo lvs -o +snap_percent
mount_snapshot
archive_snapshot
```

脚本返回首个失败步骤的退出码。创建或挂载期间收到信号时，先记录命令结果和本次创建的资源，再按信号退出并清理。
挂载失败时跳过归档和卸载，只删除本次创建的快照。卸载失败时保留快照。
挂载被中断且无法确认挂载状态时保留快照并报告路径。清理报错后，用 `findmnt --mountpoint /mnt/snap` 和 `sudo lvs` 检查残留资源，
确认快照归本次任务所有且已卸载后再删除。归档失败时不要使用可能残缺的文件。
脚本返回 0 后，用 `sudo tar -tzf` 检查本次归档，确认可读再报告成功。

---

## /etc 配置目录单独备份

系统配置改动频繁，建议单独高频备份 `/etc`：

```bash
#!/bin/bash
set -euo pipefail

DEST="/backups/etc"
KEEP_DAYS=60
TIMESTAMP=$(date +%Y%m%d_%H%M%S)

mkdir -p "$DEST"

sudo tar -czf "${DEST}/etc_${TIMESTAMP}.tar.gz" /etc

echo "[OK] /etc 备份完成：$(du -sh "${DEST}/etc_${TIMESTAMP}.tar.gz" | cut -f1)"

find "$DEST" -name "etc_*.tar.gz" -mtime +"${KEEP_DAYS}" -delete
```

---

## 裸机恢复完整流程

恢复到新服务器时按此顺序操作：

```bash
# 1. 进入救援/Live 环境，挂载目标磁盘
lsblk
sudo mkfs.xfs /dev/vda1       # 如需格式化（全新磁盘）
sudo mount /dev/vda1 /mnt

# 2. 恢复系统文件（二选一）
# 方式 A：从 tar 备份
sudo tar -xzpf /backups/system/system_20240315.tar.gz -C /mnt
# 方式 B：从 restic
sudo restic -r /backups/system-repo \
    --password-file /root/.restic-password \
    restore latest --target /mnt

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

# 5. 检查并修复 /etc/fstab（磁盘 UUID 可能已变）
blkid
cat /etc/fstab
vi /etc/fstab

# 6. 重装 GRUB 引导
grub2-install /dev/vda
grub2-mkconfig -o /boot/grub2/grub.cfg

# 7. 退出 chroot 并卸载
exit
sudo umount /mnt/proc /mnt/sys /mnt/dev /mnt/run
sudo umount /mnt

# 8. 重启
sudo reboot
```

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

# 执行备份
restic backup / \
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

# 应用保留策略并清理旧数据
restic forget \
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
