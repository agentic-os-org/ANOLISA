# 本地服务与客户端

[English](../../en/runtime/local-service.md)

[设计索引](../README.md) · [架构总览](../architecture.md)

`aw-service` 通过独立 Linux 进程和可复用的同步 Rust 客户端提供 Provider 执行
能力。一个服务持有一份不可变的 AW 配置快照，管理绑定和事件，并持久保存执行
元数据。`aw run` 客户端通过本次会话专用的原生 Hook 条目启动所选 Agent，
daemon 独立于前台 Agent。服务执行记录不能认证 Agent 已采用响应。

## 组件职责

| 组件 | 职责 |
| --- | --- |
| `aw-service::Server` | 私有端点、配置身份、绑定与事件生命周期、有界 RPC 和审计存储 |
| `aw-service::Client` | 使用调用方统一截止时间的版本化请求，不自动重试 |
| `aw-host` | Provider 发现、配置校验、准入及事件步骤的单次调用 |
| `aw-exec` | 子进程截止时间、输出限制、取消及进程组清理 |
| `aw-core::journal::FileJournal` | 持久预留和可验证的元数据记录链 |
| 原生 Adapter | 检查入口版本、归一化回调、保留原生调度并采用支持的效果，见 [Adapter 分发](../adapters/adapter-dispatch.md) |
| `launch_service` | 解析私有路径，核实已有配置版本或按需启动服务 |

服务将 `FileJournal` 作为存储复用，不执行 Core 计划，也不产生 Core 执行或采用
凭据。Provider 私有设置保留在 `spec.providers.<name>.config` 中，服务不内置
安全引擎规则。


接入循环同时监听两处服务 socket 和 owner 的 pidfd，按最近的确认、桥接有效期截止时间
安排等待，并保留原有 5 ms 外部取消检查上限。owner 检查复用 procfs 目录描述符，
继续核验实时 UID 和 PID namespace；pidfd 固定进程生命周期，免去每次重新打开、
解析 `/proc/<pid>/stat`。建立监听时重新核验原身份；pidfd 不可用时沿用原 procfs
检查。取消中的 owner 从监听集合移除，准备与清理继续排空，避免已退出进程的
可读描述符反复唤醒服务。注册重放记录只保存进程身份；准备阶段、活跃 owner 和
进行中的轮询持有监测描述符，清理在最后一个持有者结束后关闭描述符，重放记录
继续保留至本次服务退出。

## 端点

同一个 daemon 在私有状态目录发布两个 Unix socket。`aw.sock` 供管理端使用，处理实例
准备、策略更新、Service 停止、审计读取和 CLI 挂载请求。`io.sock` 供 Agent 与 SDK 使用，
提供协议发现、经对端核验的 SDK 登记与确认、任务 Scope 和语义回调。管理请求在语义端点
入口返回 `management_endpoint_required`，发现响应仅公布协议版本。运行清单和审计仍从
`aw.sock` 读取。

将 `aw.sock` 和服务状态目录保留在管理环境中。`aw.sock` 是完全受信的管理凭据，
能访问状态目录的同 UID 进程共享这一信任。只有部署仅暴露 `io.sock` 而不暴露 `aw.sock`
（例如应用使用独立文件系统命名空间）时，两个端点才构成不同的信任边界。
Service 读取 Unix 同 UID 对端凭据并固定进程代次。SDK 回调和任务请求由
所属进程直接发送，原生 Hook 传输及 native factory 的就绪/释放按已记录的进程祖先关系核验。SDK 登记使用服务准入的
配置快照。若语义端点的 SDK 登记请求携带配置，字节须与 daemon 启动快照一致。
SDK 消息格式沿用 `aw-service/v1alpha7`。
异常关停后，在原私有状态目录重启服务以重新打开审计日志。

## 本地协议

[wire.rs](../../../../crates/aw-service/src/wire.rs) 定义实验性协议
`aw-service/v1alpha7`。第 6 版 daemon 缺少调用生产者登记和回收，连接发现阶段即拒绝。
第 5 版 task-scope daemon 缺少 `unbind` 的完整原生请求空闲检查，
连接发现阶段即拒绝。该协议与 Provider 的 stdio 协议 `aw-provider/v1alpha2` 分开。
每条连接承载一个带长度前缀的 JSON 请求及一个响应。每帧上限为 9 MiB。
解码器允许每帧最多嵌套 40 层，最多包含 1,638,402 个 JSON 值。
每个标量、数组和对象各计一个值，根节点也计入总数。每帧的预算由三部分组成。

- 1 MiB 原生输入占用 1,048,577 个值，每个字节各计一个值，数组本身也计一个值。
- 归一化事件单独受 1 MiB 限制。计入 JSON 语法后，每增加一个值平均至少需要
  2 字节，因此为事件预留 1,048,576 / 2 + 1 = 524,289 个值。
- RPC 信封、环境和诊断信息另有 65,536 个值的余量。

