# ktuner

ktuner 是面向 AI Agent 的确定性内核调优引擎。它对运行中的系统评估 208 条规则，输出结构化 JSON 建议，让 Agent（或用户）能安全地诊断、应用、回滚内核参数改动。

---

## 概述

ktuner 是规则引擎，不是 LLM：每条建议都来自读取 `/proc/sys` 和 `/sys` 的硬编码规则，因此结果可复现、可解释。它覆盖网络、内存、I/O、CPU、安全类参数，对当前系统打分，并预测调优后的分数。

它设计为被 cosh 及其他 ANOLISA 兼容 Agent 作为工具调用，但命令行同样可以手动使用。

磁盘 `rq_affinity` 建议会考虑 `threadirqs` 启动参数和 PREEMPT_RT。引号内的参数值不会引入独立 flag 或 `--` 分隔符；实际分隔符后的参数属于 init。

---

## 安装

ktuner 以 RPM 形式发布，支持 Linux x86_64（仅 system mode）。通过 ANOLISA 组件管理器安装，显式选择 RPM backend——ktuner 没有 raw 发布，且 backend 之间没有回退：

```bash
sudo anolisa install ktuner --backend rpm
```

也可以直接安装 RPM 并让 ANOLISA 纳入管理：

```bash
sudo yum install ktuner
sudo anolisa --install-mode system adopt ktuner
```

或者从源码构建：

```bash
cd src/ktuner
cargo build --release
# 二进制在 target/release/ktuner
```

只读使用可直接运行二进制（`./target/release/ktuner check`）。若要让 `ktuner` 全局可用——`ktuner tune`（需 root）以及 cosh 首次运行集成（只运行可信路径下 root 拥有的二进制）都要求如此——请安装到系统路径：

```bash
sudo install -o root -g root -m 755 target/release/ktuner /usr/local/bin/ktuner
```

下面的示例假设 `ktuner` 已在 `PATH` 中。

---

## 快速开始

```bash
# 诊断 —— 只读，无需 root
ktuner check                   # 分数 + 所有建议
ktuner check --category net    # 仅某一类别
ktuner check --category net --category mem   # 可重复，取并集
ktuner check --conservative    # 仅高置信度建议
ktuner check --only vm.swappiness   # 只报告点名的参数
ktuner check --exclude vm.dirty_ratio   # 报告其余全部、去掉这一项

# 预览改动但不应用（无需 root）
ktuner tune --dry-run
ktuner fix vm.swappiness --dry-run

# 应用建议（需要 root）
sudo ktuner tune               # 应用全部
sudo ktuner tune --conservative
sudo ktuner tune --exclude vm.dirty_ratio   # 应用其余全部、跳过这一项
sudo ktuner tune --only vm.swappiness       # 只应用点名的参数

# 修复单个参数
sudo ktuner fix vm.swappiness

# 解释参数为何应该改 —— 多个参数共用一份诊断
ktuner why net.core.somaxconn vm.swappiness

# 撤销 ktuner 做的所有改动，或点名的已记录参数
sudo ktuner rollback          # 破坏性且终结：恢复并删除 ledger
sudo ktuner rollback --list   # 只读预览回滚将恢复的内容
sudo ktuner rollback --list vm.swappiness   # 只预览回滚 vm.swappiness 将恢复的内容
sudo ktuner rollback vm.swappiness net.core.somaxconn   # 回滚点名的已记录参数
sudo ktuner rollback --exclude vm.swappiness   # 恢复其余全部已记录条目、跳过这一项
sudo ktuner rollback --list --exclude vm.swappiness   # 预览同一集合
sudo ktuner rollback --category net   # 只恢复账本中该分类的条目
sudo ktuner rollback --list --category net   # 预览同一集合
```

运行 `fix` 示例时，请选用本机 `ktuner check` 推荐的参数；`vm.swappiness` 仅作示例。

`ktuner fix <param> --dry-run` 以与 `tune --dry-run` 相同的形态预览这一次
单参数写入（`dry_run`、`status`、`blocked`、`would_apply`、`would_skip`，
写入会清零互斥孪生时两者都会多出 `would_clear`），不写入任何东西并以 `0` 退出，
便于改参数前先看清结果。它不需要 root；参数不在计划里、不可写或运行时危险时，
与 `sudo ktuner fix <param>` 给出完全相同的 stderr JSON 与退出码，因此预检不会
与被预览的命令不一致。

