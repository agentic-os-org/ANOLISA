# AW 配置参考

[English](../../en/aw/configuration.md)

本文说明当前配置校验器接受的字段。起步模板、可用能力及 Agent
使用流程见[用户指南](../../../user-guide/zh/aw/index.md)。

[随包 Schema](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/configuration-v1alpha1.schema.json)
定义公共字段结构，Rust 校验器另行检查引用及字段之间的关系。本地 Host 负责
Provider 发现与准入，所选 Adapter 在绑定前执行原生准备检查。框架版本作为运行元数据记录。
`aw config validate` 检查结构、引用与能力组合，无需安装框架；`aw run` 检查已安装入口，
检查原生注册合同。插件与 SDK bridge 需要就绪回执；SDK 工厂和回调继续检查所需接口
与协议字段。Qoder CLI 使用原生命令 Hook，无启动回执。
[已验证组合](native-agents.md)列出原生测试基线。四框架可运行示例见[组件接入教程](integration.md)。

## 短能力策略（显式启用）

使用 `aw config init --short` 同时创建 `aw/v1alpha2` 用户策略和独立的部署绑定。
在用户维护的文件中选择要启用的能力。

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    shell_scan: enforce
  tokenless:
    tool_output_compression: best_effort
```

按已安装的 Provider ID 选择能力。`providers: {}` 表示不启用能力。
可通过 `hooks` 在指定事件追加本地命令或已绑定的 Provider 操作。例如：

```yaml
hooks:
  tool.before:
    - id: local-guard
      command: ["/etc/aw/hooks/check"]
      tools: ["shell"]
      mode: enforce
```

生成的绑定默认把策略文件扩展名替换为 `.deployment.json`，例如与 `aw.yaml`
同目录的 `aw.deployment.json`。部署使用其他位置时传入 `--binding FILE`。
绑定使用 [aw-deployment/v1alpha1 Schema](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/deployment-v1alpha1.schema.json)：

| 字段 | 合同 |
| --- | --- |
| `configuration` | 完整的绑定 `aw/v1alpha1` 配置，包含目标 argv、Provider transport 和 backend 位置；`spec.events` 必须为空 |
| `capabilities.<provider>` | 随 Provider 安装的能力清单快照 |
| `targets.<id>.shell_tools` | 应用或入口绑定的 `{native_name, provider_name, input_pointer}` 列表；只有显式允许目标映射的 Adapter 接受，目前为 AgentScope、Codex 和通用 `sdk` |

Adapter catalog 提供默认 Shell 映射和获准的结果槽。同一声明驱动原生选择器、
Provider 命令提取和原生结果投影。AgentScope 应用在接入时绑定一次实际 Toolkit
Shell 工具。Codex 部署通过目标绑定选择字符串 `/command` 或协作 `/cmd`；
命令数组和 `apply_patch` 不会被静默归类为 Shell 命令。

通用 SDK 目标绑定两个工具回调上报的名称。例如，`run_shell` 的输入为
`{"command":"pwd"}` 时，绑定为
`{native_name: run_shell, provider_name: run_shell, input_pointer: /command}`。
目前允许目标自定义映射的入口会把工具名原样传给 Provider。多个目标可以共用一个
Adapter，分别绑定各自的 Shell 工具。LanguageSource 启用输出压缩时，Python
需要设置 `replace_result=True`，JavaScript 需要设置 `replaceResult: true`。
ProfileSource 需要在工具执行后的切点声明结果替换能力。

Provider 将 `capabilities.json` 安装到 `share/aw/providers/<provider>/`。
清单声明支持的模式、工具类别、事件与操作的绑定及私有配置。初始化将清单写入部署快照，
后续编译可离线进行。仅依赖工具标识和输出的 `tool.after` 绑定可声明 `optional_tool_input: true`。当所有结果步骤都支持省略参数，且没有前置或权限步骤时，Hermes、Pi、DeepSeek Harness 和 Qoder SDK 将超过 256 KiB 的回调参数投影替换为 `{"aw_input_omitted":true}`。原生工具仍收到完整参数。更新部署快照后，新清单声明生效。编译器按框架 Shell 方言填充模板中的 `$shell_tools` 和 `$input_pointer`。
本地 Shell Hook 按工具名匹配。只有共享的 Provider 模板需要为同一工具名指定唯一参数路径时，
各目标才需要使用相同路径。

清单中的绑定 ID 只需在所属能力内区分。编译器通常用 `Provider ID.能力名.绑定 ID`
作为步骤 ID。名称存在歧义、超长或步骤按目标分组展开时，编译器使用摘要生成 ID。
通过 `aw config show --agent TARGET` 可查看实际步骤 ID。

Shell 扫描只在 `tool.before` 调用 `scan_code`。输出脱敏只在 `tool.after` 调用
`scan_tool_output`。压缩仅支持 `best_effort`，在 `tool.after` 调用 `post_tool`。
包含强制步骤的事件为必需事件；仅含可选步骤的策略使用原生回退。可选改写失败时返回原始结果并记录故障，
强制改写失败时扣留未经检查的输出。唯一的结果改写步骤始终最后执行，重复声明改写权会导致校验失败。
其余步骤依次执行 Provider 强制步骤、自定义强制步骤和可选步骤。

可在同一策略中调用本地命令和部署已绑定的 Provider。以下步骤对目标的 Shell 工具执行命令检查，
并通过 `metrics` Provider 记录读取操作。

```yaml
hooks:
  tool.before:
    - id: check-shell
      command: ["/opt/hooks/check-shell"]
      effect: block
      reason_code: shell_denied
      tools: [shell]
      mode: enforce
  tool.after:
    - id: measure-read
      provider: metrics
      operation: measure
      effects: [observe]
      tools: ["native:qoder:Read"]
      mode: best_effort