请求包含 `api_version`、`identity`、`deadline_ns` 和 `operation`。
`Client::connect_with_status` 同时返回经过认证的发现状态与保留身份的客户端。
服务复用直接核对该响应中的 revision、PID 与审计健康状态，省去第二次 Status RPC。
该状态仅代表发现时刻，后续调用继续校验保留的身份。

首次 `status` 请求可以不提供身份，后续请求必须匹配本次服务启动生成的 generation
和原始配置字节的 SHA-256 revision。即使文件没有变化，重启也会使旧客户端与句柄
失效。修改文件不会热更新正在运行的服务。

`Client::connect` 用于发现未知服务的身份。回调传输已有服务签发的绑定时，使用
`Client::from_identity` 保留该身份，省去额外的 Status 交互。构造过程不执行 I/O；
每次操作仍校验 Unix peer、协议、generation、配置和期限。绑定失效时直接失败，
不会重新发现或自动重试。

公共 JavaScript 和 Python Scope 通过一次 `aw scope --action activate` 子进程调用，
完成原生路由安装确认、启用调用和取得监视版本。服务操作保持原有顺序，共享 CLI
的五秒期限。原生 owner 在激活前后检查接点，失败时关闭子 Scope，确认后响应丢失
也沿用此清理流程。既有独立 Scope 操作继续保留。

| `operation.method` | 信封以外的输入 | 结果 |
| --- | --- | --- |
| `status` | 无 | PID、`semantic_endpoint`、资源数量、审计健康状态及尚未验证的采用状态 |
| `bind` | `target`、可信 `capabilities`、绝对 `cwd`、完整 `environment` | 服务签发的 `instance_id`、身份和准备阶段 `audit_key` |
| `own_instance` | `instance_id`、launcher `pid` | 不可变进程归属和审计 key |
| `open_scope` | 根 `parent_id`、launcher 自身或其后代 worker `pid`、绝对 `cwd`、完整 `environment` | 继承根策略、独立完成准入的任务 binding |
| `acknowledge_scope` | 任务 `instance_id` | 准备完成五秒内确认句柄交接，再允许回调 |
| `unbind` | `instance_id` | 在全部事件关闭后释放绑定 |
| `release_instance` | `instance_id` | 取消并等待本实例清理，再释放绑定，不停止共享服务 |
| `open_event` | `instance_id`、归一化 `event`、tool.after 的可选 `result_status` | 事件 ID、实例 ID 和已准入步骤 ID |
| `enable_submissions` | `instance_id`，首个输入声明之前 | 启用递增输入轮次，关闭后回收明细 |
| `close_input_event` | `instance_id`、`session_id`、`turn_id` | 取消并排空输入事件；顺序协议绑定回收关联明细 |
| `open_hook_event` | `instance_id`、归一化 `event`、原始 `native_input` 字节 | 共享原生事件句柄，后续回调沿用原截止时间 |
| `close_hook_event` | `instance_id`、事件名 `event`、`session_id`、归一化 `call_id` | 取消关联并等待其活跃事件清理后返回 `{"closed": true}`，阻止后续打开 |
| `invoke_step` | `event_id`、`instance_id`、`step_id`、可选 `native_environment` | 结构化候选效果、显式原生字节/状态或执行失败，以及调用元数据 |
| `close_event` | `event_id`、`instance_id` | 取消未完成工作、等待子进程回收并确认关闭 |
| `start_observation` | `instance_id` | 启动一个可选实例观测，进行有界来源兼容探测 |
| `observe_hook_event` | `instance_id`、归一化 `event`、原始 `native_input` | 核对纯回调并排队有界证据，不分发动作 |
| `report_run` | `instance_id`、类型化 `outcome` | 记录 launcher 实际报告的 started/exited/failed 状态 |
| `freeze_context` | `event_id`、`instance_id`、原始 `candidate_revision` | 一个不可变有界证据上下文，不执行步骤 |
| `audit` | 准备阶段或事件的 `key` | 已验证的持久记录信封和 `terminal` 标志 |
| `stop` | 无 | 确认收到停止请求；进程退出才表示清理完成 |

