# AW 配置参考

[English](../../en/aw/configuration.md)

本页定义 `aw/v1alpha2` 短策略、`aw/v1alpha1` 完整配置 Schema、Adapter 专属扩展，以及 `aw config validate` 与启动阶段执行的准入规则。
入门步骤请看[用户指南](../../../user-guide/zh/aw/index.md)，已验证框架基线见[原生 Agent 接入](native-agents.md)。

## 选择配置格式

| 格式 | 文件构成 | 适用场景 | Schema |
| --- | --- | --- | --- |
| **`aw/v1alpha2` 短策略** | `aw.yaml` + 同目录 `aw.deployment.json` | 声明标准能力意图（`enforce` / `best_effort`）与自定义 `hooks`，无需手写路径 | `aw.yaml`：[configuration-v1alpha2.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/configuration-v1alpha2.schema.json) · `aw.deployment.json`：[deployment-v1alpha1.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/deployment-v1alpha1.schema.json) |
| **`aw/v1alpha1` 完整配置** | 单文件 `aw.yaml`（`kind: AWConfiguration`） | 精细定制 `spec.daemon`、`spec.agents`、`spec.providers` 与 `spec.events` | [configuration-v1alpha1.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/configuration-v1alpha1.schema.json) |

对完整配置和有部署绑定的短策略，`aw config validate` 离线检查 Schema、交叉引用和能力组合，无需安装框架。
如果短策略缺少默认绑定文件，且未指定 `--binding` 和 `--against`，AW 仅校验短策略的 Schema。启动前请指定 `--binding FILE`，要求 AW 展开策略。指定的文件缺失或绑定文件的符号链接失效时，校验失败。
`aw run` 校验实际入口与原生注册合同；插件和 SDK bridge 还要求就绪回执（Qoder CLI 使用原生命令 Hook，无启动回执）。

## 短能力策略（显式启用）

通过 `aw config init --short` 同时生成 `aw/v1alpha2` 用户策略与同目录部署绑定：

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    shell_scan: enforce
  tokenless:
    tool_output_compression: best_effort
```

- 按已安装 Provider ID 声明能力；`providers: {}` 表示不启用任何 Provider 能力。
- 可选 `hooks` 字段用于在指定事件追加本地命令（绝对路径）或已绑定 Provider 操作（`tools: ["*"]` 匹配全部工具）：

```yaml
hooks:
  tool.before:
    - id: check-shell
      command: ["/opt/hooks/check-shell"]
      reply: decision
      timeout_ms: 1500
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

### 部署绑定（`aw.deployment.json`）

默认读取同目录 `<策略名>.deployment.json`（可通过 `--binding FILE` 覆盖）：

| 字段 | 合同 |
| --- | --- |
| `policy_file` | 可选的策略文件名，含扩展名。`aw config init --short` 会记录此名称。默认加载时，文件名不匹配会导致加载失败。显式指定 `--binding FILE` 时跳过此项检查。 |
| `configuration` | 完整 `aw/v1alpha1` 配置（含目标 argv、Provider transport 与后端路径），`spec.events` 必须为空 |
| `capabilities.<provider>` | `share/aw/providers/<provider>/capabilities.json` 的离线快照（Provider 清单变动后须刷新绑定） |
| `targets.<id>.shell_tools` | `{native_name, provider_name, input_pointer}` 映射；仅允许目标映射的 Adapter 接受（`agentscope`、`codex`、`sdk`） |

短策略编译要点：

