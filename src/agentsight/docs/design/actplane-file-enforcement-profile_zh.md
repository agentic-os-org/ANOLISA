# ActPlane 文件拦截兼容 Profile

[English](actplane-file-enforcement-profile.md)

## 状态

已实现，并在内核版本为 `6.6.102-6.alnx4.x86_64` 的 Alibaba Cloud Linux
上完成验证。这是针对 ActPlane 官方版本
`a62e5d9d96f91101cda019519053e950d532380a` 的临时兼容层；上游合入等价能力
后应删除该兼容层。

## 决策

AgentSight 继续将 ActPlane 作为固定 revision 的 Cargo dependency，不复制其源码，
也不增加 Git submodule。enforcer 构建过程拉取该上游 revision，并应用
`patches/actplane/` 中的补丁队列。如果补丁无法应用，或源码树包含任何未经评审的
变化，构建会直接失败，从而显式暴露上游漂移。

systemd service 通过 `ACTPLANE_PINNED_PROFILE=file-enforcement` 选择兼容
profile。该 profile 只预留第一阶段渐进拦截所需的 map、tracepoint 和 BPF-LSM
程序：阻止 Agent 进程打开配置的敏感文件。如果 BPF LSM 未启用、profile 名称未知，
或现有 bpffs singleton 的 hook 集合不一致，启动会直接失败。
singleton 还会携带包含 ActPlane revision、profile 和兼容 schema 的 pinned metadata
alias；metadata 缺失或不匹配会被视为需要显式迁移的错误。

## 为什么需要精简 Profile

固定的上游全量 profile 在已验证内核上存在两个相互独立的 verifier 加载问题：

1. `trace_openat_exit` 和 `trace_rename_exit` 的 BPF 组合栈需要 544 字节，
   超过内核 verifier 的 512 字节限制。
2. `enforce_path_truncate` 调用 `bpf_d_path`，但已验证内核不允许该
   BPF-LSM hook 使用此 helper。

精简 profile 不会削弱已声明的文件打开策略。它只是不加载当前产品范围之外的
数据流 tracepoint 和文件 hook。网络拦截、进程执行拦截、taint 传递和时序策略
执行仍属于后续 profile，不能宣称已由本 profile 启用。

## 精确文件禁读

结构化契约增加可选的 `protections.read`，默认 false。
HTTP 模板通过独立的 `POST /api/enforcement/file-read-bindings` 接口选择该保护，
旧服务端会返回 404，而不是忽略未知字段后只下发禁止打开的策略；目录树禁读目标遵循下文的
独立契约，不支持该契约的后端会拒绝。协议保持 v5，策略 schema 版本不变：省略 false 字段保留旧载荷，
旧后端遇到值为 true 的未知字段会拒绝策略。

激活时对已持有的设备/inode 身份安装 `INODE_GUARD_READ`。文件打开、权限、
mmap 和 mprotect 钩子在深层策略求值前检查守卫，事件操作号 9 映射为 `read`。
`agent-file-guard` pinned marker 提升到 v6，并预留映射钩子；仅在全部所需 link
存在时，上报 `file_read_protection`。守卫覆盖别名及已打开的只读 FD，不影响未绑定
进程，也不隐含禁止删除或写入。

准入检查使用目标拓扑解析出的身份，拒绝已有的全部文件映射，包括私有映射与
PROT_NONE 映射。检查无法撤回已读取的内存，也不提供进程树或文件访问并发变化
期间的原子隔离保证。外部文件替换或密钥轮换后需重新下发；动态拓扑及 io_uring/AIO
仍在覆盖范围外。实测在 ALinux 6.6 上使用模拟文件及独立 enforcer、HTTP 服务、
UDS 和 pin root。

## 目录树禁读

健康接口上报 `directory_tree_read_protection` 时，`directory_tree` 目标接受
`protections.read`。禁读接口新增可选字段 `kind: "directory_tree"`；旧服务端忽略该字段后会因
目录不是普通文件而拒绝，旧 enforcer 在规范化阶段拒绝该目标，双方都不会静默缩小请求范围。

inode 守卫无法覆盖 Apply 之后新建的目录项，因此目录树禁读复用删除和普通写保护的按名称祖先
分类。降级时只为目录树禁读目标设置策略域 `read_mask`；精确文件禁读仍使用 `INODE_GUARD_READ`，
只含精确文件的策略不会增加每次读取的分类开销。设置该掩码后，打开、读权限、mmap 和 mprotect
钩子对普通文件分类，仅 PROTECTED 结果拒绝。UNKNOWN 与普通写保护一样放行，因为内部挂载上的
目录项无法走到命名空间根。列目录和元数据不受管控。

