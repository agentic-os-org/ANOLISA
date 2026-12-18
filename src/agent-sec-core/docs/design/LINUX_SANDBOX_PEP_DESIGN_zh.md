# AgentSecCore linux-sandbox PEP 设计

> 实现范围与验证边界见第 6 节。
> 运行时 schema 见 [`seccore.cedarschema`](../../v2/crates/asc-policy-cedar/schema/seccore.cedarschema)，用法见 [Sandbox 指南](../../../../docs/user-guide/zh/agent-sec-core/sandbox.md)。

## 1. 范围与架构

目标是复用现有 `linux-sandbox`，根据输入权限启动命令或 Agent，并返回实施和执行结果。CLI 直接接收权限集合；接入 PDP 时，由上层 PEP 完成授权、审批和回执，复用同一执行后端。支持文件只读、读写和禁止访问、网络 off/full 和挂载级 noexec。权限在一次运行期间固定。Linux helper 可叠加默认关闭的 Landlock ABI 3 写入限制。

![Sandbox 授权与执行流程](assets/linux-sandbox-policy-flow.svg)

PAP 管理带版本的 Cedar 策略对象，保存源码和精确 schema 引用。PDP 每次授权从 PAP 读取当前有效策略集，以单一 Cedar PolicySet 求值，匹配的 forbid 优先于 permit，最终权限不得超出请求范围。`policies.cedar` 仅可作为导入导出载体；运行时不接受策略快照文件作为授权来源。

PAP CREATE/UPDATE 接受 Cedar 源码并保存版本，所有语句均有显式 principal header 的源码进入请求授权集。此集合独立于 Scope 分配记录；启动前授权、五态决策和执行回执由 PDP/PEP 实现，不要求 PAP 接管执行流程，也不把执行回执混入后端规则部署状态。

本设计聚焦 sandbox 启动，首期不接入 scanner。PEP 提交当前输入与申请权限；PDP 将请求转换为 Cedar 授权查询，结合策略中的 advice 形成五态决策和有效权限。PEP 内的 Linux adaptor 将权限转换成执行计划，`linux-sandbox` 安装约束并启动目标，沙箱外 supervisor 监督执行。

**PDP 负责授权，执行后端负责完整实施输入权限。** CLI 与上层 PEP 均通过 sandbox 执行，不能准确实施时拒绝启动，不回退宿主执行。文件和网络约束由子进程继承。接入 PDP 时，启动授权同时考虑 `process.spawn` 与 `file.exec` 两个视角，首期不逐次授权后代进程。

| 入口 | 权限来源与职责 |
|---|---|
| `sandbox run` | 调用方提供 `OsPermissionSet` 和命令；直接实施，不调用 PDP |
| 上层 PEP 启动命令或 Agent | 向 PDP 申请程序调用、文件及网络权限，再交给执行后端 |
| Hook 拦截工具调用 | Cosh sandbox Hook 首期接入下述 OS 授权；`tool.invoke` 和 scanner 的组合流程另行设计 |
| 输入、工具结果或模型输出检查 | `content.accept`，由应用层 PEP 在交付前实施 |

## 2. 授权流程与接口

以下是上层 PEP 接入 PDP 的流程；纯执行 CLI 不参与该流程，入口见第 5 节。

1. **准备请求。** PEP 按实际 PATH、cwd 和执行视图解析程序，保留原始程序名及完整有序参数；从固定配置生成 `requested_permissions: OsPermissionSet`，纳入运行依赖、临时目录等需求，准备路径事实和后端能力。
2. **请求决策。** PDP 按 action 与对应 context 映射 Cedar 查询与实体数据，依据已发布策略和请求范围生成 `effective_permissions: OsPermissionSet`；必要运行依赖未获准则拒绝。
3. **完成处理要求。** STEP_UP 由 PEP 调用 ask，用户确认后直接继续；DEFER 结束本次申请并回执。修改后由 PDP 完成最终授权，流程见第 4 节。
4. **准备执行计划。** ALLOW/MODIFY 或已确认的 STEP_UP 经 PEP 核验后，adaptor 生成 `ExecutionSpec`；后端复核能力并固定对象；能准确实施才继续，否则返回具体的不支持原因。
5. **安装并执行。** 仅接受 exact 映射；后端报告约束安装成功后才能执行目标。准备成功不等于已经安装。
6. **回报结果。** supervisor 收集安装情况和进程退出结果，由 PEP 调用 report；等待、拒绝、安装失败也形成回执。

请求权限的生成在上层 PEP 内保留一个可替换接口：

```text
generate_requested_permissions(task, state, launch) → OsPermissionSet
```

默认读取固定配置；`PermissionInput` 接受 OS permission JSON、原始 Cedar 或现有 Cedar
source 封装，并实现 `PermissionProvider`，支持每次按任务与状态提供新文本生成申请范围。
Cedar 输入用于生成申请时不发布到 PAP；作为授权规则使用的动态策略仍通过 PAP 管理并进入
PDP。申请范围仍须 PDP 授权，由 PEP 在调用 evaluate 前确定并规范化路径；不新增服务，也不动态修改运行中权限。

Cedar 申请转换使用共享前端及官方求值器，按字面路径和目录前缀划分有限区域。任一获准修改
操作合并为 write（包含读和删除）；文件 program 条件按可获准程序投影为进程树权限。
因此“允许修改但禁删”和“仅指定程序可读”不再保留操作或程序级限制，代码对应位置明确说明。
路径排除、无条件禁止及 default deny 保留；不支持的条件、advice、主体约束和不可表示区域
被拒绝。出现 file.exec/process.spawn 规则时只在请求 PDP 前校验初始调用，不生成后代执行限制。
PDP 的 MODIFY/STEP_UP 改写结果由 PDP 授权，输入 Cedar 不会再独立复查；STEP_UP 仍须批准最终决定。