- **工具映射**：内置 Adapter 提供默认 Shell 映射与获准结果槽。AgentScope 接入时绑定一次 Toolkit Shell 工具；Codex 显式选择 `/command` 或 `/cmd`（不将命令数组或 `apply_patch` 静默归为 Shell）；通用 `sdk` 绑定回调上报的精确工具名（如 `{native_name: run_shell, provider_name: run_shell, input_pointer: /command}`）。使用压缩的 `LanguageSource` 须开启 `replace_result=True` / `replaceResult: true`；`ProfileSource` 须在 `tool.after` 切点声明该效果。
- **大参数省略**适用于全部 `tool.after` 消费者均声明 `optional_tool_input: true`，且策略没有 `tool.before` 或 `permission.request` 步骤的情况。AW 保留精确参数快照（`raw_input_json`）用于校验。其他参数编码为 JSON 后超过 `256 KiB` 时，AW 将发给 Provider 的 `event.tool.input` 替换为 `{"aw_input_omitted":true}`。Hermes、Pi、DeepSeek Harness 和 Qoder SDK 还会在向 AW 发送回调前缩减参数投影。原生工具仍收到完整参数。
- **能力绑定与执行顺序**
  - `shell_scan` 在 `tool.before` 调用 `scan_code`。在 `tool.after`，`sec-core.tool_output_mask` 调用 `scan_tool_output`，`tokenless.tool_output_compression` 调用 `post_tool`。压缩仅支持 `best_effort`。
  - 同一目标可以同时启用脱敏和压缩。未声明 `replace_result` 的步骤检查原始结果。AW 依次执行强制 Provider 步骤、强制自定义步骤和可选步骤。
  - AW 最后执行 `replace_result` 步骤，先按 `providers` 的声明顺序，再按 `hooks.tool.after` 的列表顺序。每个匹配的步骤都接收最近一次检查通过的结果。
  - 若 `enforce` 替换步骤失败，AW 会扣留结果并跳过后续替换。若步骤未匹配、返回空效果列表，或 `best_effort` Provider 发生可恢复的故障，AW 会保留上一次替换结果。
- AW 展开短策略时，只有事件含有强制步骤，且每个匹配到步骤的目标都匹配到至少一个强制步骤，才写入 **`required: true`**。例如，Pi 匹配到 `enforce` 步骤，OpenClaw 只匹配到 `best_effort` 步骤。此时共享标志为 `false`，该事件对 Pi 仍为必需。
- **步骤 ID 与修订号**：默认步骤 ID 为 `<provider>.<capability>.<binding>`（歧义、超长或分组展开时使用摘要），可用 `aw config show --agent TARGET` 查询。存在绑定时，`aw config validate` 同时校验展开结果并报告 `policy_source_sha256`、`policy_mapping_sha256`、`provider_versions` 与 `config_revision`。

## 完整 `aw/v1alpha1` 模板

要生成显式步骤，请运行 `aw config init` 并省略 `--short`。使用 Provider 模板前，请将 `AW_TEMPLATE_DIR` 设为解压后的 Provider 归档中 `templates/` 目录的绝对路径。

| 目标 | `aw config init` 参数 | 完整步骤 |
| --- | --- | --- |
| 启动 Agent（空策略） | 不加模板 | [安装](../../../user-guide/zh/aw/installation.md) |
| 压缩工具输出 | `--template "$AW_TEMPLATE_DIR/tokenless.json"` | [Tokenless](../../../user-guide/zh/aw/tokenless.md) |
| 检查工具命令 | `--template "$AW_TEMPLATE_DIR/sec-core.json"` | [安全检查](../../../user-guide/zh/aw/security.md) |
| 同时启用两者 | `--template "$AW_TEMPLATE_DIR/sec-core-tokenless.json"` | [Tokenless](../../../user-guide/zh/aw/tokenless.md) · [安全检查](../../../user-guide/zh/aw/security.md) |

### Qoder 与 OpenClaw 的模板行为

- **仅 OpenClaw**：使用 `tokenless-openclaw.json` 或 `sec-core-tokenless-openclaw.json`。
- **Qoder + OpenClaw（`tokenless.json`）**：在同次调用中改写 Qoder 命令，对 OpenClaw 返回阻断后重试建议。
- **Qoder + OpenClaw（`sec-core-tokenless.json`）**：在执行前扫描两者的 Shell 工具，同时保留上述各自的 Tokenless 行为。
- **Qoder + OpenClaw（`sec-core-tokenless-openclaw.json`）**：扫描两者的 Shell 工具，并对两者均使用阻断后重试建议。

生成 Provider 配置时，`--prefix` 填写 Provider 的实际安装前缀，并通过 `--template-var` 传入后端路径、socket 与校验和。
`PROVIDERS_DIR` 独立于 AW CLI 前缀，用于定位已安装的 Provider 程序。若 Provider 数据安装在命名空间或自定义目录，再传入 `--template-var "CAPABILITIES_DIR=/absolute/path/to/aw/providers"`。
`--provider` 仅接受 `none` 或 `command`。生成器支持 Qoder 和 OpenClaw。SDK 应用与其他 Agent 见[接入指南](native-agents.md)。

## 配置字段

`aw/v1alpha1` 外层固定为 `apiVersion: aw/v1alpha1`、`kind: AWConfiguration`、`metadata: {name: ...}` 和 `spec: {...}`；拒绝旧平铺草案键与 `status`。除注明外，下表字段均位于 `spec` 内。