按名称分类意味着绑定进程可以通过新名称把 inode 带出范围。新增的 `path_link` LSM 钩子拒绝会
丢失禁读位的硬链接（事件操作号 10，`link`）；重命名守卫拒绝丢失禁读位的移动，以及替换或交换
稳定根目录或其祖先目录，否则替换后的目录会在之后接收未受保护的密钥。钩子看不到已有的外部
硬链接，因此 Apply 会在目标挂载命名空间中遍历已持有的目录树，不跟随软链接，拒绝链接数大于 1
的普通文件，跳过子树排除项，最多检查 100,000 个目录项。遍历同时记录范围内每个文件的身份，已有映射
既按身份也按目录树前缀拒绝：通过 bind 别名建立的映射能被识别，前缀匹配仍可覆盖已从目录树中删除但
仍被映射的文件。未绑定进程
之后创建的硬链接，以及未绑定进程替换根目录，仍在覆盖范围外。

激活记录从 56 字节增至 64 字节，因此所有 pinned profile marker 都会提升（file v8、credential v9、
full v9、agent-file-guard v10），旧 pin 会被重新安装，而不是按新布局误读。验证覆盖 Anolis
5.10.134（BPF LSM，回合了 `bpf_loop`）上的 inode-only 对象，使用私有 pin：引擎 map 级测试，
以及在 bind 别名、下层挂载、排除项和已持有 FD 条件下下发真实目录树策略的 enforcer 测试。
面向 `bpf_d_path` 内核的 full 对象和两个 aarch64 对象已重新编译，但未在真实内核上加载。

## ACS cgroup v1 组件验证版

基于 ANOLISA 提交 `1b09964d0f40510f4f1854f612ca8200b03e1906` 的
`feature/sight/cgroup-file-guard` 工作树新增可选的源码验证组件，并非已发布的
ACS 接入能力。仅启用 `cgroup-file-guard` feature 时，`agentsight-enforcer` 才导出
`cgroup_file_guard`。Host PID 后端、HTTP 路由和 attested 发布构建不变。
现有 v5 UDS/NDJSON 的 `cgroup` 子协议升级为2，采用精简登记、可选层级及
单Binding版本替换。显式设置AGENTSIGHT_CGROUP_CONFIG可接入已核验容器视图，
与旧PID复用UDS入口；精确文件仅删除已接通原生apply，读写所需完整映射准入
缺失时仍明确拒绝。登记/查询/释放可用不等于READY，尚不满足ACS完整防护验收。

### 已实现并验证

- 可信调用方提供 memory cgroup 目录 FD 和普通文件 FD。
  `RegisteredCgroup::verify` 核对 boot ID、v1 文件系统、控制器文件、inode ID
  及完整视图中的根层级。它不认证提供者，也不证明对象属于声明的 Pod/容器；
  这些仍是接入职责。只提供 root FD 不会获得私有目录的遍历权限。
- BPF 按目标 BTF 枚举定位当前任务的 v1 memory 控制器，通过
  `cgroup.ancestor_ids[root_level]` 匹配根，不依赖本地 PID、v2 helper、
  `bpf_d_path` 或 `bpf_loop`。原先向上查 32 层的算法在 40 层子树中漏管；
  直接核对祖先 ID 后，同一夹具通过。
- 十个钩子覆盖实测精确 inode 的打开、普通读写、删除、截断、改名、硬链接、
  新映射及 mprotect。拒绝根/子 scope 重叠；最多八个根，卸载前不复用注册槽。
  完整新代际先准备，再替换单条 hash 激活记录。旧代际/空策略更新及根容量耗尽
  不撤销旧策略。单目标解除绑定仅移除其激活记录。旧文件引用和规则保留到组件
  卸载，4096 条上限包含历史代际。
- 在启用 BPF-LSM 的 Anolis `5.10.134-19.2.an8.x86_64` 上，以独立
  PID/mount namespace 执行源码夹具。102 项检查包含拦截、非目标放行、fork/线程、
  已有 FD 操作、40 层后代、共享 inode 隔离、失败更新、解除绑定、映射预检拒绝
  及预期缺口复现。不能解释成 102 项安全保障。合成业务保留全部可用能力，但这不证明可以抵御
  持有管理能力的业务主动攻击执行组件。

