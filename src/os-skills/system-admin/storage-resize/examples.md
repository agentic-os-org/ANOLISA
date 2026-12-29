# Storage resize - 使用示例

使用 `read_disk` 或 `verify_resize` 的脚本需要 Python 3 标准库。请把[云盘查询函数](reference.md#云盘查询函数)复制到相应脚本的 `set -e` 之后。当前容量已达到或超过目标时，跳过该盘的快照和扩容。复查失败时，先核实原盘的云端容量，再继续 OS 操作。

## 示例一：系统盘在线扩容（NVMe 设备）

### 场景说明
- 实例类型：ECS（NVMe 存储）
- 当前容量：40GB
- 目标容量：90GB（扩容 50GB）
- 文件系统：EXT4

### 完整流程

```bash
#!/bin/bash
set -e

# ========== 步骤 1: 获取实例元数据 ==========
INSTANCE_ID=$(curl -s http://100.100.100.200/latest/meta-data/instance-id)
REGION_ID=$(curl -s http://100.100.100.200/latest/meta-data/region-id)

echo "📋 实例信息:"
echo "   实例 ID: $INSTANCE_ID"
echo "   地域：$REGION_ID"

# ========== 步骤 2: 查询系统盘信息 ==========
echo -e "\n🔍 查询系统盘信息..."
DISK_FIELDS=$(read_disk system "$INSTANCE_ID") || exit 1
IFS=$'\t' read -r SYSTEM_DISK_ID CURRENT_SIZE <<< "$DISK_FIELDS"

echo "   系统盘 ID: $SYSTEM_DISK_ID"
echo "   当前容量：${CURRENT_SIZE}GB"

# ========== 步骤 3: 执行云平台扩容 ==========
NEW_SIZE=90
if [ "$CURRENT_SIZE" -ge "$NEW_SIZE" ]; then
    echo "系统盘容量已达标，跳过云端扩容"
    echo "本脚本不会接着做系统内扩容。若此前中断，请按 SKILL.md 的“步骤 2: 操作系统内扩容”完成，其中的命令会按根分区确定磁盘"
    exit 0
fi
echo -e "\n💳 执行云盘扩容：${CURRENT_SIZE}GB → ${NEW_SIZE}GB..."

aliyun ecs ResizeDisk \
  --DiskId "$SYSTEM_DISK_ID" \
  --NewSize "$NEW_SIZE" \
  --Type online \
  --RegionId "$REGION_ID"

echo "   ✅ 云平台扩容请求已提交"

# ========== 步骤 4: 等待云平台生效 ==========
echo -e "\n⏳ 等待云平台扩容完成..."
sleep 15

verify_resize "$SYSTEM_DISK_ID" "$NEW_SIZE" || exit 1

# ========== 步骤 5: OS 内重新扫描设备 ==========
echo -e "\n🔍 OS 内重新扫描 NVMe 设备..."
DEVICE="nvme0n1"

# NVMe 设备重新扫描控制器
echo 1 > /sys/block/$DEVICE/device/rescan_controller
sleep 2

# 验证 OS 识别新容量
OS_SIZE=$(lsblk /dev/$DEVICE --noheadings --output SIZE | tr -d ' ')
echo "   OS 识别容量：$OS_SIZE"

# ========== 步骤 6: 扩容分区 ==========
echo -e "\n📀 扩容分区..."
PARTITION=3  # 系统盘通常是分区 3
PART_DEV="/dev/${DEVICE}p${PARTITION}"
FS_TYPE=$(lsblk -f "$PART_DEV" --noheadings --output FSTYPE | tr -d ' ')
case "$FS_TYPE" in
    xfs|ext4|btrfs) ;;
    *) echo "❌ 不支持或无法识别 $PART_DEV 的文件系统" >&2; exit 1 ;;
esac
# 先确认该路径只有一层挂载，避免按设备过滤时漏掉覆盖它的文件系统。
if ! MOUNT_TYPES=$(findmnt -nro FSTYPE --mountpoint /) ||
    [[ "$MOUNT_TYPES" != "$FS_TYPE" ]] ||
    ! findmnt --source "$PART_DEV" --mountpoint / --options rw >/dev/null; then
    echo "❌ $PART_DEV 未以可写方式挂载到 /" >&2
    exit 1
fi

# 上次若停在扩展文件系统之前，分区已是最大，growpart 会返回 NOCHANGE。
# 分区无法扩大时也返回 NOCHANGE，因此要核对分区和文件系统。
FS_SIZE_BEFORE=""
if ! GROW_OUTPUT=$(growpart "/dev/$DEVICE" "$PARTITION"); then
    if [[ "$GROW_OUTPUT" != NOCHANGE:* ]]; then
        echo "❌ 分区扩容失败：$GROW_OUTPUT" >&2
        exit 1
    fi
    # 大小以 512 字节扇区计，1GiB 为 2097152 扇区。growpart 会在盘尾留出不到 2MiB。
    DISK_SECTORS=$(blockdev --getsz "/dev/$DEVICE")
    PART_END=$(partx -gro END --nr "$PARTITION" "/dev/$DEVICE")
    if (( DISK_SECTORS < NEW_SIZE * 2097152 || DISK_SECTORS - PART_END > 4096 )); then
        echo "❌ $PART_DEV 没有扩大到目标容量：系统可能未识别新的云盘容量，或该分区后面还有其他分区" >&2
        echo "$GROW_OUTPUT" >&2
        exit 1
    fi
    FS_SIZE_BEFORE=$(df --output=size / | tail -n 1)
    echo "分区已占满磁盘，继续扩展文件系统"
fi
printf '%s\n' "$GROW_OUTPUT"

# ========== 步骤 7: 扩容文件系统 ==========
echo -e "\n📁 扩容文件系统..."

echo "   文件系统类型：$FS_TYPE"

if [ "$FS_TYPE" = "xfs" ]; then
    xfs_growfs /
elif [ "$FS_TYPE" = "ext4" ]; then
    resize2fs "$PART_DEV"
elif [ "$FS_TYPE" = "btrfs" ]; then
    btrfs filesystem resize max /
fi

if [ -n "$FS_SIZE_BEFORE" ] && [ "$(df --output=size / | tail -n 1)" -le "$FS_SIZE_BEFORE" ]; then
    echo "❌ 分区和文件系统都没有变大：可能此前已扩容完成，或系统未识别新的云盘容量，请用 lsblk 核对" >&2
    exit 1
fi

# ========== 步骤 8: 验证结果 ==========
echo -e "\n✅ 扩容完成！验证结果:"
df -h /
lsblk /dev/$DEVICE
```

---

## 示例二：数据盘在线扩容

### 场景说明
- 磁盘类型：数据盘
- 当前容量：100GB
- 目标容量：200GB
- 挂载点：/data
- 文件系统：XFS

### 完整流程

```bash
#!/bin/bash
set -e

DISK_ID="disk-bp1234567890abcdef"
REGION_ID="cn-hangzhou"
NEW_SIZE=200
MOUNTPOINT="/data"

# ========== 步骤 1: 查询数据盘信息 ==========
echo "🔍 查询数据盘信息..."
DISK_FIELDS=$(read_disk id "$DISK_ID" Device) || exit 1
IFS=$'\t' read -r DISK_ID CURRENT_SIZE DEVICE_NAME <<< "$DISK_FIELDS"

echo "   数据盘 ID: $DISK_ID"
echo "   当前容量：${CURRENT_SIZE}GB"
echo "   设备名称：$DEVICE_NAME"
echo "   挂载点：$MOUNTPOINT"

# ========== 步骤 2: 执行云平台扩容 ==========
if [ "$CURRENT_SIZE" -ge "$NEW_SIZE" ]; then
    echo "数据盘容量已达标，跳过云端扩容"
    echo "本脚本不会接着做系统内扩容。若此前中断，请先让系统识别新容量，再运行 SKILL.md 中的脚本："
    DATA_PART=$(findmnt -nro SOURCE --mountpoint "$MOUNTPOINT") || DATA_PART=""
    if [[ "$DATA_PART" =~ ^/dev/(nvme[0-9]+n[0-9]+)p([0-9]+)$ ]] ||
        [[ "$DATA_PART" =~ ^/dev/([a-z]+)([0-9]+)$ ]]; then
        echo "  ./auto-expand-disk.sh ${BASH_REMATCH[1]} ${BASH_REMATCH[2]}"
    else
        echo "  ./auto-expand-disk.sh <磁盘> <分区号>（未能从 $MOUNTPOINT 确定分区，请用 lsblk 核对）"
    fi
    exit 0
fi
echo -e "\n💳 执行云盘扩容：${CURRENT_SIZE}GB → ${NEW_SIZE}GB..."

aliyun ecs ResizeDisk \
  --DiskId "$DISK_ID" \
  --NewSize "$NEW_SIZE" \
  --Type online \
  --RegionId "$REGION_ID"

echo "   ✅ 云平台扩容请求已提交"

# ========== 步骤 3: 等待云平台生效 ==========
echo -e "\n⏳ 等待云平台扩容完成..."
sleep 15
verify_resize "$DISK_ID" "$NEW_SIZE" || exit 1

# ========== 步骤 4: OS 内重新扫描设备 ==========
echo -e "\n🔍 OS 内重新扫描设备..."

# 从设备名称提取整盘设备名（若已带分区后缀则同步保留 PART_DEV）
DEV_BASENAME=$(basename "$DEVICE_NAME")
PART_DEV=""
if [[ "$DEV_BASENAME" =~ ^(nvme[0-9]+n[0-9]+|mmcblk[0-9]+)p([0-9]+)$ ]]; then
    BASE_DEVICE="${BASH_REMATCH[1]}"
    PART_DEV="/dev/$DEV_BASENAME"
elif [[ "$DEV_BASENAME" =~ ^([a-zA-Z]+)([0-9]+)$ && "$DEV_BASENAME" != nvme* && "$DEV_BASENAME" != mmcblk* ]]; then
    BASE_DEVICE="${BASH_REMATCH[1]}"
    PART_DEV="/dev/$DEV_BASENAME"
else
    BASE_DEVICE="$DEV_BASENAME"
fi

if [[ "$BASE_DEVICE" == nvme* ]]; then
    echo 1 > "/sys/block/$BASE_DEVICE/device/rescan_controller"
else
    blockdev --rereadpt "/dev/$BASE_DEVICE" 2>/dev/null || true
fi

sleep 2

# ========== 步骤 5: 扩容分区 ==========
echo -e "\n📀 扩容分区..."

# 仅按挂载点或唯一分区定位目标分区，并在扩分区前校验文件系统支持
if [ -z "$PART_DEV" ]; then
    PART_DEV=$(lsblk -lnpo NAME,TYPE,MOUNTPOINT "/dev/$BASE_DEVICE" | awk -v mp="$MOUNTPOINT" '$2 == "part" && $3 == mp {print $1; exit}')
fi
if [ -z "$PART_DEV" ]; then
    PART_COUNT=$(lsblk -lnpo NAME,TYPE "/dev/$BASE_DEVICE" | awk '$2 == "part" {c++} END{print c+0}')
    if [ "$PART_COUNT" -eq 1 ]; then
        PART_DEV=$(lsblk -lnpo NAME,TYPE "/dev/$BASE_DEVICE" | awk '$2 == "part" {print $1; exit}')
    fi
fi
if [ -z "$PART_DEV" ]; then
    echo "❌ 未能在 /dev/$BASE_DEVICE 上唯一确定目标分区（MOUNTPOINT=$MOUNTPOINT）" >&2
    exit 1
fi

FS_TYPE=$(lsblk -f "$PART_DEV" --noheadings --output FSTYPE | tr -d ' ')
case "$FS_TYPE" in
    xfs|ext4) ;;
    *)
        echo "❌ 不支持或无法识别的文件系统类型：$FS_TYPE ($PART_DEV)" >&2
        exit 1
        ;;
esac

# 先确认该路径只有一层挂载，避免按设备过滤时漏掉覆盖它的文件系统。
if ! MOUNT_TYPES=$(findmnt -nro FSTYPE --mountpoint "$MOUNTPOINT") ||
    [[ "$MOUNT_TYPES" != "$FS_TYPE" ]] ||
    ! findmnt --source "$PART_DEV" --mountpoint "$MOUNTPOINT" --options rw >/dev/null; then
    echo "❌ $PART_DEV 未以可写方式挂载到 $MOUNTPOINT" >&2
    exit 1
fi
PARTITION_NUM=$(printf '%s\n' "$PART_DEV" | grep -o '[0-9]*$')
# 上次若停在扩展文件系统之前，分区已是最大，growpart 会返回 NOCHANGE。
# 分区无法扩大时也返回 NOCHANGE，因此要核对分区和文件系统。
FS_SIZE_BEFORE=""
if ! GROW_OUTPUT=$(growpart "/dev/$BASE_DEVICE" "$PARTITION_NUM"); then
    if [[ "$GROW_OUTPUT" != NOCHANGE:* ]]; then
        echo "❌ 分区扩容失败：$GROW_OUTPUT" >&2
        exit 1
    fi
    # 大小以 512 字节扇区计，1GiB 为 2097152 扇区。growpart 会在盘尾留出不到 2MiB。
    DISK_SECTORS=$(blockdev --getsz "/dev/$BASE_DEVICE")
    PART_END=$(partx -gro END --nr "$PARTITION_NUM" "/dev/$BASE_DEVICE")
    if (( DISK_SECTORS < NEW_SIZE * 2097152 || DISK_SECTORS - PART_END > 4096 )); then
        echo "❌ $PART_DEV 没有扩大到目标容量：系统可能未识别新的云盘容量，或该分区后面还有其他分区" >&2
        echo "$GROW_OUTPUT" >&2
        exit 1
    fi
    FS_SIZE_BEFORE=$(df --output=size "$MOUNTPOINT" | tail -n 1)
    echo "分区已占满磁盘，继续扩展文件系统"
fi
printf '%s\n' "$GROW_OUTPUT"

# ========== 步骤 6: 扩容文件系统 ==========
echo -e "\n📁 扩容文件系统..."

if [ "$FS_TYPE" = "xfs" ]; then
    xfs_growfs "$MOUNTPOINT"
else
    resize2fs "$PART_DEV"
fi

if [ -n "$FS_SIZE_BEFORE" ] && [ "$(df --output=size "$MOUNTPOINT" | tail -n 1)" -le "$FS_SIZE_BEFORE" ]; then
    echo "❌ 分区和文件系统都没有变大：可能此前已扩容完成，或系统未识别新的云盘容量，请用 lsblk 核对" >&2
    exit 1
fi

# ========== 步骤 7: 验证结果 ==========
echo -e "\n✅ 扩容完成！验证结果:"
df -h "$MOUNTPOINT"
lsblk /dev/$BASE_DEVICE
```

---

## 示例三：不同文件系统扩容对比

### XFS 文件系统扩容

```bash
# 设备：/dev/nvme0n1p3，挂载点：/

# 1. 扩容分区
growpart /dev/nvme0n1 3

# 2. 扩容文件系统（使用挂载点！）
xfs_growfs /

# 3. 验证
df -h /
```

### EXT4 文件系统扩容

```bash
# 设备：/dev/nvme0n1p3，挂载点：/

# 1. 扩容分区
growpart /dev/nvme0n1 3

# 2. 扩容文件系统（使用设备路径！）
resize2fs /dev/nvme0n1p3

# 3. 验证
df -h /
```

### Btrfs 文件系统扩容

```bash
# 设备：/dev/nvme0n1p3，挂载点：/

# 1. 扩容分区
growpart /dev/nvme0n1 3

# 2. 扩容文件系统
btrfs filesystem resize max /

# 3. 验证
df -h /
```

---

## 示例四：创建快照后备份再扩容

以下示例在目标盘容量低于 90 GB 时提交快照请求。确认快照完成后，再按示例一用同一个 `DISK_ID` 和 `NEW_SIZE` 执行扩容并复查容量。

```bash
#!/bin/bash
set -e

DISK_ID="d-bp1234567890abcdef"
REGION_ID="cn-hangzhou"
NEW_SIZE=90
DISK_FIELDS=$(read_disk id "$DISK_ID") || exit 1
IFS=$'\t' read -r DISK_ID CURRENT_SIZE <<< "$DISK_FIELDS"
if [ "$CURRENT_SIZE" -ge "$NEW_SIZE" ]; then
    echo "云盘容量已达标，跳过快照和扩容"
    exit 0
fi
SNAPSHOT_NAME="pre-resize-backup-$(date +%Y%m%d-%H%M%S)"

# ========== 步骤 1: 创建快照 ==========
echo "📸 创建快照备份..."

aliyun ecs CreateSnapshot \
  --region "$REGION_ID" \
  --DiskId "$DISK_ID" \
  --SnapshotName "$SNAPSHOT_NAME"

echo "   ✅ 快照创建请求已提交"
```

---

## 示例五：批量扩容多个数据盘

```bash
#!/bin/bash
set -e

REGION_ID="cn-hangzhou"
NEW_SIZE=500

# 磁盘 ID 列表
DISK_IDS=(
    "disk-bp1111111111111111"
    "disk-bp2222222222222222"
    "disk-bp3333333333333333"
)

for DISK_ID in "${DISK_IDS[@]}"; do
    echo -e "\n========================================"
    echo "处理磁盘：$DISK_ID"
    echo "========================================"
    
    DISK_FIELDS=$(read_disk id "$DISK_ID") || exit 1
    IFS=$'\t' read -r DISK_ID CURRENT_SIZE <<< "$DISK_FIELDS"
    if [ "$CURRENT_SIZE" -ge "$NEW_SIZE" ]; then
        echo "云盘容量已达标，跳过 $DISK_ID"
        continue
    fi
    aliyun ecs ResizeDisk \
      --DiskId "$DISK_ID" \
      --NewSize "$NEW_SIZE" \
      --Type online \
      --RegionId "$REGION_ID"
    
    echo "   ✅ 云平台扩容请求已提交"
    sleep 5
done

echo -e "\n✅ 已处理磁盘列表"
echo "   请逐盘复查云端容量后再执行 OS 内扩容操作"
```

---

## 示例六：健康检查

```bash
#!/bin/bash

DEVICE="/dev/nvme0n1"
PARTITION="/dev/nvme0n1p3"

echo "🔍 磁盘健康检查"
echo "========================================"

# 1. 检查磁盘容量
echo -e "\n1. 磁盘容量:"
lsblk $DEVICE

# 2. 检查分区表
echo -e "\n2. 分区表:"
fdisk -l $DEVICE

# 3. 检查文件系统类型
echo -e "\n3. 文件系统类型:"
lsblk -f $PARTITION

# 4. XFS 文件系统检查
echo -e "\n4. XFS 文件系统检查:"
xfs_repair -n $PARTITION

# 5. EXT4 文件系统检查（如果是 EXT4）
# e2fsck -n -f $PARTITION

# 6. 检查挂载状态
echo -e "\n5. 挂载状态:"
df -h | grep -E "Filesystem|${PARTITION}"

echo -e "\n✅ 健康检查完成"
```

---

## 示例七：使用 Metadata 自动获取实例信息

```bash
#!/bin/bash
set -e

# 从 Metadata 服务获取实例信息
INSTANCE_ID=$(curl -s http://100.100.100.200/latest/meta-data/instance-id)
REGION_ID=$(curl -s http://100.100.100.200/latest/meta-data/region-id)
ZONE_ID=$(curl -s http://100.100.100.200/latest/meta-data/zone-id)

echo "📋 实例元数据:"
echo "   实例 ID: $INSTANCE_ID"
echo "   地域：$REGION_ID"
echo "   可用区：$ZONE_ID"

# 查询系统盘
DISK_FIELDS=$(read_disk system "$INSTANCE_ID" Category) || exit 1
IFS=$'\t' read -r SYSTEM_DISK_ID CURRENT_SIZE DISK_CATEGORY <<< "$DISK_FIELDS"

echo -e "\n💿 系统盘信息:"
echo "   $SYSTEM_DISK_ID  ${CURRENT_SIZE}GB  $DISK_CATEGORY"
```
