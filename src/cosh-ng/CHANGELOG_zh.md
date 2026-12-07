# 更新日志

本文件记录 cosh-ng 项目的所有 notable changes。

格式基于 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)，并遵循 [Semantic Versioning](https://semver.org/spec/v2.0.0.html)。

## [未发布]

## [0.30.5] - 2026-12-07

### 新增

- `cosh --headless` 从命令行执行一个有界任务，并输出最终文本答案或 JSON 结果。未选择 `--file-tools=read|write` 时不开放文件访问，内置文件工具限制在 `--workspace` 内。只有带 `--exec=host` 才执行宿主命令，宿主命令使用调用方的操作系统权限且没有 Cosh 沙箱，因此可以访问 workspace 之外的路径与网络。遇到审批或输入请求会直接结束任务而不再等待，每种终态都有对应的退出码 (#10664)
- `cosh --headless --output jsonl` 在任务运行期间输出进度：助手文本增量、工具开始与结束记录，以及一条终态。事件只携带可见文本与已注册的工具名，并有输出上限与截止时间，因此消费者阻塞或断开时应改用进程退出码判断结果 (#11329)
- `cosh --headless --skill NAME` 为单个任务加载已安装的 Skill，`--mcp SERVER` 暴露指定 MCP 服务的工具。两个参数都可以重复传入，启动信任、审批策略、取消与会话清理与交互式路径一致 (#11310)
- `cosh --headless --max-turns N` 与 `--max-tool-calls N` 允许调用方提高执行预算。两个参数都接受正整数并各自独立生效；不传时保持默认的 12 轮与 30 次工具调用 (#11344)
- `cosh --headless --timeout` 现在接受平台可表示的任意正时长，例如 `60m` 或 `7200s`，不再拒绝超过 30 分钟的值。该截止时间覆盖启动、模型请求、工具与输出，单个工具的截止时间仍从剩余预算中扣减 (#11725)
- Headless 任务可以分页读取已经捕获的结果：上下文压力下较早的工具结果会被替换为任务内引用，`read_tool_result` 在同一任务内返回原始内容的分页 (#11347)
- `cosh --headless --retain-command-output` 会在任务期间保留一份脱敏的被截断宿主命令输出，模型可以用 `read_tool_result` 读取预览之外的部分。既有调用保持原有输出行为，留存未成功时会在预览中说明 (#11348)
- 大型 MCP 结果在预览被截断后仍完整保留，`read_tool_result` 可以读回原始尾部（任务压缩历史之后同样有效），无需让 MCP 服务再执行一次工具 (#11357)
- 在符合条件的 ECS 实例上，Cosh 通过 CLI `External` profile 的凭据进程向标准阿里云 CLI 提供临时 SysOM 凭据。由管理员维护的 UID 白名单决定谁可以注册，已识别的凭据记录会从 Agent 捕获的命令输出中移除。该白名单是本地注册策略，因此当 Agent 拥有不受限的宿主命令执行能力时，部署方还必须同时限制注册账号与实例元数据访问 (#11330)
- 非 ECS 主机上的 Cosh 新增一个显式的阿里云凭据来源，通过默认浏览器完成登录。AI 接入选择器、鉴权管理与 `cosh guide` 走同一登录流程，`/auth` 直接开始登录而不再出现确认页，常规续期不会打开浏览器 (#10637)
- Cosh 可在 Bash 4.2/4.3 与较旧 glibc 的传统 RPM 系统上运行。传统会话使用 Readline 提交路径，保留 Cosh 控件与 Assisted 问句路由；传统编辑不可用时普通命令交给 Bash 执行，该模式下命令观测与主动分析会有所减少 (#10630)
- `make rpm-portable` 基于 glibc 2.17 基线为每个架构构建一个便携 RPM，包含 shell、Core 与独立 CLI。便携包面向 shell 与 Headless 测试分发，受管登录与服务能力仍留在标准分发中 (#11309)

### 变更

- 在符合条件的 ECS 实例上，`cosh --headless` 可以通过实例身份访问模型而无需手工配置凭据；无法继续时返回结构化的鉴权错误。鉴权仍由 provider 偏好与资格判定决定 (#11308)
- ECS Auto 会话默认使用 1M token 的上下文窗口，显式指定的模型窗口仍然生效。可恢复的 Auto 会话在会话与修订号仍然匹配时，可以在后台压缩已完成的历史 (#11328)
- provider 请求在多轮之间复用同一个连接池，不再每次请求都新建客户端。既有的连接与读取空闲截止时间及错误信息保持不变 (#8267)
- provider 的 `extra_params` 在保存配置与 401/403 重新鉴权后都会保留，不再被静默丢弃。TOML 无法表示的值会跳过并给出警告，而不会丢掉该 provider 的其余配置 (#10537)
- 超长的工具调用错误会按与其他工具输出相同的 25,000 字节与 1,000 行预算截断，并附带既有的截断提示。两种失败形式都保留错误标记 (#10746)
- 重复工具调用的判定改为比较工具名与完整解析后的参数，因此长输入不再产生误报，连续重复也只在工具批次之后追加一条警告。工具结果顺序与终态结果格式保持不变 (#11346)
- 独立的地域探测接受最长 4096 字节的实例元数据会话令牌，与鉴权路径保持一致，因此令牌较长的加固实例不再回退到无令牌请求并静默把遥测固定到默认公网接入点 (#6564)
- 审计健康状态写入失败时会记录一条警告并指明是留存还是导出状态，不再让诊断缓存静默过期。成功路径的行为不变 (#3613)
- 日志目录不可写时，cosh-core 会向标准错误输出一条提示并继续输出到标准错误，不再静默降级 (#3946)

### 修复

- 当某一轮以 prompt 请求失败结束时，Gateway 会话现在会释放该轮的工具状态，因此长期存活的会话不会再因为失败轮次累计到 256 次工具调用而整体失败 (#5466)
- 运行时正在索取密钥时，Agent 的问句不再抢走键盘。密钥输入框保持输入，排队中的问句在该输入框释放后才会显示，密钥字节不会被回显也不会发给提问的 Agent (#11477)
- 内存压力节流在每次探测时重新读取 cgroup 归属，因此启动后才被迁移到受限 cgroup 的会话会走更轻量的命令边界路径，不再卡顿数十秒。显式预设的探测目录仍然优先 (#11392)
- 敏感路径守卫覆盖了常见的用户级凭据存储，包括 `~/.aws/credentials`、`~/.netrc`、`~/.git-credentials`、`~/.docker/config.json`、`~/.kube/config` 与 GnuPG 私钥，读取这些文件会要求审批，不再被当作只读自动放行 (#4972)
- 只读自动放行不再授予会写入的命令。`uniq INPUT OUTPUT` 与 `git branch --sort=... NAME` 现在需要审批，不再直接覆盖文件或创建分支 (#6769)
- 只读管道只有在 `ps` 参数通过与命令代理相同的白名单时才自动放行，因此 `ps auxe` 无法再把 shell 自身环境变量输出给 Agent。白名单之外的参数会回退为询问 (#5367)
- 只读管道只从可信目录解析程序，因此 `PATH` 中靠前的用户可写目录无法再提供免审批的替代程序。只能通过 `PATH` 找到的程序会回退为询问 (#5786)
- 只读管道拒绝携带内联路径或程序的选项，例如 `--output=`、`--compress-program=`、`--files0-from=` 与 `-f FILE`，因此自动放行的管道无法再借此写文件、执行程序或读取操作数文件 (#5364)
- 触及敏感路径的复合命令不再被当作只读自动执行。敏感路径判定现在起决定作用，因此 `cat .env && pwd` 会要求审批而不是静默运行 (#6768)
- 含多字节字符的历史凭据字段不再导致启动中止。无法解码的值会回退到既有的告警与默认值，而不是让所有模式崩溃 (#6884)
- 审批卡预览在输出到终端前会丢弃控制字节，纯文本卡片与带样式的卡片使用同一套换行与行数受限的预览，因此模型生成的命令字符串无法再注入终端控制序列 (#6996)
- 在等待问句回答或 Shell 证据时按 Ctrl+C 会结束当前 Agent 请求。被中断的调用会被记录，同一批次中剩余的调用会被跳过，之后的请求可以正常运行 (#10759)
- 输出以退格开头的命令不再导致交互式会话中止。退格仍然可以擦除该命令自己输出的文本 (#10850)
- zsh 登录 PATH 探测与 Bash 探测使用同一个监督进程，因此会在登录配置中启动后台守护进程的场景不再每次登录都留下无人管理的孤儿进程 (#6775)
- apt 包已被删除但仍保留配置文件时，`cosh pkg search` 不再报告为已安装，搜索结果与 `cosh pkg list --installed` 保持一致 (#4967)
- 因关闭过程被中断而残留的已封存审计段不再阻塞新的审计记录，macOS 上 Bash 与 Zsh 提示符也不再打印缺失 cgroup 文件的警告 (#10637)

## [0.30.4] - 2026-11-26

### 修复

- 普通 Shell 命令与终端输出在内存压力下减少处理开销，同时保留敏感信息脱敏与实时输入活动跟踪。诊断日志会合并重复的编辑通知；持续压力仍可能延迟启动与命令执行 (#10786)

## [0.30.3] - 2026-11-26

### 变更

- `cosh guide` 返回时会恢复原页面与焦点，新增 F2 返回引导首页的快捷键（文字输入框外也可按 `h`），离开未保存的 AI 设置前先询问是否丢弃。窄终端中可滚动查看确认详情，已完成的设置结果会保留在引导中并在退出时打印；仅浏览不打印回执 (#10719)
- Shell 审批卡不再对普通请求反复显示固定警告，而是针对环境变量值、敏感文件和完整进程参数显示提示，无法预测输出时显示中性提醒。详情支持翻页查看完整命令与输出边界；`d` 打开详情，Enter 保持请求待批，左右键返回操作区。「本回合全部允许」会说明授权范围，审批、Auto 与信任的适用规则保持不变 (#10718)

### 修复

- 中间带问号的英文问句（包括用一对完整双引号包住的问句）会进入 AI 路由，不再报 `command not found`。真实 Shell 命令和能匹配文件的未引用通配符仍由 Shell 执行，实际执行的命令仍保留命令记录 (#10517)
- 并发保存 AI 鉴权配置时会保留其他会话已保存的服务，已删除的用户服务不再以过期凭据继续留在运行中的进程。无效配置会安全报错，不改文件也不回显秘密；既有配置语法与显式会话选择保持不变 (#10624)
- 已保存的失败记录即使含有不安全内容或已不可用，也不再阻塞同文件中的正常记录或新的失败邀请。`cosh --ask ... --context ID` 可以使用正常且未过期的记录；结构损坏的文件与新写入的不安全记录仍会被拒绝 (#10658)
- Gateway 任务快照操作可以区分预览过期与快照服务失败，并提供更清晰的重试指引。已确认失败的切换需要重新预览并使用新的请求键；结果不确定时会提示先停止并检查恢复点。重放同一请求不会再次发起切换 (#10671)
- 增强 Bash 会话在内存压力下减少命令边界处理开销，并在压力解除后的下一次普通提交恢复命令观测。突发或持续压力仍可能延迟命令，轻量路径生效时观测会有所减少；用户提示符设置、trap 与敏感历史保护保持不变 (#10696)

## [0.30.2] - 2026-11-24

### 新增

- shell 审批卡现在会提示：终端实时输出不会脱敏，且可能留在 shell 回滚缓冲中。该提示适用于 shell 命令与各 provider 的 shell 别名，与命令的风险或暴露等级无关（包括 `printenv`）；「本回合全部允许」会就该回合的全部终端输出给出警告，即使授予同意的是首个非 shell 卡片。审批策略、只读判定、信任键、模型侧脱敏与 PTY 输出均不变 (#10518)

### 修复

- 在 ECS 上，账号尚未完成 OS Console 授权时，`cosh --ask '问题'` 会直接显示既有的开通扫码或链接，而不是在出现任何引导前先报身份错误。完成授权后，原问题会通过既有的限时等待流程继续，取消仍然可用。其他身份失败（通用内部错误、无效凭据证明、权限拒绝）不会被当作未开通；模型服务开通与额度仍是独立检查。CLI 语法、已保存的 provider 优先级与默认登录 Shell 均不变 (#10532)
- `git diff`、`git show` 等相关形式不再以低风险或中风险展示：这些命令可以执行仓库内嵌程序（`diff.external`、`diff.<driver>.textconv`、`core.fsmonitor`、`gpg.program`，以及通过 `core.sshCommand` 或凭据助手触发的部分克隆惰性拉取）。审批卡现在将其评为高风险并提示「可能执行仓库内嵌脚本」，管道与包装形式同样适用；当已有更强的主提示时（例如 `sudo git diff` 显示提权），该警告仍会出现在审批详情中 (#10368)

## [0.30.1] - 2026-11-22

### 新增

- 登录健康检查新增可选项目：内存压力、磁盘空间与 inode 用量、资源配额、异常只读文件系统、服务状态与内存耗尽（OOM）事件，以及文件系统与主机事件提示。所有新提示默认关闭或仅作诊断，默认登录输出不变，300 ms 登录预算仍然适用 (#10362)

### 修复

- 问号后仍接中文或连续问号的中文问句（如 `你还好吗?我想问问`、`什么是mutex??`）重新进入 AI 路由，不再报 `command not found`；ASCII 问句与含展开风险的命令位置仍按普通 shell 命令执行 (#10298)
- `cosh audit status` 会报告审计事件序列中的缺口（被删除、重复或乱序的记录）并声明完整性边界，让不连续的本地审计轨迹可见，而非被静默接受 (#10309)
- `web_fetch` 会拦截回环、私有、链路本地与云实例元数据地址（包括位于常见私有网段之外的元数据端点），并对每一次重定向重新校验，已批准的抓取无法再访问内部服务。它同样拒绝经系统代理转发的目标（包括公开站点），首跳与重定向都适用，因此仅能经代理出网的部署会失去这条抓取路径；对可直连的目标用 `NO_PROXY` 排除即可保留 (#10313)
- `cosh guide` 将设置流程保持在单一屏幕：选择「默认登录 shell」或「管理 AI 服务」不再闪烁终端或在 shell 回滚缓冲留下设置输出，登录入口行在每次登录保持一致，页面在终端缩放时正确重绘 (#10322)
- 模型连接静默超过 120 秒时，回合以可读的超时错误结束，不再无限等待；持续流式响应不设总时长上限，问题被保留，shell 仍可继续使用 (#10331)
- 交互会话中的大段粘贴会被缓冲并在完成时一次性显示，不再对每个分块重绘整段草稿，输入保持流畅 (#10340)
- 无法交给 shell 执行的 Bash 工具请求（如仅含换行的 heredoc）在自动批准路径上也会被拦截并给出改写提示，不再显示「已发送」回执后永久等待 (#10343)
- 在 agent 回合中离开终端会取消该回合及正在进行的模型请求，不再在后台继续运行并消耗 token (#10344)
- 长 agent 回复不再被静默截断：回复卡片按宽度渲染文本，超出显示容量时显示本地化的截断提示，而非无声丢弃尾部 (#10345)
- 已配置 provider 的鉴权失败（如 HTTP 401 或 403）会以 provider 错误结束当前回合并交还 shell 输入，不再打开会捕获输入的鉴权选择器；可运行 `/auth` 更新凭据后重新提问 (#10346)
- 配置保存被串行化并以原子方式发布，并发会话（例如一个会话切换语言时另一个会话保存）不再截断配置文件或丢失已有 AI 服务设置；文件属主与权限保持不变 (#10347)
- 超长单行命令（超过 16K 字符）不再冻结输入：在所有提交路径上都作为普通 shell 命令执行，跳过开销巨大的路由与历史扫描，内存压力下也不再删除超长的历史条目 (#10348, #10384)
- agent 后端进程在进程列表中重新显示稳定名称，`ps`、`pgrep` 查询与 OOM 统计能正确识别它们，而非一个不断变化的描述符编号 (#10349)
- 管理员可用 `/usr/libexec/cosh/login-preflight reconcile` 审查受管账户改名或删除后遗留的登录记录；加 `--yes` 才会把记录重绑到当前持有该 UID 的账户，或删除该 UID 已无账户的记录。此操作只改记录；重绑后仍需用 `cosh login restore --user CURRENT_NAME` 恢复 Bash。软件包升级与卸载检查仍会拒绝未处理的记录身份失配 (#10354)
- 内存压力下前台命令保持响应：命令边界处理不再派生辅助进程，并在会话超出内存限额时走轻量路径，命令不再停滞数十秒 (#10356)
- stdio 类型的 MCP 服务器在获得信任前不再于会话启动时自动运行，无论声明在系统还是用户配置中；HTTP 服务器沿用原有连接行为。信任绑定到确切的命令、参数、环境变量与工具集，任何改动都会重新请求信任。升级后，每个预置的 stdio 服务器需要每位用户执行一次 `/mcp trust <server>` 才能恢复自动启动 (#10359)
- recommend 模式的措辞与实际行为一致：页脚与指南说明只读检查仍可能运行、显式允许的工具会运行，而产生副作用的 shell 调用在执行前被拒绝 (#10361)
- 在默认 `auto` 批准模式下，`printenv` 不再自动运行：所有形式都走批准提示，不再把环境变量值直接打印到终端。匹配 `trusted_commands` 的请求、显式只读覆盖以及已确认的 `trust` 模式仍会自动执行 (#10365)
- 来自项目、自定义与扩展目录的技能内容以包裹边界的不受信数据形式呈现给模型，技能文件中嵌入的指令无法再冒充系统或用户指令；用户与系统技能保留其受信指导 (#10369)
- 登录健康的文件系统检查在真实主机上更准确：文件系统事件提示绑定到正确的被扫描卷，磁盘容量告警仅评估可写卷——只读或启用配额的视图保持当前状态，不再仅凭余量误告警或误恢复 (#10376, #10381)

## [0.30.0] - 2026-11-19

### 新增

- Bash 可以继续作为默认登录 Shell，Cosh 以显式可选的方式提供引导：带资源事实与 AI 邀请的限时登录健康横幅、持久化的 `cosh guide` 控制项，以及受能力开关门禁、可回退的登录 Shell 切换。在显式启动 Cosh 之前，输入与执行始终归 Bash 所有——不做自动自然语言路由、不捕获输出、不改默认 Shell；用户自有 hook 优先，RPM 不修改系统 profile 文件 (#9914)
- `cosh --help` 显示只读的 Cosh 帮助，不再转发到 Bash 帮助；双语 `cosh guide` 向导覆盖语言、AI 服务交接、引导与推荐控制、登录健康、登录 Shell 操作与入门内容，`cosh guide --plain` 提供非交互输出；保留原有 `guide on/off/status` 与会话内 `/help` (#10103)
- `cosh guide` 聚焦配置与学习：首页先展示快速指南，依次为默认登录 Shell、AI 服务、登录健康、语言与更多设置；不再打开工作 Shell，说明 `cosh --ask`、继续交互与上下文相关的 `exit`，登录变更与历史导入只确认一次且默认选中取消，长结果可分页 (#10266)
- 启动时健康与个人候选共用一个开放建议区——最多三条、编号展示、单一选中标记——取代独立的健康邀请与推荐卡片；同一份快照驱动展示、输入幽灵文本与按键绑定，健康事实只渲染一次 (#10205)
- Bash 登录健康横幅纳入统一 300ms 总预算，覆盖准备、按源采集、进程回收与输出；`cosh health banner` 默认预算由 500ms 改为 300ms，`--budget-ms` 超过 300 的值夹紧为 300，更小预算仍生效；同一 OOM 事件的建议在日志源切换等情况下保持抑制，直到出现新事件或严重程度提升 (#10271)

### 变更

- **BREAKING**：移除 `cosh-switch` 包切换命令。改用 `cosh login set/restore/status` 变更登录 Shell；受控的软件包替换、降级与卸载及账号保护仍然可用 (#9968)
- **BREAKING**：sec-core 新增可选模式，通过 `AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1` 开启，把每一条已接管的 shell 调用（含 `sudo`）送入既有审批与沙箱链路，使用安装的默认权限请求；显式阻断规则仍然生效，模式默认关闭。移除 `AGENT_SEC_COSH_SANDBOX_PERMISSIONS`，改为管理员所有的 `sandbox/permissions.json.template`；沙箱允许在工作目录、`/tmp` 与绝对路径 `$TMPDIR` 下读写，禁用 IP 网络，并保护既有 `.git` 目录 (#9954)

### 修复

- 原生 Bash 模式下，提交前用 Tab 补全或方向键编辑过的命令行重新记入 Bash 历史——成功与失败的命令一视同仁；秘密行与用户主动以空格开头的行仍然隐藏 (#10189)
- 标准 ALinux4 RPM 安装后 `cosh login set` 可用：登录生命周期能力默认开启（可用 `--without login_lifecycle` 关闭），在既有授权检查下支持当前用户或显式指定的本地用户，并接受发行版的仅执行 sudo；卸载时保护所有 Cosh 入口路径，安装不改变任何账号当前的登录 Shell (#10001)
- 含 glob 字符的中文句子（如 `列出所有 *.log 文件`）进入 AI 路由，不再报 `command not found`；命令位置等会触发 shell 展开的写法（如 `~/run.sh`）仍按普通 shell 命令执行 (#9588)
- `git grep` 不再自动执行：带 `--no-index` 或在仓库外且 Git 开启回退时，它可能读取任意文件系统路径，因此改为走正常审批策略；`git status` 与 `git ls-files` 仍自动执行 (#10264)
- 大量命令输出下键盘回显保持流畅：不含控制序列的输出走终端输出解析器的快速路径，负载下回显延迟约降低一个数量级，输出字节不变 (#10275)
- 净化后的界面文本不再携带超链接目标、窗口标题等终端元数据；可见的超链接文字保留，显示宽度计算正确 (#9579)
- 多行 Bash 命令在 shell 交接处被阻断时，agent 收到具体原因与改写提示——用 `;` 或 `&&` 合并为单行，或把多行代码放进单引号参数——而不是固定拒绝文案，首次重试即可自我纠正 (#10177)
- 欢迎卡片与健康卡片宽度统一，并以终端实际列数封顶；ECS 启动提示「直接提问，开始 AI 问答」，不再暗示必须先配置模型；区分已关闭自动访问与未配置，并给出可操作的权限错误指引；审批、信任与隐私文案修正，宿主自有的命令反馈跟随 Shell 语言 (#9977)
- 在 `cosh guide` 中管理 AI 服务改为有限任务，自动返回向导，不再打开需要输入 `exit` 的完整 Cosh Shell；返回一律回到打开设置的页面，简单设置保存后留在原页，破坏性动作先确认 (#10219)
- 免配置的 ECS 主机上，`cosh guide` 显示「免配置自动接入，可直接提问」，默认选中开始提问、管理 AI 服务次之，不再把用户引向手动配置；打开向导不做身份探测或模型请求 (#10173)
- 采集不完整时，健康报告显示中性的「部分检查未完成」，不再以绿色表示已检查项无异常；可用的负载、内存与磁盘数值仍然可见，窄终端下状态也只出现一次 (#9998)
- 健康证据更准确：同一 OOM 事件在不同 systemd 版本下只计一次；内核日志过大不再导致整项检查失败——读取有界且已确认记录保留；小型非关键文件系统需达到 85% 使用率且剩余不足 2 GiB 才判为严重 (#9999)
- 失败上下文采集让位于用户 prompt 配置：引导自有的 prompt 项被替换时停止记录，保留原始退出状态，无法安全清理时不留下生效的 trap (#10000)
- 向导的默认登录 Shell 页只提供当前状态下有效的操作——已恢复 Bash 的账号不再看到恢复，冲突状态提供重读，其他用户展示管理员命令 `cosh login status|set|restore --user USER`；重读失败如实报告失败而非声称成功，消息跟随主机语言 (#10178, #10188)
- 启动与登录健康横幅在交互与登录两条路径上都恰好上下各空一行；Cosh AI 邀请使用与 Bash 邀请相同的青色 `┃ Cosh AI` 品牌行；纯文本与 NO_COLOR 输出不变 (#10182, #10194)

## [0.29.1] - 2026-11-12

### 变更

- **BREAKING**：`cosh-cli checkpoint create` 不再接受 `--pin`。该参数此前会把快照标记为 pinned，而 pinned 快照不会被守护进程按数量与时限的自动清理删除；现在创建的每个快照都不再 pinned，会被自动清理删除。依赖原有保留行为的脚本需去掉该参数，继续传入会因参数解析失败报错 (#9897)

### 修复

- 自动 ECS 模型访问始终请求 `auto` 模型，不再沿用项目、用户、环境变量、CLI 或已恢复会话中的模型选择；身份访问生效期间拒绝切换到非 `auto` 模型；离开某个项目后，也不会再把该项目的模型选择留在已保存的用户配置里 (#9885)
- 一轮对话没有助手文本时只显示完成状态，不再把字面的 `completed` 当作假回复展示，一次性与交互式 headless 输出都是如此 (#9118)
- 英文界面下「本次会话关闭自动访问」与「取消」现在有各自独立的确认文案，模型服务配置错误也会按所选 Shell 语言显示，而不是一律显示英文 (#9871)

## [0.29.0] - 2026-11-08

### 新增

- 阿里云 ECS 实例无需 `/auth` 即可直接提问：符合条件的请求自动使用 OS 控制台模型访问，默认模型为 `qwen3.7-plus`，已配置的 provider 保持生效；`/auth` 新增身份入口，可切回已保存身份或其他 provider；按 `n` 可对本次或后续会话关闭自动访问，按 `Esc` 可取消激活等待且不重放问题 (#9449)
- `skills.system_paths` 可按 System 优先级登记额外的 Skill 目录，独立于 cosh 安装包提供的 Skill 集合无需自定义安装前缀即可被发现 (#9460)

### 变更

- **BREAKING**：`make install` 默认安装到共享的 `anolisa` 命名空间，把 Skill 与扩展放到 `/usr/local/share/anolisa`，与 RPM 和 ANOLISA 安装器保持一致；使用 `AWPRJ=` 可保留此前的独立布局，`make layout` 会打印解析后的目录 (#9462)
- Cosh 现在能发现安装在自定义前缀或自定义 XDG 数据目录下的 Skill 与扩展；RPM 与 ANOLISA 安装器会记录实际使用的目录，运行时可据此查找 (#9460)
- 根目录直接包含 `SKILL.md` 的目录会作为单个 Skill 加载，其参考文档不再被误判为独立 Skill (#9460)
- `COSH_HOME` 可重定位用户扩展目录与状态目录，状态目录仍以 `COSH_STATES_DIR` 优先 (#9352)
- 通过 ANOLISA 安装器安装时要求 ANOLISA 0.3.21 或更高版本，组件发现数据由该版本提供 (#9351)

### 修复

- `cosh-cli checkpoint status` 会列出变更检测未运行的工作区，并报告共享监听器丢弃的变更事件数量，负载过高导致变更悄悄停止记录的工作区不再无感知 (#7592)

## [0.28.1] - 2026-11-03

### 变更

- 可通过组件 Makefile 安装已构建的程序与随附工作流 Skill。

## [0.28.0] — 2026-10-25

### 新增
- 持久化会话数据现在受单用户预算约束（覆盖所有配置根目录，上限 100 MiB / 7 天）：最旧的合格会话会被自动清理，活跃会话持有租约不受影响，损坏或不兼容的数据绝不会被删除 (#7157)
- 新增 `/bug <description>` 命令，基于运行时快照白名单（版本、provider/模型、会话 ID、操作系统、shell 身份、安装包类型）生成预填好的 ANOLISA GitHub issue，打印 URL 供检查，并在图形化 Linux 或 macOS 上尽力自动打开；打开或点击链接时，预填字段会随表单加载发送到 GitHub，issue 只有在用户提交表单后才会创建 (#7258)
- 独立 SLS 遥测通过新增的 `os.distro` 字段上报操作系统发行版（如 `alinux 23`、`ubuntu 24.04`），环境维度统计与 anolisa 统一上报器保持一致 (#8565)

### 修复
- 检出到本地的工作区项目不再能削弱 agent 安全设置：agent core 会忽略项目级 config hook、`approval_mode` 与 `allowed_tools`；系统/用户级设置以及 shell 侧项目 hook（走独立的内容授权流程）保持不变 (#7244)
- Shell 命令信任现在绑定到审批时命令的精确字节：仅在空白、引号或换行上有差异的命令变体需要各自单独审批，不再静默共享同一信任；执行结果未知的命令（失败、被中断、超时）会失去信任状态，重新执行时再次询问；结构化 `{"cmd": ...}` 请求也无法再借用已配置纯文本命令的审批键 (#6787, #6788)
- 项目 Shell hook 授权现在绑定到被审核文件的精确内容：授权记录带有内容摘要，hook 文件内容变更后需重新授权才能再次运行，旧版无版本号格式的授权记录需一次性重新授权；hook 加载设有上限（每项目 64 项 / 4 MiB，超限的 hook 目录整体拒绝加载），provider 拥有的请求字段不再能被覆盖 (#7158)
- `COSH_SHELL_AI=off` 现在能阻断所有仍可能发起 agent 请求的路径：提示洞察不再渲染、自动启动或接受确认，hook 咨询审批与 `/hint <id> analyze` 也不再派发请求；本地 shell 建议保持可用 (#6892, #7256)
- 带引号的敏感信息片段——包括裸 access key 与 PEM 私钥——现在会从持久化及恢复的对话、以及 shell provider 证据中脱敏，扩展了既有的 Cookie/token 规则 (#7396)
- checkpoint 命令不再根据不可信的响应长度前缀预分配内存（此前一个恶意 daemon 仅凭长度前缀就能迫使客户端预留 64 MiB）；内存改为随实际数据到达逐步增长 (#7102)
- 手动配置的 AK/SK + security-token 凭据在 token 过期时不再被静默替换为 ECS 实例角色；只有配置为 ECS RAM Role 的 provider 才会从实例元数据刷新凭据 (#6591)
- 修复存量 aliyun provider 在已存储 `base_url` 为空时重新认证陷入 `invalid base_url` 错误循环的问题：空值按未设置处理，回退使用模板内置端点 (#8505)
- `[logging] level` 现在对 agent core 与 shell 同时生效（此前 shell 只读取 `[ui] log_level`）；旧键保留为回退选项，用户指南补充了完整的解析顺序说明 (#8529)
- 诊断日志文件现在严格遵守单用户预算（3 天 / 20 MiB），core 与 shell 并发写入时同样生效；硬链接或外部归档的日志副本绝不会被截断 (#7159)
- 修复系统 profile 自带 `command_not_found_handle` 的发行版（如安装了 command-not-found 的 Ubuntu/Debian）上，登录会话中输入的自然语言提示被当作缺失命令执行并报 `command not found`、而不再路由给 agent 的问题；用户自己登录文件中定义的处理器保持运行并继续被委托 (#6999)
- 在 enhanced-native 会话中关闭 routing 后，无论直接键入、历史召回还是光标编辑，`/mode routing assisted` 都能在本地恢复辅助路由，不再漏给 Bash 当作命令执行 (#7350)
- 延迟到达的超时通知现在以恢复可编辑 shell 行收尾，不再把光标留在空行上；恢复空闲原生提示符也不再吞掉失败命令洞察 (#7489)
- 审批卡片在替换时不再泄漏状态：每张新卡片的 composer 选择会重置，捕获的命令输出保持同步；审批展示在本版本继续内联渲染在 shell 中 (#7333, #8042)
- shell 事件缓冲区上游收缩或重建时，审计日志保持 exactly-once 语义：已记录的事件不会重复落盘，并以一个类型化的 `audit.truncated` 标记记录缺口 (#2408)
- checkpoint diff 预览正确保留转义及含空格的文件名，不再因被忽略元数据中的非 UTF-8 字节而拒绝合法 diff；不支持的文件名编码现在 fail-closed，返回明确的不可重试错误，而不是破坏 diff 摘要 (#3558)
- btrfs 文件系统用量超过安全阈值时，checkpoint 创建与回滚会被拒绝并返回明确可重试的提示；删除能力保持可用，仍可清理释放空间 (#7888)
- 无 `openat2` 的 Linux 内核（如 4.19 时代服务器）上，旧式 headless 会话现在可以启动：工作区文件工具被禁用并给出警告，模型会被告知在既有审批策略下改用 `cat` 等 shell 命令，而不是后端在首次回复前直接退出 (#8769)
- 在 Ctrl-C（SIGINT）处理器注册失败的受限环境中，agent core 不再启动即退出：只警告一次并继续运行，Ctrl-C 仍可通过内核默认行为终止进程 (#2648)
- RPM 卸载或替换时若事务被中断，不再遗留 `/etc/shells` 临时文件；`/etc/shells` 重写操作遇到不安全的符号链接目标时直接拒绝，而不是跟随链接 (#6581)

## [0.27.0] — 2026-10-11

### 新增
- 受管理安装现在会在安全的空闲提示符显示可用更新通知及匹配的更新命令；未受管理的二进制保持静默 (#3465)
- SLS telemetry 现在可识别仅支持 IMDSv2 的实例并使用其地域端点，同时保持与旧版 metadata service 的兼容 (#3406)

### 修复
- 新登录会话仅在 Enhanced runtime 尚未产生副作用时启动原生 shell 回退，既避免用户无法登录，也不会创建重复的登录会话 (#3395)

## [0.26.0] — 2026-09-23

### 新增
- Enhanced Bash 宿主启动的登录会话在 Bash 4+ 上具备真实 login 身份：`shopt -q login_shell` 返回 yes、`$0` 为 `-bash`，并读取 `/etc/profile` 与 `~/.bash_profile`，与原生 `bash -l` 登录一致；设置 `shell.login_identity = false` 可回退旧行为，Bash 3.2 或能力探测失败时也会自动回退 (#3358)
- cosh-ng 现可在 Intel Mac 上安装：raw 后端新增 macOS x86_64 预编译产物（最低支持 macOS 11.0），公开安装脚本可识别 Intel Mac，不再直接报错或回退到 ARM 包 (#3448, #3449)
- `cosh-cli checkpoint recover` 现在支持在原始工作区路径已不存在的情况下恢复被中断的初始化，恢复提示通过 `meta.warning` 返回 (#3356)

### 变更
- 诊断日志默认级别由 `warn` 调整为 `info`：`~/.copilot-shell/logs/cosh-{shell,core}.log.<date>` 默认记录 shell/core 启动、core 派生与错误收敛点等此前仅在界面中可见的事件；显式设置的 `COSH_LOG`、`RUST_LOG` 或 `[logging] level` 依然优先生效，`debug: true` 会把有效级别提升到 `debug` (#3331)

### 修复
- 修复 auto 模式下经 rtk 包装的只读命令（如 `find /tmp -name '*x*' 2>/dev/null` 被包装为 `env TOKENLESS_* /usr/bin/rtk …`）被误判为需要审批的问题：判定时剥离包装层、执行时仍使用包装形式以保留 RTK 输出压缩，行为出现偏差时回到审批卡片 (#3436)
- 修复在空工作区创建 `checkpoint = on` 任务并对接旧版 daemon 时失败却没有任何说明的问题：现在会说明未生成快照的原因，并给出升级 ws-ckpt、添加文件后重新提交或改用 `checkpoint = off` 的明确指引 (#3437)
- 修复切换任务快照成功后新启动的 Core 与 Codex 任务仍使用旧工作区视图、需要重启 Gateway 的问题：现在刷新后的工作区立即生效，刷新失败时新启动按 fail-closed 拒绝执行 (#3438)

## [0.25.0] — 2026-09-20

### 新增
- 托管任务（Managed Tasks）现已贯通端到端流程：通过引导式 `/task` 表单提交持久化的 Core 或 Codex 任务、选择 checkpoint 策略、断线重连后查看进度，并经由 Gateway 受控的恢复流程安全地预览、对比与切换任务自有快照 (#2911)
- `/agent` 内新增 slash 命令发现：在 Composer 中输入 `/` 可按前缀过滤候选命令、上下浏览并 Tab 补全，提交的命令经由既有处理器执行并保留确认卡片 (#3224)
- Provider 首次配置现已自动化：根据模板类型与已有配置推导出无冲突的默认名称；ECS RAM Role 凭据通过有界、可取消的探测自动检测并提交，无需人工确认 (#3298)
- 仅将 stderr 抑制到 /dev/null 的只读命令（如 `find /tmp -name '*x*' 2>/dev/null`）在 auto 模式下不再需要审批 (#3208)

### 变更
- 已声明的 `[[hooks.PreToolUse]]` 配置 Hook 现在默认生效，不再需要设置 `hooks.enabled`；显式禁用的 Hook 会给出警告并在扩展注册前移除；Hook 空输出仍默认阻断工具调用 (#3330)
- Enhanced 会话默认不再在提示符上方打印所有权状态行（`◇`/`◌`），保持 shell 原生提示符外观；如需恢复可设置 `shell.status_symbols = true` 或 `COSH_SHELL_STATUS_SYMBOLS=1`。开启后符号单独占一行发布，窄终端编辑不再丢失 CJK 字符或光标错位 (#3345, #3254)

### 修复
- 修复指向 /proc、/dev、/sys 的字面路径穿越拼写（如 /../proc/version）可绕过 readonly 安全检查的问题：路径先做词法归一化再匹配拦截清单，合法路径不受影响 (#2708)
- 修复带引号的 /dev/null 重定向目标（如 2>"/dev/null"）被误分类为文件写入、导致审批卡片理由显示错误的问题：现在按空重定向分类，与无引号形式行为一致 (#2710)
- SysOM 端点解析现在优先选择可达的 VPC 内代理，无公网出口的 ECS 实例因此可以访问 SysOM；通过 `COSH_SYSOM_ENDPOINT` 或 `sysom_endpoint` 配置的显式覆盖保留系统代理 (#3188)
- 修复名称中仅包含 `HOOK:` 子串的中风险工具请求被误分类为 Hook 请求的问题：审批卡片现在提供标准操作而非 Hook 操作集 (#3248)
- 修复 token-plan 网关在模型查询路由返回 HTTP 400 时，有效凭据无法通过 `/auth` 保存的问题；仅提供模型列表的 provider 仍按原路径拒绝无法验证的凭据 (#3276)
- 修复 zh-CN `/help` 面板两处文案：Registry 分组标题已汉化，`/agent` 摘要措辞更正；en-US 输出不变 (#3363)
- 修复 RPM 安装/擦除脚本对 `/etc/shells` 的管理不安全问题：`cosh-ng` 与 `copilot-shell` 互换（yum swap）时不再丢失替代方仍需要的登录 shell 注册行；更新改为原子操作并保留文件元数据；安装期失败不再静默 (#3367)

## [0.24.1] — 2026-09-09

### 修复
- 修复 TLS 库切换后 agentsight 通过字节码匹配采集 LLM token 在 Rust 编译器升级后静默失效的问题：cosh-core 现导出命名探针符号，agentsight 按符号名挂载，编译器升级不再导致采集中断 (#3156)

## [0.24.0] — 2026-09-08

### 新增
- 在 Enhanced Assisted Zsh 会话中，含斜杠、空格前缀以及汉字开头的路径提示现在会路由到 Agent，而不再漏给 Zsh 行编辑器；普通 shell 输入在路由判定完成后会原样返回 Zsh (#3004)
- Tab 键会在处理后续输入之前交还给 Zsh 行编辑器，自定义 Tab 组件因此可以正常工作；保留的输入会自动重放而无需再按一次键，用户的 trap、按键绑定、历史记录与提示符状态都得到保留 (#3004)
- 默认 Bash Cosh 会话现在会加载登录配置新增的 PATH 目录，因此通过登录配置安装的命令在新终端中即可使用；设置 `COSH_SHELL_BOOTSTRAP_PATH=0` 可关闭此启动检查 (#3050)

### 修复
- 修复使用花括号形式的 shell 参数替换（如 `${parameter#pattern}`）拼接 Cookie 头时可能绕过敏感信息拦截的问题：这类内容不会写入原生 shell 历史；遇到嵌套语法歧义时，整条命令都会脱敏 (#3004)
- 修复名称中带斜杠的 Zsh 函数或别名被误判为不存在的文件路径、因而被路由给 Agent 的问题：这类命令现在仍由 shell 原生执行 (#3058)

## [0.23.0] — 2026-09-02

### 新增
- `/hooks` 面板现在逐条列出每个 Shell Hook 的 ID、来源与信任状态，与 Agent Hook 的展示方式保持一致 (#2999)

### 变更
- cosh-ng 不再依赖系统 OpenSSL 运行时：HTTPS 改用纯 Rust TLS 栈并继续信任宿主机系统证书库，Linux 安装不再需要 openssl-libs / openssl1.1 系统包，macOS 源码构建也不再要求 OpenSSL 头文件 (#3030)

### 修复
- 秘密脱敏现在按词边界识别：`sk-hynix`、`npm_package_version` 等普通文本在本地证据中保持可见，而紧邻 CJK 文本的短凭据以及结构化的 Cookie/Bearer/JWT 形态，无论经由哪种 shell 或入口路径产生，都会被一致地排除出原生历史并在日志中脱敏 (#2996)

## [0.22.3] — 2026-08-31

### 修复
- 修复损坏或未闭合的终端控制序列导致后续输出无法显示、命令边界识别中断的问题：超出上限的片段会被丢弃，解析会在下一个有效标记处自动恢复 (#2967)
- 修复预编译 cosh-ng 包在 Ubuntu 24.04 等较新发行版上安装失败的问题：预编译产物改为内置 OpenSSL，不再依赖这些系统已不再提供的 OpenSSL 1.1 运行时库 (#2982)
- 因隐私保护而未写入 Bash 历史的自然语言提示词，现在召回并重新提交时原样保留输入内容，不会被误交给 shell 执行，也不会在召回过程中丢失；换行的提示行不再在下一个提示符处留下残留内容 (#2983)
- 修复成功命令之后紧接着输入未知命令时丢失失败洞察的问题：命令未找到事件现在会正确关联到当前输入，诊断信息照常展示 (#2983)
- 修复提示符重绘后辅助标记重复或缺失的问题：代理交互、取消操作或终端宽度变化引起的重绘，每个提示符行现在都恰好保留一个辅助标记 (#2983)

## [0.22.2] — 2026-08-28

### 修复
- 经审批并交接给原生 shell 执行的 Bash 工具命令，现在在终端中显示审批通过的命令本身，而不再显示内部包装行，在 Bash 4.4 的逐段重绘终端上同样如此；命令执行、审批、历史与退出状态保持不变 (#2949)
- 直接输入、上箭头召回或在窄终端上输入的 slash 命令，现在重新在结果面板前恰好显示一次；内部哨兵行依然不会出现在终端输出、历史与日志中，敏感的 slash 输入也不再被展开进 Bash xtrace 输出 (#2955)
- 包含文件路径、被路由给 Agent 的自然语言提示词会以请求通知的形式保持可见，即使模型的第一个响应事件是工具调用，原始请求也不会从屏幕上消失；敏感输入将作为整字段脱敏 (#2953)
- 外部中断信号发送给 shell 进程时，父终端不再停留在 raw 模式：终端设置会被恢复，调用方仍能观察到原有的信号退出状态 (#2968)

## [0.22.1] — 2026-08-28

### 修复
- 原生 Bash 中执行精确 slash 命令后，终端不再显示内部的 `builtin true __cosh_slash_guard__` 哨兵行，开启 `set -v` 详细回显时同样如此；slash 路由、命令执行与历史召回行为保持不变 (#2943)
- 与运行中命令同批粘贴或管道输入的内容不再被误路由：此类批次中的 slash 样式行逐字节送达 shell，不再被拦截为 slash 命令，脚本化流水线保持正常 (#2938)
- 目录名包含控制字符时，命令追踪与工作目录上报依然正常，不再丢失 shell 事件 (#2938)
- 携带提示词参数的 headless 单次运行在审批请求无人应答时不再挂起数小时：请求 30 秒后超时，进程以明确的超时错误与非零退出码退出 (#2941)

## [0.22.0] — 2026-08-27

### 新功能
- Enhanced Assisted 模式不再依赖全局 Bash DEBUG trap 和强制追踪选项；用户自定义 trap、shell 选项与 prompt hook 得以保留，slash 命令交接保持正常交互式 shell 语义 (#2832)
- 自动发现包管理根目录之外（如 `/usr/local/share/anolisa/extensions`）安装的系统扩展，raw 安装的 sec-core 与 tokenless 扩展无需单独启用即可加载；存在冲突的重复系统安装保持禁用，除非已持久化明确的来源选择 (#2909)

### 修复
- 开启 xtrace 时，cosh 内部 hook 活动不再出现在追踪输出中，动态标记、工作目录与环境数据不会外泄；用户命令与用户自定义 hook 的追踪输出保持不变 (#2914)
- 修复含斜杠的汉字提示词（如 `打开./missing/SKILL.md`）被当作 shell 路径执行而失败的问题，恢复 AI 路由；Agent 现在收到提示时刻的正确工作目录，`cd` 之后同样准确 (#2918)
- 交互 shell 中输入的 slash 命令现在会写入 Bash 历史，上箭头可正确召回最近输入的 slash 命令，而非更早的命令 (#2917)

## [0.21.1] — 2026-08-26

### 修复
- 修复 `/skills list`、`/hooks`、`/extensions` 等 registry 类 slash 命令在尚未运行任何 Agent 回合、且进程工作目录与 shell 当前目录不一致（如启动后执行 `cd` 或守护进程式启动）时无法发现项目级资源的问题 (#2686)
- 修复输出量巨大的 shell 命令耗尽内存的问题：输出上限为 32 MB，超限命令会被自动终止，Agent 收到截断提示与开头输出而非裸错误；hook 输出超限时相关命令保持拦截（安全侧处理），hook 的决策不会被静默忽略 (#2880)
- 修复 systemd 255 主机上 Gateway 任务无法启动的问题：打包服务的一项安全加固设置与该 systemd 版本不兼容，导致服务在启动阶段即失败；工作区隔离保持不变——任务文件仍限制在工作区内、主机文件保持只读、守护状态仍为服务私有 (#2843)

## [0.21.0] — 2026-08-25

### 新功能
- 新增 Native shell 集成模式（`shell.integration = "native"`）实现无 Hook 启动，以及可通过 `Shift+Tab` 切换的 Enhanced Shell-only 模式；Enhanced Assisted 仍为默认，并通过提示符前缀显示输入归属。同时，slash 命令、工具调用、权限请求和系统通知现在使用不同的 `/`、`*`、`!`、`·` 卡片前缀，输出归属一目了然 (#2759)

## [0.20.0] — 2026-08-24

### 新功能
- 在未安装 anolisa 统一上报器时，cosh-ng 可直接向 SLS 上报匿名运行遥测，不收集用户输入、代码或对话内容；可通过创建 `~/.copilot-shell/telemetry_disabled`（单用户）或 `/etc/anolisa/.telemetry_disabled`（全系统）随时关闭遥测 (#2715)
- 将本地 Gateway 任务 profile 绑定到封闭的 `task-only-v1` manifest，使 Core/Gateway 版本不匹配在任务输入或副作用产生前即被拒绝 (#2728)

### 修复
- 修复 `/usr/bin/cosh raw <adapter>` 因透明分类器将 `raw` 子命令误交给 bash 而以 exit 127 退出的问题，恢复 TUI 启动 (#2743)
- 修复含简单参数引用（如 `$HOME`）的汉字引导自然语言提示被漏过 NL 拦截落入 shell 的问题，同时保持可执行 shell 结构原生不被拦截 (#2746)
- 修复 bash 4.2.x 上首条命令后 DEBUG trap 永久丢失导致命令审计标记停止输出的问题 (#2757)

## [0.19.0] — 2026-08-21

### 新功能
- 新增本地 gateway 控制平面，支持持久化 Task 调度、运行时租约与崩溃恢复，可通过 `cosh agent task ...` 命令使用 (#2603)
- 新增直接 ACP 入口命令 `cosh agent doctor` 与 `cosh agent run`，可在交互式 Shell 之外验证并驱动本地安装的 ACP adapter；权限流程为 once-only，仅在本地控制终端提示，并将脱敏证据记录到私有本地状态目录 (#2603)

### 修复
- awk 程序中 `system()` 调用前存在空格或行续符时也能被正确检测 (#2655)
- 缺失的 precmd 状态标记现在映射为 -1，不再伪造为退出码 0，保证中断或伪造标记下的账本完整性 (#2709)

## [0.18.0] — 2026-08-20

### 新功能
- 长时间交互式会话的 transcript 内存工作窗口现在有界，终端输出仍会完整写入会话 spool 文件，从而抑制内存无限增长 (#2682)
- 支持需要任务增强的 MCP 长程工具调用，任务失败或超时时返回可操作的错误信息 (#2645)

### 变更
- **BREAKING**：`/usr/bin/cosh` 现在将非 TUI 调用直接透传给配置的 shell；在交互式终端外执行 `cosh --version`、`cosh --help` 或 `cosh <脚本>` 时行为与 shell 一致，不再进入 cosh TUI (#2625)

### 修复
- 在 cosh-core 驱动的 trust 审批模式下，被 hook 拦截的 shell 命令不再通过 staging grace 窗口实际执行 (#2125)
- 外部组件已预先记录初始审批请求时，cosh-shell 现在能正确记录对应的审批决议 (#2402)
- 同一批次中某个请求被拒绝后，审批被 hook 重写的 shell 命令不再报错 "could not route this approval" (#2667)
- 当待处理的 turn extension 被新活动取代时，审计日志现在会补录对应的取消决议，避免留下未配对的请求条目 (#2695)

## [0.17.2] — 2026-08-19

### 修复
- 将 `run_command` 输出上限设为 32 MB，防止 `dd if=/dev/zero`、`yes` 等失控命令导致进程被 OOM 杀死；超出上限时杀死进程组并返回 `OutputTooLarge` 错误，而非无限增长 (#2405)
- 使 RPM `%post` 的 /etc/shells 注册幂等（先规范化并探测再追加），并新增 `%preun` 脚本：当用户仍以 `/usr/bin/cosh` 为登录 shell 时擦除操作失败关闭，防止 `rpm -e cosh-ng` 后遗留悬空 shell (#2599)

## [0.17.1] — 2026-08-18

### 修复
- 通过事件驱动改造 raw relay 与 SIGINT 路径，将交互回显延迟从 p50 20 毫秒降至亚毫秒级，并消除长时间会话的高频空闲 CPU 轮询 (#2622)
- 在 best-effort 审计存储写入失败时，仍保持已允许命令正常执行 (#2631)
- 允许已审批流水线中的单引号参数包含换行，例如多行 jq 或 awk 脚本 (#2638)

## [0.17.0] — 2026-08-17

### 新功能
- 当 hook id 同时存在于 shell 层与 agent 层时，`/hooks enable|disable <id>` 弹出交互式消歧面板，可选择切换 Shell hook、Agent hook 或两者 (#2400)

### 变更
- 空闲轮询时跳过冗余的历史事件处理，长时间运行的交互会话不再在空闲时重复执行与历史事件规模相当的工作 (#2546)

### 修复
- 修复 hook 输出显式 `"decision": null` 被当作透传的问题：现视为无效 hook 输出并默认拦截对应工具调用；若 hook 配置 `fail_open = true` 则放行但记录 `hook_failure` 通知；输出 `{}` 仍为合法透传 (#2529)
- 修复 dnf 系统上 `cosh pkg install/remove --dry-run` 将可安装/可移除软件包的成功模拟误报为后端错误的问题 (#2605)

## [0.16.1] — 2026-08-14

### 修复
- 优化 CJK（中日韩）文本换行，充分利用终端行宽并保持标点与相邻文字相连 (#2446)
- 在保存 `/auth` 认证配置前先验证凭据、端点和模型，失败时保持认证面板打开并定位到问题字段 (#2458)
- 允许扩展 hook 在成功但无输出时通过，避免空输出被错误拒绝 (#2506)

## [0.16.0] — 2026-08-13

### 新功能
- 新增 raw packaging 接口，支持确定性归档构建、跨平台二进制验证和可移植 macOS launcher (#2411)

### 变更
- 收敛 cosh-core 与 cosh-shell 运行时路径，统一 Claude 和 Qwen provider driver，新增显式 shell/core protocol v1 协商与旧版回退 (#2403)
- 移除已废弃的 `/draft` 斜杠命令别名，统一使用 `/agent` (#2441)

### 修复
- 使用单调时钟计算 input-wait 超时，避免时钟偏移导致卡顿 (#2176)
- 修复 panel-family hint card 渲染问题 (#2196)
- 按 SSE 规范解码事件，对格式错误的输入立即报错 (#2209)
- 在 core 中约束并保护敏感文件写入 (#2211, #2378)
- 在 core 和 shell 中透传原始 prompt 文本，不做归一化 (#2256)
- 修复 Enter 键触发 review marker 的问题 (#2274)
- 收窄交互式取消检测范围，并在关联拦截后配对 ledger 完成 (#2352, #2353)
- drop 时向 stdout 发送 raw-mode 禁用指令，防止终端状态泄漏 (#2357)
- 加固 core 和 shell 中的 hooks (#2359)
- 避免使用可预测的临时文件路径 (#2361)
- 在行截断分支中强制字节上限 (#2370)
- 列出所有斜杠提示匹配项，而非仅返回首个 (#2410)
- 将缺失的失败退出码映射为 -1 哨兵值，保证错误报告一致性 (#2412)
- 在 core 中暴露 runtime context，确保状态访问一致 (#2428)

## [0.15.0] — 2026-08-09

### 修复
- 恢复 shell 中 inline hint 之后的提示光标 (#2172)
- 支持 ID_LIKE 回退用于 OS 发行版检测 (#2200)
- 在 `/help` 输出中列出 hook 命令 (#2208)
- 跳过服务生命周期操作的审计日志 (#2213)
- 支持 core 中的 macOS 特定文件读取 (#2220)
- 序列化 handoff 状态以防止竞态条件 (#2226)
- 归一化 apt search glob 模式 (#2227)
- 在 core 中恢复 compaction 后的上下文预算 (#2244)
- 在 shell 中去重 hook 通知 (#2259)

## [0.14.0] — 2026-08-04

### 新功能
- `/status`、`/about` 和 `/stats` 斜杠命令用于运行时自省 (#1778)
- `/mcp` 斜杠命令用于 MCP server 管理 (#1949)
- `/session list --all` 枚举跨 workspace 的会话 (#2139)
- DashScope prompt cache 支持，降低 token 成本 (#2046)
- `cached_tokens` 可观测性，用于缓存命中诊断 (#2075)
- OpenAI provider 中按模型动态设置 `max_tokens` (#2165)
- 在 MCP client 初始化时声明 `roots` 能力 (#2007)
- core 中的 hook 工具和环境支持 (#1894)
- 在 core 和 shell 中呈现工具参数状态并限制重试次数 (#1925)
- shell 中自动执行完全只读的复合命令 (#1959)
- 在 core 和 shell 中扩展有上限的回合运行 (#2035)
- 改进 core 和 shell 的认证菜单 (#2062)
- 在 shell 中限制 agent handoff 的输入等待 (#2168)

### 变更
- shell 中终端无关的多行 prompt 输入 (#1947)

### 修复
- Shell handoff 和 hooks：保留 LLM 输入、丢弃过期 handoff 文本、在 provider 会话内恢复 handoff 回退、脱敏 handoff 证据、通过一次性 claim token 关闭秘密脱敏的 handoff、收敛 Han NL 输入归属、将敏感 NL 路由到 agent、并为 send-to-shell 运行 project hooks (#1955, #2010, #2055, #2074, #2130, #2137, #2151, #2154)
- 审批生命周期：通过 lifecycle ledger 和兜底超时保证终态、重置 auth 输入、在 trust 模式下呈现 sandbox-bypass 审批、并拒绝零空闲超时 (#1934, #1939, #1968, #2116)
- 认证流程：ESC 时回退 `/auth`、在 `/help` 中列出 `/auth`、并在无认证启动时提示 `/auth` (#1891, #1906, #2166)
- 斜杠命令和 prompt 输入：防止拦截时斜杠回显重复、Up 键召回斜杠命令、拦截含斜杠的 NL prompt、支持 NL prompt 中的软换行、保持 card submit 的 type-ahead、归一化 CSI-u 退格、并按路由键 ghost 归属 (#1868, #1899, #1911, #1922, #1942, #1993, #2167)
- Shell 渲染：阻止 extdebug 泄漏到 prompt hooks、高亮代码块语法、用用户语言回复、精简技能列表、并禁用隐式分页 (#1849, #1904, #1910, #1921, #1998)
- 命令风险和安全：评估所有复合命令段的风险、门控不可恢复的系统控制命令、并分类解释器风险 (#1905, #2081, #2119)
- 文件 IO 加固：拒绝占位写入、使文件写入原子化、限制并约束读取工具、在 drop-write 前恢复阻塞、并将 fd-dup 重定向视为非写入 (#1918, #2069, #2120, #2121, #2124, #2127)
- Shell 恢复和漂移：防止恢复风暴并使用 zsh preexec `$3` 处理漂移 (#2072, #2073)
- 审计日志：展示 hook 上下文 (#2082)
- Core 运行时：保留工具参数、对齐 compaction、展示真实 session prompt、emit 错误时 fail closed、并使截断 UTF-8 安全 (#1844, #1847, #2003, #2005, #2118)
- 类型、wire 和打包：修复 wire 错误、移除跨 workspace dev-dep、对齐 RPM 身份、对齐 bundle 健康检查、并在 skill tool 中添加 base-dir 提示 (#1514, #1933, #1937, #1984, #2140)

## [0.13.0] — 2026-07-26

### 新功能
- 通过 `/session`、`/resume` 和 `--resume` 启动选项实现交互式会话恢复 (#1546, #1592)
- 带 schema 版本控制和旧会话迁移的 workspace 级会话持久化 (#1546, #1592)
- MCP 工具支持，用于扩展 agent 能力 (#1530)
- 上下文相关的 shell insight 交互 (#1537)
- 跨 core 和 shell 层的秘密脱敏 (#1555)
- 通过 `cosh doctor` 导出诊断 bundle (#1576, #1597)
- core 和 shell 中的扩展平台 (#1583)
- 个性化 prompt 推荐 (#1606)
- 会话压缩以管理持久化增长 (#1668)
- PostToolUse 响应替换和 hook 适配 (#1669)
- 启动建议门控 (#1671)
- 跨 core 和 shell 的审计日志 (#1679)
- 通过斜杠命令改进和 SysOM `/auth` 快捷方式改善会话体验 (#1726, #1813)
- 将未解析的自然语言输入路由到 Agent (#1742)
- ESC 取消活跃的 agent 运行 (#1761)
- 回合级批量审批同意 (#1825)

### 变更
- 回退持久化的凭据加密 (#1748)
- 对齐任务 scope 文档 (#1445)
- 稳定 core 和 shell 测试门控 (#1699)
- 加速 raw CLI 测试和 fake stream 节奏 (#1797)
- 将 cosh-shell 测试基线跟踪至 2469 (#1827)

### 修复
- 会话命令解析、信号退出、斜杠参数处理和 prompt ghost ESC (#1632, #1634, #1636, #1663, #1724, #1843)
- Agent 提问交互、建议控制、推荐 scope 和 tab 重绘 (#1725, #1741, #1749, #1758, #1821)
- 审批 card 布局、阻塞标题对齐和空回车处理 (#1786, #1788, #1838)
- 认证和信任加固：验证 provider、加固认证、保留 trust 块、加密凭据并扩展路径 (#1627, #1673, #1701, #1722, #1777, #1784, #1791, #1809, #1816, #1841)
- 审计日志修复：kill 树、拆分复合命令、脱敏秘密、scope claim 并保留导出路径 (#1611, #1613, #1635, #1765, #1772, #1840, #1842)
- Core 运行时稳定性：JSONL 验证、工具选择错误、流式状态、ai-like 表、修订时钟、free-text 清除、布局门控和 SysOM 终结符 (#1599, #1661, #1689, #1730, #1731, #1799, #1800, #1803, #1839)
- 平台和 CLI 正确性：遵循 dry-run、处理跳过的 checkpoint、允许搜索模式、修复 package dry-run/搜索结果、遵循 cargo config、同步 Bash HISTFILE、验证 workspace 路径、将 --help 路由到 stdout、添加 skill 参数检查、对脱敏写入发出警告、跳过 DEBUG trap、恢复 utility 工具、阻止 BASHOPTS extdebug 泄漏、处理 null 重定向、保持 provider handoff 存活、更新 DashScope URL、raw action relay 看门狗、恢复启动健康行、隐藏 receipt audit ref 并更新测试基线 (#1426, #1440, #1633, #1637, #1642, #1646, #1672, #1675, #1676, #1710, #1719, #1733, #1783, #1787, #1790, #1795, #1808, #1812, #1818, #1820, #1845)

## [0.12.0] — 2026-07-12

### 新功能
- 将认证归属移入 cosh-core，采用隔离的配置层 (f028ad90)

### 变更
- 在统一运行时模块下整合日志 (db86b3dd)
- 将组件文档迁移到 user-guide/developer-guide 并添加 cosh-ng 文档 (317d3f26, adf63ac2)
- 将 `*_CN.md` 文档重命名为 `*_zh.md` 并修复交叉引用 (82f8dab4)

### 修复
- 在 platform 和 cli 中遵循 svc dry-run (4c593050)
- 保留手动 aliyun 回退和旧版 STS 认证 (924dd76b, ee1dd179)
- 保护 auth provider 编辑；优先 aliyun 认证选项 (f0c97efa, 904655fb)
- 限制 host 执行的 shell 预览 (a6da7301)
- 路由非交互式 cosh launcher 调用；支持 raw 命令透传 (ecb56739, 1490eb3c)
- 绑定启动 prompt 和 agent 请求上下文 (14d6336f, 25d9d28f)
- 在 shell 中拥有 prompt 边界 (#1310)
- 避免循环检测中的 UTF-8 分割 (ef7f5147)
- 移除 provider 可见的 skill 提示；引导诊断 skill 使用 (a6024873, 7f695178)
- 丢弃冗余的 format 借用；满足 clippy 诊断 (5e14a686, 063217f1)
- 稳定 CI、raw-cli、PTY 和服务测试 (d573796d, 3563a5ab, 0fb34ea6, fc28da5f, ad138d45, 65421d25, 5b17b892, 3e43ba6e, 707bc3c0)

## [0.11.0] — 2026-06-28

### 新功能
- 阿里云认证 provider，支持 ECS 自动检测、STS 凭据和二维码流程
- SysOM 阿里云 provider，使用 ACS3 签名进行 LLM API 访问
- 每回合 SLS JSONL 日志用于可观测性
- SysOM 请求来源标识头
- 跨所有 crate 的结构化 tracing 日志系统
- PostToolUseFailure hook 事件上的 sandbox bypass 审批流程
- 启动健康扫描用于环境诊断
- 扩展/hook/skill 启用/禁用命令（`/extensions`、`/hooks`、`/skills`）
- 统一组件状态管理模块
- 专用 HOOK 审批面板，简化 UI
- UserPromptSubmit hook，带 Ask 审批强制
- cosh-core 中的 shell evidence 读取准入控制
- cosh-shell 中的工具活动渲染
- 启动横幅中的 `cosh-switch` 提示，用于在 cosh-ng 和 copilot-shell 之间切换

### 变更
- **BREAKING**：CLI 二进制从 `cosh` 重命名为 `cosh-cli`；移除 dispatch_core
- RPM spec：安装 cosh-cli 二进制、`/usr/bin/cosh` launcher、cosh-switch 脚本、`Conflicts: copilot-shell`
- 用结构化 tracing 宏替换 eprintln
- 用 fold_decision 统一 hook 决策聚合
- 将 workspace 仓库 URL 更新为 github.com/alibaba/anolisa

### 修复
- 认证 ECS 流程和阶段转换时的面板重叠
- 认证二维码渲染不含 ANSI 转义码
- 认证成功后使用 SysomProvider 处理 aliyun
- 对齐 hook 输入字段和 AfterModel/wrap_tool_response 与 copilot-shell 协议
- tool_result 去重守卫和可见性
- 在 shell handoff 前恢复 prompt
- 抑制重复的 evidence 读取
- 减少失败命令自动分析噪声
- Skill 存在性检查和加固审批匹配
- 解决 cosh-core 和 cosh-shell 中的 clippy 警告

## [0.10.0] — 2026-06-23

### 新功能
- Shell evidence 协议，用于捕获和重放命令执行上下文
- cosh-core 中的 shell evidence 控制工具，用于 evidence 生命周期管理
- 与 copilot-shell 对齐的 hook 协议，实现零变更扩展支持
- 通过通知协议传播每 hook 决策
- cosh-shell 中按 hook 决策着色渲染 hook 警告

### 变更
- 跨 cosh-shell 模块共享 agent 错误显示文本

### 测试
- 覆盖 shell evidence raw CLI 流程

## [0.9.0] — 2026-06-22

### 新功能
- Hook 通知集成到审批面板，带 ⚠ 警告显示
- Hook ask 决策即使在 Trust/Auto 模式下也强制用户审批
- 扩展 hook 系统，带 tool_use_id 关联和新事件类型
- 用于 /extensions /skills /hooks 斜杠命令的注册表协议

### 修复
- 在 /help 输出中显示 Registry 组

### 变更
- 移除无用的 skill 管理代码

## [0.8.0] — 2026-06-18

### 变更
- 将 `cosh-tui` crate 和二进制重命名为 `cosh-core`，覆盖整个 workspace
- 更新 adapter 系统：`CoshTuiAdapter` → `CoshCoreAdapter`、`AdapterKind::CoshTui` → `CoshCore`
- 更新环境变量 `COSH_TUI_PATH` → `COSH_CORE_PATH`
- 更新 RPM spec、文档和所有测试 fixture

### 修复
- 在流式 card 中中和 agent 状态文本
- 对齐 cosh-shell 中的流式 card 宽度

## [0.7.0] — 2026-06-17

### 新功能
- 扩展发现和加载模块，支持 `cosh-extension.json` manifest
- 扩展 hooks 集成到启动生命周期
- Skill 模块，支持多级加载（内置、用户、项目）和热重载
- SkillManager 集成到工具注册表和启动流程
- 可用技能注入系统 prompt 供 LLM 发现

### 修复
- `expand_env_vars` 在环境变量未定义时的无限循环
- 对不支持的扩展 hook 事件（`PostToolUseFailure`、`BeforeModel`、`AfterModel`）发出警告而非静默丢弃
- 对齐扩展 hooks 格式与 copilot-shell 的嵌套组结构
- 从 skill tool schema 中移除未使用的 `args` 参数，避免误导 LLM
- 在 cosh-shell 中展示 question free text 答案
- 加固前台 shell handoff
- 共享 copilot shell 配置路径并保留旧版配置回退

### 变更
- 归一化 cosh-shell 配置键
- 标准化 cosh-shell 代码和测试组织
- 将用户状态移至 copilot shell scope 下

## [0.6.0] — 2026-06-16

### 新功能
- cosh-tui 中的 P0 hook 系统，含 5 个生命周期事件（`on_session_start`、`on_turn_start`、`on_turn_end`、`on_tool_call`、`on_session_end`）
- cosh-shell 中的 shell 审批分类和 hook 来源跟踪
- 将当前 cosh shell 迁移到 monorepo workspace

### 修复
- 解决 cosh-shell 中的审批 review 发现
- 加固 shell evidence 连续性以防止上下文丢失
- 在 cosh-tui 中归一化工具调用流式协议
- 修复 cosh-shell 中子命令的透传

## [0.5.0] — 2026-06-16

### 新功能
- CoshTuiAdapter 持久进程模式（spawn 一次，跨 agent 运行复用，死亡时自动重启）
- `ask_user` 通过控制协议往返（agent 可以提问内联问题路由到 TUI）

### 变更
- 将 cosh-tui main 拆分为 cli/headless/interactive 模块
- 将二进制从 cosh-tui-core 重命名回 cosh-tui

## [0.4.1] — 2026-06-15

### 新功能
- settings.json → config.toml 自动迁移，含 AES-256-GCM 加密 API key 解密
- JSONL 协议和工具审批集成测试

### 修复
- 在 PROMPT_COMMAND 前置 precmd 以捕获真实退出码（Alibaba Cloud Linux /etc/bashrc 问题）

## [0.4.0] — 2026-06-15

### 新功能
- JSONL wire 协议（InputMessage / OutputMessage），用于 cosh-shell ↔ cosh-tui 通信
- Provider 抽象，支持 OpenAI 兼容流式（DashScope、OpenAI、DeepSeek、Generic profiles）
- 工具执行框架，含 7 个内置工具（shell、read_file、write_file、edit、grep、todo、skill）和审批控制
- 上下文窗口管理、消息截断、循环检测、对话压缩
- 生命周期 hooks 框架
- CoshCore agent 循环引擎
- 基于 TOML 的多 provider 配置，支持环境变量展开

### 变更
- **BREAKING**：二进制接口从 ratatui 交互式 TUI 改为 JSONL stdin/stdout 后端
- **BREAKING**：配置格式从 settings.json 改为 config.toml
- 用单文件 JSON 持久化重写 session store

### 移除
- 旧版基于 ratatui 的 TUI 代码（app、commands、llm、logger、theme、tools、ui 模块）

## [0.3.0] — 2026-06-15

### 新功能
- **cosh-shell crate** — 基于 PTY 的 AI 增强 shell host，含 OSC marker 协议
- Claude、Qwen、Fake AI adapter，支持流式
- 内联渲染引擎（审批、提问、推荐、活动面板）
- 带审批模式的治理层
- 通过信号处理器（SIGTERM/SIGHUP/SIGHUP/SIGQUIT）和 panic hook 实现终端恢复
- 退出码分类，含 8 个类别（Smart/Auto/Manual 分析模式）
- 工具显示引擎，按工具类型解析和 ANSI 颜色分类
- Hook 引擎，含内置 hooks（FailedCommandHook、TestFailureHook）和 skill 路由
- 从 ~/.config/cosh/hooks/ 加载外部 hook，支持子进程执行
- 原生 shell 兼容性（rcfile 加载、PS1、history、login shell 检测）
- 上下文窗口，带滑动窗口（最大命令数、最大年龄、token 预算）
- Prompt 意图优化（do → Bash 工具、know → 散文）
- 自然语言拦截，带视觉反馈
- InputClassifier 保守模式用于原生模式
- 分析节流（30s 冷却，最多 3 次连续）
- 咨询 card 渲染，带键盘捕获
- 用于工具审批往返的控制协议
- 启动横幅，带渐变 ASCII art logo
- `/mode` 和 `/hooks` 斜杠命令
- 架构文档

### 修复
- 原生模式中 powerlevel10k 双行 prompt 的输入渲染
- 原生模式中通过 buffered-then-judge 策略的斜杠/NL 拦截
- command_not_found 的 zsh preexec 拦截
- CJK 输入和退格的 CandidateRedraw 行清除
- 原生模式中抑制 cosh-osc$ prompt 泄漏
- bash 工具执行器中的工具显示标签匹配
- buffer 提取中的宽字符占位单元格处理

### 变更
- 统一 workspace 版本（0.3.0）适用于所有 crate（cosh-types、cosh-platform、cosh-cli、cosh-shell、cosh-tui）

## [0.2.0] — 2026-05-16

加固 + 审计子系统发布。Workspace 版本与发布配置和 lockfile 提交一起升级到 `0.2.0`。

### 新功能

- **`audit` 子系统**，含 PEP/PDP/log 分离：`cosh audit check` / `cosh audit log` 用于命令安全门控和每会话检索。
- **Workspace 发布配置**（`opt-level = 3`、`lto = true`、`strip = true`、`codegen-units = 1`），提交 `Cargo.lock`，workspace 级依赖锁定，以及原生 CA 证书支持。
- **命令超时、输入验证和 panic 安全的 JSON 输出**，覆盖 `cosh-cli` 和 `cosh-platform`，使 panic 仍在 stderr 发出 `CoshResponse` 信封而非空退出。
- **`forbid(unsafe_code)`** 作用于 `cosh-cli` / `cosh-platform`，以及 `svc list --state` 过滤验证使用 allow-list。
- **`pkg search` 交叉引用安装状态**，使结果显示哪些匹配已安装。
- **`ResponseMeta.warning`** 字段用于非致命警告；`audit` 响应通过此字段显式标记为 stub。
- **cosh-tui 中的 LLM 工具面扩展**：pkg / svc / checkpoint 包装工具，以及 `svc enable` / `svc disable --dry-run`。
- **cosh-tui 中 LLM 和外部命令工具的超时 + 指数退避重试**；60s shell 工具超时。

### 变更

- TUI `/help` 与完整命令集对齐；标题栏版本和 markdown 前缀剥离修正。
- 跨 workspace 解决 clippy 警告；移除 dead-code allow；测试代码与生产 lint 级别对齐。
- 消除构建警告并改进 cosh-tui / cosh-platform 的版本检测。

### 修复

- **Shell 安全检查标记化**，关闭 tab/换行/重定向/链绕过；对原始命令字符串的子串匹配替换为空白字符（含 `\t`/`\n`/`\r`）标记化和元字符拒绝（`;` `|` `&` `>` `<` `$` `` ` `` `(` `)` `{` `}`）— `is_safe_command` in `crates/cosh-tui/src/tools/shell.rs`。
- 即使在 Yolo 审批模式下也禁止工具调用。
- `cosh-cli` 包装工具输出有界，防止嘈杂子命令撑爆 LLM 上下文窗口。
- 通过进程级计数器合成 tool-call ID 以保证跨 agentic loop 唯一。
- `settings.json` 和 session 文件以 `0600` 权限原子写入。
- 对 agentic loop、history、config 和 tool messages 强制运行时边界；scrollback 有界且截断 UTF-8 安全。
- TUI 中安装 panic hook；panic 后恢复 history 导航。
- ws-ckpt IPC 响应大小限制为 64 MiB。
- 通过 `LoadState=not-found` 检测不存在的 systemd 服务，而非错误归类为 "inactive"。

### 安全

- Audit-stub `recoverable` / `hint` 语义通过标准 `CoshError` 信封清晰呈现给 agent。
- 凭据文件的原子重命名 + `0600` 权限。

## [0.1.0] — 2026-05-10

将 workspace 从 `agos-core` 重命名为 `cosh-ng` 并添加交互式 TUI crate 后的初始公开形态发布。

### 新功能

- **4-crate workspace**：`cosh-types`、`cosh-platform`、`cosh-cli`、`cosh-tui`，严格依赖方向 `cosh-cli` / `cosh-tui` → `cosh-platform` → `cosh-types`。
- **`cosh` CLI 二进制**，双模式分发：`cosh`（无参数）exec 进入 `cosh-tui`，`cosh <subsystem> <action>` 返回结构化 JSON。
- **跨发行版 `pkg` 子系统**：`install` / `remove` / `search` / `list`，基于 `Distro::detect()` 读取 `/etc/os-release` 在 `dnf` / `apt-get`（`apt-cache` 用于 search）/ `zypper` 之间路由。
- **`svc` 子系统**，基于 `systemctl`：`status` / `start` / `stop` / `restart` / `enable` / `disable` / `list`，含运行时间和 `list` 中正确的列映射。
- **`checkpoint` 子系统**，通过 Unix-socket IPC 与 `ws-ckpt` daemon 通信；bincode wire 格式带 4 字节 LE 长度前缀和显式协议版本控制 + 错误处理。命令：`init` / `create` / `list` / `restore` / `recover` / `delete` / `diff` / `cleanup` / `status`。
- **`cosh-tui`** 基于 `ratatui` + `crossterm` 的交互式 TUI：斜杠命令系统含自动补全、会话管理、主题、自定义边框集、echo-on-submit。
- **Agentic loop 含 cosh-cli 包装工具**，在 cosh-tui 中将 pkg / svc / checkpoint 工具带到 LLM（初始发布为 `cosh-tui v0.4.0`）。
- **LLM 聊天集成**，含配置驱动的 provider 和 UI 呈现。
- **统一 `settings.json` V2 配置**，整合先前分散的配置文件。
- **AES-256-GCM 解密**，用于加密凭据。
- **macOS 检测 + Homebrew 后端**，在 `cosh-platform` 中，含单元测试。
- **统一 JSON 信封** `CoshResponse<T>`，含 `ok` / `data` / `error` / `meta`，分类的 `CoshError` 携带 `recoverable` 和 `hint` 用于 agent 重试决策。
- **`pkg` 和 `checkpoint` CLI 命令的集成测试**。

### 变更

- Workspace 从 `agos-core`（含 `agos-types` / `agos-platform` / `agos-cli`）重命名为 `cosh-ng`（含 `cosh-*` crate）；`agos-cli` 和 `agos-platform` 在同一 commit 中移除。
- `cosh-tui` checkpoint 工具适配新 daemon 协议。

### 修复

- `cosh-cli` stdout 验证为 JSON 后再转发给 LLM，防止格式错误字节导致解析器混乱。

## [pre-0.1.0] — 2026-05-03 → 2026-05-08

重命名前 `agos-core` 基础。

### 新功能

- 初始 2-crate workspace `agos-types` + `agos-platform`。
- `agos-cli` 跨发行版 CLI 原型，含 `pkg`、`svc`、`checkpoint`、`audit` 命令形态。
- MVP v2 CLI Gateway 架构文档和双语（英文/中文）使用指南。
