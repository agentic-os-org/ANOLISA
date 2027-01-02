# AgentSec daemon 进程与部署契约

> PII 第一阶段 V2 已实现扩展见本文末尾专节；其版本化差异不修改 V1 oracle 基线。

| 属性 | 值 |
| --- | --- |
| 状态 | V1 Python 交付基线、兼容语料及仓库内 V2 部署目标 |
| 实现核对日期 | 2026-09-04 |
| 当前行为基线 | fe58ed4b23b8；与 main 中已有 systemd/RPM 行为交叉核对 |
| 适用实现 | V1 Python daemon oracle；V2 Rust asc-daemon；安装器、migrator 和进程管理器 |

## 1. 文档地位与范围

本文冻结 V1 agent-sec-daemon 的进程入口、安装布局、systemd user service、启动/停止、
重启、runtime/data path 和诊断日志事实，并定义这些事实如何进入 V2 compatibility 和迁移
验收。V2 产品形态以仓库内
[`AGENT_SEC_RUST_MIGRATION_zh.md`](AGENT_SEC_RUST_MIGRATION_zh.md#1-文档状态与仓库内权威关系)
为准：

- one daemon per host；
- Linux system-scope systemd；
- Kubernetes 每 Node 一个 DaemonSet；
- system-owned runtime/state；
- Rust agent-sec-cli 仅作为 daemon client；
- 不保留 Python CLI、PyO3 local fallback 或 per-user daemon。

socket 生命周期见
[DAEMON_CURRENT_BEHAVIOR_zh.md](DAEMON_CURRENT_BEHAVIOR_zh.md)，wire protocol 见
[DAEMON_PROTOCOL_V1_zh.md](DAEMON_PROTOCOL_V1_zh.md)，后台任务见
[DAEMON_JOB_CONTRACT_zh.md](DAEMON_JOB_CONTRACT_zh.md)。

标签含义：

- **[CURRENT]**：V1 当前事实；
- **[PRESERVE V1]**：supported V1 接口在兼容期保持的语义；
- **[TARGET V2]**：与仓库内迁移总计划一致的 V2 目标；
- **[SUPERSEDED]**：已被当前仓库 V2 架构取代的旧目标。

未标记行为只属于 **[CURRENT]**，不能自动升级为 V2 要求。外部兼容可以由 Rust binary、
命令 alias、protocol adapter 或 state migrator 提供，不要求保留 Python runtime。

deploy/sidecar/healthcheck.py 不在 main 的受支持交付基线中，不得作为 CURRENT/PRESERVE V1
证据。sidecar、本地 probe 或实验 chart 不能反向定义 readiness。

## 2. **[CURRENT]** V1 进程入口与信号

受支持 V1 安装当前提供 agent-sec-daemon：

- agent-sec-daemon serve 启动前台 daemon；
- 无子命令当前等价于 serve；
- --help 成功并输出 usage/help；
- daemon 不 fork、double-fork、写 pidfile 或自行转入后台；
- SIGTERM、SIGINT 进入 drain/cleanup；
- SIGHUP 记录 no-op；
- 启动配置、runtime path、lock、Job start 或 bind 失败非零退出；
- SIGKILL 和不可恢复 crash 由进程管理器与下次启动恢复；
- Python traceback 文本不是稳定接口，稳定面是 exit status、结构化日志和 health RPC。

当前 wheel 使用 Python console script；RPM/raw wrapper 启动私有 Python runtime。这些是
V1 packaging 事实，不是 V2 实现约束。

agent-sec-daemon 命令名、serve、参数、默认值和退出语义必须进入 compatibility inventory。
如果继续标记为 supported，V2 应由 Rust asc-daemon binary、Rust 命令 alias 或明确版本化
入口承接；不能静默删除，也不要求保留 Python wrapper。

## 3. **[CURRENT]** V1 per-user 部署

### 3.1 安装产物

V1 RPM 当前提供：

- /usr/bin/agent-sec-daemon，mode 0755；
- /usr/lib/systemd/user/agent-sec-core.service，mode 0644；
- ExecStart 指向 agent-sec-daemon serve。

raw package 保存可重定位 wrapper 和带 bindir/datadir 占位符的 user unit template；
source/venv 使用 console-script symlink。安装器渲染后不得残留占位符。

### 3.2 systemd user unit

V1 agent-sec-core.service 当前是 per-user service：

| 项目 | 当前值/语义 |
| --- | --- |
| service type | Type=simple；被 exec 的 daemon 是主进程 |
| runtime env | XDG_RUNTIME_DIR=/run/user/%U |
| runtime directory | RuntimeDirectory=agent-sec-core、mode 0700 |
| restart | Restart=on-failure、RestartSec=2 |
| crash-loop gate | 300 秒内最多 5 次启动失败 |
| install target | default.target |
| privilege | 不要求 root，不允许 privilege uplift |

当前 hardening 包括 NoNewPrivileges、PrivateTmp、ProtectSystem、受控 ReadWritePaths、
kernel/control-group protection、RestrictSUIDSGID 和 LockPersonality。V2 应保留等价或更强
hardening；需要放宽时提供 syscall/filesystem 证据、最小例外和测试。

上述 user unit、XDG path 和用户级 singleton 只属于 V1。V2 交付物不得继续安装 user-scope
unit，也不得让 agent-sec-cli 自动创建用户 daemon。

### 3.3 active 不等于 ready

V1 Type=simple 的 active 不证明 socket 已 bind、Job 已启动或 daemon.health 可返回。此
可观察区别必须保留到 V2 readiness 设计：

- process active 与 application READY 分开；
- 将来交付 readiness 时，必须通过受支持 health RPC/probe 验证；本阶段不交付该接口；
- prompt compatibility stub 不代表 capability readiness；
- 单个 Job error 不自动等于顶层 daemon 不可用；
- 引入 sd_notify、socket activation 或 container probe 时必须冻结 timeout、failure 和
  restart 语义。

## 4. **[TARGET V2]** system-level 部署

### 4.1 Host

- 安装 system-scope systemd unit，不安装或启用 user-scope unit；
- 默认一个 Host 一个 asc-daemon；第二实例必须因 Host 级 singleton 失败；
- 当前 Linux unit 使用 root:root，不创建专用账户；保留现有 capability 和沙箱限制，
  root 身份不等于开放全部特权；
- systemd 负责 start/stop/restart、资源限制、目录准备和故障拉起；
- V2 RPM 首次安装或检测到尚未卸载的 V1 user unit 时，在运行中的 system manager 上执行 `systemctl enable --now agent-sec-core.service`；这使 V1 升级切换到 system service，同时纯 V2 重装保留管理员已有的服务状态。启动失败不使 RPM 事务失败，部署者应查询 service 状态和 journal。没有 system manager 的镜像构建或容器安装只完成文件安装，不尝试启动 daemon；
- daemon 不自行 daemonize；安装、跨目录数据导入与 owner mapping 应由显式迁移入口负责；
  当前 obs 启动期 schema 收敛见本文 DPROC-QRY-001；
- runtime 目录由 systemd RuntimeDirectory 创建；state/log 路径按各自存储契约管理；
- 两个不同 UID/Agent 通过同一 system socket 访问并保持 owner-scope 隔离。

### 4.2 Kubernetes

- 默认 DaemonSet，每个目标 Node 恰有一个 Ready 实例；
- Helm/manifest 明确 service account、security context、volume、resource 和 probe；
- 跨目录数据导入与 owner mapping 应由 init job 或安装流程显式调用 asc-state-migrator；
  当前 obs 启动期 schema 1 → 2 收敛见本文 DPROC-QRY-001，不执行上述导入；
- rollout、rollback、drain 和 Node replacement 分别留存证据。

### 4.3 CLI 与进程所有权

agent-sec-cli 是 Rust daemon client：

- 不执行 systemctl start；
- 不创建用户 socket、lock 或 daemon；
- daemon unavailable 时返回稳定错误；
- 不使用 PyO3、Python backend 或通用 local fallback；
- 少数纯函数的 Rust local mode 必须有独立批准合同，不能继承旧 fallback 语义。

## 5. Runtime、singleton 和 lock

### 5.1 **[CURRENT]** V1 lock

V1 daemon.lock 正常 stop 后保留。下次启动当前会：

1. read/write 打开或创建；
2. 尝试 non-blocking exclusive flock；
3. 持锁时报告 already running；
4. 无持锁者时复用 inode、truncate、写 PID；
5. 继续 stale-socket probe。

V1 未对已有 lock path 完整执行 no-follow、regular-file、owner 和 mode 验证。这是安全缺口，
不是 PRESERVE V1 行为。

### 5.2 **[TARGET V2]** Host 级 singleton hardening

- lock、socket、runtime 和 state 是 Host 级 system-owned 资源；
- 最终 path component 不跟随 symlink；
- 在同一已打开 fd 上验证 regular file、owner、mode 并获取 flock，避免 reopen
  TOCTOU；V2 不要求锁文件保存 PID；
- 无持锁者时可复用安全遗留 lock；持锁实例阻止第二实例；
- cleanup 只删除本实例绑定的同一 socket inode；
- held lock、unsafe path、permission 和普通 I/O failure 使用稳定分类；
- 多 UID client 不能通过替换 runtime path 或客户端自报身份影响 singleton。

## 6. 数据目录与状态迁移

### 6.1 **[CURRENT]** AGENT_SEC_DATA_DIR

V1 AGENT_SEC_DATA_DIR 是 Python CLI writer 与 daemon query/log 共用的数据根，不只是日志
目录。设置后承载：

- security-events.db/jsonl；
- observability.db/jsonl；
- daemon.jsonl；
- 其它复用 security-event path resolver 的本地流。

未设置时，V1 resolver 依次尝试 /var/log/agent-sec、~/.agent-sec-core 和 per-user 临时目录，
并创建 mode 0700 目录。这些 fallback 是 V1 discovery 输入，不是 V2 默认布局。

### 6.2 **[TARGET V2]** system-owned persistence

- asc-daemon composition root 装配 persistence adapter；
- CLI/TUI 不直读 SQLite，所有查询经过 daemon-core authorization 和 server QueryScope；
- state 以 owner principal 隔离，不以客户端传入 UID/role/scope 决定访问；
- AGENT_SEC_DATA_DIR 是否继续作为 operator override 必须在 config contract 中版本化定义；
- V2 不让每个用户和 daemon 各自推导不同数据库路径。

asc-state-migrator 必须验证 V1 path discovery、显式 source、owner mapping、schema migration、
重复运行、事务、失败恢复、回滚、mixed-read、权限、symlink/hardlink 和多用户数据冲突。
Credential、token、passphrase 和 key material 不进入通用 persistence。

## 7. 诊断日志

V1 当前 daemon 日志语义进入兼容语料：

- 主流为 data-dir/daemon.jsonl；
- 默认 INFO，AGENT_SEC_DAEMON_LOG_LEVEL=off 禁用；
- debug/info/warning/error/critical 大小写和空白不敏感；
- 单文件 10 MiB，保留 5 个备份；
- 写入失败 best-effort，不改变业务 response。

V2 logging/OTel 可以更换 sink 和 delivery，但结构化字段、脱敏、failure isolation 和
operator-visible semantics 必须进入 compatibility/change record。journald 文本不能替代稳定
机器可读日志或 SecurityEvent。

## 8. **[TARGET V2]** Rust 交付要求

1. asc-daemon、agent-sec-cli 和 asc-state-migrator 都是 Rust binary；
2. V2 runtime 不依赖 Python interpreter、site-packages、PyO3 extension 或 wheel；
3. raw/RPM/container/systemd/Helm 安装相互一致；
4. Linux 只交付 system-scope unit；Kubernetes 交付每 Node 一个 DaemonSet；
5. supported V1 命令/RPC/config/state 由兼容 adapter 或版本化迁移承接；
6. restart、signal、readiness、runtime/state path、权限、日志和 exit semantics 使用黑盒
   fixture；
7. 安装、升级和不可逆 migration 由 packaging/deploy/state-migrator 所有；
8. 不把未进入 main 的 helper、probe 或本地 chart 当作 V1 事实。

### 8.1 **[TARGET V2][PARTIAL]** 当前 Rust transport bring-up

`v2/apps/asc-daemon` 当前提供对外名为 `agent-sec-daemon` 的前台 Rust binary 和
composition bootstrap。它接受无子命令或显式 `serve` 两种形式；`--socket` 可提供显式绝对
路径，省略时读取非空 `AGENT_SEC_DAEMON_SOCKET`，再回退到 `/run/agent-sec-core/daemon.sock`；不读取 HOME 或 XDG_RUNTIME_DIR。进程安装 SIGTERM/SIGINT cooperative shutdown，并消费 SIGHUP 而不 reload。
bootstrap 使用 `asc-daemon-service` 完成真实 UDS bind、bounded admission、单请求 frame
读取、drain 和同 inode socket cleanup。

transport 对 frame read、application dispatch、transport rejection encode、response
write 和 drain 分别设置显式 deadline。dispatch deadline 到期会释放 connection admission
并向 handler 发出 cooperative cancellation，但 Rust 不能强制终止已经运行且忽略取消信号的
blocking call。`asc-daemon` 因此显式拥有 Tokio runtime，并在 service drain 后使用额外的
runtime shutdown timeout，避免残留 `spawn_blocking` 让前台进程永久不能退出。该 bounded drain
保持 V1 语义：deadline 后仍未完成的 admitted task 可以被 abort，终态 audit 在该进程退出边界
是 best-effort，不构成持久化交付保证；这不改变 daemon 正常运行时 caller timeout 不使 work
无主的规则。

security-event 存储使用 system-owned 目录：daemon 只接受 systemd/DaemonSet 显式设置的
`AGENT_SEC_DATA_DIR`，未设置时固定为 `/var/log/agent-sec`，不回退到 `HOME` 或 `/tmp`。
目录必须由 daemon 有效用户拥有且为 `0700`，主 JSONL/SQLite 文件为 `0600`；SQLite
WAL/SHM sidecar 受私有目录保护。绑定 UDS 前必须实际打开 JSONL、打开并初始化 SQLite：SQLite
失败即非零退出；JSONL 失败只输出告警，daemon 仍启动并对该副本保持 best-effort 写入。成功
启动后单侧瞬时写失败仍保持独立 fail-open，不改变 capability 的业务结果。JSONL 追加按
`O_NOFOLLOW | O_NONBLOCK` 打开，并从根目录用目录描述符逐段校验父路径：首次解析时最终
组件或任一祖先为符号链接即拒绝，无读端 FIFO 在 open 阶段快速失败；解析只要求中间目录
可搜索（Linux 用 `O_PATH` 描述符），不要求可读。解析成功后缓存已验证目录，之后路径被
替换不会把追加引向别处；备份枚举在目录不可读时只影响 best-effort 的保留与权限收紧。

**[TARGET V2] DPROC-025 审计写连接页缓存。** daemon 启动时读取
`AGENT_SEC_AUDIT_CACHE_KIB`，接受 1 到 65535 的整数，单位 KiB。未设置时沿用 SQLite
默认值，非法值额外产生诊断。配置有效时，每次打开安全事件写连接均按负 KiB 设置
`cache_size`，包括关闭后重连与损坏恢复。只读连接、策略库、可观测库及双写约定保持不变。
验证见 `asc-daemon` 的 `audit_cache_accepts_only_positive_bounded_kib`、
`asc-sqlite-kernel` 的 `a_corrupt_database_is_rebuilt_on_open` 和
`asc-event-sink` 的 `cache_budget_follows_the_writer_across_reopens_and_leaves_other_connections_alone`。

DPROC-023 将新 Policy 库放在 `/var/lib/agent-sec/policy/policy-state.db`。
systemd 通过 `StateDirectory=agent-sec/skillsec agent-sec/policy` 创建两个 `0700` 目录。
显式非空 `AGENT_SEC_DATA_DIR` 只选用该目录下的 `policy-state.db`。
使用默认配置时，daemon 先检查新路径与旧路径 `/var/log/agent-sec/policy-state.db`。
只有旧库时继续使用旧库。旧库路径不安全时拒绝启动，诊断给出停机迁移步骤。
两处都有库时拒绝启动，要求管理员确认权威副本。只有新库或两处都没有库时选用新路径。
对选定路径逐级验证祖先后，将 daemon 自有的叶目录修复为 `0700`。属主错误或修复失败直接报错。
默认候选与显式路径都在创建主库前检查孤儿 sidecar（`-wal`、`-shm`、`-journal`）：主库不存在而
对应 sidecar 存在时，在修复叶目录权限、取得 Policy 锁和初始化数据库之前拒绝启动并保留 sidecar；
主库存在时的 `-journal` 由 SQLite 回滚恢复处理。显式路径没有第二候选，但同样适用。不能把读取
错误视为不存在，也不因数据库损坏、schema、锁或 I/O 错误换库。
预检查不创建文件、不改变祖先权限、不迁移数据；无冲突时才打开或初始化所选库，最终打开再次验证目录。
`0700` 私有目录及 `0600` 文件要求保持不变，安全事件和可观测路径不随 Policy 默认路径改变。

scan composition root 还注入共享 telemetry sink。`AGENT_SEC_TELEMETRY_LOG_PATH` 沿用 V1，
默认 uploader-owned JSONL。路径中的 `~` 优先使用 `HOME`，未设置时查询当前 UID 的系统
用户数据库；`~user` 查询指定用户的 home，保持 V1 `Path.expanduser()` 对已有用户的展开行为。
缺失/禁用 telemetry 不影响 daemon 启动或 audit。telemetry writer
不创建目标/目录，不改变现有 system-owned audit 路径。handler 接收 Action application，
不持有 Finalizer；生产 startup 显式注入 outputs。DPROC-SCAN-001–004 的真实进程、restart、
独立 sink fault 和 UDS lifetime fixtures 见 [共享 scan lifecycle](RUST_SECURITY_CORE_EXECUTION_ARCHITECTURE_zh.md#54-已实现的共享生命周期)。
这些 fixtures 不替代 RPM/systemd 或完整 DPROC 验收。

Telemetry 目标必须是已有 regular file；V2 的版本化加固例外是拒绝最终路径分量为
symlink，替代 V1 跟随目标 symlink 的行为。预检查使用 `symlink_metadata`，实际 open
使用 `O_NOFOLLOW` 防止检查后被替换为 symlink；不新增祖先目录校验或文件管理职责。
`asc-event-sink/tests/telemetry.rs` 覆盖目标 symlink、dangling symlink、检查后替换及恢复写入。

OTel 初始化前的进程 panic hook 向 stderr/journald 输出 `agent-sec-daemon: internal panic`，并在 location
可用时追加 ` at <file>:<line>:<column>`，通过临时有界 writer 最多等待 50 ms，
不输出 panic payload。源码位置用于诊断，不进入
RPC error、SecurityEvent 或 telemetry。`agent-sec-daemon` binary 单元测试
`panic_hook_reports_location_without_payload` 通过独立子进程验证位置输出与 payload 脱敏。
OTel 初始化后由 §11 的有界 hook 接管，仅输出固定诊断且不等待 stderr。

该 slice 已由唯一的 concrete `DaemonDispatcher` 注册 first-version PAP daemon protocol，
并注册 `daemon.health`，供任意经过内核认证的本地调用方检查进程响应。
返回 `status: "ok"`、`pid` 和从 dispatcher 初始化起计的 `uptime_seconds`；
该快照不代表扫描模型、后台任务或存储的健康状态，也不包含 V1 的完整 jobs/queues 快照。
`caller: "agentsight"` 沿用 V1 响应外壳，其余请求使用 V2 外壳。
dispatcher 完成 envelope decode、request ID、kernel peer
credentials 到 trusted Principal 的绑定、method allowlist、authorization 和 response
encode；PAP 是其中一组显式注册的方法，不增加第二个 service dispatch 层。当前 composition
root 使用 `RootManagedPrincipalPolicy`：UID 0 始终具有 PAP 管理权限。部署者可用
可重复的 `--policy-admin-uid <UID>` 在启动时配置额外管理员；省略时其它 UID 调用 PAP 方法返回
`permission_denied`。值为十进制 u32，非法值启动失败；重复 UID 去重。启动配置由服务端
部署者控制，匹配的是内核 peer UID，caller-supplied identity 不能覆盖该判断。名单每次
启动重新构造，不带参数重启恢复 root-only。被配置的管理员没有继续委派权限；运行中的
`allow_uid` API 仍要求 root。该选项不改变 OS 权限、socket mode 或 system-level 部署形态。

**[TARGET V2][IMPLEMENTED] DPROC-UDS-001**：复用已合入的 system-service 接入权限：
CLI 装配选择 `0666`，可复用 bootstrap 保持私有 `0600` 默认值。任何能连接 UDS 的调用方
均可调用 code scan；其 `LocalUser` policy 不增加管理员或 UID allowlist 检查，peer credentials
用于生成审计归属。PAP 仍由内核 peer credentials 和管理员名单授权。
此 lifecycle 工作包不再修改 socket mode。
`asc-daemon/tests/bootstrap.rs` 验证真实进程 scan 成功及 PAP 授权；系统运行目录、默认
socket 权限和跨 UID 接入的部署测试沿用 `tests/v2/e2e/test_daemon_process_e2e.py`。

当前 PAP 校验 PolicyTemplate 并将 Policy、Scope 和 Binding 保存到 SQLite Repository。
启动恢复 discovery 和 reconcile，持久化与恢复验收见
[Policy SQLite 持久化设计](POLICY_SQLITE_PERSISTENCE_DESIGN_zh.md)。
真实 UDS 测试验证 protocol、identity、authorization 和应用装配，不代表真实 target enforcement。
Busy、timeout、shutdown 等 transport failure 由独立且有短 deadline 的
`RejectionEncoder` 投影，正常依赖图不包含 PAP 或 Repository。
framework 不能证明具体 PAP/Repository 内部没有全局 mutex、长 transaction 或其它共享阻塞
点；该项必须由 PAP direct-consumer concurrency fixture 在集成时验收。

本阶段交付 V2 RPM 的 system-scope unit（`packaging/systemd/agent-sec-core-v2.service.in`）。
它以 `root:root` 运行，不创建专用 UID，systemd 创建 `/run/agent-sec-core`（0755），socket
为 0666。普通用户无需加入服务组即可连接；PAP 方法授权仍检查内核 peer UID，
连接权限不授予 PAP 管理权限。
**[TARGET V2][IMPLEMENTED] DPROC-UDS-002**：连接准入在读取请求前使用内核 peer UID，
通过 `PrincipalPolicy` 的专用接入查询判断 root 和配置的 Policy 管理员。该查询只使用
内存中的管理员名单，不调用可能阻塞的业务授权；没有实现接入分类的替代 policy 默认
使用普通连接额度。公共容量为 64，另加 16 个管理员保留名额，总容量为 80。
保留容量由 root 和配置的 Policy 管理员共享；管理员先用公共容量，公共容量耗尽后才使用保留容量。
单个普通 UID 的所有进程合计最多占用 16 个连接，不能占用管理员保留容量。
16 是单 UID 上限，并非固定分配；不设置独立的 UID 数量上限，所有 UID 按实际连接占用共享公共容量。
超出单 UID、公共或总容量时沿用 `Busy` transport rejection，wire error 为
`resource_exhausted`，不排队；rejection 的独立
8 个名额和编码 deadline 保持不变。额度覆盖 frame read、dispatch、response write，
超时、断开、取消和 shutdown 释放额度；无活动连接的 UID 计数随之删除。
请求 JSON 的 UID/role 不能影响接入分类，连接分类不替代方法授权。
可执行 fixture 为 `tests/v2/e2e/test_daemon_ingress_e2e.py`：单 UID 饱和不阻塞另一个
普通 UID；多个普通 UID 占满公共容量时 root 和配置管理员仍可请求；总容量占满时
root 也返回容量耗尽错误，连接完成后恢复容量。该 fixture 需要隔离的 root 环境。
`BootstrapConfig::new()` 保持私有 socket 默认值 0600，daemon CLI 装配显式改为 0666；
使用固定授权策略的库测试将运行目录限制为 0700。
目录不可由 group/other 写入，锁保持 0600。
`BoundUnixSocket` 允许 other 读写位，继续拒绝执行位、特殊位和缺少 owner 读写的 mode。
跨 UID fixture 检查普通 UID 可连接且 PAP 管理仍被拒绝；该 fixture 需要 root，
缺少权限时跳过，不计为验收通过。SkillSec 扫描与业务接口见第 11 节。
进程设置 umask 0077，最终 socket mode 显式设置为 0666。unit 启用 NoNewPrivileges，
stdout/stderr 进入 journal；SkillSec 目录访问与最小 capabilities 见第 11 节。
**DPROC-V2-HARDENING-1（2026-09-10，获准实施，跟踪 issue #2861）**：V2 默认启用
`SystemCallFilter=@system-service`、`SystemCallArchitectures=native` 和
`MemoryDenyWriteExecute=true`；CapabilityBoundingSet 限定为
`CAP_DAC_OVERRIDE CAP_CHOWN CAP_FOWNER CAP_SYS_PTRACE`，AmbientCapabilities 仍为空。
前三项用于 SkillSec 目录访问与恢复；`CAP_SYS_PTRACE` 用于 scope discovery 读取跨 UID、
不可 dump 或权限较高进程的 `/proc/<pid>/exe` 和 `ns/pid`，通过 `PTRACE_MODE_READ_FSCREDS` 检查。
打包 fixture 锁定这些生效指令；实际 syscall/W^X 兼容性需在目标发行版的 systemd
服务下验收当前业务路径，不能用 unit 语法检查或普通进程测试替代。
SkillSec 核心 CLI 子包不再依赖 Python、GPG/PGPy 或 loongshield；未迁移 Hook
子包仍保留自身依赖。自动依赖排除设置保持不变。
不再打包 sysusers 文件或执行账户创建脚本。V1/V2 源包分别收录各自的 unit
模板；构建和安装继续复制共享的 `.anolisa/component.toml`。该 manifest 仍声明
V1 user scope，尚未适配 V2 的 system-service 编排，不能作为 V2 服务管理的验收证据。
V2 安装态 CI 检查 system unit 的 root 身份配置，并拒绝遗留 user unit。

启动先逐级以 nofollow 打开并验证 runtime 目录：祖先属于 root 或服务 UID，不允许
非 sticky 的 group/world 可写祖先；最终目录必须服务 UID 所有，普通权限位
（`mode & 0777`）为 0700/0750/0755。目录特殊位不单独构成拒绝条件；锁文件和
socket 的完整模式检查不变。CI 私有实例在 `/tmp` 下创建独立 0700 目录，避免依赖
runner 工作目录的 owner、权限和 umask。
同一目录的 `daemon.lock` 以 nofollow 打开，在同一 fd 上验证 regular/owner/0600/nlink=1、
获取非阻塞 flock；V2 不读写 PID 文件内容，持锁状态是单实例判定依据。
锁贯穿 Tokio shutdown，不 unlink；
`RuntimeDirectoryPreserve=yes` 保留同一锁 inode，/run 在主机重启后仍为临时存储。
已有 socket 只有 owner/mode/link 合法且 connect 明确返回 ECONNREFUSED 时才按 inode
复核并删除；live listener、符号链接、普通文件和模糊错误均拒绝启动。
服务 UID 与 root 是可信边界；客户端不得拥有目录写权限。显式 `--socket` 允许在另一
安全目录建立隔离开发实例，不代表防止特权操作者故意创建第二个 namespace。

**[TARGET V2][IMPLEMENTED] DPROC-UDS-002 服务端身份认证**：
`asc-daemon-client` 在 connect 成功后、首次 write 前，对同一连接 fd 读取 Linux
`SO_PEERCRED`，要求服务端 UID 为 0。跨 PID namespace 时内核可返回 PID=0，
凭据读取必须允许该值，认证仅判断 UID，不要求共享 PID namespace。
凭据读取失败或 UID 不符返回独立的
`ServerIdentity` 错误，关闭连接，不发送请求、不重试、不回退本地实现；非 Linux
返回不支持认证的错误。期望 UID 不从 socket 文件属主、客户端 UID 或响应 JSON 推导。
服务 UID 是信任域；该检查不区分其它 root 进程，也不能保护同 UID 的不可信 Agent。

`agent-sec-daemon-health` 是独立 Rust probe，直接复用上述 client，不经过主 CLI 的
参数解析和 telemetry runtime 初始化。raw/RPM 安装同名二进制，容器探针直接执行它。
它使用 `AGENT_SEC_DAEMON_SOCKET` 或 `/run/agent-sec-core/daemon.sock`，
`AGENT_SEC_HEALTH_TIMEOUT_SECONDS` 默认 1 秒，覆盖 connect/write/read 的共同预算。
只有经过身份校验的 V2 response 中 `result.status == "ok"` 才静默退出 0；认证、传输、
协议或状态检查失败退出 1。该 probe 检查进程响应，不证明模型、Job 或 enforcement 就绪。

可执行 fixture：`tests/v2/e2e/test_daemon_process_e2e.py::test_dproc_uds_002_rejects_fake_peer_even_with_root_owned_socket`
验证 socket 文件属主改为 root 的非 root 伪服务仍被真实 Rust CLI 和 native health probe 拒绝，
服务端不得收到请求字节；该用例需要 root 的跨 UID 进程环境，编译或单元测试不替代该验收。
同文件的 `test_dproc_uds_002_authenticates_uid_with_zero_peer_pid` 使用 user/PID namespace
确认内核实际返回 PID=0，并验证 CLI 和 health probe 接受 UID=0、拒绝非 root UID 且不发送请求。
普通 workspace CI 统一启用默认关闭的 `asc-daemon-client/testing` feature，并设置
`AGENT_SEC_TEST_SKIP_SERVER_UID_CHECK=1`，允许非 root 模拟服务执行协议和业务测试，
普通测试无需修改。身份认证回归单独使用默认配置执行；RPM 构建和 E2E 不启用该 feature
或配置，仍要求服务端 UID 为 0。该配置不影响服务端对客户端的身份识别和授权。
非 root 开发环境可运行 `asc-daemon-client/tests/transport.rs::untrusted_server_is_rejected_before_request_bytes_are_sent`，
验证本 UID 模拟服务被拒绝且未收到请求；该用例在 root 环境交由上述跨 UID E2E 覆盖。

当前正常退出的停机预算：UDS drain 2s，随后 retention terminal join（65s）与 SkillFS
worker join（65s）、reconciliation join（30s）并行等待、共享同一 65s stop deadline，再加
Tokio shutdown 1s 与 telemetry shutdown 2s，合计约 70s；unit 另设 `TimeoutStopSec=75`（为
security final pass 与观测余量保留），超时由 systemd 对 control group 发 SIGKILL。retention
join 超时跳过两库 final pass（daemon 以 FAILURE 退出码报告该降级；在途 pass 可能持有任一
store 的 mutex）；SkillFS worker drain 不受该超时影响，照常执行。

两库 final pass 自身有明确的剩余预算：drains 完成后，final pass（security 与
observability 的 gated maintenance）必须在 stop deadline + Tokio shutdown 1s + 5s
（`FINAL_PASS_BUDGET`）之内完成；剩余预算不足 2s（`FINAL_PASS_MIN_BUDGET`，见
`SqliteSink::close_with_deadline`）时直接跳过该 pass、只关闭连接，gate marker 不前进，
下次启动的 catch-up pass 补跑该 prune（与硬杀死同一恢复路径）。周期 pass 持续失败导致
marker 未推进、final pass 需要重跑完整 prune 的场景因此被预算闸门挡住；在窗口内启动但
超时的 pass 由 `TimeoutStopSec=75` 截断，同样落入硬杀死恢复路径。

SIGTERM/SIGINT 在启动 catch-up 期间到达时不再挂起等待：信号任务先于 catch-up 启动，
catch-up 与 shutdown 信号 `select!` 竞争；信号先到则放弃 admission（daemon 不进入
serve，直接进入停机流程，退出码 0），in-flight catch-up pass 由 retention 任务继续
持有直至终局 join，不会与 final pass 争抢 store mutex。
SIGTERM/SIGINT 正常退出为 0，启动运行错误为 1，参数错误为 2；SIGHUP 消费但不 reload。
`Restart=on-failure`、`RestartSec=2`、300s 内最多 5 次启动限制异常退出重启循环。
Type=simple 不要求 READY 通知或 watchdog；systemd active 不作为应用 readiness 证据。

版本化变更记录 **DPROC-V2-SYSTEM-1（2026-09-10）**：本次搭建独立 V2 system-service
基础，不执行 V1 到 V2 的迁移。V1 raw/RPM 保留 user unit 和原有测试入口；V2 RPM
使用 root 身份的 system unit 和独立安装检查。V2 不再沿用此前的 XDG socket 默认值。服务环境由 systemd 配置，终端变量不会自动
传给服务；自定义路径时，部署者须同时配置服务和客户端。
回退本次变更时停止测试用 V2 服务并恢复此前 V2 构建，不操作 V1 服务或迁移数据。
PAP 持久化、readiness/持续健康检查和 OTel 不在本次交付范围；
SkillSec 持久化与激活恢复见第 11 节。

**DPROC-V2-SANDBOX-TEMPLATE-1**：基于 ANOLISA
`8b1c1c0bd040711f22ca86fbe8673d2af77aa1a1` 的全 shell 授权改动，由核心包交付
`/etc/agent-sec/sandbox/permissions.json.template`（root:root 0644，目录 0755）。
源码安装遵循 `CONFIGDIR` 并同步渲染 Hook 读取路径；RPM 标记 `%config(noreplace)`，
源码重复安装保留管理员配置。raw 使用 `{etcdir}/sec-core/sandbox/permissions.json.template`
（默认 `/etc/anolisa/sec-core/sandbox/permissions.json.template`），遵循安装器既有路径所有权，
同步渲染独立的 `sandbox_paths.py`；不扩大 ANOLISA 可写目录范围。配置属于 CLI prepare 的权限来源，不成为 daemon 新参数、
RPC 或 PAP 发布入口。仅 `AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1/true` 选择默认模板；
删除旧权限文件环境覆盖，关闭模式继续原有路径。原始命令（含 sudo）交给 PDP，模板错误
或依赖失败阻断；finish 不依赖模板或开关状态且不重跑命令。配置修改影响后续 prepare，
不改变已接受的决定。模板和父目录的信任校验、实际安装及升级保留分别由
`asc-cli/src/sandbox/hook/template/tests.rs`、`tests/v2/packaging/test_delivery.py`、
`tests/packaging/test-skillsec-install.sh` 和 Linux Host 集成测试验证；构建通过不代表
真实 Cosh 验收通过。回退时恢复先前组件并关闭开关，保留管理员模板，不迁移 daemon 状态。

Hook prepare 对固定和按命令生成的权限统一读取同目录下可选的 `landlock.conf`。
文件缺失为 off，存在时采用与模板相同的所有者和权限要求。execute 只执行 daemon
交接中固定的模式，配置修改影响后续 prepare。用 `tests/e2e/linux-sandbox/landlock_cli.sh`
验证同一份 CLI 产物，第二个参数按内核环境选择 `enabled`（ABI 3 及以上）、
`disabled`（LSM 未启用，EOPNOTSUPP）或 `no-syscall`（系统调用缺失，ENOSYS）。

配套 Cosh NG 支持 Hook 元数据 `require_output_when_env`，将 sandbox-guard 的空输出
检查绑定全 shell 开关。开启或非法值时空输出进入现有失败阻断流程；关闭时及未声明该
字段的其他 extension 保持兼容。仅配置 `fail_open=false` 的旧 Cosh NG 仍将成功退出的
extension 空输出视为透传，不能作为本功能的宿主验收版本。

**DPROC-V2-SOURCE-BUILD-1（2026-09-29）**：仓库级
`./scripts/build-all.sh --component sec-core` 源码安装改为 V2 交付。它构建 Rust
`agent-sec-cli`、`agent-sec-daemon` 和 `linux-sandbox`，以 root 安装到
`/usr/local/bin`，并在 `/etc/systemd/system/agent-sec-core.service` 渲染 V2
host-level unit；不创建 wheel、venv、Python wrapper 或 user unit。默认模式仍将
现有 Agent integration assets 安装在调用用户路径，`--system` 则安装 system 路径。
安装器在 active systemd host 上必须 daemon-reload、enable 与 restart 服务；没有
active systemd 的构建环境只安装文件，并明确要求操作者在 systemd host 启用服务。

**DPROC-V2-SOURCE-BUILD-2（2026-10-20）**：source-build 的 V2 验收不再要求
Security Baseline 迁移。`harden`、`verify` 和 `log-sandbox` 按 `CHANGELOG.md` 1.0.0
记录的版本化退役契约不再由 V2 CLI 提供；依赖这些命令的脚本必须在切换安装器前
更新。`verify` 的发行资产校验由 Skill Ledger 的 Ed25519 签名承担。Prompt、PII、
Skill Ledger、Observability 和 Security Events 仍须具备对应的 Rust command/RPC、
兼容输出和端到端 fixture 后才能切换。RPM 和 raw 安装路径不由该变更修改。
回退本变更时恢复目标 revision 的安装器与文档，不恢复已退役命令。

RuntimeLease 是 binary 私有实现；目录 fd 仅用于验证/openat，锁 fd 保留至进程退出。
V2 不继承 V1 的 PID 文件内容契约，单实例判断依赖非阻塞 flock。

本阶段 fixture 和执行命令见 [V2 systemd 验收说明](../../tests/v2/systemd/README.md)。
V2 测试统一由 pytest 收集；system manager 环境不足时明确 skip，
专用主机通过 `--require-systemd` 禁止跳过。收集成功或 skip 不计为 DPROC-013 验收通过。
DPROC-012/014 由进程与 staging fixture 覆盖当前 namespace 边界；DPROC-013 的
system-manager 生命周期 pytest 必须在具有 root 权限的 systemd 主机上运行。
只有完成真实 system-manager gate 才能验收该部署生命周期；普通进程测试与 unit
语法验证不能替代它。完整 DPROC-013（含 readiness）和整个 production gate 仍为 PARTIAL。

OTel 初始化、诊断与关闭已接入，见 §11。

### 8.2 **[TARGET V2][PARTIAL]** Rust Policy CLI

`v2/apps/asc-cli` 构建产物为 `agent-sec-cli`（crate 名仍为 `asc-cli`），提供 `policy`、`scope`、`binding` 三组各五条 CRUD 命令，通过
`asc-daemon-client` 调用现有 15 个 PAP method。**DPROC-V2-CLIENT-ENDPOINT-1（2026-09-10）**：CLI 省略 `--socket` 时读取非空 `AGENT_SEC_DAEMON_SOCKET`，再回退到
`/run/agent-sec-core/daemon.sock`；两端均要求解析后的路径为绝对路径。
显式参数优先于环境变量，空环境变量忽略，与 V1 的覆盖顺序一致；不再将缺少该参数视为用法错误。
`asc-daemon-client` 库继续接收调用方传入的路径，不自行解析部署环境。CLI 不启动或
重启 daemon，不解析 HOME socket，不读取 Repository，也不执行本地业务 fallback。
`--help` 和 `--version` 不连接 daemon。

`--timeout-ms` 为正 u32，默认 5000；一次客户端 deadline 覆盖 connect/write/read，
不向现有 wire envelope 添加 timeout 字段。请求业务预算为 4,194,304 字节，传播成员
另有 32,768 字节，总上限 4,227,072 字节；响应仍为 4,194,304 字节，均包含 LF。
分项超限为 `invalid_request`，transport 总上限超限为 `resource_exhausted`；详见协议 §13。
完整 LF response 立即完成读取，也接受非空 EOF frame。客户端保留完整
`DaemonResponse`；Policy 输出层将 success 的领域 result 输出到 stdout、退出 0，
daemon error 的 `{requestId,error}` 输出到 stderr、退出 1。本地文件、transport、
response 和 output failure 退出 1，参数用法错误退出 2。OTel subscriber 初始化冲突或
无效 SDK 身份同样在发送请求前退出 1，stderr 的 `otel: subscriber_conflict` 或
`otel: invalid_sdk_identity` 区分启动观测失败；daemon 也在接受请求前按此规则失败。

请求发送后的超时或协议失败不证明业务未执行；CLI 不自动重试，也不把 Binding
`PENDING_APPLY`/`PENDING_DELETE` 表述为目标生效或删除完成。CREATE identity、current
revision、授权和领域语义继续由 daemon/PAP 所有。该 Rust binary 与 V1 Python CLI 同名；
本节仅冻结 PAP 子集。现有 Code Scan 和新增 SkillSec 命令分别依照各自合同，不表示
Rust binary 已替代 V1 全量能力或提供通用 V1 wire adapter。

DPROC-011 和 DPROC-018 的 focused evidence 为 `asc-cli/tests/commands.rs` 的 binary
失败测试、`asc-cli/tests/pap_process.rs` 的真实 CLI 进程和 UDS 授权测试，以及客户端
依赖图。CLI 进程测试使用测试进程内的 daemon service；真实 CLI 与 daemon binary
共同运行的双进程 E2E 位于 `tests/v2/e2e/`。
`asc-daemon/tests/bootstrap.rs::dproc_configured_administrator_can_query_without_root`
在 root 环境验证真实 daemon binary 的管理员配置与信号退出，在非 root 环境验证系统 daemon
明确拒绝启动。普通用户 CLI 调用 root daemon 的证据见 DPROC-SG-001。
测试注入独立配置、状态及审计目录，不创建或覆盖宿主凭据，不向宿主 AgentSight 下发策略。
完整 PAP CRUD 保留在 `asc-daemon/tests/pap_protocol.rs` 的进程内 UDS fixture 中；后台下发
装配由 DPROC-021 验证，CLI/daemon 进程链路由上述 pytest E2E 验证。完整范围与命令见
[生命周期契约的可执行验收](POLICY_SCOPE_BINDING_CONTRACT_zh.md#6-可执行验收)，不扩大其它 DPROC gate。

### Lua-LSM 文件后端接线（DPROC-LUA-LSM-001）

daemon 分别装配 `asc-policy-translator-lua-lsm`、`asc-lua-lsm-client`，通过
`asc-lua-lsm-protocol` 共享内部产物和标准模板编码。Client 保留源码一致性校验，
不依赖 Translator 或 Cedar；`asc-file-policy` 只包含共享数据类型，Cedar 文件
策略翻译统一位于 `asc-policy-cedar::file_protection`。`asc-lua-lsm` 保留兼容
导出及集成测试入口。

`AGENT_SEC_FILE_BACKEND` 未设置或为 `agentsight` 时使用 AgentSight。
只有启用了 `lua-lsm-testing` feature 的 Linux 测试构建接受 `lua-lsm`，为新文件 Binding
使用直接访问 securityfs 的 Client。正式构建遇到此设置会拒绝启动。空值、大小写变体及未知值
使启动失败。已有 TargetRef 的 route 保留，Gateway 路由不变，不自动迁移部署。
选择 fixture 为 `v2/apps/asc-daemon/tests/fixtures/file-backends.json`，由 daemon 的
`file_backend_selection_matches_the_deployment_contract_fixture` 执行。

正式 daemon 不编入或注册原生 Client。已有 Lua-LSM 部署需要更新或撤回时，
对应路由返回 `RECONCILE_TARGET_UNAVAILABLE` 并保留清理记录。macOS CI 用 `--exclude asc-lua-lsm-client`
和 `--exclude asc-lua-lsm` 跳过原生 Client 及其集成测试包，继续检查 daemon、
Translator 和协议。非 Linux 构建显式选择 `lua-lsm` 时，daemon 拒绝启动。

默认 system unit 不增加权限。Lua-LSM 部署额外需要初始 user namespace 中的
`CAP_MAC_ADMIN`、可写的 `/sys/kernel/security/lua` 和私有
`/var/lib/agent-sec/lua-lsm` 状态目录。隔离测试构建使用的 drop-in 见
[后端说明](../../v2/crates/asc-lua-lsm/README_zh.md)。目标 systemd 环境仍需实测。

停止 daemon 时 Lua 模块继续运行。发现根进程退出或管理员删除 Scope 时，daemon 会调度
Binding 清理。模块卸载后，仍存活的后代失去该 Binding 的保护。Policy Template 删除仍
保留已有 Scope 快照。以上为 `[CURRENT]` 行为。`[TARGET]`：自动发现路径在根进程退出后，
按既有 Binding 分别等待后端在同一实例上给出原子排空证明；成员仍在时保留该 Binding 的
部署，显式删除 Scope 仍立即撤回。不支持该证明的后端维持上面的 `[CURRENT]` 自动清理，
不声称满足该目标。尚未实现，见
[文件 Binding 受管成员生命周期](FILE_BINDING_MEMBER_LIFECYCLE_zh.md)。
同一 boot 内重启 daemon 保留 Ready 和各后端回执。等待中的工作继续执行，中断的
apply/delete 按原重试预算恢复。重试 apply 时，Client 核对本次 boot 的部署记录、
初始化结果和内核模块列表。缺失模块重下发，无法确认的模块保持 Unknown。
daemon 的 `root_exit_cleans_up_mixed_lua_deployment` 和
`restart_preserves_ready_mixed_binding_and_saved_file_route` 验证清理和恢复接线；
专用内核用例默认忽略。旧版 inode 标签模板已在 Alibaba Cloud Linux 4 上通过 Translator/Client
直连防护验收，当前路径匹配模板仍待实机复验。隔离 QEMU 客体已运行 daemon 场景；宿主完整 daemon 测试在模块开始
卸载后遇到 Lua-LSM 负责人确认的已知内核问题，修复正在回移。修复版本及安装包的 systemd 部署尚未验证。

## 9. 验收矩阵

### 9.1 **[CURRENT]** V1 oracle

| ID | 必须固定的 V1 事实 |
| --- | --- |
| DPROC-001 | wheel/source、RPM、raw 当前命令和 --help 行为 |
| DPROC-002 | 无子命令/serve、前台主进程和不 daemonize |
| DPROC-003 | SIGTERM/SIGINT、启动失败、SIGKILL 与 cleanup |
| DPROC-004 | user unit、RuntimeDirectory 0700、restart 和 crash-loop 当前值 |
| DPROC-005 | 当前 hardening 与 privilege 行为 |
| DPROC-006 | systemd active 与 UDS health 分离 |
| DPROC-007 | AGENT_SEC_DATA_DIR 的 V1 CLI/daemon path 解析 |
| DPROC-008 | log level、rotation 和 best-effort failure |
| DPROC-009 | V1 lock reuse、held lock 和 stale socket |

以上 ID 都必须有 fixture，但 DPROC-004、DPROC-007 的 per-user 形态不自动成为 V2 PRESERVE。

### 9.2 **[TARGET V2]**

| ID | 必须验证的 V2 行为 |
| --- | --- |
| DPROC-010 | Rust binaries 不装载 Python/PyO3，supported V1 命令具有兼容或版本化路径 |
| DPROC-011 | daemon unavailable 时 agent-sec-cli 返回稳定错误，不启动 user daemon、不 local fallback |
| DPROC-012 | Host lock/socket 拒绝 symlink、非 regular、错误 owner/mode 和 reopen TOCTOU |
| DPROC-013 | system-scope restart、signal、readiness、permission 和 log 黑盒测试通过 |
| DPROC-014 | 不安装 user unit；Host 第二实例被拒绝 |
| DPROC-015 | 两个 UID/Agent 经同一 socket 访问，owner scope 隔离且自报身份不能越权 |
| DPROC-016 | 每个目标 Kubernetes Node 恰有一个 Ready DaemonSet 实例 |
| DPROC-017 | state migrator 完成 V1 per-user 到 system-owned state 的 owner-safe 迁移和回滚 |
| DPROC-018 | CLI/TUI 不直读 SQLite；query 必须经过 daemon authorization |
| DPROC-019 | raw/RPM/container/systemd/Helm 生成 checksum、SBOM 和 build metadata |
| DPROC-024 | V2 分包回滚到旧 V2 `agent-sec-cli` 服务包时，保留事务前的服务启用策略和运行状态；`tests/test-component-rpm-rollback.py` 验证真实 RPM 事务顺序，`tests/v2/packaging/test_rpm_service_migration.py` 验证状态恢复。前者使用隔离 rpmdb 和模拟 systemd，不替代真实 daemon 就绪验收 |
| DPROC-023 | 新库使用 StateDirectory，保留安全旧库，拒绝不安全旧库和双库冲突。修复自有叶目录权限，显式数据根固定。fixture 为 `v2/crates/asc-policy-repository-sqlite/src/path/tests.rs` 和 `v2/apps/asc-daemon/tests/bootstrap.rs` 的同名测试及叶目录修复回归 |

每个 DPROC ID 必须映射到机器可执行 fixture 或真实部署证据。Rust unit test 不能代替安装后
service/package、server-side admission 或真实 Kubernetes rollout 验证。

### 9.3 **[TARGET V2]** Policy 下发配置与生命周期

daemon 的 `main.rs` 调用策略下发服务初始化入口；`reconciliation.rs` 内部通过
`AgentSightClientFactory::default()` 注册首版 PEP，并启动 Binding 后台下发；注册没有凭据或网络 I/O。
具体 PEP 的选择和装配由该初始化模块负责。Kubernetes 容器文件策略使用独立的
`agentsight-cgroup` 路由，直连 enforcer 私有 UDS。每次下发都完整登记并核验本次响应。
daemon 不保存或复用登记回执，也不读取或删除历史回执文件。撤销时按持久化的 Binding UUID
查询原登记及代际。首次 Apply 被拒绝且没有 Binding 时，客户端无法据此找回旧登记 ID。
详见[换代条件](ACS_CGROUP_TRUSTED_SNAPSHOT_PROPOSAL_zh.md#四就绪与容器换代)。

进程树 HTTP 路由的目标地址、默认 token 文件路径及凭据读取由 Client 封装，daemon/CLI 不暴露对应参数，
CRUD request 不传递目标凭据。每次 reconcile 尝试创建 Client 并读取最新凭据；
缺失或无效凭据进入该 Binding 的有界重试，不阻止 UDS 启动，错误不回显文件内容。Client 对非 literal loopback 的 HTTP 拒绝凭据传输，HTTPS 保留证书验证。
授权仍来自 UDS peer credentials 与既有管理员配置。

启动顺序是构造 Repository、Client factory/核心并尝试启动 Runtime，再开放 UDS 请求。
Runtime 初始化失败时记录安全错误并注入不可用通知入口，Binding mutation 返回既有准入错误；
Policy CRUD、Scope 查询/删除及其它 daemon 服务继续工作。不能以不注入通知入口的方式静默接受新 Scope。目标尚未
READY 或暂时不可连接也不阻止 daemon 启动。shutdown 先停止 UDS 新准入并 drain 已准入请求，再停止 Runtime
领取和扫描，最多等待 30s join 活跃调用；随后沿用进程外层 1s Tokio shutdown 上限。超时
不会伪装成同步调用已取消或清理成功。单次 reconcile panic 在 worker 调用边界隔离：
核心收尾后保留已提交状态，未确认结果停止该 ID 自动执行，worker 继续处理其它 Binding，
不关闭写准入。timer/scanner 或 worker 调度代码自身异常才使 reconciliation 服务失败并停止领取，关闭 Binding mutation 准入，
但不会主动关闭 daemon。首版不自动重建失败 Runtime，需要进程重启；普通 Binding
重试或终态失败不影响服务健康。单 Binding 存储/数据错误及 CAS 竞争耗尽只安排该 ID 重试；
存储/数据错误输出安全诊断，不能伪造已落库的失败状态。补扫失败影响 health，但不关闭写准入。
实际 Repository 错误由每次 CRUD 操作返回。当前使用 SQLite Repository，存储恢复边界见
[Policy SQLite 持久化设计](POLICY_SQLITE_PERSISTENCE_DESIGN_zh.md)。

| ID | 必须验证 | 可执行 fixture |
|---|---|---|
| DPROC-020 | 默认凭据不参与 daemon 启动；PAP 读查询和信号退出可用；reconciliation 不可用时仅拒绝 Binding 写入，Policy/Scope CRUD 仍可完成 | `v2/apps/asc-daemon/tests/bootstrap.rs`；`tests/reconciliation.rs::unavailable_reconciliation_only_rejects_binding_writes` |
| DPROC-021 | daemon 注入真实 Adapter/核心/Runtime，PAP 接受后下发，Delete 清理及 owned shutdown；真实 CLI/daemon 经生产 Client 发出完整 HTTP 请求 | `v2/apps/asc-daemon/tests/reconciliation.rs::configured_composition_delivers_pap_intent_and_joins_its_workers`；`tests/v2/e2e/test_policy_delivery_e2e.py::test_discovered_binding_delivers_saved_revision_and_cleans_up` |
| DPROC-025 | 每次下发完整登记并使用当次核验的 ID，忽略历史回执文件。首次 Apply 失败后无法确认冲突归属时不得释放登记或解绑活动策略 | [v5 模拟测试](../../v2/crates/asc-agentsight-client/tests/cgroup.rs) 的 `replay_ignores_legacy_files_and_uses_the_fresh_registration_id`、`registration_conflict_after_a_failed_first_apply_never_authorizes_release`、`replayed_detach_cannot_release_an_active_or_unverified_registration` 和 [SQLite 重启测试](../../v2/crates/asc-policy-repository-sqlite/tests/contracts/container_cleanup.rs) |

DPROC-021 的 Rust 组合测试使用 scripted Client；Python E2E 使用真实 CLI/daemon、SQLite、
procfs、Adapter 和生产 Client，仅 AgentSight HTTP 服务端为 mock。mock 监听默认地址，
验证 health→apply→delete 请求，apply 内容与既有 fixture 完整比较，仅替换动态身份字段。
已有 token 文件保留；文件不存在时独占创建测试 token 并在结束后删除。不新增 daemon 配置参数。
测试要求隔离的 root E2E 环境及空闲的 7396 端口；不能由此宣称真实 AgentSight/kernel
生效或崩溃恢复通过。

## 10. 当前实现证据

- daemon entry/process/signal：agent-sec-cli/src/agent_sec_cli/daemon/server.py；
- wheel console script：agent-sec-cli/pyproject.toml；
- RPM wrapper：scripts/agent-sec-daemon-wrapper.sh；
- raw wrapper：packaging/raw/assets/bin/agent-sec-daemon；
- V1 systemd template：packaging/systemd/agent-sec-core.service.in；
- install layout：Makefile、agent-sec-core.spec.in、packaging/raw/package.sh；
- data/log path：security_events/config.py、daemon/logging.py；
- service tests：tests/e2e/daemon/test_daemon_systemd_e2e.py；
- process/signal tests：tests/e2e/daemon/test_daemon_e2e.py；
- package layout tests：tests/packaging/test-package-raw.sh；
- Rust DPROC-002/DPROC-003 与部分 DPROC-013 process fixture：
  v2/apps/asc-daemon/tests/bootstrap.rs；
- Rust PAP 完整 serialized UDS scenario：
  v2/crates/asc-daemon-protocol/tests/fixtures/pap-crud-e2e.json。

## 11. **[TARGET V2]** Tracing 生命周期补充（OTEL-CR-004）

两个 Rust 产品 main 在 help/usage 处理后、业务启动前初始化真实 OTel SDK，固定
AlwaysOff 但仍提供有效 TraceId/SpanId 和 Context/Baggage。main 调用一次 `init_runtime`；
启用 runtime feature 本身不会初始化全局状态。本期没有公开 exporter 或 OTLP 配置，
OTEL export/sampler/batch 环境设置不能开启导出或改变固定采样策略。
初始化冲突在接受请求前退出 1；`otel: <reason>` 通过临时有界 worker best-effort 输出，
最多等 50 ms；stderr 堵塞或 worker 创建失败不能阻止退出，也不保证诊断一定到达。

停止顺序：service drain → reconciliation join（最多 30 s）→ 应用 runtime 1 s shutdown
→ event sinks close → provider/诊断排空额外最多 2 s。singleton lease 保留至关闭流程结束。
CLI 业务 span 结束后最多等待 50 ms；失败不改变业务 exit code、不重试业务请求。
仍运行的 blocking work 不能被 tracing 强停。单请求 scope 覆盖解码后授权/PAP/响应编码，
不声称覆盖 socket 读写。

每个正常 runtime 启动一个独立诊断线程写 stderr；JSON 关联诊断、daemon PAP 启动警告、
signal/runtime/bind/serve 错误及异常链共用此 writer。reconciliation、JSONL、SQLite schema/
corruption/drop/read 的库诊断以 `tracing` target `asc_process_diagnostic` 接入同一 writer；
它们保留原消息且不受 RUST_LOG 关联日志过滤影响，无同步 stderr fallback。库自身不启动
线程、不初始化 SDK；其它库宿主须安装 subscriber，未安装时诊断不输出。队列最多 64 条，每条最多 32 KiB，
排队 payload 最多 2 MiB。producer 不等待 sink I/O；满队列、超长、写失败或关闭预算
用尽允许丢诊断，创建 worker 失败直接禁用诊断。RUST_LOG 默认 warn，仅过滤 JSON 关联
记录；不抑制进程警告/错误。无按秒限速，接收方管理持续存储和 rotation。
CLI help/usage/业务结果及错误、daemon 参数错误/help 仍同步输出，可能等待消费者；
这些输出不能以丢弃诊断队列替代。SecurityEvent 持久化也不使用此队列。

生产初始化还将 Rust 默认的同步 panic hook 替换为同一有界 writer，仅输出固定
`runtime: panic`，不记录 panic payload，也不改变 unwind/abort 或业务错误映射。
内部 runtime 子进程测试验证 caught panic 的固定诊断及 payload 隔离。

DPROC tracing 扩展以 `v2/apps/asc-daemon/tests/tracing.rs` 和 `tests/v2/e2e/test_otel_e2e.py`
作证据：真实 UDS timeout 后 span 不提前关闭；启动前填满 stderr 后仍能启动、响应及退出，
重复 daemon 启动失败也能退出。新增 storage fault 用例覆盖 stderr 已满时的 JSONL 写失败、
SQLite 插入失败、高版本 schema 警告和独立 audit sink 仍写入；
`v2/apps/asc-daemon/tests/process_diagnostics.rs` 覆盖后台 worker 的 repository 错误、
未确认 terminalization 诊断和 join，RUST_LOG info/off 均执行。原有 DPROC 条款仍由各自 fixtures 验收。
OTel E2E 从 PATH 解析产品 binary，与现有 `make test-e2e-rpm-v2` 的收集和安装态执行方式一致；
本机源码进程测试不替代完整 systemd/RPM 验收。

## PII 第一阶段 V2 启动配置

**[TARGET V2，已实现]** `agent-sec-daemon --pii-rules <绝对路径>` 仅在进程启动时选择、
读取、校验并编译自定义检测规则，默认路径为 `/etc/agent-sec/pii-checker/rules.yaml`。
每进程共享不可变 Arc 规则集合；更改文件后重启生效。扫描请求不能指定规则或输入文件路径。
不按 peer owner 选择规则，不读取 HOME，不自动汇总 V1 用户文件。
路径参数拒绝相对路径、空值和重复指定；显式文件读取失败只禁用自定义规则，内置检测继续，
启动诊断和扫描 summary 仅包含安全错误码。

CLI 沿用显式 `--socket`、非空 `AGENT_SEC_DAEMON_SOCKET`、系统默认
`/run/agent-sec-core/daemon.sock` 的优先级；不自动拉起进程，不回退 Python。
UID/GID/PID 来自 UDS peer；来源与 trace 不改变授权。
本迁移不改 systemd 拓扑，不切换真实宿主；已有 V2 RPM 的服务打包边界不能当作系统级部署目标已完成。
安装态验收运行真实 Rust CLI/daemon 和已安装 Hook，并屏蔽 V1 检测包与源码。

可执行启动/路径/重启/身份用例为 `tests/v2/e2e/test_pii_cli_e2e.py`；安装态入口为
`make test-e2e-rpm-v2`，六宿主 direct_protocol 用例为 `test_pii_hook_contracts.py`。
规则及 runtime 回滚步骤见 [PII 两阶段设计](PII_V2_MIGRATION_zh.md)。

## 12. [TARGET V2] SkillSec 系统身份与恢复

SkillSec 第一阶段使用 root 系统 daemon。`/run/agent-sec-core/daemon.sock` 为默认公共端点，
CLI/进程均支持显式 --socket 和非空 AGENT_SEC_DAEMON_SOCKET 覆盖；无 HOME/XDG socket 回退。
现有库内 BootstrapConfig::new 仍默认 0600，实际进程使用 0666。单实例锁贯穿已准入请求 drain
与外层 Tokio 退出；残留恢复拒绝普通文件、符号链接、错误所有者和活跃/不确定监听者。

领域状态默认 `/var/lib/agent-sec/skillsec`，root 所有、0700，当前 signing-key.pk8 为 0600。
`/etc/agent-sec/skillsec.json` 或 --skillsec-config 可注入 stateDir、精确 managedSkillDirs、
scanners、parsers 和 enableDefaultSkillDirs。配置要求 root 所有、不可被普通用户写入，不接受 HOME 配置覆盖。
新装 V2 RPM 和首次创建 unit 与配置的核心源码安装显式关闭默认发现。升级保留已有配置。
源码重装时，只有识别到沿用隐式默认路径的旧 unit 且默认文件缺失，才补写开启配置。
显式配置丢失、仅有屏蔽链接或失效链接时，新生成的配置关闭默认发现。
未指定配置且无默认文件、配置未写该字段时仍开启发现，兼容旧部署和 raw 包。
公开 file-only `make install` / `make install-core` 生成的 system unit 使用
`--skillsec-config CONFIGDIR/skillsec.json`，读取本次安装的配置；`DESTDIR` 只用于暂存，
不进入服务参数。RPM/raw 原有 unit 继续使用 native 配置默认值，配置和状态的安全校验不变。
开启默认发现后，授权包含系统目录及本地 `/etc/passwd` 的所有有效账户 HOME 下标准 Skill 目录，不按 UID 或
登录 shell 排除账户，不采信客户端环境。禁用默认目录不影响显式配置或 SkillFS；账户变化重启后生效。
DPROC-SG-007 的可执行边界为 `apps/asc-daemon/src/skill_sec/defaults.rs` 及 capability 的 `tests/scope.rs`。
配置、状态与 runtime 路径校验不跟随符号链接。客户端有业务访问权限不意味着有密钥或配置权限。

**[TARGET V2][IMPLEMENTED] DPROC-SG-008 所有权隔离（ownershipIsolation）**：
`/etc/agent-sec/skillsec.json` 的有效 `ownershipIsolation` 为显式 opt-in，缺省或 false 保持既有
授权行为不变（默认关闭兼容基线）；true 时按 UDS peer 身份执行以下契约：
系统 daemon 以 root 运行，调用方内核检查不会代为发生，因此由 daemon 重新评估调用方身份。
显式 Skill 请求要求调用者的 UID 等于已验证目录的 `st_uid`；SkillFS 挂载视图使用解析器认证的
peer UID，没有认证所有者的挂载视图失败关闭。`check`/`status` 对非所有者但仍有目录读与搜索权限
（mode 位或 POSIX access ACL）的调用者只返回最小共享裁决 `{canonicalSkillDir, skillName, status}`；
ACL 缺失与 ACL 读取失败严格区分：确认无 ACL 时按 mode 位评估，`ERANGE`、截断、尺寸竞态或其他
读取失败一律拒绝，不回退 mode 位。批量发现和 `--all` 聚合过滤其他所有者的目录与错误；
显式请求被拒绝返回 `PermissionDenied`，发现项被拒绝则跳过。授权结论随请求带入执行：每次操作在
等待 Skill 锁之后、读取或修改状态之前，在同一个已校验目录描述符上重新评估所有权或共享权限
（仅 UID/ACL 变化，dev/inode 未变也会拒绝）；`analyze` 直接消费该已授权描述符，路径在预检后
被替换不会改变实际读取对象。旧二进制对该配置键使用 `deny_unknown_fields` 严格解析，遇到
`ownershipIsolation` 会拒绝启动而不是静默忽略管理员的隔离要求；升级后缺省配置仍可继续使用。
可执行证据见下表 DPROC-SG-008/009；本节只声明源码进程 fixture 结果，Linux root 双真实账户、
真实共享挂载 ACL 撤销、旧/新二进制配置对等安装态验收尚未执行，不能由本 fixture 代替。

换钥不执行 DPROC-017 的 V1 state migration：本模块明确采用新信任域，不导入历史密钥和记录。
旧部署回退须使用对应 V1 状态，不能混合两个写入者。启动恢复先完成私有换钥 intent，再 reconcile
登记 Skill；通过公共 Action Runtime 留审计。恢复失败保留状态供管理员排查，不伪装成功；普通
方法仍可提供状态与诊断。

第七批交付 `packaging/systemd/agent-sec-core-v2.service.in`，安装到 system unit 目录，
不安装 V1 user unit。服务以 root 运行，`UMask=0077`，runtime 为 0755，state/log 为 0700；
仅保留 `CAP_DAC_OVERRIDE`、`CAP_CHOWN`、`CAP_FOWNER`，不授予 `CAP_SYS_ADMIN`。
`NoNewPrivileges` 和内核保护保持开启；HOME、`/tmp`、系统 Skill 目录及共享挂载必须可访问，
以支持扫描、发布和恢复。`TimeoutStopSec=75` 覆盖连接 drain、SkillFS worker 收尾与运行时退出。
服务 active 仍不等于业务就绪，必须通过 CLI 状态查询和真实业务验证。

`make install-core-v2` 安装核心二进制、system unit 及初始 0600 配置；保留已有配置，
不创建签名密钥或启用 Hook。V2 RPM 的 CLI 子包采用 systemd system macros 和
`%config(noreplace)`，不依赖 Python Ledger。V1/V2 CLI 包名和二进制路径相同，切换前必须停止
旧写入者并备份匹配状态。源码 staging 检查不替代真实 RPM 安装或 systemd 生命周期验收。
第七批已在 Alibaba Cloud Linux 4 x86_64 完成源码安装、正常依赖解析的 RPM 安装、真实 PID 1
systemd 255 下的 45 项操作及 12 项包恢复检查。与新主线对齐后，源码安装套件通过 914 项，
RPM 安装套件通过 914 项，并单独通过修正后的 systemd 生命周期用例（含 75s 超时及限流）；
源码套件跳过 38 项（含无 systemd PID 1），RPM 跳过 37 项规则元数据/清单及 telemetry；
两套均排除 2 项真实模型用例，失败尝试与单项复验证据分开保存。
这些结果不代表 Agent Hook 接入或 V1 降级验收。

| ID | 必须验证 | 可执行证据 |
|---|---|---|
| DPROC-SG-001 | 公共 socket 上普通 UID 调用、换钥拒绝、导出归属 | `v2/apps/asc-cli/tests/skill_sec.rs` |
| DPROC-SG-002 | 启动换钥恢复、旧密钥撤销与重新建立信任 | `asc-capability-skill-sec/src/service/administration.rs` 测试 |
| DPROC-SG-003 | 核心接口保持普通方法原超时和权限 | `asc-daemon-handler/src/skill_sec.rs` 测试与原 PAP/CodeScan 回归 |
| DPROC-SG-004 | 真实二进制 staging、配置权限/保留、V1/V2 unit 分离 | `tests/packaging/test-skillsec-install.sh` |
| DPROC-SG-005 | 安装后 CLI 核心流程、公共审计及进程退出 | `tests/v2/e2e/test_skillsec_cli_e2e.py`、`test_daemon_process_e2e.py` |
| DPROC-SG-006 | 实际 RPM 安装、system unit 启停/重启、普通 UID 与用户/系统 Skill 操作 | 第七批独立 Linux 安装环境执行；staging 和进程 fixture 不替代此证据 |
| DPROC-SG-007 | 默认目录、多账户 HOME、范围关闭及部分发现错误 | `apps/asc-daemon/src/skill_sec/defaults.rs`、capability `tests/scope.rs` |
| DPROC-SG-008 | ownershipIsolation 授权、锁后复核、共享裁决与过滤发现 | `asc-capability-skill-sec/src/executor.rs` 测试（`ownership_isolation_limits_private_skills_to_the_object_owner`、`shared_scope_returns_only_a_minimal_verdict_and_filters_aggregates`）、`src/service/tests.rs` 锁等待所有权转移/共享撤销测试、`src/scanner/analyze.rs` 描述符交换测试 |
| DPROC-SG-009 | ownershipIsolation 缺省关闭及旧二进制降级拒绝 | `apps/asc-daemon/src/skill_sec.rs` 的 `ownership_isolation_is_off_by_default_and_explicitly_opt_in`（当前 schema 缺省关闭、显式开启、null 拒绝）与冻结旧 schema fixture `frozen_pre_isolation_schema_accepts_baseline_and_rejects_the_new_key`（旧基线配置可解析，带 `ownershipIsolation` 的同等配置被拒绝）；`src/config.rs` 的严格配置测试 |

## [TARGET V2] 可观测采集存储接线（DPROC-022）

`obs.record` 的 JSONL/SQLite writers 使用与安全事件相同的已解析 daemon 系统数据目录，
显式装配，无 HOME fallback；obs schema 在启动时准备，JSONL 惰性初始化。可观测双写仅通过 daemon 持有的
`ConfiguredObservabilitySinks` 实例，不提供进程全局可观测写入口。关闭时保留 sinks 到 transport/blocking drain
之后再执行 close/保留期维护。具体路径、失败及有界关闭语义见
[V2 可观测单条采集契约](V2_OBSERVABILITY_INGESTION_zh.md#3-数据路径与生命周期)。
DPROC-022 的 executable fixture 为
`tests/v2/e2e/test_observability_record_e2e.py::test_v1_cli_records_persist_and_survive_restart`；
验证源码二进制的目录权限、双落盘与进程重启，不替代 RPM/systemd 或跨 UID 验收。

## 13. [TARGET V2][IMPLEMENTED] 通过 Scope 启动 discovery

daemon 按来源 Policy 派生 Scope、保存已准入的修订，并为匹配进程建立 Binding。用户通过 `policy create/update/delete` 管理下发和撤回，通过 `scope get/list` 与 `binding get/list` 查看部署状态。来源 Policy 删除后，daemon 继续清理所有尚未撤回的后端部署。详见[生命周期契约](POLICY_SCOPE_BINDING_CONTRACT_zh.md)。

单进程 Scope/Binding 快照不构成 daemon 重启恢复证据。procfs/runtime/Adapter 的 scripted
Client 组合验证自动 Binding 和清理；bootstrap SIGTERM 验证任务停止，CLI/UDS 验证权限与
公开接口。本节不声明 RPM/systemd 实测、真实 AgentSight 或 kernel enforcement。

## [TARGET V2 obs 已实现] 当前用户查询范围（DPROC-QRY-001）

查询 reader 使用与 writer 一致的显式系统数据路径，由 daemon 装配；只读连接随每次查询结束关闭，writers 在请求 drain 后关闭。
CLI/TUI 不直读数据库；普通用户按 UDS peer UID 过滤，root 可查询全部；非 root 的
PolicyAdministrator 不获得跨 UID 查询权限。可观测数据在单次 INSERT 中持久化 peer UID，
JSONL 同时写入可信顶层 `uid`。当前 obs schema revision 2 包含可空 UID 和归属索引；
SQLite 与 JSONL writer 均强制携带可信 `uid: u32`，不提供无 UID writer。写入侧将所选数据库
从 revision 1 升级到 2：缺少 UID 时添加可空列，历史记录保持 `NULL`，已有 UID 保持不变；
列、索引与版本在同一事务收敛，失败回滚并可重试。非 root 的 UID 过滤不匹配历史 `NULL`；
root 可查询这些记录，但不为其关联安全事件，不将未知归属当作 UID 0。
该升级不执行 V1 per-user 数据发现、合并或 owner 推断，不替代 §6.2 的 state migrator。
初始化或升级失败时 obs 查询不可用且采集显式报错。回退不支持 revision 2 的二进制前，
须恢复升级前的配套数据库备份；不提供 schema 逆向迁移。
存储失败边界和真实跨 UID 安装态验收见
[V2 安全事件与 Observability 查询设计](V2_SECURITY_OBSERVABILITY_QUERY_zh.md)。
三个 obs 查询和 CLI report/review 已接线，已有源码 CLI/daemon E2E 和 AgentSight 真实数据联调证据。
2026-10-10 检查确认：宿主机运行 systemd，但当前账号无法免密 sudo，且未安装 V2 RPM；
现有 root 调试容器的 PID 1 不是 systemd。因此本轮未执行安装态跨 UID/systemd 验证，
已测范围及限制见查询设计 §9.2；库内 scope 测试和源码进程测试不作为安装态通过证据。

启动边界：security SQLite 必要 schema 初始化失败仍阻止 READY；随后单独准备三项可选
查询索引，失败记录具体原因并继续 admission，查询可能变慢。当前建索引仍在 READY 前同步
执行；已有索引使用 IF NOT EXISTS，新索引需扫描/排序历史记录。大库首次启动成本未测量，
此变更只隔离索引错误，不提供耗时上限或后台重建能力。obs 初始化失败的既有降级策略保持不变。

DPROC-QRY-001 源码 fixture：
`v2/crates/asc-event-sink/src/configured.rs::tests::query_index_failure_does_not_disable_required_storage`
验证索引失败后仍可写安全事件；
`v2/apps/asc-daemon/tests/bootstrap.rs::daemon_binds_when_optional_query_indexes_fail`
在 root 分支验证真实二进制继续监听并输出诊断。非 root 执行仅验证 daemon 的启动身份拒绝，
不算该启动场景通过。QRY-001..011 的逐项 fixture 映射见查询设计 §8，验证范围见 §9.2。


DPROC-QRY-001 查询身份补充：管理 socket 上的查询授权范围由 UDS peer UID 决定；
root 为 All，普通用户固定 Own(peer_uid)。sec 按原始 session ID 筛选，root 返回所有
UID 下的匹配记录；root 返回中的 `UID_session_id` 仅用于区分同名会话。
obs 仍使用服务端解析的组合名称下钻；组合名称有歧义时拒绝。
可执行 fixture：`v2/apps/asc-cli/tests/observability_query.rs` 验证真实 peer、
无 UID 的 report/review；`v2/crates/asc-persistence-sqlite/tests/owned_queries.rs` 验证 root
组合名称、普通用户隔离和歧义拒绝；`v2/apps/asc-daemon/tests/sec_query_protocol.rs` 与
`v2/apps/asc-cli/tests/events_dual_uid.rs` 验证 sec 的真实 UDS UID、原始 session ID 查询与返回标签。
以上不替代安装态不同 UID/systemd 验收。

## [TARGET V2] 同一 Host PID 视图下的进程文件拒绝诊断（DPROC-PID-001）

可直接按存活进程查询最近的文件拒绝，也可在一次工具失败后按执行区间查询。
接口不需要 Hook、工具参数或错误信息。V1 没有对应接口。V2 的 AgentSight
后端在设置 `AGENT_SEC_PROCESS_DIAGNOSTIC_DIR` 后启用独立的 `file-denial.sock`。
该目录须使用规范绝对路径，由 daemon 所有且为空，沿用管理 socket 的目录和祖先安全检查。
请使用 `0700` 或仅向受信查询组开放的 `0750`。不要将管理 socket 或 Sight 控制 socket 放在此目录。
若绑定失败，daemon 记录告警，仍可进行策略下发。正常停止时删除诊断 socket，
异常退出后需确认遗留文件无活动监听者再清理。去掉配置并重启 daemon 即可回退。
策略部署、数据库结构和管理 RPC 的 UID 鉴权保持原样。

**可达该 socket 的用户都可以指定进程跨 UID 查询拒绝事件，包括未经脱敏的 `reason`。**
即使 `resource` 为 `null`，`reason` 仍可能包含完整路径或其他敏感信息。PID 是公开的查询条件。
部署方须限制目录可达范围，不向业务暴露管理接口、enforcer socket 或 dashboard token。
调用方、SecCore 和 Sight 必须处于同一 Host PID 视图，使用相同的内核单调时钟基准。
不做 PID 转换。每连接一行 JSON 对象，最大 512 字节加换行。拒绝位置数组、重复键、未知字段和显式 `null`。
daemon 核对当前线程、主线程及两者的子进程时间命名空间一致，并要求单调时钟偏移为零。
仅当命名空间目录可读且相关时间命名空间条目和偏移文件均不存在时，才按内核未启用此功能处理。

| 请求字段 | 必填条件 | 取值与约束 |
| --- | --- | --- |
| `method` | 必填 | 固定为 `violations.query` |
| `pid` | 必填 | 正整数，表示查询时该 PID 对应的进程及其可核验后代 |
| `start_ns`、`end_ns` | 选填，须成对提供 | 单调时钟纳秒闭区间，`0 < start_ns <= end_ns`，结束时间在最近 10 秒内且不晚于当前时间。长调用保留完整区间 |

只传 PID 时，查询最近 5 秒的拒绝。每次最多返回 3 条。

```json
{"method":"violations.query","pid":30}
```

已知执行区间时可给出起止时间。以下为示例值。

```json
{"method":"violations.query","pid":30,"start_ns":100,"end_ns":200}
```

daemon 解析请求后、派发查询前打开 `/proc/<pid>/stat`，在检索后读取同一文件句柄。
同时复核查询进程及其祖先链的启动时刻、PID 命名空间和主机启动标识。
即使同一个时钟刻度内 PID 被复用，新进程也不能替代已打开的记录。
若打开前 PID 就已复用，仅凭 PID 无法确定调用方原本指代的实例。
该查询只反映进程树内同期发生的拒绝，不能证明某次调用的失败原因。拒绝格式错误的请求时直接断开连接。

1. 核验启动标识、命名空间及进程启动时刻，从当前进程沿 PPID 向上查到最多 128 个可核验的实例。
   按字节跳过进程和线程 `stat` 中的 `comm`，避免名称含非 UTF-8 字节时丢失有效身份。
   遇到不可读、退出或命名空间边界即停止。按完整身份在 SQLite 单次读事务内查找有效 Scope
   中仍有部署记录的候选 Binding，超过 16 条时跳过。`PENDING_DELETE`、`DELETING`、
   `DELETE_FAILED` 只表示撤回进度，不能证明执行端已停止拦截。
2. 根据实际部署记录中的目标 ID 查询 enforcer v5 `list_bindings`。确认目标由
   SecCore Binding ID 和部署版本生成，核对进程、策略和 enforced 状态。
   诊断客户端仅直连 `http://127.0.0.1:7396/api/enforcement/violations`，用 GET 读取最近 100 条。
   不读管理令牌文件，不发送凭据，不使用代理或跟随重定向。若服务要求鉴权，返回空结果。
   本机 HTTP 监听方须可信。部署客户端仍使用管理凭据。每次响应限制 1 MiB，仅在 daemon 内处理原始事件。
   enforcer 路径由 `AGENTSIGHT_ENFORCER_SOCKET` 指定，默认 `/run/agentsight/enforcer.sock`。
3. 接收请求时固定时间窗，按一次采样的时钟偏移对齐 `occurred_at_ns`。
   核验实际阻断、Sight 目标 Binding ID、策略 ID 与版本、结构化规则编号和对应的精确文件目标。
   支持 `read`、`ordinary_write`、`unlink`，分别返回 `read`、`write`、`delete`。
   结构化目标须按路径严格递增，保证规则序号能对应 Sight 规范化后的目标。
   精确文件读写按 inode 执行。若 Sight 只报告了不同的文件名，仍可按规则和动作返回摘要，
   但 `resource` 为 `null`。事件缺少设备号及 inode，无法确认硬链接关系。
   路径明确冲突或删除操作的名称不匹配时跳过。
   事件进程须为查询进程或仍可验证的后代。共享祖先本身不足以判定，无法核验的已退出进程不匹配。
   进程树按线程组长的启动时刻核验。Binding 根进程的事件须匹配登记的启动时刻。
   对于后代进程，Sight 可能返回进程 PID 和触发拒绝的线程启动时刻。
   若事件中的启动时刻晚于线程组长，限时检查 `/proc/<pid>/task` 的前 128 个条目，
   只有同一线程组中有启动时刻匹配的存活任务才接受。早于组长或无法核实的记录均跳过。
4. 未命中时每隔 10 毫秒重查，最多读取 5 次，总交付预算 250 毫秒。
   每次处理一个连接，读取请求最多 20 毫秒。超时断开，未结束的阻塞操作完成前不派发下一次查询。
   交付前复核部署、查询进程链和各事件进程。查询进程链或命中部署变化时丢弃整次结果。
   单个事件进程失效时只跳过该事件，从同一页的后续候选中补足结果并重新判断是否截断。
   `reason` 原样返回 Sight 的 `ViolationEvent.reason`，例如
   `structured file protection target 1 (exact_file /data/report.csv)`。字段缺失或为
   `null` 时返回 `null`，空字符串保留。该文本不参与匹配。
   `AGENT_SEC_DIAGNOSTIC_PUBLIC_FILE` 只控制 `resource`。仅匹配该路径的单精确只读拒绝策略
   在此字段提供文件名和路径摘要，其他已核验操作的 `resource` 为 `null`。
5. 候选按发生时间从新到旧排列，同一 Binding 可返回多条。超过 3 条时只返回前
   3 条，并在响应顶层加 `"truncated":true`。调用方不能凭截断结果判定唯一命中。
   未截断时省略该字段。重复读取不消费事件，空数组不能证明没有拦截。
   源事件仅覆盖最近 100 条，系统时钟跳变、同进程并发或同 ID 重装也会影响匹配。

响应示例中，`binding_id` 是 Sight 实际部署的目标 UUID。`policy_id` 仅返回合法 UUID，
其他标识为 `null`。未配置公开文件时仍原样返回 `reason`。

```json
{"violations":[{"binding_id":"d525d62c-2a3d-570b-9c25-d29c336c1d87","policy_id":"00000000-0000-4000-8000-000000000002","policy_revision":1,"operation":"read","reason":"structured file protection target 1 (exact_file /data/report.csv)","resource":null}]}
```

在 `src/agent-sec-core/v2` 运行 `cargo test --locked -p asc-daemon --bin agent-sec-daemon dproc_pid_001`。
测试启动真实 Linux 子进程，使用临时 SQLite、Cedar 翻译器和独立诊断 socket，
模拟 Sight enforcer 和 HTTP 接口。覆盖请求边界、祖先和兄弟进程、延迟创建的工作线程、
查询时进程退出、启动时刻不匹配、更新失败保旧、交付前换代、长调用、迟到、截断、
原文透传和管理请求隔离。

内核验收需在同一 PID 视图的隔离测试实例中运行支持文件读拒绝的 AgentSight 和 V2 daemon。
为常驻进程的父进程部署仅禁止读取一个临时文件的策略，确认策略生效前该文件可读。
记录子进程读取前后的单调时钟纳秒值，保持子进程存活，在 10 秒内用同一窗口重复查询。
将返回摘要与 Sight 的事件及生效版本核对。兄弟进程查询、子进程退出后查询和成功换代后的旧事件查询
均应无匹配。模拟结果不能证明内核拦截。

## 14. [TARGET V2] Secret Gateway 进程、权限与数据目录（DPROC-GW）

Cedar HTTP 网关由 daemon 提供六个
`gateway.*` 方法：`enable`、`disable`、`key.remove`、`key.list` 仅允许 UDS peer UID 0；
`status` 为 LocalUser，root 可见全部、非 root 仅见自己拥有的 Scope；`ca` 为认证本机 peer
的 LocalUser 全局公开 CA 查询，无 owner/Scope 限制。移除 KeyAdd、`key.add`、
`credentials` 及 RPC，不留别名。凭据 Policy/Scope 管理仍要求 root，普通 file 权限不变。

本节是未开放 Gateway 的内部终态契约，以 ANOLISA `89fe4fec0` 为基线，结合
`46738d58d` Cedar 注入设计；响应算法沿用 `46e2a8682`，不代表本轮安装态验收已通过。
授权来自 canonical Policy/Scope/Binding 与非秘密 pair 关联。HTTP Cedar 使用精确
`seccore.system@2`，`network.send`、`HttpEndpoint.host`、实际 `context.input.scheme/method/path`。
`@modify`、`@real_token_file`、`@fake_token_file`、`@inject_header`、`@inject_format`、
`@response_rewrite` 均显式必填。最后一个仅接受 `"true"` / `"false"` 注解字符串，降低为
Plan/Decision 的必填 JSON bool；缺失、旧模式或其它值拒绝，不默认、不兼容旧值。
`true` 替换实际注入响应的 headers、未压缩正文与 trailers，`false` 全部不替换。
指定 header 的请求注入独立，不检查请求 body。响应算法与压缩/SSE/固定队列限制及
fail-closed 边界以 [网关设计 §4.3](V2_SECRET_GATEWAY_DESIGN_zh.md#43-响应改写) 为准；
开启改写仍可能经 gzip 等压缩 body 把 real 返回 Agent，不新增缓存/编码/队列配置参数。
原生 JSON 文件策略、schema revision 1 和既有 OS PDP 不变；原生凭据执行删除，HTTP
不接入通用 PDP。旧 Gateway 策略/Store/plan/快照/投影明确拒绝，无迁移、覆盖或推断转换。
Scope 固定完整源码和 pair 关联快照、持续 process selector 与非 root owner UID。
不同 file/credential Policy 可在同一个 Scope 分别执行，单 Policy 不混合。

root 提交 Policy 前，准备 daemon 主机上的两个规范绝对文件，如 `/secure/github-real`、
`/secure/github-fake`。相对路径、`~`、环境展开、NUL、`.`/`..` 在任何读取前拒绝，CLI/RPC
不改路径。先纯校验和 root 授权，才安全读 private/root-owned/regular/single-link 文件并
原子登记；配对是 opaque pair ID，不是路径。部署/恢复只使用 Store 与 canonical 关联，
不重读源文件，文件改动不是轮换。生成和人工登记共用等长可见 ASCII 整串至少 80% 差异
校验（`mismatch_count * 5 >= length * 4`，含前缀及标点）。

`key generate-fake --real-token-file ... --output ... --format auto` 是独立纯本地入口，
默认 auto、无 daemon、不登记/授权、不输出 Token；未知启发式明确拒绝。输出通过 O_EXCL
创建 0600 文件，不覆盖。无进程时也能准备 Scope 的已登记 fake/port/plan，再 enable、
`gateway ca` 查询共享 CA、自行从 fake 文件配置 Agent 后启动，无 GH_TOKEN/GITHUB_TOKEN
默认映射。约两秒 discovery 创建 Binding，核验完整身份、UID/组并接管后代；新后代继承
实例 cgroup。不保证 first packet、已有连接或迁移期间并发后代保护，部分失败保留清理责任。
查询不迁移调用者或修改环境；dispatch 45s、CLI 默认 60s、加载 20s。

root `key remove <pairid>` 全局退役指定配对及所有引用授权；旧 fake 永久 tombstone，
不可重导入复活，无自动轮换。remove 返回 `{pairid:"<pairid>"}`，list 返回
`{pairids:["<pairid>"]}`，只列 active opaque ID，不输出秘密/摘要；enable/disable 成功 `{}`。
status 返回 `{enabled, ready, scopes:[{scopeId,bindings}]}`；`ca` 无 Scope 参数且仅返回
`{caBundlePath}`，各 Scope 共用 CA，不构成证书隔离。ready 同时要求 enabled、cgroup v2、
unit active、loaded generation 匹配、实际 CA 可用；已启用 status 每次重查 cgroup，失败
`ready=false`。CA 查询核验全部 ready 条件，失败不返回路径或部分配置，无凭据 owner 检查。
generation/fence/tombstone 保留在内部。网关 ready 不替代 Binding `READY` 与引流完成。

enable 在改变 enabled 前检查 Linux `/sys/fs/cgroup` 的 `statfs` 类型为
`CGROUP2_SUPER_MAGIC`，且 daemon 自身 `/proc/self/cgroup` 视图存在 `0::` 条目；
证据不可读或非 v2 时失败。apply 在每次发布前检查，包括已启用状态恢复；默认关闭恢复不
运行此预检，不会仅因 cgroup v2 不可用而失败。不自动降级为 v1，不修改挂载；这不是完整
内核/nft 能力预检，nft `socket cgroupv2` 不独立探测，仍可能在实际规则应用时失败。

数据面是独立的 `agent-sec-gateway.service`，以无特权 `agent-sec-gw` 运行固定版本的
mitmproxy standalone 构建，不继承 daemon 权限。daemon 仅经 drop-in
`agent-sec-core.service.d/gateway.conf` 增加 `CAP_NET_ADMIN`，用于替换 nftables 表
`inet agent_sec_gateway`；Binding 实例 cgroup 通过 systemd D-Bus 创建。网关账户主组必须
同名且无其他成员，Scope owner 和进程不得具备读取网关秘密的 UID/组权限，准备、接管与
下发均须核验。cgroup 是分类边界，同 UID 多 Scope 不能防止该用户读取彼此 fake。
V2 `agent-sec-core` RPM 包含 addon、policy 模块、网关 unit、daemon drop-in、installer 和
provenance；标准策略只交付 `gateway/github.cedar` 可读源码，source/raw/RPM 按安装布局
同步交付和卸载，不交付 `github.json` 或 `github-policy.json` wrapper。源码资产不自动
导入；`policy create/update --file` 缺省读取 raw Cedar，schema 默认为 `seccore.system@1`，
HTTP 凭据策略须显式指定 `--schema-revision 2`。`--language json` 保留原生 JSON 模板与
Cedar envelope 导入，禁止额外 schema 参数覆盖 envelope 的引用。
当前 Cedar 主体属性使用 `agentType`。数据库打开时校验当前 Policy 和 Scope、Binding 的
固定快照。若发现旧 `agent_type`，在启动授权服务前拒绝打开，并报告待迁移的 Policy ID
及修订号。SQLite 回归见 `startup_reports_legacy_agent_type_in_current_and_pinned_revisions`。
详见 [网关设计 §2.1](V2_SECRET_GATEWAY_DESIGN_zh.md#21-policy-authoring)。构建只 staging 到 `DESTDIR`。
安装自动启动基础 daemon，但网关默认关闭：
不启动代理、不创建网关账户、不携带或下载 mitmproxy、不添加引流。未配置凭据 Scope、
没有保存网关状态的初始安装，daemon 启动和重启也不创建网关 runtime、凭据目录或 nft 表；
默认关闭不跳过既有 assignment 或此前已启用状态的同步恢复。管理员显式安装 standalone，
再配置 Policy/Scope 并 enable。源码 staging 不是最终 RPM 已构建/验收的证明。
最终卸载在存在运行 manifest 或代理 active 时，先经 daemon 执行 disable，再停止两个服务；
disable 失败则拒绝卸载。升级不执行该清理，手动安装的 mitmproxy 和持久凭据不由 RPM 删除。
raw 包包含相同网关静态资产，由组件 manifest 渲染 unit 和卸载脚本路径；基础 daemon
声明 `enable=false/start=false`，gateway unit 仅作为文件交付，其启停仍由 daemon 独占，
不进入 ANOLISA 通用组件重启操作。安装不执行网关初始化。raw 卸载通过严格 `pre_uninstall`
钩子完成上述撤流，失败不停止服务、不删除文件；raw 升级不因新增网关资产而启用或重启代理。

持久状态位于 `/var/lib/agent-sec/gateway/state.json`（0600，目录 0700）和
`/var/lib/agent-sec/credentials`，不进入 `/var/log/agent-sec`；`AGENT_SEC_DATA_DIR` 覆盖
两者的父目录。运行目录 `/run/agent-sec-gateway` 为 root:agent-sec-gw 0751，manifest、plan 与
secrets 快照为 0640，`status/` 归网关账户所有，`ca-bundle.pem` 为 0644。

本次 Cedar 配对及 bool 响应契约不兼容旧 Gateway 数据，包括 `PreparedPolicy`、Scope
`policySnapshots`、Binding 内嵌 Policy 与 pinnedScope。旧原生凭据规则即使含 bool，也不能
直接沿用为新 Cedar 配对策略；旧注解/Plan 中的模式字符串同样拒绝。
Gateway 尚未对外开放，本次不提供旧数据迁移或滚动升级支持，不推断转换、不丢弃秘密
及 tombstone、不在恢复/加载中覆盖不可变快照。只更新标准资产、latest revision 或运行
Plan 不足。内部旧环境需先备份并在旧版本按生命周期撤销和清理，再显式登记新配对、
新 Policy/Scope；退役 fake 不可复活。回退先确认撤流，再使用配套旧二进制、addon 和完整
旧格式备份，不能沿用新数据。完整边界见
[网关设计 §5.1](V2_SECRET_GATEWAY_DESIGN_zh.md#51-responserewrite-的持久化兼容边界)。

主动 `disable` 先应用 nft delete 事务撤流，成功后停止 unit，两步均成功后才通过
`remove_except_ca` 删除运行目录中除 `ca-bundle.pem` 外的全部内容（包括 `status/`），
并保存 `enabled=false`；持久 key 与 canonical Policy/Scope assignment 保留。执行投影不保存
第二套授权规则。它持久保存 Scope owner/port/revoked fence、Binding 责任、完整实例身份和
`releasedCgroups` 释放来源记录。释放记录本身不能准入 Binding 或发布路由。
撤流失败立即返回，不停止 unit、不删文件、不修改期望 `enabled`；unit 停止失败也立即返回
并保留运行文件与期望 `enabled`，但引流已撤除，
须显式重试 disable。文件清理或状态保存失败均明确返回错误，须核查期望状态与清理责任并
重试，不能把任一错误当作完整关闭。成功关闭保留公开 CA 的原路径，避免已有配置悬空；
`/run` 在主机重启后仍会丢失，CA 不保证跨重启保留。恢复直连不会替换 fake，fake 仍不能用于
GitHub 鉴权；已有代理连接不保证无缝恢复，须重连。

本版本是可用性优先的有限 fail-open：nft 仅以 `meta nfproto ipv4` 匹配 canonical 有效且已
接管的 credential Binding 实例 TCP 80/443，同 Scope 多实例共享端口。没有 UDP/443 drop
或 filter chain。IPv6 与 HTTP/3/QUIC 不引流、不强制回退或拒绝，放行但不保护，fake 原样
发送，鉴权可能失败。
已进入 IPv4 代理的 HTTP(S) 仍执行原安全校验；HTTPS 全部执行 TLS MITM，无 fake 不等于
TLS 透传或不受影响，generation 未就绪仍拒绝。撤销失败的停止代理与删除整个运行目录
（`remove_all`）行为保持不变，不适用主动 disable 的 CA 保留规则，不能概括为所有故障都 fail-open。

显式指定 `agent-sec-daemon serve --enable-gateway` 时，原有 Gateway 装配路径在启动
Binding worker 前恢复 file Scope 删除屏障并同步执行
`GatewayService.recover()`，开放 UDS 请求前再执行 `PapService.recover_scopes()`；不设置
独立 gateway 恢复 Job。Apply claim 的 SQLite 事务核对 canonical Scope 仍为 `Active`，
防止删除中的 assignment 重新部署策略。网关构造读取投影失败时，先停止旧代理、撤流并
删除运行时快照，再返回错误；持久投影和凭据不删除，清理失败显式报告且不跳过其它清理。
网关构造或恢复失败单独记录错误；Active 凭据 Scope 恢复失败保留 `Active`，不转入删除，
不阻塞原有 file-policy daemon readiness。
当前 daemon 默认 `disable_gateway=true`，保留 file Scope 恢复但不装配 Gateway Runtime、
凭证登记及执行端口；相关请求明确不可用。该模式只检查本地职责：Gateway 状态目录、凭据目录、
运行目录存在或不可读取（包括符号链接），以及任意状态的凭证 Scope，均拒绝启动；不删除数据。
部署方须保证无外部代理或残留路由；此模式不会调用 systemd/nftables 证明宿主无残留。
凭据 Policy 的正常提交先持久化 Credential Store，尚未创建 Scope 的已登记凭据也由目录
检查拦截；仅保留 Policy 元数据不构成网关执行责任，新增凭据 Scope 仍须 Gateway 执行端口。
仅提供 `--enable-gateway` 作为启动开关，将该值设为 false，恢复原有
构造、恢复及失败清理路径。该启动参数不修改保存的 enabled 状态；数据面关闭时仍须
另行调用 `agent-sec-cli gateway enable`。未装配 Gateway 时，该运行时命令不可用。
已有 Gateway 状态的部署须在启动命令中添加 `--enable-gateway`；默认启动仍会拒绝，
但无需降级二进制即可恢复管理。systemd 通过 drop-in 清空再完整覆盖 `ExecStart`，保留
原有路径和参数并追加该选项，随后 daemon-reload、重启。
该默认值变更不迁移或清除已有职责。启用管理时，Gateway 恢复仍在 RPC ready 前同步完成；
此处不实现异步或运行时惰性初始化。
file Scope 恢复或 PAP 存储扫描失败仍阻止启动。
修复可恢复故障后由后台协调器继续下发和清理。
generation 在每次尝试前持久化且不复用；网关恢复、撤销或首次 enable 失败时停止 unit、
撤流并删除运行目录，保留 canonical intent。systemd `active` 不代表网关已加载，发布流程等待
`status/health.json` 的 loadedGeneration 等于当前 generation 后才更新引流。
unit 在启动前和停止后都删除 `status/health.json`，避免上一个进程的报告在新进程绑定监听端口前被当作已加载。
恢复重新读取 canonical Scope/Binding 与固定 Policy 快照，并核验 boot ID、PID namespace、
PID/start time 和执行 cgroup；不能仅凭保存的 PID 接管新进程。多实例共享 Scope fake；同
Scope 的重叠父子树复用已拥有的 cgroup，不迁移已受保护成员，非重叠实例仍独立。Binding
在接入未受保护成员前持久保存根路径及共享路径引用；重试只增加经过核验的引用，不丢弃
已有责任。保留跨 Scope 拒绝；先删父或先删子都不撤除其它 Binding 仍引用的路径，实例
退出只清理自身 Binding，不撤销共享 grant。

卸载 cgroup 的最后一个 Binding 引用时，只有该 Binding 的精确 Gateway 目标曾确认
`Present`，且核验过的存活根仍在原 cgroup，才持久记录该 cgroup 的 Scope、UID 和完整
`ProcessIdentity`（boot ID、PID namespace、PID 和 start time）。释放记录归于最后卸载
的 Binding 根，不回溯已卸载的共享引用。回收要求新 Binding 通过当前 canonical PAP 准入，
匹配记录的 Scope、UID 和完整实例身份，并在挂接及路由发布前核验 cgroup（含其子 cgroup）
的全部存活成员属于当前根进程树且通过 UID、group 和 cgroup 校验。

成员枚举发现先前树快照没有的存活实例时，最多重新抓树三次。先核对前一次枚举已捕获的
实例，再对快照遗漏的成员独立核对存活父进程链。只有父进程链确认成员位于根进程树外时，
才以 `GATEWAY_CANONICAL_BINDING_CONFLICT` 拒绝。父进程链无法确认或成员枚举耗尽重验
次数时，以可重试的 `GATEWAY_NOT_READY` 交回 Binding 协调器，当前尝试不发布该 cgroup
的路由。持久保存挂接责任时保留释放记录，即使替换投影后目录同步失败，重启仍会重新核验
未确认的回收。只要仍有 Binding 挂接引用该路径，其他 Binding 的卸载就保留该记录，
即使记录的根进程已移出原 cgroup 或退出。只有同 Scope、UID 和实例的有效 Binding 进入
`Ready`，且 canonical PAP 确认当前目标为 `Present` 后，才清理冗余释放记录，恢复路由仍须
通过正常挂接校验。

旧投影缺少 `releasedCgroups` 时按空记录读取，升级前遗留且无记录的 cgroup 不自动回收。
含该字段的投影不能直接交给旧二进制。回退前须按
[网关设计 §5.1](V2_SECRET_GATEWAY_DESIGN_zh.md#51-responserewrite-的持久化兼容边界)
确认撤流，使用配套的旧二进制及旧格式备份。

多个 Scope 可显式共用指定 fake；Scope 删除
关闭 admission、撤销本 Scope 授权，其他 Active Scope 仍有效；最后 Active Scope 删除
永久 tombstone，零实例 Scope 同样处理。恢复先全量核对 canonical 关联再恢复缓存，
不得因恢复顺序误退役。清理责任保留到完成。Policy Runtime 拥有单一 Scope 清理 worker，调用 `sweep_deleting_scopes()`，
在 Binding 清理完成后执行 Deleting Scope 的 final release，包括零实例 Scope；shutdown
等待其实际调用结束。网关等待不占用 Binding timer；file-only Scope 和 credential Scope
使用独立变更锁，混合 Scope 归 credential 域。空 Scope 也释放端口，
不删除 real、不停止 Agent。全局 key retirement 撤销所有 Scope 对该凭据的 fake。
await 后须重新验证 canonical 授权，过时操作不得恢复引流。

| ID | 必须验证 | 验证入口 |
|---|---|---|
| DPROC-GW-001 | 六个方法、旧 key.add/credentials 拒绝、共享 CA 查询、分发与权限；凭据 root 限制不改变普通 file 权限 | `asc-daemon-protocol/tests/pap_contract.rs` |
| DPROC-GW-002 | Scope 准备/删除、Binding 实例/后代身份、UID 查询、稳定 fake、generation、失败收敛、组隔离、目录权限。释放回收、两处 fork 交错、树快照遗漏及重验耗尽后的自动恢复、嵌套树外成员拒绝、身份/归属不符拒绝、未确认部署卸载不留记录、投影替换后同步失败的撤流与重启核验。拒绝无效投影并兼容旧投影 | [`asc-gateway-runtime/src/tests.rs`](../../v2/crates/asc-gateway-runtime/src/tests.rs) 及 [`tests/automatic.rs`](../../v2/crates/asc-gateway-runtime/src/tests/automatic.rs)，释放回收用例见下方映射 |
| DPROC-GW-003 | unit、drop-in 与静态文件 staging、安装/卸载边界 | `tests/v2/packaging/test_systemd.py` |
| DPROC-GW-004 | 真实 CLI Cedar Policy/Scope、startup-before-agent、discovery/systemd/nft；mock REST 注入 real、`true` 未压缩回显为 fake，`false` 与压缩 body 不保证 fake；Git clone/fetch/push；跨 Scope、配对幂等、共享 Scope/最后退役、opaque pair remove、生成/人工 fake 80% 校验、源文件删除后恢复与旧数据拒绝、多实例与重启稳定 fake、空 Scope 删除；域外/UDP 放行；daemon/proxy 重启；关闭仅保留 CA | `tests/v2/systemd/test_gateway.py`；显式 `ASC_GATEWAY_E2E_USER`，本机 `198.18.0.1`、临时 CA 与 dummy Token，不访问外网 |
| DPROC-GW-005 | 默认启动时通过认证 health、file Policy/Scope 可用、Gateway 方法与新凭据 Policy 不可用、正常退出；已有 Gateway 目录或悬空符号链接时非零退出、不开放 RPC 且保留原状态；同一份已有状态通过 `--enable-gateway` 恢复管理接口，不强制开启 disabled 代理 | `tests/v2/e2e/test_gateway_opt_out_e2e.py` |

DPROC-GW-002 的释放回收用例映射如下。

- `tests/automatic.rs` 中的 `live_process_rebinds_after_automatic_route_and_binding_are_withdrawn`
  验证撤流、卸载、重启与回收。`automatic_reclaim_recovers_when_children_fork_during_gather_or_final_verification`
  和 `automatic_reclaim_retries_when_forks_exhaust_resampling` 验证良性 fork 和协调器重试。
- 同模块的 `automatic_reclaim_rejects_nested_foreign_members_during_gather_or_final_verification`
  验证两处检查均拒绝嵌套树外成员。`released_cgroups_require_the_same_scope_uid_and_live_tree`
  验证拒绝跨 Scope、UID 不符、PID 复用、boot ID 或 PID namespace 不符、无记录 cgroup 和重挂成员。
- 同模块的 `detaching_an_unconfirmed_binding_does_not_record_a_release` 验证未确认部署不产生释放记录。
  `automatic_reclaim_retries_when_a_live_descendant_is_omitted_from_the_tree` 验证树快照遗漏的重试与收敛。
  `automatic_reclaim_recovers_a_valid_tree_after_a_post_rename_failure_and_other_detach` 和
  `automatic_reclaim_rechecks_members_after_a_post_rename_failure_and_other_detach` 验证替换投影后
  同步失败时撤流，根暂时移出 cgroup 后卸载另一 Binding 仍保留释放记录。重启后，合法进程树
  恢复路由，包含树外成员的进程树保持撤流。
- `tests.rs` 中的 `released_projection_rejects_root_uid_and_unsafe_paths` 验证投影加载拒绝 UID 0
  和不安全路径。`version_two_root_only_attachments_load_and_all_shared_paths_are_validated`
  验证旧投影缺少 `releasedCgroups` 时取空记录。

响应开关按 [网关设计 §6](V2_SECRET_GATEWAY_DESIGN_zh.md#6-交付与验证边界) 的内部 mock
矩阵验收，真实 GitHub/其他外部 API 不作为验收条件。源码、代理黑盒与最终安装制品需
分别验证；Gateway 尚未对外开放，本次不交付旧数据迁移，不能从源码检查或测试矩阵
推导最终安装验收通过或已发布支持。
默认启动 E2E 验证 Gateway 接口不可用且无 nft/runtime/凭据目录，不启用网关、不改变宿主网关状态。

## V2 sandbox 执行与授权接入（DPROC-SANDBOX-001）

`sandbox run --permissions <file> -- <command>` 是明确的本地执行入口：只消费调用方提供的
OS 权限和命令，不访问 daemon、不读取其数据库、不取得策略审批。它不是 daemon 故障时的 fallback。
其余命令继续遵循已有 daemon 所有权规则。上层应用需要授权时使用 `asc-pep-runtime`，
通过现有 client/UDS 调用 `authorization.evaluate/claim/report`；daemon 始终不执行目标命令。

daemon 默认启用授权，空策略集返回 DENY。独立授权配置文件已移除，决定接收期限固定为
60 秒。升级时移除启动命令及 systemd drop-in 中的 `--authorization-config` 参数，并将
必要环境约束迁移为 PAP 管理的 Cedar；不自动转换旧配置。daemon 与授权客户端须同步
升级到公共 PARC 请求结构。请求通过 context.agent.agentType 提供可选分类，Cosh Hook
使用 cosh。
本阶段不认证 Agent 身份/类型，不要求 UID 登记；类型只用于策略分类匹配。
内核 peer UID 仍用于 claim/report 的凭据归属校验，不参与策略主体选择。
每次 evaluate 从 PAP 单个事务读取全部当前策略，排除原生 JSON 与全裸 principal header 的
Cedar 源码，混合 header 整份报错。有效集摘要覆盖成员、revision、schema 与正文；缓存锁覆盖
读取及加载，版本未变才复用，完整候选成功才替换。创建、删除和资格变更在下一次请求刷新；
空集默认拒绝，读取或加载失败清空缓存。旧 baseline/task 配置不再读取，不自动把限制变成授权并集。
Scope/Binding 的选择、固定版本、部署和清理均不改变。
PEP 须在 expires_at 前接收决定；接收后的 ask 等待、安装和运行不再因该期限失败，
策略更新不撤回已接收的决定。MODIFY 在事实齐备时由 PDP 同次完成最终授权；缺事实才 DEFER。
AW 两步 Shell 审批需要配套的 sec-core Provider、CLI 和 daemon。daemon 按 peer UID 和 execution_id
唯一定位原决定，恢复时核对原始输入摘要。待审批名额用尽时，立即结束新增申请，原审批仍可恢复或到期回收。
前台授权请求只回收同一 UID 的过期 Shell 交接。后台定时任务负责所有 UID 的回收和回执重试。
详见[授权协议](DAEMON_PROTOCOL_V1_zh.md)。

`make build-sandbox` 生成静态 Linux helper，发布验证拒绝动态加载器或 DT_NEEDED。
严格模式要求具备 FD 挂载能力的非 setuid bubblewrap、user namespace；请求 noexec 时还需 mount_setattr。
缺少能力即拒绝，不回退旧权限模式。helper 安装约束并降权后启动目标，外层 supervisor
等待安装与退出，不接管宿主信号，不提供主动取消或目标运行超时；安装等待超过 30 秒则清理。
父进程退出或主目标结束时清理后代；宿主被外部终止时不保证回执。旧底层 CLI 接口保留原语义。

| 验收 | 可执行 fixture |
|---|---|
| 无 daemon 的纯 CLI、实际文件/网络/noexec 约束 | `tests/e2e/linux-sandbox/strict_cli.py`、`linux-sandbox/tests/suite/strict_runtime.rs` |
| TTY 输入、默认信号行为、父进程退出及后台子进程清理 | `v2/apps/asc-cli/tests/sandbox.rs`（`ASC_SANDBOX_INTEGRATION=1`） |
| Cosh Hook 授权、一次性交接、拒绝清理、越界写保护 | `tests/e2e/linux-sandbox/authorized_cli.py` 与原版 Cosh 的 `cosh_host.py` 端到端用例 |
| 真实授权、ask 后直行、版本更新、双存储回执 | `tests/e2e/linux-sandbox/authorized_cli.py` |
| Shell 审批交接、到期回收和回执重试 | `v2/crates/asc-daemon-core/src/authorization.rs` 和 `v2/crates/asc-daemon-handler/src/dispatcher.rs` |
| agentType 分类匹配、PAP 全集刷新、删除后空集 DENY | `tests/e2e/linux-sandbox/authorized_cli.py`；`v2/apps/asc-daemon/src/authorization.rs` |
| v3 通过 principal 自动发现进程、更新 Binding 并核验本轮 UID | `v2/crates/asc-pap/tests/automatic_scopes.rs` |
| 实际进程树文件保护、自动 Gateway 发布与撤回 | `tests/v2/e2e/test_agentsight_directory_read_live.py`、`v2/crates/asc-gateway-runtime/src/tests/automatic.rs` |
| 新请求策略不改写已有 Scope/Binding 快照 | `v2/crates/asc-pap/tests/pap_service.rs::request_policy_resolution_does_not_rewrite_existing_scope_or_binding` |

这些 fixture 不替代 RPM/systemd、多架构或完整 DPROC 安装验收。可执行命令由
`.github/workflows/ci.yaml` 维护。


### [TARGET V2][LOCAL IMPLEMENTATION] DPROC-SG-010 外置激活的进程入口

`externalActivation: {stateRoot, skillDirs}` 是 root-owned SkillSec 配置的显式 opt-in。
来源是 1–1024 个精确、相互独立的物理目录；不可与 SkillFS 绑定根重叠。daemon 启动时
验证外置根所有权、权限与来源隔离，并固定来源 dev/inode；来源加入有效 managed scope，
保留普通目录所有权隔离及锁后复核，不从 RPC 接受 stateRoot 或物理映射。配置缺席保留原路径；
严格旧 schema 拒绝新字段，不应携带该配置降级运行旧二进制。状态根由运维预先创建，
工作负载访问隔离与 SkillFS reader 权限仍由部署负责。

实际 CLI → UDS RPC → executor → 外置能力路径由
`tests/v2/external_activation_entry.py` 在隔离 Linux root 环境与真实只读 bind mount 上验收。
该测试同时调用未修改基线二进制，区分显式合成包更新阶段与后续保持包不变的激活阶段。
目前没有约定 SkillFS 外置 reload/provider 扩展，默认刷新保留 pending 并报告 Unsupported；
不能把 sec-core 发布完成或服务进程健康解释为双视图映射已安装。
