# AW 命令参考

[English](../../en/aw/cli-reference.md)

本页集中说明 `aw` 的子命令、参数和作用。首次使用请从[快速入门](index.md)开始；下载安装步骤见[安装](installation.md)。

## 语法与帮助

下文的 `FILE`、`DIR`、`TARGET` 等大写名称都需要替换成实际值，不是原样输入的参数。`ABS_FILE`、`ABS_DIR`、`ABS_PATH` 要求绝对路径。选项放在所属命令之后；AW 没有全局 `--config` 或 `--json`。除可重复的 `--template-var` 和位置参数外，每个选项只提供一次。

```bash
aw --help
aw --version
aw commands
aw commands --json
aw run --help
aw config init --help
```

公开命令支持 `-h` / `--help`；根命令的 `-V` / `--version` 显示 AW CLI 版本。帮助或版本标志只能出现一次，且必须放在最后。帮助、命令枚举和补全生成均不加载配置、不启动服务。

`--agent TARGET` 选择 `spec.agents` 下的目标名，例如 `qoder`，不会安装该 Agent。AW 不展开配置文件中的 Shell 变量；向命令传参时，请由 Shell 展开。

## 公开命令总览

| 命令 | 用途 |
| --- | --- |
| `aw run` | 通过 AW 启动已配置的 Agent |
| `aw connect` | 注册原生 Hooks，或连接受支持的原生／SDK 应用 |
| `aw disconnect` | 断开原生／SDK 应用的活连接，保留进程 |
| `aw config init` | 离线生成配置 |
| `aw config descriptor` | 编译绑定配置的 SDK 部署提示 |
| `aw config show` | 以 JSON 打印全部或部分配置 |
| `aw config validate` | 校验配置，可比较策略更新范围 |
| `aw config add-provider` | 添加完整的 Provider 定义 |
| `aw config remove-provider` | 删除没有被引用的 Provider |
| `aw config add-event` | 添加完整的事件定义 |
| `aw config add-hook` | 向已有事件追加步骤 |
| `aw config remove-hook` | 删除指定事件下的步骤 |
| `aw config native-sources` | 列出脱敏后的原生配置来源声明 |
| `aw config add-native-source` | 记录原生配置来源引用 |
| `aw config remove-native-source` | 删除来源引用 |
| `aw service serve` | 在前台运行本地 AW 服务 |
| `aw service status` | 查询已有服务 |
| `aw service stop` | 请求服务退出 |
| `aw update` | 对一个受支持且空闲的实例启用新策略 |
| `aw inspect` | 查询服务及可选的 Provider 摘要 |
| `aw install` | 安装本地 Provider 扩展 |
| `aw uninstall` | 卸载本地管理的 Provider 扩展 |
| `aw list` | 列出已记录的本地 Provider 安装 |
| `aw doctor` | 检查安装文件 |
| `aw recover` | 恢复中断的本地包操作 |
| `aw commands` | 枚举公开命令，可输出机器可读的参数信息 |
| `aw completion` | 打印 Shell 补全脚本 |
| `aw instance setup` | 在明确选择的私有目录安装启动组件 |
| `aw instance prepare` | 准备调用方应用的原生工厂与实例登记 |
| `aw instance release` | 释放 owner 的登记与临时资产 |
| `aw instance list` | 发现已安装 SDK 协作接线的应用 |
| `aw instance` | 使用 JSON 登记、确认、查询和释放业务自管实例 |
| `aw audit-export` | 无需控制连接，读取一页保留的公共审计元数据 |
| `aw request` | 将 stdin JSON 操作发送给服务，供集成与诊断使用 |
| `aw policy` | 运行 AW 的 command Provider 协议，供自定义规则集成使用 |

## 输出选项

以下管理命令支持共用输出选项：`install`、`uninstall`、`list`、`doctor`、`recover`，以及 `config init`、`config validate`、`config add-provider`、`config remove-provider`、`config add-event`、`config add-hook`、`config remove-hook`、`config add-native-source`、`config remove-native-source`。

| 选项 | 默认值与含义 |
| --- | --- |
| `--json` | 用带版本号的管理报告代替面向人的摘要 |
| `--quiet` | 隐藏成功摘要，保留错误与清理警告 |
| `--verbose` | 在 stderr 补充操作范围信息 |
| `--color auto\|always\|never` | 默认 `auto`，控制管理摘要颜色 |

