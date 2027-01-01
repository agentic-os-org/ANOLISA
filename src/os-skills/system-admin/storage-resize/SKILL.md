---
name: storage-resize
version: 1.0.0
description: Linux 磁盘扩容技能（RPM 包管理系统），实现云盘扩容后自动完成分区调整和文件系统扩容。支持系统盘/数据盘在线扩容，适配 XFS/EXT4/Btrfs 文件系统。适用于 RPM 包管理的 Linux 系统（如 Alibaba Cloud Linux）。
layer: system
lifecycle: operations
dependencies:
  - aliyun-ecs
---

# Storage resize - 磁盘扩容

## 核心定位

**两阶段磁盘扩容流程：**
1. **云平台阶段**：使用 `aliyun-ecs` skill 完成云盘扩容
2. **操作系统阶段**：执行分区调整和文件系统扩容

**重要约束：**
- ☁️ 阿里云云盘**仅支持扩容，不支持缩容**
- 📀 支持**系统盘**和**数据盘**两种场景
- ⚡ **在线扩容**：云盘扩容后无需重启实例，通过 NVMe 重新扫描即可识别（NVMe 设备）

---

## 前置要求

### 1. 依赖技能

本技能依赖 `aliyun-ecs` skill 进行云平台操作：
- 查询磁盘信息 (`DescribeDisks`)
- 执行磁盘扩容 (`ResizeDisk`)
- 查询实例信息 (`DescribeInstances`)

### 2. 工具安装

