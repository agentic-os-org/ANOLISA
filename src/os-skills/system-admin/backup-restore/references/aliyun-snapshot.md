# 阿里云快照备份与恢复

适用范围：阿里云 ECS 云盘的块级快照备份、自动快照策略、镜像创建、跨地域复制。
此层面由阿里云平台管理，独立于操作系统，即使系统损坏也不受影响。

---

## 操作准则

1. **必须先检测阿里云环境**，确认是 ECS 实例后再继续
2. **必须向用户说明将执行的操作并获得明确确认**，再调用任何 aliyun-cli 命令
3. 快照会产生**阿里云费用**，操作前告知用户
4. 回滚磁盘会**覆盖当前数据**，务必二次确认

---

## JSON 解析辅助函数

aliyun-cli 返回 JSON，用 python3 解析比 grep 更可靠：

```bash
# 用法：echo "$JSON" | python3 scripts/json_get.py '.SnapshotId'
python3 scripts/json_get.py '.SnapshotId' <<< "$JSON"
```

`json_get.py` 只按点号路径读取对象字段，不使用 `eval`；缺少字段、路径为空或中间值不是对象时会输出错误并以非零状态退出。详细说明见 `references/json-get-helper.md`。

成功时，`ecs_snapshot_id.py` 和 `ecs_backup_id.py` 只向标准输出写入一行 ASCII 资源 ID，不附加 BOM。批量快照、自动快照策略和从快照新建云盘的示例也按此格式逐行输出 ID。即使设置了 `PYTHONIOENCODING`，后续命令也能收到原始 ID。

