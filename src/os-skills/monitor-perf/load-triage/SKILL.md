---
name: load-triage
version: 0.1.0
description: Linux 系统"为什么慢"的一分钟定位技能。采集 CPU、内存、PSI、脏页与负载队列快照，给出单一主导瓶颈（CPU 饱和 / 内存压力 / I/O 饱和 / 虚拟化抢占 / 回写压力）及其证据行，并给出下一步只读排查命令。适用于巡检发现 load 高、业务响应变慢、监控告警抖动、容器宿主机性能排查。只做只读归因，不自动调参。
layer: system
lifecycle: operations
category: monitoring
tags: [performance, load, cpu, memory, io, psi, troubleshooting, linux]
dependencies:
  - ktuner
license: Apache-2.0
---

# Load triage - 负载快速定位

## 核心定位

回答一个问题：**这台机器现在慢，慢在哪一条资源上？**

一次采样（默认 1 秒）读四类证据，输出一个主导瓶颈 + 证据行 + 下一步命令。归因只读，调参交给 `ktuner`。

**重要约束：**

- 🔍 **只读**：只读 `/proc`，不写 sysctl、不动内核参数、不重启服务
- 🎯 **单一结论**：多指标同时异常时按优先级只给一个主导瓶颈，避免"全都慢"的空结论
- 📊 **要求有增量**：CPU 与 I/O 用两次采样求差，不用开机以来的累计值
- 🚫 缺少 `/proc/pressure`（内核未开 PSI）时自动降级为 CPU/内存/负载三种证据，不报错

---

## 何时使用

- 用户说"机器很卡 / load 很高 / 业务变慢"，但没有说明是 CPU、内存还是磁盘
- 监控告警抖动，需要判断告警是真的资源打满还是短时毛刺
- 容器宿主机排查：怀疑 CPU 被邻居抢占（steal）
- 扩容、迁移、改配置前的基线快照

不适用：明确已知的单一组件问题（Redis 慢查、MySQL 锁等待走各自的 admin 技能）；需要调参落地的场景（本技能只定位，落地走 `ktuner`）。

---

## 一分钟用法

```bash
# 采集 1 秒并输出人读结论
python3 scripts/load_triage.py

# 机器已经在卡，需要更长窗口（3 秒）
python3 scripts/load_triage.py --interval 3

# 只输出 JSON，便于 Agent 或监控系统消费
python3 scripts/load_triage.py --json

# 离线分析已保存的快照（复现问题、做回归测试）
python3 scripts/load_triage.py --from snapshot.json
```

快照保存：

```bash
python3 scripts/load_triage.py --json > /tmp/load-snapshot.json
```

---

## 判定矩阵

按顺序判定，命中即停，`verdict` 字段给出主导瓶颈：

| 优先级 | 判定 | 证据阈值 | verdict |
| --- | --- | --- | --- |
| 1 | 虚拟化抢占 | `steal` 增量占 CPU 总时间 > 5% | `cpu-steal` |
| 2 | I/O 饱和 | `iowait` > 20%，或 PSI `io.some avg10` > 30% | `io-saturated` |
| 3 | 内存压力 | `MemAvailable` < 5%，或 PSI `memory.full avg10` > 10%，或采样窗口内有 swap 换入 | `memory-pressure` |
| 4 | CPU 饱和 | CPU busy > 80% 且可运行队列 > 2×CPU 核数 | `cpu-saturated` |
| 5 | 回写压力 | `nr_dirty` > 20% 内存，或 `pgscan_direct` 有明显增量 | `writeback-pressure` |
| 6 | 均未命中 | — | `no-bottleneck` |

无 PSI 支持时跳过 2、3 中的 PSI 分项；判定顺序与阈值不变。阈值集中在
`scripts/load_triage.py` 的 `THRESHOLDS` 字典，修改阈值需同步本表与
[阈值与证据对照](references/quickref.md)。

---

## 输出结构

```json
{
  "verdict": "io-saturated",
  "summary": "I/O 饱和：iowait 31.2%，io PSI some avg10 44.6%，await 高",
  "evidence": ["cpu.iowait_pct=31.2", "psi.io.some_avg10=44.6"],
  "resources": {"cpu": {...}, "memory": {...}, "psi": {...}, "load": {...}},
  "next_steps": ["iostat -x 1 3 看 await/util 最高的设备", "..."],
  "meta": {"interval_s": 1.0, "kernel": "...", "psi_available": false}
}
```

`next_steps` 为只读排查命令，按顺序执行即可继续收敛。

---

## 下一步排查入口

| verdict | 首先看 | 命令 |
| --- | --- | --- |
| `cpu-steal` | 宿主机/邻居负载 | `top -H -b -n1 \| head -20`，云平台监控看同宿主 |
| `io-saturated` | 设备级延迟 | `iostat -x 1 3`、`pidstat -d 1 3` |
| `memory-pressure` | 谁在吃内存、是否换页 | `ps aux --sort=-rss \| head -10`、`vmstat 1 5` |
| `cpu-saturated` | 谁在跑、是否单线程打满 | `top -b -n1 \| head -15`、`ps -eo pid,comm,pcpu --sort=-pcpu \| head` |
| `writeback-pressure` | 脏页来源与回写速率 | `grep -E 'Dirty\|Writeback' /proc/meminfo`、`vmstat 1 5` |
| `no-bottleneck` | 应用层 | `ss -s`、`journalctl -n 50` |

---

## 常见误判

- **load 高但 CPU 空闲**：Linux 的 load average 计入不可中断睡眠（D 状态），磁盘慢也会把 load 拉高。看 `procs_blocked`，不要直接归因为 CPU。
- **iowait 高但设备很闲**：部分云盘与网络存储的 iowait 统计失真，需用 `iostat` 的 `await` 与 PSI `io` 交叉验证。
- **内存"剩余很少"**：`MemAvailable` 才是可用量，`MemFree` 小是正常的页缓存占用。
- **短时毛刺**：单次 1 秒采样容易误判，业务已在卡时用 `--interval 3` 再看一次。

---

## 引用文件

- [阈值与证据对照](references/quickref.md)：每个 verdict 的完整证据字段与阈值档位
- `scripts/load_triage.py`：采集与判定实现，`THRESHOLDS` 为唯一阈值来源