### ACS 非 LSM 接入验证

在实际 ACS Lifsea `5.10.134-18.0.13.lifsea8.x86_64` 上进行了两轮隔离验证，
没有加载 BPF-LSM、修改启动参数或给予主业务容器额外能力。普通 raw tracepoint
夹具从 Sight sidecar 读取主容器、Sight 和 SecCore 的 memory cgroup 身份。

- 测试 sidecar 仅申请 BPF、PERFMON 和 SYS_RESOURCE，NoNewPrivs=1；未使用
  privileged、SYS_ADMIN 或 SYS_PTRACE。同一有效能力下，memlock 为 64 KiB 时
  最小 map 和两指令程序返回 EPERM，提高到 64 MiB 后均成功。64 MiB 是测试值，
  不是最终最小值或完整组件容量保证。
- 提高限制后撤去 SYS_RESOURCE 的有效和允许能力，仅保留 BPF/PERFMON，
  最小 map、简单程序以及普通 BPF 观测程序仍能成功加载和挂接。
  SYS_RESOURCE 在此用于提高硬限制，可由平台启动前预设 memlock 替代。
- 不共享 PID namespace 时，内核读到各容器的完整 memory cgroup ID、根层数和
  cgroup 名称，与容器内目录 inode 及 Kubernetes container ID 对照一致；
  新建子进程也获得同一容器身份。后一次测试的九项断言全部通过。
- 共享卷的两侧设备/inode 一致，Sight 只读挂载阻止写入；私有 STREAM、
  SEQPACKET Socket 均可传递 CLOEXEC cgroup FD。跨 PID namespace 的 peer PID
  为 0，不能用 PID 或同 UID0 代替可信 SecCore 授权。

这些结果证明了 ACS 上的非 LSM 加载及操作时身份读取机制，不是正式产品的
容器发现、登记或拦截验收。夹具只采样测试 getpgid 调用；没有证明无事件时的
完整目标发现，也未在只读 cgroupfs 中创建后代 cgroup。实际目录对象/可信归属
接入仍待实现，不能把读取 ID 成功等同于满足当前 RegisteredCgroup 的完整视图
核验。两个本轮测试 Pod 已删除，非 pinned 观测程序已卸载，原服务与 pins 未动。

### 目录执行与控制核心的源码增量

- `RegisteredFileView` 按受信目录 FD 使用 openat2 解析业务相对路径，拒绝符号
  链接、跨挂载和非规范路径，不借用服务自身根。同一挂载的目录树通过运行时
  dentry 祖先边界匹配，可保护绑定以后新建的文件及子目录；已有目录子树排除项
  按各目标独立位图处理，不抹除其他重叠目标的保护。
- 目录真机夹具通过 47 项检查，包括已有/新文件、新子目录、fork/线程、排除项、
  非目标放行、链接导入/导出拒绝、目录改名/删除、失败保旧和解绑。
  任意挂载拓扑、精确名称排除项、未来不存在的排除目录、既有硬链接别名及已有映射仍不属于完整支持范围。超过 64 层文件
  路径时拒绝不确定访问，不把超深访问当成允许。
- `RegisteredCgroup::verify_with_kernel` 从当前进程实际 FD 对应的 kernfs/cgroup
  对象读取完整 ID、层级和祖先数组，保留 boot、v1 memory 类型及 inode 校验。
  在局部 bind 挂载夹具中，旧父目录遍历明确失败，新内核核验通过；该路径无需
  共享 PID、完整父 cgroupfs 或额外 SYS_ADMIN。尚未在 ACS 上验证该新源码入口。
- `CgroupRuntime` 和 `CgroupControlService` 提供类型化控制执行核心、显式 UID
  授权、登记冲突、绑定幂等、代际和终态核对；控制连接断开不会自动 detach。
  这些仍是源码 API，默认 daemon 入口未替换；内置对象提供者缺少完整预检和
  独立生命周期证明时拒绝提交，不能把该核心当成已经可用的产品执行后端。
- `pin_kernel` 只在部署侧准备的私有空 bpffs 目录保活 maps/links，不清场其他
  pins；独立真实对象持有和恢复接管仍未实现。对象通道现已导出并通过四项
  实际 SEQPACKET/SCM_RIGHTS、类型、附件错数及 UID 授权回归。
- 规则和树 maps 使用按条目分配；控制元数据预算 512 KiB、最多 256 条绑定
  记录，最多八个根、4096 条含历史代际的规则/边界。不存在固定 64 MiB 内存
  预分配；实际进程、内核对象及引用开销仍须测量。