`PermissionProvider::prepare` 为直接执行与 PDP 请求共用的绑定入口；默认实现保持原 JSON
准备行为，Cedar 实现先捕获已有路径边界及祖先的 canonical 路径、类型、device/inode，
包括尚未形成 OS deny 条目的排除项。只在官方 PST 中替换已支持的文件路径字面量，仍由官方
Authorizer 求值后合并规则，不引入集合编译器。可读别名留作挂载别名；可写祖先下的别名拒绝。
原始合并输入的已有目录 write 覆盖缺失后代时，不额外检查 `create`，允许命令创建多层目录及文件；
显式列出的缺失路径和中间目录不生成 PathFact。规范化使用最近已有祖先的 canonical 路径及缺失后缀，
仍绑定已有祖先、符号链接及排除边界，沿用原有粗粒度 forbid 语义。
没有已有 write 覆盖时，缺失叶子路径只有在原始合并输入允许 `create` 且直接父目录存在时，才转为父目录 write。
这是权限扩大，包含父目录内兄弟文件及后代的读取、修改、创建、删除等操作，不保证精确文件或仅创建。
转换前独立查询 `create`，父目录加入区域划分后再投影，保留原有粗粒度 forbid 与排除语义；
不迭代扩大，不为未获准的更高层祖先新增权限。准备阶段不创建文件、不生成虚假 PathFact；
已有对象继续绑定身份并在执行前核验。直接父目录缺失且无已有可写祖先覆盖目标时明确拒绝，
报错包含目标、父目录及授权已有祖先或预先创建父目录的修正建议。悬空链接及无法表示的排除规则仍失败。
扩大后的请求交由 PDP 用未改变的 PAP 策略评估，不扩大 PAP 的精确许可或授权后的有效权限；
直接 `sandbox run` 则不经过 PDP。JSON 与已有文件沿用原有权限语义，挂载路径还须满足下文的 canonical 要求。
显式文件边界若有多个硬链接，在合并前拒绝，避免丢弃排除项后绕过后端已有的硬链接限制。
对整棵子树生效的显式排除即使位于允许根之外也保留为 deny；PDP 保留请求的 deny 边界，
PEP 拒绝丢失边界的有效权限，使后端执行前的递归硬链接检查仍然生效。包含获准子树的补集
不生成祖先 deny，仍按默认拒绝加显式允许表示。
Cedar 文件读写条件中的路径/程序字面量限制为 4,095 UTF-8 字节；祖先展开逐项去重，
在分配前检查条数和 4 MiB 累计字符串预算，避免小输入通过长祖先链放大内存。
初始程序和 cwd 的已解析路径必须与捕获结果一致，后续身份变化由现有执行检查拒绝。
`resolve` 只提供词法预览；自定义动态 Cedar provider 应将 `prepare` 委托给当次解析的
`PermissionInput`。路径和程序在收集时限量，区域数乘条件规模在探测前检查预算；代表路径
使用有序集合的前缀查询，N 次候选碰撞为 O(N log N)，不反复扫描全体边界。

授权复用现有 daemon 通信；策略更新经现有 PAP CRUD 接入：

```text
authorization.evaluate(request) → Decision
authorization.report(receipt)   → Ack
authorization.claim(id, phase[, execution])  → 一次性 Hook 执行交接
```

| 数据 | 必要内容 |
|---|---|
| request | PARC 信封包含 `request_id`、`principal`、`action`、`resource`、`context`；三个实体引用均为 `{type, id}`。OS context 包含 `execution_id`、`agent`、`launch`（program、resolved_program、args、cwd）、`requested_permissions`。环境和对象身份留在执行侧 |
| Decision | decision_id、五态及对应载荷、最终命令、仅限文件的路径约束（如有）、策略集版本、接收期限、warnings；ALLOW/MODIFY/STEP_UP 附 effective_permissions |
| receipt | 决策引用、ask 确认结果、实施状态、是否启动、退出码/终止信号、时间及错误 |
| Ack | PDP 已记录回执，不表示命令成功 |

Pull 从 evaluate 开始；Push 接收已绑定动作的 Decision，进入相同的核验和实施流程。策略发布通知本身不构成执行授权。

回执进入现有安全事件日志，结构化结果放入 `SecurityEvent.details`，复用 SQLite/JSONL 存储，不另建回执库。每条回执直接上报一次；失败时保留实际执行结果并向调用方说明，不重新执行命令，不建设重试队列。审批信息不传入目标进程。

## 3. 权限及 Linux 映射

### 3.1 OS 权限结构与路径

`OsPermissionSet` 表达文件权限、挂载级执行限制和网络权限，供 `requested_permissions` 与 `effective_permissions` 共用；它不是 Cedar schema，也不是 Linux 执行配置。主体、动作、上下文和回执由通用授权类型表达。

权限条目采用实际绝对路径，不设 `scope/kind`，不定义请求侧通配符。文件路径表示文件自身，目录路径表示目录及其后代；按实际文件系统对象识别，不用尾部 `/` 判断类型。Cedar 文件资源仍只含 `path`，策略用相等或带目录分隔符的前缀条件匹配，不维护目录实体层级。

| Cedar 授权或条件 | 执行权限 |
|---|---|
| 文件读 / 写授权 | `rights` 中的 read / write；接入共享 schema 时对齐 `file.read / file.write` |
| OS 申请权限中的禁执行范围 | 保留其 `execution.deny_paths`，按 noexec 语义实施；不从 Cedar 调用规则推导 |
| `resource.path == "/work/result.txt"`（目标为文件） | `path=/work/result.txt`，仅该文件 |
| `resource.path == "/work" \|\| resource.path like "/work/*"`（目标为目录） | `path=/work`，目录及后代，不含 `/work-other`；权限路径无需写 `*` |
| permit / forbid | allow / deny，保留禁止范围及对应处理要求 |
| `network.use` 对全网络资源 `all` 获准 | 请求 full 时授予 full；不请求网络时为 off |
| `process.spawn` / `file.exec` | 本次程序调用授权；不直接转换为挂载 X 权限 |