真实 `fix` 返回 `fixed`（按输入原样回显的名字）与 `param`（这次写入在账本中记录的键，
即 `rollback --list` 列出、`rollback <param>` 回答的那个键）。用 `vm/swappiness`
这类别名指定参数时，两者不同。

真实 `tune` 或 `fix` 用 `cleared` 列出写入清零的互斥孪生，形状与 `would_clear`
相同：恰好是账本为 `rollback` 记录的孪生。没有清零任何孪生时不出现该键。

真实 `tune` 也会点名它写了什么：`written` 每次写入一条，给出参数、`previous`
（账本记录的原值，`rollback` 恢复的就是它）与 `applied`（内核实际生效的值）——
正是单参数 `fix` 已经报告的那一对。该键恒出现；没有写入任何参数时返回空列表，
原值读不到的只写参数报告 `previous: null`，因为这次写入无法记账。

所有输出为 stdout 上的 JSON，错误为 stderr 上的 JSON。退出码：`0` 成功、
`1` check 发现可改进项、diff 发现差异或 rollback 仍有值未恢复、`2` 命令错误。
回滚遇到写入失败或路径缺失时返回 `1`（包括部分恢复），仍在 stdout 输出 JSON 计数，
并保留记录以便重试。本体还会点名恢复了什么——`restored_params` 列出实际落地的账本 key，
它不等于调用方点名的集合：互斥孪生会随清零它的条目一起恢复，`--exclude` / `--category`
的选择也在引擎内部展开——以及留下了什么：`failures` 为每个没能落地的条目给出一条
`{"param", "error"}`，`missing` 列出记录路径已不存在的条目；三个键都只在有话可说时出现，
所以既没有恢复、也没有留下任何东西的回滚保持原来的四个计数器，四种调用形态的报告方式一致。空记录为成功的无操作（`0`）；
记录缺失或无法读取为命令错误（`2`）。
`sudo ktuner rollback <param>` 对命中的账本条目遵循同一套契约——账本同时记录互斥孪生时
两者一起恢复（写任一半都会把另一半清零）——并在 JSON 中以 `param` 回显该条目；
账本里没有的参数是命令错误（`2`）。

位置参数可以给多个，一次撤掉多参数调优：整批在同一把账本锁内完成，持久化文件按剩余账本
只重新生成一次，两个参数之间不会留下写了一半的状态。输出保留聚合计数键，把 `param` 换成
`params`——每个参数解析出的账本 key，按输入顺序去重。每个名字都适用与单个参数相同的契约；
只恢复了一部分的批退役已落地的条目、保留其余以便重试并退出 `1`，而任一名字不在账本里就在
动任何东西之前拒绝整条命令（`2`），与单参数版本同一条命令错误。

`ktuner check` 根据运行中的进程识别服务（`services`）和工作负载（`workload`）。
进程退出后，即使父进程尚未回收它，也不会再触发针对该服务的调优建议。
如果只有主线程退出，仍有工作线程运行，ktuner 会继续识别该进程。

`check --only <param>`（可重复）只报告点名的建议，`check --exclude <param>`
（可重复）报告其余全部。名字的解析与 `fix`/`why` 完全一致，选择在
`--category`/`--conservative` 过滤之后生效。未命中范围内任何建议的名字不是
错误：按给定拼写回显在 `unmatched_only`（或 `unmatched_exclude`）中——报告为空
时所有给出的名字都会出现。`score` 与 `total_checked` 描述系统、保持不变；
`predicted_score`、`counts` 与退出码跟随剩余的这份报告，与 `--category` 一直
以来的做法一致，因此什么都没选中时输出空建议列表、退出 `0`（诊断没有 blocked
状态）。两个参数互斥，同时给出是命令错误（`2`、stderr JSON），在读取系统信息
之前就被拒绝。
报告中的 `counts` 对象统计它携带的建议：按性质分为 `performance` 与
`security`，另有 `high_confidence`、`writable`，以及每个分类各一个计数——
`network`、`memory`、`io`、`cpu`——各自等于以同名分类运行 `check --category`
时保留的建议条数（安全类建议只计入 `security` 一次）。与其他计数一样，它们跟随
`--category`、`--only`、`--exclude` 过滤后剩下的报告。
在混合使用 cgroup v1 和 v2 的主机上，`check` 从
`/sys/fs/cgroup/unified` 读取 v2 限制，从同级的控制器挂载目录读取 v1 限制。
例如，若 v1 将内存限制为 1 GiB，v2 的 cpuset 只允许使用一个 CPU，
`system.memory_gb` 和 `system.cpu_cores` 就都会显示 1。
若 v2 直接挂载在 `/sys/fs/cgroup`，名为 `unified` 的子组按普通 cgroup 处理。