```

本地命令遵循 AW 布尔 Hook 协议，可执行文件须使用绝对路径。`tools: ["*"]` 选择全部工具。
原生用户 Hook 可以修改未受前置强制检查约束的工具参数。对选中的工具，检查后的参数持续绑定到分发环节。
可选 Provider 的发现或私有配置校验失败时，Host 记录故障并在本次任务中跳过该 Provider。

没有绑定时，`aw config validate` 校验用户文档。默认或显式绑定存在时，还会校验
展开结果，并报告 `policy_source_sha256`、`policy_mapping_sha256`、`provider_versions`
和有效 JSON 的 `config_revision`。`aw config show --agent TARGET` 显示该目标投影后的
Hook requirements 和有效 revision。Descriptor 与 Service revision 使用展开后的字节；
策略原文摘要单独保留。旧文档保留原始字节 revision 语义。

## 配置字段

唯一接受的外层为 `apiVersion: aw/v1alpha1`、`kind: AWConfiguration`、
`metadata: {name: ...}` 和 `spec: {...}`。不接受或自动迁移早期草案的平铺
`api_version`/`name`。`status`、已安装绑定、revision 和能力状态不属于用户输入。
下表除明确标注外，所有字段均在 `spec` 内。

| 字段 | 合同 |
| --- | --- |
| `metadata.name`（在 `spec` 外） | 配置身份；1 到 128 个 ASCII 字母、数字、`.`、`_` 或 `-` |
| `daemon.startup` | `on_demand` 启动或复用匹配服务，`external` 要求服务已存在；校验时均不启动进程 |
| `daemon.endpoint`、`daemon.state_dir` | 必填非空字符串；`auto` 选择按配置区分的私有位置，显式路径必须为绝对路径并指向同一 `aw.sock` |
| `execution.guarantee` | 仅 `native_hook`，不提供 OS、final 或 protected 保证 |
| `execution.explicit_hooks` | 短策略编译器将其设为 `true`，仅订阅已配置的 Hook。空策略不安装默认工具观察回调。省略该字段时沿用 Adapter 的默认观察行为。 |
| `execution.default_event_budget_ms` | 必填正整数共享事件预算，各步骤不会获得重新开始的预算 |
| `audit.enabled`、`audit.payload` | 本版本固定为 `true`、`metadata_only`；服务持久保存执行元数据 |
| `agents.<id>.adapter` | `qwenpaw`、`qoder`、`qoder-sdk`、`openclaw`、`deepseek-harness`、`hermes`、`pi`、`claude-sdk`、`codex`、`agentscope` 或 `sdk` |
| `agents.<id>.shutdown_grace_ms` | 外部信号退出宽限，1..120000 ms，默认 2000；见[生命周期](deployment/lifecycle.md) |
| `daemon.limits` | 常驻服务的并发上限，字段及默认值见[容量配置](deployment/lifecycle.md#服务并发预算) |
| `agents.<id>.argv` | 非空程序/参数数组；首项不可为空，不隐式调用 shell 或插值 |
| `agents.<id>.qoder.sequential` | `adapter: qoder` 专属的可选布尔值；将生成的原生组标为顺序执行，false 不覆盖其他匹配组 |
| `providers.<id>.protocol` | 缺省为仅执行 invoke 的 `aw-hook/v1alpha1`；显式 `aw-provider/v1alpha2` 保留结构化消息，`native-hook/v1alpha1` 保留原生回调字节 |
| `providers.<id>.transport` | `{type: stdio, location: agent, argv: [...]}`，在已绑定的 Agent 上下文中启动单次调用进程 |
| `providers.<id>.timeout_ms` | 单次调用上限正整数；运行时还须受事件剩余预算约束 |
| `providers.<id>.max_output_bytes` | stdout 上限正整数，由命令执行器落实 |
| `providers.<id>.config` | 结构化 Provider 必填的私有 JSON 对象；原生 Hook 必填空对象；布尔 Hook 省略或填空对象 |
| `events.<name>.enabled` | 已声明事件必填布尔值；省略事件等同关闭 |
| `events.<name>.required` | 默认 `false`；关闭事件不能标为必需 |
| `events.<name>.budget_ms` | 可选正整数，覆盖默认事件预算 |
| `events.<name>.approval_timeout_ms` | `tool.before` 或 `permission.request` 等待人工答复的时限，100 至 300000 毫秒，默认 60000 毫秒 |
| `events.<name>.steps` | 必填有序数组；空数组不调用 Provider |
| `events.<name>.match.agents`、`steps[].match.agents` | 可选的非空目标名称列表，名称须在 `spec.agents` 中声明且互不重复。省略时，该层选择全部目标。 |
| `events.tool.before.match.tools`、`events.tool.after.match.tools` | 可选非空选择器数组；省略表示全部原生工具，`['*']` 不与精确选择器混用 |
| `events.tool.before.guard` | 可解析并校验对 `security.violation` 的引用；当前运行时准入拒绝，配置中请勿设置 |
| `steps[].id`、`steps[].enabled` | ID 在事件内唯一；enabled 默认 `true` |
| `steps[].provider` | 已声明的 Provider ID，协议必须与步骤形态匹配 |
| `steps[].match.tools` | 工具前后步骤可填的工具选择器数组；与事件选择器取交集；省略表示全部工具 |
| `steps[].operation` | 布尔 Hook 缺省为 `invoke`（唯一支持值）；结构化 Provider 必填操作名，与发现结果校验 |
| `steps[].native` | 空对象，选择原生回调执行；与 `operation`、`effects` 互斥 |
| `steps[].effects` | 必填非空、不重复列表；布尔命中时请求全部效果，结构化 Provider 用作准入上限；原生步骤不填 |
| `steps[].reason_code` | 仅布尔 Hook 可填的命中原因；1–128 个 ASCII 字母、数字、`.`、`_` 或 `-` |
| `steps[].on_error` | `report`、`block` 或 `withhold_result`，受事件时机约束 |

Agent/Provider ID、步骤 ID 和操作名与 `metadata.name` 使用相同语法。数值限制
为 1 至 4,294,967,295 的整数。Agent、Provider、每事件步骤均不超过 128 项，
每条命令不超过 128 个参数。程序之后的空参数保留；参数、地址/目录字符串拒绝 NUL。

公共对象拒绝未知字段，仅 Provider `config` 接受私有字段。关闭的步骤同样检查
Provider 引用与步骤 ID 重复，避免启用时才暴露引用拼写错误。默认值是合同语义，
解析器不会将它们填入原始文档。

## Claude SDK 模型网关

每个目标的 `claude_sdk.model_transport` 默认为 `relay`，由转发层在模型连接上核对工具身份与结果顺序。
设为 `direct` 后，受信任的 Claude CLI 直接使用已配置的网关。两种模式均执行下述 HTTP 主机授权，
并保留 AW Hook 和托管 MCP 的准入检查。

Claude Python SDK 常驻 worker 的 `ModelRelay` 默认只允许 `localhost`、`127.0.0.1` 和 `::1` 使用 HTTP。
同一目标下的一次性前台 worker 直接使用原生客户端或 `CheckedClient`，其请求不经过这层检查。
要接入可信的 HTTP 网关，请在 `spec.agents` 下对应的 `adapter: claude-sdk` 目标中添加以下配置。

```yaml
claude_sdk:
  allow_plaintext_http_hosts: ["llm-gateway.internal:8080"]
