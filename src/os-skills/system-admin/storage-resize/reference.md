# Storage resize - 技术参考

## 完整 CLI 扩容脚本

### 云盘查询函数

将下面的 `read_disk` 和 `verify_resize` 函数复制到本页和[使用示例](examples.md)中调用它们的 Bash 脚本里，放在 `set -e` 之后。运行前请确认已安装 Python 3，并在调用前设置 `REGION_ID`。

`read_disk system 实例ID` 要求 `Disks.Disk` 只有一条记录。`read_disk id 云盘ID` 只取与指定 ID 唯一匹配的记录。两者都输出盘 ID 和容量，第三个参数可指定还需读取的 `Category` 或 `Device`。输出字段用制表符分隔。查询失败、JSON 含重复键或字段校验失败时，停止操作并核对地域、目标盘和 CLI 的 JSON 输出。

```bash
read_disk() (
  set -o pipefail
  expected=""
  case "$1" in
    system) filters=(--InstanceId "${2:?missing instance ID}" --DiskType system) ;;
    id)
      expected=${2:?missing disk ID}
      filters=(--DiskIds "[\"$expected\"]")
      ;;
    *) echo "Expected system or id" >&2; return 1 ;;
  esac

  aliyun ecs DescribeDisks --RegionId "${REGION_ID:?missing region ID}" \
    --MaxResults 50 --pager path=Disks.Disk \
    "${filters[@]}" | python3 -B -c '
import json
import re
import sys

def unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields

def reject_constant(value: str) -> None:
    raise ValueError("invalid JSON number " + value)

def select_disk(reply: object, expected: str) -> dict:
    disks = reply.get("Disks") if isinstance(reply, dict) else None
    rows = disks.get("Disk") if isinstance(disks, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("expected an array of objects at Disks.Disk")
    if expected:
        rows = [row for row in rows if row.get("DiskId") == expected]
    if len(rows) != 1:
        raise ValueError("expected exactly one matching disk")
    return rows[0]

def text_field(disk: dict, key: str) -> str:
    value = disk.get(key)
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value) or not value.isprintable():
        raise ValueError("missing or invalid " + key)
    return value

def disk_fields(disk: dict, detail: str) -> list:
    disk_id = text_field(disk, "DiskId")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", disk_id):
        raise ValueError("invalid DiskId")
    size = disk.get("Size")
    if type(size) is not int or not 0 < size < 2**63:
        raise ValueError("Size must be a positive signed 64-bit integer")
    fields = [disk_id, str(size)]
    if detail:
        fields.append(text_field(disk, detail))
    return fields

try:
    reply = json.load(
        sys.stdin, object_pairs_hook=unique_fields, parse_constant=reject_constant
    )
    disk = select_disk(reply, sys.argv[1])
    print("\t".join(disk_fields(disk, sys.argv[2])))
except (ValueError, RecursionError) as error:
    sys.exit("DescribeDisks: " + str(error))
' "$expected" "${3-}"
)

verify_resize() {
  local fields actual_size
  case "${2-}" in
    ''|*[!0-9]*) echo "Expected a numeric target size" >&2; return 1 ;;
  esac
  fields=$(read_disk id "$1") || return 1
  IFS=$'\t' read -r _ actual_size <<< "$fields"
  echo "   云平台容量：${actual_size}GB"
  if [ "$actual_size" -ne "$2" ]; then
    echo "云盘 $1 尚未确认达到目标容量 ${2}GB，请复查后再操作分区" >&2
    return 1
  fi
}
```

### 系统盘扩容脚本（增强版）