云盘查询需要 Bash 和 Python 3 标准库。使用下文和[示例](examples.md)中的脚本时，先将[云盘查询函数](reference.md#云盘查询函数)复制到脚本的 `set -e` 之后，并保持阿里云 CLI 的默认 JSON 输出。

```bash
# 检查并安装必要工具
yum install -y python3 util-linux cloud-utils-growpart xfsprogs e2fsprogs btrfs-progs

# 验证工具已安装
which python3 findmnt growpart xfs_growfs resize2fs
```

### 3. 权限要求

- **阿里云 CLI 认证**：需配置 `aliyun configure`（优先使用 EcsRamRole）
- **系统权限**：需要 root 权限执行分区和文件系统操作

---

## 快速开始

### 一键扩容流程

```bash
# 1. 确认设备名称和文件系统类型
lsblk -f /dev/nvme0n1

# 2. 云平台扩容（使用 aliyun-ecs skill）
# aliyun ecs ResizeDisk --DiskId <disk-id> --NewSize <new-size> --Type online --RegionId <region>

# 3. NVMe 设备重新扫描（让 OS 识别新容量）
echo 1 > /sys/block/nvme0n1/device/rescan_controller

# 4. 确认新容量已识别
lsblk /dev/nvme0n1

# 5. 扩容分区
growpart /dev/nvme0n1 3

# 6. 扩容文件系统（根据类型选择命令）
xfs_growfs /          # XFS（使用挂载点）
resize2fs /dev/nvme0n1p3   # EXT4（使用设备路径）

# 7. 验证
df -h /
```

---

## 文件系统支持

| 文件系统 | 扩容命令 | 参数类型 | 备注 |
|---------|---------|---------|------|
| XFS | `xfs_growfs /mountpoint` | 挂载点 | Alinux4 默认文件系统 |
| EXT4 | `resize2fs /dev/vdb1` | 设备路径 | 支持在线扩容 |
| Btrfs | `btrfs filesystem resize max /mountpoint` | 挂载点 | 需要 btrfs-progs |

### 文件系统类型检测

```bash
# 方法 1: 使用 df
df -T /

# 方法 2: 使用 lsblk
lsblk -f /dev/nvme0n1p3

# 方法 3: 使用 mount
mount | grep "on / "
```

---

## 完整流程

### 步骤 1: 云平台扩容（使用 aliyun-ecs skill）

系统盘查询要求 `Disks.Disk` 恰有一条记录。数据盘查询和扩容后复查要求指定的 `DiskId` 只匹配一条记录。`Size` 必须是同一条记录中的正整数。JSON 无效、记录不唯一或必需字段缺失时，停止并核对查询结果。

当前容量达到或超过目标时，脚本跳过该盘的快照和扩容。若只需完成此前未做完的 OS 操作，请先核实云盘 ID 和容量，再继续步骤 2。在线扩容必须显式传入 `--Type online`（`ResizeDisk` 默认为 `offline` 离线扩容，需重启实例才能生效）。

```bash
set -e
# 获取实例 ID 和地域（ECS 实例内）
INSTANCE_ID=$(curl -s http://100.100.100.200/latest/meta-data/instance-id)
REGION_ID=$(curl -s http://100.100.100.200/latest/meta-data/region-id)
NEW_SIZE=90
DISK_FIELDS=$(read_disk system "$INSTANCE_ID") || exit 1
IFS=$'\t' read -r DISK_ID CURRENT_SIZE <<< "$DISK_FIELDS"
if [ "$CURRENT_SIZE" -ge "$NEW_SIZE" ]; then
    echo "系统盘容量已达标，跳过扩容"
    exit 0
fi

aliyun ecs ResizeDisk --DiskId "$DISK_ID" --NewSize "$NEW_SIZE" --Type online --RegionId "$REGION_ID"
sleep 15
verify_resize "$DISK_ID" "$NEW_SIZE" || exit 1
```

### 步骤 2: 操作系统内扩容

```bash
# 2.1 按根挂载点确定系统盘和分区号（LVM 等布局不适用）
ROOT_PART=$(findmnt -nro SOURCE --mountpoint /)
ROOT_PART=${ROOT_PART%%\[*}  # Btrfs 子卷会附带 [/子卷名]
DISK=$(lsblk -dnro PKNAME "$ROOT_PART")
PARTITION=${ROOT_PART##*[!0-9]}
echo "磁盘：$DISK，分区：$ROOT_PART（分区号 $PARTITION）"

# 2.2 重新扫描设备（关键步骤！）
if [[ "$DISK" == nvme* ]]; then
    echo 1 > "/sys/block/$DISK/device/rescan_controller"
else
    blockdev --rereadpt "/dev/$DISK"  # 设备正在使用时会报 busy，属正常现象
fi

# 2.3 验证新容量已识别，仍是旧容量时不要继续
lsblk "/dev/$DISK"

# 2.4 扩容分区。返回 NOCHANGE 时，若 lsblk 显示分区已占满磁盘，继续 2.5
growpart "/dev/$DISK" "$PARTITION"

# 2.5 扩容文件系统
FS_TYPE=$(findmnt -nro FSTYPE --mountpoint /)

if [ "$FS_TYPE" = "xfs" ]; then
    xfs_growfs /
elif [ "$FS_TYPE" = "ext4" ]; then
    resize2fs "$ROOT_PART"
elif [ "$FS_TYPE" = "btrfs" ]; then
    btrfs filesystem resize max /
fi

# 2.6 验证结果
df -h /
lsblk "/dev/$DISK"
```

---

## 设备类型识别

| 设备类型 | 示例 | 重新扫描方法 |
|---------|------|-------------|
| NVMe | `/dev/nvme0n1` | `echo 1 > /sys/block/nvme0n1/device/rescan_controller` |
| VirtIO | `/dev/vda` | `blockdev --rereadpt /dev/vda` |
| SATA | `/dev/sda` | `blockdev --rereadpt /dev/sda` |

### 自动识别脚本

```bash
DEVICE="/dev/nvme0n1"

if [[ "$DEVICE" == /dev/nvme* ]]; then
    # NVMe 设备
    echo 1 > /sys/block/$(basename $DEVICE)/device/rescan_controller
elif [[ "$DEVICE" == /dev/vd* ]] || [[ "$DEVICE" == /dev/sd* ]]; then
    # VirtIO 或 SATA 设备
    blockdev --rereadpt $DEVICE
fi
```

---

## 故障排查

### 问题 1: 未找到 growpart 命令

```bash
# 安装工具包
yum install -y cloud-utils-growpart
```

### 问题 2: 云盘扩容后 OS 未识别新容量

```bash
# NVMe 设备：重新扫描控制器
echo 1 > /sys/block/nvme0n1/device/rescan_controller

# 验证
lsblk /dev/nvme0n1
```

### 问题 3: xfs_growfs 报错 "not mounted"

```bash
# XFS 必须使用挂载点，不能使用设备路径
xfs_growfs /data        # ✓ 正确
xfs_growfs /dev/vdb1    # ✗ 错误

# 确认挂载点
mount | grep vdb
```

### 问题 4: resize2fs 报错 "Device busy"

```bash
# EXT4 支持在线扩容，确保设备已挂载
# 如果未挂载，先挂载再扩容
mount /dev/vdb1 /data
resize2fs /dev/vdb1
```

### 问题 5: 扩容后容量未变化

```bash
# 逐步检查
lsblk /dev/nvme0n1      # 检查云盘容量（应显示新容量）
lsblk /dev/nvme0n1p3    # 检查分区容量（应显示新容量）
df -h /                 # 检查文件系统容量（应显示新容量）

# 根据结果定位问题所在步骤
```

### 问题 6: blockdev --rereadpt 报错 "Device or resource busy"

```bash
# 这是正常现象，当设备已挂载时无法重新读取分区表
# NVMe 设备使用 rescan_controller 方法
echo 1 > /sys/block/nvme0n1/device/rescan_controller

# 如果仍然无效，可能需要重启实例
```

---

## 最佳实践

### 1. 扩容前备份

先确认目标盘容量低于目标值，再用同一个 `DiskId` 创建快照。参见[创建快照后备份再扩容](examples.md#示例四创建快照后备份再扩容)。

### 2. 在线扩容流程

提交扩容请求并等待云平台生效后，使用 `verify_resize "$DISK_ID" "$NEW_SIZE"` 复查原盘。只有确认容量与目标一致后，才重新扫描设备并扩展分区和文件系统。参见[完整流程](#完整流程)。

### 3. 自动化脚本

以下脚本仅用于直接在分区上创建的 XFS 或 ext4 文件系统**在线扩容**。
用法：`./auto-expand-disk.sh <device> <partition>`（`<device>` 支持 `nvme0n1` 或 `/dev/nvme0n1` 两种写法，`<partition>` 为正整数分区号）。
请先用 `findmnt --source /dev/vdb1`（替换为实际分区）核实唯一的可写挂载点。
未挂载的 ext4 可能需要先离线检查，请勿用此脚本代替离线扩容流程。

```bash
#!/bin/bash
# auto-expand-disk.sh

set -euo pipefail

if [ "$#" -lt 2 ]; then
    echo "用法: $0 <device> <partition>（例如: nvme0n1 3 或 /dev/vda 1）" >&2
    exit 1
fi

DEVICE=${1#/dev/}
PARTITION=$2

if [[ ! "$DEVICE" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
    echo "❌ 无效的磁盘设备名：$1（用法: $0 <device> <partition>）" >&2
    exit 1
fi

if [[ ! "$PARTITION" =~ ^[1-9][0-9]*$ ]]; then
    echo "❌ 无效的分区号：$PARTITION（用法: $0 <device> <partition>）" >&2
    exit 1
fi

case "$DEVICE" in
    nvme*|mmcblk*) PART_DEV="/dev/${DEVICE}p${PARTITION}" ;;
    *) PART_DEV="/dev/${DEVICE}${PARTITION}" ;;
esac

# 自动检测并校验文件系统类型（在修改分区表前先确认支持）
FS_TYPE=$(lsblk -f "$PART_DEV" --noheadings --output FSTYPE | tr -d ' ')
case "$FS_TYPE" in
    xfs|ext4) ;;
    "")
        echo "❌ 无法识别 $PART_DEV 的文件系统类型" >&2
        exit 1
        ;;
    *)
        echo "❌ 不支持的文件系统类型：$FS_TYPE" >&2
        exit 1
        ;;
esac

# 按设备筛选会漏掉覆盖该路径的其他挂载，因此还需单独核对挂载点。
if ! MOUNTPOINT=$(findmnt --list --noheadings --output TARGET \
    --source "$PART_DEV" --types "$FS_TYPE" --options rw) ||
    [[ "$MOUNTPOINT" != /* || "$MOUNTPOINT" == *$'\n'* ]] ||
    ! MOUNT_TYPES=$(findmnt -nro FSTYPE --mountpoint "$MOUNTPOINT") ||
    [[ "$MOUNT_TYPES" != "$FS_TYPE" ]]; then
    echo "❌ 无法确定 $PART_DEV 唯一的可写挂载点" >&2
    exit 1
fi

# 扩容分区
# 上次若停在扩展文件系统之前，分区已是最大，growpart 会返回 NOCHANGE。
# 分区无法扩大时也返回 NOCHANGE，因此要核对分区和文件系统。
FS_SIZE_BEFORE=""
if ! GROW_OUTPUT=$(growpart "/dev/$DEVICE" "$PARTITION"); then
    if [[ "$GROW_OUTPUT" != NOCHANGE:* ]]; then
        echo "❌ 分区扩容失败：$GROW_OUTPUT" >&2
        exit 1
    fi
    # 大小以 512 字节扇区计。growpart 会在盘尾留出不到 2MiB。
    DISK_SECTORS=$(blockdev --getsz "/dev/$DEVICE")
    PART_END=$(partx -gro END --nr "$PARTITION" "/dev/$DEVICE")
    if (( DISK_SECTORS - PART_END > 4096 )); then
        echo "❌ $PART_DEV 没有占满磁盘：后面可能还有其他分区" >&2
        echo "$GROW_OUTPUT" >&2
        exit 1
    fi
    FS_SIZE_BEFORE=$(df --output=size "$MOUNTPOINT" | tail -n 1)
    echo "分区已占满磁盘，继续扩展文件系统"
fi
printf '%s\n' "$GROW_OUTPUT"

# 扩容文件系统
if [ "$FS_TYPE" = "xfs" ]; then
    xfs_growfs "$MOUNTPOINT"
else
    resize2fs "$PART_DEV"
fi

if [ -n "$FS_SIZE_BEFORE" ] && [ "$(df --output=size "$MOUNTPOINT" | tail -n 1)" -le "$FS_SIZE_BEFORE" ]; then
    echo "❌ 分区和文件系统都没有变大：可能此前已扩容完成，或系统未识别新的云盘容量，请用 lsblk 核对" >&2
    exit 1
fi

echo "✅ 扩容完成！"
lsblk -f "$PART_DEV"
```

---

## 扩展资源

- **详细示例**: 参见 [examples.md](examples.md)
- **技术参考**: 参见 [reference.md](reference.md)
- **依赖技能**: [aliyun-ecs](../aliyun-ecs/SKILL.md)

---

**适用版本**: Alinux4  
**最后更新**: 2026-03-19  
**依赖技能**: aliyun-ecs