`effective_permissions` 示例，省略运行依赖；示例路径均为实际目录：

```json
{
  "version": 1,
  "filesystem": {
    "default": "deny",
    "rules": [
      {"effect": "allow", "path": "/opt/agent", "rights": ["read"]},
      {"effect": "allow", "path": "/work", "rights": ["read", "write"]},
      {"effect": "deny", "path": "/work/.git", "rights": ["write"]}
    ]
  },
  "execution": {"deny_paths": ["/work/downloads"]},
  "network": {"mode": "off"}
}
```

版本必须受支持，默认禁止未授权的文件访问，未知字段或冲突输入拒绝。首期 `rights` 仅含 read/write，W 包含 R；只读不承诺禁止执行。W 涵盖文件修改及目录内创建、删除、重命名。deny 优先于 allow，规则顺序或更深的路径不能越过明确禁止。`execution.deny_paths` 的实施边界见下节。

OS 权限保持版本 1，为 deny 增加可选 `excluded_paths`，表示本条范围减去列出的后代目录子树，
不构成授权，也不影响其他 deny。不含例外的规则仍遵循 deny 优先，使用例外需要支持该字段的
CLI、helper 以及 PDP 路径中的 daemon，旧端通过未知字段校验拒绝此类输入。
例外必须是已存在、canonical、互不重叠的严格后代目录；规则及例外
合计受 1,024 个路径边界预算限制。Cedar 输入投影与 PDP 分别按 read/write 编译这些范围；
PEP 把例外纳入路径身份绑定和权限上限校验，拒绝扩大例外、移除原有拒绝或增加有效权限。

Linux 后端按父子层级安装挂载：通过 FD 固定获准子树，以私有 tmpfs 隐藏拒绝父目录，
合成父目录和中间目录各自在创建 tmpfs 时设为仅可穿越。子树挂回后，各合成挂载单独设为只读，
子挂载保留其授权读写。需要合成目录时，所有 bind 目标（包括 cwd 和程序）必须是 canonical 路径，
无论规则是否含有例外。内层 helper 核验已安装的挂载和源对象身份后，再启动目标。
显式拒绝范围的硬链接检查跳过该条例外子树，独立拒绝规则仍执行各自检查；
被隐藏祖先的 noexec 继续覆盖恢复的可见子挂载。无法准确安装时拒绝执行。

PDP 只转换文件精确路径、约定的目录前缀及启动时可固定的条件，有效权限不得超出申请范围、当前策略集授权范围。目录内的禁止范围和 advice 必须保留；不能用目录的一次 Allow 或当前文件枚举推导整棵子树授权。仅匹配目录本身的授权不能扩大为递归权限。依赖未来调用程序、操作类型等无法在启动时固定的限制，不能用本次启动参数代替；后端不能准确实施时返回 unsupported。

PEP 解析路径并绑定执行环境，将对象事实随请求交给 PDP；Linux adaptor 在实施前核验实际对象。目录通路由后端提供，不另设 POSIX 遍历 ACL。权限不改变宿主 chmod，实际操作仍受宿主 DAC 等限制。

### 3.2 后端能力与边界

复用 **bubblewrap 建立文件系统视图与 namespace，seccomp 实施基础和网络限制**。新增 noexec 在建立挂载时安装，既支持单文件 bind mount，也支持目录挂载；它是挂载属性，不改变宿主文件 mode，也不禁止目录遍历。

严格接口依赖系统 bubblewrap 0.10 或更高版本，通过 bind FD 固定挂载源。内层 helper 使用 `mount_setattr(AT_RECURSIVE)` 安装 noexec，再清空 capabilities、设置 no_new_privs、关闭控制 FD 并启动目标；不维护 bubblewrap fork。内层 helper 必须是静态 ELF，避免降权前加载目标文件视图内的动态库。`make build-sandbox` 生成该产物，发布校验同时验证静态链接。缺少 user namespace、bind FD 或所需 mount_setattr 支持时拒绝执行。

| 要求 | 实施方式或限制 |
|---|---|
| 只读 / 读写 / 禁止访问 | 复用只读挂载、可写挂载与路径遮蔽；保留宿主文件权限限制 |
| 指定文件 / 目录范围 noexec | 对对应挂载设置 noexec，覆盖该范围内可见子挂载；范围无法保持时拒绝 |
| 禁止脚本解释、复制后执行或所有别名执行 | 超出 noexec 能力；明确提出此类要求时 unsupported |
| 只允许写内容、禁止删除/重命名 | 不属于粗粒度 W，不能自动映射为目录 RW |
| 缺失对象、路径替换或别名 | 无法确定对象或保持授权范围时拒绝；新文件在已授权目录内创建，正确处理 symlink、hardlink 和子挂载 |
| network=off | 阻断 IP 网络，包括 IPv4/IPv6、DNS、连接和监听；Unix socket/FD 通道另行隔离 |
| network=full | 普通 IP 联网及绑定/监听，不按目标和端口过滤；仍受宿主网络与基础隔离限制 |

请求 full 未获准时拒绝启动，不静默改为 off。域名、端口、方向等细粒度限制首期 unsupported，不能擅自改成 full 或 off。

