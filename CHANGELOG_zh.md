# 变更日志

[English](CHANGELOG.md)

本文件记录项目所有值得注意的变更。

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，项目遵循[语义化版本](https://semver.org/lang/zh-CN/spec/v2.0.0.html)。

## [2.0.1] - 2026-12-10

**状态：已发布（Released）**

本次仅更新下列组件。

### 组件版本

| 组件 | 版本 |
|------|------|
| cosh-ng | 0.31.0 |
| agent-sec-core | 1.4.1 |
| agentsight | 0.18.1 |
| tokenless | 0.9.9 |
| anolisa | 0.5.1 |
| agent-memory | 0.2.17 |
| skillfs | 0.6.1 |
| ws-ckpt | 0.7.6 |
| os-skills | 0.9.0 |
| aw | 0.2.4 |

### 重点特性

- **cosh-ng**：更新到 v0.31.0，脚本可通过 `cosh --headless` 运行一次 AI 任务，持续读取进度并设置超时，无需打开交互终端（#10664、#11329、#11725）。
- **agent-sec-core**：更新到 v1.4.1，运维人员可分别查看各后端的策略部署结果；某个后端部署失败不再阻塞其他后端（#11025）。
- **agentsight**：更新到 v0.18.1，用户可按活动时间查找会话，并在匹配的轮次间跳转，无需逐段翻查完整轨迹（#11125）。
- **tokenless**：更新到 v0.9.9，精简构建日志、更多 Git 差异格式和 Playwright 查找结果，同时保留编译错误和页面元素引用，降低上下文占用（#10710、#11422、#10553）。
- **anolisa**：更新到 v0.5.1，即使实际版本或架构与保存的记录不符，已安装 RPM 也不会从列表中消失；通过其他方式安装的 RPM 可被正确诊断，不再收到重复安装提示（#11952、#11923）。
- **agent-memory**：更新到 v0.2.17，OpenClaw 自动召回可匹配包含 `𠮷` 等较少见汉字的名称，搜索无匹配记忆时也会明确提示（#10515、#10464）。
- **skillfs**：更新到 v0.6.1，Linux 用户可检查运行中的托管只读多源挂载，确认选中了哪一份 Skill，以及它是否在默认视图中显示（#10659）。
- **ws-ckpt**：更新到 v0.7.6，回滚预览会列出通过写时复制覆盖的文件；若这类写入在预览后改变了差异，受保护回滚要求重新预览（#11838）。
- **os-skills**：更新到 v0.9.0，默认新增三项运维 Skill，可排查容器、MySQL 慢查询和 Redis 内存问题；先检查，再确认需要执行的变更（#7657、#7981、#7987）。
- **aw**：更新到 v0.2.4，受支持的 Agent 可先按原生方式启动，再在运行中接入 AW。运维人员可以仅对当次工具调用批准或拒绝，无需放宽常驻权限（#10728、#10729、#11158、#11184）。

### 组件更新

- **cosh-ng**：更新到 v0.31.0，非交互任务可返回文本或 JSON，也可通过 `--output jsonl` 持续输出进度。调用方可选用已安装的 Skill 和 MCP 服务，并限制运行时间和工具调用次数。符合条件的 ECS 实例可用实例身份接入模型，非 ECS 用户可选择通过浏览器登录阿里云账号。交互模式下，读取常见凭据文件或运行可能写文件的命令不再按只读操作自动放行（#11310、#11344、#11308、#10637、#4972、#6769）。
- **agent-sec-core**：更新到 v1.4.1，可按需启用任务偏离检查，在拟执行操作偏离已确认任务时给出提醒，但不替代 Cedar 授权。`scan-code` 支持用 `--code-file FILE` 或 `--stdin` 读取较大的输入。在受支持的 Linux 主机上，可通过 Landlock 预演哪些 Cedar 文件限制能生效（#11791、#11908、#11262、#11375、#11760）。
- **agentsight**：更新到 v0.18.1，子 Agent 按已知的父会话分组，找不到父会话的记录仍可查看。读取已保存的对话不再计入新推理请求。重启时保留能安全恢复的原进程身份和工作目录（#11601）。
- **tokenless**：更新到 v0.9.9，精简可识别的 CMake、Ninja 和 GNU Make 详细日志；在支持替换输出且提供退出码的宿主中，也可压缩符合条件的失败输出。受支持的宿主可压缩并恢复 Playwright `browser_find` 结果。独立压缩命令若无法保存原文供恢复，会保留完整输出；用户可用 `tokenless stats prune` 和 `tokenless stats compact` 执行保留规则并回收空间（#10710、#10711、#10775、#10553、#11317、#10780）。
- **anolisa**：更新到 v0.5.1，刷新内置组件目录，旧版安装记录仍可读取。`anolisa telemetry upload` 跳过并统计格式错误的日志记录，继续上传后续记录，并重试暂时未能读取的轮转日志（#11667、#10677、#10992）。
- **agent-memory**：更新到 v0.2.17，自动采集和整合的授权变更在下一次检查时生效。已有授权文件为空、不可读或内容无效时会停止自动写入；全量重建索引会保留暂时不可读文件的已有条目（#9557、#9409）。
- **skillfs**：更新到 v0.6.1，`skillfs explain --mountpoint MOUNT --skill NAME` 可显示所选来源和默认视图中的可见性。复用托管挂载前会核对归属和运行参数，解析失败的 Skill 会归入 `other` 并提示；重新加载期间的激活变更会在下次检查时生效（#10659、#11619）。
- **ws-ckpt**：更新到 v0.7.6，回滚预览收到异常回复时会报错，恢复中断后工作区链接仍可用于重试。复制稀疏快照存储时不再填充空白区域；存储调整大小失败时，守护进程拒绝启动。OpenClaw 切换工作区时会清除旧快照状态，新工作区未就绪时跳过自动快照；OpenClaw 和 Hermes 更新计划时保留用户自建任务（#10915、#10748、#11071、#10840、#11888、#11323）。
- **os-skills**：更新到 v0.9.0，默认新增用于单机 Docker 和 Podman 的 `docker-admin`、用于 MySQL 和 MariaDB 的 `mysql-admin`、用于 Redis 和 Valkey 的 `redis-admin`。`install-openclaw` 遇到无效的已有配置会拒绝继续，不覆盖原文件（#7657、#7981、#7987、#11622、#7774）。
- **aw**：更新到 v0.2.4，受支持的 DeepSeek Harness 和由应用管理的 Codex Gateway worker 可按 PID 接入，并在空闲时更新策略。Python 和 TypeScript MCP 客户端可改写工具输入、对文本结果脱敏，并避免与原生适配器重复检查。受支持的 SDK 工具可将并发操作归到对应会话（#10728、#10729、#11158、#10593、#10597、#11210、#11294）。

### 兼容性

- **cosh-ng**：非交互模式默认关闭文件工具。`--exec=host` 以调用方的操作系统权限执行命令，不受 Cosh 沙箱和工作区范围限制。非交互任务遇到人工审批会结束；需要人工审批时请使用交互模式（#10664）。
- **agent-sec-core**：
  - 先停止旧守护进程并备份 Policy 数据库。新版启动时会将已保存的 Cedar 策略及部署快照迁移到 `seccore.system` revision 3；显式引用旧 schema 的导出文件和脚本仍须手动调整后再导入。Scope 改为只读，请通过源 Policy 管理部署。降级时恢复升级前的数据库。参见[策略升级指南](docs/user-guide/zh/agent-sec-core/policy-cli.md)（#10814、#11295）。
  - 内置选择器现在匹配 RPM 的交互入口 `cosh`。如果 Linux raw 交互会话或 headless 任务依赖自动策略下发，请在升级守护进程前，将 `/etc/agent-sec/agent-types.json` 中 `cosh` 条目的 `processName` 按实际入口设为 `cosh-shell` 或 `cosh-core`。重启后，用 `binding list` 和 `binding get` 核对预期根 PID 和 `READY` 状态。参见 [Cosh-NG 升级说明](https://github.com/agentic-os-org/ANOLISA/blob/sec-core/v1.4.1/docs/user-guide/zh/agent-sec-core/policy-cli.md#L595-L610)（#11040）。
  - 升级守护进程时，请同步升级使用旧版 `BindingView` 严格解码的客户端。这类客户端无法解码包含部署明细的 `binding get` 响应；`binding list` 的一页中只要有一条记录包含部署明细，整页就会解码失败（#11025）。
- **agentsight**：无法核实 Agent 的原用户身份时会拒绝重启，不再退回到服务的 root 身份。配置格式不变（#11601）。
- **tokenless**：本地统计默认保留 30 天，压缩前后正文默认保留 7 天。如需无限期保留两者，请在升级前将 `stats_retention_days` 和 `stats_text_retention_days` 均设为 `0`。从源码安装完整独立适配器时，应只选择 Tokenless，不同时选择 AW（#10780、#9736）。
- **anolisa**：更新调用 `anolisa osbase` 或 `anolisa system` 的脚本。曾运行 `anolisa system setup` 的 Linux 主机升级后仍会保留旧辅助服务，请按[辅助服务清理指南](docs/user-guide/zh/getting-started/installation.md#清理旧版-anolisa-system-helper)处理（#10677）。
- **skillfs**：替换 0.5.9 前，先用旧版 `skillfs stop MOUNT` 逐个停止托管挂载。使用文件激活时，`.skill-meta` 须为真实目录，`activation.json` 须为普通文件，两者不能是符号链接。
- **ws-ckpt**：安装插件需 OpenClaw 2026.4.24 或以上。恢复时工作区的父路径不能含符号链接。旧定时任务的工作区路径如果含未转义的 `%`，请手动清理。查不到受保护回滚的回执不能证明回滚未执行：已被取代的成功回执可能被清理（#11982、#11599、#11837、#11839）。

## [2.0] - 2026-11-30

### 组件版本

| 组件 | 版本 |
|------|------|
| cosh-ng | 0.30.4 |
| agent-sec-core | 1.3.1 |
| agentsight | 0.17.1 |
| tokenless | 0.9.7 |
| anolisa | 0.4.3 |
| agent-memory | 0.2.16 |
| skillfs | 0.5.9 |
| ws-ckpt | 0.7.4 |
| os-skills | 0.8.1 |
| aw | 0.2.2 |

### 重点特性

- **aw**：更新到 v0.2.2，可用一套配置为受支持的 Agent 接入 sec-core 安全检查和 Tokenless 输出压缩。运维人员可以先在选定的 Agent 上观察规则的判定结果，再启用实际执行（#9736、#10520）。
- **cosh-ng**：更新到 v0.30.4，在符合条件的 ECS 实例上，用户完成操作系统控制台授权后可继续原来的提问，无需重新输入。审批卡可展示完整命令，并提示输出可能暴露哪些敏感信息（#10532、#10718）。
- **agent-sec-core**：更新到 v1.3.1，Cedar 目录树禁读规则可覆盖生效后新增的文件；沙箱内的命令可以写入工作区，同时指定的子目录仍保持只读（#10523、#10306）。
- **agentsight**：更新到 v0.17.1，运维人员可排查提示词缓存命中率偏低的原因，从 Agent 运行轨迹对比工作区快照，并查询已导入的 AW 执行记录（#10197、#9795、#10402）。
- **tokenless**：更新到 v0.9.7，精简构建和测试日志，同时保留失败原因。Playwright 快照压缩后仍保留元素引用，Agent 可继续操作页面（#10342、#10383、#10439）。
- **anolisa**：更新到 v0.4.3，状态命令提示在哪里查看 AW Provider 的状态和最近执行记录；内置 RPM 仓库改用 HTTPS（#10377、#10312）。
- **skillfs**：更新到 v0.5.9，用户可在挂载前确认同名 Skill 中哪个副本会显示；后台挂载失败时也能及时看到错误（#10100、#9913）。
- **ws-ckpt**：更新到 v0.7.4，脚本无需解析终端文本，即可对比文件变化、预览受保护回滚、确认执行并查询结果（#9368、#10233）。
- **os-skills**：更新到 v0.8.1，源码安装和软件包交付同一组已发布的 Skill；MCP 设置工具遇到无法安全合并的配置时会保留原文件（#10023、#9769、#10668）。

### 组件更新

- **aw**：更新到 v0.2.2，应用可通过 Python 或 TypeScript SDK 接入，Codex 和 DeepSeek Harness 新增原生接入方式。受支持的接入方式可以替换已检查的工具输入或文本结果，sec-core Provider 可只遮盖敏感片段。审计记录标明实例退出和观测缺口；若 Codex Shell 结果缺少退出状态，不会将其记为成功（#10211、#10533、#10402、#10610）。
- **cosh-ng**：更新到 v0.30.4，从 `cosh guide` 的设置页返回时会回到原位置，放弃未保存的 AI 设置前会请求确认。审批时按 `d` 可翻页查看完整命令；终端实时输出不会脱敏。健康报告会标明未完成的检查，内存紧张时执行普通命令的额外开销也有所降低（#10719、#10718、#10518、#9998、#10786）。
- **agent-sec-core**：更新到 v1.3.1，启动时按当前 Cedar 策略授权，策略无法读取或编译时拒绝放行。沙箱可选用 Landlock 限制写入，或使用 Docker 后端；Docker 后端遇到无法落实的权限要求时会拒绝执行。单独安装评估运行环境后，可用 Skill Score 为指定 Skill 生成评估计划并评分（#9902、#10391、#9906、#9430）。
- **agentsight**：更新到 v0.17.1，`agentsight cache` 和 Dashboard 可对比缓存命中率与基线，并显示有多少次调用报告了缓存用量。从轨迹步骤可查看关联快照的文件差异。在 Linux 上，AW 状态目录的所有者可配置审计导入，再用 `agentsight aw-audit` 查询记录（#10197、#9795、#10402）。
- **tokenless**：更新到 v0.9.7，精简可识别的 Maven、Gradle、CTest、Ninja 和 CMake 日志，同时保留构建错误与测试结果。宿主支持替换和恢复时，`tokenless retrieve <hash>` 可取回完整的 Playwright 快照原文。按需启用内嵌 JSON、CSV 和 TSV 压缩时，周围文本保持不变（#9975、#10249、#10342、#10383、#10439、#9370）。
- **anolisa**：更新到 v0.4.3，sec-core 或 Tokenless 通过 AW 运行时，`anolisa adapter status` 会提示使用 `aw inspect` 查看 Provider 状态和最近执行记录。仓库地址未通过校验时会说明原因，但不会回显凭据；Linux x86_64 用户可单独安装 `sec-core-skill-score`（#10377、#10587、#9430）。
- **skillfs**：更新到 v0.5.9，`skillfs explain --config PATH` 显示所选 Skill 来源及其是否出现在默认视图中；脚本可用 `--format json` 读取结果。同名 Skill 不再重复占用名额，后台挂载也只在 FUSE 就绪后报告成功（#10100、#10560、#9913）。
- **ws-ckpt**：更新到 v0.7.4，`ws-ckpt diff --format json` 列出文件变化，`ws-ckpt rollback --guarded --json` 给出身份校验被拒绝的原因。若无法保存迁移后的快照索引，守护进程会停止启动并保留旧索引（#9368、#10563、#10643）。
- **os-skills**：更新到 v0.8.1，源码安装、软件包和 Cosh 展示的 Skill 均由同一份发布清单决定。`setup-mcp` 遇到无法按 UTF-8 读取的文件或根节点不是对象的有效 JSON 时保留原文件；对可解码但语法错误的 JSON 仍沿用原有备份流程（#10023、#9769、#10668）。

### 兼容性

- **aw**：AW、Provider 和 SDK 须配套升级；启用 AW 前先移除重复的原生 Hook。建立连接时，将 `aw agent connect` 改为 `aw connect`。若脚本原先使用 `--pid PID --remove` 解除 Hook 绑定，请改用 `aw disconnect --config FILE --agent TARGET --pid PID`，不再传入 `--remove`。将 `aw instance update` 改为 `aw update`，`aw status` 改为 `aw service status`。校验配置后重启受影响的实例（#10279、#9736）。
- **cosh-ng**：移除脚本中的 `cosh-switch` 调用。在支持的系统上，使用 `cosh login status`、`cosh login set` 或 `cosh login restore` 管理登录 Shell。每位用户须对已有的每个 stdio MCP 服务执行一次 `/mcp trust <server>`，才能恢复自动启动（#9968、#10359）。
- **agent-sec-core**：
  - 重启前，从启动命令和 systemd drop-in 配置中移除 `--authorization-config` 及其文件路径。即使未启用网关，保留该参数也会导致守护进程启动失败。旧文件不会自动转换：请将仍需保留的环境约束迁移为 PAP 管理的 Cedar 策略，并同步升级授权客户端和守护进程（#10053）。
  - 策略文件默认按 Cedar 读取，传入 JSON 策略时须加 `--language json`。凭据网关默认不启动。如需使用网关，请将其与守护进程同步升级，更新凭据策略，重新登记凭据，并在守护进程启动时加 `--enable-gateway`（#9858、#9836、#10258、#10220）。
  - 通过 RPM 安装且使用 Cosh Hook 沙箱的部署，须将 `AGENT_SEC_COSH_SANDBOX_PERMISSIONS` 指定的权限迁移至 `/etc/agent-sec/sandbox/permissions.json.template`（#9954）。
- **agentsight**：客户端与 enforcer 须同步升级，即使两者分开打包。0.17.0 变更了激活记录的布局和配置标记，需允许重新安装不兼容的已固定引擎。升级或回滚时请一并保留 `.secret_salt` 和加密配置。访问快照需通过 Dashboard 认证，且本机须有兼容的 ws-ckpt CLI 和守护进程。恢复默认关闭，显式启用后仍需确认（#9795）。
- **tokenless**：Playwright 快照压缩默认开启。严格校验响应的客户端须同步升级 Core 和 Python SDK；暂不能同步升级时，可设置 `TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` 关闭该功能（#10439）。
- **anolisa**：若升级后 `/etc/anolisa/repo.toml` 仍指向旧 HTTP RPM 仓库，请手动改为 `mirrors-ssl.aliyuncs.com` 上的 HTTPS 仓库（#10312）。
- **os-skills**：从源码安装 Skill 现需 Python 3.6 或以上版本。若 `setup-mcp` 因文件编码或 JSON 根节点类型而拒绝合并，请修复原配置后再试（#10023、#9769、#10668）。

## [1.7] - 2026-11-16

### 组件版本

| 组件 | 版本 |
|------|------|
| cosh-ng | 0.29.1 |
| agent-sec-core | 1.2.1 |
| agentsight | 0.16.2 |
| tokenless | 0.9.5 |
| anolisa | 0.4.1 |
| agent-memory | 0.2.16 |
| skillfs | 0.5.7 |
| ws-ckpt | 0.7.2 |
| os-skills | 0.7.0 |
| aw | 0.1.1 |


### 重点特性

- **cosh-ng**：更新到 v0.29.1，为符合条件的 ECS 实例自动接入 OS Console 模型并改善 Skill 发现，用户无需先手动认证即可开始使用，同时保留已有服务商选择（#9449、#9460、#9885）
- **agent-sec-core**：更新到 v1.2.1，新增 Cedar 文件访问规则、独立 Sandbox 执行和可选凭据保护，用户可限制 Agent 文件操作并减少真实凭据直接暴露（#9794、#9895、#9793、#9896）
- **agentsight**：更新到 v0.16.2，恢复新版 Claude Code 观测、加强 Dashboard 认证并扩展 Agent 支持，运维人员可查看更完整的调用和 Token 记录，同时避免无关网页读取本机数据
- **tokenless**：更新到 v0.9.5，内嵌 RTK、默认启用可恢复 Git diff 压缩并扩展 HTML 与 pnpm 输出处理，Agent 可减少上下文占用，同时保留搜索命中、数据类型和压缩原文恢复能力（#9324、#9633、#9757、#9791）
- **anolisa**：更新到 v0.4.1，改善组件与扩展生命周期管理和遥测服务配置，管理员可在保留发现信息和用户修改文件的前提下管理集成（#9661、#9951、#9952）
- **agent-memory**：更新到 v0.2.16，独立保留恢复前数据、为覆盖导入创建备份并重试索引写入，用户可更安全地恢复数据，并在搜索索引不完整时获得明确提示（#10007、#9929、#9928）
- **skillfs**：更新到 v0.5.7，让提升后的 Skill 立即可见并保护托管进程清理边界，Agent 可获得一致的发现结果，清理时不再误终止无关进程（#9820、#9825）
- **ws-ckpt**：更新到 v0.7.2，回滚前释放旧目录监听并改善并发写入检测和快照管理，用户可反复恢复工作区而不累积监听资源，也不会把仍在写入的工作区误判为空闲（#9988、#9986、#9756、#9465）
- **os-skills**：更新到 v0.7.0，移出 8 个通用内置 Skill 并在源码安装时保护未登记目录，用户可使用更聚焦系统运维的技能包，已有本地 Skill 不会被静默覆盖
- **aw**：以 v0.1.1 首次纳入 Agentic OS，为受支持的 Agent 统一组合安全检查、输出处理和自定义规则，用户可管理原生运行实例并在支持的空闲边界更新规则，而不替换 Agent 原有的模型、界面或权限机制（#9881、#9959、#9837）

### 新增组件

- **aw**：以 v0.1.1 首次纳入 Agentic OS，通过一份配置支持 AgentScope、Claude SDK、Hermes、OpenClaw、Pi、Qoder CLI、Qoder SDK 和 QwenPaw，组合 sec-core 检查、Tokenless 输出处理和自定义规则，提供实例状态、审计与已完成任务记录，并改善共享服务响应、QwenPaw 启动、后端就绪等待以及原生拒绝与超时处理，用户可查看和管理多个 Agent，同时保留原生授权机制及各集成支持的规则更新边界（#9881、#9959、#9837）

### 组件更新

- **cosh-ng**：更新到 v0.29.1，允许切换身份、关闭 ECS 自动接入或取消等待而不覆盖已有服务商配置，支持额外技能目录和自定义安装位置且不再把参考文档误识别为独立 Skill，明确报告工作区监听停止或事件丢失，没有文字回答时仅显示完成状态，并避免自动模型设置串用或离开项目后把项目模型选择保留到用户配置，用户可获得更可预测的启动、发现和运行提示（#9449、#9460、#7592、#9118、#9885、#9871）
- **agent-sec-core**：更新到 v1.2.1，接受受支持的 Cedar 文件读取、写入和删除规则以及可审阅的策略建议，明确拒绝不支持的规则或执行环境，新增按明确系统权限运行的独立 Sandbox 和 Cosh 资源级确认，通过网关为授权的 GitHub 请求替换凭据，拒绝已停用凭据并隔离连接异常，改善中日韩文本附近的敏感信息与脚本扫描且拒绝空白提示词输入，管理员可获得真实执行的限制和可处理的失败，而不是被静默忽略的规则（#9794、#9895、#9868、#9793、#9894、#9896、#9867、#9786）
- **agentsight**：更新到 v0.16.2，新增 Qoder CLI 模型调用观测和 Cline 会话解析，处理 Node/V8 参数启动与延迟补写的用量，恢复新版 Claude Code TLS 采集并纳入新进程和延迟加载的库，在阻断模式下保护明确配置的密钥文件免于被选定 Agent 进程树读取，将本机 Dashboard 免认证限制在同源页面和本机命令行工具，保留 Codex、Gemini 及响应内工具结果的归属、完成时间和 Token 用量，并改善节省列表排序、导出、并发写入、超时和资源分析，运维人员可查看更完整的记录，同时要求跨站调用方完成认证
- **tokenless**：更新到 v0.9.5，通过 `tokenless rtk` 使用内嵌 RTK 并修复前置 `--` 分隔处理，保留 Git diff 全部增删行且支持原文恢复，将 JSON 内受支持的 HTML 转成可恢复的 Markdown 而不改变周围数据，精简可识别的 pnpm 安装日志，保留搜索命中、指定行窗口、JSON 类型和异常 Qoder 结果结构，在 OpenClaw 会话整理后撤销旧恢复授权，并重试并发 Stash 初始化和减少 Linux Hook 进程开销，Agent 可获得更精简的受支持输出，无法保留必要信息时安全使用原始结果（#9324、#9866、#9633、#9757、#9791、#9615、#9226、#9893、#9789）
- **anolisa**：更新到 v0.4.1，在升级、修复和卸载时保留组件发现与集成记录，通过 Cosh 扩展管理机制保留系统扩展和用户修改，按安装布局配置 Agent Memory 适配器，刷新内置组件目录和命令帮助，正确转义遥测服务中的程序路径并在结构化 JSON 中提供操作警告，管理员可诊断生命周期与服务问题，不再依赖过期路径或标准错误解析（#9661、#9951、#9952）
- **agent-memory**：更新到 v0.2.16，每次成功恢复都独立保留恢复前目录树，无法预留暂存目录时在移动现有文件前停止，校验归档并清理未完成或长期遗留快照，协调并发索引升级并重试启动和增量写入失败，索引不完整时明确报错而不返回看似成功的空结果或部分结果，覆盖导入在清除已有 Markdown 前校验路径并生成私有备份，拒绝不明确的修改范围和不完整导出，并修复超长中文行、路径日期词及 OpenClaw 清理问题，用户可恢复旧数据、识别部分导入或索引不可用，并继续使用文件搜索工具（#10007、#9898、#9911、#9928、#9929、#9904）
- **skillfs**：更新到 v0.5.7，让提升后的 Skill 目录立即可读和可发现，清理时区分自身任务与同名或被复用的进程，接受带有效结尾井号的契约章节，保留 pip 安装、包装命令和多行 Shell 内容，并改善特殊文本、重复名称或工作区缺失时的使用计数，Agent 和运维人员可获得一致的 Skill 内容、更安全的清理和更准确的统计（#9820、#9825、#9826、#9821、#9824、#9823、#9822、#9530）
- **ws-ckpt**：更新到 v0.7.2，并发写入后等待新的静默窗口，回滚前解绑旧目录树监听、结束后尝试恢复监听并明确报告异常，改善快照列表分页和由 Skill 编排的逐轮或定时快照与保留流程，拒绝异常预览和回滚深度参数，将回滚后的自动快照抑制限定到原工作区和会话，按安装路径查找 OpenClaw Cron 程序并容忍异常 Hermes 配置，用户可获得有界的回滚失败以及更可靠的快照调度和工作区活动检测（#9756、#8494、#9988、#9986、#8881、#9465、#9796、#9792、#9860、#9892、#9770）
- **os-skills**：更新到 v0.7.0，从默认技能包和 OpenClaw/Hermes 清单移出 `github`、`humanizer`、`image-gen`、`pdf-reader`、`xlsx`、`regex-mastery`、`shell-scripting`、`upgrade-alinux-kernel`，记录源码安装的 Skill 归属以拒绝覆盖未登记的同名目录，卸载仅删除清单记录的目录，重复安装继续保持 OpenClaw 配置、备份和设备认证文件私有，并修正 MCP 校验及 ECS、内核开发和工作区快照指引，用户可使用持续维护的系统运维技能包，并获得更安全的安装和凭据处理

### 兼容性

- 主程序、集成插件和技能包须同步升级，相关 RPM 版本须匹配；升级前请备份配置与重要数据。
- **agent-sec-core**：旧版源码安装的 `/etc/systemd/system/agent-sec-core.service` 优先于新布局中 `PREFIX/lib/systemd/system` 下的 unit；仅重新加载并重启不会切换到新的可执行文件或配置。先检查并备份当前加载的 unit、配置和管理员 drop-in，再仅移走已确认过时的覆盖项。请遵循[旧服务迁移指南](docs/user-guide/zh/agent-sec-core/index.md#迁移旧源码安装的服务)，重启后验证实际加载的 unit 和执行路径。
- **tokenless**：直接调用 `rtk` 的脚本须改为 `tokenless rtk`；Git diff 默认启用可恢复压缩，设置 `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` 可关闭（#9324、#9633）。自 v0.9.4 起，源码安装、框架注册和卸载默认使用 `AWPRJ=anolisa`，不会自动迁移已有独立布局。要保留或卸载已有独立安装，请显式传入 `AWPRJ=`，并沿用原安装的 `INSTALL_PROFILE` 和路径覆盖参数，参见[源码安装迁移说明](src/tokenless/CHANGELOG_zh.md#094---2026-11-06)。RPM/raw 布局和运行时配置路径保持不变（#9462）。
- **cosh-ng**：从 `cosh-cli checkpoint create` 调用中移除 `--pin`；新建快照不再固定，可能被数量或时间保留规则自动清理（#9897）。
- **ws-ckpt**：btrfs-loop 镜像至少 5 GiB；变更存储位置不迁移旧快照。工作区内目录软链接不再递归监听，目标目录须单独注册。技能快照由模型编排，不保证每轮触发（#9400、#8943、#9988、#9465）。
- **agentsight**：升级保留原配置，启用 Qoder CLI 观测需补充相应进程和网络规则；跨站调用 Dashboard API 需有效令牌。`dnf` 默认安装的集成插件要求 Node.js 22 或以上，可通过 `--setopt=install_weak_deps=False` 跳过。
- **os-skills**：依赖 8 个已移除默认 Skill 的工作流需调整。无安装清单的旧版源码安装须先备份已有 Skill，再执行 `REPLACE_UNOWNED=1 make install`；RPM 升级无需此操作。
- **anolisa**：遥测命令的 `--json` 输出将警告放入 `warnings` 数组，相关脚本须调整，不再从标准错误读取。已有遥测服务配置不会自动重写，须在镜像准备阶段或明确启用采集时重新生成（#9951、#9952）。
- **aw**：须安装并启用对应 Provider、后端和规则。OpenClaw 不支持执行前替换已检查的工具输入；执行后输出处理不能撤销工具副作用。原生权限拒绝优先，规则更新支持范围取决于 Agent 和启动模式。
- **agent-memory**：升级后须重启共享同一记忆目录的所有服务，运行期间不得删除恢复锁文件。覆盖导入期间暂停其他写入并保留备份，后续失败仍可能造成部分导入。恢复保留的旧数据须手动清理，降级时应保留（#9898、#9929、#10007）。

## [1.6.1] - 2026-11-04

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 1.1.1 |
| agentsight | 0.15.3 |
| tokenless | 0.9.0 |
| agent-memory | 0.2.12 |
| os-skills | 0.6.3 |
| anolisa | 0.3.20 |
| skillfs | 0.5.4 |
| ws-ckpt | 0.6.0 |
| cosh-ng | 0.28.0 |

> **发布组合：** 以上版本固定用于 Agentic OS 1.6.1 组件发布，可能与 `main` 上的滚动或 Nightly 组件清单不同。

> **说明：** copilot-shell 和 os-skills 自 v1.6 起未更新；版本表保留它们以展示完整组件组合。
> 本次仅更新组件 RPM，不发布新的 Agentic OS 系统镜像。

### 重点特性

- **cosh-ng**：更新到 v0.28.0，阻止项目配置以及变化后的命令或 Hook 降低审批边界，并限制会话与诊断数据占用，用户可获得磁盘使用可预期的长期安全 Shell 会话（#7244、#6787、#6788、#7157、#7158、#7159）
- **agent-sec-core**：更新到 v1.1.1，提高策略收敛和策略存储的恢复能力，将 Python 进程 API 接收的命令字符串纳入扫描，并统一 SkillSec CLI，管理员可获得更一致的安全执行结果和可操作的恢复路径（#6944、#8782、#9128、#8907）
- **agentsight**：更新到 v0.15.3，使结构化文件保护正式生效，并扩展本地轨迹、Token、费用、导出、HTTP 与资源分析，运维人员可在支持的运行时中获得更完整、准确的 Agent 可观测数据
- **tokenless**：更新到 v0.9.0，完整保留 JSON 结构和数字原文，并在继续压缩前验证 RTK 输出，Agent 可避免工具结果被静默改变，并在兼容时使用 TOON spec v4.4（#8814、#7784、#7752、#8901）
- **anolisa**：更新到 v0.3.20，识别容器部署，在禁用具有 Skill 逐文件归属记录的 OpenClaw 和 Hermes 安装时保留用户新增或修改的 Skill 文件，并提供可操作的 Adapter 路径恢复指引，管理员可识别容器部署并按指引恢复失败的 Adapter 生命周期操作（#8206、#6221、#9220）
- **agent-memory**：更新到 v0.2.12，重新检查采集授权，按 Agent 隔离新观察记录，原子发布覆盖写入，并在恢复前校验快照，用户可获得更可靠的记忆写入、恢复和检索结果（#8865、#7776、#8982、#7631）
- **skillfs**：更新到 v0.5.4，支持托管挂载恢复，隐藏安装暂存状态，并在 Skill 移动后立即刷新发现结果，Agent 在安装和运行期变更中都能看到一致的 Skill 视图（#8883、#7767、#9124）
- **ws-ckpt**：更新到 v0.6.0，恢复被中断的回滚，在 btrfs 压力不安全时拒绝新建快照，并为大量快照提供分页，用户可恢复工作区而不进一步扩大存储或索引损坏（#8570、#7888、#3451）

### 组件更新

- **cosh-ng**：更新到 v0.28.0，忽略会降低系统或用户安全性的项目级 `approval_mode`、`allowed_tools` 和配置 Hook；将命令审批和项目 Hook 授权绑定到实际内容；为会话设置 100 MiB/7 天预算，为诊断日志设置 20 MiB/3 天预算；对 Access Key 和 PEM 内容脱敏；并修复路由恢复、超时提示、审批卡片、特殊文件名 Diff 及低空间 Checkpoint 处理，用户可在不产生无界本地状态的情况下保持安全、稳定的会话（#7244、#6787、#6788、#7158、#7157、#7159、#7396、#7350、#7489、#7333、#8042）
- **agent-sec-core**：更新到 v1.1.1，拒绝过期策略结果，允许较新的 Delete 意图终止已经耗尽的 Apply 重试，确定性恢复 SQLite 状态，并在默认位置不安全时回退到 `/var/lib/agent-sec/policy/policy-state.db`；Python `os.system`、`os.popen` 和 `subprocess` 的命令字符串复用现有 Shell 规则；`skillsec` 成为主要命令组且 `skill-ledger` 保留为别名；包含 YAML 敏感字符的 Skill 名称可保持有效；移除不受支持的 `scope create --cgroup-id`，管理员可获得行为更可预期的系统安全服务和更明确的迁移方式（#6944、#8782、#9128、#8907、#8948、#9134）
- **agentsight**：更新到 v0.15.3，将结构化文件策略转换为可执行的内核规则，覆盖删除、重命名或交换、截断和普通写入；发现 Gemini CLI、Hermes 与 Claude SDK 会话；源会话清空后同步移除已采集轨迹；保留部分批量用量、仅含用量的记录和裸 JSON SSE 用量；只使用最新已回答请求进行准确率分析；在 ATIF 中保留 Developer 指令、工具完成时间和本地会话标识；解码叠加的 HTTP Content-Encoding；报告阈值前校验资源证据；并减少首个 TLS 请求漏采和采集查询内存，运维人员获得与真实采集证据一致的文件保护状态和分析结果
- **tokenless**：更新到 v0.9.0，在完整 JSON 候选中保留空字段、`null` 和数组空位；TOON 无法保持数字值或类型时回退到精确 JSON；将 TOON 编码升级到 spec v4.4；仅在 RTK 实际命令和字节一致性证据匹配时恢复 Tool 后压缩；`compress-response` 与 `compress-schema` 不再额外添加换行，Agent 可在不改变结构、数字语义或输出字节的情况下压缩受支持的响应（#8814、#7784、#7752、#8901、#7789、#7796）
- **anolisa**：更新到 v0.3.20，将容器部署报告为 `container`，不再继承宿主机云产品类型；在安装记录包含 Skill 逐文件归属信息时，禁用 OpenClaw 和 Hermes Skill 会保留用户新增或修改的文件；祖先目录被重定向或成为悬空链接时拒绝清理并保留安装记录；Adapter 操作因路径边界被拒绝时说明恢复方法；遥测生命周期命令返回标准 JSON 信封，管理员可识别容器安装并按指引恢复失败的生命周期操作（#8206、#6221、#9220、#8706）
- **agent-memory**：更新到 v0.2.12，每次 OpenClaw 自动观察都会重新检查持久化采集授权，将新观察记录立即归属到 `MCP_CLIENT_NAME`，在发布 `mem_edit` 或 `mem_write` 前准备完整替换文件，将 `mem_revert` 限制为指定文件，在恢复前校验 gzip 快照，启动索引前先监听变化，将带点文件名及类似布尔运算符的词按普通文本搜索，明确报告损坏的索引行，并在随包目录中发布全部 38 个运行时工具，Agent 可在写入、回滚、启动和检索链路中获得最新、隔离且可恢复的记忆结果（#8865、#7776、#8982、#9082、#7631、#8880、#9127、#9089、#8012、#8854、#9148）
- **skillfs**：更新到 v0.5.4，允许 `skillfs mount --config mount.toml --managed` 使用启动配置恢复异常 Worker 并读取当前来源内容，在点号开头的挂载点和慢主机上稳定启动，隐藏 Flat 与 Hermes 暂存目录，Skill 移动后清除旧发现条目，选择 Yarn 时对含义不明确的 npm 命令保持原样，并按字面值处理 `--logs-dir`，Agent 和运维人员可获得一致的挂载、安装状态、发现结果和统计数据（#8883、#8080、#7767、#7742、#9124、#9003、#9180）
- **ws-ckpt**：更新到 v0.6.0，在 Daemon 重启后完成被中断的回滚并恢复正确的回滚头，在 btrfs 数据或元数据达到安全阈值时拒绝新建 Checkpoint，为快照列表提供分页，校验 Cron 锁所有者并拒绝调度值中的换行符，隔离临时 Diff 快照并拒绝异常列表，在创建快照前验证元数据和父链，拒绝从工作区内部更新插件，明确报告初始化失败，并在回滚后重新挂载文件监听，用户可在大型或高压力工作区中获得有界的失败和恢复行为（#8570、#7888、#3451、#8273、#3755、#6774、#6198、#3558、#5695、#6956、#8467、#6216、#6217、#5054）

### 兼容性

- **agent-sec-core**：`scope create --cgroup-id` 已移除，请改用 `--pid`、`--process-name` 或 `--executable`；升级后请确认系统级 Daemon 正常运行（#9134）。
- **agentsight**：Enforcer 协议从 v4 升级到 v5，且不向后兼容；AgentSight 与 Enforcer 必须同步升级。默认 CPU 节流目标为单个逻辑 CPU 的 25%，默认连接容量为 128。
- **tokenless**：完整 JSON 压缩不再删除空字段或空值；外部 TOON 消费端必须支持 spec v4.4（#8814、#7752）。
- **anolisa**：读取 `product_type` 的程序需要接受新增的 `container` 值；容器镜像中的过期 `PRODUCT_TYPE` 声明应更新或移除。Skill 文件保留机制要求安装记录包含 Skill 逐文件归属信息；缺少此类信息的旧版 OpenClaw 和 Hermes 安装在通过路径校验后仍会清理整个 Skill 目录，禁用前请备份用户新增或修改的 Skill 文件（#8206、#6221）。
- **agent-memory**：服务端与 Adapter 需要同步升级到 v0.2.12，旧服务端会拒绝新的 `memory_capture` Hook；升级前请校验时间衰减参数（#8865、#8701、#8699）。
- **ws-ckpt**：存储压力下拒绝创建 Checkpoint 属于预期保护行为；插件更新不能在工作区目录内部执行，并且更新后的协议要求 cosh-ng v0.28.0 或更高版本。

## [1.6] - 2026-10-16

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 1.0.1 |
| agentsight | 0.14.2 |
| tokenless | 0.8.7 |
| agent-memory | 0.2.10 |
| os-skills | 0.6.3 |
| anolisa | 0.3.18 |
| skillfs | 0.5.2 |
| ws-ckpt | 0.5.0 |
| cosh-ng | 0.27.0 |

> **发布组成：** 上表版本以 Agentic OS 1.6 稳定正式版实际交付为准，
> 可能与 `main` 上滚动更新或 Nightly 的组件 manifest 不同。

> **说明：** copilot-shell、os-skills 和 ws-ckpt 自 v1.5 起未发生版本变化；
> 此处列出它们以展示完整技术栈组成。

### 重点特性

- **cosh-ng**：更新到 v0.27.0，新增受管理安装的升级提示与适配 IMDSv2 的地域 Telemetry，并提供安全的登录回退，用户可在空闲提示符发现新版本，且 Enhanced 启动失败时仍能进入 Shell（#3465、#3406、#3395）
- **agent-sec-core**：更新到 v1.0.1，在 Agentic OS 1.6 的 RPM 和 Raw 正式包中，将 root 管理的 V2 daemon 设为 Policy、扫描、Observability 和 Skill Ledger 的默认 Runtime，并强化 daemon、Storage 与 SkillFS 集成，管理员可通过统一的系统级安全控制面执行策略，同时获得明确的迁移边界（#3257、#6551、#7563、#3295、#6826、#6931、#7122、#7629）
- **agentsight**：更新到 v0.14.2，以可热加载的总容量预算统一管理 SQLite Storage，并改进 Provider 解析、Token 统计、Trajectory 分析、Dashboard 与 Enforcement 可靠性，运维人员可在支持的 Runtime 中获得更完整、准确的 Agent 可观测数据（#7478、#7329、#7193、#7398、#6562）
- **tokenless**：更新到 v0.8.7，新增 QwenWorkCN 本地模式集成与 OpenClaw 同轮压缩，默认启用完整 HTML 渲染，并确保数值、Schema 与归档对话语义不失真，Agent 可压缩更多实时上下文而不静默改变 Tool Result（#7257、#7124、#3473、#7069、#7048、#7042）
- **anolisa**：更新到 v0.3.18，新增 Intel Mac 交付、sec-core Raw Backend 与 QwenWorkCN Tokenless 管理，并强化安装、更新、日志、Telemetry 与回滚记录，管理员可在更多平台上更安全地部署 1.6 技术栈（#3448、#6551、#7368、#7635、#6450、#7197）
- **agent-memory**：更新到 v0.2.10，新增经过校验的 Linux x86_64/ARM64 Raw 包、可发现的延迟 Tool 与完整 MCP 子进程清理，用户无需源码构建即可安装，并可在重载 OpenClaw Plugin 时避免残留 Memory 进程（#7648、#7649、#7645、#7482、#7661）
- **skillfs**：更新到 v0.5.2，将认证通知与 Live Source 解析接入 Rust sec-core daemon，并强化隐藏 Skill 写入边界、Watcher、Mount 恢复、解析及大通知处理，运维人员在变更和关闭流程中可获得更安全、一致的 Skill View（#3295、#5382、#4530、#6202、#7297、#7189）

### 组件更新

- **cosh-ng**：更新到 v0.27.0，仅对受管理安装在安全的空闲提示符显示可用升级命令，在仅支持 IMDSv2 的实例上发现地域 SLS Endpoint 并兼容旧 Metadata Service，同时仅在 Enhanced 尚未产生副作用就启动失败时回退原生 Login Shell，用户可获得可执行的升级指引，且不会出现重复登录 Session 或干扰未受管理安装（#3465、#3406、#3395）
- **agent-sec-core**：更新到 v1.0.1，在 Agentic OS 1.6 的 RPM 和 Raw 正式包中，将 PII、Prompt 与 Code 扫描、Security Events、Observability 查询、Policy/Scope/Binding Reconciliation 和 Skill Ledger Trust 迁移至 root 管理的 V2 daemon；新增按 Owner 隔离的查询、本地模型扫描、系统级签名与默认 Skill 目录、可复现 V2 RPM 构建与 V2 Raw 包、root daemon 校验、连接限额、Retention、SQLite 路径检查和受限 SkillFS 通知响应；从 V2 CLI 中移除旧版本地执行、部分 V1 命令及 SkillSec 密钥轮换，管理员可运行加固后的共享安全服务，并遵循清晰的所有权与吊销规则（#3257、#6551、#7563、#3286、#3384、#6596、#6679、#6745、#6826、#3295、#6931、#7099、#7419、#7188、#7122、#7103、#7295、#7296、#7629）
- **agentsight**：更新到 v0.14.2，为全部 SQLite Store 应用默认 2200 MB 的可配置总预算，并优先清理占用最大的 Store；在 Agent 退出时仍记录没有响应体的调用；强化 Anthropic、Gemini、Codex、Responses、Legacy Completion、HTTP/2、SSE、Tool Call、Finish Reason、Tokenizer 与 Token Usage 处理；查询命令支持 `--db`，并改进 Agent Discovery、Trajectory Filter、Batch Analysis、Reuse Label、Semantic Search、Dashboard 分页与指标、Interruption 聚合、Storage Maintenance、Audit Validation、Enforcement、OOM 检测和旧 Kernel 兼容，用户可查询和分析更长期的 Agent Workload，并减少事件缺失或错误归因（#7478、#7329、#7193、#7398、#6562、#7385、#7451、#7032、#7403、#7413、#6781、#7326、#7467）
- **tokenless**：更新到 v0.8.7，在写入时回收过期 Stash 记录，默认启用完整页面 HTML 提取，新增随包交付的 QwenWorkCN 本地模式 Adapter，并在同轮 Model Request 前压缩受支持的 OpenClaw Tool Result；正确保留只读 `sed` 与 Inline Code，将异常 Tool 参数交回 AgentScope/QwenPaw Host，去重 Selective-Claw Recall，保护 JSON 数值精度和 OpenCode Runtime Validator，支持通过 `ANOLISA_DRY_RUN=1` 预览 Qwen Code/OpenCode 卸载，并在 Statistics Storage 不可用时继续压缩，Agent 可获得覆盖面更广且更安全的无损压缩（#3565、#3473、#7257、#7124、#4963、#6393、#5288、#5299、#4859、#7040、#7069、#7048、#7348、#7395）
- **anolisa**：更新到 v0.3.18，交付 Intel macOS x86_64 CLI 产物并识别兼容的 cosh-ng Release，新增 sec-core Raw Backend、OpenClaw Capability Consent 关闭选项及 Tokenless QwenWorkCN 本地模式 Plugin 管理；校验 RPM Backend、Repository、Kernel Requirement、Archive Path、Raw Conflict、Registration Schema、Adapter State 与 Post-uninstall Hook，修复 npm Launcher，脱敏 Repository Error，改进 RFC3339 日志查询和 Telemetry 重试/关闭行为，并识别 Linux ARM64 SkillFS/ws-ckpt Package，用户可获得更安全的多平台生命周期管理和更易恢复的失败操作（#3448、#3554、#6551、#7368、#7635、#6450、#7197、#7294）
- **agent-memory**：更新到 v0.2.10，要求 OpenClaw Adapter Binary 具备可执行属性，发布包含 Memory Server 与内置 Adapter 的 Linux x86_64/ARM64 校验归档，引导 Agent 通过 Tool Search 或直接调用发现延迟加载的 Memory Tool，并在 Plugin 释放时等待 MCP 子进程退出，用户可更早发现配置错误、更轻松地安装、稳定调用 Tool，并干净地关闭或重载（#4855、#7648、#7649、#7645、#7482、#7661）
- **skillfs**：更新到 v0.5.2，与 Rust sec-core SkillSec daemon 互操作以完成认证扫描和 Activation，阻止通过已打开 Handle 或嵌套文件系统操作修改隐藏 Skill，在 Flat/Hermes 变更中保持 Listing 与 Inode Identity，限制 Watcher 和 Activation 等待时间，保留既有 View 并报告跳过或冲突的 Skill，强化 Managed Mount 复用与关闭，兼容更多 Skill 文本格式，并在通知接近 64 KiB Frame 限制时回退为 Whole-Skill Rescan，Agent 可读取稳定的 Skill 内容，运维人员也能保留 Source Data 并获得可操作的 Mount 状态（#3295、#5382、#4530、#6202、#7297、#7189）

### 兼容性

- **agent-sec-core V2 RPM/Raw 迁移**：通过 Agentic OS 1.6 V2 RPM 或 Raw 正式包升级时，安全操作要求使用 root 管理的 `agent-sec-core.service`，默认 Socket 为 `/run/agent-sec-core/daemon.sock`。请将 `AGENT_SEC_DATA_DIR` 和 Model Service 配置迁移至 daemon 环境，将 PII Rule 移至 `/etc/agent-sec/pii-checker/rules.yaml`，更新仍使用 `harden`、`verify` 或 `log-sandbox` 的脚本，并保留 V1 Security Events 与 Observability 数据，因为这些数据不会自动导入。通过 `make build-all` 和 `make install` 完成的源码安装目前仍交付 V1 Python CLI 和 User Service（#3257、#6551、#7563、#3217、#7283、#3286、#6605）。
- **agent-sec-core Skill Ledger Trust**：V2 使用单一系统签名密钥，不导入 V1 密钥或 Trust History；升级后需要重新扫描 Skill。v1.0.1 会拒绝 `rotate-keys` 和 `init --force-keys`。如需吊销已认证 Skill，必须确保其路径不再被已启用的默认目录、其他精确或通配 `managedSkillDirs` 条目，或已认证 SkillFS mount 覆盖；移除或停用所有适用的授权来源后重启 daemon，并使用 `check` 或 `show` 验证该 Skill 已不再受信（#3295、#7629）。
- **Tokenless OpenClaw 要求**：OpenClaw Adapter 要求 OpenClaw 2026.6.6 或更新版本，并在同轮 Model Request 前压缩受支持的实时 Tool Result。Host 在 Middleware 执行前截断的文本无法由 Tokenless 恢复；适用时应使用包含上游修复 `2f620b970a04` 的 Host Build（#7124）。
- **Tokenless HTML 默认行为**：CLI、Runtime 与 Python SDK 现在默认启用完整 HTML 页面提取。如需保留原先的显式开启行为，请设置 `TOKENLESS_HTML_EXTRACTION_ENABLED=0` 或 SDK `html_extraction_enabled=False`；Git diff 裁剪仍需显式开启（#3473）。
- **QwenWorkCN 本地模式**：Tokenless 与 ANOLISA 支持 macOS 本地桌面模式，不支持 Security Workspace 或 Linux VM 执行。由脚本安装的旧版本必须先卸载，才能交由 ANOLISA 接管 Plugin；完成后需重启 QwenWorkCN 并在应用内确认 Activation，因为 CLI Status 无法确认 Runtime 是否已加载（#7257、#7368）。
- **SkillFS 与 sec-core 配套**：需同步升级 SkillFS 与 agent-sec-core，才能使用 Rust daemon 的认证扫描与 Activation。通知属于 Best-effort 而非 Exactly-once；过大的 Path List 会在 daemon Frame 限制内转换为 Whole-Skill Rescan（#3295、#7188、#7189）。

## [1.5] - 2026-09-24

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.13.2 |
| agentsight | 0.13.1 |
| tokenless | 0.8.4 |
| agent-memory | 0.2.8 |
| os-skills | 0.6.3 |
| anolisa | 0.3.15 |
| skillfs | 0.5.0 |
| ws-ckpt | 0.5.0 |
| cosh-ng | 0.26.0 |

> **说明：** copilot-shell 与 os-skills 自 v1.4 起未更新；版本表保留这两个组件以展示完整组件组合。

### 重点特性

- **cosh-ng**：更新到 v0.26.0，新增持久化受管 Task，支持断线后查看进度以及快照预览、对比和切换，用户可持续执行长任务，工作区恢复后无需重启 Gateway 即可让新任务使用恢复后的内容（#2911、#3438）
- **agent-sec-core**：更新到 v0.13.2，补齐 V2 Policy、Scope 和 Binding 管理，将代码扫描、安全事件、遥测和 AgentSight 策略下发纳入同一运行链路，管理员可通过统一流程管理和审计安全策略（#3062、#3097、#3103、#3203、#3246、#3300）
- **agentsight**：更新到 v0.13.1，新增用户偏好分析、轨迹步骤分类检索和人工标注评审，并加强文件删除防护，用户可从历史 Agent 会话中发现可复用经验
- **tokenless**：更新到 v0.8.4，新增 Git diff、HTML 缩减和搜索结果路径合并，Agent 可减少上下文占用，同时保留关键结构、诊断信息和原文恢复能力（#3299、#3306、#3173）
- **anolisa**：更新到 v0.3.15，新增 OpenCode 适配与 cosh-ng 诊断包，统一 Yum 3/DNF 4 行为，并强化 RPM 校验和诊断脱敏，管理员可获得更可信的安装与排障结果（#3346、#3317、#3318、#3417、#3431）
- **agent-memory**：更新到 v0.2.8，支持非特权会话目录回退，修正 BM25 排序，并分离插件与 OpenClaw 内置记忆工具名称，Agent 可召回更相关的记忆，并同时使用两套记忆系统而不产生命名冲突（#3266、#3296、#3347）
- **skillfs**：更新到 v0.5.0，将多个 Skill 来源合并为统一只读视图，新增经过 Skill Ledger 扫描和激活的 Kubernetes 分发方式及 FUSE 自动恢复，运维人员可更灵活地交付 Skill 并控制 Agent 可见访问（#3200、#3182、#2701）
- **ws-ckpt**：更新到 v0.5.0，统一工作区路径身份，恢复中断的初始化和注销流程，并为 cosh-ng 受管 Task 提供受保护回滚，用户可在操作中断后安全恢复工作区状态（#2911）

### 组件更新

- **cosh-ng**：更新到 v0.26.0，新增通过 `/task` 提交持久化 Core/Codex Task、选择 checkpoint 策略，以及受保护的快照预览、对比和切换；支持 `/agent` 内前缀检索与 Tab 补全、自动生成 Provider 名称、有界且可取消的 ECS RAM Role 探测、原生 Bash 4+ 登录身份和 Intel macOS 11.0+ 安装；默认隐藏所有权状态行，修复只读审批、系统目录路径穿越、`/dev/null` 分类和 Hook 请求识别，诊断日志默认使用 `info` 级别，用户可重新连接运行中的任务、使用恢复后的工作区，并获得更可靠的配置与 Shell 交互（#2911、#3438、#3224、#3298、#3358、#3448、#3449、#3345、#3208、#3436、#2708、#2710、#3248、#3331）
- **agent-sec-core**：更新到 v0.13.2，新增 root 授权的 V2 Policy/Scope/Binding API 与 CLI、支持有界并发协调的 AgentSight 策略下发、daemon 驱动的 Bash/Python 正则扫描与能力查询，以及关联追踪上下文的兼容 JSONL/SQLite 扫描事件记录；统一 Skill Ledger 输入，跳过未托管的只读 Raw 用户 Skill，内置支持可选脱敏的 `pii-checker` Skill，并提供加固的 systemd 服务、OpenClaw 2.0 能力授权确认和 SQLite 会话证据，管理员可管理策略并审计安全结果，单个 Binding 失败不会阻塞其他处理（#3062、#3097、#3103、#3194、#3203、#3243、#3246、#3300、#3253、#3183、#3241、#3217、#3440）
- **agentsight**：更新到 v0.13.1，分析语言、协作、测试、纠正和工具偏好并提供来源用户输入；新增按消息、推理和工具类别查询上下文 ATIF 步骤、可复用轨迹标签及人工评审与搜索，以及带域隔离、违规事件和启动清理的 Linux 5.10/6.6 文件删除防护；修复 namespace PID 解析、策略执行事件消费、`conversation_id` 初始化、macOS 轨迹错误静默和日志过滤，并新增 Token Plan Provider 预设，用户可依据更清晰的证据调查和复用历史运行记录，并获得更可靠的可观测能力（#3041、#3378、#3186）
- **tokenless**：更新到 v0.8.4，新增需显式开启且保留变更行与文件元数据的 Git diff 裁剪、附带移除元素计数且不改变文件读取结果的可恢复 HTML 转 Markdown，以及保留匹配项、行号和行尾的搜索路径共享；保留 `</html>` 后的输出、正确处理 SVG 密集页面，并通过 `rtk recall` 恢复已保留的截断输出；新增独立安装器与 `install-tokenless` Skill，支持安装失败恢复、按资源归属卸载并默认保留运行数据、OpenCode 适配，以及改进的 Claude Code 激活、QwenPaw 预检和重复卸载，Agent 可压缩更多输出并恢复原文，同时获得更安全的安装管理（#3299、#3306、#3173、#3386、#3396、#3273、#2322、#3324、#3346、#2193、#3289、#3412）
- **anolisa**：更新到 v0.3.15，新增支持自定义配置目录、冲突保护和中断重试的 OpenCode Adapter 启用、状态查询与禁用，以及在 Markdown/JSON 报告中附带健康结果且不自动上传的 cosh-ng 本地诊断包；支持精确版本的 Yum 3/DNF 4 操作、遵循系统代理与私有 CA 配置的 RPM 元数据直接校验，以及未配置远程仓库时的本地包查询和 Raw 安装；root 升级预览可检查合并安装集合的 RPM 冲突，区分探测失败与组件缺失，校验声明子包资源，并在保留源站信息的同时脱敏仓库凭据、路径和查询参数，管理员可获得可靠的生命周期检查与可操作的诊断信息（#3346、#3317、#3318、#3353、#3294、#3230、#3240、#3280、#3285、#3292、#3417、#3431）
- **agent-memory**：更新到 v0.2.8，回退至用户独享的运行时或临时会话目录并检查所有者、权限和符号链接，修正搜索、混合检索与自动召回的 BM25 排序，并将 OpenClaw 工具更名为 `anolisa_memory_search`、`anolisa_memory_get`；为 `coding` profile 声明全部四个工具，对不支持的 `expert` profile 给出明确提示，加强 `sessionId`/`sessionDir` 校验和旧客户端停止顺序，并补齐源码归档的配置、示例与 Adapter 资源，用户无需特权会话目录配置即可运行，并稳定使用两套记忆系统（#3266、#3296、#3347、#3238、#3213、#3231）
- **skillfs**：更新到 v0.5.0，新增有序多来源挂载，同名 Skill 整个目录由更高优先级来源提供，将只读包复制至私有可写来源供 Ledger 扫描与激活，并阻止从 Agent 可见挂载写入；通过真实 FUSE 读取检测故障并在 Sidecar 内执行有界重挂载，已打开的转换后 `SKILL.md` 句柄保持内容一致，新句柄可读取来源更新，同时限制缓存和句柄预算，Agent 可稳定读取 Skill，运维人员可在减少业务容器影响的同时恢复挂载（#3200、#3182、#2701、#3202）
- **ws-ckpt**：更新到 v0.5.0，以规范路径识别工作区、拒绝冲突别名、串行化并发初始化，并在 daemon 重启后恢复中断的 init/unregister 操作；新增受管 Task 的 guarded rollback V2，支持空工作区快照，目录被外部替换时快速失败并提示恢复，正确报告 `recover --all` 部分失败，在恢复或卸载失败时保护恢复数据并改进空间不足处理；通过 OpenClaw 配置 CLI 管理工具白名单，保留管理员修改的 RPM 配置并修复 Raw Adapter 发现，用户可信任快照结果，并减少工作区恢复中的状态冲突（#2911、#3059、#3069、#3053、#3221、#3070）

### 兼容性

- **agent-memory OpenClaw 工具更名**：将提示词和工具白名单中的 `memory_search`、`memory_get` 替换为 `anolisa_memory_search`、`anolisa_memory_get`，重启 OpenClaw Gateway 并开启新会话。内部 MCP 名称与已存储记忆不受影响（#3347）。
- **ws-ckpt 与 cosh-ng 版本配套**：受管 Task 的 guarded rollback 要求 ws-ckpt daemon 0.5.0 或更新版本；ws-ckpt OpenClaw Adapter 要求 OpenClaw 2026.2.13 或更新版本。应同步升级 cosh-ng 与 ws-ckpt，并在启用 Adapter 前确认 OpenClaw 版本（#2911、#3221）。
- **Tokenless 安装要求**：npm 要求 Node.js 16.7 或更新版本。Linux 源码安装仅提供 Tokenless CLI，RTK 和框架 Adapter 由 npm 提供。需要完整 Agent 集成时优先使用 npm，并在切换安装方式前确认资源归属（#2322）。
- **cosh-ng 登录 Shell 行为**：Enhanced Bash 在 Bash 4+ 中默认采用真实 login shell 身份，并加载 `/etc/profile` 与 `~/.bash_profile`。如需保留旧行为，可设置 `shell.login_identity = false`（#3358）。

## [1.4] - 2026-09-10

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.12.0 |
| agentsight | 0.12.1 |
| tokenless | 0.8.1 |
| agent-memory | 0.2.7 |
| os-skills | 0.6.3 |
| anolisa | 0.3.11 |
| skillfs | 0.4.2 |
| ws-ckpt | 0.4.5 |
| cosh-ng | 0.24.1 |

> **说明：** copilot-shell、os-skills、skillfs 与 ws-ckpt 自 v1.3 起未更新；版本表保留这些组件以展示完整组件组合。

### 重点特性

- **cosh-ng**：更新到 v0.24.1，在 Enhanced Assisted Zsh 中将自然语言和路径类输入交给 Agent，同时保留普通 Shell 行为与用户的终端定制，用户无需重建现有配置即可获得更自然的 Zsh 交互（#3004、#3156）
- **agent-sec-core**：更新到 v0.12.0，使 legacy cosh 与 cosh-ng 的 Skill 调用一致接受已配置策略校验，并降低误报，用户可在两种 Shell 中获得一致的 Skill 策略执行与更少的错误安全告警（#2871、#2928）
- **agentsight**：更新到 v0.12.1，新增无 eBPF 采集、DashScope 原生支持、Kubernetes 打包和更可靠的长期采集，运维人员可在受限环境与生产环境中持续获得准确的可观测数据（#2954、#2976、#3135、#3147）
- **tokenless**：更新到 v0.8.1，新增 QwenPaw 支持，以及大型 JSON、构建日志和 CSV/TSV 的可恢复压缩，Agent 可压缩更多类型的上下文并按需精确取回省略内容（#3047、#3052、#3067、#3075、#3089）
- **anolisa**：更新到 v0.3.11，新增 QwenPaw Adapter 管理，并可在已配置仓库提供 ktuner 时发现该组件，同时改进安装、恢复和审计行为，管理员可获得更可信的生命周期状态，并可在无需 root 的情况下预览组件索引（#2084、#3075、#3127、#3141、#3142、#3158）
- **agent-memory**：更新到 v0.2.7，改进 OpenClaw 安装、语料检索、配置校验和源码构建准备，Agent 可通过更可靠的安装和召回能力共享持久化记忆（#2560、#3149、#3155、#3177、#3187）

### 组件更新

- **cosh-ng**：更新到 v0.24.1，改进提示词路由、终端重绘、历史召回、自定义 Tab 行为、登录 profile PATH 加载、凭据脱敏和 Hook 信任信息，并移除系统 OpenSSL 依赖，用户可保留现有 Shell 配置并稳定使用 Agent 协助，不会丢失命令、输出或敏感历史保护（#2967、#2983、#2996、#2999、#3004、#3030、#3050、#3058、#3156）
- **agent-sec-core**：更新到 v0.12.0，在 legacy cosh 与 cosh-ng 中执行相同的 Skill 策略，降低扫描误报，通过 `skill-ledger` 与 `check` 报告全部完整性结果，并加快容器健康检查，用户可获得一致执行、更清晰的校验结论和更快的就绪检查（#2707、#2871、#2879、#2928）
- **agentsight**：更新到 v0.12.1，新增无 eBPF 采集、DashScope 原生与 Kubernetes 部署支持、Agent 资源监控和 cosh-ng 流量采集，并改进归因准确性、工具结果保留、策略同步、Token 计量、流式请求收尾、重复记录抑制、启动恢复和采集自动恢复，运维人员可信任时间线与用量统计，并让监控和防护在长期负载及短暂故障后持续运行（#2916、#2954、#2976、#2979、#3005、#3011、#3016、#3081、#3087、#3135、#3147、#3191）
- **tokenless**：更新到 v0.8.1，新增 QwenPaw 集成、大型 JSON 集合、构建日志和 CSV/TSV 输出的可恢复缩减、通过现有 Shell 工具取回省略内容以及 Trace 关联，并修复各支持宿主的安装与兼容问题，Agent 可对更多工具结果减少上下文占用，并在需要时恢复精确原文（#2249、#3009、#3047、#3052、#3067、#3068、#3075、#3085、#3089、#3094）
- **anolisa**：更新到 v0.3.11，新增 QwenPaw Adapter 生命周期管理和从已配置仓库发现 ktuner，允许已声明 config 文件修改而不产生错误损坏告警，正确记录 Hook 修改后的文件，避免包冲突后产生虚假 pending 操作，支持无需 root 的组件索引预览，并改进清理、日志、dry-run 和审计指引，管理员可依据更贴近系统实际状态的信息检查和恢复安装（#2084、#2618、#2922、#2926、#2994、#3075、#3118、#3127、#3141、#3142、#3158）
- **agent-memory**：更新到 v0.2.7，协商 OpenClaw 安装能力，区分权限与配置故障，返回可读取且窗口范围准确的语料结果，在查找二进制前校验配置，并为源码构建准备 Node.js 与 npm 依赖，Agent 与运维人员可获得更可靠的安装、诊断和记忆召回（#2560、#3149、#3155、#3177、#3187）

### 兼容性

- **Tokenless Protocol v2**：`tokenless compress` 现在仅接受 `before_model`、`pre_tool`、`post_tool` 和 `retrieve` 生命周期请求；Protocol v1 与 `tokenless mcp serve` 已移除。应同步升级 Tokenless Core、CLI、SDK 与 Adapter，并显式声明恢复能力，避免协议或检索能力不匹配（#2978、#3068）。
- **Tokenless Rust API**：使用 Runtime 生命周期方法替代 `TokenlessRuntime::compress`。直接调用响应压缩的代码须从已移除的 `tokenless-pipeline` Crate 和 `tokenless_schema::ResponseCompressor` 迁移至 Runtime 或 `tokenless-compressors` API（#2974、#2978）。
- **Tokenless Python 与 AgentScope API**：使用类型化的 `before_model`、`pre_tool`、`post_tool` 和 `retrieve` 生命周期请求，替代已移除的 `ModelRequest`、`ToolCall`、`ToolResult` 和 `ToolResponseCompressor` 类型。AgentScope 集成须为自定义工具补充 `ToolContract` 元数据，并暴露一个静态恢复工具（#2986、#3029）。
- **Tokenless 恢复配置**：自定义 `retrieve_tool_name` 必须符合工具名规则。生命周期 Schema 压缩现在要求具备已授权的静态恢复工具和可用 Stash；缺少任一条件时，Hook 会保留原始 Schema。取回省略内容还要求 CLI 或静态工具可访问，且宿主能够替换当前工具结果，其中 Claude Code 要求 2.1.121 或更新版本。已有 `<<tokenless:HASH>>` 标记仍可读取（#2978、#2995、#3029、#3052、#3068）。
- **Tokenless Adapter 配置**：OpenClaw 现在使用 `post_tool_enabled` 控制 PostTool 优化；原有的响应、TOON、skip-tool 和 shell-tool 策略设置已移除，不再控制压缩行为。升级时应删除这些废弃设置，并按需配置 `post_tool_enabled`。DeepSeek Harness 用户也须移除 Adapter 专用阈值和工具列表，改用共享压缩策略。OpenClaw 仍仅支持无损 transcript 更新，不支持同轮替换或检索（#3009、#3036）。
- **Tokenless 统计字段**：Dashboard 和集成须使用 `content_origin`、`applied_operations` 与 `recoverability` 替代 `seam` 和 `compressor_chain`。旧 SQLite 列仍为兼容性保留，但新记录不再写入这些列；升级后继续查询旧字段可能得到空值或错误报表（#2978）。
- **AgentSight 时间戳**：内核事件时间戳改为校准至主机墙钟时间，不再基于容器 uptime 计算。若内核事件仍在队列中时 NTP 或管理员跳变主机墙钟，受影响事件的历史墙钟时间将无法重建；已持久化记录不受影响。跨越墙钟调整分析时间线时，应标记每次调整点（#3128）。
- **agent-sec-core Python 依赖**：Python 部署和源码构建现在要求 `cryptography` 50.0.1 或更新版本。自定义安装在升级前应根据导出的 requirements 刷新环境（#3015）。
- **agent-memory 源码构建**：从源码构建 OpenClaw Adapter 现在要求 Node.js 20 或更新版本以及 npm。统一用户模式构建会自动准备这些工具；系统模式构建会在预检时报告缺失工具（#3187）。
- **anolisa RPM 预览**：在 DNF 4 系统上，RPM 安装的 `--dry-run` 需要使用 `sudo`，并可能在检查依赖冲突时刷新仓库元数据。该检查现在会在创建恢复日志前完成（#3158）。
- **anolisa 可编辑 config 与状态格式**：允许修改 raw 安装的 `type = "config"` 文件内容不会改变 update 或 uninstall 语义，因此执行任一操作前都应备份已定制配置。新的 `kind = "config"` 状态记录无法由旧版 CLI 读取；降级前还应备份状态，并将相关自有文件条目改回 `kind = "file"`，以恢复内容摘要校验（#3142）。

## [1.3] - 2026-08-31

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.11.1 |
| agentsight | 0.11.2 |
| tokenless | 0.7.14 |
| agent-memory | 0.2.6 |
| os-skills | 0.6.3 |
| anolisa | 0.3.8 |
| skillfs | 0.4.2 |
| ws-ckpt | 0.4.5 |
| cosh-ng | 0.22.2 |

> **说明：** copilot-shell 与 agent-memory 自 v1.1 起未更新；版本表保留这两个组件以展示完整组件组合。
>
> **说明：** agent-sec-core 采用发布分支流程，`main` 仍显示 0.11.0；1.3 组件栈的实际发布物取自 `sec-core/v0.11.1` tag，下文条目描述的是该 tag 上的行为，而非 `main` 上的行为。

### 重点特性

- **cosh-ng**：更新到 v0.22.2，新增 Native Shell 集成模式与 `Shift+Tab` Shell-only 切换，终端输出以卡片前缀区分归属，用户可使用无 Hook 的 Shell，同时一眼看出每行输出来自哪个子系统（#2759、#2832）
- **agent-sec-core**：更新到 v0.11.1，用 Rust 重写提示词扫描内核，引入可更新规则包与可选的深度分析后端，同时收窄不可见字符规则，用户获得更快的提示词扫描，合法的 emoji 与多语言提示词不再被误判为严重注入（#2409、#2531、#2699、#2900）
- **agentsight**：更新到 v0.11.2，模型流量抓取失效后可自行恢复，并支持识别 Bun 构建的 Claude Code，用户无需重启采集器即可保持连续观测（#2782、#2792）
- **tokenless**：更新到 v0.7.14，新增统一的 `tokenless compress` 入口，`stats summary` 补齐净节省与 Retrieve 归因，Adapter 最多只发起一次子进程调用，用户可看到估算的净 Token 节省（#2844、#2885）
- **ws-ckpt**：更新到 v0.4.5，新增 k8s Sidecar 部署（#2034、#2965）与受保护的 checkpoint 协议（快照按存储身份围栏），用户可在容器化工作区做快照，并在崩溃后校验 checkpoint 状态
- **skillfs**：更新到 v0.4.2，新增 Kubernetes Sidecar 部署与可选的双向 HMAC-SHA256 认证保护 control 与 notify socket，非特权工作负载可跨容器 namespace 使用 FUSE Skill View（#2057、#2449）

### 组件更新

- **cosh-ng**：更新到 v0.22.2，新增通过 `cosh agent task|doctor|run` 暴露的本地 Gateway 控制面、有界的 transcript 内存与 32 MB `run_command` 输出上限、亚毫秒级交互回显、包管理目录外系统扩展的自动发现，以及 `/hooks enable|disable` 的层级消歧；修复终端显示与输入路由（已批准命令与斜杠命令执行后终端残留内部标记行、批量粘贴的斜杠输入误路由、含路径的中文提示词、斜杠命令历史召回、中断后终端滞留 raw 模式）、安全与审计缺口（trust 模式下被 Hook 拦截的命令仍被执行、审批批次竞态、Hook 输出畸形时工具调用被静默放行、中断的 `precmd` 标记退出码被伪造）以及打包问题（RPM 卸载残留悬挂登录 Shell、systemd 255 上 Gateway 启动失败、`dnf --dry-run` 误报、代码扫描漏检 awk `system()` 调用），用户获得输出归属可见、内存有界且审批可审计的原生 Shell（#2125、#2400、#2402、#2405、#2529、#2599、#2603、#2605、#2622、#2655、#2667、#2682、#2709、#2843、#2880、#2909、#2914、#2917、#2918、#2938、#2943、#2949、#2955、#2968）
- **agent-sec-core**：更新到 v0.11.1，新增 SkillFS HMAC 对端认证、`agent-sec-cli capabilities` 子命令以及 `verify` 的 `CHECKED`/`PASSED`/`FAILED` 显式计数；只读系统 Skill 不再让批量扫描失败，占位的 `set-policy`/`rotate-keys` 不再虚报成功，daemon 健康检查不再夸大就绪状态，非回环模型服务地址不再被接受，用户可在跨容器部署中审计 Skill 并信任 CLI 的校验结论（#2356、#2493、#2875、#2876、#2892、#2893、#2906）
- **agentsight**：更新到 v0.11.2，新增历史 Agent 活动视图、会话语义搜索、双语 Dashboard、LLM 延迟指标与存储大小上限；修复模型流量抓取失效后无法自行恢复、采集器因内存占用被终止后不自动重启、事件突增时内存不受控，以及中断事件分组计数与总数不一致，用户在长时间运行中获得存储有界、抓取可自愈的可观测能力（#2578、#2612、#2644、#2733、#2792、#2796、#2817、#2925）
- **tokenless**：更新到 v0.7.14，新增提供框架中立生命周期的 `anolisa-tokenless` Python Wheel、AgentScope 与 DeepSeek Harness 集成、Gemini `functionDeclarations` Schema 压缩以及可配置的数组尾部窗口；修复 Codex 集成重复压缩与小负载 TOON 处理不一致，更多框架上的 Agent 可节省 Token，并通过截断标记内嵌的可执行命令恢复被截断内容（#2433、#2507、#2581、#2627、#2663、#2866、#2869、#2885）
- **anolisa**：更新到 v0.3.8，新增 Linux x64/arm64 与 macOS arm64 的已验证预编译 CLI 归档、原生 DSH Adapter 驱动、容器运行时 Telemetry 与基于 schema v2 的目标可用性判定；修复 raw 安装误展开渲染内容中的 `${VAR}`、`--quiet` 下 Adapter 输出不干净、`--dry-run` forget 与 restart 预览失真，以及卸载后 systemd 模板实例仍在运行，用户可按平台安装独立 CLI，并在无副作用的前提下预览操作（#2533、#2580、#2603、#2642、#2752、#2762、#2774、#2883、#2903）
- **os-skills**：更新到 v0.6.3，RPM 补充 `anolisa-component(os-skills)` 声明，仓库侧组件索引不可用时用户仍可执行 `anolisa upgrade` 升级 OS Skills（#2576）
- **ws-ckpt**：更新到 v0.4.5，新增 k8s Sidecar 部署（含中英文指南，#2034、#2965）与受保护的 checkpoint 协议；修复 daemon 内存泄漏最终耗尽内存导致进程被终止（#2554）、并发 IO 下 loop 设备后端 checkpoint 延迟（最多降低至原来的 1/5，#2523）、bootstrap 失败遗留悬空镜像与 loop 设备及启动失败静默退出（#1956）、`config --global` 写入未被 daemon 实际加载（#2813），以及 loop 设备全部被占用时的间歇性 bootstrap 失败（#2965），用户可在容器中以更低延迟做快照并获得明确的启动诊断
- **skillfs**：更新到 v0.4.2，新增 Kubernetes Sidecar 部署、双向 HMAC-SHA256 socket 认证、可选的 Alibaba Cloud Linux 4 Sidecar 镜像，以及启动 reconcile 对晚启动 notify daemon 的有界退避重试；修复 flat normal 模式挂载下分类 Skill 无法被找到，非特权工作负载可使用经认证且在 daemon 重启后自动收敛的 Skill View（#2057、#2449、#2777、#2787、#2790、#2901）

## [1.2] - 2026-08-14

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.10.1 |
| agentsight | 0.10.1 |
| tokenless | 0.7.6 |
| agent-memory | 0.2.6 |
| os-skills | 0.6.2 |
| anolisa | 0.2.19 |
| skillfs | 0.4.0 |
| ws-ckpt | 0.4.2 |
| cosh-ng | 0.16.1 |

> **说明：** copilot-shell、agent-memory、skillfs 与 ws-ckpt 自 v1.1 起未更新；版本表保留这些组件以展示完整组件组合。

### 重点特性

- **cosh-ng**：更新到 v0.16.1，将一次性 Agent 请求统一到 `/agent`，并收敛 cosh-core 与 cosh-shell 运行时路径、引入显式协议协商，用户用一个命令即可发起单次 Agent 请求，两条运行时入口行为一致（#2403、#2441）
- **agent-sec-core**：更新到 v0.10.1，统一各 Agent 框架的 Hook 策略开关，代码扫描、提示词扫描与可观测性均可独立由环境变量控制，用户无需改动 Hook 脚本即可按部署启用各项防护（#2141、#2199、#2239）
- **agentsight**：更新到 v0.10.1，修正回合边界与 cosh 重启后的会话连续性，将暂停事件重新归类为正常结束而非异常中断（#2320），并新增 Codex 轨迹转换与跟随浏览器语言的 Dashboard，用户可获得准确的跨运行时轨迹并以本地语言查看
- **tokenless**：更新到 v0.7.6，新增 OpenCode Adapter，并将 Qoder Adapter 迁移到原生插件与 Hook 机制，两种运行时上的 Agent 都能获得命令重写以及就地替换原始工具输出的 Schema/响应压缩
- **anolisa**：更新到 v0.2.19，新增 raw 安装的包体系后端映射、更新后的 Adapter 变更提示与 2 GiB 完整性降级判定，管理员可在精简 RPM/DEB 主机上安装，大体积组件不再被误判为损坏（#2018、#2271、#2314）

### 组件更新

- **cosh-ng**：更新到 v0.16.1，新增带跨目标构建校验与可移植 macOS 启动器的 raw 打包接口；修复时钟跳变导致的输入停滞、流式响应解码不严格、敏感文件写入、退出后残留 raw 模式、临时文件路径可预测、斜杠命令只提示首个匹配项与 CJK 折行，用户获得可复现归档，以及能正确折行东亚文本且不残留终端状态的 Shell（#2176、#2209、#2211、#2357、#2361、#2410、#2411、#2446）
- **agent-sec-core**：更新到 v0.10.1，新增 OpenClaw 代码扫描拦截模式、更广的提示词扫描入站字段覆盖、只读 Skill 分析、把未打包的 Skill 目录纳入账本检查、加载 Skill 包前先验证清单签名，以及事件查询的会话与运行过滤，用户可拦截风险代码、检查未打包 Skill 并按会话查询安全事件（#2044、#2132、#2185、#2201、#2242、#2277）
- **agentsight**：更新到 v0.10.1，新增 Codex 轨迹转换为 ATIF、抓取到的模型流量附带进程归属信息且进程号在观测者命名空间内解析（#2360）与 Dashboard 本地化；修复工具调用结束后回合被提前关闭、暂停事件被误判为异常中断（#2320）、流式响应被截断、QwenCode 轨迹数据不准、cosh 重启后会话丢失，以及 cosh 会话临时文件写入未被映射（#2080），用户可在浏览器语言环境下获得准确的跨运行时轨迹
- **tokenless**：更新到 v0.7.6，`TOKENLESS_DATA_DIR` 支持用户 Home 之外的绝对目录，硬关闭 Tool Ready 调用前检查与阻断；修复 JSON Schema 被重复 Stash、Dry-run 配置被环境变量覆盖与 `retrieve` 额外添加换行，Agent 一次 Retrieve 即可恢复内容，且不再被错误的就绪判定阻塞（#2380、#2386、#2396、#2399、#2425、#2434、#2487）
- **anolisa**：更新到 v0.2.19，新增 `anolisa update` 后的 Adapter 变更提示、Qoder 原生插件生命周期支持、Codex Hook 信任持久化、`OPENCLAW_STATE_DIR` 处理与遗留命令的标准 JSON 信封，并将 Telemetry 迁移到 `SLS_PROJECT_PREFIX`，用户可跨框架管理 Adapter，并以同一方式解析所有 JSON 输出（#2018、#2221、#2260、#2281、#2319、#2337）
- **os-skills**：更新到 v0.6.2，新增用于确定性内核诊断、调优与回滚的 `ktuner` 技能，移除遗留的 OpenClaw 与 Hermes 适配器脚本，并补齐技能账本的认证恢复说明，用户可获得基于规则的调优建议并一键应用与回滚（#1172、#1278、#2185）

## [1.1] - 2026-08-08

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.9.0 |
| agentsight | 0.9.1 |
| tokenless | 0.7.3 |
| agent-memory | 0.2.6 |
| os-skills | 0.6.1 |
| anolisa | 0.2.15 |
| skillfs | 0.4.0 |
| ws-ckpt | 0.4.2 |
| cosh-ng | 0.14.0 |

> **说明：** os-skills 保持 v0.6.1，本次发布未更新；版本表保留该组件以展示完整组件组合。

### 重点特性

- **cosh-ng**：更新到 v0.14.0，新增可恢复的 Workspace Session、MCP 管理、运行时状态查询和 DashScope Prompt Cache，Agent 可恢复长时间任务、扩展能力并降低重复 Prompt 成本（#1546、#1592、#1778、#1949、#2046）
- **agentsight**：更新到 v0.9.1，新增优化与 Trajectory 分析以及 Case Containment、System Audit 和 ActPlane 风险执行，用户可诊断 Agent 质量与成本并调查、遏制风险行为（#1728、#1789、#2051）
- **agent-sec-core**：更新到 v0.9.0，将 Prompt、PII、Code 和 Observability Hook 扩展到 Qoder CLI、Qwen Code 和 Codex，用户可在受支持的 Agent Runtime 间应用一致的安全策略（#1473、#1480、#1495、#1501、#1529、#1535）
- **tokenless**：更新到 v0.7.3，新增带 MCP 检索的可逆压缩以及 Cosh-NG 响应与命令压缩，Agent 可减少 Model Context 并按需恢复被截断的内容（#1285、#1376、#1669）
- **anolisa**：更新到 v0.2.15，新增精确版本 RPM/Raw 安装、文件元数据修复和交互式进度，管理员可选择已发布版本、修复安装漂移并查看操作阶段（#1700、#1740、#1987、#2036）

### 组件更新

- **copilot-shell**：更新到 v2.8.0，新增需用户同意的 `/ktuner` 命令、导出 `COSH_SESSION_ID` 并在切换时复用兼容的 cosh-ng 认证，用户可调优主机、关联子进程活动并以更少配置在 Shell 间切换（#1279、#1491、#1951）
- **agent-sec-core**：更新到 v0.9.0，新增 Qoder CLI 与 Qwen Code Hook 覆盖、Codex PII 与 Observability Hook、自定义 PII 规则及中文 Prompt Injection 检测，用户在 Prompt、Tool Call、Skill 和 Agent 输出上获得更广泛的保护（#1473、#1495、#1501、#1522、#1554）
- **agentsight**：更新到 v0.9.1，新增 ATIF v1.7 Trajectory 分析、准确性/性能/成本 Workspace、Case Containment、System Audit 和风险 Dashboard，用户可追踪多 Agent 行为并处理优化或安全发现（#1728、#1789、#1828、#2051）
- **tokenless**：更新到 v0.7.3，新增基于 Stash 的可逆压缩、MCP 检索服务器、Cosh-NG 压缩和 macOS/Qwencode Adapter 支持，Agent 可在更多 Runtime 中节省 Token 而不永久丢失压缩内容（#1285、#1376、#1669、#1894、#1964）
- **agent-memory**：更新到 v0.2.6，新增同步索引以及聚焦 Query 和 OR 排序 Recall Fallback，Agent 可从冗长或包含较多停用词的 Prompt 中检索刚捕获的记忆（#1520、#1574、#2047）
- **anolisa**：更新到 v0.2.15，新增精确版本 RPM/Raw 安装、Telemetry 控制、macOS arm64 npm 交付、文件元数据修复和分阶段进度，用户可跨 Linux 与 macOS 选择已发布版本、控制上报并修复 Linux 安装漂移（#1619、#1700、#1740、#1962、#1987、#2036）
- **skillfs**：更新到 v0.4.0，新增 Hermes 嵌套 Skill 兼容、可配置读取时转换、认证的 Live Source 解析和强化的权限边界，Agent 可使用适配后的 Skill View，同时 Source Mutation 仍受安全控制（#1146、#1484、#1517）
- **ws-ckpt**：更新到 v0.4.2，新增 Telemetry Gate 和孤立 Pre-init Backup 自动恢复，用户可在初始化中断后恢复 Workspace 而不受陈旧备份状态影响（#1509、#1601）
- **cosh-ng**：更新到 v0.14.0，新增 Session 恢复、MCP Tool、Slash Command 状态查询和 Prompt Cache 可观测，Agent 可恢复复杂任务、扩展能力并诊断 Cache 节省效果（#1530、#1546、#1592、#1778、#1949、#2046、#2075）

## [1.0] - 2026-07-06

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.6.1 |
| agent-sec-core | 0.7.0 |
| agentsight | 0.7.1 |
| tokenless | 0.6.1 |
| agent-memory | 0.2.1 |
| os-skills | 0.6.1 |
| anolisa | 0.1.20 |
| skillfs | 0.3.2 |
| ws-ckpt | 0.4.1 |
| cosh-ng | 0.11.0 |

### 重点特性

- **anolisa**：更新到 v0.1.20，交付统一 CLI 网关提供组件全生命周期管理与适配器编排，用户可通过一条命令安装/更新/诊断所有组件
- **cosh-ng**：更新到 v0.11.0，完成 Core/Shell 分离与 AI 增强终端，Agent 可跨发行版确定性执行结构化系统操作
- **agent-memory**：更新到 v0.2.1，新增用户数据主权与 4 类记忆分类，用户可查询/遗忘/控制自动捕获的记忆
- **tokenless**：更新到 v0.6.1，新增压缩开关与 A/B 对比及 QwenCode 适配器，用户可量化各策略的 Token 节省效果而不影响任务执行

### 新增组件

- **anolisa**：首次发布 v0.1.16，构建统一 CLI 网关管理组件安装/更新/卸载（RPM + Raw 双后端），用户可通过 `anolisa install --all` 一键部署全部组件
- **cosh-ng**：首次发布 v0.11.0，实现确定性 Agent-OS 接口（5 crate workspace），Agent 可通过稳定 API 跨发行版执行结构化系统操作
- **skillfs**：首次发布 v0.3.2，构建 FUSE 虚拟文件系统实现基于视图的 SKILL.md 暴露，Agent 可从挂载目录发现并加载技能

### 组件更新

- **agent-memory**：更新到 v0.2.1，新增主权工具集（about/forget/consent）、AMA 导入导出、4 类分类和抗 SIGKILL 增量聚合，用户可自主控制记忆留存并跨 Agent 迁移
- **tokenless**：更新到 v0.6.1，新增压缩开关（dry-run + 按模式统计）、SLS JSONL 遥测默认开启和 QwenCode 适配器，开发者可 A/B 测试压缩策略并在 SLS 大盘监控 Token 节省
- **agentsight**：更新到 v0.7.1，新增 Token 节省可视化（策略饼图 + 行级 diff）、安全大盘和容器/K8s 全面支持，用户可直观评估各优化策略的节省贡献
- **copilot-shell**：更新到 v2.6.1，新增 `/model` 多 Provider 切换对话框和 SLS 会话遥测（32 字段 JSONL），用户可自由切换 LLM Provider 而不丢失配置
- **agent-sec-core**：更新到 v0.7.0，新增 Skill Ledger 完整性链（GPG 签名工作流）和 Prompt Scanner，用户可审计 Skill 安全状态并在危险操作前收到确认提示
- **os-skills**：更新到 v0.6.1，新增 ANOLISA Guide 知识库 skill（13 份官方文档）和 OpenClaw 安装预检引导，Agent 可在回答中引用准确的产品文档
- **ws-ckpt**：更新到 v0.4.1，新增自动清理调度和 TOML 配置热重载，用户可设置保留策略并即时生效无需重启 daemon

### 变更

- 文档治理规范通过 `specs/documentation-standard.md` 建立
- 双语命名约定统一为 `_zh.md`（从遗留 `_CN.md` 迁移）

## [0.6] - 2026-06-12

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.4.1 |
| agent-sec-core | 0.5.0 |
| agentsight | 0.5.0 |
| tokenless | 0.4.1 |
| agent-memory | 0.1.0 |
| os-skills | 0.5.0 |
| cosh-ng | 0.1.0 (MVP) |

### 重点特性

- **agent-memory**：首次发布 v0.1.0，交付沙箱化文件系统 MCP 记忆服务器，Agent 可跨会话持久化存储并通过 BM25 检索上下文
- **tokenless**：更新到 v0.4.1，新增 Hermes Agent 插件和 Tool Ready 4 阶段预检，Agent 工具执行前自动验证环境就绪避免无效重试
- **agentsight**：更新到 v0.5.0，新增 Skill 维度 Token 指标和 Hermes 支持，用户可精确定位哪些 Skill 消耗最多 Token

### 新增组件

- **agent-memory**：首次发布 v0.1.0，构建 19 工具 MCP 服务器（命名空间隔离 + BM25 后台索引），Agent 可在沙箱化文件系统中读写/检索持久记忆
- **cosh-ng**：首次发布（MVP），完成确定性 OS 操作的生产可用功能，Agent 可获得格式可预测的结构化命令输出

### 组件更新

- **tokenless**：更新到 v0.4.1，新增 Hermes adapter runner 和 Tool Ready 机制（4 阶段环境预检集成为 cosh extension），Agent 工具调用前自动校验环境减少因环境故障浪费的 Token
- **agentsight**：更新到 v0.5.0，新增 Skill 维度 Token/调用指标和 Hermes matcher（含 SSL 支持），用户可在 Dashboard 中按 Skill 查看 Token 消耗明细
- **agent-sec-core**：更新到 v0.5.0，新增 PIIChecker（输出 PII 检测 + 脱敏引擎）和 Skill Scanner（文本/代码扫描 + 生命周期触发），Agent 输出中的敏感信息被自动拦截
- **copilot-shell**：更新到 v2.4.1，新增跨 Session 自动记忆提取和 hook reason UI 可见性，用户可看到安全 hook 拦截操作的具体原因

## [0.5] - 2026-05-28

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.4.0 |
| agent-sec-core | 0.4.0 |
| agentsight | 0.4.0 |
| tokenless | 0.4.0 |
| os-skills | 0.4.0 |

### 重点特性

- **tokenless**：更新到 v0.4.0，新增 Hermes 插件和 Tool Ready 环境机制，Agent 工具执行前依赖缺失被提前拦截避免 Token 浪费
- **agent-sec-core**：更新到 v0.4.0，交付 PIIChecker 和 Skill Scanner 首版，Agent 输出被扫描防止敏感信息泄露

### 组件更新

- **tokenless**：更新到 v0.4.0，开发 Hermes Agent 插件（Tool Ready 4 阶段环境预检 + History 压缩），Agent 运行时依赖在执行前被自动校验
- **agent-sec-core**：更新到 v0.4.0，新增 PIIChecker 输出 PII 检测和 Skill Scanner 基线能力，用户免受 Agent 无意泄露敏感数据的风险
- **agentsight**：更新到 v0.4.0，新增 Skill 维度指标展示，用户可按 Skill 查看 Token 消耗分组
- **os-skills**：更新到 v0.4.0，纳入 Nightly 自动化测试覆盖，Skill 质量持续验证

## [0.4] - 2026-05-13

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.3.0 |
| agent-sec-core | 0.4.1 |
| agentsight | 0.4.0 |
| tokenless | 0.3.0 |
| os-skills | 0.3.0 |
| ws-ckpt | 0.2.0 |

### 重点特性

- **agent-sec-core**：更新到 v0.4.1，建立 Skill 安全全生命周期管理（含 Prompt Scanner ask 策略），用户在 Agent 执行危险指令前收到确认提示
- **tokenless**：更新到 v0.3.0，搭建 4 套 Benchmark 对比基线，开发者可量化评估不同 Skill/OS 环境的 Token 消耗差异
- **ws-ckpt**：更新到 v0.2.0，扩展快照管理命令集，用户可按数量或时间维度自动清理历史快照

### 组件更新

- **agent-sec-core**：更新到 v0.4.1，集成 Prompt Scanner 至 cosh hook 和 OpenClaw 插件（ask 策略），用户在危险操作前获得交互式确认
- **tokenless**：更新到 v0.3.0，构建批量并发 Benchmark 平台并生成对比报告，开发者可一键跑分横向对比 Token 节省效果
- **agentsight**：更新到 v0.4.0，优化常驻进程内存占用，2C2G 小规格实例可稳定运行可观测服务
- **copilot-shell**：更新到 v2.3.0，适配 SWEBench 评测框架，开发者可通过 cosh 执行代码修复任务并验证通过率
- **ws-ckpt**：更新到 v0.2.0，丰富快照增删查能力，用户可按策略自动保留最近 N 份快照

## [0.3] - 2026-04-30

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.2.1 |
| agent-sec-core | 0.3.0 |
| agentsight | 0.3.1 |
| tokenless | 0.2.0 |
| os-skills | 0.3.0 |
| ws-ckpt | 0.1.0 |

### 重点特性

- **tokenless**：更新到 v0.2.0，交付命令重写和 TOON 上下文压缩，CLI 输出 Token 消耗降低 60–90%
- **agentsight**：更新到 v0.3.1，新增 Token 节省 Dashboard 和 Agent 异常诊断，用户可可视化节省趋势并检测 Agent 中断
- **agent-sec-core**：更新到 v0.3.0，新增 Skill Ledger 完整性追踪和 Prompt Scanner，每个 Skill 的签名链可端到端审计

### 新增组件

- **ws-ckpt**：首次发布 v0.1.0，构建基于 btrfs 的工作区快照守护进程，Agent 可毫秒级创建检查点并即时回滚文件系统状态

### 组件更新

- **tokenless**：更新到 v0.2.0，新增通过 RTK 的命令重写和 TOON 上下文压缩，Agent CLI 交互 Token 消耗减少 60–90%
- **agentsight**：更新到 v0.3.1，新增 Token 节省 Dashboard（Session/时间段统计）和 Agent 中断检测（drain 机制），用户可监控节省趋势并在 Agent 故障时收到告警
- **agent-sec-core**：更新到 v0.3.0，新增 Skill Ledger 全生命周期（check/certify/bypass/status/audit）和 Prompt Scanner 越狱检测，用户可追踪并强制执行 Skill 完整性策略
- **copilot-shell**：更新到 v2.2.1，新增 Extension 架构（command extension + system Hook + 即时激活）、Skill 市场对接和会话导出（Markdown/HTML/JSON），用户可通过插件扩展 cosh 能力并导出对话历史
- **os-skills**：更新到 v0.3.0，新增 Skill 市场上架和实用技能（xlsx/pdf-reader/image-gen/humanizer），用户可从市场发现并安装技能

## [0.2] - 2026-04-15

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.0.4 |
| agent-sec-core | 0.2.0 |
| agentsight | 0.2.2 |
| os-skills | 0.2.2 |
| tokenless | 0.1.0 |

### 组件更新

- **agentsight**：更新到 v0.2.2，新增 Token 消耗可观测（精确 Tokenizer 计量），用户可实时查看每条消息的 Token 明细
- **copilot-shell**：更新到 v2.0.4，新增独立鉴权（STS/ECS RAM Role）和 Skill 市场浏览，用户无需 AK/SK 即可认证并发现可用技能
- **os-skills**：更新到 v0.2.2，新增 SysAdmin 技能（Linux IO/网络/负载诊断），Agent 可独立诊断常见 OS 性能问题
- **tokenless**：首次发布 v0.1.0，构建 Skills 级 Benchmark 测试用例，开发者可跨 Skill 量化对比 Token 消耗

## [0.1] - 2026-03-30

### 组件版本

| 组件 | 版本 |
|------|------|
| copilot-shell | 2.0.1 |
| agent-sec-core | 0.1 |
| agentsight | 0.1 |
| os-skills | 0.1 |

### 新增组件

- **copilot-shell**：首次发布 v2.0.1，构建 AI 驱动终端助手（Tab 补全、/bash 模式、sudo、Hook 安全），用户开机即获得 AI 原生 CLI 交互体验
- **agent-sec-core**：首次发布 v0.1，交付 Skill 签名校验、安全沙箱和系统加固，Agent 操作在受控最小权限环境中运行
- **agentsight**：首次发布 v0.1，构建基于 eBPF 的零侵入可观测探针，用户无需修改 Agent 代码即可监控 LLM API 调用和 Token 消耗
- **os-skills**：首次发布 v0.1，整理系统管理、SysOM 运维、DevOps 和云技能库，Agent 可自主执行常见 OS 操作

### 安全

- Skill 全链路安全加密与数字签名
- 硬件级安全沙箱风险隔离
- Skill 调用身份认证与完整性校验

---

各组件详细变更日志请参阅：

**用户入口**
- [copilot-shell](deprecated/copilot-shell/CHANGELOG.md)
- [cosh-ng](src/cosh-ng/CHANGELOG.md)
- [anolisa](distribution/anolisa/CHANGELOG.md)
- [os-skills](src/os-skills/CHANGELOG.md)

**Token 节省**
- [tokenless](src/tokenless/CHANGELOG.md)

**运行时**
- [agent-memory](src/agent-memory/CHANGELOG.md)
- [skillfs](src/skillfs/CHANGELOG.md)
- [ws-ckpt](src/ws-ckpt/CHANGELOG.md)

**Agent 可观测**
- [agentsight](src/agentsight/CHANGELOG.md)

**Agent 安全**
- [agent-sec-core](src/agent-sec-core/CHANGELOG.md)