报告中的 `system` 对象描述这台机器本身：原有的 `kernel`、`cpu_cores`、
`memory_gb`、`numa_nodes` 之外，新增 `os_distro`、`cpu_model`、`disks`
清单（每块磁盘一条，携带磁盘规则的门槛字段 `hidden`、`holders`、
`available_schedulers`）与 `network` 清单（每个网卡 `name`/`speed_mbps`，
`speed_mbps: 0` 表示速率未知，不是零）。`cpu_cores` 与 `memory_gb` 是规则
用于缩放的生效值，会被约束进程的 cgroup 限额夹紧；`cpu_cores_host` 与
`memory_gb_host` 是宿主本身的值——没有限额约束时两者相等，有限额时宿主值
更大。

例如，所有 cgroup v1 控制器可以共同挂载在 `/sys/fs/cgroup`。若宿主有 64 个
CPU 和 128 GiB 内存，作业的 cpuset 只允许使用 2 个 CPU，内存上限为 4 GiB，
则 `ktuner check` 会报告 `cpu_cores: 2` 和 `memory_gb: 4`，同时保留
`cpu_cores_host: 64` 和 `memory_gb_host: 128`。

`ktuner why <param>…` 解释一个或多个参数。单个参数保持原有的平铺形态：推荐项携带
`check` 对同一参数发布的字段（没有任何写路径会采纳时带 `skip_reason`），已达推荐值的
参数输出 `{"param": …, "current": …, "status": "optimal"}`。两个及以上参数在一次运行里
回答、共用一份诊断——逐参数单独调用会让每个进程各跑一遍完整的系统诊断。输出携带
`count` 与 `params`：按命令行顺序每个参数一条，按 `fix` 相同的别名政策去重
（`vm/swappiness` 与 `vm.swappiness` 是同一参数；`block/sda/scheduler` 这类 sysfs
身份保持原样），每个元素与该参数单独调用时的对象完全相同。至少一条是推荐项时 `why`
退出 `1`，全部 optimal 时退出 `0`；找不到或读不到的参数以自身错误拒绝整条命令——
退出 `2`、stderr JSON 点名该参数、stdout 为空——批处理绝不回答半个问题。
`tune --exclude <param>`（可重复）把点名的建议移出计划：不写入、不进回滚账本、
不持久化。排除在 `--category` 与 `--conservative` 过滤之后生效；被排除项在输出中
以 `would_skip`（原因 `excluded`）列出，未命中范围内任何建议的名字则出现在
`unmatched_exclude` 中（计划为空时是全部给出的名字），而不是让命令失败。把全部建议
排除是 `blocked` 运行、退出码 `1`，与任何无可应用项的计划一致。互斥 sysctl 对中写入另一半时，内核仍会把
被排除的一半清零；ktuner 记录被清零的原值，`rollback` 可以恢复。

`tune --only <param>`（可重复）是 `--exclude` 的镜像——两者互斥，同时给出是
命令错误（`2`）。只有点名的建议留在计划里；范围内其余条目出现在 `would_skip`
中、原因为 `not_selected`，未命中范围内任何建议的名字回显在 `unmatched_only`
中而不是让命令失败（什么都没选中是 `blocked` 运行、退出码 `1`）。与
`--exclude` 一样，它只筛计划：写入互斥孪生的另一半时，内核仍会把被留下的
一半清零。

---

网络 conf 参数中的网卡身份区分大小写。`net/ipv4/conf/Br0.100/forwarding` 和 `net.ipv4.conf.Br0.100.forwarding` 指向同一网卡；`br0.100` 是不同的身份。IPv6 遵循相同规则。网卡包含字面点时，持久化记录使用首个分隔符为斜杠的 sysctl.d 键，让 systemd 保留这些点。此行为支持已有有效记录或自定义库推荐；当前内置规则不生成逐 VLAN 推荐。