继承 FD 只保留 stdio 和安装协议所需 FD；目标不继承控制 FD，socket 类型的 stdio 拒绝。调用方显式提供的终端、管道和普通文件 stdio 保留。使用独立 PID namespace 与 /proc；strict 模式不允许访问外部 Unix socket；full/off 均须保留 no_new_privs、能力降权及基础 seccomp。目录的 POSIX x 是遍历权限，由后端处理。noexec 不阻止获准的解释器读取脚本，也不保证文件经其他获准路径执行时仍被禁止；路径限制与全局文件身份限制不能混用。

adaptor 根据命令、输入权限和实际能力形成 `ExecutionSpec`，涵盖命令、挂载、网络约束、权限范围内的依赖及 FD/进程约束；不能临时补权限或改写命令。映射遵循以下规则；当前 API 只返回准确实施的结果或明确错误，不提供放宽后继续执行的选项：

- **exact**：能按声明语义实施，仍须成功安装约束后执行。
- **widened**：会扩大输入权限范围，禁止启动。
- **unsupported**：无法实施或证明，禁止启动。

执行后端不自行改变动作或补充权限；无法实施时返回调用方。是否重新向 PDP 申请由上层 PEP 决定。旧 CLI/JSON 保留原有权限优先级，也须满足当前后端的 canonical 挂载要求。外部格式的范围和优先级必须显式转换。

## 4. PDP 决策

PDP 的请求转换按请求类型复用，不按每个 PEP 建立 adaptor；不同接入方提交相同 OS 请求时共用转换。首期只实现 OS 请求：将主体、启动目标和上下文映射为 Cedar 的 principal/action/resource/context 及实体数据，结合申请的文件、网络范围组织授权检查。策略集来自 PAP，PEP 请求不携带 Cedar policy。

