# ws-ckpt Agent 接入

[English](../../en/ws-ckpt/framework-integration.md)

先安装[服务和 CLI](installation.md)。受保护工作区不能是 Agent 启动目录或其父目录，
详见[工作区路径限制](troubleshooting.md#重要注意事项)。

## 通过 AW 自动拍快照

通过 AW 启动 Qoder 后，ws-ckpt Provider 可以在 `input.submit` 时拍快照，保存 Qoder
处理输入前的工作区状态。按[Provider 归档指南](../../../../providers/ws-ckpt/README_zh.md#安装-provider-归档)
安装 Provider，并用随包模板启动 Qoder。自动快照默认关闭。Qoder 发现随包提供的
Skill 后，即可通过它绑定工作区并开启自动快照。

## 插件安装

使用 OpenClaw（>= 2026.4.24）或 Hermes 时，由实际 Agent 用户注册插件。

**使用 OpenClaw 2026.8.1 至 2026.9.3 时，请在安装插件前**升级到 2026.9.4 或更高版本，
或在 `~/.openclaw/ws-ckpt.json` 中将 `workspace` 设为 OpenClaw 从未登记过的独立项目目录。
如果设置了 `OPENCLAW_STATE_DIR`，请将 `ws-ckpt.json` 放在该目录下。
自动检查点会为所选目录创建快照。

这些版本不支持由 ws-ckpt 接管 OpenClaw 已登记的活动工作区。即使尚未开启
`autoCheckpoint`，插件注册时也可能对默认目录 `~/.openclaw/workspace` 执行
`ws-ckpt init`。原目录被替换为符号链接后，解析出的实际路径会改变，可能导致所有
Agent 回合失败。显式将 `workspace` 设为同一目录也有此风险。其他受支持版本仍按默认方式
初始化工作区，开启 `autoCheckpoint` 后会在回合结束时自动创建快照。

如果回合已因 `workspace path alias points to a different current target` 失败，
请升级到 OpenClaw 2026.9.4 或更高版本，再运行 `openclaw doctor --fix`。
仅在核实新目标仍是原工作区后确认迁移。2026.8.1 至 2026.9.3 的 Doctor 无法修复此别名冲突。

为你的 Agent 运行时安装 ws-ckpt 插件：

```bash
# OpenClaw
ws-ckpt plugin install --runtime openclaw

# Hermes
ws-ckpt plugin install --runtime hermes

# 卸载
ws-ckpt plugin uninstall --runtime openclaw
```

`plugin install` 会先执行 detect 脚本检查前置条件（exit 2 = 缺前置依赖，中止；exit 1 = 未安装但可安装，继续），通过后再执行 install 脚本。RPM 安装的脚本位于 `/usr/share/anolisa/adapters/ws-ckpt/<runtime>/`；源码默认安装前缀为 `/usr/local`，对应路径为 `/usr/local/share/anolisa/adapters/ws-ckpt/<runtime>/`。使用 `ws-ckpt plugin install` 可按 CLI 的发现规则选择脚本，无需手工固定路径。

对于 Hermes，每次 `plugins enable` 或 `plugins disable` 调用的超时为 30 秒，随后最多再等待 5 秒便强制终止。启用失败或超时时，安装会保留插件链接并告警，待 Hermes 恢复响应后可手动执行 `hermes plugins enable ws-ckpt`。禁用失败或超时时，卸载会告警并继续删除本地插件、配置项及 skill。运行中的 gateway 可能仍需执行 `hermes gateway restart` 才能应用变更。这些时限仅适用于 Hermes CLI 调用，不是整个安装或卸载过程的时限。

OpenClaw 插件要求 OpenClaw >= 2026.4.24。在 2026.2.13 到 <2026.4.24 的版本上，回合结束自动快照不可用；安装会在修改插件或配置前以非零状态退出。请升级到 2026.4.24 或更高版本后重新安装。卸载的配置安全写入下限仍为 2026.2.13。OpenClaw >= 2026.9.1 使用条件配置写入；受支持且低于 2026.9.1 的版本仅在根配置不含 `$include` 时使用普通 JSON 写入，否则安装会在安装插件前中止，并要求升级 OpenClaw。版本无法解析、缺少写入能力或 allowlist 更新失败时，安装同样会中止，避免留下不完整的集成。卸载仍采用 best-effort：本地插件文件会被删除；若不存在安全的配置写入路径，则跳过 plugin unregister 和 allowlist 清理并输出告警。

如果通过 ANOLISA 管理 ws-ckpt 软件包，`anolisa adapter enable ws-ckpt openclaw` 也会为回合结束自动快照设置会话 hook 权限。

独立安装器会通过 `openclaw config set plugins.entries.ws-ckpt.hooks.allowConversationAccess true` 授予会话 hook 访问权限。重启运行中的 gateway 前，安装器会核对 CLI 和 daemon 配置路径均解析到安装目标配置；服务环境字段仅作可选的补充检查。重启可能打断正在执行的 Agent 回合，请在空闲时安装或更新。没有 gateway 运行时，安装会跳过重启并成功退出：授权已保存，下次使用此配置启动时生效，离线 `--local` 自动快照已就绪。若 gateway 正在运行或状态未核实，且无法确认重启目标，则需要手动重启对应实例；错误信息会指出缺失或不匹配的字段及配置路径。

若授权保存后重启失败，安装器会再次检查 gateway 状态。服务已停止或被移除，且没有 gateway 监听时，安装仍会成功退出并提示下次启动生效。配置非法、健康检查超时或 gateway 状态无法核实仍会导致非零退出；插件保持启用，权限也保留在磁盘上。恢复 gateway 服务后，请在空闲时使用相同的 `OPENCLAW_STATE_DIR` 和 `OPENCLAW_CONFIG_PATH` 设置，重新运行 `ws-ckpt plugin install --runtime openclaw`。重装会读取已保存的权限并重试重启。

配置好工作区后，如果 OpenClaw CLI 支持运行时检查，可在同一配置环境下执行以下命令核对工具注册情况。此操作会加载插件，可能触发工作区初始化。

```bash
openclaw plugins inspect ws-ckpt --runtime --json
```

确认 `plugin.toolNames` 列出了全部 7 个 `ws-ckpt-*` 工具，其中应包含 `ws-ckpt-status`。即使工具注册失败，插件状态也可能显示为 `loaded`。若诊断信息提到 `contracts.tools`，请检查已安装的 `openclaw.plugin.json` 是否声明了这些工具。仅修改允许列表无法补齐缺失的声明。

## 自然语言用法（Agent 驱动）

安装 ws-ckpt skill 后，Agent 可通过自然语言操作检查点：

| 意图 | 示例表达 |
|------|----------|
| 创建检查点 | "保存工作区"、"开始前先做个快照" |
| 回滚 | "撤销所有修改"、"恢复到上一个好的状态" |
| 列出检查点 | "显示所有保存的状态"、"列出我的检查点" |
| 差异对比 | "上次保存后改了什么？" |

OpenClaw 检查点和 Hermes 自动检查点需要 ws-ckpt CLI 0.8.0 或更高版本。
升级后请重启 Agent，刷新缓存的版本检查结果。工作区为空时，插件会说明跳过
检查点的原因。若因响应丢失而无法确认结果，快照可能已经创建。
Hermes 会在提示中显示本次请求的快照 ID。
重试前请用 `ws-ckpt list -w <workspace>` 核对该 ID。
OpenClaw 只会将确认创建成功的快照加入工作区缓存。

恢复后若被 OpenClaw 阻断，请按[对应版本的恢复说明](troubleshooting.md#回滚-openclaw-工作区可能触发安全阻断)处理。

## 插件配置

### OpenClaw 插件配置

```json
// ~/.openclaw/ws-ckpt.json
{
  "autoCheckpoint": true,
  "workspace": "/home/user/projects/my-project"
}
```

在 OpenClaw 或 Hermes 中使用 `ws-ckpt-config` 设置默认 `workspace` 时，
请输入绝对路径或与注册记录完全匹配的工作区 ID。输入无效时，工具会报错，
当前工作区和定时快照任务保持原样。
使用默认目录 `~/.openclaw/workspace` 前，请查看[OpenClaw 版本限制](#插件安装)。

如果更新保存了新目标并返回初始化警告，配置仍会显示新目标。新工作区就绪前，
未指定工作区的创建检查点、回滚、回滚预览和删除快照操作会报错，插件也会跳过自动检查点。
显式传入 `workspace` 的操作仍使用指定目标。工作区初始化仍在进行或已失败时，
`ws-ckpt-list`、`ws-ckpt-diff` 和 `ws-ckpt-status` 也会报告配置的默认工作区未就绪。
如果插件注册或环境检查失败，这些工具会提示插件不可用。

解决警告所报告的问题后，在目标目录之外的会话中，请 Agent 将默认工作区重新设为同一路径或 ID。
例如，可以说「请把默认工作区重新设为 `/projects/b`」。Agent 会重试初始化，成功后即可恢复默认操作。

自动检查点已启用且默认工作区就绪时，OpenClaw 每轮结束都会解析配置中的工作区 ID，
即使没有待处理的回滚跳过记录。查询失败时，OpenClaw 会记录错误并跳过本轮检查点。

OpenClaw 和 Hermes 同步 `cronSchedules` 时，会管理使用插件生成的快照 ID、消息和 cron 元数据的条目。给手动设置的夜间任务指定自己的快照 ID 或消息，就可以在同一工作区保留独立的快照计划。

同步定时快照时，两个插件沿用与 CLI `-w` 相同的选择器规则：只有符合生成 ID 格式
（`ws-` 后跟六位小写十六进制数字，可带 `-2` 这样的碰撞后缀，如 `ws-abc123`、
`ws-abc123-2`）的名称才按工作区 ID 原样保留；其余裸名称（包括 `ws-project`）
都按相对目录路径处理。
如果已有配置使用 `project` 或 `./project` 这样的相对路径，两个插件会以同步时 Agent 的工作目录为基准，
将绝对路径写入定时任务。即使 cron 从其他目录运行，任务仍指向原工作区。
下次同步会替换旧版插件用相同相对路径生成的条目。
如果解析工作区或启动程序时需要用到工作目录，而目录路径不是有效的 UTF-8，插件会停止同步，保留原有定时任务。
请从路径为有效 UTF-8 的目录启动 Agent 后重新同步。
如果经常从不同目录启动 Agent，建议使用绝对路径或已注册的工作区 ID。
更换启动目录前，请先在原目录移除旧计划。

定时快照支持路径中含 `%` 的工作区。但如果路径里 `%` 前紧跟字面量反斜杠（例如
`/data/a\%b`），这是永久限制：cron 会吞掉 `%` 前的反斜杠，任何 crontab 行都无法把
该路径原样传给 `ws-ckpt`。为这类工作区添加或设置定时计划会失败，重试也无效；请重命名
目录，或改用 `%` 前没有反斜杠的路径。删除计划仍然可用：把 `cronSchedules` 设为空列表
或迁移到其他工作区时，插件会删除它为该路径生成的条目，并保留其他 crontab 行。如需手动
清理，执行 `crontab -e`，删除该路径对应的 `ws-ckpt checkpoint -w` 行；crontab 中 `%`
前的反斜杠会显示为两个（`-w '/data/a\\%b'`）。

### Hermes 插件配置

在同一个 Hermes 进程内，并发的 `ws-ckpt-config` 更新会依次执行。
同时向 `cronSchedules` 添加两条不同的计划时，两条都会保留。
会话启动时的同步也按相同顺序执行，避免重新安装已成功删除的任务。

Hermes 同步计划时，从 Agent 的 `PATH` 查找 `ws-ckpt`，并将可执行文件的绝对路径
写入 crontab。使用自定义安装前缀时，先将其 `bin` 目录加入该 `PATH`。
如果找不到 CLI，同步失败并保留现有 crontab；删除计划不要求程序仍已安装。

```bash
hermes config set plugins.ws-ckpt.workspace /home/user/projects/my-project
```

### 回滚后的自动检查点

插件成功执行非预览回滚后，仅跳过被恢复工作区在下一次轮次结束时的自动检查点。
例如，显式回滚工作区 B 后，配置中的工作区 A 仍会正常创建自动检查点。
如果在 hook 执行前切换工作区，仅当 hook 实际操作的是本轮已恢复的工作区时才会跳过。
匹配的轮次结束 hook 会清除待消费的跳过记录，即使自动检查点已关闭或插件不可用。
预览和失败的回滚不会设置跳过记录。

OpenClaw 将回滚工具绑定到宿主提供的 `sessionKey`；工具工厂还提供 `sessionId` 时，
会同时绑定该标识。其他会话的 `agent_end` 不会消费这份状态。OpenClaw 2026.2.13 的
工具工厂不提供 `sessionId`，因此兼容路径仅使用 `sessionKey`，无法区分复用该 key 的重置。
新版上下文带有 `sessionId` 时可区分这些会话实例。宿主没有提供 `sessionKey` 时，回滚仍可执行，
但不会设置跳过记录；缺少会话身份的 hook 也不会清除其他会话的记录。工具工厂不提供 `runId`，
所以本机制不区分同一会话内的并发运行。待消费状态保留在内存中，直到匹配的轮次结束或插件进程退出。

Hermes 将回滚工具绑定到宿主传给工具 handler 和 `on_session_end` 的 `session_id`。
其他会话的轮次结束不会消费这份状态；没有 `session_id` 的轮次结束也不会清除其他会话的记录。
Hermes 自 2026.6.19 起向工具 handler 传递 `session_id`；更早的版本上回滚仍可执行，
但不会设置跳过记录，下一次轮次结束时正常创建自动检查点。待消费状态保留在内存中，
直到该会话的下一次轮次结束或插件进程退出。

回滚可以使用工作区 ID 或注册路径。没有路径分隔符的参数（`.` 和 `..` 除外）会在非预览回滚前
通过 `ws-ckpt status -w <selector> --format json` 解析。查询失败时插件会跳过回滚。
请检查 daemon 状态，或改用注册的绝对路径。

启用自动检查点后，Hermes 在会话开始和每轮结束检查工作区，裸 ID 按 ID 解析。
未配置、解析失败或当前目录位于工作区内时，记录原因并跳过本次快照；下次 hook
重新检查，通过后恢复，无需重启。跳过原因可在 CLI 终端或 Gateway 日志查看。

使用注册路径可跳过工作区 ID 查询。查询和实际操作是独立的 daemon 请求，工作区可能在两者之间被注销或重新注册。

使用路径时，请使用工作区的注册路径，包括路径末尾的符号链接，而不是链接所指向的当前快照目录。
父目录别名和等价路径写法仍表示同一个注册路径。

### Hermes 快照列表分页

快照历史较大时，使用现有 `ws-ckpt-list` 工具请求有数量上限的第一页，
之后按需读取下一页：

```json
{"limit":20}
```

成功响应为 JSON 字符串，内容是
`{"success":true,"snapshots":[...],"next_cursor":"..."}`。将返回的游标原样传入下一次调用：

```json
{"limit":20,"cursor":"<next_cursor>"}
```

只有 `next_cursor:null` 表示遍历结束。短页或空页仍可能带有续页游标。
续页期间保持配置的工作区不变。`limit` 必须是 1 至 10000 的整数；布尔值、
小数、字符串和显式 null 均无效。`cursor` 必须是非空字符串，显式 null 无效。
仅传游标时沿用 CLI 的默认页大小 1000。

添加 `"reverse":true` 可从最新快照开始。每次续页都必须重复相同的值；游标与
方向绑定，省略或改变方向会返回 CLI 错误，不会静默切换顺序：

```json
{"limit":2,"reverse":true}
{"limit":2,"cursor":"<next_cursor>","reverse":true}
```

`reverse` 必须是布尔值；省略或传 `false` 保持最早的快照优先。未传 `limit` 和
`cursor` 时仍返回完整表格，包括同时传 `reverse` 的情况。

未传 `limit` 或 `cursor` 时，`{}` 保留完整表格及原有
`{"success":true,"output":"..."}` 响应。显式分页只执行一次 CLI 调用，
返回 `snapshots` 和 `next_cursor`，不添加 `output` 包装，也不自动遍历。
分页需要支持该功能的 CLI 和匹配的 daemon；这里不指定未经验证的最低发行版本。
CLI 缺失、不支持参数、游标无效或跨工作区、daemon 故障、超时及分页输出格式异常，
均返回 `{"success":false,"error":"..."}`，不会重试完整列表。

每个快照对象均原样保留，包括嵌套 `meta`、未知字段、`detail:"summary"`
和 `omitted_fields`；省略的字段保持不存在。`elapsed_secs` 等 CLI 顶层附加字段
会被忽略。条目数量上限不取代 daemon 的字节预算，因此仍可能出现摘要条目和短页。
分页沿用快照列表的升序及弱一致性：创建或删除快照期间，列表不是固定时间点的视图。
此选项不修改 checkpoint/rollback 状态或插件配置。OpenClaw 的列表工具保持原行为。

CLI 分页见[查询大量快照](cli-reference.md#查询大量快照)。

[返回快速入门](index.md)