`sudo ktuner rollback --list` 也会报告当前实际状态：每个待回滚条目新增 `live`（此刻从该条目路径读到的值；路径读不到时为 `null`——设备已消失、模块未加载）、`drifted`（`live` 是否仍与记录的 `applied` 一致；没有可比较的 live 值时为 `null`）、`category`（记录该条目的规则给出的类别——与 `check` 同一小写拼写；记录本身没有类别时为 `null`，例如本字段出现之前写入的记录或导入写入的记录）和 `cleared_by`（当内核把这一条作为互斥配对的副作用清零时，点名是哪一个条目的写入清零了它——用那一行自己发布的 `param` 拼写，两行因此能对上；没有孪生清零它的条目为 `null`，也就是调用方要求的 0；清零点不在本次列表中的孪生也为 `null`）。没有它，一行没人要求过的 `applied` 为 `0` 会看起来像 ktuner 主动关掉了这个旋钮。这些字段都是对现有形态的新增——`count`、`pending` 以及记录的 `param`/`applied`/`previous` 取值都不变——读不到值不算错误，命令仍以 `0` 退出。取值的呈现与比较与 ktuner 其他输出一致，sysfs 选项列表或多值 sysctl 不会被误报为漂移。`sudo ktuner rollback --list --drifted` 把列表收窄到记录值与内核不再一致的条目——被别的写者改掉的那些；路径读不到的条目不在其中（不带 `--drifted` 的 `--list` 仍能看到），`--drifted` 不带 `--list` 是用法错误。

`sudo ktuner rollback --list <param>…` 把这份预览收窄到 `rollback <param>…` 将恢复的内容：每个点名的条目，加上与它一起记录的互斥孪生，形态与顺序同完整列表——配对的两半都会列出，所以被清零那一半的 `cleared_by` 指向的正是本次列表中的一行。账本里没有的名字是与回滚相同的命令错误（`2`）。

`sudo ktuner rollback --exclude <param>…` 在一次事务里恢复账本中除点名条目以外的全部条目，`sudo ktuner rollback --list --exclude <param>…` 以只读方式预览同一集合（`--drifted` 仍对剩余条目过滤）。被排除的条目留在账本里；与它一起记录的互斥孪生同样保留——写任一半都会在内核里把另一半清零（`v6.6 mm/page-writeback.c:518`、`v6.6 mm/util.c:810`），孪生对是一个恢复单元，排除任一半都保留整个单元。输出保留全量回滚的键；没有命中账本的名字回显在 `unmatched_exclude` 中而不是让命令失败，与 `tune --exclude` 报告惰性排除的方式一致。全部条目被排除时什么都不恢复，输出与空账本相同（`status "Nothing"`、退出码 `0`），账本保留这些被排除的记录。`rollback <param>…` 与 `--exclude` 是相反的指令，同时给出是用法错误（`2`，stderr JSON）。

`sudo ktuner rollback --category <cat>…` 只恢复账本中类别匹配的条目（取值与 `check`、`tune` 相同，
可重复、取并集），`sudo ktuner rollback --list --category <cat>` 只读预览同一集合，`--drifted` 仍对
剩余条目过滤。选中的正是 `tune --category <cat>` 会写的条目——类别随规则写入的记录一起保存，因为参数名
说明不了它背后的规则是不是安全规则（`net.core.bpf_jit_harden` 是 `net.*` 参数上的安全建议），选择
从不按参数名猜。`--exclude` 叠加在类别选择之上：先按类别选、再排除，未命中名字的回显与
`rollback --exclude` 一致。没有类别的记录（本字段出现之前写入的账本，或库导入）任何类别都不选中，
按名字回显在 `unclassified` 中。选中为空时什么都不恢复，输出与空账本相同（`status "Nothing"`、
退出码 `0`），账本保留；`rollback <param>…` 与 `--category` 同时给出是用法错误（`2`，stderr JSON），
未知类别按 `check`、`tune` 的报错文字拒绝。

## 观察磁盘读写活动

