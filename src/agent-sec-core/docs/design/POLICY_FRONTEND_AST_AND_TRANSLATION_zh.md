# 策略前端、AST 与语句翻译

[English](POLICY_FRONTEND_AST_AND_TRANSLATION.md)

下文的 revision 1 和 2 约定记录了早期前端集成。请求授权、进程部署和 cgroup 部署共用 `seccore.system` revision 3。`SecCore::Cgroup` 主体仅用于文件防护部署。见[统一 revision 后的部署约定](CEDAR_PRINCIPAL_POLICY_DEPLOYMENT_zh.md#统一-revision-后的部署约定)。

本文整理 AgentSecCore V2 的现有策略链路与 Cedar 集成设计。第 1–4 节说明现有实现，
第 5–7 节保留早期 Cedar/Dogwood 导入评估，第 8 节记录当前选定的架构、数据结构、
版本与持久化约定。选定方案采用双前端，不实施 Cedar 与原有 JSON 策略之间的转换器。

Cedar 准入与 PAP/RPC 源码持久化已接入；
测试通过已有 `pst` 接口重新解析保存的源码。
Cedar 删除、普通写和文件禁读保护通过现有 PEP Adapter 翻译和部署。Sandbox 运行时授权使用 PAP 当前策略及 schema revision 1。
具体能力边界及流程见 [专属 Adapter 契约](AGENTSIGHT_CEDAR_TRANSLATION_zh.md)。

原有 JSON 链路与早期导入评估的核查基线：
`51c781fce6352fb7ff12c4d4e1d3cf3484d05cf6`。Cedar 库接口本次核对基于
`977fe24054da128042aa6ebe99f68c69a4b98d7d`。
外部资料核查日期：2026-10-19。Dogwood 特指
[dogwood-policy/dogwood 项目](https://github.com/dogwood-policy/dogwood)。
主体分配与持久化继续遵循既有
[Policy/Scope/Binding 契约](POLICY_SCOPE_BINDING_CONTRACT_zh.md)和
[SQLite 设计](POLICY_SQLITE_PERSISTENCE_DESIGN_zh.md)。

## 1. 当前前端与内部表示

现有 PAP/RPC 前端接收原生 JSON 和第 8 节的 Cedar 源码封装。本节描述原生 JSON 表示。
`serde` 将 JSON 反序列化为 Rust 类型，`Validate` 检查结构及已注册的属性目录。
这条路径没有独立的 JSON Schema 文件，接受的表示由 Rust 类型和校验代码共同定义。

校验只确认策略合法，不产生具体请求的授权结果。当前下发路径没有覆盖全部合法条件、
历史和效果的通用求值器；合法模板可以保存，即使目标 Adapter 不能执行它。

```text
PolicyTemplate
  specVersion, description?
  rules[]: Rule
    effect: block | allow | require_confirmation
    category: file | network | agenthook
    action: read | write | exec
    target: Resource::File { path }
    where?: Condition
      And | Or | Not | registered attribute comparison
    previous?: HistoryCondition
      Event { category, action, target, where? } | And | Or | Not
    because?: string
```

根节点是一组规则，`where` 和 `previous` 内部是表达式树。`category` 虽有三个枚举值，
但当前只定义了文件资源，校验只接受 `file`；未知资源类型及不匹配的 category/resource
组合会被拒绝。

`PreparedPolicy` 在模板外包装 `policyId`、`policyName` 和 `revision`。主体分配独立处理：
Scope 保存 selector 和完整策略快照；系统生成的 Binding 保存一个策略快照及具体进程身份。
Cedar 的 `(principal, action, resource)` scope 因而不等同于 SecCore 的 Scope 对象。

源码：[authoring AST](../../v2/crates/asc-policy-types/src/authoring.rs)、
[条件 AST](../../v2/crates/asc-policy-types/src/authoring/condition.rs)、
[策略快照](../../v2/crates/asc-policy-types/src/policy.rs)、
[Scope](../../v2/crates/asc-policy-types/src/scope.rs)、
[Binding](../../v2/crates/asc-policy-types/src/binding.rs)。

## 2. 可接受的语法与静态校验

| 字段 | 可接受的表示 | 当前语义或边界 |
|---|---|---|
| `effect` | `block`、`allow`、`require_confirmation` | 已有类型；尚未实现通用效果组合及人工确认执行 |
| `target` | `{"type":"file","path":"/absolute/path"}` | 字面路径或受限 authoring glob |
| `where` | 单属性比较，或 `and`/`or`/`not` | 属性按动作限定；不能任意读取 context 或调用函数 |
| `previous` | 历史事件谓词，或 `and`/`or`/`not` | 没有时间窗口、顺序、聚合、变量绑定或当前/历史字段关联 |
| `because` | 可选静态字符串 | 解释文本，不参与匹配 |

### 2.1 当前操作属性

| 动作 | 属性 | 操作数与运算符限制 |
|---|---|---|
| `read` | `program`、`file` | 规范化字面路径；标量 `eq`/`ne` 或非空列表 `in` |
| `write` | `program` | 同上，按字面路径比较 |
| `write` | `operation` | `write`、`create`、`delete`、`rename`、`setattr`；`eq`/`ne`/`in` |
| `write` | `mode`、`ownerUid`、`ownerGid` | u32 范围整数；`eq`/`ne`/`in`/`gt`/`ge`/`lt`/`le` |
| `exec` | `argsPrefix` | 非空字符串数组；`eq`/`ne` 表示 argv token 前缀及其否定，不含 argv[0] |
| `exec` | `cwd` | 同上，按字面路径比较 |

例如，下面是可以放入文件写规则中的合法 `Condition` 片段：

```json
{
  "and": [
    { "operation": { "eq": "delete" } },
    { "program": { "eq": "/usr/bin/python3" } }
  ]
}
```

该条件可以表示并通过校验。部署还要求目标 PEP Adapter 同时支持 operation 和 program
条件，不能为了生成目标计划而丢弃其中任意一个条件。

`Scalar` 可以反序列化字符串、整数和布尔值，但当前属性目录没有布尔属性，不能因为
存在这个枚举分支就使用通用布尔 context 字段。比较是“属性对字面量”，不是任意表达式
之间的比较。

### 2.2 历史与规模限制

`HistoryEvent` 描述文件动作、目标及该事件自身的可选条件，不能递归携带 `previous`。
历史 `and` 是逻辑合取，不表示事件顺序。源码注释为事实缺失、历史不完整保留了 unknown
语义，但当前路径尚无通用历史求值器，也没有已落地的策略历史持久化域。部署这类规则
还需要明确支持历史求值的 PEP 集成。

`specVersion` 必须是 `0.1`，规则数为 1–1024。条件/历史最大深度为 16，全策略共享
4096 个节点预算。路径必须绝对、最多 4096 bytes，拒绝 `.`/`..` 段、重复分隔符、
根目录以外的尾分隔符、NUL、home 展开及环境变量展开。Authoring glob 支持 `*`、`?`
及占完整路径段的 `**`；条件里的路径比较只接受字面路径，不接受 glob。
`description` 和 `because` 各最多 4096 bytes，拒绝 NUL。

源码：[模板校验](../../v2/crates/asc-policy-types/src/authoring.rs)、
[属性校验](../../v2/crates/asc-policy-types/src/authoring/condition.rs)、
[authoring 回归测试](../../v2/crates/asc-policy-types/tests/authoring.rs)。

## 3. 从策略表示到 PEP 策略的翻译

`TargetBindingAdapter::translate` 接收完整 Binding 快照。Translator 根据策略前端读取
原生 `PolicyTemplate`，或调用 `asc_policy_cedar::pst` 取得 Cedar PST，然后检查目标 PEP
能否表达策略语义，生成该目标接受的 DSL、规则或配置。
它不查询最新模板，不执行请求授权，也不进行部署 I/O。

`TargetBindingPlan` 包含目标格式及不透明内容；具体格式、容量、路径匹配与效果支持范围
由对应 Adapter 定义。合法但不受支持的语句使整个 Binding 翻译失败，不允许静默下发部分规则。

例如，以下原生策略描述对指定文件的删除限制：

```json
{
  "specVersion": "0.1",
  "rules": [
    {
      "effect": "block",
      "category": "file",
      "action": "write",
      "target": { "type": "file", "path": "/etc/agent/config.yaml" },
      "where": { "operation": { "eq": "delete" } }
    }
  ]
}
```

Translator 必须同时保留目标路径、删除操作和阻断效果。能否生成可下发配置，取决于目标 PEP
的能力；具体映射、生成结果和拒绝规则见[专属 Adapter 契约](AGENTSIGHT_CEDAR_TRANSLATION_zh.md)。

源码：[目标接口](../../v2/crates/asc-policy-target-contracts/src/lib.rs)、
[目标计划](../../v2/crates/asc-policy-types/src/target.rs)。

## 4. 分配、下发与执行

```mermaid
flowchart TD
    A[策略源码：JSON / Cedar] --> B[PAP 校验与 SQLite 存储]
    B --> C[Scope 快照与进程发现]
    C --> D[系统生成 Binding]
    D --> E[WorkQueue 与 BindingReconciler]
    E --> F[Translator：策略表示转目标规则或配置]
    F --> G[Deployment Client：请求准备与能力检查]
    G --> H[PEP 后端管理接口]
    H --> I[PEP 安装策略并实施防护]
    H -->|部署回执| G
```

1. 创建 Policy 只保存策略，不触发下发。创建 Scope 时解析指定的 Policy revision，保存
   完整快照；模板更新或删除不改变已有快照。进程实例由 Scope selector 和 Discovery 确定。
2. Discovery 为每个 Scope/策略/实例准入一个 Binding，固定 PID、start time、boot ID
   及 PID namespace。队列通知只携带 ID，Reconciler 重读权威状态并协调部署。
3. Translator 转换快照；Client 准备部署请求及目标引用。执行修改性目标 I/O 前，
   Reconciler 先持久化可能存在的目标责任，记为 `UNKNOWN`。
4. Client 按目标契约检查身份和运行能力，向 PEP 后端管理接口下发策略。
   后端需要时再编译或解析目标策略，然后安装相应防护。
5. Client 按目标契约核对回执，Reconciler 保存部署观测与 `READY` 状态；暂时性失败进入
   有界重试。删除 Scope 会异步清理目标，确认目标不存在后才能回收责任。

具体请求协议、成功回执和替换顺序由目标 Client 约定，见[专属 Adapter 契约](AGENTSIGHT_CEDAR_TRANSLATION_zh.md)。
目标规则生成、部署成功和实际 PEP 防护分别验证；真实拦截仍需要相应运行环境中的操作测试。

源码：[PAP](../../v2/crates/asc-pap/src/service.rs)、
[实例准入](../../v2/crates/asc-policy-repository-sqlite/src/pap.rs)、
[Reconciler](../../v2/crates/asc-pcp/src/reconciler.rs)、
[部署接口](../../v2/crates/asc-policy-target-contracts/src/lib.rs)。

## 5. Cedar 导入能力边界

评估区分两个问题：能否生成合法的原生 AST，以及选定的 PEP Adapter 能否翻译该 AST。
下表只列 AST 表达能力，具体翻译范围由各 Adapter 声明。这里评估的 Cedar/Dogwood
到原生 AST 的导入器尚未实现。

Cedar 的授权规则包括默认拒绝、forbid 优先及错误策略跳过；导入语句不会自动引入这些
策略集求值规则。参阅 [Cedar 授权过程](https://docs.cedarpolicy.com/auth/authorization.html)。

| Cedar 结构 | 能否生成当前合法 AST |
|---|---|
| 文件 `forbid`，字面目标及 delete 动作/条件 | 可以，需要显式动作/资源映射 |
| `permit` | 效果可以映射为 `allow` |
| 已支持属性与字面量比较的 `when` | 可以，需要映射已知属性 |
| `&&`、`\|\|`、`!`、多个 `when`、`unless` | 可用 `And`/`Or`/`Not`，多个子句用 `And` 组合 |
| principal 相等、类型、分组、属性条件 | Rule 内没有对应字段 |
| 实体层级 `in` 或跨实体属性比较 | 没有实体图和属性对属性操作数 |
| 固定标量集合的 `.contains(...)` 成员判断 | 可用 `Comparison::In`，需满足属性操作数限制 |
| 通用 `context`、record、set、算术、扩展函数、`has` | 没有承载这些结构的通用表达式/值模型 |
| `like` | 只能另行检查并约定支持的模式子集 |
| annotation、template slot | 没有规则 annotation/slot 字段，需外部保留或先实例化 |

导入 profile 必须声明实体/动作 namespace、哪个资源字段表示规范化文件路径，以及主体
如何绑定到可信进程分配。principal 与进程身份之间需要显式映射。Cedar 的实体 `in`
检查实体相等或层级成员关系；SecCore 的标量列表 `in` 检查字面量列表中的成员关系。
Cedar 的 `[...]` 构造无序 Set，有序 argv 前缀匹配需要同时保留位置和 token 值，
第 8.6 节的 `{index, value}` 表达实现了这一点。整数还需满足目标属性的 u32 范围。
这些边界来自当前 AST，以及 Cedar 的
[scope 语法](https://docs.cedarpolicy.com/policies/syntax-policy.html)和
[运算符定义](https://docs.cedarpolicy.com/policies/syntax-operators.html)。

### 5.1 一种可导入的语句形态

假设拟议的导入 profile 约定：`SecCore::Action::"file.write"` 表示文件写操作，
`SecCore::File` 的 ID 表示规范化字面路径，`context.operation` 表示可信操作类型，
那么下面的语句可以生成第 3 节中的模板：

```cedar
forbid (
  principal,
  action == SecCore::Action::"file.write",
  resource == SecCore::File::"/etc/agent/config.yaml"
)
when { context.operation == "delete" };
```

这里的 namespace/profile 是说明性约定，不是 SecCore 已注册 API。具体进程由 Scope
分配指定。该导入提取一条阻断规则，不表示 SecCore 已实现 Cedar 的完整授权结果。
例如，只有这条 `forbid` 的 Cedar 策略集仍会在其他请求上默认拒绝，而提取出的 SecCore
规则只增加指定限制。导入界面/契约需要明确这一边界。

## 6. Dogwood 导入能力边界

Dogwood 核心语法来自 Cedar，因此普通核心语句可采用第 5 节的受限映射。其时序语言及
information provider 需要额外能力；JSON AST 编码本身不提供这些运行时输入。
参阅 [Dogwood 核心语言](https://dogwood-policy.github.io/dogwood/guide/02-policy-language.html)。

| Dogwood 结构 | 当前 AST 边界 |
|---|---|
| 普通 Cedar 风格文件规则 | 同第 5 节 |
| 宏 | 用 Dogwood parser/schema 环境展开后再检查结果 |
| 固定字面量的简单历史文件事件谓词 | `HistoryEvent` 可描述事件形状，但不提供 Dogwood 时序语义 |
| `formerly within ...` | 没有窗口/时长节点 |
| `previous within ...` | 没有“紧邻前一个事件”的运算符；SecCore 的同名字段不是该运算符 |
| `since`、事件顺序、`exists`、`tp`、`count`、`sum` | 没有对应时序、绑定或聚合节点 |
| 历史与当前请求之间的同用户/资源关联 | 没有绑定变量及当前/历史字段引用操作数 |
| provider 调用及其输出字段 | 没有 provider-call 节点或通用动态属性 namespace |
| `guardrails { E }` | 可以去除语法包装，但 `E` 仍须落在允许的核心子集内 |

例如，Dogwood 可以要求用户在读取前一小时内登录。把该条件换成 SecCore 历史事件会丢失
时间窗口及与当前用户的关联；应报告不支持，而不是因为都有 `previous` 字样就导入。
参阅[时序表达式](https://dogwood-policy.github.io/dogwood/guide/04-temporal-expressions.html)。

Provider 调用需要参数、输出声明和运行时求值，移除 `guardrails` 包装不能消除这些依赖。
当前 AST 也无法引用任意 provider 布尔结果；需要属性契约和执行器，不能只添加一个 JSON
键。参阅 [information provider](https://dogwood-policy.github.io/dogwood/guide/05-information-providers.html)。

Dogwood 可以把时序/provider 检查降低成 Cedar context 中的生成字段，但这些字段仍需
Dogwood 的运行时 monitor/resolver 填充，导出的 Cedar 不一定自包含。
参阅 [API 与工作流](https://dogwood-policy.github.io/dogwood/guide/07-api-and-workflow.html)。

## 7. 早期导入方案的范围与验证

若选择导入既有 AST 的路线，首阶段可实现受限 Cedar/Dogwood 语句导入器，输出既有 `PolicyTemplate`。
受支持的删除规则无需扩展 AST/schema。能力报告应分开列出：

1. 能生成合法 AST 的语句，包括仅可保存、尚不能执行的规则。
2. 还能通过当前目标 Adapter 的语句。
3. 不支持的字段/表达式，以及必需的外部主体/资源映射。

导入不能静默丢掉 principal 条件、时序子句或 provider 调用。源位置与导入诊断可以保留在
AST 外，不需要为本次评估引入第二套策略模型。通用 Cedar 授权或 Dogwood monitor 支持
属于额外的运行时功能，超出语句导入范围。

第 5–7 节评估的候选导入器尚未实现，也不属于第 8 节选定的架构。现有
[authoring 测试](../../v2/crates/asc-policy-types/tests/authoring.rs)覆盖原生 AST 边界；
目标翻译测试见[专属 Adapter 契约](AGENTSIGHT_CEDAR_TRANSLATION_zh.md)。
后续导入器只需针对接受语句检查输出 AST，并检查不支持结构被明确拒绝；完整语言语义
等价不属于这里的验收目标。

## 8. Cedar 集成整体设计

本节作为当前本地设计约定。前期讨论见
[SecCore 集成 Cedar：剩余设计问题与待定选项](https://alidocs.dingtalk.com/i/nodes/gvNG4YZ7Jnxop15OCoadooMLW2LD0oRE)。
OS sandbox 请求决策路径已接入；更广的 PIP 与动态约束映射仍是目标设计。库接口见 8.6。

### 8.1 组件职责与两条处理链路

Cedar SDK 提供策略解析、schema 校验、结构化表示，以及针对具体
`principal / action / resource / context` 请求的授权求值。SecCore 负责定义系统操作的
字段语义、生成可信请求、管理策略与作用范围、选择防护目标，并把策略或决策落实到后端。
Cedar 原生授权结果是 Allow/Deny 与诊断信息；策略部署和业务处理流程由集成层承担。
参阅 [Cedar 授权接口](https://docs.cedarpolicy.com/auth/authorization.html)。

| 逻辑部分 | 承载的作用 | 实现位置或状态 |
|---|---|---|
| 策略前端与共享 schema | 原有 JSON 反序列化；Cedar 解析、类型校验与公共子集检查；定义 action/resource/context 的字段契约 | `asc-policy-types`、`asc-policy-cedar`；PAP 已接入 Cedar 准入 |
| PAP 策略管理 | 保存源码及 revision，关联 Scope，保留分配和 Binding 快照 | `asc-pap`、repository 管理双前端源码；策略组合待设计 |
| PDP 请求决策 | 加载适用策略，接收具体请求，按需组织 PIP 信息并执行授权 | `asc-pdp-runtime` 与 daemon sandbox 授权使用 PAP 选定策略；HTTP 凭据注入仍由 Gateway 编译器和数据面负责 |
| 部署编排 | 生成或更新 Binding、选择目标，由 Reconciler 驱动安装、更新、撤销与恢复 | 现有 Scope/Binding 与 `asc-pcp`；从授权结果生成部署输入仍待接入 |
| 后端适配 | Translator 负责目标能力检查与翻译；Deployment Client 负责后端协议和部署调用 | 支持原生 DSL 与 Cedar 删除、普通写和文件禁读的结构化翻译。Client 检查目标运行能力。 |
| PEP 与后端 PDP | PEP 捕获请求并落实决策；部分后端还包含自己的 PDP，持续判断系统操作 | 按 Hook、sandbox、系统调用拦截等具体场景确定；不能由 schema 推断支持情况 |

![AgentSecCore 策略管理、请求决策与部署](diagrams/CEDAR_ARCHITECTURE_zh.png)

图中框表示职责归属，箭头标注交互内容。PAP 与 PDP 可部署在同一个进程，后端也可集成
PDP 与 PEP。前端和 schema 是策略接入、请求构造及目标翻译共同遵守的契约。

**策略部署链路**：源码 → 前端校验 → PAP 保存 → Scope/Binding 快照 →
加载源码并生成内存表示 → 目标选择 → Reconciler 调用 Translator 与 Deployment Client →
后端管理接口 → 部署回执。它负责建立持续生效的防护配置。

**请求决策链路**：PEP 捕获当前调用 → 构造可信请求 → PDP 加载适用策略并决策 →
PEP 实施结果。普通工具或内容请求通常不需要逐次生成持久化 Binding。启动或 sandbox
场景若需要安装授权后的约束，则在允许执行前完成所需部署并确认回执。

动态策略生成模块向 PAP 提交候选策略；生成成功不等于请求获准。基础策略与动态策略的
组合规则决定 PDP 加载什么策略，尚不能靠合并所有 `permit` 保证基础权限上限。
单次 Cedar Allow 只针对当前请求，也不能直接推导出整个目录或一组操作的可下发权限。
授权结果到约束、Binding 的映射，以及“先安装再启动”所需的主体标识与时序，仍需设计。
现有 Binding 绑定已识别的进程实例，不能直接视为已经支持启动前授权。

OS 授权 PDP 处理 permit 上通过校验的告警、审批及命令改写 advice。PIP/Agent Hook 的具体检测事实本次不展开。

### 8.2 翻译、部署接入与协调

| 组件 | 输入与输出 | 当前实现对应 |
|---|---|---|
| Policy Translator（策略翻译器） | 读取 Binding 源码和 schema 引用，加载策略表示并翻译目标支持的子集；不承担部署 I/O | `TargetBindingAdapter::translate`；各 PEP Adapter 声明支持的原有 AST 与 Cedar PST 子集 |
| Deployment Client（部署客户端） | 输入目标计划，封装协议，执行安装、更新和撤销，返回回执 | `TargetDeploymentClient` 的 `prepare_apply`、`create`、`update`、`delete` |
| Reconciler（部署协调） | 调用 Translator 取得计划，再调用 Client；跟踪状态、重试与恢复 | `asc-pcp` 中的 Reconciler |

Reconciler 调用两个适配组件。运行时请求先由 PDP 判断，PEP 实施结果；需要安装约束时
才进入部署编排。同步授权入口不会因为新增 Cedar 而变成 Reconciler 的一次重试任务。

Client 的接收方是目标后端的**管理接口**：独立 PDP 可提供策略加载接口，集成 PDP/PEP
后端可提供统一规则接口，sandbox 可接收隔离与访问配置。每个 Client 的目标契约明确
安装位置与回执含义，不能把“翻译给 PDP 还是 PEP”当成所有后端共用的固定答案。
SecCore 以该接口的成功回执记录部署成功，具体生效保证由后端契约承担。

Translator 表示纯翻译组件；Adapter 包括 Translator 和 Deployment Client，翻译端口仍名为 `TargetBindingAdapter`。
职责对应参见[目标接口](../../v2/crates/asc-policy-target-contracts/src/lib.rs)和
[Reconciler](../../v2/crates/asc-pcp/src/reconciler.rs)。对于同时含文件和网络规则的 Cedar Binding，
daemon 对源码快照做一次校验，再将解析后的语法树（PST）按文件域和网络域分别交给对应的翻译器。

#### 8.2.1 Cedar 语义与后端能力

切换文件后端必须保持已准入策略的含义。新增文件条件或后端时，按下表确定责任归属。

| 要判断的事 | 负责方 |
|---|---|
| SecCore 能否接受这份源码？ | Cedar 前端检查语法、引用的 schema 和公共编写规则。PAP 据此保存源码，准入结果与选用哪个文件后端无关。 |
| 文件规则要求保护什么？ | 共享文件翻译逻辑从文件域 PST 提取操作、路径条件和排除项，保留原有的匹配、取反和转义语义。 |
| 所选后端能否完整执行规则？ | 该后端的 Translator 作出判断并生成计划。任何必要条件无法表达时，Translator 在部署前拒绝翻译。共享表达式解析层应独立于后端能力开关。 |
| 这台主机现在能否安装计划？ | Deployment Client 检查主机条件并报告部署结果。例如，目标路径缺失时仍可下发 Lua-LSM 策略；已有内存映射与策略冲突时会阻止部署。 |

例如，Cedar 的 `resource.path like "/work/*.txt"` 同时匹配 `/work/a.txt` 和
`/work/sub/a.txt`。Lua-LSM Translator 只接受 Cedar 策略，保留匹配条件并交由
内核模块执行。AgentSight Translator 当前拒绝这一通用模式。
混合 Binding 用例用同一份策略验证两种文件后端的翻译结果，同时核对 Gateway 收到的网络规则。[后端选择用例](../../v2/apps/asc-daemon/src/reconciliation/mixed_tests.rs)

共享解析器为两个后端提取同一组文件条件。例如，对 `resource.path like "/work/*" && resource.path like "*.txt"`，
Lua-LSM Translator 选取 `/work` 作为扫描目录，把两个条件都交给 Lua 匹配。
AgentSight Translator 遇到通用模式会在生成计划前拒绝翻译。

### 8.3 表示选择与剩余设计问题

原有 JSON 反序列化为 `PolicyTemplate`。Cedar 的 `validate` 接口校验源码，`pst` 在相同
校验通过后返回用于翻译的 SDK PST。接入方案让两个前端共用 PAP、Scope/Binding 与
部署生命周期。各 Translator 需要声明接受的表示；现有 PEP Adapter 处理
`PolicyTemplate` 和 Cedar PST；[目标契约](AGENTSIGHT_CEDAR_TRANSLATION_zh.md)列明支持范围。
不新增旧 JSON 转 Cedar、Cedar 转旧 AST 的公共转换层。第 5–7 节仅保留早期方案评估。

每个 Translator 都要处理所属域中的全部语句。只要有一个条件或效果无法按原意执行，
该 Binding 的计划生成就应失败，避免向任一目标下发不完整的策略。

| 设计问题 | 对应阶段 | 已确定与待定边界 |
|---|---|---|
| D1：系统防护语义映射 | 前端 schema、运行时请求构造、Translator | 文件/程序调用/整体网络字段已定义；删除/普通写翻译已接入现有 PEP Adapter；运行时字段可信来源、请求映射和授权结果到约束的接口待实现；Hook 契约另议 |
| D2：多 PEP 选择与协同 | 目标规划、部署编排、PEP 实施 | HTTP/文件混合部署使用 Gateway 和选定的文件后端，并汇总就绪状态。通用能力选择、替代关系及 Sandbox 协同仍待设计。 |
| D3：基础与运行时策略叠加 | PAP 组织策略、PDP 加载与决策 | 权限上限、组合方式、冲突、有效期、撤销后的恢复仍需单独设计；动态策略不能默认扩权 |
| D4：AST 与检查位置 | 前端准入、加载、Translator | 原生 `PolicyTemplate` 与 Cedar PST；PAP 校验并保存源码，`pst` 重新解析保存的 Cedar 源码；Cedar 文件翻译已接入现有 PEP Adapter |

Scope/Binding 选择 AgentSight 保护的进程。OS 授权 PDP 使用每次请求提供的逻辑 Subject 求值主体条件。

部署流程图展开策略部署链路。

![部署流程图](diagrams/CEDAR_POLICY_FLOW_zh.png)

AST 路线图展示选定方案与早期备选。选定方案先完成解析、schema 校验和公共支持范围
检查，再生成 PST 供 Translator 使用。创建/更新流程调用 `validate`，
加载并准备翻译时调用 `pst`。

![AST 路线对比](diagrams/CEDAR_AST_ROUTES_zh.png)

### 8.4 Policy 数据结构、内存 AST 与 SQLite

当前 [`PreparedPolicy`](../../v2/crates/asc-policy-types/src/policy.rs) 使用
`template: PolicySource`，保存原生 JSON 或 Cedar 原文及精确 schema 引用：

```rust
pub struct PreparedPolicy {
    pub policy_id: ResourceId,
    pub policy_name: String,
    pub revision: Revision,
    pub template: PolicySource,
    pub credential_bindings: Vec<CredentialBinding>,
}
```

| 类型或字段 | 用途 | 持久化约定 |
|---|---|---|
| `PolicySource::SecCore(PolicyTemplate)` | 保留原有 JSON 前端与语义 | 作为 `template` 的原生分支保存 |
| `PolicySource::Cedar(CedarPolicySource)` | `schema` + `text`，保存 Cedar 原文和精确 schema 引用 | 作为 `template` 的 Cedar 分支保存 |
| `CedarSchemaReference` | `schemaId` + `revision`，选择共享应用 schema | 随 Cedar 源码保存，进入 Scope/Binding 的策略快照 |
| `cedar_policy::pst::PolicySet` | `pst` 接口返回的 SDK 官方 PST | 翻译加载时生成；持久化保存源码 |

源码类型保留在 [authoring.rs](../../v2/crates/asc-policy-types/src/authoring.rs)和
[cedar.rs](../../v2/crates/asc-policy-types/src/cedar.rs)，保持独立于 Cedar SDK。
`pst` 接口返回 `cedar_policy::pst::PolicySet`。
`PreparedPolicy`、创建/更新 RPC、PAP 服务及存储快照均接收 `PolicySource`。
保存的 Cedar 源码可直接传给已有 `asc-policy-cedar::pst` 接口；
该接口按保存的精确 schema 引用重新校验源码并生成官方 PST。
PEP Translator 已在既有 Binding 翻译调用链中调用该接口。

RPC 的 Cedar `template` 形状如下：

```json
{
  "language": "cedar",
  "content": {
    "schema": { "schemaId": "seccore.system", "revision": 1 },
    "text": "forbid(principal, action == SecCore::Action::\"file.write\", resource);"
  }
}
```

创建/更新流程在冲突重试前调用一次 `validate`，成功后保存 `template`。
语法、schema 或公共子集校验失败时直接拒绝，不写库。部署加载时读取快照内的源码，
调用 `pst` 解析精确 schema、校验源码并生成内存 PST；将 PST 连同 schema 引用交给
Translator，应用 schema 版本仍以源码中的引用为准。两次调用各自解析输入。
持久化保存源码，加载方可在内存中保留 PST。

SDK 升级由依赖管理和回归测试验证；需要跨进程传递 AST 时再定义相应协议。
源码契约包含 `PolicySource` 的 `language/content` 输入及精确 schema 引用。

现有 Cedar Translator 消费公开语法树 PST，通过类型化 Rust 节点读取策略表达式。
源码封装携带共享 schema 定义的引用，由前端单独解析该引用。

当前 SQLite 的存储位置和约束见
[`table.rs`](../../v2/crates/asc-policy-repository-sqlite/src/table.rs)：

| 存储位置 | 当前内容 | Cedar 接入影响 |
|---|---|---|
| `policies.current_json` | 当前 `PreparedPolicy`；旧内容 revision 不单独形成历史表 | 将 `template` 扩展为源码联合类型 |
| `scopes.assignment_json` | 分配信息与完整 Policy 快照 | 快照保留当时的源码、Policy revision 与 schema 引用 |
| `bindings.spec_json` | 完整 `PreparedBinding`，含 Policy 快照 | 部署和恢复读取该快照，不跟随 Policy 最新版本 |
| `bindings.deployments_json` 等状态字段 | 部署责任、回执及清理所需状态 | 继续保存；不等同于完整 AST 或翻译计划 |

SQL 主键是 `policy_id`、`scope_id`、`binding_id`；Binding 还以 Scope、Policy 和进程身份
建立唯一约束，`scope_id` 有外键。Cedar 的 `File.path`、action 名、context 字段、枚举取值
属于源码/schema 的内容，当前没有作为 SQLite 列、索引或 key。应用 schema 改动通常不改
SQL 表结构，但仍需保持对应旧版本可解析、可执行。

`authoring::source_serde` 在 CLI、RPC 和快照边界统一读取裸 `PolicyTemplate` 或
`language/content` 封装；原生分支仍以旧形状写出，Cedar 保存封装。类型化解析拒绝
重复字段及未知语言。三处历史文件策略快照不需要改写，SQLite 存储版本保持 1。
HTTP 快照额外固定服务端 `credentialBindings: [{ruleId,pairId}]`，文件策略为空时省略，
作者请求不可提交派生关联。旧 Gateway 凭据快照明确拒绝，无迁移（见 §8.6.1）；新增 Cedar 数据
不能由旧二进制读取，回滚需保留升级前数据库。SQL `phase` 的取值写在 CHECK 约束中，
修改它需要存储迁移；这与修改 Cedar `WriteOperation` 枚举是两类变更。

### 8.5 Strands Box 的 schema 组织方式

以下对照基于 Strands Box 提交 `7cf6bad7728410c6c28cd7bebd802ff2e18af7ee`：

| 文件 | 职责 |
|---|---|
| [schema/actions.cedarschema](https://github.com/strands-agents/box/blob/7cf6bad7728410c6c28cd7bebd802ff2e18af7ee/crates/policy/schema/actions.cedarschema) | 定义内置实体、动作及各动作的 input/output 字段 |
| [src/schema.rs](https://github.com/strands-agents/box/blob/7cf6bad7728410c6c28cd7bebd802ff2e18af7ee/crates/policy/src/schema.rs) | 嵌入并解析 schema，组合 MCP 扩展，将运行时 Request 映射到 Cedar 请求并检查 schema 一致性 |
| [src/policy.rs](https://github.com/strands-agents/box/blob/7cf6bad7728410c6c28cd7bebd802ff2e18af7ee/crates/policy/src/policy.rs) | `Policy` 保存源码文本及来源；引擎加载时另行接收 MCP schema 片段 |
| [src/mcp_schema.rs](https://github.com/strands-agents/box/blob/7cf6bad7728410c6c28cd7bebd802ff2e18af7ee/crates/policy/src/mcp_schema.rs) | 从 MCP `tools/list` 生成工具动作和参数 schema |

可借鉴的是独立维护应用 schema，并让策略校验和运行时请求映射遵守同一份定义。
Strands Box 的 `action` 实际承载 `fs:delete` 等动作，具体路径和操作参数位于
`context.input`；principal/resource 使用固定实体。其 input/output 分组还服务于
Dogwood 事件派生，`events.dwschema` 属于该时序扩展。SecCore 需要按自身防护场景确定
字段及映射，不能仅因采用 Cedar 就继承这些约定。Scope/Binding 继续负责作用主体，
运行时使用 Cedar PDP 时，再由集成代码提供符合 schema 的 principal。

### 8.6 Cedar 前端库

[`asc-policy-cedar`](../../v2/crates/asc-policy-cedar/src/lib.rs)提供以下源码校验与 PST 投影接口：

| 接口 | 调用场景 | 成功结果 |
|---|---|---|
| `validate(&CedarPolicySource) -> Result<Vec<ValidationWarning>, CedarError>` | 创建/更新策略 | 非阻断的 SDK warnings；不生成 PST |
| `pst(&CedarPolicySource) -> Result<cedar_policy::pst::PolicySet, CedarError>` | 为 Translator 加载策略 | 通过相同准入校验后的 SDK 官方 PST |
| `project_pst(&PolicySet, PolicyDomain) -> Option<PolicySet>` | 动作域规划与翻译 | file 或 network SDK PST 视图；为空时返回 `None` |

`validate` 和 `pst` 要求原始文本和精确 schema 引用，解析 schema 和源码、检查公共支持范围，
并执行 SDK 严格校验。`pst` 独立完成校验，调用方无需先调用 `validate`。
`pst` 仅返回 PST；需要展示 warnings 的调用方使用 `validate`。
新增公共 validator 放在这条共享校验流程内部。

输入、schema 解析、语法或公共子集检查失败时结束调用；SDK schema 校验错误及被拒绝的
`InvalidActionApplication` warnings 通过 `CedarError::Validation` 汇总返回；
非阻断的 SDK warnings 在 `validate` 成功时返回。错误枚举区分失败类别，SDK 诊断保留
可获得的策略 ID 和源码位置。失败时不返回部分 PST。Translator 检查语义支持范围，Client 检查运行时能力。

`pst` 返回完整的 SDK 公共语法树。`project_pst` 根据资源约束和语句头的动作约束，将整条语句复制到匹配的视图。
`PolicyDomain::File` 识别 `file.read`、`file.write` 和 `file.exec`。
`PolicyDomain::Network` 识别 `network.use` 和 `network.send`，与语句是否带凭据注解无关。
显式动作列表中只要有一个动作匹配该视图，视图就保留整条语句，包括语句 ID、注解、effect 和全部条件。
仅含两个视图都不识别的动作时，语句只保留在完整 PST 中。未限定动作时，语句进入资源约束允许的每个视图。
投影直接借用 `pst(source)?` 返回的已校验 `cedar_policy::pst::PolicySet`。

AgentSight 翻译文件视图。PAP 登记凭据时使用 `http::registrations(&source)` 校验注解，
并识别每条凭据规则对应的真、假 Token 文件。凭据注解要求语句的 effect 为 permit、
动作为 `network.send`、资源为 `SecCore::HttpEndpoint`。
Gateway 编译 Scope 或 Binding 时，对选中的网络视图调用 `http::lower(&network_pst, &schema_ref)`。
Gateway 取规则中的固定 HTTP 方法集合与自身支持的方法集合的交集。如果某项限制可能影响受支持的请求，
而 Gateway 无法执行这项限制，它会拒绝整个视图。源码编辑和导出工具使用 `http::compile(&source)`
编译带凭据注解的语句中的完整 HTTP 规则。

Binding reconciliation 通过一次 `with_plan_builder` 调用生成全部 route 的目标计划。
组合层对每份 Cedar 快照只解析和校验一次，域投影、AgentSight 的 `translate_cedar_pst`
和 Gateway 翻译共用这一份 PST。HTTP lowering 直接读取 PST 语句，不再重建 SDK policy set。
独立消费者的源码入口仍校验自己的输入。`compile_binding(GatewayBindingView)` 接收 network
PST、schema、来源身份及已登记的凭据关联，不接收策略源码；输出的 `GatewayBindingPlan`
只包含来源元数据和已降低的 network 贡献。Client 接收 `agent-sec-gateway-binding/v2`，
拒绝原始混合 Binding 和旧内部 v1 载荷。保存的 Binding 快照及 cleanup 引用形状不变，
prepared request 字节本就不持久化。

Gateway 仍分两层处理：Scope execution 保留 `compile_scope`，按现有代理格式发布聚合 network
Plan；Binding deployment 核对收到的网络贡献与该 Policy 在规范 Scope 中的编译结果一致，
再挂接对应进程实例。运行时 Scope 检查仍独立编译规范存储快照。

`fixtures/reconciliation/mixed-file-network.json` 固定同一份混合源码和两端预期目标载荷。
daemon 测试覆盖生产分流、重试和清理；Gateway Runtime 的混合投递测试使用两端生产 Client，
捕获 AgentSight 请求和实际发布的 Gateway Plan，并核对两条部署记录及清理。Host 和 HTTP
transport 使用受控替身；这不等于 CLI/daemon 进程 E2E 或内核防护证据。

| 文件 | 职责 |
|---|---|
| `schema/seccore.cedarschema` | revision 1 实体、动作及各动作 input 字段定义 |
| `src/schema.rs` | 精确解析内置 schema 标识及版本 |
| `src/validation.rs` | 共用的解析、schema 校验及公共子集检查 |
| `src/lib.rs` | 源码校验、完整 PST 与目标视图接口、类型化诊断 |

revision 1 schema 覆盖文件访问、程序调用和整体网络权限，保留 `SecCore::File` 与
`file.read/write/exec` 命名。`file.exec` 继续表示程序调用，不是 Linux 文件系统 X 权限检查。
schema 1、2 的 `SecCore::Subject` 声明可选属性 `agentType`。schema 3 使用 `agentType` 和 `ownerUid`。具体进程身份由 Scope/Binding 管理。`SecCore::File.path` 表示具体文件或程序路径，不保存策略中的路径模式；
路径条件直接写在策略中。`SecCore::Network::"all"` 表示整体网络使用权限，
尚未定义主机、IP、端口或协议过滤。

| 动作 | 资源 | Context | 含义 |
|---|---|---|---|
| `file.read` | `File` | `input.program: String` | 发起请求的可执行程序路径 |
| `file.write` | `File` | `input` 下的 `program: String`、`operation: WriteOperation`，可选的 `mode`、`ownerUid`、`ownerGid: Long` | 写操作子类型及请求设置的 setattr 值 |
| `file.exec` | `File` | `input.cwd: String`、`input.arg_count: Long`、`input.args: Set<ProcessArgument>` | 程序调用，`resource.path` 为程序路径 |
| `process.spawn` | `Process` | 与 `file.exec` 相同 | 程序资源携带命令名和解析后的可执行文件路径 |
| `network.use` | `Network::"all"` | `{}` | 整体网络使用权限 |

`WriteOperation` 是枚举实体，取值为 `write`、`create`、`delete`、`rename`、`setattr`，
比较时使用如 `SecCore::WriteOperation::"delete"`。可选字段必须用 Cedar `has` 保护。
路径字符串和数值字段会做类型检查；路径规范化和 u32 值域仍需可信请求提供方保证，
`mode`、`ownerUid`、`ownerGid` 仅在 `setattr` 且确实请求修改对应属性时提供，缺失不代表零值。
schema 校验不提供这些运行时检查。`program` 仍是发起操作的可执行程序，
不是 Agent 类型，也不是即将启动的程序。

```cedar
forbid(principal, action == SecCore::Action::"file.write", resource)
when {
    resource.path == "/etc/agent/config.yaml" &&
    context.input.operation == SecCore::WriteOperation::"delete"
};
```

`ProcessArgument` 为 `{ index: Long, value: String }`。`args` 和 `arg_count` 均排除
`argv[0]`，index 0 对应 `argv[1]`。Cedar 的集合无序，通过位置字段保留参数顺序和重复值。
提供方必须传入完整参数列表：`arg_count` 非负，索引从 0 到 `arg_count - 1`，
每个索引恰好对应一条记录。参数截断或无法获取时，不得以空列表代替。
schema 类型检查不能保证这些跨字段约束，运行时请求映射尚未实现。

有序前缀通过多个位置匹配表达，不限制总参数个数。例如下面的策略允许追加尾部参数：

```cedar
permit(principal, action == SecCore::Action::"file.exec", resource)
when {
    resource.path == "/usr/bin/cc" &&
    context.input.cwd == "/workspace" &&
    context.input.args.containsAll([
        { index: 0, value: "-I" },
        { index: 1, value: "/workspace/include" },
        { index: 2, value: "-I" }
    ])
};
```

在满足上述完整参数约定时，这种表达对应原有 `argsPrefix` 的有序 token 前缀匹配。
若要求完整参数列表相等，还需限制 `context.input.arg_count`。
旧 `where.file` 可用 `resource.path` 表达，`cwd` 保留在 `context.input`。

前端接受非空静态策略集、主体条件、非空 `@id`、permit 上经过校验的 `@advice`
以及 forbid 上可选的静态 `@message`。仅 Sandbox PDP 使用该文案解释拒绝原因。
未知 schema 版本、模板 slot 和不支持的注解会被拒绝。各后端分别检查可执行的规则。

系统操作分别使用 `FileReadContext`、`FileWriteContext`、`FileExecContext`。
后续 Agent Hook 可以新增独立资源、action 和 context，必要时使用单独 namespace，
复用 `SecCore::Subject`。本次没有添加占位 Hook 实体、扫描 verdict、通用 JSON 字段或
schema 插件加载器。Hook 扩展仅在测试中定义，内嵌 schema 拒绝这些动作。

这是 V2 前端与策略管理契约。PAP/RPC 与源码快照已接入，测试将恢复的源码传给 `pst`；
现有 PEP Adapter 翻译受支持的 Cedar forbid 删除、普通写和文件禁读条件，Client 下发目标防护策略。
完整边界见[目标契约](AGENTSIGHT_CEDAR_TRANSLATION_zh.md)；sandbox 运行时请求使用 schema revision 1。
校验成功只证明前端接受该策略。SDK 解析前由非递归 scanner 限制源码 256 KiB、
嵌套及连续前缀操作符 64、每 statement 64 个 `if` 及 512 token；结构计数跳过字符串和
注释。平坦二元条件由 token 上限约束，不按操作符总数误判为嵌套。
凭据 lowering 另限制 AST 16 层/4096 节点；这些限额不代表运行时授权。

验收由 [`tests/validation.rs`](../../v2/crates/asc-policy-cedar/tests/validation.rs)执行：
`validate`/`pst` 准入一致性、warnings 返回、官方 PST 往返、文件与网络字段、
参数前缀决策、请求必填结构、测试用 Hook 扩展、
整组拒绝、schema 版本限定、principal 条件、
模板/注解拒绝及 schema 诊断。既有 policy-types fixtures 继续检查原生 wire format。
在 `src/agent-sec-core/v2` 下运行：

```bash
cargo test -p asc-policy-cedar -p asc-policy-types --locked
cargo clippy -p asc-policy-cedar -p asc-policy-types --all-targets --locked -- -D warnings
cargo doc -p asc-policy-cedar -p asc-policy-types --no-deps --locked
```

PAP 是创建/更新的直接消费者，CLI 进程测试覆盖 RPC 往返及拒绝行为。
SQLite contracts 覆盖三处快照、更新/删除后的修订固定及关闭重开后的 PST 加载。
撤销 Cedar 支持前需处理已有 Cedar 源码快照；本次未增加 SQL 迁移。

Sandbox PDP 将传入的类别映射到 `Subject.agentType`，对主体条件、`process.spawn` 和 permit 上通过校验的
`warn`/`escalate`/`transform` advice 求值。它通过 `pst` 加载 PAP 推导的当前有效策略集，
合并为一个 SDK `PolicySet` 后在进程内求值。PAP 纳入每份 v3 Policy 的完整原文。schema 1 和 2 继续要求所有语句都带显式 principal header，拒绝同一策略混用裸 header 与显式约束。
更新、删除和集合资格变化影响后续请求，手工 Scope/Binding 快照仍保留原 revision。
daemon 默认启用授权，无需独立配置文件；申请权限和 Cedar 共同确定有效权限，决定接收
期限固定为 60 秒。升级时移除 `--authorization-config`，并将必要的环境约束迁移为 Cedar。
旧 baseline/task 快照接口已删除。调整旧请求策略时须核对原来的交集语义：
合并集合中的 permit 可以增加授权，整个集合中匹配的 forbid 优先于 permit。
迁移见 [Sandbox 使用指南](../../../../docs/user-guide/zh/agent-sec-core/sandbox.md)，
决策与回执见 [Sandbox 授权设计](LINUX_SANDBOX_PEP_DESIGN_zh.md)。

### 8.6.1 HTTP 注入扩展

V2 HTTP 前端保留 `seccore.system@1`，
原生 JSON **文件**策略和既有 OS PDP 不变。revision 2（`schema/seccore-v2.cedarschema`）
新增 `SecCore::HttpEndpoint {host: String}`、含实际 `scheme/method/path` 的
`HttpRequestContext.input` 和 `SecCore::Action::"network.send"`。两个 revision 精确解析，
不得静默升级保存的 revision 1 引用。HTTP 注入降低为 Gateway plan，不进入 OS PDP，
也不提供通用网络 allow/deny 服务。

revision 2 部署源码允许凭据注入 permit 与独立的 `file.read`/`file.write` forbid 混写。
完整源码统一校验并保存；`project_pst` 返回 file 和 network PST 视图，部署按动作域分流。
AgentSight 翻译 file 视图，Gateway 通过 `http::lower` 降低 network 视图。
只要一条 HTTP 限制可能影响受支持的路由，即使它没有凭据注解，Gateway 也会在准入时检查它。

手工混合 Binding 保留该手工 Scope 的 Policy 快照，负责两端部署。每个 PEP 准备自己的计划，
Reconciler 在修改该目标前保存其清理责任。文件翻译失败或文件部署返回 `UNKNOWN` 时，
只要凭据校验通过，Gateway 仍可为该进程启用路由。`status.deployments[]` 分别报告两端结果。
两端部署均在当前 Binding revision 成功后，Binding 才进入 `READY`。
重试可能重新应用已成功目标；Delete 按目标原 Client 清理，保留未确认
移除的目标。这不是分布式原子事务，也不构成运行时防护证据。已支持的纯文件和纯凭据源码保持原行为，
Sandbox 请求授权不变。混合 Binding 复用已有 SQL 表。策略数据库的升级和备份要求见
[Policy CLI 指南](../../../../docs/user-guide/zh/agent-sec-core/policy-cli.md)。回滚到不支持混合部署的版本前，先删除
混合 Scope 并确认清理完成，再删除对应混合 Policy 记录，恢复所需旧策略及分配。

每条注入 permit 必须含六个注解：

```cedar
@modify("inject_credential")
@real_token_file("/secure/github-real")
@fake_token_file("/secure/github-fake")
@inject_header("Authorization")
@inject_format("auto")
@response_rewrite("true")
```

`auto` 要求指定 header 中恰好一次完整 fake；`basic` 匹配解码后的密码并保留用户名；
其它格式必须为含唯一 `{fake}` 的整值模板，如 `Bearer {fake}`。header、format 无默认值。
`@response_rewrite` 必须为精确注解字符串 `"true"` 或 `"false"`，降低为 Plan/Decision 的
必填 JSON bool；缺失、空值、旧 `buffered/none` 及其它值、孤立注解、inline Token 和未知
组合均拒绝。公共前端保留 `@id`、主体条件及合法 permit `@advice`；Gateway 单独拒绝
主体限制/引用、advice、forbid、slot 和任何未消费条件。

本内部终态以 ANOLISA `89fe4fec0` 为基线，结合 `46738d58d` Cedar 注入设计，并沿用
`46e2a8682` 流式行为。开启时仅重写实际注入响应的 headers、identity 正文和 trailers；
identity 匹配跨 chunk，仅保留有界未决尾部。gzip 等压缩正文原样透传，仍可能暴露 real。
关闭时所有响应字段不改写，请求注入独立。固定分块及 HTTP/2 队列限制在故障/超预算时
中止已注入流，不退回未经检查的响应、不整包缓存、不新增可配置限制；已发字节不可撤回。
详见[响应契约](V2_SECRET_GATEWAY_DESIGN_zh.md#43-响应改写)。Gateway 尚未对外开放，
这不是本轮运行验证通过记录。

Gateway 仅接受有界合取：精确 host、HTTPS scheme、method 字面相等/固定集合 contains、
path 字面相等/Cedar like。host 必填，省略 method 放宽至既有六种方法，省略 path 不增加
限制，不补写请求 GET 或 `/`。Cedar `*` 跨 `/`，不是原生分段 glob；实际 path 歧义、
HTTPS、Host/SNI/authority、退役检查独立于 permit。同一有效 pair/header/format/response
候选去重，不同指令冲突拒绝，不按首条优先或递归改写。无托管凭据的请求通过安全检查后
原样转发；托管 fake 即使位于未匹配 host/header/格式也不得降级为无凭据。无 fake 不注入。

前端校验是纯函数。两个文件注解必须是 daemon 主机的规范绝对路径；相对路径、`~`、
环境展开、NUL、`.`/`..` 在 I/O 前拒绝。凭据元数据校验及 root 授权完成后，管理入口安全读取
root-owned/private/regular/single-link 文件，一次登记配对。Store 原子登记；PAP 保存可信
非秘密规则→opaque pair ID 关联，Scope/Binding 与源码一起固定该关联，作者输入不可伪造。
路径只是导入来源，不是身份或轮换触发器。部署/恢复不得重读源文件；CAS 重试和回执丢失
须核对权威 revision/关联，不删除并发共享配对或假定提交成功。

Scope 可显式共用指定 fake；撤销一个不影响其它 Active Scope，最后 Active Scope 删除
永久 tombstone，包括零实例 Scope。恢复先核对全部 canonical 关联，再恢复缓存成员。
生成与登记共用等长可见 ASCII 校验：整串 `mismatch_count * 5 >= length * 4`，前缀及标点
均计入。本地 `key generate-fake` 默认 `--format auto`，独占创建 0600 输出且不打印 Token；
未知启发式明确失败。

原生凭据执行、KeyAdd、`gateway credentials` 及 RPC 全部删除。旧 Gateway 策略/Store/
plan/快照数据明确拒绝，不迁移、不覆盖、不推断转换。root pair list/remove 使用 opaque ID。
无 Scope 参数的 `gateway ca` 仅在真实 Gateway ready 时返回共享公开 CA 的 `{caBundlePath}`，
不提供 GitHub 环境映射。remove 返回 `{pairid}`，list 返回 `{pairids: string[]}`。
仅 `github.cedar` 资产覆盖八条 auto/basic REST/Smart HTTP 规则；source/raw/RPM 不交付
`github.json` 或 `github-policy.json` wrapper。八条规则均开启响应改写，包括流式
 git-upload-pack 响应。源码资产不自动注册：[`policy.rs`](../../v2/apps/asc-cli/src/commands/policy.rs)
的 `PolicyInput::template()` 缺省以 `--language cedar` 读取 raw Cedar，不依据文件扩展名
推断格式，将 UTF-8 原文完整保留在 Cedar envelope 中。可选 `--schema-id`、`--schema-revision`
指定 schema；省略值使用 `embedded_reference()`（`seccore.system`、revision 1）。
HTTP 凭据 Policy 输入使用 `--file github.cedar --schema-revision 2`，不会隐式选择 revision 2。
无效 UTF-8 被拒绝，raw 与 JSON 文件读取均保留 4 MiB 上限。`--language json` 选择原生
JSON 模板或 Cedar envelope，禁止两个 schema option，并保留 `source_serde::from_slice`
类型化解码及重复键拒绝。
[`PermissionInput::parse`](../../v2/crates/asc-pep-runtime/src/permissions.rs) 仍是独立的
revision 1 OS 权限输入路径。详见 [Gateway 契约](V2_SECRET_GATEWAY_DESIGN_zh.md)。

### 8.7 Schema 版本与策略加载

| 版本 | 标识什么 | 何时变化 |
|---|---|---|
| SQLite 存储版本 | 表、索引、约束与持久化格式的迁移 | 数据库结构或旧数据升级需要变化时 |
| Policy `revision` | 某一条 Policy 的内容版本 | 修改名称、源码或其 schema 引用时生成新 revision |
| `schemaId` + schema `revision` | 应用字段、动作、类型及含义的一份固定契约 | 发布改变了这些定义的新 schema 时 |
| Cedar SDK 依赖版本 | 编译使用的 SDK，由 Cargo 依赖和 lockfile 固定 | 依赖升级时；不放入 AST，也不作为应用 schema 选择依据 |

`seccore.system@1` 是整个应用 schema 的版本，不是 `SecCore` namespace 的独立版本。
后续 Hook 可增加 namespace，但仍随同一份 schema 发布，无需在每个 namespace 上增加
版本。只有实际需要独立发布时，才另行设计独立 schema 标识与组合规则。

计划把以下元数据放在 schema 文件约定的 `SecCore` namespace 上，由 SecCore loader
读取，作为整份 schema 的身份；这里省略实体和 action 定义：

```cedar
@schema_id("seccore.system")
@schema_revision("1")
namespace SecCore {
    // Entity and action definitions belong here.
}
```

Cedar 支持 [namespace 注解](https://docs.cedarpolicy.com/schema/human-readable-schema.html#namespace)，
但 `schema_id`、`schema_revision` 是 SecCore 定义的约定，Cedar 不会自动据此选择版本或迁移
策略。**当前代码在 `schema.rs` 中定义常量；文件注解及元数据读取属于后续实现。**
Schema 元数据与策略注解分别约定处理规则。

进入前端的 Cedar 文本必须携带 `CedarSchemaReference`。创建界面可以预选当前版本，但
在提交、校验和存储前须形成明确引用；更新未改变 schema 引用的策略继续使用原版本。
Cedar parser 根据语言语法解析文本，应用 schema 用于后续类型校验，二者不应混称为
“按 schema 解析语言”。`load_schema` 以 `SCHEMA_ID` 和 `SCHEMA_REVISION` 校验引用，再加载内嵌 schema。以下是持久化及文件元数据接入后的加载流程：

1. 读取已保存源码中的精确 `{schemaId, revision}`，查找受支持的 schema；不存在则拒绝加载。
2. 校验 schema 文件元数据与引用一致。SDK 解析文本并按 schema 校验类型；SecCore 检查
   公共支持子集。
3. 翻译路径将 PST 与 schema 引用交给 Translator。Sandbox PDP 已从校验后的 PST
   重建 SDK 可求值的 `PolicySet`，按 revision 1 构造请求；schema 文件元数据仍待接入。

保持旧 schema 引用时不应原地改写已发布定义；修改引用则产生新的 Policy revision。
仅更新 Policy 当前记录不会更新已有 Scope/Binding 快照，升级须另行更新分配并完成部署。
增加 Hook/action 也需重新校验未限制 action/resource 的策略，不能一概视为无影响扩展。
参阅 [Cedar 策略校验](https://docs.cedarpolicy.com/policies/validation.html)。

只要存储封装与 SQL 约束不变，发布应用 schema 新版本通常无需升级 SQLite 存储版本。
但 PAP 接入校验、PDP 加载和 Translator 都需要检查自身支持的版本，不能仅依赖最终 PEP
兜底。Schema 文件元数据也不能替代 Policy 中的引用：前者说明“这是什么定义”，后者说明
“这条策略使用哪份定义”。

### 8.8 Translator 兼容范围与旧前端退出

Translator 分开声明两类能力：理解哪些应用 schema 版本，以及在这些版本下支持哪些
action、字段、表达式和效果。支持一个 schema 版本不代表支持其中所有策略。
例如新版只增加 Hook 定义，文件 Translator 经验证后可共用实现并声明支持两个版本，
但仍拒绝 Hook 规则；字段改名、含义变化或匹配语义变化则需要实现对应处理或拒绝。

不要求每个 Translator 永久兼容全部历史 schema。对仍由该目标负责部署、恢复或更新的
Binding，必须保留其版本支持，或先完成显式迁移和目标重新分配。启动恢复遇到不支持的
版本要报告失败，不能把旧策略当成最新版本或丢掉规则。仅允许旧部署继续运行不代表
已经具备重建和更新能力。

原有 JSON 前端可以后续废弃：先限制新建原生策略，保留已有策略的读取、部署恢复和删除；
待相关 Policy、Scope/Binding 快照不再使用原生分支，并确认回滚和历史数据读取需求后，
再移除 `PolicySource::SecCore` 与对应翻译支持。退出过程不依赖自动 JSON → Cedar 转换；
策略替换需要按所选后端验证语义与部署结果。

### 8.9 当前完成范围与后续接入顺序

| 部分 | 当前状态 | 下一步 |
|---|---|---|
| 类型与 Cedar 前端 | 源码联合类型；精确内置 revision 1、2；`validate` 返回非阻断 warnings，`pst` 校验并返回 SDK PST；revision 2 HTTP 注入终态使用两值响应开关 | schema 文件元数据及读取；保持公共子集诊断；单独验证最终 HTTP 实现 |
| Policy/PAP/RPC/SQLite | `template: PolicySource`；Cedar 准入和源码持久化；历史文件请求与三处文件快照兼容；HTTP 快照固定 pair 关联，旧 Gateway 数据拒绝且不迁移 | 保持版本与快照契约 |
| 策略加载与目标翻译 | 保存的 Cedar 源码经 `pst` 加载。现有 PEP Adapter 翻译和部署删除、普通写和文件禁读规则。 | 按声明边界验证真实后端防护；逐目标扩展支持范围 |
| Sandbox 运行时授权 | PAP 当前版本读取、OS 授权 PDP、五态、本地 PEP 审批/执行与检查写入的回执 | 按最终修订确认 Linux 和 CI 结果；保留独立的 Binding 部署语义 |
| Agent Hook/PIP | 内置 schema 尚未支持 | 另定资源、动作、请求字段与检测契约，再发布对应 schema 版本 |

Sandbox PDP 读取 PAP 当前策略，AgentSight 适配器部署其支持的文件保护规则。
版本检查贯穿准入、加载与翻译。不先引入外部 schema 注册服务、
持久化 AST 缓存或通用旧模型转换器。

实现时的关键验证包括：旧 SQLite 快照仍可读取和恢复；Cedar 创建拒绝未知 schema 与不支持
语义；重启按快照原版本加载；目标不支持时整组拒绝；Policy 更新不隐式改变已有 Binding。
请求授权、部署成功和实际 PEP 防护分别验证，不以编译通过或写库成功替代后两者。