从 `backup-restore` 技能目录运行下方的快照创建脚本。脚本使用 Python 3 和 `scripts/ecs_snapshot_id.py` 核对 [CreateSnapshot 响应](https://help.aliyun.com/zh/ecs/developer-reference/api-ecs-2014-05-26-createsnapshot)。只有命令成功且响应中有明确的 `s-` 开头的快照 ID 时，脚本才报告已提交；响应开头的 UTF-8 BOM 会被忽略。若无法确认，请先按云盘和快照名称核对状态，避免重复提交。

`ecs_snapshot_id.py` 从 stdin 读取一份 JSON；若 stdin 已关闭或不可读、输入不是合法 JSON（包括重复键或非标准数字），或缺少合法的 `s-` 开头 `SnapshotId`，它会向 stderr 输出一行诊断（`Cannot read an unambiguous CreateSnapshot response` 或 `Missing or invalid SnapshotId in CreateSnapshot response`）并以非零状态退出，不输出 traceback 或快照 ID。若 stdout 的文件描述符已关闭或其管道的读取端已关闭，它会向 stderr 输出 `Cannot write the ID to stdout` 并以状态码 `1` 退出。此时请按云盘和快照名称核对状态，避免重复提交。
脚本不接受命令行参数：未知参数以 argparse 用法错误（状态 2）退出，`--help` 打印用法并以状态 0 退出；此时标准输出不可写同样输出 `Cannot write the ID to stdout` 并以状态 1 退出。

---

## 第一步：检测阿里云 ECS 环境

```bash
INSTANCE_ID=$(curl -s --connect-timeout 3 \
    http://100.100.100.200/latest/meta-data/instance-id 2>/dev/null)

if [ -z "$INSTANCE_ID" ]; then
    echo "[FAIL] 未检测到阿里云 ECS 环境，无法使用云快照功能"
    exit 1
fi

REGION=$(curl -s http://100.100.100.200/latest/meta-data/region-id)
ZONE=$(curl -s http://100.100.100.200/latest/meta-data/zone-id)

echo "[OK] 检测到阿里云 ECS 环境"
echo "  实例 ID：$INSTANCE_ID"
echo "  地域：  $REGION"
echo "  可用区：$ZONE"
```

---

## 第二步：安装并配置 aliyun-cli

Alinux 4 仓库源内置了aliyun-cli，直接 dnf 或 yum 安装

```bash
dnf install aliyun-cli 
# or
yum install aliyun-cli
```

### 配置认证方式

**方式 A：RAM 角色（推荐——ECS 绑定 RAM 角色，无需 AK）**

```bash
RAM_ROLE=$(curl -s http://100.100.100.200/latest/meta-data/ram/security-credentials/)

if [ -n "$RAM_ROLE" ]; then
    echo "[OK] 检测到 RAM 角色：$RAM_ROLE"
    aliyun configure set \
        --mode EcsRamRole \
        --ram-role-name "$RAM_ROLE" \
        --region "$REGION"
else
    echo "[WARN] 未绑定 RAM 角色，将使用 AccessKey 认证"
fi
```

**方式 B：AccessKey（手动输入）**

```bash
# 交互式配置（会提示输入 AccessKey ID 和 Secret）
aliyun configure
```

### 验证配置

```bash
aliyun ecs DescribeInstanceAttribute \
    --InstanceId "$INSTANCE_ID" \
    --region "$REGION" \
    | python3 -c "import sys,json; d=json.load(sys.stdin); print(f'实例名：{d[\"InstanceName\"]}  状态：{d[\"Status\"]}')"
```

---

## 云盘快照备份

### 查询实例挂载的云盘

在第一步已确认的实例上查询。下列清单使用 [阿里云 CLI 的分页聚合](https://help.aliyun.com/zh/cli/aggregation-of-paging-interface-results)
获取全部页面。`--MaxResults` 设置单页上限，`--pager` 负责跟进 `NextToken`。
没有结果时，CLI 可能把聚合字段输出为 `null`，表格查询将其按空数组处理。

```bash
aliyun ecs DescribeDisks \
    --region "$REGION" \
    --InstanceId "$INSTANCE_ID" \
    --MaxResults 50 --pager path=Disks.Disk \
    --output cols=DiskId,DiskName,Category,Size,Device,Status rows='Disks.Disk || `[]`'
```

### 对单块云盘创建快照

单独执行时，请先导出第一步确认的 `REGION`，并将 `DISK_ID` 替换为目标云盘 ID。

```bash
#!/bin/bash
set -euo pipefail

: "${REGION:?请先确认地域}"
if ! command -v python3 >/dev/null || [[ ! -f scripts/ecs_snapshot_id.py || ! -r scripts/ecs_snapshot_id.py ]]; then
    echo "请安装 Python 3 并从 backup-restore 技能目录运行" >&2
    exit 1
fi
DISK_ID="d-bp1xxxxxxxxxxxx"
SNAPSHOT_NAME="manual-$(date +%Y%m%d-%H%M%S)"

echo "即将对云盘 $DISK_ID 创建快照，名称：$SNAPSHOT_NAME"
echo "此操作将产生阿里云快照存储费用，是否继续？[y/N]"
read -r CONFIRM
[ "$CONFIRM" != "y" ] && echo "已取消" && exit 0

SNAPSHOT_ID=$(aliyun ecs CreateSnapshot \
    --region "$REGION" \
    --DiskId "$DISK_ID" \
    --SnapshotName "$SNAPSHOT_NAME" \
    --Description "手动备份 $(date '+%Y-%m-%d %H:%M:%S')" \
    | python3 scripts/ecs_snapshot_id.py) || {
    echo "无法确认云盘 $DISK_ID 的快照请求，请先核对 $SNAPSHOT_NAME 的状态" >&2
    exit 1
}

echo "[OK] 快照创建请求已提交"
echo "  快照 ID：$SNAPSHOT_ID"
echo "  请按快照 ID 查询创建进度"
```

### 批量备份实例所有云盘

单独运行脚本时，请先导出第一步确认的 `REGION` 和 `INSTANCE_ID`。清单获取失败或云盘 ID 重复时先重新核对挂载情况。若创建过程中断，请按已返回的快照 ID 核查进度，避免重复创建。

```bash
#!/bin/bash
set -euo pipefail

: "${REGION:?请先确认地域}" "${INSTANCE_ID:?请先确认实例 ID}"
if ! command -v python3 >/dev/null || [[ ! -f scripts/ecs_snapshot_id.py || ! -r scripts/ecs_snapshot_id.py ]]; then
    echo "请安装 Python 3 并从 backup-restore 技能目录运行" >&2
    exit 1
fi
TIMESTAMP=$(date +%Y%m%d-%H%M%S)

# 先获取完整清单。管道任一环节失败均在创建快照前退出。
DISK_IDS=$(aliyun ecs DescribeDisks \
    --region "$REGION" \
    --InstanceId "$INSTANCE_ID" \
    --MaxResults 50 --pager path=Disks.Disk \
    | python3 -c '
import json, re, sys
disks = json.load(sys.stdin.buffer)["Disks"]["Disk"]
if disks is None:  # CLI 聚合后的空列表
    disks = []
ids = [disk["DiskId"] for disk in disks]
if any(not isinstance(key, str) or not re.fullmatch(r"d-[A-Za-z0-9-]+", key) for key in ids):
    sys.exit("云盘 ID 无效，请重新核对清单")
if len(ids) != len(set(ids)):
    sys.exit("云盘 ID 重复，请重新核对清单")
for disk_id in ids:
    sys.stdout.buffer.write((disk_id + "\n").encode("ascii"))
')

if [[ -z "$DISK_IDS" ]]; then
    echo "未找到挂载的云盘，未提交快照请求"
    exit 0
fi
mapfile -t DISKS <<< "$DISK_IDS"
echo "地域 $REGION，实例 $INSTANCE_ID，以下 ${#DISKS[@]} 块云盘将创建快照并产生存储费用"
printf '%s\n' "${DISKS[@]}"
echo "确认执行？[y/N]"
read -r CONFIRM
[ "$CONFIRM" != "y" ] && echo "已取消" && exit 0

for DISK_ID in "${DISKS[@]}"; do
    SNAP_NAME="batch-${TIMESTAMP}-${DISK_ID}"
    SNAP_ID=$(aliyun ecs CreateSnapshot \
        --region "$REGION" \
        --DiskId "$DISK_ID" \
        --SnapshotName "$SNAP_NAME" \
        | python3 scripts/ecs_snapshot_id.py) || {
        echo "无法确认云盘 $DISK_ID 的快照请求，请先核对 $SNAP_NAME 的状态" >&2
        exit 1
    }
    echo "[已提交] 云盘 $DISK_ID → 快照 $SNAP_ID"
done
```

### 查询快照状态

```bash
# 查询指定快照的进度
aliyun ecs DescribeSnapshots \
    --region "$REGION" \
    --SnapshotIds "[\"$SNAPSHOT_ID\"]" \
    --output cols=SnapshotId,SnapshotName,Status,Progress,SourceDiskSize \
    --output rows=Snapshots.Snapshot

# 列出当前实例的所有快照
aliyun ecs DescribeSnapshots \
    --region "$REGION" \
    --InstanceId "$INSTANCE_ID" \
    --MaxResults 50 --pager path=Snapshots.Snapshot \
    --output cols=SnapshotId,SnapshotName,CreationTime,Status,SourceDiskSize rows='Snapshots.Snapshot || `[]`'
```

---

## 自动快照策略

### 创建自动快照策略

先确认地域、目标云盘和快照费用，获得用户授权后再按顺序执行以下两个 Bash 片段。[创建策略](https://help.aliyun.com/zh/ecs/developer-reference/api-ecs-2014-05-26-createautosnapshotpolicy)成功后，还需[应用到云盘](https://help.aliyun.com/zh/ecs/developer-reference/api-ecs-2014-05-26-applyautosnapshotpolicy)才能为该盘安排自动快照。

```bash
set -euo pipefail
: "${REGION:?请先确认地域}"
command -v python3 >/dev/null || { echo "请安装 Python 3" >&2; exit 1; }

# 每天凌晨 2 点自动快照，保留 7 天
POLICY_ID=$(aliyun ecs CreateAutoSnapshotPolicy \
    --region "$REGION" \
    --regionId "$REGION" \
    --autoSnapshotPolicyName "daily-backup-policy" \
    --timePoints '["2"]' \
    --repeatWeekdays '["1","2","3","4","5","6","7"]' \
    --retentionDays 7 \
    | python3 -c '
import json, re, sys

def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate key")
    return fields

def reject_constant(token):
    raise ValueError("invalid number")

try:
    text = sys.stdin.buffer.read().decode("utf-8-sig")
    data = json.loads(text, object_pairs_hook=unique_fields, parse_constant=reject_constant)
except (OSError, ValueError, RecursionError):
    sys.exit(1)
key = data.get("AutoSnapshotPolicyId") if isinstance(data, dict) else None
if not isinstance(key, str) or not re.fullmatch(r"sp-[A-Za-z0-9][A-Za-z0-9_-]*", key):
    sys.exit(1)
sys.stdout.buffer.write((key + "\n").encode("ascii"))
') || {
    echo "无法确认自动快照策略已创建，请先在 $REGION 核对 daily-backup-policy 的状态" >&2
    exit 1
}
echo "[OK] 自动快照策略已创建：$POLICY_ID"
```

### 将策略应用到云盘

单独执行时，请先设置已核实的 `REGION`、`POLICY_ID` 和 `DISK_ID`。若调用失败，先检查该盘已关联的策略，再决定是否重试。

```bash
set -euo pipefail
: "${REGION:?请先确认地域}" "${POLICY_ID:?请先确认策略 ID}" "${DISK_ID:?请先确认云盘 ID}"
aliyun ecs ApplyAutoSnapshotPolicy \
    --region "$REGION" \
    --regionId "$REGION" \
    --autoSnapshotPolicyId "$POLICY_ID" \
    --diskIds "[\"$DISK_ID\"]" || {
    echo "无法确认策略 $POLICY_ID 已应用到云盘 $DISK_ID，请核对关联状态" >&2
    exit 1
}

echo "[OK] 自动快照策略已应用到云盘 $DISK_ID"
```

### 查看现有策略

```bash
aliyun ecs DescribeAutoSnapshotPolicyEx \
    --region "$REGION" \
    --output cols=AutoSnapshotPolicyId,AutoSnapshotPolicyName,TimePoints,RetentionDays,Status \
    --output rows=AutoSnapshotPolicies.AutoSnapshotPolicy
```

---

## 快照恢复

> **回滚是高危操作（覆盖当前数据、不可撤销），建议引导用户到阿里云控制台操作。**
> 控制台提供可视化确认流程，比 CLI 更安全。

### 回滚云盘（引导用户到控制台）

告知用户：

1. 打开实例控制台：`https://ecs.console.aliyun.com/server/${INSTANCE_ID}/detail?regionId=${REGION}#/`
2. 备份 → 选择要回滚的云盘备份 → 点击「回滚云盘」
3. 选择目标快照，确认执行
4. **系统盘回滚**需要先停止实例（控制台会自动提示）
5. **数据盘回滚**需要先卸载数据盘

提醒用户：
- 回滚会**覆盖云盘当前所有数据，不可撤销**
- 系统盘回滚需要**停机**，业务会中断
- 建议回滚前先对当前状态**再创建一个快照**作为保底

### 从快照新建云盘（不影响当前数据，可 CLI 执行）

从快照创建新云盘，挂载后手动拷贝所需文件。将下方示例保存为 Bash 脚本，替换 `SNAPSHOT_ID`，并导出第一步确认的 `REGION`、`ZONE` 和 `INSTANCE_ID`。

[创建云盘](https://help.aliyun.com/zh/ecs/developer-reference/api-ecs-2014-05-26-createdisk)后，在控制台按返回的云盘 ID 核对可用区和状态。云盘与实例在同一可用区且状态为 `Available` 时，才确认[挂载](https://help.aliyun.com/zh/ecs/developer-reference/api-ecs-2014-05-26-attachdisk)。中途退出不会释放云盘，重试前请先核对已有资源，避免重复创建和计费。

```bash
#!/bin/bash
set -euo pipefail

: "${REGION:?请先确认地域}" "${ZONE:?请先确认可用区}" "${INSTANCE_ID:?请先确认实例 ID}"
command -v python3 >/dev/null || { echo "请先安装 Python 3" >&2; exit 1; }
SNAPSHOT_ID="s-bp1xxxxxxxxxxxx"
DISK_NAME="restored-$(date +%Y%m%d-%H%M%S)"

echo "将从快照 $SNAPSHOT_ID 在 $REGION 的 $ZONE 创建云盘 ${DISK_NAME}，会产生费用。确认创建？[y/N]"
read -r CONFIRM
[[ "$CONFIRM" == y ]] || exit 0

NEW_DISK_ID=$(aliyun ecs CreateDisk \
    --region "$REGION" \
    --ZoneId "$ZONE" \
    --SnapshotId "$SNAPSHOT_ID" \
    --DiskName "$DISK_NAME" \
    --DiskCategory cloud_essd \
    | python3 -c '
import json, re, sys

def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields

def reject_constant(token):
    raise ValueError("non-standard JSON number")

try:
    response = json.load(sys.stdin.buffer, object_pairs_hook=unique_fields,
                         parse_constant=reject_constant)
except (ValueError, RecursionError, OSError):
    sys.exit("无法解析 CreateDisk 响应")
disk = response.get("DiskId") if isinstance(response, dict) else None
if not isinstance(disk, str) or not re.fullmatch(r"d-[A-Za-z0-9][A-Za-z0-9-]*", disk):
    sys.exit("CreateDisk 响应缺少有效的 DiskId")
sys.stdout.buffer.write((disk + "\n").encode("ascii"))
') || {
    echo "无法确认创建结果，未请求挂载。请按名称 $DISK_NAME 核对云盘状态" >&2
    exit 1
}

echo "创建请求返回云盘 ID：${NEW_DISK_ID}。请确认云盘位于 $ZONE 且状态为 Available"
echo "确认将 $NEW_DISK_ID 挂载到实例 ${INSTANCE_ID}？[y/N]"
read -r CONFIRM
[[ "$CONFIRM" == y ]] || exit 0

aliyun ecs AttachDisk \
    --region "$REGION" \
    --InstanceId "$INSTANCE_ID" \
    --DiskId "$NEW_DISK_ID" || {
    echo "无法确认挂载结果，请核对云盘 $NEW_DISK_ID 与实例 $INSTANCE_ID 的挂载关系" >&2
    exit 1
}

echo "[OK] 挂载请求已提交。确认云盘 $NEW_DISK_ID 已挂载到实例后，使用 lsblk 核对设备名再手动挂载文件系统"
```

---

## 镜像备份（整机备份）

镜像包含系统盘 + 所有数据盘快照，可用于创建完全相同的新实例。

从 `backup-restore` 技能目录运行。请先确认地域和实例。只有 [CreateImage](https://help.aliyun.com/zh/ecs/developer-reference/api-ecs-2014-05-26-createimage) 命令成功且返回有效的镜像 ID 时，才查询镜像状态。提交后仍需等待镜像可用。

`ecs_backup_id.py` 从 stdin 读取 CreateImage 或 CopySnapshot 响应，二进制或文本流均可，响应开头的 UTF-8 BOM 会被忽略。若 stdin 已关闭或不可读，它会输出 `Cannot read the <Action> response`；输入不是合法 JSON（包括重复键或非标准数字）时输出 `Cannot parse the <Action> response`；缺少合法的 `m-` 或 `s-` 开头 ID 时输出 `Missing or invalid <Field> in the <Action> response`。这些诊断写入 stderr 并以非零状态退出，不输出 traceback 或 ID；若 stdout 的文件描述符已关闭或其管道的读取端已关闭，它会输出 `Cannot write the ID to stdout` 并以状态码 `1` 退出。此时请先核对已提交的请求，避免重复提交。

```bash
set -euo pipefail
: "${REGION:?请先确认地域}" "${INSTANCE_ID:?请先确认实例 ID}"
if ! command -v python3 >/dev/null ||
    [[ ! -f scripts/ecs_backup_id.py || ! -r scripts/ecs_backup_id.py ||
       ! -f scripts/json_get.py || ! -r scripts/json_get.py ]]; then
    echo "请安装 Python 3 并从 backup-restore 技能目录运行" >&2
    exit 1
fi

IMAGE_NAME="image-$(hostname)-$(date +%Y%m%d)"

echo "即将基于当前实例创建整机镜像（含系统盘快照）"
echo "镜像名称：$IMAGE_NAME"
echo "创建镜像期间实例可正常运行，但可能有轻微 I/O 影响"
echo "确认执行？[y/N]"
read -r CONFIRM
[ "$CONFIRM" != "y" ] && echo "已取消" && exit 0

IMAGE_ID=$(aliyun ecs CreateImage \
    --region "$REGION" \
    --InstanceId "$INSTANCE_ID" \
    --ImageName "$IMAGE_NAME" \
    --Description "整机备份 $(date '+%Y-%m-%d %H:%M:%S')" \
    | python3 -B scripts/ecs_backup_id.py CreateImage) || {
    echo "无法确认镜像创建请求，请先核对实例 $INSTANCE_ID 的镜像 $IMAGE_NAME" >&2
    exit 1
}

echo "[OK] 镜像创建请求已提交"
echo "  镜像 ID：$IMAGE_ID（创建完成前状态为 Creating）"

# 查询镜像状态
aliyun ecs DescribeImages \
    --region "$REGION" \
    --ImageId "$IMAGE_ID" \
    --output cols=ImageId,ImageName,Status,Progress \
    --output rows=Images.Image
```

---

## 快照跨地域复制

从 `backup-restore` 技能目录运行。请将示例值替换为已确认的源快照和目标地域。[CopySnapshot](https://help.aliyun.com/zh/ecs/developer-reference/api-ecs-2014-05-26-copysnapshot) 返回目标快照 ID 后，仍需在目标地域核对复制状态。

```bash
set -euo pipefail
: "${REGION:?请先确认源地域}"
if ! command -v python3 >/dev/null ||
    [[ ! -f scripts/ecs_backup_id.py || ! -r scripts/ecs_backup_id.py ||
       ! -f scripts/json_get.py || ! -r scripts/json_get.py ]]; then
    echo "请安装 Python 3 并从 backup-restore 技能目录运行" >&2
    exit 1
fi

SOURCE_SNAPSHOT_ID="s-bp1xxxxxxxxxxxx"
TARGET_REGION="cn-beijing"

echo "即将将快照 $SOURCE_SNAPSHOT_ID 复制到地域 $TARGET_REGION"
echo "跨地域复制会产生额外费用，确认执行？[y/N]"
read -r CONFIRM
[ "$CONFIRM" != "y" ] && echo "已取消" && exit 0

COPY_NAME="cross-region-$(date +%Y%m%d)"
COPY_ID=$(aliyun ecs CopySnapshot \
    --region "$REGION" \
    --SnapshotId "$SOURCE_SNAPSHOT_ID" \
    --DestinationRegionId "$TARGET_REGION" \
    --DestinationSnapshotName "$COPY_NAME" \
    --DestinationSnapshotDescription "跨地域复制 $(date '+%Y-%m-%d %H:%M:%S')" \
    | python3 -B scripts/ecs_backup_id.py CopySnapshot) || {
    echo "无法确认快照 $SOURCE_SNAPSHOT_ID 的复制请求，请先核对 $TARGET_REGION 中的 $COPY_NAME" >&2
    exit 1
}

echo "[OK] 跨地域复制已提交"
echo "  目标地域：$TARGET_REGION"
echo "  目标快照 ID：$COPY_ID"
```

---

## 快照清理

```bash
# 列出超过 30 天的旧快照
set -euo pipefail
aliyun ecs DescribeSnapshots \
    --region "$REGION" \
    --InstanceId "$INSTANCE_ID" \
    --MaxResults 50 --pager path=Snapshots.Snapshot \
    | python3 -c "
import sys, json
from datetime import datetime, timedelta
cutoff = datetime.utcnow() - timedelta(days=30)
snaps = json.load(sys.stdin)['Snapshots']['Snapshot'] or []
for s in snaps:
    ct = datetime.strptime(s['CreationTime'][:19], '%Y-%m-%dT%H:%M:%S')
    if ct < cutoff:
        print(f'{s[\"SnapshotId\"]}  {s[\"SnapshotName\"]}  {s[\"CreationTime\"][:10]}')
"

# 删除指定快照（谨慎操作）
SNAP_TO_DELETE="s-bp1xxxxxxxxxxxx"
echo "即将删除快照 $SNAP_TO_DELETE，此操作不可撤销"
echo "输入 YES 确认："
read -r CONFIRM
[ "$CONFIRM" != "YES" ] && echo "已取消" && exit 0

aliyun ecs DeleteSnapshot \
    --region "$REGION" \
    --SnapshotId "$SNAP_TO_DELETE"

echo "[OK] 快照 $SNAP_TO_DELETE 已删除"
```

---

## 常见错误处理

| 错误信息                      | 原因                 | 解决方法                                                 |
| ----------------------------- | -------------------- | -------------------------------------------------------- |
| `InvalidAccessKeyId`        | AK 无效或已失效      | 重新配置 `aliyun configure`                            |
| `Forbidden.RAM`             | RAM 角色权限不足     | 在 RAM 控制台为角色添加 `EcsFullAccess` 或快照相关权限 |
| `IncorrectDiskStatus`       | 云盘状态不允许操作   | 检查云盘是否已挂载/正在使用                              |
| `OperationConflict`         | 实例正在进行其他操作 | 等待当前操作完成后重试                                   |
| `SnapshotCreationFail`      | 快照创建失败         | 检查账户余额、云盘状态                                   |
| `command not found: aliyun` | aliyun-cli 未安装    | 执行第二步的安装流程                                     |
