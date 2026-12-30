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
- JSON 解析失败时输出 `json_get: invalid JSON: ...` 并以状态 1 退出。
- JSON 对象包含重复键（包括嵌套对象或未选中字段中的重复键）时输出 `json_get: invalid JSON: duplicate JSON key` 并以状态 1 退出，不会静默采用最后一个值。
- 参数数量错误时输出用法并以状态 2 退出。
- 脚本强制以 UTF-8 解码标准输入、以 UTF-8 输出标准输出，不受 `LANG`、`LC_ALL` 或 `PYTHONIOENCODING` 等调用方设置影响：字段值包含中文或 emoji 时，即使外层环境把 stdio 设为 `ascii`/GBK，也能正常读取并原样输出。
- 标准输入不是合法 UTF-8 时输出 `json_get: invalid JSON: ...`（解码错误）并以状态 1 退出，不打印 Traceback。
- 标准输入缺失（例如标准输入已关闭）时输出 `json_get: stdin is unavailable`；标准输入不可读时输出 `json_get: cannot read stdin: ...`；读取结果既不是文本也不是字节时输出 `json_get: stdin is not text or bytes`。这些情况都以状态 1 退出，不打印 Traceback。
- 标准输入开头的 UTF-8 BOM 会被忽略，与 `scripts/ecs_snapshot_id.py` 读取 CreateSnapshot 响应的方式一致。

## 示例

```bash
SNAP_ID=$(printf '%s' "$SNAP_RESULT" | python3 scripts/json_get.py '.SnapshotId')
DISK_IDS=$(printf '%s' "$DISK_RESULT" | python3 scripts/json_get.py 'Disks.Disk')
```

如果系统已安装 `jq`，也可以使用 `jq -r '.SnapshotId'`；两种方式都不会执行字段名中的代码。
