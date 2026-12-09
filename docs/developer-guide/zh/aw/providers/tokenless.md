# Tokenless Provider 接入参考

[English](../../../en/aw/providers/tokenless.md)

本页用于组件接入与维护。安装和日常使用请阅读[用户指南](../../../../user-guide/zh/aw/tokenless.md)。

可选的 Tokenless Provider 将已完成工具的模型可见文本替换为 Tokenless 按配置的可逆性
策略选中的压缩结果。AW 检查替换边界，不独立证明语义无损。
Qoder CLI/SDK、OpenClaw、QwenPaw、Hermes、Pi、AgentScope SDK 2.0.6 及 Claude SDK 原生 Bash 共用 Provider 接口，支持 PreTool 命令优化
与 PostTool 压缩。Schema 压缩和授权恢复仍是独立能力。

## 安装与启用

使用 [AW 交付归档](../../../../user-guide/zh/aw/installation.md)。Provider
归档只包含桥接程序、示例与模板。Tokenless 后端 CLI 由后端 owner 单独安装。
CLI 内链接 RTK v0.49.0，附带 Tokenless 的统计、pytest 和库化补丁，无需单独的
`rtk` 可执行文件。Provider prefix 不包含后端程序或 RTK 源码/来源回执。

重试建议以绝对路径调用所配置的 CLI，形式为 `tokenless rtk`；AW 不从 PATH 或 HOME
查找 RTK。只有当命令调用所配置的路径、它最终指向的文件或名为 `tokenless` 的可执行文件时，
其输出才被 Provider 视为 RTK 已处理。若所配置的路径是启动 CLI 的脚本，CLI 文件须名为
`tokenless`。

通过普通 Makefile 安装 AW CLI；可选 Provider 桥接程序通过 Provider API
安装到独立扩展 prefix。初始化时选择显式 Tokenless 模板，提供 `PROVIDERS_DIR` 和
`TOKENLESS_CLI`。组合模板另外要求 `SEC_CORE_CLI` 和 `SOCKET`。
模板没有包要求，原生 Provider prefix 不登记 AW 记录也能使用。
完整命令见[用户指南](../../../../user-guide/zh/aw/tokenless.md)。安装文件不启用 Provider。

受支持的 target 接入时复制[共用示例](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml)，
替换可执行路径，并将两个 state 目录都放到不可变安装前缀之外。原生 profile 和各框架
启动参数见 [AW 指南](../validation.md)。

AgentScope SDK 的每个公共工厂都需通过 `AwBridge` 接线；
[SDK 生命周期示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml)
组合 sec-core 检查/观察与两项 Tokenless 操作。Python 和工厂设置见
[SDK 启动合同](../agents/agentscope.md)。

Pi 使用 [Pi 启动指南](../agents/pi.md)中的 SDK 应用工厂；
包配置生成器仍只面向 Qoder/OpenClaw。

Provider 私有配置要求 `version: 1`。短策略压缩设置 `best_effort: true`，
使 `post_tool` 遇到 CLI 故障时保留原始输出。该字段默认为 `false`，故障会上报 AW。短策略编译器需配套部署支持此字段的
Provider，较早的 Provider 会在配置校验时拒绝未知字段。固定 argv 为
`aw-provider-tokenless --cli ABS_FILE --data-dir ABS_DIR`。早期模板生成的配置可能追加
`--rtk ABS_FILE --rtk-sha256 HEX`；由于 CLI 改写为调用自身，Provider 仍接受这对参数，
但不再读取或执行。view 命令拒绝这对参数。
桥接通过 Protocol v2 调用 `tokenless compress`，为该子进程设置 `TOKENLESS_DATA_DIR`。CLI 统计使用 AW
提供的 Agent、Session 和工具调用标识。CLI 统计度量选中的压缩，不证明原生采用。

PreTool 首次调用会声明支持无损 PostTool 替换。如果 CLI 因请求结构不兼容返回退出码 2，
桥接会在原调用期限内使用基础改写能力重试。当 `--cli` 直接或通过符号链接指向 ELF 二进制文件时，
桥接在可写的 `--data-dir` 中缓存成功的重试结果。替换二进制文件或切换符号链接目标后，
下次调用会重新协商。启动脚本可以独立切换后端，因此通过脚本调用时，桥接每次都会协商。

