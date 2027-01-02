# 阈值与证据对照

`load-triage` 的判定顺序、证据字段与阈值档位。修改阈值时以
`scripts/load_triage.py` 的 `THRESHOLDS` 字典为准，并同步本文件与 `SKILL.md`。

## 判定顺序

按优先级从 1 到 6 判定，命中即停。前一条命中后不再评估后续条件，因此
`evidence` 里只出现主导瓶颈的证据。

| 优先级 | verdict | 触发条件（满足任一） | 证据字段 |
| --- | --- | --- | --- |
| 1 | `cpu-steal` | `steal_pct` > 5.0 | `cpu.steal_pct` |
| 2 | `io-saturated` | `iowait_pct` > 20.0；或 `psi.io.some.avg10` > 30.0 | `cpu.iowait_pct`、`psi.io.some_avg10` |
| 3 | `memory-pressure` | `available_pct` < 5.0；或 `psi.memory.full.avg10` > 10.0；或窗口内 `pswpin` ≥ 1 | `memory.available_pct`、`psi.memory.full_avg10`、`vmstat_delta.pswpin`、`memory.swap_used_kb` |
| 4 | `cpu-saturated` | `busy_pct` > 80.0（`procs_running` > 2×核数时为明确积压） | `cpu.busy_pct`、`load.procs_running` |
| 5 | `writeback-pressure` | `dirty_pct` > 20.0；或窗口内 `pgscan_direct` ≥ 1 | `memory.dirty_pct`、`vmstat_delta.pgscan_direct` |
| 6 | `no-bottleneck` | 以上均未命中 | `cpu.busy_pct`、`cpu.iowait_pct`、`load.load1` |

## 字段口径

| 字段 | 来源 | 口径说明 |
| --- | --- | --- |
| `cpu.*_pct` | `/proc/stat` 聚合 `cpu` 行 | 两次采样的 tick 差 ÷ 窗口总 tick；**不是**开机累计值 |
| `cpu.busy_pct` | 同上 | `100 − (idle + iowait)`；`iowait` 单独列出，避免 I/O 被算成 CPU 忙 |
| `memory.available_pct` | `/proc/meminfo` `MemAvailable` | 可用量占 `MemTotal`；`MemFree` 小不代表内存不足 |
| `memory.dirty_pct` | `/proc/meminfo` `Dirty` | 脏页占 `MemTotal` 的比例 |
| `psi.*.avg10` | `/proc/pressure/{cpu,io,memory}` | 内核 4.20+ 且未关闭 PSI 时存在；容器内需暴露 `/proc/pressure` |
| `load.procs_running` | `/proc/loadavg` 第 4 字段 | 可运行队列（R 状态），不含 D 状态 |
| `vmstat_delta.*` | `/proc/vmstat` | 两次采样求差；`pswpin` 是换入累计页数，`pgscan_direct` 是直接回收页数 |

## 档位解读

| 指标 | 正常 | 关注 | 告警 |
| --- | --- | --- | --- |
| `iowait_pct` | < 5% | 5%–20% | > 20% |
| `steal_pct` | 0%–1% | 1%–5% | > 5% |
| `available_pct` | > 20% | 5%–20% | < 5% |
| `busy_pct` | < 50% | 50%–80% | > 80% |
| `dirty_pct` | < 5% | 5%–20% | > 20% |

## 组合模式

同一组异常在不同组合下指向不同根因，判定顺序已编码这些常见组合：

- **`iowait` 高 + `pswpin` 有增量**：先判 I/O（优先级 2），但换页本身也会制造 I/O。
  看 `next_steps` 两条都跑，确认是磁盘慢导致换页，还是内存不足导致刷盘。
- **`busy` 高 + `procs_running` 远小于核数**：单线程或低并发把 CPU 打满，
  加机器没用，要先拆热点线程。
- **`load1` 高 + `busy` 低 + `procs_running` 低**：load 被 D 状态进程（不可中断睡眠）抬高，
  典型是磁盘或网络存储卡住，直接看 I/O，不要归因 CPU。
- **无 PSI + `iowait` 不高但业务慢**：说明瓶颈可能不在本机资源，检查下游依赖与连接堆积。

## 不做什么

- 不写 `/proc/sys`、不调 `sysctl`、不改 `cgroup` 限额——归因只读，调参走 `ktuner`
- 不基于单次 1 秒采样给出最终结论；业务已在卡时用 `--interval 3` 复采
- 不把 `MemFree` 小当成内存不足，也不把 `load1` 高直接当成 CPU 瓶颈