普通工具完成事件通过 `open_event` 操作层的类型化 `result_status`，或已有的
`event.tool.result_projection.status` 上报状态。服务校验上报状态与可识别原生完成
回调的一致性，并在确认打开前持久化 ExecutionEvent。使用操作层字段时须具备有效的
公共元数据。仅使用投影的请求在缺少公共元数据时仍可执行 Provider，并记录审计缺口。
完整输入要求和可运行示例见[完成事件审计](../../../../../../docs/developer-guide/zh/aw/reference/cli.md#普通-rpc-完成事件审计)。

提交事件在实例内按 `(input.submit, session_id, turn_id)` 关联，与工具调用账本独立。
事件包含 `input.text`，不带 `tool`。同轮步骤回调保留首次输入、原生字节和截止时间；
文本或身份变化会被拒绝。完成、关闭及打开失败的声明保留到实例释放，上限为 1,024。
普通 QwenPaw scope 随 reply 结束，Qoder scope 随 Query 关闭释放。

`close_input_event` 接收 `instance_id`、`session_id`、`turn_id`，复用工具事件的取消与
清理链路；取消可先于打开生效，并阻止同轮重开。实例释放会取消未完成提交，等待
Provider 进程退出。元数据审计保存会话、轮次和处置，不保存用户文本。

常驻 Claude SDK 和 Pi 在首个输入声明前显式调用 `enable_submissions`，启用独立的
输入高水位；工具调用序号保持独立。此时 `turn_id` 为从 `1` 开始、每次加一的规范
十进制字符串，在同一绑定的所有会话间连续分配。Producer 完成本地投影和编码校验后
才分配序号，并在拒绝、Provider 故障和取消时同样确认 `close_input_event`。
关闭先取消并排空事件，再删除 lease 和活动身份，仅保留高水位。

同时活动输入上限为 1,024，已完成输入不占累计配额。不同活动轮次可乱序关闭；
同轮多个步骤复用原始会话、字节和截止时间。关闭先于打开时会领取下一个序号并阻止
迟到回调。已退休序号、会话变化、跳号和从旧输入声明切换协议都会被拒绝。
容量不足会消耗序号，但不准入事件。已有 UUID 消费者（包括前台 Claude SDK）继续
遵守旧上限，直到采用显式协议。后续输入 Adapter 可直接复用这些服务操作，无需
引入工具注册或新增 scope。

事件句柄包含原始 `candidate_revision`。显式 `freeze_context` 只使用配置来源和
经原生回调核对的身份，保留原始 deadline，Journal 只写元数据。详见
[可信证据与有界上下文](evidence-context.md)。升级 v1alpha3 时，client、callback
二进制和自己管理的 daemon 须一起更新。


`bind` 对结构化 Provider 实际执行 `describe` 和 `validate_config`，显式原生
命令不执行该握手。能力证据来自可信的同用户
调用方，不能来自 Provider 的自述。准备阶段固定绑定的工作目录、显式环境和配置
命令。Qoder 启动器将 `QODER_PROJECT_DIR` 和 `CLAUDE_PROJECT_DIR` 固定为该已核实的目录，
保持命令兼容性，并根据启动快照还原 Qoder 的来源、版本及站点元数据。不会把任意回调环境
或原生 Hook 条目的 `env` 复制到 Provider 上下文，后续请求也不能修改。准备失败时，响应可能包含 `audit_key` 而没有成功绑定；
Rust 客户端通过 `Error::Attempt` 暴露该记录键。

环境变量全部为 UTF-8 时，仍使用 JSON 字符串映射；否则使用 `[key_bytes, value_bytes]`
键值对数组，其中键和值均为字节数组。Linux 环境字节在 Agent、原生 Hook 和 Provider
执行中保持不变。空键、重复键、NUL 字节及键中的 `=` 会被拒绝。

绑定准备期间，连接关闭、服务停止或期限到达都会取消 Provider 工作，并在清理后释放
绑定槽位；绑定响应写入失败也会释放刚创建的实例。`aw run` 等待该响应时会响应终止
信号；可复用客户端提供 `call_cancellable`，供调用方传入自己的取消标志。
准备阶段已经产生的副作用不回滚。

绑定、任务 Scope 和策略准备线程结束时，通过私有 socket pair 唤醒连接监视线程，
失败也采用相同通知。一次 poll 同时观察客户端断连，并保留服务停止与期限检查的
时间上限；已完成的工作可以立即返回，无需等到下一次取消轮询。

原生命令可通过 `invoke_step.native_environment` 传入完整回调环境，使用相同的字节保留
编码替换绑定环境，
不做合并；省略时沿用绑定环境。结构化 Provider 忽略该字段。快照最多 4096 项、
1 MiB，拒绝非法键和 NUL，不进入事件输入、关联摘要或审计。非法快照会占用步骤
执行权并返回明确执行故障，不延长事件期限。这是 RPC 字段，不是新增 `aw.yaml` 配置。

当前服务准入结构化 `tool.before` 的 `observe`/`block`、`tool.after` 的 `observe`，
以及这两个工具点位的显式原生步骤。
启用尚不支持的事件、结构化 `ask`、输入替换、最终检查或更强执行保证会被拒绝。成功响应
中的空效果列表不增加限制，也不授予原生权限。成功的策略阻断与调用失败后
`failure_action` 为 `block` 是两种不同结果。

本地协议 v1alpha2 在 status 发现阶段拒绝 v1alpha1 daemon，不会继续绑定或回调。
升级前先退出旧会话并用旧版命令停止服务，再一起更新 CLI 和 daemon；不得替换仍在
使用的 socket。该版本隔离了回调环境的线协议变更，配置和 Provider 协议保持不变。

## 常驻宿主与任务 scope

`own_instance` 固定同用户 launcher 的 PID、启动时刻和 PID namespace。
`open_scope` 继承根 binding 已准入的 target、能力与配置，再以任务自己的 cwd 和完整
环境重新进行 Provider 准备。嵌套 scope 和受限 reloadable 根被拒绝。已有根观测保留
运行元数据，每个完成确认的任务独立持有观测状态。普通 resident Qoder SDK/QwenPaw
根可启用空闲更新；完整任务占用和不可变子快照遵循[策略更新合同](policy-reload.md#普通-resident-任务快照)。
worker 可以是 launcher 自身或其后代；fork worker 在 fork 后创建独立 scope。
进程身份用于同用户信任边界内的生命周期核对。

新任务在 `acknowledge_scope` 前拒绝回调。调用方收到句柄后先纳入清理保护，再在准备
完成后的五秒内确认。响应丢失时即使 worker 继续存活，预留也会过期回收；过期或重复
确认均被拒绝，回调不能延长交接时间。
确认在窗口内持有准入锁提交状态，再写入成功审计；持久化完成前回调继续等待锁。
慢审计不能把已提交的确认改判为过期。审计失败则取消任务、拒绝回调，并由维护循环回收。

每个任务独立持有事件、重放阻断记录和 Provider 上下文。根关闭先取消全部子任务工作，
再逐个等待清理，同时取消准备中的 scope；并发关闭按 binding 串行完成。
关闭中的根拒绝新任务。连接断开取消准备，成功响应无法送达则释放预留。
维护循环回收 launcher / worker 已退出的 scope，并核对启动时刻以拒绝 PID 复用。
排队步骤在前序完成后及审计写入后重新核对两级 owner，再调用 Provider。
等待清理超时后，绑定保持 `draining` 状态。维护循环继续进行有界回收。

审批通知持有实例引用，直到最后一次审计写入尝试结束。
执行器无法确认进程组清理时，通知工作线程停止所属实例的新准入，并在共享引用中记录未确认结果。
最后一个工作线程释放引用后，回收流程先检查清理结果，再移除绑定。
清理未确认时，释放实例或父注册均返回 `instance_cleanup_unconfirmed`。
维护循环在本代 Service 内停止重试这些绑定，继续处理其他实例。
Service 不会复用旧 PID 或重发通知。重启后绑定名额释放，应用须重新注册。重启本身无法证明旧进程组已清理。

并发预算通过 spec.daemon.limits 配置：默认 64 个 binding（含根）、128 个事件槽位、
64 个 Provider call、128 条连接、每 binding 256 个活动 invocation，各字段范围为 1..4096。
status 展示用量、峰值和拒绝原因。准备中、空闲和排空中的 binding 都占容量。
事件在步骤被领取前过期时，只保留该步骤的失败回复和原策略错误动作，释放 worker、事件正文及额外的 Host 引用。
活动事件与保留的过期句柄共享事件槽位上限；status 通过 `resources.usage.event_slots` 和
`resources.usage.expired_events` 展示占用。每个步骤的失败回复只能领取一次。
显式 `close_event` 或 unbind 回收句柄；原生事件在全部失败回复被领取或原生关联关闭后也会回收。
终结审计记录 `expired` 及保留步骤的错误动作。过期句柄不计入策略空闲更新的活动工作量。
已关闭或未知句柄继续返回 `unknown_event`。
Pi/Claude 常驻生产接点与普通 Qoder SDK 生产接点按严格递增序号登记 invocation。
每个普通 Qoder Query 持有一个已确认的子 scope；原生命令队列和原始回调排空后才回收
invocation 并释放 scope。协议启用和旧事件准入共享同一把锁，
接纳过旧模式工作的 binding 在其结束后也不能切换协议。FinishInvocation 拒绝新 open、排空
worker，并针对迟到 close 原子回收身份与两阶段关联。未知/已回收 callback 被拒绝，
高水位拒绝旧注册，慢调用保持活动。
此类 binding 没有累计关联配额；旧模式保留 1,024 个关联边界。
模型身份和回调排空见[长期会话](../adapters/resident-sdk.md)。[审计保留策略](#审计保留策略)与 SDK 会话历史相互独立。
磁盘或审计故障会停止准入。服务仍须校验服务代次和 owner。

升级时先排空旧会话并停止旧 daemon，再同时更新 CLI 和 daemon 到
`aw-service/v1alpha7`。配置与 Provider 协议版本保留。回退遵循相同的排空、停止流程。

### 持续接管有效性

JS/Python 共用消费者在任务确认和 invocation 准入后启动 `watch_scope`。
`check_scope` 将原 worker PID、不可变策略 revision 绑定到已有任务 owner，
外层 binding 固定服务与任务代次。覆盖内登记和 Hook 派发重新检查有效性。
Qoder 核对已安装的生产、控制派发和传输函数；QwenPaw 核对已有 middleware、
parser 和 Toolkit 派发接点。

空闲检查在上次检查完成两秒后运行，每次 CLI 调用限时六秒。连续十五秒未成功检查时，
服务拒绝该 scope 的执行，即使 worker 仍然存活。接点失败或策略代次不匹配会永久
阻断该 scope，重新连接不能恢复它。这些检查保留声明的覆盖边界：AW 范围外原生
能力继续沿用自身授权行为。

故障取消活动 Provider 工作，同时保留存活任务的归属，直到原生回调、工作和凭据
完成清理。已登记 invocation 仍可回收；独立兄弟 scope 分别保持自身有效性。
并发关闭等待同一次清理，迟到的 open 响应被关闭且不再确认。
恢复需先完成清理，再创建新 scope，有副作用的调用不会自动重放。

`status.instances[].scope_validity` 分别报告 `native_alive` 和 `covered_bridge`，
后者取值为 `pending`、`ready`、`failed`、`unavailable`、`unmonitored`。
`inspect.service.resident_scopes` 汇总任务数量；旧服务未提供的数据为 `null`。
启动 `ready` 不能证明持续有效。新消费者在任务准入时拒绝不支持 watch 操作的服务；
升级需排空现有任务，再统一更新 CLI、Adapter 和服务。

## 共享事件生命周期

Adapter 只打开一次事件，再按原生框架要求的顺序和并发方式发送各个 `invoke_step`
请求。客户端克隆可以并发调用不同步骤。服务不重新执行失败步骤；Qoder 含最终替换的
after 事件在服务内部按 AW 配置顺序执行，其他调度仍由 Adapter 和原生框架决定。
一个步骤在同一事件中只能尝试一次。

Adapter 必须在属于同一原生事件的回调之间传递返回的句柄。原生 session 或 tool-call
ID 是关联数据，不能证明两个回调属于同一个服务事件。`open_hook_event` 在已准备
实例内按非空 session/tool-call ID 和事件名关联，后续打开要求归一化事件与原始字节
均一致。Hermes 配有最后一个 after 替换步骤时，完成观察与原生结果转换阶段只对
`hook_event_name` 和观察阶段独有的 `extra.middleware_trace` 做比较归一化；工具输入、
结果及其他字段仍参与绑定，原生命令仍收到第一回调的原始字节。两个阶段复用同一预算
和步骤单次执行声明。已关闭事件和失败打开的声明保留到实例释放，不能借此重新获得预算。为每个
步骤打开独立事件不符合共享事件调度。当前每个实例最多关联 1,024 个事件。

`close_hook_event` 以所属 `instance_id`、`event`（`tool.before` 或 `tool.after`）、
非空 `session_id` 和非空 `call_id`（归一化 `tool.call_id`，AgentScope 使用调用级
invocation ID）标识关联，不需要事件句柄或输入快照。它在实例的 lease 锁内与打开操作
串行化，即使事件尚未打开也登记取消声明，后续打开该关联会被 `native_event_closed`
拒绝；重复关闭具有幂等性。事件存在时，取消活跃 Provider 工作并等待清理和 registry
移除后才返回 `{"closed": true}`。该操作不创建事件、不执行步骤，也不刷新预算。
取消声明计入同一个关联数量上限，并保留到实例释放。清理受调用方 RPC 截止时间约束；
未能及时完成清理会返回 `event_close_timeout`，同时保留取消声明，防止事件重新打开。

OpenClaw 的 after 身份使用固定宿主的大小写/别名策略名；before 输入及原生载荷中的
原始名称保持不变。在 middleware 压缩后，再执行原生完成观察。私有回调帧将两个阶段绑定到
同一份 middleware 原始快照；完成元数据和原生脱敏结果作为独立观察视图。第一个完成
视图会被固定，后续元数据变化被拒绝。Host 切换视图不能改变身份或输入、续期或重置
步骤声明。私有字段不传给 Provider 或原生命令，原生命令收到完成载荷的精确序列化字节。
其他 Adapter 继续遵循既有原始字节合同。

Qoder Adapter 在同一 matcher 组内为每个 AW 步骤登记独立回调。Qoder 保留原生并行
或显式配置的 sequential 策略。after 替换不强制设置原生 sequential，以免串行化外部
Hook。并发到达的 AW after 调用在服务内部等待
此前 AW 步骤完成，包括已报告的失败；等待计入同一截止时间。各回调保留独立原生输出和状态。
即使 Qoder 没有调用剩余回调，未完成事件仍会过期。
当前原生输入不可变：顺序命令返回
`updatedInput` 后，下一回调 stdin 可能变化，因此被判为关联不匹配，并按该步骤的
`on_error` 处理。支持重写链需要在共享截止时间下另行定义逐步骤输入快照合同；
转交原始输出不代表已支持这种组合或跨框架审批。

Linux `CLOCK_MONOTONIC` 截止时间覆盖连接建立和消息传输，一次调用的剩余时间
最多为 60 秒。初始请求读取只在一秒内没有任何收到进度时才丢弃连接，不会因
单纯缓慢而丢弃；合法帧的活跃发送方可以用满这 60 秒上限。`open_event` 将请求截止时间和配置事件预算中的较早值固定为事件
截止时间，后续步骤请求不能延长它。若某次 `invoke_step` 使用更短的 RPC 截止时间，
服务等待响应超时会取消整个共享事件，执行器随后完成所属进程清理。关闭事件会取消未完成工作，等待其 Provider
子进程回收，并写入终结记录后才确认完成。过期也会关闭无人管理的事件。调用方
必须在原生工具执行前收齐所需步骤结果。

每个事件 worker 持有 Host 引用和取消状态，在自身栈上借用一个 `aw_host::Event`，
通过有界通道将请求交给 scoped worker。共享期限和调用声明保留在这一个 Event 中，
注册表无需同时存放所有者与借用它的 Event，也不需要自引用结构。

并发限制通过 spec.daemon.limits 配置，默认值和用量见上文。每个 binding 跨事件合计最多 64 个配置步骤。
全部活动连接（含控制 RPC）占用共享连接额度。服务为控制和清理操作额外预留 16 个工作线程。
`io.sock` 最多可使用其中 8 个，仍在读取首帧的线程也计入上限。
普通请求达到连接上限时，语义客户端仍可查询状态和关闭事件。
即使慢速语义连接占满这些槽位，仍有至少 8 个工作线程专供 `aw.sock` 使用。
解码后，服务只允许控制和清理操作超出共享连接额度。
过载明确失败，不隐式重试或重新开执行预算。

## 审计与结果不确定的调用

Provider 准备或事件执行前先做持久预留。每个步骤在调用前写入开始记录，在向
调用方返回效果前写入完成记录。审计写入失败时不能返回成功效果，服务也会停止
继续处理。

记录包含配置和 generation 身份、绑定与实例 ID、选定的原生关联字段、步骤、
Provider 和请求 ID、时长、字节数以及执行状态。不记录工具输入或结果、私有配置、
原始 stdout/stderr，也不将 Provider 诊断与效果原因文本写入 Journal。

准备记录键由 `bind` 返回，已记录的失败通过 `Error::Attempt` 返回。事件 ID
同时也是审计键。`audit` 验证存储链，单次查询文件限制为 1 MiB。`terminal: false`
表示尚无终结记录，可能仍在运行，也可能曾被中断；仅凭这个值不能判断进程崩溃。
事件关闭不证明原生 Agent 已采用效果或执行工具。

传输中断或客户端截止时间耗尽，可能使调用方无法确认执行结果。不能因此重试步骤
或推断获得许可，应查询审计记录。新启动的服务可以读取旧 generation 的记录，
但不能恢复其事件、复用旧句柄或重放执行。Journal 摘要用于发现损坏，不能阻止
同一用户改写存储。

### 审计保留策略

`aw-service` 用一个队列保留最近释放的 4,096 条普通审计链和观察审计链。
服务持有日志锁时，按释放顺序将符合条件的链加入队列，并删除超出上限的最旧链及对应的 shadow 记录。
尚未释放的活跃链不入队。生命周期回执文件用于幂等去重，对应的键也不入队。

日志中没有保存释放时间。服务重启时，仅用通过校验且已闭合的普通链和观察链重建队列，并按相同上限清理。
服务按文件修改时间排序，时间相同时按链键排序。
恢复时跳过生命周期回执、未闭合的链以及无法识别或校验失败的记录。
对游标的影响见[公共审计增量读取](audit-export.md)。

## 端点、关闭与重启

前台 CLI 要求绝对 `--state-dir`，已存在的父目录必须属于当前用户，且组和其他用户不可写。服务以 0700
创建状态目录，或要求已有目录具备这一权限；在这些边界拒绝符号链接，不擅自修改
权限。socket 为权限 0600 的 `aw.sock`。排他的 `service.lock` 和 Unix 对端同 UID
校验约束服务所有权及本地访问。这是可信的同用户边界，不是 sandbox，也不隔离
同一用户的其他进程。

显式 `spec.daemon.state_dir` 和 `spec.daemon.endpoint` 必须匹配选定目录与
socket。`auto` 将路径选择交给启动方，`aw service serve` 仍要求 `--state-dir`。
`aw run` 实现按需启动，`external` 要求已有服务。两个路径均为 `auto` 时，启动器
选择 `$XDG_RUNTIME_DIR/aw/<revision-prefix>`；未设置运行目录变量时使用
`/tmp/aw-UID/<revision-prefix>`。显式提供的运行目录必须已存在、属于当前用户并
具备私有权限。路径为适应 Unix socket 长度使用版本前缀，复用仍校验完整配置版本。

Service 启动文档校验一次，资源限额和证据源初始化共用该不可变配置。
证据校验与公开审计投影共用进程内编译的契约 Registry。新 binding 和策略更新
仍分别校验自身文档并完成 Provider 准入，不缓存就绪状态或策略判定。

创建或刷新连接记录时，CLI 在调用方的剩余预算内等待配置路径锁，持锁读取记录、
选择或启动服务并写回新身份。直接重启或独立运行的服务子进程可能在持有 `service.lock`
期间暂时移除 `aw.sock`。切换到其他端点前，CLI 先取得原服务的既有锁，复查 socket
仍然缺失，并持锁至切换完成。等待 SDK 发现或执行 Agent 前会释放两把锁。

启动阶段持有状态目录专属的私有锁，并写入不可变配置快照。新服务使用独立 session、
空 stdin/stdout 和私有 stderr 日志。已有服务通过身份及审计健康检查后才复用；
连接被拒且启动器能取得既有服务锁时，可启动新子进程执行恢复。启动失败只清理本次创建的子进程。不安装 supervisor。
`status`、`stop` 可通过 `--config FILE` 使用同一解析器，也可使用显式 socket。

前台启动器拥有自己生成的配置和绑定文件。Agent 退出后调用 `release_instance`，
取消并等待本实例清理，移除自身文件，其他实例与 daemon 继续运行。释放超时会让
实例保持清理状态并拒绝新事件；后续 release 可完成清理，不重新执行事件。

`Server` 不安装信号处理器，由接入方提供取消标志。`aw service serve` CLI 处理
SIGINT/SIGTERM，取消活跃工作并等待连接和事件 worker。成功的 `stop` 响应仅确认
收到请求，必须等待前台进程退出才能认定关闭完成。执行器清理和文件系统同步不
提供硬实时保证。

正常关闭会删除服务创建的 socket 并保留 `service.lock` 和 `journal/`。
强制退出后，直接启动和按需启动均可恢复 `aw.sock` 和 `io.sock`。服务须取得既有锁文件的
排他 flock，该文件须为当前用户所有、权限 0600 且只有一个硬链接的普通文件。每个已存在的端点
须为拒绝连接、当前用户所有且权限 0600 的 Unix socket。恢复后产生新的服务身份，
服务按[审计保留策略](#审计保留策略)清理日志，中断事件维持未完成状态。

## 源码入口

- [用户命令与本地演示](../../../../../../docs/developer-guide/zh/aw/local-service.md)
- [公共 API](../../../../crates/aw-service/src/lib.rs)、
  [Client](../../../../crates/aw-service/src/client.rs) 和
  [Server](../../../../crates/aw-service/src/server.rs)
- [Runtime](../../../../crates/aw-service/src/runtime.rs) 与
  [审计元数据](../../../../crates/aw-service/src/audit.rs)
- [开发检查](../../../../CONTRIBUTING_zh.md#构建与检查)

## 布尔命令投影

自定义 Hook 缺省使用 `aw-hook/v1alpha1`，步骤的 `operation: invoke` 可省略。
Host 本地校验准入，在事件发生时直接执行配置命令，不启动发现或私有配置校验
进程。Host 仅为显式设置 `reply: decision` 的命令启用[扩展回复](../../../../../../docs/developer-guide/zh/aw/configuration.md#命令-hook-回复)。
默认命令只返回一个 JSON 布尔值，true 时 Host 投影步骤的全部 effects 和可选
reason code，false 不请求效果，保留关联、共享预算、一次调用声明和普通执行器
立即清理进程组的规则。默认格式的 stdout 上限为 32 字节。此格式下，非零退出、输入未完整交付、
超时、输出超限及非法布尔值仍是调用故障。配置生成器现在输出此形式，已有显式
版本化的结构化和原生 Provider 行为不变。

CLI 组合入口在 core 制品内仍提供 `aw policy`，作为内置 stdio Provider 桥接。
命令读取标准化事件并返回一个 JSON 布尔值，私有配置声明命中后的
`observe`/`block` effect，服务不内置安全引擎或业务规则。桥接实现现有三个
Provider 方法并回显关联 invoke 的摘要。这些字段保留在 `aw-provider/v1alpha2`
中，不暴露给用户命令。摘要绑定内容，不认证 Provider 身份。

命令复用 `aw-exec` 的字面 argv、固定工作目录、Host 选定环境、限制和自有进程
清理。命令预算包含桥接输入解析，共享传入的调用预算。方法失败仍是结构化
Provider 错误，由步骤 `on_error` 处理。两个握手方法均不执行命令。
launcher/adapter 的采用语义不变；零 Provider 启动仍绑定共享服务，
没有工具策略步骤或每次工具调用的 AW 记录。

结构化传输失败时，Host 使用 `aw-exec::run_cooperative` 发送 SIGTERM，给予
250 ms 后强制清理进程组，再使用原有独立的一秒校验预算。桥接将 CLI 的停止
信号标志传给普通 `aw-exec::run`，取消时立即停止用户命令进程组，包括忽略
SIGTERM 的后代。原生命令和成功交换仍立即清理。调用方遭意外 SIGKILL，以及
后代逃离进程组，仍受执行器已声明的限制约束。

实例观测由 `start_observation` 开启；有来源配置时 `aw run` 自动调用。
`started` 携带 `pid`，`exited` 的 `code` 与 `signal` 恰有一个非空，`failed` 表示
启动/原生就绪失败，不携带原始诊断正文。status 返回有界观测元数据。释放时等待
观测 worker 并返回最终元数据，持久运行链使用独立审计 key，参见[证据生命周期](evidence-context.md#自动运行观测)。

## 显式实例策略更新

支持更新的 resident 和受限 reloadable `aw run` 实例共用 `EnableReload`、
`AssociateProcess`、`BridgeLifecycle` 和 `UpdatePolicy`。resident 子任务使用不可变
`ScopePolicy` 快照，受限桥接使用 `HookPlan`。服务身份保持启动摘要，
`expected_revision` 指定实例 Host 的当前版本。原生请求入口与最终更新检查共用实例注册
准入门，候选 Host 准备不持有该门。busy 更新不排队、不等工具排空，也不在返回后激活。
受限桥接跨版本保留已完成事件关联声明；resident scope 保留现有回收及已退休身份保护。
证据来自所属 Host 快照。

[策略热更新设计](policy-reload.md) 说明生命周期、进程关联、固定入口、人工验收及
后续 attach/steer 范围。

根 binding 可在创建任务 scope 前启动 observation；已有 scope 后不再启动新的根观测。
任务确认完成所有权与策略检查后，启动该任务配置的观测；关闭时排空读取并释放来源关联
声明。初始化失败会取消已确认的 scope，由维护流程回收。来源身份和覆盖范围遵守既有
Adapter 合同。

`unbind` 对 reloadable 实例在同一准入锁下检查完整请求/工具空闲状态并关闭准入；
忙碌时返回 `busy`。`release_instance` 仍是取消并回收的内部清理操作，不能替代 detach 的空闲检查。

## 独立登记

`Operation::Registration` 提供经过身份核验的登记、查询、Ready 与释放，业务保留进程所有权。类型定义在 `wire/registration.rs`，事务由 `runtime/registration.rs` 协调。稳定 CLI 信封和接入顺序以[独立实例合同](../../../../../../docs/developer-guide/zh/aw/deployment/independent-instances.md)为准。

请求 key 绑定业务 PID/启动身份与客户端 request ID。Service 核验直接 owner 或直接 CLI 子进程的 Unix peer，保存完整登记输入的摘要。同一 key 下 target、能力、cwd、环境或候选配置变化均为冲突。新 key 与 `Bind` 共用 `bind_id` 准备：Core preflight、Host discovery、Core admission 和 Host 构造消费同一份准备证据与资源。配置摘要相同不会跨实例共享准备资源；普通 Adapter 路由投影在 Provider 发现前检查接线约束。可选 `config` 提交完整配置文本，按 daemon 启动配置的策略更新范围校验，决定新实例的 Host 版本；binding 保留原服务身份。省略时使用 daemon 启动配置。

准备期间预留及其 owner 已可见，取消、owner 退出和连接丢失传递至准备取消标记。准备成功开启 30 秒原生确认窗口；响应送达不改变 Ready 状态或释放预留，响应写入失败仍保留可查询记录。Ready 在实例/owner 锁内校验准确的不可变策略 revision，持久写入生命周期记录后提交。重复登记或 Ready 不会续期；审计失败保持准入关闭，并沿用 daemon 的故障终止语义。

`Register` 创建普通工厂根实例，Ready 后接受任务 Scope，Hook 执行须经过子 Scope。
worker 必须属于 owner 进程树；Service 对既有实例操作核验准确的 worker 或其直接 CLI
子进程，包括旧 RPC 路径。每个任务在原生清理完成前保留不可变的普通 resident 路由快照。

`RegisterNative` 限于已准入的 Qoder/OpenClaw/Hermes 命令桥接。Ready 和进程关联继续核验
owner，根回调须来自 owner 进程树，稳定桥接保留完整原生请求与工具的准入状态。
待就绪根实例和无关调用方不能派发事件，普通 SDK 根实例继续要求子 Scope。

原生准备显式启用受支持的空闲策略更新。实际原生就绪确认桥接后才开放更新与工作准入；
活动任务或尚未结束的根请求保持更新 busy。登记本身不确认原生接线，也不开放执行。
既有 `aw run` 和 attach 沿用各自准入路径。CLI、Adapter 与 Service 的准备流程见
[原生启动归属](../architecture.md#业务自管原生启动)。

释放先关闭准入，再复用 `release_instance`：取消所属任务 Scope，等待 Provider worker 与后代回收，最后释放 Host 资源。owner 退出与未确认超时由维护循环走同一路径。客户端在原生工作完成收尾前继续持有任务，Service 不向业务进程发送终止信号。终态记录保留到本代 daemon 结束，防止重复准备。登记表最多保留 4,096 个 key，达到容量时拒绝新 key，既有去重记录继续有效。新服务代际需要显式重新登记。