AW Journal 保存元数据，Tokenless 可独立保存完整压缩文本。录制开关与数据位置见[数据与隐私](../../../../user-guide/zh/aw/tokenless.md#数据与隐私)。

## PreTool 与权限行为

源码模板与共享示例中的 Qoder 路由通过 `tool.before` → `pre_tool` 配置
`effects: [replace_input]`、`on_error: block`，需要包含输入替换能力的构建。
已发布的 AW 0.1.0 使用 `effects: [block]` 的重试模式。支持的 Shell 工具为
`Bash`、`exec`、`terminal`、`shell`、`run_shell_command`、`execute_shell_command`
（不区分大小写），且要求非空字符串 `command`。其他输入保持中立，不调用 CLI。

输入替换复用 Tokenless Protocol v2 的 `replace_arguments`。AW 保留原调用身份，
让后续 before 步骤检查候选参数，全部检查通过后，由最后一个回调交付改写。
改写步骤必须排在首个适用的 before 位置，只声明 `[replace_input]`；所有 before
步骤使用 `on_error: block`，sec-core 扫描放在改写之后。Qoder CLI/SDK、Claude SDK、
QwenPaw、Hermes、Pi 和 AgentScope 在同次调用中采用已检查参数，继续经过原生权限检查。
改写不授予批准权限，保留 command 以外的参数。

OpenClaw 2026.9.6 可能保留先前插件审批时冻结的参数，忽略后续已检查的替换。
适配器因此拒绝 `replace_input`。Qoder/OpenClaw 共用配置时，`tokenless.json` 和
`sec-core-tokenless.json` 为 OpenClaw 选择单独的阻断后重试步骤；组合模板先扫描原命令。
仅使用 OpenClaw 的模板在双目标配置中对两者都使用阻断后重试。

既有 `[block]` 配置继续返回重试建议，沿用所配失败动作；需要显式修改配置才能采用输入替换。

Tokenless 接入层从实际执行参数中识别独立的归属 RTK 包装（由绝对路径的 `tokenless`
执行其 `rtk` 子命令），并将
`output_optimization: rtk` 传入 PostTool。重试可以使用不同于原阻断调用的 ID。
带引号或转义的参数字面量，以及符号链接状态目录，均保留该归属。支持的执行前缀为
字面环境变量赋值、`env NAME=value ...`、不带选项的 `sudo`、`noglob`、`command`、
`exec`，以及 `shadowenv exec --`；这些形式可以组合。其他包装形式（包括额外选项）、
裸 RTK 命令、外部归属或复合 Shell 命令不推断 RTK 归属。输入替换模式下，CLI 故障、非法响应或超时阻断待执行调用；
旧重试模式沿用所配失败动作。保留 Tokenless PostTool、关闭其 PreTool 时，从模板
JSON 的 `events.tool.before.steps` 或生成的 AW 配置的
`spec.events.tool.before.steps` 删除以下步骤：

| 模板 | 删除的步骤 ID |
| --- | --- |
| `tokenless.json` | `rewrite-command`、`retry-command-openclaw` |
| `tokenless-openclaw.json` | `rewrite-command` |
| `sec-core-tokenless.json` | `rewrite-command`、`retry-command-openclaw` |
| `sec-core-tokenless-openclaw.json` | `rewrite-command` |

两个组合模板须保留启用且必需的 `tool.before` 事件及其中的 `scan-code` 步骤，
并保持 `on_error: block`。仅在 Tokenless 单独模板的步骤列表清空后删除整个
`tool.before` 事件。所有模板均保留 Tokenless Provider 和 `tool.after` 中的
`compress-result`；组合模板还保留 `observe-completion`。

当前恢复能力为 `none`。恢复入口、Stash、恢复作用域及恢复输出旁路由 Tokenless
接入层负责；启用 PreTool 不会自动获得这些能力或 Schema 压缩。已识别的原始 pnpm 输出
仍可使用 `build_log_reduction` 压紧通知、依赖清单和装饰条布局，恢复等级为语义 `lossless`，
不写 Stash。同一标签也用于进度省略；省略报告 `retrievable` 并要求可用的恢复路径，恢复为 `none` 时不可用。
这不改变 `pnpm install` 的 PreTool 归属或 RTK 输出旁路规则。
详见 [pnpm 边界](../../../../user-guide/zh/tokenless/index.md#pnpm-安装输出)。

## 结果与故障行为

| 框架 | 模型可见结果替换入口 |
| --- | --- |
| Qoder | AW 适配器中的 `PostToolUse` → `hookSpecificOutput.updatedToolOutput` 字符串 |
| OpenClaw | 下一次模型请求前的 `registerAgentToolResultMiddleware` |
| QwenPaw | Acting middleware 返回的最终 AgentScope `ToolResponse` |
| Hermes | `transform_tool_result` 最终字符串回调 |
| Pi SDK | 原 callback 之后的 Core `afterToolCall` content override |
| Claude SDK | `PostToolUse` → `hookSpecificOutput.updatedToolOutput` 原生 Bash envelope |
| AgentScope SDK 2.0.6 | 公共工厂 Bridge 返回最终 `ToolResponse` |

OpenClaw 要求 middleware API 和显式插件启用；AW 生成的原生 profile 声明 middleware
合同。观察型 `after_tool_call` 的返回值无法替换模型可见内容。

仅投影受支持的单个文本槽。Media、多个 Content Block、流式中间块以及未成功的工具
结果保持原样。替换保留原生 metadata 和 envelope 字段。AW 的 Qoder 适配器目前将结构化
envelope 序列化为字符串替换。独立 Tokenless Qoder 插件仅在回填原生 Bash `stdout`
时保留对象；其他结果形态沿用 JSON 字符串返回。Bash 对象的其他字段保持原值，
由 Qoder 决定如何将这些字段渲染到模型上下文。
AW 通过启发式规则推断 `content_origin`。提取到命令时标为 `command_output`；
没有命令时，按工具名将已知 Shell 工具标为 `command_output`，
已知文件读取工具标为 `file_content`，其余标为 `api_response`。

Tokenless 会将 `cat page.html` 这类纯文件打印细化为 `file_read`，并用于统计。
`file_read` 保留适用的输出压缩并保护 HTML 源码；`file_content` 跳过压缩。

OpenClaw 的 after 事件 `tool_name` 统计和 AW Journal 元数据使用小写策略名
（例如 `Bash` 变为 `exec`）；before 事件保留原名用于 sec-core 查找。跨阶段关联应使用
Session/工具调用 ID，而不是工具名。

恢复能力显式为 `none`，因此 Tokenless 只能采用无需授权恢复入口的允许候选。不追加
压缩副本或上下文消息。`dry_run`、`no_savings` 和不可用恢复均保留原结果。CLI 失败、
非法响应、身份不匹配、超时和输出超限属于 AW 故障，由 `on_error: report` 处理，原生
结果保留。AW 持久 Journal 仍仅记录元数据，不保存替换文本。

在 `tool.after.steps` 中保留既有完成观察和用户自定义 Hook，将压缩放在最后。
启用结果替换时，Qoder、QwenPaw、Hermes、Pi 和 AgentScope SDK 按声明顺序执行这些步骤，观察步骤看到原结果。
只有最后一个结构化步骤可以请求 `replace_result`；替换后还有启用步骤，或有第二个
替换步骤时，准入会拒绝。观察 Provider 保持原输入形态，只有替换 Provider 收到文本
投影。所有步骤共享一个事件截止时间；观察或用户 Hook 故障按 `report` 处理，预算
未耗尽时继续执行后续步骤。

Qoder 保留独立的原生回调，仅在 AW 服务内部约束自身 after 调用的顺序，不强制设置
原生 `sequential`，不改变外部 Hook 的调度。用户显式配置该选项时，仍遵循 Qoder
对整个匹配计划生效的原生语义。QwenPaw 和 AgentScope SDK 反向注册 after 链，使 middleware 解包时
保持配置顺序；Hermes 保留完成观察，并在原生最终结果转换阶段压缩。

OpenClaw 的原生完成事件发生在结果 middleware 之后，因此先压缩，再在原生 after
点位按配置顺序执行完成观察。观察保留原生 `error`、`durationMs` 等完成字段，结果
使用 OpenClaw 对压缩前内容的脱敏视图。两个阶段共享 AW 截止时间和单次执行声明。
同一插件实例的所有会话合计最多保留 32 个待观察的原结果快照，完成或会话结束时清理。
包含两个原生视图的序列化回调帧必须小于等于 1 MiB，因此可用工具文本大小更小，具体
取决于 JSON 转义和元数据。达到快照数量或帧大小限制时跳过压缩。
middleware API 缺失时警告并停用压缩，保留 before 阻断和原生完成观察。
启动回执报告 `degraded: "result_middleware_unavailable"`，AW 输出
`native hooks ready (degraded: result replacement unavailable)`，不因此导致启动失败。
回执仍统计配置步骤数，不表示缺失的替换 handler 已注册。AW 步骤列表之外的 Hook 仍由框架调度。
这些会话应禁用重叠的 Tokenless 原生插件，避免重复压缩和统计。

Provider 消息沿用 AW 的 1 MiB 限制，包括原事件和投影文本。若仅投影导致超限，AW 省略投影，
保留原事件的审计；压缩降级为不替换。CLI 调用共享剩余 AW
预算，并限制 stdout/stderr。Host 限制整个 Provider 进程；直接调用方必须关闭 stdin
并自行限制生命周期。

禁用 PostTool 时删除压缩步骤；仅在没有 PreTool 步骤继续引用时删除 Provider。
停止 AW 后用新配置重新启动。已有会话不会
热重载。外部 Tokenless state 目录按数据保留需求保留或删除。

Claude SDK 使用 [AW 指南](../agents/claude-sdk.md) 中的显式 worker 工厂。单个 AW callback 已按顺序等待步骤。原生 Bash stdout 与原生 HTTP MCP 的模型可见字符串（structuredContent 序列化或单一文本块）可替换；受管 SDK MCP 沿用自身单文本替换。原生回调不提供可靠的 MCP 业务错误状态。配置 AW replacement 时拒绝既有原生 callback 的输出改写。

## Panel 只读查询

桌面接入只读取一个快照，不解析私有配置，也不直接调用通用服务 RPC：

```bash
aw inspect --config /absolute/path/to/aw.yaml --json
```

使用匹配的 AW 二进制。新生成的 Tokenless 配置自动登记可选 view；已有配置需先退出
Agent、停止原服务，再离线编辑。在 Tokenless Provider 既有 `transport` 同级添加，
不要放进私有 `config`：

```yaml
view:
  protocol: aw-provider-view/v1alpha1
  implementation: tokenless
  transport:
    type: stdio
    location: agent
    argv:
      - /absolute/path/to/aw-provider-tokenless
      - --view
      - --cli
      - /absolute/path/to/tokenless
      - --data-dir
      - /absolute/path/to/tokenless-state
```

CLI、数据目录和用户上下文应与压缩一致。当前只查询登记目录中的 `stats.db`；
非空 `TOKENLESS_STATS_DB` 或有效 DSH 别名覆盖返回 unsupported。AW 不直接读组件数据库。
缺库返回 no_data，不初始化空库。已有库通过公共 CLI 查询，可能发生迁移或维护，
不能理解为文件系统完全无写入。

快照版本为 `aw-panel/v1alpha1`，时间字段 `generated_at_ms` / `observed_at_ms`
使用 Unix 毫秒。内容包括服务状态、Provider 卡片和本次服务启动后最近最多 20 条完成步骤
元数据，新记录在前。服务重启清空该展示缓存，持久审计保持不变。离线查询不启动服务，
也不准备事件 Provider。`health.summary` 只确认配置；准入、原生就绪、后台存活状态
保持 unknown，采用状态保持 unverified。未登记 view 的 Provider 仍正常运行，指标显示 unsupported。

Tokenless 指标复用 `stats summary --json --limit 200`（schema `1.1`）。窗口为组件
存储中筛除 dry-run 前的最近 200 条记录，可能含其他接入的数据。展示时标注该范围内的
选中候选估算收益，不称为今日、当前 Agent、计费或净收益。录制开关保持 unknown；
关闭录制后仍可能存在历史数据。快照不含工具正文、凭据、私有 argv、环境或配置；
组件原有留存策略仍适用。

view 失败只影响对应卡片。每 Provider 最多两秒，完整快照最多三秒，另有有界执行器
清理宽限；输出最多 1 MiB。客户端合并重复刷新，丢弃旧请求、旧配置/服务 generation
的响应，隐藏时暂停轮询，可见时最多每五秒刷新。此 CLI 不实现 GUI、批准或策略修改。
回退到旧 AW 二进制前，先离线删除可选 `view` 字段。

[Schema](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/schemas/view-v1alpha1.schema.json)
的 `$defs/panel` 定义快照；[fixture](https://github.com/agentic-os-org/ANOLISA/tree/main/src/aw/crates/aw-provider/examples/views)
覆盖正常、离线、缺组件、无数据、部分失败和陈旧状态。
[开发合同](views.md)定义登记、错误和关联规则。

## 从源码构建

在 Linux 上从仓库根目录执行：

```bash
cargo build --locked --manifest-path providers/tokenless/Cargo.toml
bash src/tokenless/packaging/build/setup-rtk.sh
cargo build --locked --manifest-path src/tokenless/Cargo.toml -p tokenless-cli
```

setup 脚本下载并修补 CLI 所链接的固定版本 RTK 源码。

将生成的 `providers/tokenless/target/debug/aw-provider-tokenless` 和
`src/tokenless/target/debug/tokenless` 路径填入共用示例。构建独立桥接归档时，
为 distribution 的 `aw-packages` 目标选择 `COMPONENTS=tokenless`。
Tokenless 后端仍由独立 core 组件交付。

常驻 Claude 客户端通过 aw_claude.create_sdk_mcp_server 接入进程内 MCP 结果。公开 handler 提供可靠 is_error，成功单文本块可压缩，错误、多块、媒体和结构化结果保留 envelope。详见[受管 MCP 合同](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/zh/adapters/claude-mcp.md)。Schema/BeforeModel 与 Retrieve 仍需独立能力准入和接点工作。
