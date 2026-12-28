---
name: ktuner
version: 0.1.0
description: 内核参数自动调优。分析系统配置，输出调优建议并可一键应用，支持自动回滚。使用场景：系统性能优化、安全加固、内核参数诊断。
layer: core
lifecycle: production
allowedTools:
  - run_shell_command
---

# ktuner — 内核参数自动调优

## 核心能力

ktuner 是确定性规则引擎（非 LLM），评估 208 条内核调优规则，输出 JSON 格式的诊断结果和建议。

**所有输出在 stdout，格式为 JSON。错误输出在 stderr，格式也是 JSON。**

## 使用流程

### 第一步：诊断

```bash
ktuner check
```

输出示例：
```json
{
  "score": 30,
  "predicted_score": 100,
  "total_checked": 208,
  "counts": {
    "performance": 47,
    "security": 8,
    "high_confidence": 11,
    "writable": 55,
    "network": 35,
    "memory": 8,
    "io": 3,
    "cpu": 1
  },
  "recommendations": [
    {
      "param": "net.ipv4.tcp_rfc1337",
      "current": "0",
      "recommended": "1",
      "reason": "防止 TIME_WAIT 状态下的 RST 攻击",
      "confidence": "high",
      "category": "security",
      "subcategory": "network",
      "writable": true
    }
  ],
  "environment": "物理机/虚拟机",
  "system": { "kernel": "6.6.102+", "cpu_cores": 2, "memory_gb": 8 },
  "workload": "mixed",
  "services": ["Nginx", "PostgreSQL"]
}
```

**根据 score 判断是否需要调优**：90+ 优秀，70-89 良好，低于 70 建议调优。

可选参数：
- `--category net|mem|io|cpu|security` — 只看某一类（可重复指定，取并集）
- `--conservative` — 只看高置信度建议
- `--only <参数名>` / `--exclude <参数名>` — 仅检查或排除指定参数（不可混用）

### 第二步：向用户解释建议

遍历 recommendations 数组，用中文向用户解释每条建议的 reason 和影响。

如果用户想了解具体参数（支持一次查询多个）：
```bash
ktuner why <参数名> [<参数名>...]
```

### 第三步：应用（需要 root，必须用户确认后才执行）

**⚠️ 重要：tune 和 fix 会修改内核参数，必须先向用户展示建议内容，得到明确确认后再执行。**

预览模式（不修改）：
```bash
sudo ktuner tune --dry-run
```

应用全部建议（支持 `--category`、`--conservative`、`--only`、`--exclude`）：
```bash
sudo ktuner tune
```

只修一个参数：
```bash
sudo ktuner fix <参数名>
```

### 第四步：回滚（如果需要）

先单独执行只读预览。下面以恢复 `vm.dirty_bytes` 为例，实际使用时请换成用户指定的参数。

```bash
sudo ktuner rollback --list vm.dirty_bytes
```

预览失败或 `count` 为零时停止。逐项核对 `pending`，向用户列出每个 `param` 的当前值（`live`）和将恢复的值（`previous`）。如果记录中还有配对的 `vm.dirty_ratio`，它也会一起恢复。

若 `drifted` 为 `true`，说明当前值和调优时写入的值不同，请先核对后续变更。若 `live` 和 `drifted` 为 `null`，说明无法读取当前值，请先排查。

**只有用户确认了全部受影响的条目，才按预览时的范围执行回滚。** 支持多个参数名，也可按 `--category` 或 `--exclude` 筛选。范围或系统状态发生变化时重新预览。

```bash
sudo ktuner rollback vm.dirty_bytes
```

以下示例中两条记录均已恢复。`Full` 表示本次选中的条目全部恢复，其他参数的记录仍会保留。

```json
{ "param": "vm.dirty_bytes", "restored": 2, "restored_params": ["vm.dirty_bytes", "vm.dirty_ratio"], "failed": 0, "skipped": 0, "status": "Full" }
```

如果用户要恢复全部记录，先单独预览完整清单。

```bash
sudo ktuner rollback --list
```

用户明确确认整份清单后才可执行下列命令。完整回滚成功后会移除回滚记录。

```bash
sudo ktuner rollback
```

## 退出码

| 退出码 | 含义 |
|--------|------|
| 0      | 成功（`check`/`why`：系统或查询参数已最优；`tune`/`fix`/`rollback`：已应用/已恢复） |
| 1      | `check`/`why`：存在待优化建议（非错误）；`tune`：存在建议但无法写入/部分写入失败（如容器内只读 `/proc/sys` 下 `status` 为 `"blocked"`）；`rollback`：恢复未完成 |
| 2      | 错误（详见 stderr 的 JSON） |

`why` 在任一被查询参数仍有待优化建议时返回 `1`（全部已是 `"optimal"` 时才返回 `0`），`tune` 在所有可写项都失败或没有任何建议可写入（`"status": "blocked"`）时也会返回 `1` 而非错误 `2`。rollback 完全恢复或有效的空记录返回 `0`。未完成时返回 `1`，检查 stdout JSON 的
`restored`、`failed`、`skipped` 计数以及 `failures` / `missing` 明细；恢复记录会保留，可排查后重试。命令错误返回 `2`，
详情见 stderr JSON。

## 约束

- tune / fix / rollback 需要 **root 权限**（使用 `sudo`）
- check / why 不需要 root
- `kernel.core_pattern`、`kernel.modprobe` 等代码执行参数被禁止写入
- 调优后如发现性能劣化，按第四步预览并确认需要恢复的范围