```

空列表表示没有额外授权。单独的主机名匹配该主机的所有端口，带端口的条目只匹配指定端口，HTTP 缺省端口为 80。
ASCII DNS 名匹配时忽略大小写，保留末尾点。`gateway.internal.` 和 `gateway.internal` 需要分别授权。
网关也可使用 IPv4 或 IPv6 地址，IPv6 指定端口时要加方括号。
`aw config validate` 会拒绝通配符、CIDR 和 URL。

将原生 `ANTHROPIC_BASE_URL` 指向网关。HTTP 会以明文传输模型凭据和请求数据。
转发层遵循 `HTTP_PROXY` 和 `NO_PROXY`。要直连示例网关，可设置 `NO_PROXY=llm-gateway.internal`。

修改列表后请重启 worker。若 `ResidentClaude.from_config` 使用 Deployment Descriptor，请从同一配置重新生成
Descriptor 并以只读权限（例如 `0400`）部署，再启动 worker。移除授权并重新部署后，转发层会重新要求该主机使用 TLS。

## Qoder SDK 执行资产

在 `qoder-sdk` 目标的 `agents.<id>.qoder_sdk` 下设置这些字段。
应用无需执行扩展时，可全部省略。

| 字段 | 接入方式与限制 |
| --- | --- |
| `sites` | `global`、`cn` 的非空去重列表，第一个区域为默认值；省略时为 `[global]`。在应用目录安装对应 SDK 包。 |
| `command_wrappers` | 最多 16 个原生 Bash 消费者授权。每项为 `{path, sha256}`，使用普通文件的绝对路径和 64 位小写十六进制 SHA-256。 |
| `runtime_preloads` | 最多 16 个受信任 Worker import 授权，文件格式与上项相同。 |
| `runtime_launchers` | 最多 16 个 `{path, sha256}` 授权，用于 Pilot/runtime wrapper；用于普通常驻 Query。 |
| `declarative_plugins` | 默认 `false`；为使用受管 Daemon 的普通常驻 Query 接入本地角色、Agent、命令和 Skill 资产快照。 |

每个授权文件最多 16 MiB。将 wrapper 和 preload 固定在镜像中。
AW 在 SDK 探测前验证文件，并在每个 Query 重新检查；不匹配时拒绝启动。
这些限制统计安装资产，Query 和工具调用的累计次数没有此上限。修改资产或区域后重启 worker。

Bridge 的 `startDaemon`、`createQuery().options` 和 `createSdkMcpServer` 接受
`awSite: "global"` 或 `"cn"`。Query 省略区域时继承受管 Daemon 的选择；显式选择不同区域会被拒绝。

### Worker import

`startDaemon` 的 `executableArgs` 接受成对的 `--import` 与已授权 preload 路径。
若提供 `pathToQoderCLIExecutable`，它须指向对应 SDK 包的官方 Worker，或普通常驻 Query 中已授权的 `runtime_launchers` 文件。
其他 executable 或 transport 替换会被拒绝。固定 Worker-thread transport 忽略
`executableArgs`，因此直接 Query 拒绝该选项；需要 import 时使用受管 Daemon。

### 声明式插件快照

启用 `declarative_plugins: true` 后，通过原生
`options.plugins: [{type: "local", path: "/absolute/plugin"}]` 传入本地插件根目录。
使用元数据 manifest 与声明式 Markdown；Agent 的 `tools` 工具选择受支持。
AW 拒绝可执行插件 Hook、MCP/settings 重定向、shell 插值、`permissionMode`、
`allowed-tools`，以及 Skill/命令 frontmatter 中的 `context` 和 `agent`。
未知或有歧义的 frontmatter、符号链接也会被拒绝。可执行行为改用受管 SDK Hook 或 MCP 工厂。

| 快照资源 | 每个 Query 的上限 |
| --- | --- |
| 所有插件根目录下的文件与目录 | 共 10,000 个条目 |
| 内容总大小 | 128 MiB |
| 插件根目录以下的目录深度 | 64 层 |

AW 强制设置 `skills.disableShellExecution: true`，并在释放首个提示前确认原生设置。
直接 Query 无法确认有效设置，因此拒绝此配置。Reloadable 启动在 SDK 探测前拒绝插件快照和命令 wrapper。
此配置已在 SDK 1.0.56 / Worker 1.1.78 验证。其他版本需保留原生设置与收尾接口，升级 SDK 后须重新验证。

原生工作与回调确认排空后，AW 删除快照。清理未确认时保留快照和 scope 所有权，排查原因后重启 worker。
原生命令消费者还需要显式审批与完成确认，见 [Qoder SDK 工厂](agents/qoder-sdk.md#原生-bash-命令消费者)。

## 缺省布尔 Hook

Provider 省略 `protocol` 时选择 `aw-hook/v1alpha1`，步骤省略 `operation` 或填
`invoke`。Host 在本地校验准入，不调用 `describe`/`validate_config`。命令只接收
标准化事件，以退出码 0 返回一个 JSON 布尔值。true 时 AW 投影步骤的全部 effects
和可选 reason code，false 时不请求效果，关联字段由 AW 内部处理。非零退出、超时、
stdin 未完整交付、非法或超限输出仍为错误，由 `on_error` 处理。stdout 同时受
32 字节和配置上限约束。已有显式结构化和原生协议行为不变。
见[布尔脚本示例](providers/hooks.md)。

## 原生命令与运行支持

原生步骤使用 `native: {}`，引用 `native-hook/v1alpha1` Provider。它们不执行
`describe` 或 `validate_config`，收到原生回调的完整输入，将字节输出和退出状态
交回 Adapter，不声明结构化 AW 效果。CLI 方言的非零退出仍是原生结果；Pi 将
非零/信号退出和非法原生指令视为 callback 故障，与超时、输出超限一样按 `on_error`
处理。为一个框架编写的原生命令不会自动跨框架适配。当前 Qoder
原生 AW 注册回调保留原始字节。获准的结构化输入替换会更新 Host 交给后续策略和原生步骤的视图；
任意原生命令改写及审批流程沿用既有约束。
输入变化会被拒绝，并按受影响步骤的 `on_error` 处理。

对于 Claude SDK `PreToolUse`，原生命令 exit-0 的
`hookSpecificOutput.permissionDecision: deny` 与 exit 2 使用同一 veto 路径，
包括可选原因和提前事件关闭。这不开放原生批准或输入改写。

静态校验与库级 `aw-provider`、`aw-core`、`aw-host` 准入 `session.start`、`session.end`
（`observe`）、`input.submit` 与 `turn.stop`（`observe`/`block`）、`tool.before`
（`observe`/`block`/`ask`/`replace_input`）、`tool.after`（`observe` 或唯一且最后的结构化
`replace_result`），以及 Adapter 提供经检查交付边界时的 `security.violation`
（`observe`/`block`）；`tool.before` 和 `tool.after` 同时支持原生步骤。内置 Agent
能力 profile 与 `aw run` 派发当前覆盖 `input.submit`、`tool.before`、`tool.after`
和 `security.violation`，`session.start`、`session.end`、`turn.stop` 待后续原生 Source
接入。布尔/原生步骤不能请求结构化输入或结果替换。Qoder CLI 将工具 Hook 分别映射到 `PreToolUse` 和成功后的 `PostToolUse`，尚未
接通失败工具。运行时仍拒绝其他已识别事件、guard 和更强执行保证。
Qoder、Qoder SDK、OpenClaw、QwenPaw、Hermes、Pi、Claude SDK、Codex CLI 与显式 AgentScope 工厂均有启动 Adapter；
已验证基线、入口及 after 事件覆盖见[原生 Agent 接入参考](native-agents.md)。

## 事件、效果与工具选择

所有目标共用 `spec.events` 下的 16 个事件名称。准入按选定入口核对事件、效果和失败动作。公共 Provider 合同同时定义模型发送与上下文压缩的元数据；原生 Profile 需验收对应边界后才能启用。[模型发送与上下文压缩](providers/protocol.md#模型发送与上下文压缩)

实现状态见[16 Hook 概览](../../../user-guide/zh/aw/capabilities.md#16-个通用-hook)。
各 Adapter 的效果支持见
[能力矩阵](../../../user-guide/zh/aw/capabilities.md#hook-支持矩阵)。

| 事件 | 含义 |
| --- | --- |
| `session.start` | 会话创建、加载或恢复 |
| `input.submit` | 输入到达原生提交点 |
| `tool.before` | 原生执行前的工具意图 |
| `tool.after` | 原生工具完成，包含宿主报告的失败 |
| `permission.request` | 宿主请求权限判断 |
| `compact.before` | 上下文压缩前 |
| `compact.after` | 原生压缩结果 |
| `subagent.start` | 原生子 Agent 启动 |
| `subagent.stop` | 原生子 Agent 到达停止点 |
| `turn.stop` | 任务停止检查，不证明任务成功 |
| `session.end` | 原生会话结束 |
| `model.before_request` | 模型请求到达已验证的发送边界 |
| `runtime.observed` | 可信来源登记运行实例 |
| `runtime.exited` | 可信来源观测根运行实例退出 |
| `security.violation` | 已验证的 DeepSeek Harness Agent loop 工具最终结果检查 |
| `coverage.changed` | 已观测接入覆盖发生变化 |

DeepSeek Harness 将独立的 `security.violation` 事件映射到 `finalizeContent` 后、
Session 提交前的 Agent loop 结果，支持 `observe`/`block`；结果替换仍由
`tool.after` 执行。运行时仍拒绝 `events.tool.before.guard` 引用。其他 Adapter
需要验证自己的结果边界后才能启用该事件。

运行时准入支持 `session.start` 与 `session.end` 的观察、`input.submit` 与 `turn.stop`
的观察/阻断、`tool.before` 的观察/阻断/输入替换、`tool.after` 的观察/结果替换，
以及 DeepSeek Harness `security.violation` 的观察/阻断。
逻辑输入改写在首步执行，支持授权后执行交接的目标可以在末步改写。两种模式都要求整条
before 链遇错阻断。装有审批回调的目标可在 `tool.before` 和 `permission.request` 上
准入显式 `ask`。原生权限请求通过已配置的检查后交给宿主审批。拒绝、取消或到期均阻断后续
步骤。批准后，同一轮 `tool.before` 继续执行，可在末步通过 `replace_input` 交付执行输入。

`on_error: block` 在 `input.submit`、`tool.before`、`permission.request`、`turn.stop`、`compact.before`、`model.before_request` 及经验证的
DeepSeek Harness `security.violation` 结果边界上可通过静态校验，运行期准入要求所选
Adapter 支持对应事件的阻断能力（`session.start` 与 `session.end` 仅接受 `report`）；
`withhold_result` 仅用于工具后；`report` 记录失败后继续。禁止原结果交付需要已验证的模型消费
边界，只修改历史记录不足以满足要求。必需的安全隐藏不能使用 `report`。
服务在准入时拒绝尚不能落实的效果与失败动作。普通 Qoder SDK 与 QwenPaw resident 启动
为结构化 Provider 和布尔 Hook 的 After 步骤声明 `withhold_result`；reloadable
启动和原生命令步骤拒绝该动作。

事件仅对选中的目标生效。步骤还须满足自身的目标和工具选择条件。如果某个目标的所有启用步骤都被过滤，AW 会为该目标跳过整个事件。对于显式设置 `steps: []` 的启用事件，所选目标仍须支持该 Hook。

工具事件及其步骤均可配置 `match.tools`；启用的 `input.submit`、`session.start`、
`session.end`、`turn.stop`、`model.before_request` 和压缩事件及步骤拒绝该选择器。工具必须同时匹配事件和步骤的列表，
才会执行该步骤；单个列表内任一条目匹配即可。任一层省略选择器或使用 `["*"]`
时，该层选择全部工具。列表须非空且无重复，`*` 必须单独使用。
结构化 Provider、布尔 Hook 和原生命令均遵循这一规则。

选择器区分大小写，支持 `*`、`bash`、`file_read`、`file_write` 或
`native:<adapter>:<exact-name>`。标准名称匹配规范化的 `event.tool.name`；
原生选择器匹配 `event.agent.adapter` 中已注册的 Adapter ID 和保留的
`event.tool.native_name`。Adapter ID 与配置的目标名称分开使用，例如
`native:qoder:Bash` 精确选择 Qoder 的 `Bash`。不支持正则或 glob 模式，
唯一通配符为 `*`。Provider 私有工具映射独立配置。

启动前，AW 根据所选 Adapter 投影事件与步骤选择器，排除交集确定无法匹配的步骤。仅剩余步骤参与 Provider 准备和效果准入，配置结构与引用仍全量校验。
`aw config validate` 列出各 target 被投影掉的步骤；`aw config validate --json` 使用 `result.projected_out_steps`，包含 target、event 和 step_id。
OpenClaw after 将 `bash`、`apply-patch`、`cron` 分别规范化为 `exec`、`apply_patch`、`automations`；native_name 保留原回调名称。

共享 Host 在回调归一化、绑定检查和步骤单次占用之后执行选择。
未匹配步骤以 `kind: skipped` 完成，没有效果，也不启动调用进程；仍校验规范化
事件、检查取消及共享截止时间，并保留步骤顺序、关联和完成状态。
即使后续工具未匹配，启用的结构化 Provider 仍须在准备阶段完成 `describe`
和 `validate_config`。

跳过或中立结果不授予权限。原生拒绝和待确认的权限请求保持优先，
不受支持的参数改写仍被拒绝。旧 `[block]` 模式的 Tokenless PreTool 建议须由新调用重新经过选中的
安全步骤和原生权限检查。PostTool 替换仍仅作用于末尾获准的文本槽，
保留原生 envelope 与失败状态。

`required: false` 不能授权丢弃启用的控制效果或失败处置。运行时准入
将启用步骤与 Provider 声明、实现及宿主能力对照，拒绝不支持的必需控制。
可选观察来源缺失必须明确记录。配置解析本身不执行这项运行时准入。

## 解析与兼容性

解析器接受一份 UTF-8 YAML 或 JSON，输入及展开后 JSON 均不超过 4 MiB，嵌套
深度不超过 32。重复键、非字符串键、自定义 YAML tag、merge key、非有限数值
及多文档均拒绝；普通 alias 在限额内展开。JSON 输入沿用同一套 YAML 标量解析
规则：`1e3` 这类指数写法会以浮点 `1000.0` 到达，Schema 的 integer 类型接受
整数值。JSON 入门文档与 YAML 入门文档一一对应：
[aw.minimal.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/examples/aw.minimal.json)。
超出有符号和无符号 128 位范围的十进制整数 scalar 会被拒绝，不会舍入成浮点数，
标记为 `!!float` 的 scalar 也适用。浮点值使用指数或小数写法；需要精确保留的大型
标识符使用带引号的字符串。这不扩大现有整数值的支持范围。

诊断包含字段路径或源码位置与约束，不回显字段值。

本 alpha 配置与已有能力 wire 记录、Schema ID/摘要分开演进，不应将 Provider
配置送入仅支持整数的 wire canonicalizer。校验器不安装或修改任何原生文件；
版本回退使用与目标二进制匹配的配置备份。