### cgroup v2 与单 Binding 接线增量

统一层级使用 `task->cgroups->dfl_cgrp`，v1继续使用memory CSS。每个根记录
层级类型，拒绝同执行实例混用v1/v2以避免同任务的first-match歧义。v2统一树
在本机5.10的104项精确文件检查通过，含40层后代、冻结任务映射核验、VMA超限拒绝及回收和预期缺口；v1/v2原生UDS
各16项核验精简登记、实际FD层级、幂等ID、版本拒绝、释放和失败不产生假绑定。
这不包含完整UDSapply成功/恢复验收，ACS未切换层级或启动参数。

SecCore长期FD托管实验已移除；真实引用及恢复由Sight负责。单Binding新版本
新ID、失败保旧及旧解绑隔离已有六项决策回归；生产预检与恢复仍阻塞apply。
规则/边界及真实引用分别限制4096，控制元数据512KiB，可信UDS入口最多八个
并发请求，不按64MiB预分配。目录Python夹具待保存编辑尚未恢复，未绕过修改。

### 映射预检与核验对象后的接管

5.10 映射迭代拒绝调用者局部 PID namespace、内核读取失败、超预算或不一致计数、
非法保护掩码和空的显式检查集合。v1 使用 PF_FROZEN；v2 核对 task 冻结位及
cgroup 完成标志。已冻结 v2 任务没有危险映射时可通过检测器，已有受保护映射
仍拒绝。检测器通过不代表生产提交期间已有冻结租约，原生读写 apply 仍被阻止。

私有 bpffs 接管夹具通过 27 项检查，包含非私有 pins 拒绝且内核状态不变。
打开旧 links 时核验重定位后的程序及引用
maps，不清空策略；恢复拒绝事务/代际不符及缺失、错误的文件分配身份，内核状态
不变。新 Sight 持有者取得真实引用后，旧持有者退出仍保留防护。这不等于运行时
元数据持久化或消除异常退出间隙的完整重启恢复证明，pinned_restart_recovery
仍为 false。两次查询 program-info 时清零未请求的缓冲长度，避免 5.10 返回 EFAULT。

### 无冻结准入与 enforcer 进程级保活

本期不冻结业务，只覆盖 enforcer 工作进程重启，不包含整个 sidecar 或持有进程
退出。显式设置 AGENTSIGHT_CGROUP_CONFIG 后，Sight 持有进程保留唯一执行核心，
enforcer 工作进程使用原 UDS，经父子 socketpair 转发。FD3 核验同 UID 父进程与
Socket 类型；连接丢失、超时或回应不匹配返回结果未知，不另起空执行器。业务拒绝
不会破坏通道。重复持有者在内核初始化前由私有锁拒绝；工作进程启动失败有界重试，
持有者死亡会终止工作进程，避免孤儿入口冒充防护。

v1/v2 真机各 22 项核验登记及释放记录在强杀/正常停止工作进程后保持、残缺外部
请求、业务拒绝、重复持有者、伪造工作模式和持有者死亡。能力新增缺省 false 的
enforcer_restart_recovery，只有持有者模式返回 true；pinned_restart_recovery
仍为 false。这些测试不包含成功 apply 和活动策略恢复的整体验收。

目标 5.10 BTF 未提供 task_vma 迭代器，实际单 VMA helper 探测被 verifier 拒绝为
unknown func bpf_find_vma#180；不能从 helper 枚举推断支持。无锁 mm->mmap/vm_next
扫描仅作诊断，完整无冻结映射准入未证实。原生读写 apply 返回 unsupported_environment
和明确原因。已有映射不会执行删除，精确文件删除独立核验；不丢弃请求操作或缩小范围。

空闲 debug 双进程 RSS 合计约 13.3 MiB、PSS 合计约 5.9 MiB；五个 maps 的
bytes_memlock 报告共 839680 字节。这是合成场景快照和 map 记账量，不是全部 BPF
实际物理开销或 ACS/满策略容量保证，不能把 64 MiB memlock 上限当预分配。

### 原生精确文件删除闭环

全部目标均为无排除项的精确文件、仅请求删除时，现已通过按操作区分的准入。
已有映射不会删除目录项，真实文件身份和删除 hooks 仍核验。请求包含读写或目录
要求时整份拒绝，保留原防护。提交后新的LSM授权可拒绝，但不追回提交前已授权的在途操作。