如 [ResizeDisk](https://help.aliyun.com/zh/ecs/developer-reference/api-ecs-2014-05-26-resizedisk) 响应缺少明确的请求 ID，脚本会在操作系统扩容前停止。请先核对原云盘的状态，避免重复提交请求。

```bash
#!/bin/bash
# expand_system_disk.sh
# 系统盘在线扩容完整脚本

set -e

REGION_ID=$(curl -s http://100.100.100.200/latest/meta-data/region-id)
INSTANCE_ID=$(curl -s http://100.100.100.200/latest/meta-data/instance-id)
NEW_SIZE=90

echo "========================================"
echo "  系统盘在线扩容脚本"
echo "========================================"
echo ""
echo "📋 实例信息:"
echo "   实例 ID: $INSTANCE_ID"
echo "   地域：$REGION_ID"
echo ""

# ========== 步骤 1: 获取系统盘信息 ==========
# 云盘扩容无法撤销，先确定根分区所在的磁盘。LVM 等布局不适用本脚本。
ROOT_SOURCE=$(findmnt -nro SOURCE --mountpoint /) || ROOT_SOURCE=""
PART_DEV=${ROOT_SOURCE%%\[*}  # Btrfs 子卷会附带 [/子卷名]
if [[ "$PART_DEV" =~ ^/dev/(nvme[0-9]+n[0-9]+)p([0-9]+)$ ]] ||
  [[ "$PART_DEV" =~ ^/dev/((vd|sd|xvd)[a-z]+)([0-9]+)$ ]]; then
  DEVICE=${BASH_REMATCH[1]}
  ROOT_PARTITION=${BASH_REMATCH[${#BASH_REMATCH[@]}-1]}
else
  echo "❌ 无法从根挂载点确定系统盘分区：${ROOT_SOURCE:-未找到}" >&2
  exit 1
fi

echo "🔍 查询系统盘信息..."
DISK_FIELDS=$(read_disk system "$INSTANCE_ID" Category) || exit 1
IFS=$'\t' read -r SYSTEM_DISK_ID CURRENT_SIZE DISK_CATEGORY <<< "$DISK_FIELDS"

echo "   云盘 ID: $SYSTEM_DISK_ID"
echo "   当前容量：${CURRENT_SIZE}GB"
echo "   云盘类型：$DISK_CATEGORY"
echo ""

# ========== 步骤 2: 验证容量 ==========
if [ "$CURRENT_SIZE" -ge "$NEW_SIZE" ]; then
  echo "⚠️  警告：当前容量已大于等于目标容量"
  echo "   当前：${CURRENT_SIZE}GB, 目标：${NEW_SIZE}GB"
  echo "   本脚本不会接着做系统内扩容。若此前中断，请按 SKILL.md 的“步骤 2: 操作系统内扩容”完成，其中的命令会按根分区确定磁盘"
  exit 0
fi

# ========== 步骤 3: 创建快照（可选但推荐）==========
echo "📸 创建快照备份..."
SNAPSHOT_NAME="pre-resize-$(date +%Y%m%d-%H%M%S)"
SNAPSHOT_RESULT=$(aliyun ecs CreateSnapshot \
  --region "$REGION_ID" \
  --DiskId "$SYSTEM_DISK_ID" \
  --SnapshotName "$SNAPSHOT_NAME")

SNAPSHOT_ID=$(python3 -B -c '
import json
import re
import sys

def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields

def reject_constant(value):
    raise ValueError("invalid JSON number " + value)

try:
    data = json.loads(
        sys.stdin.read().lstrip("\ufeff"),
        object_pairs_hook=unique_fields,
        parse_constant=reject_constant,
    )
except (ValueError, RecursionError):
    sys.exit(1)

sid = data.get("SnapshotId") if isinstance(data, dict) else None
if not isinstance(sid, str) or not re.fullmatch(r"s-[A-Za-z0-9][A-Za-z0-9_-]*", sid):
    sys.exit(1)
print(sid)
' <<< "$SNAPSHOT_RESULT") || {
  echo "❌ 无法确认快照 ID，请先核对云盘 $SYSTEM_DISK_ID 的快照 $SNAPSHOT_NAME" >&2
  exit 1
}
echo "   ✅ 快照创建请求已提交：$SNAPSHOT_NAME ($SNAPSHOT_ID)"

# 云盘创建快照期间 ECS 会拒绝 ResizeDisk，需等待快照完成
echo "⏳ 等待快照完成..."
SNAPSHOT_WAIT_ATTEMPTS="${SNAPSHOT_WAIT_ATTEMPTS:-120}"
SNAPSHOT_WAIT_INTERVAL="${SNAPSHOT_WAIT_INTERVAL:-10}"
case "$SNAPSHOT_WAIT_ATTEMPTS" in
  ''|*[!0-9]*|0) echo "❌ SNAPSHOT_WAIT_ATTEMPTS 必须为正整数" >&2; exit 1 ;;
esac
case "$SNAPSHOT_WAIT_INTERVAL" in
  ''|*[!0-9]*) echo "❌ SNAPSHOT_WAIT_INTERVAL 必须为非负整数" >&2; exit 1 ;;
esac

SNAPSHOT_STATUS=""
for ((attempt = 1; attempt <= SNAPSHOT_WAIT_ATTEMPTS; attempt++)); do
  SNAP_QUERY=$(aliyun ecs DescribeSnapshots \
    --region "$REGION_ID" \
    --SnapshotIds "[\"$SNAPSHOT_ID\"]")
  SNAPSHOT_STATUS=$(python3 -B -c '
import json
import sys

def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields

def reject_constant(value):
    raise ValueError("invalid JSON number " + value)

try:
    data = json.loads(
        sys.stdin.read().lstrip("\ufeff"),
        object_pairs_hook=unique_fields,
        parse_constant=reject_constant,
    )
except (ValueError, RecursionError):
    sys.exit(1)

snaps = data.get("Snapshots") if isinstance(data, dict) else None
rows = snaps.get("Snapshot") if isinstance(snaps, dict) else None
if not isinstance(rows, list):
    sys.exit(1)
matches = [
    row for row in rows
    if isinstance(row, dict) and row.get("SnapshotId") == sys.argv[1]
]
if len(matches) != 1:
    sys.exit(1)
status = matches[0].get("Status")
if status not in ("progressing", "accomplished", "failed"):
    sys.exit(1)
print(status)
' "$SNAPSHOT_ID" <<< "$SNAP_QUERY") || {
    echo "❌ 无法确认快照 $SNAPSHOT_ID 的状态，请先核对快照进度后再扩容" >&2
    exit 1
  }
  case "$SNAPSHOT_STATUS" in
    accomplished)
      echo "   ✅ 快照已创建完成：$SNAPSHOT_ID"
      break
      ;;
    failed)
      echo "❌ 快照创建失败（$SNAPSHOT_ID），已中止扩容" >&2
      exit 1
      ;;
    progressing)
      if [ "$attempt" -lt "$SNAPSHOT_WAIT_ATTEMPTS" ]; then
        sleep "$SNAPSHOT_WAIT_INTERVAL"
      fi
      ;;
  esac
done

if [ "$SNAPSHOT_STATUS" != "accomplished" ]; then
  echo "❌ 等待快照 $SNAPSHOT_ID 完成超时（最后状态：${SNAPSHOT_STATUS:-unknown}），已中止扩容" >&2
  exit 1
fi
echo ""

# ========== 步骤 4: 执行扩容 ==========
echo "💳 执行云盘扩容：${CURRENT_SIZE}GB → ${NEW_SIZE}GB..."
RESIZE_RESULT=$(aliyun ecs ResizeDisk \
  --DiskId "$SYSTEM_DISK_ID" \
  --NewSize "$NEW_SIZE" \
  --Type online \
  --RegionId "$REGION_ID" \
  --ClientToken $(cat /proc/sys/kernel/random/uuid 2>/dev/null || echo "resize-$(date +%s)"))

REQUEST_ID=$(python3 -B -c '
import json
import sys

def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields

try:
    data = json.load(sys.stdin, object_pairs_hook=unique_fields)
except (ValueError, RecursionError):
    sys.exit(1)
request = data.get("RequestId") if isinstance(data, dict) else None
if not isinstance(request, str) or not request:
    sys.exit(1)
if not request.isprintable() or any(c.isspace() for c in request):
    sys.exit(1)
print(request)
' <<< "$RESIZE_RESULT") || {
  echo "无法确认 ResizeDisk 请求 ID，请先核对云盘 $SYSTEM_DISK_ID 的扩容状态，避免重复提交" >&2
  exit 1
}
echo "   RequestID: $REQUEST_ID"
echo ""

# ========== 步骤 5: 等待扩容完成 ==========
echo "⏳ 等待云平台扩容完成..."
sleep 15

verify_resize "$SYSTEM_DISK_ID" "$NEW_SIZE" || exit 1
echo ""

# ========== 步骤 6: OS 内重新扫描设备 ==========
echo "🔍 OS 内重新扫描设备..."

case "$DEVICE" in
  nvme*)
    DEVICE_TYPE="NVMe"
    echo 1 > /sys/block/$DEVICE/device/rescan_controller
    ;;
  *)
    DEVICE_TYPE="VirtIO/SATA"
    blockdev --rereadpt /dev/$DEVICE 2>/dev/null || true
    ;;
esac

sleep 2
OS_SIZE=$(lsblk /dev/$DEVICE --noheadings --output SIZE | tr -d ' ')
echo "   设备类型：$DEVICE_TYPE"
echo "   OS 识别容量：$OS_SIZE"
echo ""

# ========== 步骤 7: 扩容分区 ==========
echo "📀 扩容分区..."

# 先确认文件系统受支持
FS_TYPE=$(lsblk -f "$PART_DEV" --noheadings --output FSTYPE | tr -d ' ')
case "$FS_TYPE" in
  xfs|ext4|btrfs) ;;
  *)
    echo "❌ 未知或不支持的文件系统类型：$FS_TYPE ($PART_DEV)" >&2
    exit 1
    ;;
esac

# 先确认该路径只有一层挂载，避免按设备过滤时漏掉覆盖它的文件系统。
if ! MOUNT_TYPES=$(findmnt -nro FSTYPE --mountpoint /) ||
  [[ "$MOUNT_TYPES" != "$FS_TYPE" ]] ||
  ! findmnt --source "$PART_DEV" --mountpoint / --options rw >/dev/null; then
  echo "❌ $PART_DEV 未以可写方式挂载到 /" >&2
  exit 1
fi
echo "   根分区：$PART_DEV（$FS_TYPE）"
# 上次若停在扩展文件系统之前，分区已是最大，growpart 会返回 NOCHANGE。
# 分区无法扩大时也返回 NOCHANGE，因此要核对分区和文件系统。
FS_SIZE_BEFORE=""
if ! GROW_OUTPUT=$(growpart "/dev/$DEVICE" "$ROOT_PARTITION"); then
  if [[ "$GROW_OUTPUT" != NOCHANGE:* ]]; then
    echo "❌ 分区扩容失败：$GROW_OUTPUT" >&2
    exit 1
  fi
  # 大小以 512 字节扇区计，1GiB 为 2097152 扇区。growpart 会在盘尾留出不到 2MiB。
  DISK_SECTORS=$(blockdev --getsz "/dev/$DEVICE")
  PART_END=$(partx -gro END --nr "$ROOT_PARTITION" "/dev/$DEVICE")
  if (( DISK_SECTORS < NEW_SIZE * 2097152 || DISK_SECTORS - PART_END > 4096 )); then
    echo "❌ $PART_DEV 没有扩大到目标容量：系统可能未识别新的云盘容量，或该分区后面还有其他分区" >&2
    echo "$GROW_OUTPUT" >&2
    exit 1
  fi
  FS_SIZE_BEFORE=$(df --output=size / | tail -n 1)
  echo "分区已占满磁盘，继续扩展文件系统"
fi
printf '%s\n' "$GROW_OUTPUT"
echo ""

# ========== 步骤 8: 扩容文件系统 ==========
echo "📁 扩容文件系统..."

if [ "$FS_TYPE" = "xfs" ]; then
  xfs_growfs /
elif [ "$FS_TYPE" = "ext4" ]; then
  resize2fs "$PART_DEV"
else
  btrfs filesystem resize max /
fi

if [ -n "$FS_SIZE_BEFORE" ] && [ "$(df --output=size / | tail -n 1)" -le "$FS_SIZE_BEFORE" ]; then
  echo "❌ 分区和文件系统都没有变大：可能此前已扩容完成，或系统未识别新的云盘容量，请用 lsblk 核对" >&2
  exit 1
fi
echo "   ✅ $FS_TYPE 文件系统扩容完成"
echo ""

# ========== 步骤 9: 验证结果 ==========
echo "========================================"
echo "  ✅ 扩容完成！"
echo "========================================"
echo ""
echo "📊 最终状态:"
df -h /
echo ""
lsblk /dev/$DEVICE
```

---

## 文件系统详细操作

### XFS 文件系统（Alinux4 默认）

```bash
# 1. 确认挂载点和文件系统类型
df -T | grep xfs
# 输出示例：/dev/nvme0n1p3  xfs      41943040  23253876  18689164  60% /

# 2. 确认分区信息
lsblk -f /dev/nvme0n1
# 输出示例：
# NAME        FSTYPE  LABEL  UUID                                 MOUNTPOINTS
# nvme0n1
# ├─nvme0n1p1
# ├─nvme0n1p2 vfat           xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx /boot/efi
# └─nvme0n1p3 xfs     root   xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx /

# 3. 扩容分区
growpart /dev/nvme0n1 3

# 4. 扩容文件系统（必须使用挂载点！）
xfs_growfs /

# 5. 验证
df -h /
xfs_info /
```

**重要注意事项：**
- `xfs_growfs` 必须使用挂载点作为参数，不能使用设备路径
- XFS 文件系统只能扩容，不能缩容
- XFS 支持在线扩容，无需卸载

### EXT4 文件系统

```bash
# 1. 确认设备路径
df -T | grep ext4
# 输出示例：/dev/nvme0n1p3  ext4     41943040  23253876  15757068  60% /

# 2. 扩容分区
growpart /dev/nvme0n1 3

# 3. 扩容文件系统（使用设备路径）
resize2fs /dev/nvme0n1p3

# 4. 验证
df -h /
dumpe2fs -h /dev/nvme0n1p3 | grep "Block count"
```

**重要注意事项：**
- `resize2fs` 使用设备路径作为参数
- EXT4 支持在线扩容。缩容必须离线进行。
- 未挂载时 `resize2fs` 可能要求先运行文件系统检查。不要在已挂载的分区上执行修复。

### Btrfs 文件系统

```bash
# 1. 确认挂载点
df -T | grep btrfs

# 2. 扩容分区
growpart /dev/nvme0n1 3

# 3. 扩容文件系统
btrfs filesystem resize max /

# 4. 验证
df -h /
btrfs filesystem usage /
```

---

## NVMe 设备重新扫描详解

### 为什么需要重新扫描？

云盘在阿里云控制台扩容后，云平台的存储系统已经完成了扩容，但操作系统内核仍然使用旧的设备容量信息。对于 NVMe 设备，需要通过重新扫描控制器来让内核识别新的容量。

### 重新扫描方法

```bash
# 方法 1: 使用 sysfs（推荐）
echo 1 > /sys/block/nvme0n1/device/rescan_controller

# 方法 2: 使用 nvme-cli（需要安装）
nvme ns-rescan /dev/nvme0n1

# 验证扫描结果
lsblk /dev/nvme0n1
cat /sys/block/nvme0n1/size  # 单位：512 字节扇区
```

### 设备容量计算

```bash
# 从扇区数计算容量（GB）
SECTORS=$(cat /sys/block/nvme0n1/size)
SIZE_GB=$((SECTORS * 512 / 1024 / 1024 / 1024))
echo "磁盘容量：${SIZE_GB}GB"
```

---

## 故障排查详解

### 问题 1: 提示"未找到 growpart 命令"

```bash
# 原因：cloud-utils-growpart 未安装
# 解决：
yum install -y cloud-utils-growpart

# 验证：
which growpart
```

### 问题 2: 云盘扩容后 OS 未识别新容量

```bash
# 原因：NVMe 设备需要重新扫描控制器
# 解决：
echo 1 > /sys/block/nvme0n1/device/rescan_controller

# 验证：
lsblk /dev/nvme0n1
cat /sys/block/nvme0n1/size
```

### 问题 3: xfs_growfs 报错 "not mounted"

```bash
# 原因：XFS 必须使用挂载点，不能使用设备路径
# 错误示例：
xfs_growfs /dev/nvme0n1p3  # ✗

# 正确示例：
xfs_growfs /               # ✓

# 确认挂载点：
mount | grep nvme0n1p3
df /
```

### 问题 4: resize2fs 报错 "Device or resource busy"

```bash
# 原因 1: 设备未正确识别
# 解决：
lsblk /dev/nvme0n1  # 确认分区已更新

# 原因 2: 文件系统正在使用中（对于未挂载设备）
# 解决：EXT4 支持在线扩容，确保设备已挂载
mount /dev/nvme0n1p3 /data
resize2fs /dev/nvme0n1p3
```

### 问题 5: 扩容后容量未变化

```bash
# 逐步检查，定位问题所在步骤

# 1. 检查云盘容量（云平台层面）
aliyun ecs DescribeDisks --RegionId cn-hangzhou --DiskIds "[\"d-xxx\"]"
# 应显示新容量

# 2. 检查 OS 识别容量（内核层面）
lsblk /dev/nvme0n1
# 应显示新容量

# 3. 检查分区容量（分区表层面）
lsblk /dev/nvme0n1p3
# 如未更新，执行 growpart

# 4. 检查文件系统容量（文件系统层面）
df -h /
# 如未更新，执行 xfs_growfs 或 resize2fs
```

### 问题 6: blockdev --rereadpt 报错 "Device or resource busy"

```bash
# 原因：设备已挂载时无法重新读取分区表
# 解决：NVMe 设备使用 rescan_controller 方法

# NVMe 设备：
echo 1 > /sys/block/nvme0n1/device/rescan_controller

# 如果仍然无效，检查设备是否被占用：
lsof /dev/nvme0n1
fuser -vm /dev/nvme0n1
```

### 问题 7: growpart 报错 "NOCHANGE"

```bash
# 原因 1：分区已占满磁盘，例如上次扩容在扩展文件系统前中断
# 原因 2：系统还没有识别到新的云盘容量
# 原因 3：该分区后面还有其他分区，无法扩大

# 以系统盘为例，按根挂载点确定磁盘，再对比磁盘和分区
ROOT_PART=$(findmnt -nro SOURCE --mountpoint /)
ROOT_PART=${ROOT_PART%%\[*}
DISK=$(lsblk -dnro PKNAME "$ROOT_PART")
lsblk "/dev/$DISK"

# 分区已占满磁盘：跳过 growpart，直接扩展文件系统
xfs_growfs /              # XFS
resize2fs "$ROOT_PART"    # EXT4

# 磁盘仍显示旧容量：先重新扫描设备，再执行 growpart
echo 1 > "/sys/block/$DISK/device/rescan_controller"    # NVMe
blockdev --rereadpt "/dev/$DISK"                        # VirtIO/SATA
```

---

## 性能优化建议

### 1. 扩容前清理空间

不要用 `rm -rf /tmp/*` 清理临时文件。运行中的服务可能把套接字、锁文件和私有临时目录放在那里，删除后服务会出错。`systemd-tmpfiles` 按主机已有的规则只清理过期文件，规则的核对方法见 [alinux-admin 的文件系统指南](../alinux-admin/references/filesystem-management.md)。

```bash
# 清理包管理器缓存
yum clean all

# 按现有规则清理过期的临时文件
systemd-tmpfiles --clean --prefix=/tmp --prefix=/var/tmp

# 查看正在运行的内核和已安装的内核
uname -r
rpm -q kernel-core
```

需要删除旧内核时，保留最新的两个版本，新内核无法启动时还能回退。先列出将删除的软件包，征得用户同意后再执行删除：

```bash
# 列出除最新两个版本以外的内核软件包，没有输出表示不需要清理
dnf repoquery -q --installonly --latest-limit=-2

# 删除上面列出的软件包
dnf remove $(dnf repoquery -q --installonly --latest-limit=-2)
```

正在运行的内核不在最新的两个版本之内时，dnf 会拒绝删除。先重启到新内核再清理。

### 2. 扩容后优化

```bash
# XFS 文件系统优化
xfs_info /

# 检查是否需要重新平衡
xfs_fsr /
```

### 3. 监控扩容过程

```bash
# 监控磁盘 I/O
iostat -x 1

# 监控文件系统使用率
watch -n 1 'df -h /'
```

---

## 参考文档

### 阿里云官方文档
- [阿里云 CLI 安装与配置](https://help.aliyun.com/zh/cli/)
- [ResizeDisk API](https://help.aliyun.com/zh/ecs/API/ResizeDisk)
- [DescribeDisks API](https://help.aliyun.com/zh/ecs/API/DescribeDisks)
- [云盘扩容 FAQ](https://help.aliyun.com/zh/ecs/disk-resizing-and-shrinking-faqs)
- [NVMe 云盘在线扩容](https://help.aliyun.com/zh/ecs/user-guide/online-expand-nvme-disk)

### Linux 内核文档
- [XFS 文件系统文档](https://xfs.org/)
- [EXT4 文件系统文档](https://ext4.wiki.kernel.org/)
- [Btrfs 文件系统文档](https://btrfs.wiki.kernel.org/)

---

**适用版本**: Alinux4  
**最后更新**: 2026-03-19  
**依赖技能**: aliyun-ecs