Cedar 接入以 [#9298](https://github.com/agentic-os-org/ANOLISA/pull/9298) 的 `asc-policy-cedar`、`PolicySource::Cedar` 和精确 schema 引用为基础，复用其 PST（公共语法树），还原 `PolicySet` 后由进程内 `cedar-policy::Authorizer` 求值。策略快照固定版本，Request 表达本次主体、动作、资源引用和 context，Entities 提供所引用对象的属性。

OS 授权 PDP 对请求主体求值。AgentSight 使用 Scope/Binding 选择进程，文件规则转换时将
`@id` 和经过校验的 `forbid` 文案作为元数据处理，详见[转换契约](AGENTSIGHT_CEDAR_TRANSLATION_zh.md)。

### 4.1 程序调用与文件执行

`process.spawn` 用于直接管控 tool call 中的命令，例如允许 `gh pr view`、禁止 `gh pr merge`；`file.exec` 用于按具体程序文件路径及参数控制调用。

| 视角 | 目标与条件 | 适用场景 |
|---|---|---|
| `process.spawn` | 原始程序名或路径、解析结果、参数、cwd | 以 `gh`、`pip`、`python` 等命令发起的启动请求 |
| `file.exec` | 已解析的具体程序文件路径、参数、cwd | 按 `/usr/bin/python3` 等入口约束执行调用 |

两者保留，可覆盖同一次调用；`file.exec` 继续支持参数，不改为纯文件 X，也不与 `process.spawn` 互作别名。PEP 只准备一份最终调用，PDP 生成两个适用视角，调用方不能通过选择 action 避开另一侧禁止规则。程序解析结果必须用于实际启动；`bash -c` 仅代表本次 shell 调用，不声称已授权每条内部命令。

同一次调用的两个视角由 PDP 组合：**任一明确 forbid 或求值错误即拒绝；否则至少一个视角命中 permit 才可继续，合并全部相关 advice。** 未匹配 permit 的单个视角不另作硬拒绝；两侧均无 permit 则默认拒绝。当前请求链路在 PAP 的单一 PolicySet 中合并 permit 授权，一条 permit 不能越过另一视角的 forbid。全局限制须通过适用的 forbid 或约束全部相关 permit 表达。文件、网络及必需依赖仍须分别获准，并受申请范围约束。

`process.spawn` 已纳入 revision 1 schema；`file.exec` 沿用共享前端的参数约定：排除 argv[0]，将后续参数投影为 `{index, value}`，index 0 对应 argv[1]。请求转换检查参数总数、索引唯一与连续，并保持与实际启动一致。

### 4.2 五态与处理要求

Cedar 给出每次查询的 Allow/Deny、原因规则 ID 和 diagnostics；PDP 结合调用授权、范围计算及相关 permit 的 advice，形成五态与有效权限。不能仅凭一次目录查询或 Cedar Allow 启动；advice 汇总也不能遗漏其他相关许可规则。

PDP 通过 `evaluate_detailed` 向 daemon 返回决定和可选的 `Denial`。只有 DENY 带有结构化原因。
RPC 仍通过 `Decision.reason` 返回可读文案，不回传内部规则标识、路径探针或 Cedar 诊断。
导致拒绝的规则可提供[静态文案](../../../../docs/user-guide/zh/agent-sec-core/policy-cli.md#cedar-policy-源码)。
目录裁剪、未命中的规则和求值出错的规则均不贡献拒绝文案。

daemon 将原因与原决定一起保存。回执校验通过后，`authorization_receipt.details.denial`
中的 `message` 取自原决定，`reason_code` 区分以下情况。

| 原因码 | 诊断依据 |
|---|---|
| `explicit_forbid` | `matched_rules` 记录导致拒绝的规则，启动检查合并两个视角 |
| `missing_permission` | `actions` 列出缺少授权的操作，启动时任一视角获准即可满足该项 |
| `evaluation_error` | `failed_rules` 记录 Cedar 报错的规则，构造查询失败时可为空 |
| `unsupported_projection` | 无法将权限投影为可执行的沙箱约束 |
| `invalid_transform` | 命令替换无效或存在冲突 |
| `execution_restriction` | 请求中的启动限制阻止执行，例如初始程序位于 noexec 范围 |

规则引用包含 `action`、`policy_id`、`revision` 和原始 `statement_id`。
可选 `rule_id` 取自不超过 128 字节且满足拒绝文案显示要求的 `@id`。
含控制字符、双向文本控制符或只含空白和零宽字符的标签会从回执中省略，策略仍按原规则求值。
每次最多保存 16 条引用，`omitted_rules` 记录其余数量。
回执沿用决定时的 `policy_version`，不重新求值，
也不从调用方上报的 `result.error` 推断原因。未收到回执时不会单独写入拒绝事件。

`sec.events.list` 和 `sec.events.get` 沿用 UID 查询范围，仅 root 可跨 UID 查询。
daemon 根据已认证的调用方角色返回事件详情。`PolicyAdministrator` 可查看完整的
`details.denial`，普通用户只能查看其中的 `reason_code`、`message` 和 `actions`。
此过滤仅作用于查询响应，SQLite 和 JSONL 保留完整审计记录。

advice 沿用 AGT 的 `warn / escalate / transform` JSON 结构，例如 `{"verdict":"escalate","reason":"approval_required"}`；transform 使用 `{"path":"$target.args","value":["--safe"]}` 结构。普通 permit 不能取消重叠规则的审批要求；带 advice 的 permit 本身也必须包含完整授权条件。

| 决策 | 条件与 PEP 行为 |
|---|---|
| ALLOW | 原动作获准且全部要求完成；核验后安装约束并执行 |
| DENY | 调用组合授权或必要资源授权未通过、求值错误、无效 advice 或要求无法履行；不执行 |
| MODIFY | 最终命令改变或权限实质收窄；安装约束并执行该版本，无须再请求 ALLOW |
| STEP_UP | 动作和权限已确定，仅待人工确认；PEP 调用 ask，通过后直接安装约束并执行，不再 evaluate；拒绝或确认失败不执行 |
| DEFER | 本轮无法确定最终调用，停止并回执 |

PDP 保留并去重全部 warn，放入 Decision.warnings；接入方在执行或 ask 前展示，回执日志保留这些警告。warn 不新增决策态，也不要求审批。任一 escalate 都需完成审批。相同静态 transform 去重，不同 transform 冲突拒绝；变换只能修改执行目标字段，不能改身份或检查事实。首期只接受一个不同的变换，再次命中相同变换视为已应用。

**修改后的动作由 PDP 完整授权。** PDP 应用 transform，并用已有事实重新检查最终命令和权限；事实齐备时，在同一次 evaluate 中返回 MODIFY，需要审批则返回 STEP_UP。改写后的命令仍需重新搜索 PATH 时返回 DEFER。策略新增排除路径由 PEP 本地核实并安装。原请求的权限申请保持为上限，原动作和最终动作的警告、审批要求合并保留。Decision 绑定原请求摘要并携带最终命令；PEP 核对最终路径和对象身份后执行，不因发生修改而固定增加一次 RPC。

STEP_UP 的确认由上层 PEP 使用接入方提供的 ask 能力获取，并在回执中报告；没有可用确认渠道时不执行。纯执行 CLI 不处理审批。PEP 在 expires_at 前核验完整请求绑定并一次性接收决定；接收后等待审批、安装和运行不再受该期限限制。STEP_UP 仍须明确批准，且只能执行已绑定的命令与权限；执行前继续核验路径身份。拒绝或执行失败即结束，不能复用决定。策略更新影响后续新请求，不撤回已经接收的决定。硬拒绝或求值错误直接终止，不能靠审批或变换绕过。

## 5. 文件结构与调用关系

以下路径相对 `src/agent-sec-core/`。独立执行使用独立的 OS 权限类型和 sandbox 执行契约、`asc-pep-runtime` 执行入口及严格后端；本次增加授权类型、`asc-pdp-runtime` 和上层 PEP 编排，接入已有 client、protocol 和 daemon。`asc-policy-cedar` 及 Cedar 持久化来自 #9298；`asc-policy-runtime` 继续负责规则部署协调。

```text
v2/crates/
├── asc-policy-cedar/            # #9298 新增；复用并对齐共享前端契约
├── asc-policy-types/            # PAP 策略、Scope、Binding 与策略源
├── asc-os-permission-types/     # OS 权限集合与校验
├── asc-sandbox-types/           # 执行环境、路径身份、执行计划与后端状态
├── asc-daemon-protocol/src/authorization.rs  # 请求、五态决定、交接、回执
├── asc-pdp-runtime/src/         # 新增 crate
│   ├── lib.rs                  # 组件入口
│   ├── decision.rs             # 协调授权、advice 与五态流程
│   ├── request.rs              # 按请求类型映射 Cedar 查询与实体，首期仅 OS
│   ├── cedar.rs                # 衔接共享前端、加载策略集并封装 Cedar 求值
│   ├── path_conditions.rs      # 限定可投影的路径条件，提取授权边界
│   └── os_permissions.rs       # 组织范围授权并生成有效 OS 权限
└── asc-pep-runtime/src/         # 扩展已有独立执行 crate
    ├── lib.rs                  # 导出授权编排及独立执行能力
    ├── runtime.rs              # 上层编排：请求准备、决策/审批处理、固定执行状态与回执
    ├── linux_sandbox.rs        # 共用执行入口：命令 + OS 权限 → 执行计划，无 PDP 调用
    └── supervisor.rs           # 安装握手、等待退出、故障清理

linux-sandbox/src/
├── main.rs / lib.rs / cli.rs    # 入口、准备/启动能力及旧参数兼容
├── policy.rs                   # 保留旧权限结构；新接口使用 asc-sandbox-types
├── path.rs                     # 复用路径工具；严格模式对象固定在 runtime.rs
├── bwrap_args.rs               # 保留旧接口挂载参数逻辑
├── runtime.rs                  # 已有严格执行；增加上层 PEP 使用的能力查询
├── seccomp.rs                  # 分离基础过滤和网络过滤
├── proxy.rs                    # 保留，首期新接口不开放代理模式
└── error.rs                    # 失败阶段与原因
```

`asc-sandbox-types` 定义独立执行契约，`authorization.rs` 引用这些类型并增加请求、决定和回执；执行后端不依赖 Decision。后端 `runtime.rs` 保留 bwrap 外层/helper 内层启动链，本次增加上层 PEP 的能力查询。noexec 继续使用内层 helper 的 mount_setattr，构建与发布保留静态 helper 校验。旧 `cli.rs` 保留原有参数和权限语义；严格模式不自动补充 cwd/系统目录权限。

Rust V2 接入集中在以下位置，均复用现有进程和通信设施：

| 位置 | 职责 |
|---|---|
| `v2/apps/asc-cli` | `sandbox run` 保持独立；内部 `sandbox/hook.rs` 承接 Cosh 的准备、执行与清理 |
| `asc-daemon-protocol`、`asc-daemon-client` | 注册 `authorization.evaluate/report/claim` 及类型化载荷，复用 Unix socket 与 JSON 信封 |
| `asc-daemon-handler` | 新增 `authorization.rs`，在 dispatcher 中分派授权方法、解码参数并返回响应 |
| `asc-daemon-core` | 新增授权用例接口，连接 PDP 求值、一次性交接及回执存储，供 handler 调用 |
| `asc-pap`、`asc-policy-repository-sqlite` | 校验并保存 Cedar 策略；同一事务读取所选策略的当前版本，保留旧 JSON 策略兼容 |
| `v2/apps/asc-daemon` | 从 PAP 读取当前策略，按版本复用编译结果并调用 PDP；首期不调用 scanner |
| `asc-security-events`、`asc-event-sink` 及现有存储 | 回执复用 `SecurityEvent.details` 和 SQLite/JSONL；补能返回写入错误的记录路径 |

未标完整路径的 crate 位于 `v2/crates/`。客户端发送 `{method, params}` JSON，通过 Unix socket 调用；授权方法已注册为 LocalUser 接口，执行交接与回执绑定内核认证的调用方 UID。授权 request_id/execution_id 在载荷中传递，与传输层标识分开。

```text
PAP 管理策略对象与当前版本（SQLite）
                           ↑ 每次授权读取所选版本
                      daemon 授权接入 → PDP 加载策略与 schema

Cosh sandbox-guard → CLI hook prepare ──┐
接入方 ──────────────────────────────┴→ 上层 PEP runtime：准备路径、对象事实、能力与申请权限
  → asc-daemon-client → Unix socket → dispatcher → authorization handler
      → asc-daemon-core 授权用例
      → PIP 接入位置（首期跳过 scanner）
      → PDP decision
          → request 映射两个调用视角与实体 → cedar 求值并组合启动授权
          → os_permissions 组织范围检查、复用 request/cedar → 有效 OS 权限
          → 汇总 advice 与授权结果 → 五态 Decision
  ← Decision → PEP 核验并完成必要审批 → 命令 + effective_permissions
    Cosh 路径：claim accept → 原生 ask → CLI hook execute → claim execute
                                             ↓
CLI sandbox run → 命令 + 输入权限 ───→ 共用 Linux adaptor
                                      → 后端准备 → supervisor
                                      → linux-sandbox 安装约束并运行目标
                                      → 返回实施与执行结果

上层 PEP 收到结果 → 构造回执 → client → dispatcher → report handler
  → 校验决策/执行引用 → 安全事件日志确认写入 → Ack
CLI 收到结果 → 返回调用方（不调用 report）
```

daemon 默认启用授权，不读取独立授权配置。决定接收期限固定为 60 秒。
公共 `AuthorizationRequest<C>` 包含 request_id、principal、action、resource 和
context；实体引用使用 `{type, id}`。OS consumer 使用 `OsAuthorizationRequest`，
context 包含 execution_id、agent、launch 和 requested_permissions。
OS 适配器要求 principal 为 `SecCore::Subject::"request"`、action 为
`SecCore::Action::"process.spawn"`、resource 为与 launch.program 一致的 `SecCore::Process`。
这表示一次 OS 启动授权；PDP 内部仍分别检查文件、进程与网络权限。
context.agent 只含可选 agentType；Cosh Hook 提供 cosh。当前不认证 Agent 身份或类型，
不要求 UID 登记或进程 Binding。策略通过 `principal is SecCore::Subject` 及
`principal.agentType` 条件匹配。个人主体 ID 的授权语义留待身份机制实现后细化。
内核 peer UID 继续用于 claim/report 的凭据归属校验，不参与策略主体选择。
命令与权限申请由 PEP 准备，获准结果绑定到完整请求摘要，执行前仍核验真实目标。
通用信封可承载其它 consumer 的 context；当前 daemon 的求值、决定与执行链路仍只支持 OS，
未知 action、未知字段或不一致的实体引用会被拒绝。

每次 evaluate 调用 PAP，在单个 SQLite 事务读取全部当前策略（上限 4096 条、16 MiB，
超限整次失败，不截断），排除原生 JSON 与全部裸 principal header 的 Cedar 源码。
所有语句显式约束 principal 的源码组成有效集；混合 header 在写入与读取时整份报错。
只在条件中引用 principal 不算显式 header。PAP 保留策略 ID、revision、完整源码与精确
schema 引用，并计算摘要；PDP 为语句 ID 添加源策略 ID 与 revision 前缀。
缓存锁覆盖读取与加载，防止较旧快照覆盖新缓存。候选整体加载成功后才替换；失败清空缓存，
空集替换旧缓存并默认拒绝。集合全局 forbid 优先，advice 继续生效。
创建、更新、删除和资格变化在下一次请求刷新；不撤销已接收决定或改变 Scope 固定快照。

升级时移除启动命令中的 `--authorization-config`，该参数不再支持；旧配置文件不再读取。
需要的环境约束须迁移为 PAP 中的 Cedar 策略，不自动转换。库内只保留 `from_policy_set`，
删除 `PolicySnapshot` 与 `from_snapshot` 的旧分层接口。不能把旧的叠加限制自动变成 permit
并集；调整旧请求策略须使用显式主体 header，并将额外限制表达为 forbid 或收紧全部适用
permit。Scope/Binding 的选择、发现、部署与清理，以及 AgentSight 翻译限制均不变。

`evaluate` 只返回授权结果，不在 daemon 中启动目标。PDP 在进程内依赖 `cedar-policy`，复用加载后的策略，单次求值固定同一版本。ask 在 PEP 侧等待，不占用 daemon RPC，确认后按已绑定的 STEP_UP 继续。

`report` 校验并记录回执，不再次求值 Cedar，也不触发命令重跑；全部必需存储写入成功才返回 Ack，部分写入失败明确返回错误。待上报决定在 daemon 进程内保存，重启后未上报引用丢失。后端探测及隔离安装在独立 `linux-sandbox` helper 中完成；supervisor 等待安装握手和退出结果，不接管宿主信号、不提供主动取消或目标运行超时。helper 启动后 30 秒未完成安装则清理；父进程退出或主目标结束时清理后代。宿主被外部终止时不保证最终回执。 已知待验证边界：bubblewrap 0.10 在内部 clone 后等待父进程完成初始化时，父进程若被终止，可能留下尚未启动目标的安装子进程；初始 helper 和已安装进程树的回归不覆盖这个窗口。

纯执行入口：

```bash
agent-sec-cli sandbox run --permissions permissions.json -- python3 agent.py
```

`--permissions` 必填，接受第 3 节的 `OsPermissionSet` JSON 或上述 Cedar 申请输入；`--` 后是目标命令及参数。
CLI 将输入解析或转换成 OS 权限，安装约束、运行命令并返回结果；不调用 PDP、不 ask、不上报
PDP 回执，也不要求 Decision。安装的是转换后的粗粒度权限；缺少权限或后端无法实施时失败，不自动补权限。

上层 PEP 将获准的命令和 `effective_permissions` 传给同一执行入口，无须借道 CLI。直接调用 CLI 的权限由调用方提供，不代表已经 PDP 授权。两条路径共用 adaptor、supervisor 和 `linux-sandbox`；授权应用通过库接入，不新增执行 CLI 或服务。旧底层 CLI/JSON 接口继续保留。

## 6. 实现与验证边界

独立执行、授权契约、revision 1 schema/advice、PDP 范围计算、上层 PEP、daemon
RPC、PAP 当前版本读取和安全事件回执均已接入代码。本次拆分修订的 Linux 构建、隔离验收
及 CI 仍须由对应提交的运行结果确认，不能沿用旧完整实现的通过记录。

| 验证面 | 对应实现和用例 |
|---|---|
| 独立执行 | `tests/e2e/linux-sandbox/strict_cli.py` 验证无 daemon 执行、文件/网络限制及 Python/Node 目标；后端 suite 覆盖 noexec、FD 和生命周期 |
| 授权与审批 | `asc-pdp-runtime`、`asc-pep-runtime` 测试覆盖五态、两个调用视角、请求权限边界、advice、变换、补充事实、绑定、过期与重放 |
| 策略更新与回执 | PAP/SQLite、daemon 测试覆盖当前版本一致读取、更新/删除、调用方归属及写入失败不得 Ack |
| 完整接入 | `asc-pep-runtime/examples/authorized_sandbox.rs` 展示应用接入；`tests/e2e/linux-sandbox/authorized_cli.py` 运行真实 daemon、PDP、helper 及两种日志 |

`ci.yaml` 运行 Linux 构建、协议与真实隔离、终端和信号测试。Mock 只证明协议
或故障处理，不能替代实际访问结果；安装成功、目标运行与回执写入分别验证。bubblewrap
初始化中断的清理竞态仍保留为已知边界，不计为已通过。

Landlock 从最终挂载计划中取得可写对象，在内层 helper 内复核 device/inode 后以同一 FD 加规则。已有挂载承担只读例外，私有设备目录允许写；硬链接和已打开的 FD 仍遵循原有边界。探测通过后，规则安装错误阻断启动。

首期不包含完整文件 X 模型、目录 POSIX X 配置、意图识别算法、scanner 组合授权、AgentSight/Gateway PEP 实现、细粒度网络策略、运行中权限更新、后代进程逐次授权或任意 Cedar 策略的静态编译。

Cosh Hook 使用默认关闭的 `AGENT_SEC_COSH_SANDBOX_ALL_SHELL` 开关。开启 (`1/true`) 后，
所有已接入的 `shell` / `run_shell_command` 原始命令（含 sudo）进入上层 PEP/PDP，明确
禁止规则仍可提前阻断。关闭 (`0/false` 或未设置) 保留旧筛选和执行路径，非法值阻断。
默认固定权限来源为核心包安装的 `/etc/agent-sec/sandbox/permissions.json.template`；不提供
权限文件环境覆盖。prepare 在 Rust 中展开 `${cwd}` 并生成现有 `PermissionInput`，默认
只读宿主、工作目录与 `/tmp` 可写、已有元数据只读、IP 网络关闭。模板的版本/字段/路径、
root 所有权及父目录安全属性必须有效；配置或依赖失败不降级。模板不是 PDP 策略，不能
通过批准扩大权限。
默认模板不得直接充当动态权限模式的运行时附加权限，以免隐式增加整个工作目录写权限。
显式设置 `AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE=command` 后，Hook 将原始 command
（含 sudo）和规范化 cwd 交给 `intent.propose_command`，不传用户任务。Rust Hook 将 Cedar
候选、本次启动的只读基线及可选的 `AGENT_SEC_COSH_SANDBOX_RUNTIME_PERMISSIONS` 预设
合并后校验、绑定路径并提交 PDP。仅进入 cwd 的申请保存在 `execution.cwd_entry`，
PDP 求值该路径的 file.read，Linux 后端在私有根中创建目录并挂入单独获批的对象。
空候选只申请基线及显式追加项；
澄清、异常和超时阻断，无隐式放权。caveats 显示到原生通知/审批说明。候选按调用临时存放
并在 prepare 后清理；不写 PAP，finish 无需候选文件或固定模板。
当前 PAP 集合的参与条件及独立授权配置移除见 Sandbox 指南；任务限制须实际参与
请求策略集并以 forbid 或受约束的 permit 表达，不能依赖旧的分层交集语义。
安装约束与回归见 DPROC-V2-SANDBOX-TEMPLATE-1。Hook 准备最终决定，
通过 `authorization.claim(accept)` 在期限内接收。默认由 Cosh 原生 ask 确认，前台执行入口用
`claim(execute)` 一次性取回 daemon 保管的请求与决定，再调用 `PepRuntime::resume`。
这一步不重新求值，也不把权限、环境或审批状态放进可修改的本地凭据。
执行器正常结束时上报回执。Cosh NG 的 PostToolUse 在工具成功和失败后都会触发，已领取决定但缺少回执时记为结果未知。
若其他前置 Hook 阻断，Cosh NG 不通知 sandbox。只有同一轮再次申请 sandbox 时才能回收该名额；若本轮就此结束，名额会保留到 daemon 重启。等待审批不设清理时限。
原版 Cosh 中，同一次调用只由 sandbox Hook 改写命令。交接按 peer UID 隔离，daemon 重启后失效。
Gateway/ACP 接入仍不包含在本期。

在 command 模式中，可通过 [Guardian](../../../../docs/user-guide/zh/agent-sec-core/sandbox.md#guardian)
委托本次沙箱审批。Guardian 和意图漂移共用 UserPromptSubmit 和 Stop 两个事件的处理入口，可独立启用。
Guardian 绑定本轮原话，意图漂移保留已确认的会话目标。候选生成仍只接收命令与目录。
只有 STEP_UP 交接进入复核。追加资源通过同一请求的 additional_permissions 传入，
先经 PAP 投影，再要求确认。permission_removals 记录收紧的文件权限，即使同一请求还需要审批。
没有通过审批的计划不能启动。
auto 仅在复核通过时免去当前 Hook 的询问，shadow 保留人工审批。
[asc-guardian](../../v2/crates/asc-guardian/src/lib.rs) 在首次复核时只根据用户任务提取操作类别和文件范围。
逐字校验引用后按绑定缓存操作标记和路径约束，不缓存命令审批结果。缺少路径列表或无法核实禁止项时，
不缓存本次提取结果并保留人工确认。更换绑定会隔离旧结果。
对比 `requested_permissions`、`additional_permissions` 与最终计划。新增文件权限需要用户原话中对应的
路径及操作。每项追加权限都需要独立的授权和必要性结论，缺项、重复或顺序不符均不能自动通过。
[计划检查](../../v2/crates/asc-guardian/src/policy/plan.rs) 复用 PEP 的 Linux 启动依赖列表，
检查已保存计划的读写范围、路径别名和网络目标。父目录写权限覆盖 `.git` 时按元数据写入处理。
通过后在 pending 锁外
等待提取并对照原始任务复核具体命令，复核总时限最多 20 秒。引用匹配仅验证来源，不能证明语义正确。
[通用风险策略](../../v2/crates/asc-guardian/prompts/policy.md) 规定授权、风险和数据流判断标准，
与[复核输入和输出协议](../../v2/crates/asc-guardian/prompts/reviewer.md) 编译成同一条系统提示词。
[任务约束提取](../../v2/crates/asc-guardian/prompts/task.md) 只接收用户任务。
多个公开 HTTPS 目标只可用于公开读取。目标缺失时转人工，不推断默认包源。远端变更仍要求单个明确目标。
本地根据任务相关性、授权程度、风险、作用范围和网络数据流复核模型建议，返回前
重新确认任务及交接仍有效。Guardian 复用 Intent 的模型提供方与并发预算，不读取 advice。
已有 PDP 五态、权限上限和一次领取规则保持不变。依赖宿主正确标识用户输入，
同 UID 的 session_id 与 run_id 只用于关联，不能证明调用方是 Cosh。

参考：[Cedar 前端开发基线](https://github.com/agentic-os-org/ANOLISA/tree/af1bc18a99ba02e7d800eb8e940a6ba107075fe8/src/agent-sec-core/v2/crates/asc-policy-cedar) · [Codex 权限模型](https://github.com/openai/codex/blob/1c0c45bfc372fb7d7d581508fdef5eef8235eab7/codex-rs/protocol/src/permissions.rs) · [Claude Code sandbox](https://code.claude.com/docs/en/sandboxing) · [Cedar 授权规则](https://docs.cedarpolicy.com/auth/authorization.html) · [AGT advice](https://github.com/microsoft/agent-governance-toolkit/blob/70a4ab8e8a0434f481ba85a52ccf988a0572ceeb/policy-engine/spec/schema/cedar_advice.schema.json) · [Linux 挂载选项](https://man7.org/linux/man-pages/man2/mount.2.html) · [bubblewrap 挂载接口](https://github.com/containers/bubblewrap/blob/main/bwrap.xml)。
