# JSON 字段读取辅助脚本

`scripts/json_get.py` 从标准输入读取 JSON，并按点号路径输出字段值。它不使用 `eval`，避免把调用方传入的字段名当成 Python 表达式执行。

## 用法

```bash
echo "$JSON" | python3 scripts/json_get.py '.SnapshotId'
echo "$JSON" | python3 scripts/json_get.py 'Disks.Disk'
```

## 行为

- 路径可以带前导点，例如 `.SnapshotId` 与 `SnapshotId` 等价。
- 字符串原样输出；数组、对象、数字、布尔值和 `null` 使用 JSON 形式输出。
- 路径为空、包含空段、字段缺失，或中间值不是 JSON 对象时，向 stderr 输出 `json_get: ...` 并以状态 1 退出。
- 整个输入必须是有效的 UTF-8 JSON，包括未选中的字段。解码或解析失败时，脚本向 stderr 输出 `json_get: invalid JSON: ...`，不输出字段值，并以状态 1 退出。
- 参数数量错误时输出用法并以状态 2 退出。

## 示例

```bash
SNAP_ID=$(printf '%s' "$SNAP_RESULT" | python3 scripts/json_get.py '.SnapshotId')
DISK_IDS=$(printf '%s' "$DISK_RESULT" | python3 scripts/json_get.py 'Disks.Disk')
```

如果系统已安装 `jq`，也可以使用 `jq -r '.SnapshotId'`；两种方式都不会执行字段名中的代码。