`--json` 与其他三个面向人的输出选项互斥；`--quiet` 与 `--verbose` 互斥。`--color` 可与任一面向人的输出选项组合。这些选项不改变原生 Agent 或协议流。

`service status`、`service stop`、连接运行中应用的 `connect`、`disconnect`、`update`、`request`、`config show` 和 `config native-sources` 已经输出 JSON，不接受 `--json`。`inspect` 必须带 `--json`。`run` 保留 Agent 的输出、退出码和信号。JSON 报告字段与脚本退出码见 [CLI 自动化参考](../../../developer-guide/zh/aw/reference/cli.md)。

持久 Hook 安装使用 `aw connect --agent TARGET`，脚本检查退出码。Adapter 可输出后续设置提示。

## 启动与连接

### `aw run`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config FILE` | 必填 | 用于启动的 AW 配置 |
| `--agent TARGET` | 必填 | 配置中的目标名 |
| `--native-profile NAME` | 取决于 Adapter | 已有 Hermes profile 目录；其他 Adapter 可能拒绝此项 |
| `--native-settings FILE` | 取决于 Adapter | 原生设置；Qoder 可选设置叠加文件，OpenClaw 必填 |
| `--native-state-dir DIR` | 取决于 Adapter | OpenClaw 必填的已有状态目录 |
| `--reloadable` | 默认关闭 | 为受支持入口选择受限的稳定策略更新桥接模式 |
| `-- AGENT_ARGS...` | 可选 | 将字面参数追加到已配置的原生 argv |

OpenClaw 要求同时提供 `--native-settings` 与 `--native-state-dir`，并拒绝 `--native-profile`。Hermes 要求 `--native-profile`，并拒绝另外两个原生路径选项。在其他 Adapter 上使用这些选项前，请查阅 [Agent 集成指南](../../../developer-guide/zh/aw/native-agents.md)。

普通常驻 Qoder SDK 和 QwenPaw 无需 `--reloadable` 也支持策略更新。该标志选择另一种受限模式，并非所有 Agent 通用的更新开关。详见[能力支持](capabilities.md)与[策略更新](../../../developer-guide/zh/aw/deployment/policy-updates.md)。

```bash
aw run --config "$AW_HOME/aw.yaml" --agent qoder
aw run --config "$AW_HOME/aw.yaml" --agent qoder -- -p 'Read the current directory with a tool.'
```