| 字段 | 合同 |
| --- | --- |
| `metadata.name`（在 `spec` 外） | 1–128 位 ASCII 字母、数字、`.`、`_`、`-` |
| `daemon.startup` | `on_demand`（按需启动/复用）或 `external`（要求服务已存在）；校验均不启动服务 |
| `daemon.endpoint`、`daemon.state_dir` | 每个字段可设为 `auto` 或不含 `..` 路径段的绝对路径。端点必须是 `<state_dir>/aw.sock`，长度须小于 108 字节。AW 可根据任一显式路径推导另一路径。两项均为 `auto` 时，启动器为配置选择专属私有目录。 |
| `execution.guarantee` | 仅支持 `native_hook` |
| `execution.explicit_hooks` | 短策略编译器设为 `true`，仅订阅已配置 Hook（省略时保留 Adapter 默认观察） |
| `execution.default_event_budget_ms` | 必填正整数共享事件预算（不按步骤重置） |
| `audit.enabled`、`audit.payload` | 固定为 `true` 与 `metadata_only` |
| `agents.<id>.adapter` | `qwenpaw`、`qoder`、`qoder-sdk`、`openclaw`、`deepseek-harness`、`hermes`、`pi`、`claude-sdk`、`codex`、`agentscope` 或 `sdk` |
| `agents.<id>.shutdown_grace_ms` | `1..120000` ms，默认 `2000`；见[生命周期](deployment/lifecycle.md) |
| `daemon.limits` | 常驻并发上限；见[服务并发预算](deployment/lifecycle.md#服务并发预算) |
| `agents.<id>.argv` | 非空程序及参数数组（不做 Shell 展开） |
| `agents.<id>.qoder.sequential` | `adapter: qoder` 可选布尔值；将生成原生组标为顺序执行 |
| `providers.<id>.protocol` | 默认 `aw-hook/v1alpha1`（命令）；`aw-provider/v1alpha2`（结构化）；`native-hook/v1alpha1`（原生字节） |
| `providers.<id>.reply` | 仅 `aw-hook/v1alpha1` 接受 `decision`。省略此字段时，命令必须返回布尔值。 |
| `providers.<id>.transport` | `{type: stdio, location: agent, argv: [...]}` |
| `providers.<id>.timeout_ms` | 单次调用正整数上限（受事件剩余预算共同约束） |
| `providers.<id>.max_output_bytes` | stdout 正整数上限 |
| `providers.<id>.config` | 结构化 Provider 必填私有 JSON 对象；原生 Hook 必填 `{}`；命令 Hook 省略或 `{}` |
| `providers.<id>.include_process_identity` | 设为 `true` 向该结构化 Provider 共享已核验的[根进程身份](providers/protocol.md#根进程身份)。省略时关闭。 |
| `events.<name>.enabled` | 已声明事件必填布尔值（省略即关闭） |
| `events.<name>.required` | 默认为 `false`。已关闭的事件不能设为必需。AW 按目标检查适用的已启用事件。该字段为 `true` 或任一适用步骤声明了 `assurance: enforce` 时，该事件为必需。 |
| `events.<name>.budget_ms` | 可选正整数，覆盖默认事件预算 |
| `events.<name>.approval_timeout_ms` | `tool.before` / `permission.request` 人工等待时限：`100..300000` ms，默认 `60000` |
| `events.<name>.steps` | 必填有序数组（`[]` 不调用 Provider） |
| `events.<name>.match.agents`、`steps[].match.agents` | 可选非空不重复的 `spec.agents` 目标名列表（省略即全部目标） |
| `events.tool.before.match.tools`、`events.tool.after.match.tools` | 可选非空工具选择器数组（省略或 `["*"]` 表示全部；`*` 不可与精确选择器混用） |
| `events.tool.before.guard` | 运行时准入拒绝，配置中请勿设置 |
| `steps[].id`、`steps[].enabled` | 事件内唯一 ID；`enabled` 默认 `true` |
| `steps[].provider` | 已声明 Provider ID，协议须匹配步骤形式 |
| `steps[].match.tools` | 可选工具选择器数组，与事件选择器取交集 |
| `steps[].operation` | 命令 Hook 默认 `invoke`；结构化 Provider 必填操作名 |
| `steps[].native` | `{}` 选择原生命令执行（与 `operation`、`effects` 互斥） |
| `steps[].effects` | 非空去重效果列表（原生步骤省略） |
| `steps[].reason_code` | 仅命令 Hook 可选命中原因（1–128 位 `[A-Za-z0-9._-]`） |
| `steps[].on_error` | `report`、`block` 或 `withhold_result`（受事件阶段约束） |

上限说明：数值范围为 `1..4294967295`；Agent、Provider、单事件步骤及单命令参数均不超过 128 项；拒绝 NUL 字节；公共对象拒绝未知字段（仅 `providers.<id>.config` 允许私有字段）；已禁用步骤同样检查 Provider 引用与重复步骤 ID。

## 事件预算

同一事件的所有步骤共享一份预算。调用方可以设置更早的截止时间。

- 使用 `aw/v1alpha2` 短策略时，在部署绑定中设置 `configuration.spec.execution.default_event_budget_ms`。AW 按事件累加各步骤的超时时间，将总和限制在 55000 毫秒以内，再取该值与部署默认值中的较大值。总和不含进程清理时间。
- 使用 `aw/v1alpha1` 完整配置时，设置 `spec.execution.default_event_budget_ms`。要覆盖单个事件的默认值，请设置 `spec.events.<name>.budget_ms`。

启动 `best_effort` 步骤前，AW 会为匹配当前工具和事件的每个待执行强制回调预留其超时时间。对于强制决策，AW 还会为 `obligations` 中每条生效的路由预留执行器的超时时间。只要还有待执行的强制回调，AW 就另留 1250 毫秒用于停止可选进程。

可选步骤只能使用剩余时间，且受自身超时上限约束。若没有剩余时间，AW 会在启动进程前报告超时。

例如，在 `tool.after` 事件中，可选命令先观察结果，再由强制步骤替换结果。命令使用默认超时时间 1000 毫秒，调用方时限为 10000 毫秒。下表列出不同短策略配置下命令可用的时间。

| 部署默认预算 | 强制替换超时上限 | 事件预算 | 命令可用时间 |
| ---: | ---: | ---: | --- |
| 5000 毫秒 | 4000 毫秒 | 5000 毫秒 | 无余量，命令无法启动 |
| 5000 毫秒 | 5000 毫秒 | 6000 毫秒 | 无余量，命令无法启动 |
| 7000 毫秒 | 5000 毫秒 | 7000 毫秒 | 最多 750 毫秒 |

## Claude SDK 模型网关

`agents.<id>.claude_sdk.model_transport` 默认为 `relay`（在模型连接上校验工具身份与结果顺序）；设为 `direct` 可让受信 Claude CLI 直连其配置的网关。两种模式均执行 HTTP 主机授权，并保留 AW Hook 与受管 MCP 准入。

常驻 Claude Python `ModelRelay` 默认仅允许 `localhost`、`127.0.0.1` 和 `::1` 使用明文 HTTP（一次性前台 worker 不经过转发层）。如需在 `adapter: claude-sdk` 目标上放行可信 HTTP 网关：

```yaml
claude_sdk:
  allow_plaintext_http_hosts: ["llm-gateway.internal:8080"]
```

- 不带端口的主机名匹配所有端口；带端口的条目仅匹配该端口（HTTP 默认 `80`）。
- ASCII DNS 名忽略大小写，末尾点号有区分（`gateway.internal.` 与 `gateway.internal` 需分别授权）；带端口 IPv6 须加方括号；通配符、CIDR 与 URL 均被校验器拒绝。
- 将 `ANTHROPIC_BASE_URL` 指向网关（注意：HTTP 会明文传输凭据与请求）。转发层遵守 `HTTP_PROXY` 和 `NO_PROXY`（直连示例网关时设 `NO_PROXY=llm-gateway.internal`）。
- 修改后重启 worker；若 `ResidentClaude.from_config` 使用 Deployment Descriptor，须重新生成并以只读权限（如 `0400`）安装后再启动。

## Qoder SDK 执行资产

需要执行扩展时在 `agents.<id>.qoder_sdk` 下配置（不用可省略）：

| 字段 | 合同与限制 |
| --- | --- |
| `sites` | `global` / `cn` 非空去重列表（首项为默认；省略即 `[global]`），须安装对应 SDK 包 |
| `command_wrappers` | 最多 16 个 `{path, sha256}` 授权（绝对普通文件、`<= 16 MiB`、64 位小写十六进制 SHA-256），用于原生 Bash 消费者 |
| `runtime_preloads` | 最多 16 个 `{path, sha256}` 授权，用于受信 Worker `--import` 预加载 |
| `runtime_launchers` | 最多 16 个 `{path, sha256}` 授权，用于普通常驻 Query 的 Pilot/runtime wrapper |
| `declarative_plugins` | 默认 `false`；在使用受管 Daemon 的普通常驻 Query 中准入本地角色、Agent、命令和 Skill 快照 |

AW 在探测前与每次 Query 时核验授权文件；修改资产或 `sites` 须重启 worker。
Bridge 的 `startDaemon`、`createQuery().options` 与 `createSdkMcpServer` 接受 `awSite: "global" | "cn"`（Query 省略时继承受管 Daemon 区域）。

### Worker import

`startDaemon` 的 `executableArgs` 接受成对的 `--import` 预加载路径。`pathToQoderCLIExecutable` 仅允许指向官方 Worker 或普通常驻 Query 中已授权的 `runtime_launchers` 文件。直接 Query 拒绝 `executableArgs`，请使用受管 Daemon。

### 声明式插件快照

启用 `declarative_plugins: true` 后传入 `options.plugins: [{type: "local", path: "/absolute/plugin"}]`。
AW 允许元数据 manifest、声明式 Markdown 与 Agent `tools` 选择，拒绝可执行插件 Hook、MCP/settings 重定向、Shell 插值、`permissionMode`、`allowed-tools`、`context`/`agent` frontmatter、未知 frontmatter 与符号链接。

| 快照资源 | 单次 Query 上限 |
| --- | --- |
| 全部插件根目录下的文件与目录 | `10,000` 个条目 |
| 内容总大小 | `128 MiB` |
| 插件根目录以下目录深度 | `64` 层 |

AW 在首个提示前强制设置 `skills.disableShellExecution: true`（已在 SDK `1.0.56` / Worker `1.1.78` 验证；直接 Query 与 `--reloadable` 拒绝此配置）。排空确认后自动删除快照；清理失败时排查并重启 worker。见[原生 Bash 命令消费者](agents/qoder-sdk.md#原生-bash-命令消费者)。

<a id="缺省布尔-hook"></a>

## 命令 Hook 回复

`aw/v1alpha2` 的 `hooks` 中，`command` 项使用 `aw-hook/v1alpha1`。只有命令项接受 `timeout_ms`（整数，范围为 1 至 55000，默认 1000）。事件截止时间仍然有效。在 `aw/v1alpha1` 中，省略 `providers.<id>.protocol` 并使用默认操作 `invoke`。AW 会跳过 `describe` 和 `validate_config`。

从 stdin 读取一个规范化的 JSON 事件。默认情况下，命令必须以退出码 0 返回一个 JSON 布尔值。stdout 上限为 32 字节。空输出或非零退出触发 `on_error`。AW 不会将 stderr 交给调用方。

要启用下表中的回复，请在短策略的 `command` 项或完整配置的 `providers.<id>` 下设置 `reply: decision`。stdout 上限增至 65536 字节。两种格式都遵守更低的 `max_output_bytes` 上限。表中的空输出可包含 ASCII 空白字符。

| 退出码 | stdout | 效果 |
| --- | --- | --- |
| 0 | 空、`false` 或 `{"decision":"allow"}` | 无效果。原生检查仍然有效。 |
| 0 | `true` | 应用已准入的效果。若步骤设置了原因码，则附上该码。 |
| 0 | `{"decision":"block","reason":"Command denied","reason_code":"denied"}` | 请求阻断。两个原因字段均可省略。 |
| 2 | 空 | 请求阻断。AW 去掉 UTF-8 stderr 首尾空白后，将剩余文本用作原因。stderr 上限为 65536 字节。 |

只有 `block` 接受非空且非纯空白的字符串 `reason` 和覆盖默认值的 `reason_code`（1 至 128 个 `[A-Za-z0-9._-]` 字符）。AW 拒绝多余或重复的字段。短策略默认使用 Hook ID 作为原因码。`reason` 和退出码 2 的 stderr 只能包含可向调用方公开的文本。

请求阻断须先准入 `block` 效果。对 `input.submit`，设置 `mode: enforce` 和 `effect: block`。对 `tool.before`，`enforce` 默认使用 `block`。观察步骤请求阻断、输出无效、其他退出码或超时都会触发 `on_error`。超时或取消时，AW 会终止命令进程组。参见[布尔 Hook 示例](providers/hooks.md)。

## 原生命令与运行支持

使用 `native: {}` 与 `protocol: native-hook/v1alpha1` 的步骤直接接收原生回调字节并返回输出与退出码，不调用 `describe`/`validate_config`。
CLI 方言将非零退出视为原生结果；Pi 将非零/信号退出和非法指令按 `on_error` 视作回调故障。在 Claude SDK `PreToolUse` 中，exit `0` 返回 `hookSpecificOutput.permissionDecision: deny` 走与 exit `2` 相同的阻断路径。
获准的结构化 `replace_input` 会更新后续步骤的 Host 视图；未授权参数修改按 `on_error` 拒绝。布尔与原生步骤不能请求结构化输入或结果替换。

## 事件、效果与工具选择

所有目标共用 `spec.events` 下的 16 个事件名（见[16 个通用 Hook](../../../user-guide/zh/aw/capabilities.md#16-个通用-hook)、[Hook 支持矩阵](../../../user-guide/zh/aw/capabilities.md#hook-支持矩阵)和[模型发送与上下文压缩](providers/protocol.md#模型发送与上下文压缩)）：

| 事件 | 含义 |
| --- | --- |
| `session.start` | 会话创建、加载或恢复 |
| `input.submit` | 用户输入到达原生提交点 |
| `tool.before` | 原生执行前的工具意图 |
| `tool.after` | 原生工具完成（含宿主报告的失败） |
| `permission.request` | 宿主请求权限判断 |
| `compact.before` | 上下文压缩前 |
| `compact.after` | 原生压缩结果 |
| `subagent.start` / `subagent.stop` | 原生子 Agent 启动 / 停止 |
| `turn.stop` | 轮次停止检查（不证明任务成功） |
| `session.end` | 原生会话关闭 |
| `model.before_request` | 模型请求到达已验证发送边界 |
| `runtime.observed` / `runtime.exited` | 可信来源登记 / 根运行实例退出 |
| `security.violation` | 最终工具结果检查（如 DeepSeek Harness `finalizeContent` 后） |
| `coverage.changed` | 已观测接入覆盖发生变化 |

### 失败动作与选择器规则

- **`on_error`**：`block` 在 `input.submit`、`tool.before`、`permission.request`、`turn.stop`、`compact.before`、`model.before_request` 及经验证的 `security.violation` 上通过校验（`session.start`、`session.end`、`compact.after` 仅支持 `report`）。`withhold_result` 仅用于 `tool.after` 且须具备已验证的模型消费边界（普通 Qoder SDK 与 QwenPaw 支持，`--reloadable` 与原生步骤拒绝）。必需脱敏严禁使用 `report`。
- **审批与输入替换**：逻辑 `replace_input` 在首步执行，授权后执行交接在末步执行（均要求整条 before 链遇错阻断）。具备审批回调的目标在 `tool.before` 与 `permission.request` 上准入 `ask`。
- **工具选择器（`match.tools`）**：适用于工具类事件（`tool.before`、`tool.after`、`permission.request` 与 `security.violation`）；`input.submit` 以及启用的非工具事件（`session.start`、`turn.stop`、`session.end`、`model.before_request`、`compact.before`、`compact.after`）会拒绝 `match.tools`。区分大小写，支持 `*`（单独使用）、`bash`、`file_read`、`file_write` 或 `native:<adapter>:<exact-name>`（无正则/glob），事件与步骤须同时命中。QwenPaw 同时启用 `permission.request` 与 `tool.before` `ask` 两条审批路径时，须为它们选择不同的工具。启动前确定无法匹配的步骤会被投影排除，并在 `aw config validate --json` 的 `result.projected_out_steps` 中列出；运行时未命中步骤记录 `kind: skipped`（不授予权限）。OpenClaw `tool.after` 将 `bash`、`apply-patch`、`cron` 规范化为 `exec`、`apply_patch`、`automations` 并保留 `native_name`。
- **目标选择器（`match.agents`）**：若目标的全部启用步骤都被过滤，AW 为该目标跳过该事件；显式 `steps: []` 的启用事件仍要求目标支持该 Hook。`required: false` 不会丢弃已启用的控制效果或失败动作。

## 解析与兼容性

- 仅接受单份 UTF-8 YAML 或 JSON（alias 展开前后均 `<= 4 MiB`，嵌套深度 `<= 32`）。入门 JSON 示例见 [aw.minimal.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/examples/aw.minimal.json)。
- 拒绝重复键、非字符串键、自定义 YAML tag、merge key、非有限数、多文档以及超出有/无符号 128 位范围的十进制整数（含 `!!float`；浮点数用小数或科学计数法，超大 ID 用引号字符串）。
- 诊断信息只报告字段路径和约束，不回显私有值。切勿将 Provider 配置送入仅支持整数的 wire canonicalizer。校验不修改任何原生文件。