5.10上v1/v2原生UDS各61项通过，涵盖实际apply/enforced回执、删除EPERM、读写及
非目标放行、失败保旧、新版本新ID、旧解绑隔离、丢回执对账、40层后代、活动策略下
工作进程重启及显式解绑/释放。测试的io_uring UNLINKAT完成结果（含IOSQE_ASYNC、
工作进程重启后）拒绝受保护文件、允许合成对照；不推广为所有异步操作或完整读写/ACS功能。
能力通过exact_file_delete_protection=true区分，file_read_protection与ordinary_write_protection
保持false；恢复只覆盖enforcer工作进程，不覆盖整个持有者或sidecar。

受限UID0持有者仅BPF/PERFMON、NoNewPrivs=1时，v1/v2同样各61项通过，
不使用SYS_ADMIN/SYS_PTRACE。这台共享测试机上两cap配置在64MiB memlock下
仍加载失败，继承不限上限后通过；这是实验资源条件，不是生产默认或预分配，也不
证明64MiB足够。仅对此显式对照，夹具接受SIGHT_NATIVE_MINIMAL_CAPS=1及
SIGHT_NATIVE_MEMLOCK_BYTES=unlimited。

### 原生目录删除与精确名称排除增量

目录删除现已接入原生UDS，不静态枚举未来文件代替运行时匹配。已有子树排除
保留目录对象，精确名称排除按父目录分配身份加名称登记，可涵盖该名称的新inode，
但不豁免同inode的其他别名，也不将排除一个目录项扩大到后代。重叠目标的禁止
优先，某目标排除项不抵消另一目标。根及祖先锚点防止目标通过改名/删除上层目录
移走整棵受保护树。跨挂载、符号链接、未知排除父目录等仍明确拒绝。

当前5.10上v1/v2原生目录各38项通过，含新文件、名称/子树排除、重叠规则、
异步UNLINKAT、失败保旧、版本替换、迟到旧解绑、活动策略重启及显式撤销。
查询同时核验真实cgroup控制文件和内核激活代际；目录FD在rmdir后仍可存活，
不能凭nlink或缓存状态认定READY，根销毁实测返回degraded。

新增names map键为288字节，trees value由16增至24字节以持有祖先锚点；
旧pins因ABI不同明确拒绝，不清空后重建。此前47项目录组件报告和五map内存
快照属于历史布局，不作为新布局完整性/内存证据。directory_tree_delete_protection
明确区分仅删除能力，完整directory_tree/read/write能力仍false；读写无冻结映射
准入未解决，不能宣称全部缺口已完成。整个sidecar恢复仍不在本期范围。

### 边界与责任归属

AgentSight 尚待实现：完整目录排除项/挂载视图分类，已有映射预检，发布协议及
coordinator/提供者认证，pinned 重启接管和安全回收，完整违规审计，容器销毁及
重建验证和发布打包。未 pin 的组件 Drop 后卸载；仅 pin 内核不构成完整跨 daemon 退出持续防护。
绑定前已有的可写共享映射仍能写入，已通过修改字节并核对文件复现。
文件对象被替换后需重新下发。io_uring/AIO 异步路径和全部系统调用覆盖未验证。
这些组件未完成项不能全部交给 ACS 承担。

交给 ACS 评估的输入条件：实际是否同内核，可信容器到 v1 memory 身份及完整
层级视图，目标文件 FD 或解析权限，BPF-LSM/BTF 和钩子是否可用，enforcer 实际
能力、memlock/seccomp，cgroup 迁移/委托及生命周期通知，管理面隔离。
已复现可写外部迁移接口使任务离开保护范围。组件没有偷偷要求客户降低能力、
只读挂载 cgroup、共享 PID、迁移 v2 或开启 BPF-LSM；条件缺失必须报告，
不能以合成身份或绑定成功替代。

### 源码验证

从 `src/agentsight/` 执行，需要原生 Linux、可读内核 BTF、clang、bpftool
及 libbpf 构建依赖：