AW 可按需启动本地服务；Agent 退出后，服务可能保留供后续复用。查询和退出方法见[服务与策略更新](#服务与策略更新)。

### `aw connect`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config FILE` | 默认当前目录的 `aw.yaml` | AW 配置；与显式 `--socket` 互斥 |
| `--agent TARGET` | 原生注册或接入时必填 | 配置中的原生目标；与 SDK 选择器互斥 |
| `--native-profile NAME` | 取决于 Adapter | 持久注册使用的原生 profile；与 PID 和 SDK 选择器互斥 |
| `--pid PID` | 配合 `--agent` 的可选正整数 | 接入调用者所有、空闲且受支持的 Qoder TUI 或 QwenPaw App 进程 |
| `--sdk-pid PID` 或 `--sdk-instance ID` | SDK 接入时二选一 | 选择已安装 SDK 接线的应用；与原生选择器互斥 |
| `--socket ABS_PATH` | SDK 接入时可选 | 直接选择已有 Service，代替从配置解析 |
| `--timeout-ms N` | SDK 确认期限：`100..30000`，默认 `5000` | 有界等待应用确认接入 |

提供 `--agent` 且不带 `--pid` 时，执行 Adapter 支持的持久注册；带 `--pid` 时，
需要通过就绪、所有权与空闲检查。SDK 接入要求应用已安装监听，复用 SDK 直接接入的
登记与 Ready 流程。前置条件见[进程接入](../../../developer-guide/zh/aw/deployment/process-attach.md)
和[已安装 SDK 的应用](#已安装-sdk-的应用)。

### `aw disconnect`

原生接入使用 `--agent TARGET --pid PID`，SDK 应用使用准确的 `--sdk-instance ID`，
两种选择方式互斥。`--config FILE` 默认 `aw.yaml`；SDK 断开也可使用 `--socket ABS_PATH`
代替配置，并接受 `--timeout-ms N`（`100..30000`，默认 `5000`）。通过 `aw instance list`
获取 SDK 应用的准确 ID；SDK 断开不接受 PID 选择器。

断开要求连接空闲，保留原生进程与 Service。持久启动接线仍保留；移除已停用的 Qoder
启动接线使用独立的 `aw instance setup --remove` 操作。

## 配置

生成和编辑配置都是离线操作：不会启动 Provider、运行 Agent 或激活新策略。编辑前先停止使用旧配置的进程，或在编辑后按受支持的空闲更新流程应用。

### `aw config init`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--prefix ABS_DIR` | 必填 | 用于包和模板校验的已有安装前缀 |
| `--config ABS_FILE` | 必填 | 安装前缀之外的新私有配置文件，不覆盖已有文件 |
| `--state-dir ABS_DIR` | 必填 | 私有 AW 运行和审计目录，不得与安装文件或包元数据重叠 |
| `--qoder ABS_FILE` | 未提供 `--openclaw` 时必填 | Qoder 可执行文件 |
| `--node ABS_FILE` | 提供 `--openclaw` 时必填 | Node 可执行文件 |
| `--openclaw ABS_FILE` | 未提供 `--qoder` 时必填；要求 `--node` | 可读的 OpenClaw 入口文件 |
| `--provider none\|command` | 默认 `none` | 不调用 Provider，或生成布尔命令规则 |
| `--template ABS_FILE` | 可选；与 `--provider` 互斥 | 发行方或 Provider 提供的显式配置模板 |
| `--short` | 默认关闭 | 写入 `aw/v1alpha2` 能力策略和同目录生成的部署绑定；自定义命令规则保留 v1alpha1 |
| `--template-var NAME=VALUE` | 可重复；要求 `--template` | 字面模板变量，名称不得重复；`PREFIX` 与 `STATE` 由 AW 提供 |
| `--check ABS_PROGRAM` | `--provider command` 模式必填 | 布尔命令规则的可执行程序 |
| `--effect block\|observe` | `--provider command` 模式必填 | 命令返回 `true` 时的效果 |
| `--reason-code CODE` | `--provider command` 模式必填 | 非空原因码，最长 128 个 ASCII 字母、数字、`_`、`.` 或 `-` |
| `-- CHECK_ARGS...` | 可选；要求 `--provider command` | 传给检查程序的字面参数 |
| 共用输出选项 | 可选 | 见[输出选项](#输出选项) |

可选择 Qoder、OpenClaw 或两者。`--node` 与 `--openclaw` 必须同时提供。命令规则专用选项和末尾检查参数要求 `--provider command`；生成时校验可执行路径，但不会执行检查。已有状态目录必须归当前用户所有，权限为 `0700`。

模板变量名须为 1–128 个 ASCII 大写字母、数字或 `_`，不能覆盖保留变量。

生成器支持 Qoder 和 OpenClaw 入口。其他 Agent 按各自的[集成指南](../../../developer-guide/zh/aw/native-agents.md)编写配置。Provider 模板见[配置与启动](configuration.md)。

### `aw config validate`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config FILE` | 必填 | 待校验配置 |
| `--against BASELINE_FILE` | 可选 | 同时检查改动是否属于允许的策略更新范围 |
| `--binding FILE` | 可选；默认使用同目录 `.deployment.json` | 展开 `aw/v1alpha2` 候选所需的目标和 Provider 绑定 |
| 共用输出选项 | 可选 | 见[输出选项](#输出选项) |

校验只检查配置和离线更新范围，不确认原生就绪状态、不启用策略。此命令允许相对配置路径。

每个配置目标在全部已启用事件中，最多选择 64 个已启用步骤。
已禁用的事件和步骤，以及被目标工具选择器排除的步骤，不计入上限。
此检查沿用服务绑定上限，离线执行，不启动 Agent 或 Provider。
超限时退出码为 1，JSON 输出报告 `invalid_configuration`。
默认人类输出为 `configuration valid`；使用 `--against` 时输出
`policy update scope valid; runtime activation is not checked`。自动化应使用 `--json`，
管理报告合同见 [CLI 自动化](../../../developer-guide/zh/aw/reference/cli.md)。

### `aw config descriptor`

要求 `--config FILE --agent TARGET --profile PROFILE`。可选
`--write-config ABS_FILE` 将精确有效 JSON 写为新的私有文件，供 SDK 注册使用；
短策略的 SDK 配置输入应指向该文件。支持
`qoder-public-hooks`、`qwenpaw-installed-native-hooks`、`hermes-installed-native-hooks`、`claude-resident-hooks` 和
`pi-worker-hooks` 四种 Profile。
输出 `aw-deployment/v1alpha1` JSON Descriptor，无需 `--json`。输入沿用
`aw config show` 的文件归属、路径和 ACL 检查；配置使用绝对路径，输出应发布为
应用用户持有的私有文件。

命令在 SDK Descriptor 读取器支持的文件系统上校验配置及接线能力。服务套接字须能离线
解析为状态目录下的 `aw.sock`，路径长度须符合 Linux 套接字限制。Descriptor 保存配置
SHA256、目标、Profile、明确的服务 endpoint、输入等待标志和可用性，不包含 Provider
参数或凭据。适用事件、效果或失败动作不受支持时，在输出前拒绝。

Descriptor 与对应的完整部署配置一起保存；配置或接线变更后重新生成。启用目标级可用性时，部署匹配的
AW CLI、Service 和 SDK，并重新生成既有 Descriptor。旧 Descriptor 可能对同一配置保留
更严格的服务要求，调用方仍可显式选择 required。它不证明接点
已安装、Ready 或运行准入。部署操作见
[SDK 部署指南](../../../developer-guide/zh/aw/deployment/native-sdk.md)。

### `aw config show`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config ABS_FILE` | 必填 | 已有私有配置 |
| `--agent TARGET` | 可选 | 显示一个绑定目标的有效 Hook requirements 和 revision；与其他选择条件互斥 |
| `--binding FILE` | 可选 | 使用指定目标和 Provider 绑定展开短策略 |
| `--provider NAME` | 可选 | 选择 Provider，与 `--event` 互斥 |
| `--event EVENT` | 可选 | 选择事件 |
| `--id ID` | 可选；要求 `--event` | 选择事件内的 Hook 步骤 |
| `--sdk-target ADAPTER[/TARGET]` | 可选，与 Provider、事件、Hook 选择互斥 | 打印使用该 Adapter 的唯一目标或具名目标的 SDK 启动设置 |

按 Adapter 查询会返回目标名、语义端点 `endpoint`（`io.sock`）、输入标志及 `target_requires_service`。两个 daemon 路径均为 `auto` 时，端点由运行时位置决定，查询返回 `null`。找不到唯一匹配目标时返回 `{"target":null}`。服务标志反映当前目标的策略要求，Adapter 本身也可要求服务必须在线。

不提供选择条件时，以 JSON 打印完整配置。短策略显示展开后的 `aw/v1alpha1`
配置。输出包含 Provider 私有值，分享前先检查。

加载短策略的运行和检查命令，包括 `run`、`plan`、`connect`、`instance setup`、
`instance prepare`、`update`、`service` 和 `inspect`，均接受 `--binding FILE`。
省略时使用策略同目录的 `.deployment.json`。`aw config descriptor` 接受相同选项。
既有 v1alpha1 输入和配置编辑命令保持不变。

### `aw plan`

在启动 Agent 前检查 Hook 静态覆盖情况。每个候选来源用一个 `--source FILE`
传入 `SourceCapability` JSON 文件。使用短策略时，可以通过 `--binding FILE`
指定部署绑定。

```bash
aw plan --config ./aw.yaml --agent qoder --source ./native-source.json --require-complete > plan.json
```

默认生成计划后退出码为 0。加上 `--require-complete` 后，若
`hook_plan.coverage.gaps` 非空，或任一已覆盖的 Hook 存在跳过的可选步骤
`unavailable_optional_steps`，AW 仍输出原有 JSON，退出码为 1。
两种模式下，缺少必需 Hook 均报错。规划过程不会启动 Agent 或 Provider，
`source_readiness` 保持为 `unknown`。

### 配置编辑命令

下列命令均要求 `--config ABS_FILE`。定义文件包含一个完整的 YAML/JSON 对象。编辑会校验并发布完整配置，可能改写注释与格式，请先备份。表内的修改命令均支持[共用输出选项](#输出选项)。

| 命令 | 其他必填参数 | 含义 |
| --- | --- | --- |
| `aw config add-provider` | `--name NAME --definition FILE` | 在 `NAME` 下添加完整的 Provider 定义 |
| `aw config remove-provider` | `--name NAME` | 在相关 Hook 引用移除后删除 Provider |
| `aw config add-event` | `--event EVENT --definition FILE` | 添加完整事件，包括其中的步骤 |
| `aw config add-hook` | `--event EVENT --definition FILE` | 追加完整步骤，`id` 来自定义文件 |
| `aw config remove-hook` | `--event EVENT --id ID` | 删除步骤，事件为空时仍保留事件 |
| `aw config add-native-source` | `--agent TARGET --definition FILE` | 追加 AW 来源描述，不打开被引用的原生配置 |
| `aw config remove-native-source` | `--agent TARGET --id ID` | 删除描述，保留原生文件 |

`config show` 及上述编辑命令要求使用归当前用户所有、无符号链接的绝对私有配置路径。权限、幂等行为、定义格式和来源描述字段见[配置编辑器](../../../developer-guide/zh/aw/reference/configuration-editor.md)。

### `aw config native-sources`

要求 `--config ABS_FILE --agent TARGET`。以 JSON 打印脱敏的来源声明及顺序。这只是声明查询，不加载原生文件、不激活覆盖范围。不接受共用输出选项。

## 服务与策略更新

### `aw service serve`

要求 `--config FILE --state-dir ABS_DIR`。在前台运行，直到收到中断或退出请求。状态目录为私有目录，不安装 systemd 单元或系统服务。日常启动通常通过 `aw run` 按需启动本地服务。

### `aw service status` 与 `aw service stop`

两者均要求且只能选择下列一项：

| 参数 | 含义 |
| --- | --- |
| `--config FILE` | 通过原始启动配置或已记录的连接定位已有服务 |
| `--socket ABS_PATH` | 连接显式指定的本地 socket |

两个命令都不启动服务，均返回 JSON。`stop` 前先退出共享该服务的 Agent；外部 sec-core 或 AgentSight 服务由各自的管理方负责。详见[日常运维](operations.md)。

### `aw update`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config FILE` 或 `--socket ABS_PATH` | 默认 `--config aw.yaml` | 选择已有服务 |
| `--agent TARGET` | 至少提供一个选择参数 | 选择配置目标下的唯一根实例，或限制 `--instance`、`--pid` 的匹配范围 |
| `--instance ID` | 与 `--pid` 互斥 | 按 AW 实例 ID 选择 |
| `--pid PID` | 与 `--instance` 互斥 | 选择与存活进程关联的唯一根实例，要求进程与调用者同用户且处于同一 PID namespace |
| `--policy FILE` | 使用 `--socket` 时必填，否则默认用 `--config` | 完整候选配置 |
| `--expected-revision SHA256` | 默认使用选中实例的当前版本 | 乐观并发前置条件，冲突不自动重试 |

目标必须支持更新，并在文档要求的清理边界保持空闲。输出为 JSON，不要添加 `--json`。离线 `config validate --against` 只检查更新范围。暂停派发、应用候选、回退和恢复见[策略更新](../../../developer-guide/zh/aw/deployment/policy-updates.md)。

### `aw inspect`

要求 `--config ABS_FILE --json`。查询服务状态和可选 Provider 摘要，可能执行配置中的 Provider view 命令。不会安装缺失后端。详见[日常运维](operations.md)和各 Provider 指南。

## 本地 Provider 扩展

这些命令管理本地解压的 Provider 扩展，要求 `package.json` 声明 `aw-provider/v1alpha2`。不接受 AW 核心、后端软件、`manifest.json` 包、URL 或 RPM/DEB 包。通过其他管理器安装的软件继续归原管理器所有。

### `aw install`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--bundle ABS_DIR` | 必填 | 本地已解压的 Provider 包 |
| `--prefix ABS_DIR` | 必填 | 目标安装目录 |
| `--dry-run` | 默认关闭 | 显示文件、包和冲突，不写入 |
| `--scope user\|system` | 默认 `user` | 包数据库范围；system 写操作要求 root |
| 共用输出选项 | 可选 | 见[输出选项](#输出选项) |


### `aw uninstall`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `PACKAGE...` | 可选 | 要卸载的精确包 ID；省略则删除此前缀中所有已记录的包 |
| `--prefix ABS_DIR` | 必填 | 已注册安装目录 |
| `--dry-run` | 默认关闭 | 预览删除范围和阻碍，不写入、不询问确认 |
| `--keep-changed` | 默认关闭 | 保持选中包已变化或缺失的 payload 路径原样并移除登记；依赖、读取权限错误及不安全目录仍阻止移除 |
| `--scope user\|system` | 默认 `user` | 包数据库范围；system 写操作要求 root |
| `-y`、`--yes` | 默认关闭 | 确认删除，不绕过所有权、完整性或占用检查 |
| 共用输出选项 | 可选 | 见[输出选项](#输出选项) |

交互卸载会询问确认。JSON 或非终端卸载必须带 `--yes`。外部配置和状态会保留。
人类视图下的受阻计划只向 stderr 输出问题，stdout 保持为空；JSON 保留计划。变化文件的恢复步骤和保留路径报告见[运行维护](operations.md#升级与卸载)。

### `aw list`、`aw doctor` 与 `aw recover`

| 命令 | 参数 | 含义 |
| --- | --- | --- |
| `aw list` | 必填 `--installed`；可选 `--prefix ABS_DIR`、`--scope user\|system`、共用输出选项 | 读取安装记录，不支持远程搜索 |
| `aw doctor` | 可选 `--prefix ABS_DIR`、`--scope user\|system`、共用输出选项 | 检查已安装文件完整性与权限，不修复文件、不启动服务 |
| `aw recover` | 可选 `--scope user\|system`、共用输出选项 | 根据该范围的持久记录恢复中断事务 |

Scope 默认为 `user`；root 身份不会自动选择 system。省略 scope 时，`list` 和 `doctor` 可沿前缀已记录的范围查询；显式提供冲突的 scope 会被拒绝。不提供 `--prefix` 时，查询所选范围的全部记录。`recover` 会写入，system 范围需要 root。数据库位置和冲突处理见[包管理与恢复](../../../developer-guide/zh/aw/reference/packages.md)。

## 发现、补全与集成

### `aw commands`

无需必填参数。可选 `--json` 从与解析、帮助相同的声明生成带版本号的命令路径和参数信息。它描述公开语法，不表示已安装 Provider 或 Agent 能力支持；条件必填规则仍需查看命令帮助或本参考。

### `aw completion`

要求一个位置参数 `SHELL`，取值为 `bash`、`zsh`、`fish`、`powershell` 或 `elvish`。只向 stdout 打印脚本，不自行安装。例如：

```bash
aw completion bash > aw.bash
```

### `aw request`

供集成与诊断使用，要求 `--socket ABS_PATH`。可选 `--timeout-ms N` 范围为 `1..60000`，默认 `5000`。从 stdin JSON 读取一个服务操作，发送给已有服务并返回 JSON；不启动服务。日常使用优先选择 `service status`、`service stop` 和 `update`。[本地服务契约](../../../../src/aw/docs/design/zh/runtime/local-service.md)定义操作及传输数据。

### `aw policy`

除帮助外不接受选项。通过 stdin/stdout 提供 command Provider 协议，供 AW 管理自定义规则；不是查看或更新策略的命令。布尔命令集成见[自定义 Hooks](../../../developer-guide/zh/aw/providers/hooks.md)。

## 兼容与内部入口

以下重复命令已移除。替换 AW 前先更新脚本，保留原有配置、目标与进程选择参数。

| 已移除命令 | 当前命令 |
| --- | --- |
| `aw serve` | `aw service serve`；参数相同 |
| `aw status` | `aw service status`；参数和 JSON 相同 |
| `aw stop` | `aw service stop`；参数和 JSON 相同 |
| `aw validate` | `aw config validate`；保留人类摘要，自动化使用 `--json` |
| `aw agent connect`、原生 `aw install --config FILE --agent TARGET`、`aw instance attach` | `aw connect`；`--config` 默认 `aw.yaml`，保留原生或 SDK 选择器 |
| 原生 `aw connect --pid PID --remove` 或 `aw instance attach --pid PID --remove` | `aw disconnect --agent TARGET --pid PID`；保留已传入的 `--config` |
| `aw instance detach --sdk-instance ID` | `aw disconnect --sdk-instance ID`；保留 `--config` 或 `--socket` 及超时参数 |
| `aw instance update` | `aw update`；更新参数和默认 `aw.yaml` 相同 |

`config validate --json` 输出带 `format: 1`、`status` 及 `result` 或 `error` 的管理报告，
成功退出 0，失败退出 1。脚本应读取这些字段，避免解析人类诊断。语法错误继续输出到
stderr，stdout 为空。本地 Provider 安装继续使用 `aw install --prefix DIR --bundle DIR`。

以下隐藏命令由 Adapter 自动生成并调用，不是用户的配置步骤，不出现在 `aw commands` 或补全中。它们的私有 binding 与 stdin 协议必须匹配已安装 AW 的版本，请勿手工拼接调用或在 worker 间复制 binding。它们使用独立协议解析器，公开命令帮助和 `aw commands --json` 不枚举其接受的生命周期动作或消息。

| 内部命令 | 参数范围 |
| --- | --- |
| `aw hook` | 必填 `--adapter`、`--binding`、`--event`、`--step`、`--on-error`；可选 `--close-event true` |
| `aw bridge` | 必填 `--adapter`、`--binding`；原生连接确认时可用 `--confirm FILE` |
| `aw scope` | 必填 `--adapter`、`--binding`、`--action`；调用路由使用 `--event`、`--step`、`--on-error`、`--close-event true` |

内部生命周期动作和消息是随版本变化的实现细节。应用集成使用 [Agent 指南](../../../developer-guide/zh/aw/native-agents.md)中的托管工厂，由工厂管理这些调用与清理。

## `aw instance setup`、`prepare` 与 `release`

完成一次接入后，这些命令保留应用原生启动方式。`setup` 为 Qoder TUI/print、OpenClaw Gateway、
Hermes 本机 chat 和 QwenPaw App 安装启动组件。SDK 应用在自身启动流程中直接调用 `prepare`，
随后在同一进程进入已有 AW 工厂。启动代码和原生选项见[框架指南](../../../developer-guide/zh/aw/native-agents.md)；
尚未接线的运行中应用须先完成准备并重启，才能报告 Ready。

| 选项 | 命令 | 含义 |
| --- | --- | --- |
| `--config FILE` | `setup`、`prepare` | 默认使用当前目录的 `aw.yaml` |
| `--agent TARGET` | `setup`、`prepare` | 必填，配置中的目标名 |
| `--directory ABS_DIR` | `setup` | 必填，当前用户拥有且禁止组和其他用户写入；Qoder 要求 0700，Python 须选择专用 venv 的 `site-packages` |
| `--remove` | 仅 Qoder `setup` | 移除已停用的启动安装并保留用户 Hook；存活 owner 须先退出 |
| `--native-settings FILE`、`--native-state-dir DIR` | OpenClaw setup/prepare | 已有原生设置和状态目录 |
| `--native-profile DIR` | Hermes setup/prepare | 已连接插件的原生 profile |
| `--binding FILE` | `release` | 必填，`prepare` 返回的准确私有 binding |

`setup` 返回包含 `environment` 与准确创建文件清单 `files` 的 JSON。它拒绝覆盖已有文件，
保留 Python `sitecustomize`，不修改 shell profile 或运行中进程。将返回的环境用于目标
应用启动，再重启该应用。仅完成 setup 不会产生就绪实例。

`prepare` 必须由应用 owner 直接启动为子进程，调用链不经过 shell，也不接受指定 PID。
它遵循配置中的服务启动策略，返回包含 `instance_id`、`environment`、`binding`、`command`
和 `state: pending_ready` 的 JSON。应用设置返回的环境，在 owner 进程内进入文档规定的
工厂或启动代码，由原生确认建立就绪状态。准备响应本身不开放 Hook 派发。

原生工作与清理完成后，owner 直接启动 `aw instance release --binding FILE`。
成功退出码为 0，并删除该登记的临时目录；应用、其他实例和 daemon 继续由各自所有者管理。
binding 须保持私有。崩溃清理与启动组件移除见[独立实例接入](../../../developer-guide/zh/aw/deployment/independent-instances.md)。

<a id="aw-instance-attach-与-aw-update"></a>

## `aw connect` 与 `aw update`

在共享 `aw.yaml` 所在目录执行以下命令，或显式传入 `--config FILE`。当前接入支持
Qoder TUI 和 QwenPaw App，须满足[外部进程接入条件](../../../developer-guide/zh/aw/deployment/process-attach.md)。
接入前暂停派发请求，等待原生确认后恢复。命令不会启动或重启 Agent。

```bash
aw connect --agent TARGET --pid NATIVE_PID
aw update --pid NATIVE_PID --policy next.yaml
aw disconnect --agent TARGET --pid NATIVE_PID
```

将 `TARGET` 和 `NATIVE_PID` 分别替换为配置目标名和选定的 PID。
接入时核验进程身份并等待原生 Hook 加载确认，移除时保留原进程及其他 Hook。
接入和断开均接受 `--config FILE`、`--agent TARGET`、`--pid PID`；选定实例空闲后执行
`aw disconnect`。

更新沿用[空闲策略更新合同](../../../developer-guide/zh/aw/deployment/policy-updates.md)。
同一目标有多个实例时，用 `--pid` 或 `--instance` 选择。实例忙碌或更新被拒绝时，原策略继续生效。
参数见 [`aw update`](#aw-update)。

这些命令沿用现有接入和更新的 JSON 响应。update 也支持链接指南中的已准备原生模式，
attach 仍限于文档列出的入口。下述业务自管 JSON 协议使用独立的 `aw instance` 命令。

### 已安装 SDK 的应用

业务先安装 SDK 插件，沿用原生启动命令。配置 `daemon.startup: on_demand` 后，
按应用 PID 选择监听并按需启动或复用 AW：

```bash
aw connect --config aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

同一进程有多个 SDK 监听时，使用 `aw instance list --config aw.yaml` 返回的
`--sdk-instance ID`。指定 `--socket PATH` 时选择已有服务。该命令要求应用已安装接点。
SDK 应用空闲后，通过 `aw disconnect --sdk-instance ID` 断开，沿用相同配置或 socket。
发现应用继续使用 `aw instance list`。QwenPaw 先启动、AW 后接入的方式见
[仅工具后插件](../../../developer-guide/zh/aw/deployment/python-sdk.md#工具后的延迟接入)。

## `aw instance`

供显式 Adapter 连接已有同用户 daemon，使用原生准备流程复用的登记协议。`--socket PATH` 必填；`--connect` 只发现服务身份，不读取 stdin。其余调用从 stdin 接收登记、Ready、查询或释放请求，始终输出 JSON。`--timeout-ms` 默认 30000，范围 1–60000，覆盖输入、连接和请求。

```bash
AW_SOCKET=/absolute/private/state/aw.sock
aw instance --socket "$AW_SOCKET" --connect
```

成功发现返回 `result.connected: true` 与服务 identity。业务继续管理自身进程；释放实例保留其他实例和 daemon。请求字段、Ready 接线、任务 Scope 与失败恢复见[独立实例接入](../../../developer-guide/zh/aw/deployment/independent-instances.md)。

## `aw audit-export`

以服务所属用户读取保留的审计元数据。必填 `--state-dir ABS_DIR`（包含 `journal/` 的
已有服务状态目录）和 `--request ABS_FILE`（普通 JSON 请求文件）。
可选 `--timeout-ms` 接受 1–60000，默认 5000。输出固定为 JSON；报告错误时退出码为 1。
服务停止后仍可读取；此命令不启动或停止后台进程。

使用服务配置指定的状态目录，或 `aw service serve` 的目录参数。
没有保留源描述符的旧 Journal 返回 `source_missing`，旧版链返回 `unsupported_history`。
有界枚举示例与消费进度规则见 [CLI 自动化参考](../../../developer-guide/zh/aw/reference/cli.md#公共审计导出)。