先用 `ktuner disk-io --help` 确认当前版本支持此命令。在业务运行时，
把示例中的 `sda` 换成第一条命令列出的设备名。也可指定
`/proc/diskstats` 中的分区名或映射设备名。

```bash
ktuner disks
ktuner disk-io --interval-ms 1000 sda
```

命令只需普通用户对该文件的读取权限。它读取两次
[Linux 磁盘统计](https://docs.kernel.org/admin-guide/iostats.html)，
不产生压测流量，也不应用调优。可以给出一个或多个设备名，不带 `/dev/` 前缀。
默认等待 1,000 毫秒，`--interval-ms` 可设为 1 至 60,000 毫秒。

JSON 中的 `elapsed_ms` 是两次读取中点之间实际经过的毫秒数。
`devices` 数组按首次指定的顺序列出设备，同名设备只出现一次。
每行用 `device` 标识设备，并给出以下测量值。

- `reads`、`writes` 统计采样期间块设备完成的读写请求数，
  `read_iops`、`write_iops` 是相应的每秒速率。请求数可能与应用的读写调用次数不同。
  例如，在 loop 设备上，调用一次 `fsync` 可能使已完成的写请求数增加一次，写入扇区数保持不变。
- `sectors_read`、`sectors_written` 按[每扇区 512 字节](https://docs.kernel.org/block/stat.html)计数。
  `read_mib_per_sec`、`write_mib_per_sec` 的单位为 MiB/s。
  例如，250 毫秒内传输 2,048 个扇区对应 4 MiB/s。

空闲设备返回零值。关闭统计也可能使计数不变。命令会核对每个设备所属
磁盘的 `queue/iostats`，分区使用整盘的设置。任一次读到统计已关闭，
或只有一次能读到开关时，整份采样无效。若两次都无法读取开关，
或仅在两次检查之间短暂关闭统计，仍可能漏检。

统计包含该设备上的所有负载。将分区与整盘相加，
或将映射设备与其成员相加，可能重复计算流量。重建分区可能使计数归零，
即使整盘序号和分区设备号都没变。KTuner 会在采样前后核对可用的
整盘序号（`diskseq`）和 sysfs 分区标记文件的设备号与 inode。
任一标识改变或只能在一端取得时，整份采样无效。若 sysfs 不可用
或这些标识也被复用，仍可能无法识别设备替换。

完整报告的退出码为 0。指定设备的记录缺失或重复、必需计数无效、
设备号改变或计数回退时，退出码为 2，标准错误流输出 JSON 错误，
标准输出不保留部分结果。

---

## 检查报告中的网卡速率

绑定接口可能把 veth 固定的 10,000 Mbps 加到物理端口速率上。
例如，千兆网卡与 veth 绑定后，内核可能报告 11,000 Mbps。KTuner
会过滤该虚高速率以及通过 VLAN、网桥传递的虚高读数。混合绑定接口
以其余端口的速率之和为上限，求和时排除已断开和备用的成员。
网桥以其余端口的最高速率为上限。若可能参与计算的端口速率未知，
KTuner 跳过这项比较。

如果绑定速率中包含多个活动物理端口的贡献，`system.network` 可以在
绑定接口名下保留它们的合计速率。KTuner 会检查各成员的链路状态，
并核对包括虚拟端口在内的活动成员速率之和是否与内核读数一致。
例如，两条 5 Gbps 链路与一个活动 veth 绑定后，即使内核报告
20,000 Mbps，调优也按 10,000 Mbps 计算。veth 断开或处于备用状态时，
实际的 10,000 Mbps 聚合速率也会保留。这里的速率表示链路能力，
不代表实测吞吐量。

### 部署前按预计负载检查

服务尚未启动时，可先按预计负载查看建议。例如，在部署延迟敏感型数据库之前，
可以单独查看脏页比例建议。

```bash
ktuner check --workload io-latency --only vm.dirty_ratio
```

`--workload` 接受 `memory-intensive`、`io-throughput`、`io-latency`、
`network-intensive` 或 `mixed`。报告的 `workload` 是评分和建议采用的负载，
`detected_workload` 是根据实际主机识别的负载。评估之后再应用筛选条件。
省略选项时，`check` 自动识别负载，报告中没有 `detected_workload`。

这里只指定规则使用的负载类别。硬件、进程和监听端口仍来自本机。
此选项仅限 `check`，不会写入设置，也不会改变后续 `tune` 的行为。

## 权限边界

| 命令 | Root | 作用 |
|------|------|------|
| `diff` | 否 | 仅读取指定的两份报告 |
| `check`、`why`、`pressure` | 否 | 只读诊断；绝不写内核 |
| `tune --dry-run`、`fix <param> --dry-run` | 否 | 预览改动，不写入 |
| `disk-io` | 否 | 读取块设备实时统计 |
| `tune`、`fix`、`rollback` | 是（`sudo`） | 写 `/proc/sys`；非 root 直接报错。`rollback --list` 只读但同样需要 root（ledger 是 0700 root 目录下的 0600 文件） |

安全保证：

- **代码执行 deny-list**：可能导致代码执行的参数（`kernel.core_pattern`、`kernel.modprobe`、`kernel.hotplug` 等）在所有写入路径上被无条件阻止。匹配基于解析后的文件系统路径，因此拼写变体无法绕过。
- **并发操作**：tune、fix、库导入和 rollback 通过同一把锁串行执行原值读取、写入、账本更新和持久化。过期诊断值不会被用作新的回滚原值；无法读取账本时阻止新写入。此保证不覆盖外部 sysctl 写入者或崩溃恢复。
- **回滚安全**：已应用的改动会被记录；部分回滚失败时绝不丢弃其余参数的原始值。
- **无自主 root**：应用或回滚变更需要 root。通过 cosh 调用时，沙箱守卫与权限提示确保任何 `sudo ktuner tune` 都经人工批准才执行。

---

## 离线比较两份报告

在维护前后分别运行一次 `check`，保持主机、ktuner 版本和筛选条件一致。
每次都保留标准输出。发现建议时 `check` 会返回 `1`，报告仍然可用。

```bash
ktuner check > before.json
# 完成维护后再执行下一条命令
ktuner check > after.json
ktuner diff before.json after.json
```

可以把两份文件复制到另一台装有此命令的 Linux 主机上比较。
`diff` 无需 root，不执行诊断，也不读取回滚记录。它按 `param` 原名匹配，
保留大小写和标点。输出始终包含三个按参数名排序的 JSON 对象。

- `added` 只在后一份报告出现，值为新的建议。
- `removed` 只在前一份报告出现，值为原来的建议。筛选条件变化也会让建议消失，不能据此断定问题已修复。
- `changed` 在两份报告中都出现，用 `before` 和 `after` 展示发生变化的建议。

每份建议比较 `current`、`recommended`、`writable`、可选的 `skip_reason`、
`confidence`、`category` 和 `subcategory`。评分、主机信息、说明文字与行顺序不影响结果。

三个对象都为空时返回 `0`，有任何差异时返回 `1`。请使用完整的 `check` 输出。
文件不可读、缺少必需的报告或建议字段、参数名为空或同一份报告中参数重名时，
命令返回 `2`，仅在标准错误中输出 JSON 错误。

---

## 采样资源压力

运行 `ktuner pressure --interval-ms 500`，在同一个等待窗口测量系统级 CPU、内存和 I/O 停顿。
省略选项时默认等待一秒。每项的 `some_us` 与该项的实测间隔 `elapsed_us` 对照，
其中已包含 `full_us`。系统级 CPU 的 `full_us` 始终为 `null`。
整项为 `null` 表示缺少可比较的读数，零表示计数没有增加。容器中可能看到宿主机的压力。
命令不会修改设置。全部读数不可用时，以 JSON 返回错误，退出码为 2。

---

## 配合 cosh 使用

cosh 通过 skill 定义（`src/os-skills/system-admin/ktuner/`）自动发现 ktuner，无需接线——用自然语言提问即可：

```
> “看看这台机器的内核参数能不能优化”
> “按数据库负载优化内核”
```

首次 Linux 认证时，如果系统路径下有可信的 ktuner，cosh 会显示一行非阻塞提示。用 `/ktuner enable` 查看只读的 `ktuner check` 报告，或 `/ktuner disable` 不再提示。也可以在 `/settings` 里通过 `general.ktunerCheck` 修改。cosh 绝不自行应用改动。

---

## 参见

- [OS Skills](../os-skills/index.md)
- 完整参考：`src/ktuner/README.md`