```bash
cargo test -p agentsight-enforcer -p agentsight-enforcement-protocol --features cgroup-file-guard --locked --offline
cargo build -p agentsight-enforcer --bins --example cgroup_file_guard --features cgroup-file-guard --locked --offline
sudo python3 crates/agentsight-enforcer/tests/cgroup_file_guard_live.py target/debug/examples/cgroup_file_guard
sudo python3 crates/agentsight-enforcer/tests/cgroup_holder_live.py target/debug/agentsight-enforcer
sudo python3 crates/agentsight-enforcer/tests/cgroup_holder_live.py target/debug/agentsight-enforcer --v2
sudo python3 crates/agentsight-enforcer/tests/cgroup_delete_native_live.py target/debug/agentsight-enforcer
sudo python3 crates/agentsight-enforcer/tests/cgroup_delete_native_live.py target/debug/agentsight-enforcer --v2
sudo python3 crates/agentsight-enforcer/tests/cgroup_directory_native_live.py target/debug/agentsight-enforcer
sudo python3 crates/agentsight-enforcer/tests/cgroup_directory_native_live.py target/debug/agentsight-enforcer --v2
```

真机测试前重建上述 feature 产物，不与无此 feature 的构建并行，以免覆盖同名二进制。
进程持有夹具会停止/强杀自己创建的进程，只测进程级保活；不修改客户业务。

删除闭环夹具另需cc编译有界io_uring探测器。
真机夹具另需实际启用的 v1 memory 挂载和 BPF-LSM、创建隔离 cgroup/namespace
进程的权限及足够 memlock。只创建随机测试 cgroup 和 `/data` 下的合成文件，
退出其持有的进程并卸载非 pinned 钩子；保留测试文件和空 cgroup。
不替换现有 AgentSight 服务或 pins。这不是 ACS 部署命令，example 生成的身份
仅用于测试。

## 构建约定

`make build-enforcer` 会调用 `scripts/build-enforcer.sh`。该脚本：

1. 使用与 AgentSight Cargo workspace 声明一致的 ActPlane revision；
2. 支持通过 `ACTPLANE_SOURCE_DIR` 指定经过认可的镜像或预拉取 checkout；
3. 否则在 Cargo target 目录中执行浅 fetch；
4. 校验 checkout revision，并且只应用一次兼容补丁；
5. 校验补丁后 loader 和官方预编译 BPF object 的 blob，拒绝 tracked、untracked、
   ignored 或 dirty-submodule 输入，并禁止 `ACTPLANE_REBUILD_BPF`；
6. 仅构建启用真实 ActPlane backend 的 `agentsight-enforcer`。

源码目录会被缓存以支持可重复构建，并通过构建锁避免并发修改。如果缓存不完整、
revision 不匹配、源码校验失败或补丁不匹配，脚本会给出可操作错误并停止，不会静默
回退到 mock backend。

## 已验证闭环

### Pinned runtime 重启边界

AgentSight 会复用 `/sys/fs/bpf/actplane/v1` 下 pinned 的 ActPlane map 和
link。仅清理策略状态并不会消费已经写入 pinned ring buffer 的记录；旧
domain 事件可能耗尽新 enforcer 的轮询预算，延迟当前违规事件的交付。

因此，enforcer 按以下顺序准备由其独占的 singleton runtime：

1. 获取 ActPlane runtime lock，并保护 enforcer 进程；
2. 清理旧策略和 capability 状态；
3. 在创建实时 binding registry 前排空有限的 pinned event queue；
4. 启动实时 poller，然后才报告 backend ready。

先清理 capability 状态可以避免旧 binding 在 drain 期间持续产生事件。
无法打开或排空 ring buffer 时，backend 初始化必须失败；如果不能证明事件流
从干净的 ownership boundary 开始，服务就不能接受策略请求。每次重装 pin
tree 会破坏 singleton 生命周期，而只忽略未知 domain ID 仍会让旧记录阻塞在
新事件之前，因此这两种方案都不采用。

隔离的端到端验证使用 `127.0.0.1:17400` 上的 AgentSight、独立 UDS 和独立
bpffs root，未改动 7396 端口上的现有服务。验证覆盖以下顺序：

1. 使用存活 Python 进程及其 `/proc` start time 应用策略 binding；
2. 收到 ActPlane 返回的 `enforced` 确认；
3. 尝试读取受保护文件并收到 `EPERM`；
4. 查询到规范化 violation，其中包含 binding、session、rule、target、拦截结果和
   ActPlane revision；
5. detach binding 并收到 HTTP 204；
6. 对无效策略 DSL 和过期进程身份返回可由客户端处理的 HTTP 错误。

## 上游退出条件

将兼容行为及其回归测试提交到 ActPlane。上游 release 提供可选择的最小 hook
profile 和幂等的缺失 map 删除后，更新固定 revision，执行完整升级测试矩阵，并删除
本地补丁和 Cargo source override。
