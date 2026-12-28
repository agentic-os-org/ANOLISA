# AW 命令参考

[English](../../en/aw/cli-reference.md)

本页用于速查 `aw` 公开子命令的必填参数、默认值与作用边界。
首次启动请看[快速入门](index.md)，下载与安装请看[安装指南](installation.md)。

## 语法与帮助

- 大写占位符（`FILE`、`DIR`、`TARGET`）须替换为实际值；`ABS_FILE`、`ABS_DIR`、`ABS_PATH` 要求绝对路径。
- 选项必须写在对应子命令之后，AW 不提供全局 `--config` 或 `--json`。`--template-var`、`aw plan` 的 `--source` 和位置参数可重复使用。其他选项只提供一次。
- 公开命令均支持 `-h` / `--help`，根命令支持 `-V` / `--version`；帮助或版本标志只能出现一次且放在末尾，不会加载配置或启动服务。
- `--agent TARGET` 选择 `spec.agents` 下的目标名（如 `qoder`），不会安装该 Agent。AW 不展开 YAML 内的 Shell 变量；向命令传参时请由 Shell 先展开。

```bash
aw --help
aw --version
aw config --help
aw instance --help
aw run --help
aw config init --help
```

## 公开命令总览

| 命令 | 用途 |
| --- | --- |
| `aw run` | 通过 AW 启动已配置的 Agent |
| `aw connect` | 注册持久原生 Hook，或挂接受支持的原生/SDK 应用 |
| `aw disconnect` | 断开运行中原生/SDK 应用连接，保留进程 |
| `aw update` | 在受支持的空闲实例上激活新策略 |
| `aw service` | 管理本地服务 |
| `aw service serve` | 在前台运行本地 AW 服务 |
| `aw service status` | 查询已有服务状态 |
| `aw service stop` | 请求停止服务 |
| `aw config` | 离线生成和检查配置 |
| `aw config init` | 加 `--short` 生成短策略，默认生成完整配置 |
| `aw config validate` | 校验配置，可选 `--against` 检查策略更新范围 |
| `aw config show` | 以 JSON 打印完整或筛选后的配置 |
| `aw config profile` | 为一个工具函数生成自定义 SDK Profile |
| `aw config descriptor` | 编译绑定配置的 SDK 部署提示（`aw-deployment/v1alpha1`） |
| `aw install` | 安装本地 Provider 扩展 |
| `aw uninstall` | 卸载本地管理的 Provider 扩展 |
| `aw list` | 列出已登记的 Provider 扩展或其声明的能力 |
| `aw doctor` | 校验已安装本地 Provider 文件完整性 |
| `aw recover` | 恢复中断的本地包事务 |
| `aw plan` | 检查目标的静态 Hook 覆盖范围 |
| `aw inspect` | 查询服务状态与可选 Provider 摘要 |
| `aw audit-export` | 离线读取一页保留的公共审计元数据 |
| `aw instance` | 管理 SDK 启动并查找支持协作的应用 |
| `aw instance setup` | 在指定私有目录安装启动组件 |
| `aw instance exec` | 在同一进程中用配置指定的 SDK 应用替换 AW |
| `aw instance list` | 发现已安装协作式 SDK 监听的应用 |
| `aw completion` | 打印 Shell 补全脚本 |

## 输出选项

`install`、`uninstall`、`list`、`doctor`、`recover`、`config init` 和 `config validate` 支持以下输出选项。

| 选项 | 默认值与含义 |
| --- | --- |
| `--json` | 输出带版本号的 JSON 管理报告，替代人类摘要 |
| `--quiet` | 隐藏成功摘要，保留错误与清理警告 |
| `--verbose` | 在 stderr 输出操作范围详情 |
| `--color auto\|always\|never` | 默认 `auto`，控制人类摘要着色 |

- `--json` 与 `--quiet`、`--verbose`、`--color` 互斥；`--quiet` 与 `--verbose` 互斥。
- `service status`、`service stop`、活连接 `connect`、`disconnect`、`update`、`config show` 固定输出 JSON，不接受 `--json`；`inspect` 必须带 `--json`。
- `run` 原样保留 Agent 输出、退出码和信号。持久注册 `aw connect --agent TARGET` 请检查退出码。JSON 报告格式与脚本退出码见 [CLI 自动化参考](../../../developer-guide/zh/aw/reference/cli.md)。

## 启动与连接

### `aw run`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config FILE` | 必填 | AW 配置文件（`aw/v1alpha2` 或 `aw/v1alpha1`） |
| `--binding FILE` | 可选（默认同目录 `.deployment.json`） | 展开 `aw/v1alpha2` 短策略所需的部署绑定 |
| `--agent TARGET` | 必填 | `spec.agents` 中的目标名 |
| `--native-profile NAME` | 按 Adapter | Hermes 必填的已有 profile 目录；OpenClaw 拒绝 |
| `--native-settings FILE` | 按 Adapter | Qoder 可选叠加配置；OpenClaw 须与 `--native-state-dir` 同传；Hermes 拒绝 |
| `--native-state-dir DIR` | 按 Adapter | OpenClaw 必填的已有状态目录；Hermes 拒绝 |
| `--reloadable` | 默认关闭 | 启用受限热更新桥接模式（普通常驻 Qoder SDK 与 QwenPaw 无需此项也支持热更新） |
| `-- AGENT_ARGS...` | 可选 | 原样追加给原生程序的字面参数 |

```bash
aw run --config "$AW_HOME/aw.yaml" --agent qoder
aw run --config "$AW_HOME/aw.yaml" --agent qoder -- -p 'Read the current directory with a tool.'
```

AW 按需启动本地服务，Agent 退出后服务继续保留以供复用。详见[服务与策略更新](#服务与策略更新)、[Agent 集成指南](../../../developer-guide/zh/aw/native-agents.md)与[策略更新](../../../developer-guide/zh/aw/deployment/policy-updates.md)。

将配置文件和部署绑定文件放在服务状态目录外。也可以在该目录中使用 `settings.yaml` 和 `settings.deployment.json` 等普通文件名。
AW 保留 `aw.sock`、`io.sock`、`.aw.tmp`、`.io.tmp`、`service.log`、`service.lock`、`launch.lock`、`journal` 及其内容，以及 `config-<revision>.yaml`（64 位小写十六进制数）。
如果任一输入路径经过保留项，AW 会在启动前以退出码 `1` 退出。AW 会检查路径中的每个符号链接和最终目标。通过绑定挂载访问同一状态目录时，此规则仍然适用。请移动文件并更新路径。`aw config validate` 仍可在原位置校验文件。

### `aw connect`

注册原生 Hook、挂接原生进程或使用 `--sdk-pid` 且未指定 `--socket` 时，AW 会在更改连接前检查[输入路径](#aw-run)。

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config FILE` | 默认 `./aw.yaml` | AW 配置；与 `--socket` 互斥 |
| `--binding FILE` | 可选 | `aw/v1alpha2` 短策略部署绑定 |
| `--agent TARGET` | 原生模式 | 配置中的原生目标；与 SDK 选择器互斥 |
| `--native-profile NAME` | 按 Adapter | 持久注册使用的原生 profile；与 `--pid` 和 SDK 选择器互斥 |
| `--pid PID` | 与 `--agent` 合用可选 | 挂接调用者所有且空闲的 Qoder TUI 或 QwenPaw App 进程 |
| `--sdk-pid PID` 或 `--sdk-instance ID` | SDK 模式二选一 | 挂接已安装 SDK 监听的应用；与原生选择器互斥 |
| `--socket ABS_PATH` | SDK 模式可选 | 直接连接已有服务，替代 `--config` |
| `--timeout-ms N` | `100..30000`，默认 `5000` | 等待 SDK 应用确认的超时上限 |

不传 `--pid` 时，`aw connect --agent TARGET` 执行持久 Hook 注册；传 `--pid` 时执行属主、就绪与空闲校验。详见[进程接入](../../../developer-guide/zh/aw/deployment/process-attach.md)与[已安装 SDK 的应用](#已安装-sdk-的应用)。

### `aw disconnect`

在连接空闲时断开，保留原生进程、持久启动接线与 AW 服务：

- **原生进程**：`aw disconnect --agent TARGET --pid PID`（可选 `--config FILE`，默认 `./aw.yaml`）。
- **SDK 应用**：`aw disconnect --sdk-instance ID`（`ID` 由 `aw instance list` 获取；接受 `--config FILE` 或 `--socket ABS_PATH` 以及 `--timeout-ms N` `100..30000`，默认 `5000`；不接受 `--pid`）。

移除已停用的 Qoder 启动接线请执行 `aw instance setup --remove`。

## 服务与策略更新

### `aw update`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config FILE` 或 `--socket ABS_PATH` | 默认 `--config aw.yaml` | 指定运行中服务 |
| `--binding FILE` | 可选 | 为 `--config` 或 `--policy` 指定的短策略提供部署绑定 |
| `--agent TARGET` | 至少提供一个选择器 | 选择唯一目标根实例，或限定 `--instance` / `--pid` 范围 |
| `--instance ID` | 与 `--pid` 互斥 | 按 AW 实例 ID 选择 |
| `--pid PID` | 与 `--instance` 互斥 | 选择同用户、同 PID 命名空间内关联存活进程的唯一根实例 |
| `--policy FILE` | 与 `--socket` 同用必填（否则默认 `--config`） | 完整候选策略 |
| `--expected-revision SHA256` | 默认选中实例当前版本 | 乐观并发守卫（冲突不重试） |

目标必须支持空闲热更新并已完成清理。输出为 JSON（不要加 `--json`）。详见[策略更新](../../../developer-guide/zh/aw/deployment/policy-updates.md)。

### `aw service serve`

AW 会在创建 socket 前检查 `--state-dir` 下的[保留路径](#aw-run)。按需启动时，AW 使用该目录中经过校验的只读配置快照。

必填 `--config FILE --state-dir ABS_DIR`。在前台运行本地 AW 服务直至停止（不安装 systemd 单元）。日常启动推荐使用 `aw run` 按需拉起。

### `aw service status` 与 `aw service stop`

用 `--config FILE` 定位服务。使用短策略时，可加上 `--binding FILE` 指定部署绑定。仅指定 `--binding` 时，AW 读取当前目录的 `aw.yaml`。如果使用完整配置，或绑定指定的服务与已记录的连接不一致，AW 会拒绝该绑定。
直接使用 socket 时，单独指定 `--socket ABS_PATH`，不同时传入 `--config` 或 `--binding`。

两条命令均返回 JSON，且不会启动服务。调用 `aw service stop` 前先退出共享服务的所有 Agent。见[日常运维](operations.md)。

在 `aw service status` 的输出中，`result.approval_release_audit_gaps` 统计本次服务启动以来，未能完整记录的审批释放通知次数。
如果计数增加，请检查审计目录的可用空间和写入权限。`result.audit_healthy` 单独报告主审计的健康状态。

<a id="aw-instance-attach-与-aw-update"></a>

## `aw connect` 与 `aw update`

在共享 `aw.yaml` 所在目录执行（或显式传 `--config FILE`）。当前原生挂接支持满足[外部进程接入条件](../../../developer-guide/zh/aw/deployment/process-attach.md)的 Qoder TUI 与 QwenPaw App。挂接前暂停派发、待原生确认后恢复，并在空闲时断开：

```bash
aw connect --agent TARGET --pid NATIVE_PID
aw update --pid NATIVE_PID --policy next.yaml
aw disconnect --agent TARGET --pid NATIVE_PID
```

同一目标存在多实例时，用 `--pid` 或 `--instance` 指定。实例忙碌或被拒时原策略不变。

### 已安装 SDK 的应用

对于已安装 SDK 插件且配置 `daemon.startup: on_demand` 的应用，按 PID 挂接：

```bash
aw connect --config aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

单进程存在多个 SDK 监听时，从 `aw instance list --config aw.yaml` 获取 `--sdk-instance ID`；空闲时以 `aw disconnect --sdk-instance ID` 断开。QwenPaw 先启动、AW 后挂接见[工具后的延迟接入](../../../developer-guide/zh/aw/deployment/python-sdk.md#工具后的延迟接入)。

## 配置

所有 `aw config` 子命令均离线运行，不启动 Provider、Agent 或服务。修改 `aw.yaml` 前先退出 Agent 并停止服务，或在受支持的空闲实例上使用 `aw update`。

### `aw config init`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--prefix ABS_DIR` | 必填 | 用于包和模板校验的已有安装前缀 |
| `--config ABS_FILE` | 必填 | 位于 `--prefix` 之外的新私有配置路径（不覆盖已有文件） |
| `--state-dir ABS_DIR` | 必填 | 私有运行与审计目录（若已存在，须为当前用户所有且权限 `0700`，不可与安装文件重叠） |
| `--qoder ABS_FILE` | 未提供 `--openclaw` 时必填 | Qoder 可执行文件 |
| `--node ABS_FILE` | 与 `--openclaw` 同传 | Node 可执行文件 |
| `--openclaw ABS_FILE` | 未提供 `--qoder` 时必填 | 可读的 OpenClaw 入口脚本（需 `--node`） |
| `--provider none\|command` | 默认 `none` | 空策略或布尔命令规则；与 `--template` 互斥 |
| `--template ABS_FILE` | 可选 | 显式 Provider/发行模板 |
| `--short` | 默认关闭 | 生成 `aw/v1alpha2` 短策略及同目录的 `<config-stem>.deployment.json` 文件。AW 使用部署绑定验证短策略时，将命令规则展开为 `aw/v1alpha1`。 |
| `--template-var NAME=VALUE` | 配合 `--template` 可重复 | 字面模板替换（`NAME` 为 1–128 位 ASCII 大写字母/数字/`_`，`PREFIX` 与 `STATE` 为保留变量） |
| `--check ABS_PROGRAM` | `--provider command` 必填 | 布尔规则可执行文件 |
| `--effect block\|observe` | `--provider command` 必填 | `--check` 返回 `true` 时的动作 |
| `--reason-code CODE` | `--provider command` 必填 | 使用 1–128 个 ASCII 字母、数字、`_`、`.` 或 `-`，顺序不限。例如，两种格式都接受 `--reason-code=-x`。 |
| `-- CHECK_ARGS...` | `--provider command` 可选 | 传给 `--check` 的字面参数 |
| 共用输出选项 | 可选 | 见[输出选项](#输出选项) |

将 `--config` 放在 `--state-dir` 内时，可使用 `settings.yaml` 等文件名。
AW 服务在 `--state-dir` 的第一层保留 `aw.sock`、`io.sock`、`.aw.tmp`、`.io.tmp`、`service.log`、`service.lock`、`launch.lock`、`journal` 和 `config-<hash>.yaml`。
其中 `<hash>` 由 64 位小写十六进制数字组成。
完整模式和 `--short` 模式都会拒绝这些路径及其所有子路径。通过绑定挂载访问同一状态目录时，此规则仍然适用。

生成器支持 Qoder 与 OpenClaw；其他 Agent 按[集成指南](../../../developer-guide/zh/aw/native-agents.md)编写。详见[完整配置模板](../../../developer-guide/zh/aw/configuration.md#完整-awv1alpha1-模板)。

### `aw config validate`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config FILE` | 必填 | 待校验配置（支持相对路径） |
| `--against BASELINE_FILE` | 可选 | 校验策略更新范围。`aw/v1alpha2` 基线使用自身同目录下的 `<stem>.deployment.json`。也可使用已展开的 `aw/v1alpha1` 基线。 |
| `--binding FILE` | 可选（默认同目录 `<stem>.deployment.json`） | 仅为 `aw/v1alpha2` 候选配置（`--config`）指定部署绑定。`--config`、`--against` 和所有部署绑定均须使用普通文件或指向普通文件的符号链接。 |
| 共用输出选项 | 可选 | 见[输出选项](#输出选项) |

每个目标在全部已启用事件中最多选择 **64 个已启用步骤**（已禁用的事件/步骤及被工具选择器排除的步骤不计入）。
校验通过时，命令退出码为 `0`。根据输出确认校验范围。

- `configuration valid` 表示完整的离线校验通过。
- `schema-only check passed` 表示短策略缺少默认部署绑定，仅通过 Schema 校验。AW 跳过了交叉引用和能力检查。启动前请指定 `--binding FILE`，要求 AW 加载绑定文件。
- `policy update scope valid; runtime activation is not checked` 表示 `--against` 策略更新范围校验通过。

校验失败时，命令退出码为 `1`。配置有误时，`--json` 报告 `invalid_configuration`。脚本用法见 [CLI 自动化参考](../../../developer-guide/zh/aw/reference/cli.md)。

### `aw config show`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--config ABS_FILE` | 必填 | 已有私有配置（当前用户所有、无符号链接） |
| `--agent TARGET` | 可选 | 显示单个绑定目标的有效 Hook 需求与版本（互斥） |
| `--binding FILE` | 可选 | 指定短策略展开用绑定文件 |
| `--provider NAME` | 可选 | 显示指定 Provider（与 `--event` 互斥） |
| `--event EVENT` | 可选 | 显示指定事件 |
| `--id ID` | 可选（需 `--event`） | 显示事件内单个步骤 |
| `--sdk-target ADAPTER[/TARGET]` | 可选（互斥） | 输出 SDK 启动参数（`target`、`endpoint`、输入标志、`target_requires_service`；未唯一命中返回 `{"target":null}`） |

不加筛选时输出完整 JSON 配置（短策略输出展开后的 `aw/v1alpha1`）。输出含 Provider 私有值，分享前请先检查。
AW 默认从短策略同目录的 `<config-stem>.deployment.json` 读取绑定。使用 `--binding FILE` 可指定其他路径。
仅使用完整的 `aw/v1alpha1` 配置时，请省略 `--binding`。AW 会在读取绑定文件前拒绝该选项。

### `aw config profile`

在应用环境中生成 `aw-instrumentation-profile/v1alpha1` 文件。
先安装匹配的 AW SDK 和目标包。仅使用可信代码。
探针会导入模块并执行初始化代码。探针不调用工具，也不安装 Hook。
Node.js 探针会清除 `NODE_OPTIONS`。如果 CommonJS 包支持 `import`，请使用可写的具名导出。
如果 `import` 和 `require()` 加载不同的文件，两个文件都必须导出可写的目标函数，且函数指纹必须一致。

下例假定应用使用的 `app-tools` 包导出了同步函数 `run(input)`。
在应用目录中执行下列命令。输出路径须指向新文件。

```sh
aw config profile --runtime js --module app-tools --target run --output tools.json
sha256sum tools.json
```

AW 创建权限为 `0600` 的文件，记录包版本和函数指纹。
将文件的绝对路径和命令输出的文件摘要填入 [`sdk.profile_files`](configuration.md#固定应用工具函数)。
升级后生成新文件并更新这两项。保留原文件和摘要以便回滚。

| 选项 | 用法 |
| --- | --- |
| `--runtime`、`--module`、`--target` | 必填。依次指定 `python` 或 `js`、导入名或 npm 模块标识、以点分隔的函数或导出路径。 |
| `--package` | 如果 Python 发行包名与顶层导入名不同，指定发行包名。 |
| `--id` | 设置唯一的 Profile ID。默认使用目标路径。 |
| `--call` | 选择 `sync`（默认）、`async`、`sync_iter` 或 `async_iter`。 |
| `--event` | `tool.before`（默认）支持观察和阻断，`tool.after` 支持观察 JSON 结果。重复指定可同时启用两者。 |
| `--tool-name`、`--tool-name-from` | 指定固定名称或从字段路径读取文本。默认使用目标路径的最后一段。 |
| `--input-from` | 从字段路径读取 JSON 输入。默认为 `arg.0`。对于 `run(name, input)`，使用 `--tool-name-from arg.0 --input-from arg.1`。 |
| `--resolve-from`、`--interpreter` | 指定应用目录或入口文件及解释器。默认使用当前目录和 `PATH` 中的 `python3` 或 `node`。 |
| `--output` | 原子创建新文件。省略此选项时，将格式化的 JSON 写入标准输出。 |

### `aw config descriptor`

离线编译 `aw-deployment/v1alpha1` JSON Descriptor（固定输出 JSON，无需 `--json`）：

- 必填：`--config ABS_FILE --agent TARGET`
- 条件必填：`--profile PROFILE`——目标已配置插桩 Profile（`sdk.profiles` 或 `sdk.profile_files`）时可选（若显式指定则仅接受 `application-hooks`），其他目标均为必填。
- 可选：`--binding FILE`、`--write-config ABS_FILE`（将短策略展开为私有 JSON 供 SDK 注册使用）
- 内置 Profile：CLI 共注册 **17** 个内置 Profile（包括 `application-hooks`、常用常驻 Hook Profile 如 `qoder-public-hooks`、`qwenpaw-installed-native-hooks`、`hermes-installed-native-hooks`、`claude-resident-hooks`、`pi-worker-hooks`，以及各框架审批 Profile）。运行 `aw config descriptor --help` 查看完整列表。

命令在不启动任何进程的情况下校验配置、接线能力及 `aw.sock` 路径长度限制。输出包含配置 SHA-256、目标、Profile、服务 endpoint、输入等待标志与可用性（不含 Provider 凭据）。请将输出发布为应用用户所有的私有文件，配置或接线变动后重新生成。详见 [SDK 部署指南](../../../developer-guide/zh/aw/deployment/native-sdk.md)。

## 本地 Provider 扩展

以下命令管理本地解压且 `package.json` 声明 `aw-provider/v1alpha2` 的 Provider 扩展包，不接受 AW core、后端二进制、`manifest.json`、URL 或 RPM/DEB 包。

### `aw install`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `--bundle ABS_DIR` | 必填 | 已解压的本地 Provider 包 |
| `--prefix ABS_DIR` | 必填 | 目标扩展前缀 |
| `--dry-run` | 默认关闭 | 预览文件与冲突，不写入 |
| `--scope user\|system` | 默认 `user` | 包数据库范围（`system` 需 root 并显式指定） |
| 共用输出选项 | 可选 | 见[输出选项](#输出选项) |

### `aw uninstall`

| 参数 | 必填 / 默认值 | 含义 |
| --- | --- | --- |
| `PACKAGE...` | 可选 | 精确包 ID（省略则卸载 `--prefix` 内全部已登记包） |
| `--prefix ABS_DIR` | 必填 | 已登记的扩展前缀 |
| `--dry-run` | 默认关闭 | 预览移除与阻碍，不写入 |
| `--keep-changed` | 默认关闭 | 保留已修改或缺失的 payload 路径并清除登记 |
| `--scope user\|system` | 默认 `user` | 包数据库范围（`system` 需 root） |
| `-y`、`--yes` | 默认关闭 | 确认卸载（`--json` 或非终端必传） |
| 共用输出选项 | 可选 | 见[输出选项](#输出选项) |

外部配置与状态目录保持原样。人类视图下受阻计划将问题输出到 stderr 且 stdout 为空。见[升级与卸载](operations.md#升级与卸载)。

### `aw list`、`aw doctor` 与 `aw recover`

| 命令 | 参数 | 含义 |
| --- | --- | --- |
| `aw list` | 必填 `--installed`；可选 `--prefix ABS_DIR`、`--scope user\|system`、共用输出选项 | 读取本地安装记录 |
| `aw doctor` | 可选 `--prefix ABS_DIR`、`--scope user\|system`、共用输出选项 | 只读校验已安装文件完整性与权限 |
| `aw recover` | 可选 `--scope user\|system`、共用输出选项 | 恢复中断的包事务（`system` 需 root） |

root 身份不会自动切换 `--scope`。数据库路径与恢复流程见 [Provider bundle](../../../developer-guide/zh/aw/reference/packages.md)。

### `aw list --installed --capabilities`

编写 `aw/v1alpha2` 策略时，用已安装清单中的声明选择 Provider 能力。
命令默认读取用户数据库。使用 `--scope system` 查询系统记录，或用
`--prefix ABS_DIR` 选择一个已登记的安装目录。加上 `--provider NAME`
可精确匹配短策略中的 Provider 名。命令支持[共用输出选项](#输出选项)。

```bash
aw list --installed --capabilities
aw list --installed --capabilities --provider tokenless --json
```

`result.providers` 的每项列出 Provider 名、清单版本、能力名、模式、工具类别
及 Hook 绑定（ID、事件、操作和效果）。查询只读取 `aw install` 登记的清单。
空数组表示没有匹配的声明。选中的清单缺失、内容改变或校验失败时，查询失败。
运行 `aw doctor` 检查已安装文件。单份清单上限为 4 MiB。若选中的清单总大小
超过 16 MiB，请用 `--prefix` 或 `--provider` 缩小查询范围。
查询返回 `needs_recovery` 时会省略恢复路径。请暂停包写入操作，
在相同的作用域运行 `aw recover`。

查询省略私有模板，不启动 Provider，也不连接服务。
使用 `aw config show --config ABS_FILE --binding FILE` 查看私有部署配置，
使用 `aw plan` 检查目标的静态覆盖范围，使用 `aw service status` 查看服务运行状态。

## `aw plan`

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

## `aw inspect`

必填 `--config ABS_FILE --json`。查询服务状态并执行配置的 Provider 视图命令，不会安装缺失后端。见[日常运维](operations.md)。

## `aw audit-export`

以服务属主身份离线读取一页公共审计元数据（不启停任何进程；出错退出码 `1`）：

- 必填：`--state-dir ABS_DIR`（含 `journal/` 的状态目录）、`--request ABS_FILE`（JSON 请求文件）
- 可选：`--timeout-ms 1..60000`（默认 `5000`）

缺少源描述符的旧 Journal 返回 `source_missing`，旧版链返回 `unsupported_history`。分页与进度检查点见[公共审计导出](../../../developer-guide/zh/aw/reference/cli.md#公共审计导出)。

## `aw instance`

<a id="aw-instance-setupprepare-与-release"></a>

### `aw instance setup`

使用 `setup` 可保留 Qoder TUI/print、OpenClaw Gateway、Hermes 本机 chat 或 QwenPaw App 的原生启动命令。安装时，AW 会检查[输入路径](#aw-run)。即使文件占用保留路径，仍可用 `aw instance setup --remove` 移除已有安装。

为 Qoder 执行 `setup` 或 `setup --remove` 前，停止 Qoder 和其他写入 `$HOME/.qoder/settings.json` 的程序。
关闭该文件的所有可写句柄。命令结束后，按路径重新打开当前文件。在线挂接、探测和解除挂接无需停机。

目录锁只协调同一启动目录下的 AW 安装与移除操作。清理时，AW 会保护正式路径上的替换描述符。
其他程序不得修改或替换 AW 的内部临时文件。AW 可能漏检并发写入。如果程序替换临时文件或通过旧句柄写入，AW 无法保证恢复全部修改。

| 选项 | 适用范围 | 含义 |
| --- | --- | --- |
| `--config FILE` | `setup` | 默认 `./aw.yaml` |
| `--agent TARGET` | `setup` | 必填配置目标名 |
| `--directory ABS_DIR` | `setup` | 必填当前用户所有且组/其他不可写的目录（Qoder 要求 `0700`；Python 为专用 venv 的 `site-packages`） |
| `--remove` | 仅 Qoder `setup` | 移除停用的启动接线并保留用户 Hook（存活 owner 须先退出） |
| `--native-settings FILE`、`--native-state-dir DIR` | OpenClaw | 已有原生设置与状态目录 |
| `--native-profile DIR` | Hermes | 已连接插件的原生 profile |
| `--binding FILE` | `setup` | 短策略的可选部署绑定 |

- `setup` 输出含 `environment` 与新建 `files` 的 JSON，拒绝覆盖已有文件，保留 Python `sitecustomize`，不影响运行中进程；应用返回的环境变量并重启目标进程。
- 发布 Qoder 设置前检测到冲突时，AW 拒绝发布。交换后，如果目录同步失败、无法安全读取旧文件或旧文件内容有变化，AW 会保留旧文件并报告路径。此时保持 Qoder 停止运行，按[恢复步骤](../../../developer-guide/zh/aw/agents/qoder.md#处理安装或移除错误)处理。

### `aw instance exec`

AW 会在创建启动文件前检查[输入路径](#aw-run)。

```text
aw instance exec [--config FILE] [--binding FILE] --agent TARGET --directory ABS_DIR [-- ARGS...]
```

选择已配置插桩 Profile 的 SDK 目标。默认配置文件为 `./aw.yaml`。
使用 Python Profile 时，请在 `argv` 中指定 `python`、`python3` 或带版本号的解释器（如 `python3.12`）。
可以指定解释器路径，也可以在解释器前加 `env`，例如 `[/usr/bin/env, python3, app.py]`。
AW 会拒绝其他启动器、`env` 选项和变量赋值。
预加载模块通过 `PYTHONPATH` 加载 `sitecustomize.py`。AW 会拒绝解释器选项 `-I`、`-E` 和 `-S`。
这些值出现在脚本、模块或命令之后时，AW 会将它们原样传给应用。
使用 `aw/v1alpha2` 短策略时，可用 `--binding` 指定部署绑定文件。
每次启动时，指定一个归当前用户所有、权限为 `0700` 的新目录。
目录不存在时，AW 会创建它。应用退出后，手动删除该目录及其中的文件。

应用替换 AW，保留原 PID 和当前工作目录。
AW 将 `--` 后的参数原样追加到配置中的 `argv`。
SDK 预加载模块直接连接服务。启动器不会驻留，也不会检查就绪回执或 `.closed` 清理回执。

请在同一 PID 命名空间内，以同一用户身份运行服务和应用。
要按需启动 `on_demand` 服务，请让 init 进程作为 PID 1 回收孤儿进程，并在它之下运行 `aw instance exec`。
当 `aw instance exec` 作为 PID 1 运行时，该命名空间内没有能回收孤儿进程的祖先进程，因此 AW 无法使用服务。
当 `aw instance exec` 是子进程回收器（`PR_SET_CHILD_SUBREAPER`）时，只能复用其进程子树之外的服务。
此时，无论使用 `on_demand` 还是 `external` 模式，都请用 `aw service serve` 单独启动配置匹配的服务。
AW 会拒绝直接子进程和间接后代进程。
当 AW 无法使用服务时，强制策略（`required`）会在 `exec` 前终止启动。
如果策略允许 `native_fallback`，应用会跳过 Profile 预加载，按原生方式启动。
如果启动辅助进程退出前未确认启动结果，AW 可复用通过配置、身份和健康检查的服务。
如果仍无法确认清理结果，AW 会尝试在私有启动目录中写入 `service-cleanup-unconfirmed`。
如果应用启动也失败，错误信息会包含清理警告。
收到警告后，请在重试前执行 `aw service status --config FILE` 检查服务状态。
如果启动时使用了 `--binding FILE`，请在检查时指定同一个绑定文件。

### `aw instance list`

运行 `aw instance list --config aw.yaml` 查找支持 SDK 协作的存活应用。使用 `--binding FILE` 指定短策略的自定义绑定。要直接查询已有服务，请单独使用 `--socket ABS_PATH`，省略 `--config` 和 `--binding`。使用返回的实例 ID 运行 `aw connect --sdk-instance ID`。

<a id="发现补全与集成"></a>

## `aw completion`

运行 `aw completion bash > aw.bash` 保存补全脚本。AW 将脚本写入 stdout，需自行安装。支持 `bash`、`zsh`、`fish`、`powershell` 和 `elvish`。

## 兼容与内部入口

<a id="配置编辑命令"></a>
<a id="aw-config-native-sources"></a>

脚本和 Adapter 仍可直接调用以下命令。上级命令帮助、Shell 补全和公开命令清单均省略这些入口。

- [CLI 自动化参考](../../../developer-guide/zh/aw/reference/cli.md#隐藏的自动化与协议命令)介绍查询清单的 `aw commands [--json]`、发送服务请求的 `aw request`、运行 Provider 协议的 `aw policy`，以及准备和清理桥接资源的 `aw instance prepare` 和 `aw instance release`。
- [配置编辑器](../../../developer-guide/zh/aw/reference/configuration-editor.md)介绍处理 `aw/v1alpha1` 完整配置的 `aw config add-*`、`aw config remove-*` 和 `aw config native-sources`。

隐藏内部命令（`aw hook`、`aw bridge`、`aw scope`）仅由 Adapter 配合同版本私有 binding 调用，不出现在 `aw commands` 与补全中。切勿手工拼接调用或跨 worker 复制 binding；应用集成请使用 [Agent 指南](../../../developer-guide/zh/aw/native-agents.md)中的托管工厂。

### `aw instance --socket ABS_PATH`

显式 Adapter 连接同用户 daemon 的底层 JSON 登记协议（必填 `--socket ABS_PATH`；`--timeout-ms` `1..60000`，默认 `30000`）。`--connect` 无需 stdin 即可核验服务身份；其余操作从 stdin 读入 JSON 并返回 JSON。

```bash
AW_SOCKET=/absolute/private/state/aw.sock
aw instance --socket "$AW_SOCKET" --connect
```

确认输出包含 `"connected": true`。详见[独立实例接入](../../../developer-guide/zh/aw/deployment/independent-instances.md)。

### 已移除的命令

升级 AW 前，请更新使用以下旧命令的脚本。

| 已移除命令 | 当前命令 |
| --- | --- |
| `aw serve` | `aw service serve` |
| `aw status` | `aw service status` |
| `aw stop` | `aw service stop` |
| `aw validate` | `aw config validate`（脚本请用 `--json`：`format: 1`、`status`、`result`/`error`） |
| `aw agent connect`、原生 `aw install --config FILE --agent TARGET`、`aw instance attach` | `aw connect`（`--config` 默认 `aw.yaml`） |
| 原生 `aw connect --pid PID --remove` / `aw instance attach --pid PID --remove` | `aw disconnect --agent TARGET --pid PID` |
| `aw instance detach --sdk-instance ID` | `aw disconnect --sdk-instance ID` |
| `aw instance update` | `aw update` |
