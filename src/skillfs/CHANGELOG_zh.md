# 更新日志

[English](CHANGELOG.md)

本文档记录 SkillFS 的所有重要变更。

格式基于 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)，
项目遵循 [Semantic Versioning](https://semver.org/spec/v2.0.0.html)。

## [未发布]

## [0.7.1] - 2026-12-23

### 从 0.7.0 升级

1. 修正 `skillfs-views.toml` 中的未知字段。视图文件无效或不可读时，挂载会失败。
   未提供该文件时，所有 Skill 仍归入默认视图。
2. 挂载配置、日志和 PID 文件请使用普通文件。SkillFS 启动时会拒绝命名管道。
   将 `--audit-queue-capacity` 设为最多 65536 个事件。设为 `0` 可使用默认值 1024。
3. 使用文件激活时，将快照目标设为 `.skill-meta/versions/<version>.snapshot`。
   路径中多余的斜杠、`.` 或 `..` 路径段会导致 Skill 隐藏。
4. 为会话报告导出程序授予输出目录的写权限，确保新报告写入完成后可以安全替换旧报告。

### 修复

- 前台挂载收到退出信号后，若五秒内仍未停止，会报告失败。
  再次挂载时可以恢复已断开连接的前台挂载。
- 在扁平挂载中创建或重命名 Skill 时，名称不能以点开头。Hermes 布局下，
  普通调用方直接查询根目录中的 `.skill-meta` 时也看不到该目录。
- SkillFS 完成重载处理并安排必要的重试后，再更新通知计数器。
- Sidecar 会将 `SKILLFS_EXTRA_ARGS` 的所有行传给挂载命令。
  挂载探针能识别含空格的路径，并拒绝缺少参数值的选项。
- 在托管插件包挂载上，`skillfs explain --mountpoint DIR --skill NAME`
  可显示启动时提供该 Skill 的插件包。
  源文件变成指向包外的链接后，已打开的文档仍可读完，新的打开请求仍会失败。
- 插件包校验会报告循环链接和空 Skill 目录中缺失的 `SKILL.md`。
  即使先出现警告，`skillfs mount` 和 `skillfs explain` 也会显示拒绝加载插件包的原因。
- `skillfs tools-stdio` 在服务器切换目录前，按调用方的工作目录解析相对路径 `--data-dir`。
- 改写命令时，带选项或 `--` 的 `npm run` 和 `npm test` 保留 npm。
  改写后的 Python 虚拟环境创建命令会复用已有环境，指定 `--clear` 时除外。
- 会话报告导出程序会拒绝指向输入日志或配置文件的输出路径。
  对于只有一个硬链接的普通文件，写入失败时保留原报告。
  聊天报告在读取出错时仍统计完整读入的会话，列出跳过的文件，并以状态码 1 退出。

## [0.7.0] - 2026-12-18

### 从 0.6.1 升级

1. 使用 `--decision-command` 时须同时开启 `--security`；确保源目录不位于挂载点之下；
   分类源目录启用决策命令时请使用独立挂载点（不再支持 `--in-place`）。
2. 检查自定义 OS 适配规则在双向是否存在冲突映射，非规范替代项改用单向规则。
3. 若环境设置了 `RUST_LOG`，CLI 现会按其过滤日志（未设置仍为 `info`，`--verbose` 为 `debug`）。

### 新增

- **支持 Agent Plugins 1.0（实验性）**：支持离线校验插件包（`skillfs validate --package`）、
  通过 `[[packages]]` 在 `/plugins/<id>` 只读挂载完整包，并将指定包内 Skill 投影到
  `/skills` 供现有 Agent 直接使用，配合 `skillfs explain` 追溯包来源。
- **支持在 Shell 中调用插件 MCP 工具（实验性）**：新增
  `skillfs tools PACKAGE SERVER MOUNTPOINT --data-dir DIR`，借助可选的 `mcpfs-fusefs`
  将受信包内的 stdio MCP 服务以命令行工具形式暴露给 Shell Agent。
- **增强 Skill 用量统计**：会话统计新增识别 OpenClaw 原生 `read` 工具的技能读取，
  聊天统计对相同调用次数的条目按名称确定性排序。

### 变更

- **强化 FUSE 挂载安全边界**：强制启用 `nosuid`/`nodev` 并限制仅属主可修改文件权限与归属，
  防止通过挂载点提权或篡改他人文件。
- **优化 Hermes 视图展示**：根列表隐藏仅属次级视图的 Skill 与 `.skill-meta`
  （已知次级路径仍可直接读取），并保留 `skill-discover` 为虚拟目录。
- **收紧启动校验与日志控制**：决策命令强制依赖 `--security`，拒绝挂载点覆盖源目录，
  加载 OS 规则时双向校验冲突，并使 CLI 遵循 `RUST_LOG`。

### 修复

- 修复分类扁平挂载与 `skill-discover` 的安全激活快照解析，客户端退出后及时释放托管锁。
- 在装有 `uv` 的环境中，保留命令替换内的 `pip` 与多目录 `python -m venv` 调用。
- 优化 `skillfs explain --config` 大包扫描的文件句柄占用，并修复 `ledger-init.py`
  初始化失败时误删空目录的问题。
- 聊天用量统计将 Cosh 通过 `name` 参数发起的技能调用与 `list` 动作分开计数（此前漏计命名调用）；
  会话统计在缺少 `cwd` 时改用已配置的 Agent 工作区目录，并在遇到超限 JSONL 记录时跳过而非中止。

## [0.6.1] - 2026-12-08

### 修复

- 底层父目录路径超过系统长度上限时，仍可修改文件属性，或创建、重命名、
  删除目录项及创建链接。
- 在各挂载布局中统一执行 Skill 元数据和激活属性的访问控制，
  按实际运行的可执行文件验证受信写入者。
- 激活重载期间发生的新变更会在下次检查时生效。拒绝路径写法不规范的快照目标。
- `skillfs classify` 将解析失败的 Skill 放入 `other` 并打印警告，
  为可用 Skill 保留默认视图名额。
- OpenClaw 代理列表包含无效记录时，会话用量统计仍保留有效的工作区映射。

## [0.6.0] - 2026-12-04

### 从 0.5.9 升级

1. 替换二进制前，用 0.5.9 的 `skillfs stop MOUNT` 逐个停止托管挂载。
   0.6.0 无法核实旧挂载归属时会拒绝卸载。若已升级，请按
   [用户指南](../../docs/user-guide/zh/skillfs/index.md#managed-mount)清理旧实例。
2. 使用文件激活时，将现有记录原样保存为真实目录 `.skill-meta` 下的普通文件
   `activation.json`，并确保后续写入仍使用普通文件。若目录或记录是符号链接，
   重新加载时 Skill 可能被隐藏。重新挂载后，逐个读取受影响的 Skill，核对快照内容。

### 新增

- Linux 上的托管只读多源挂载支持 `skillfs explain --mountpoint MOUNT --skill NAME`。
  可查看运行中的挂载实际选用了哪个来源，以及默认视图是否列出该 Skill。
  脚本可加 `--format json`。

### 变更

- OS 命令适配只扫描候选规则，缩短缓存未命中时的处理时间。
- 复用托管挂载前核对运行参数和挂载归属。挂载繁忙时，释放占用后可重试
  `skillfs stop`。

### 修复

- 解析挂载点符号链接后再检查与源目录的重叠。挂载内的链接只能指向所属子树，
  激活目标拒绝符号链接。读取激活快照时使用守护进程的根目录。
- 审计和激活事件日志路径指向符号链接时，挂载会失败。进程日志遇到符号链接时改写到标准错误，操作日志跳过该目标。
- 文件改为只读后，已打开的可写句柄仍可截断文件。修复长路径上的 `chmod`，
  目录列表跳过非 UTF-8 文件名和 Hermes 中无法访问的条目。
- `validate` 报告不可读目录，读取过程中持续检查大小上限。新的暂存事件会保留已有重试间隔。
- 参数和返回值解析跳过 Markdown 示例。代码块结束后恢复命令适配，
  保留 Python 虚拟环境专用选项，并识别 Yarn 环境中行内代码里的无参数安装命令。
- 识别含转义的发行版 ID 和非 UTF-8 环境变量。即使某条规则保留原命令，也会检查规则冲突。
- 会话统计排除 `soft-skills/` 等无关路径，并拒绝布尔类型的时间戳。

## [0.5.9] - 2026-11-26

### 新增

- 挂载前可运行 `skillfs explain --config PATH`，查看选中了哪个来源的 Skill，
  以及该 Skill 是否出现在默认视图中。用 `--skill NAME` 查看单个 Skill，
  用 `--format json` 获取结构化报告
  ([#10100](https://github.com/agentic-os-org/ANOLISA/pull/10100))。

### 修复

- `max_skills` 按不同名称的 Skill 计数。跨分类出现同名 Skill 时仍会报告冲突，
  其余 Skill 可继续使用剩余名额
  ([#10560](https://github.com/agentic-os-org/ANOLISA/pull/10560))。
- 从正文提取描述时在下一个 ATX 标题（以 # 标记的标题）处结束。后续顶层内容不会被误读为参数或返回值
  ([#10497](https://github.com/agentic-os-org/ANOLISA/pull/10497)、
  [#10651](https://github.com/agentic-os-org/ANOLISA/pull/10651))。
- Markdown 列表项末尾的代码围栏随列表项结束，后续参数和返回值章节可以正常读取
  ([#10709](https://github.com/agentic-os-org/ANOLISA/pull/10709))。
- 条件块重复出现 `@else` 时保留原始 `SKILL.md`。命令适配会忽略正文中的指令引用和格式错误的指令标记
  ([#10475](https://github.com/agentic-os-org/ANOLISA/pull/10475)、
  [#10552](https://github.com/agentic-os-org/ANOLISA/pull/10552))。
- 会话用量统计跳过目录等非普通日志文件，并使用 UTF-8 读取 JSON 配置和写入 JSON 报告
  ([#10572](https://github.com/agentic-os-org/ANOLISA/pull/10572)、
  [#10620](https://github.com/agentic-os-org/ANOLISA/pull/10620))。

## [0.5.8] - 2026-11-20

### 修复

- 后台挂载等待 FUSE 就绪并返回启动错误。穷举匹配 `FuseError` 时需处理超时变体 `MountPending`
  ([#9913](https://github.com/agentic-os-org/ANOLISA/pull/9913))。
- 读取聊天日志时跳过以 `.jsonl` 结尾的目录
  ([#10228](https://github.com/agentic-os-org/ANOLISA/pull/10228))。
- 会话日志中的数字时间戳（含 `0`）按 UTC 日期归类，ISO 时间戳保留原日期
  ([#10357](https://github.com/agentic-os-org/ANOLISA/pull/10357))。

## [0.5.7] - 2026-11-11

### 修复

- managed stop 和孤儿进程清理保留与 `skillfs` 同名的无关进程
  ([#9825](https://github.com/agentic-os-org/ANOLISA/pull/9825))。
- 提升后的 Skill 目录立即可读并进入实时发现结果
  ([#9820](https://github.com/agentic-os-org/ANOLISA/pull/9820))。
- 正确解析和验证带结束井号的契约章节标题
  ([#9826](https://github.com/agentic-os-org/ANOLISA/pull/9826))。
- 命令适配保留 pip 专属安装、包装命令和跨行 shell 数据
  ([#9821](https://github.com/agentic-os-org/ANOLISA/pull/9821)、
  [#9824](https://github.com/agentic-os-org/ANOLISA/pull/9824)、
  [#9823](https://github.com/agentic-os-org/ANOLISA/pull/9823))。
- 用量统计脚本跳过非 UTF-8 日志记录，并在工作区不可用时统计仅指向 Skill 目录的引用
  ([#9822](https://github.com/agentic-os-org/ANOLISA/pull/9822)、
  [#9530](https://github.com/agentic-os-org/ANOLISA/pull/9530))。

## [0.5.6] - 2026-11-06

### 变更

- RPM 拆分为 `skillfs-core` 和 `skillfs-skills`，由 `skillfs` 入口包统一安装。
  CLI 迁至 `/usr/bin/skillfs`，内置 Skill 迁至
  `/usr/share/anolisa/skills/skillfs-mount/`
  ([#9222](https://github.com/agentic-os-org/ANOLISA/pull/9222))。
- 组件发现契约改由 ANOLISA 持有。升级时一起更新已安装的 SkillFS RPM 子包；
  已安装 ANOLISA 的机器及 raw 安装要求 ANOLISA 0.3.21 或更高版本
  ([#9351](https://github.com/agentic-os-org/ANOLISA/pull/9351))。
- `make install` 默认使用 ANOLISA 共享技能目录，独立布局使用 `AWPRJ=`
  ([#9462](https://github.com/agentic-os-org/ANOLISA/pull/9462))。

### 修复

- managed stop 和孤儿清理在 PID 复用后保留无关进程；异常挂载表转义不再造成
  目标路径误匹配 ([#9242](https://github.com/agentic-os-org/ANOLISA/pull/9242))。
- 拒绝将文件、符号链接和特殊文件重命名到虚拟目录槽位，保留已支持的目录移动
  ([#5375](https://github.com/agentic-os-org/ANOLISA/pull/5375))。
- pip 用户安装命令保留原样，缺少 `which` 时仍可检测可用命令
  ([#9300](https://github.com/agentic-os-org/ANOLISA/pull/9300)、
  [#9276](https://github.com/agentic-os-org/ANOLISA/pull/9276))。
- Skill 解析识别缩进和制表符分隔的章节标题；仅列出已启用技能且结果为空时，
  输出空结果提示并省略空来源标题。
- 会话日志用量区分名称前缀相同的 Skill，并识别紧邻 shell 操作符的路径
  ([#8694](https://github.com/agentic-os-org/ANOLISA/pull/8694))。

## [0.5.5] - 未发布

### 变更

- 可通过独立 RPM 安装运行时和随附 Skill。
- 随附 Skill 迁至 ANOLISA 的共享 skills 目录。

## [0.5.4] - 2026-10-28

### 修复

- Skill 移入另一个 Skill 目录后，及时移除 `/skills` 和 `skill-discover` 中残留的
  顶层条目，使实时发现结果与重新扫描一致
  ([#9124](https://github.com/agentic-os-org/ANOLISA/pull/9124))。
- 选择 Yarn 时，带包名、选项或不明确 shell 语法的 npm install 命令保留原样，
  避免转换为无效命令 ([#9003](https://github.com/agentic-os-org/ANOLISA/pull/9003))。
- chat 使用统计将 `--logs-dir` 按字面路径处理，支持方括号等字符，
  避免误统计相似名称的同级目录
  ([#9180](https://github.com/agentic-os-org/ANOLISA/pull/9180))。

## [0.5.3] - 2026-10-23

### 新增

- `skillfs mount --config mount.toml --managed` 支持自动恢复，保留启动时的配置，
  同时读取来源的当前内容。配置变更在成功停止并重新启动后生效
  ([#8883](https://github.com/agentic-os-org/ANOLISA/pull/8883))。

### 修复

- Managed mount 在点号开头的挂载点和慢主机上稳定启动，worker 启动失败时及时报错
  ([#8080](https://github.com/agentic-os-org/ANOLISA/pull/8080))。
- Flat 和 Hermes 安装时隐藏暂存目录，发布后保持元数据读取和目录列表一致
  ([#7767](https://github.com/agentic-os-org/ANOLISA/pull/7767))。
- 创建、重命名和嵌套 manifest 修改后，同名 Skill 归属和 discovery 保持一致；
  安装和重命名遵守配置的大小上限
  ([#7742](https://github.com/agentic-os-org/ANOLISA/pull/7742))。
- Skill 解析和 CLI 输出正确处理空白 frontmatter、按字符计算的名称长度诊断及控制字符转义。

## [0.5.2] - 2026-10-15

### 修复

- managed stop、supervisor 关停及孤儿 worker 替换时，若 FUSE 挂载仍被占用，
  会保留有效的 Ledger backing 别名及其目录。若挂载在共用的 10 秒关停期限内
  解除占用，则释放两处挂载并删除 SkillFS 创建的 backing 目录，保留来源内容
  ([#7297](https://github.com/agentic-os-org/ANOLISA/pull/7297))。
- 过大的认证变更通知改为请求重扫整个 Skill，避免超过 daemon 的 64 KiB 帧上限。
  上限内的请求保留路径提示，原始事件日志保持不变
  ([#7189](https://github.com/agentic-os-org/ANOLISA/pull/7189))。

## [0.5.1] - 2026-10-10

本次补丁版本集中整理 0.5.0 之后合入的文件系统边界修复和易用性改进。

### 变更

- 认证通知和实时来源解析已接通 Rust sec-core SkillSec daemon。配合兼容的 daemon，
  启动及 Skill 修改可触发扫描和激活状态更新；通知仍为 best-effort，不承诺恰好一次投递
  ([#3295](https://github.com/agentic-os-org/ANOLISA/pull/3295))。

### 修复

- 隐藏 Skill 会拒绝通过已打开句柄写入，也会拒绝嵌套文件创建、链接、元数据及 xattr
  修改。快照中的符号链接目标和 xattr 按当前激活视图读取，修改来源元数据时不再跟随
  符号链接
  ([#5382](https://github.com/agentic-os-org/ANOLISA/pull/5382))。
- Flat 和 Hermes 目录在移动、替换及 unlink 后保持 Skill 列表和 inode 身份一致。
  保留路径、暂存目录和隐藏点目录不会出现在普通列表中，Hermes 顶层文件仍可读取。
- watcher 保留与读取事件相邻的修改事件，并跟踪分类目录中的 manifest、目录移动和
  删除。pending-install 检查和激活决策等待均有明确上限
  ([#4530](https://github.com/agentic-os-org/ANOLISA/pull/4530))。
- 挂载时保留已有 views 配置，包括无法解析的配置；生成 views 和管理状态时使用独立
  暂存文件。视图和发现结果不再重复列出 Skill，分类及列表会报告跳过的 Skill、名称
  冲突和加载错误
  ([#6202](https://github.com/agentic-os-org/ANOLISA/pull/6202))。
- 复用 managed mount 时拒绝更换来源，卸载失败时保留 backing root，并正确处理转义
  路径和非 UTF-8 路径。使用前检查 control socket 父目录和激活日志路径；daemon
  endpoint 暂时不可用时，reconcile 会重试。
- Skill 解析正确处理 UTF-8 BOM、CRLF、围栏代码块、空 frontmatter、重复章节及参数名，
  避免丢失内容。Skill 文件和分类元数据读取有大小上限，不配对的指令保留原文。
- OS 命令适配只改写真正执行的命令，不再误改普通文本或 Python pip 模块调用，也可
  处理 `timeout`、`nice` 和 run 标签后的命令。CLI 状态名称与文档一致，列表转义
  控制字符，文件系统路径保留原始字节。

## [0.5.0] - 2026-09-20

### 新增

- `skillfs mount --config mount.toml` 现在可按顺序将多个 Skill 来源合并到同一挂载。
  同名 Skill 整个目录以靠前的来源为准；多来源挂载为只读，修改配置或新增、删除
  Skill 后需重新挂载
  ([#3200](https://github.com/agentic-os-org/ANOLISA/pull/3200))。
- 新增可选的 Kubernetes 部署方案，将只读技能包复制到私有可写来源，再由 Ledger
  扫描和激活。新增的 `--read-only` 选项禁止通过 Agent 可见的挂载写入；
  缺少有效激活状态的 Skill 保持隐藏
  ([#3182](https://github.com/agentic-os-org/ANOLISA/pull/3182))。

### 变更

- Debian 和 Alibaba Cloud Linux 4 Sidecar 镜像现在会检查实际 FUSE 读取，
  连续失败后尝试重新挂载，并限制重试次数。恢复后，工作负载需要重新打开失败的句柄
  ([#2701](https://github.com/agentic-os-org/ANOLISA/pull/2701))。
- 以只读方式打开的转换后 `SKILL.md` 现在会保留打开时的内容，来源修改后，
  新打开的句柄可读到更新。容量受限的缓存可在属性查询和多次打开之间复用转换结果。
  这类句柄另有独立的挂载级额度；新句柄若会超出 64 MiB 或 1,024 个句柄的上限，
  打开操作会返回 `ENOMEM`，关闭已有的这类句柄可释放额度
  ([#3202](https://github.com/agentic-os-org/ANOLISA/pull/3202))。

## [0.4.2] - 2026-08-27

### 新增

- 新增可选的 Alibaba Cloud Linux 4 Sidecar 镜像，为现有 Debian 镜像提供可复现的
  替代方案，并通过中英文文档说明两个镜像版本的构建和运行方式
  ([#2777](https://github.com/alibaba/anolisa/pull/2777)，
  [#2787](https://github.com/alibaba/anolisa/pull/2787))。

### 修复

- 启动 reconcile 现在会通过有界退避重试 notify daemon endpoint 的临时故障，
  当 daemon 延迟启动或重启时，隐藏 Skill 可自动恢复到正确状态
  ([#2790](https://github.com/alibaba/anolisa/pull/2790))。
- Flat normal-mode mount 现在会通过已记录的物理目录解析 categorized Skill，
  write、truncate、rename 和同步操作不再因 `ENOENT` 失败
  ([#2901](https://github.com/alibaba/anolisa/pull/2901))。

## [0.4.1] - 2026-08-21

### 新增

- 新增 Kubernetes Sidecar 部署方式，由特权 SkillFS 容器向非特权工作负载提供
  FUSE view，工作负载也可读取 `skill-discover` 提供的路径
  ([#2057](https://github.com/alibaba/anolisa/pull/2057))。
- 新增可选的双向 HMAC-SHA256 认证，通过 `--trusted-peer-key-file` 和
  `--notify-auth-key-file` 保护跨容器 namespace 的 control socket 与 notify
  socket，同时保持既有宿主机认证方式不变
  ([#2449](https://github.com/alibaba/anolisa/pull/2449))。

### 变更

- Kubernetes 参考部署现在会在一次 FUSE read 失败后将 Pod 标记为 NotReady，
  在连续两次 liveness 失败后仅重启 SkillFS Sidecar，使工作负载无需重启即可恢复
  ([#2705](https://github.com/alibaba/anolisa/pull/2705))。

### 修复

- Hermes 嵌套 Skill 现在可通过 control socket 使用 `category/skill` 这类
  layout-relative 标识更新 activation 状态
  ([#2407](https://github.com/alibaba/anolisa/pull/2407))。
- Activation metadata 权限、in-place backing alias 和 control listener 启动过程
  现在会 fail closed，避免暴露 metadata、接受不安全 source 或遗留不可用 endpoint
  ([#2407](https://github.com/alibaba/anolisa/pull/2407))。
- 随包分发的 `skillfs-mount` Skill 现在使用实际存在的分析脚本名称，并准确说明
  managed mount 与可写 source 行为
  ([#1798](https://github.com/alibaba/anolisa/pull/1798))。

## [0.4.0] - 2026-07-24

### 新增

- 可配置的 read-time transform 现在默认保持 directive compilation 启用，
  并新增可选 OS adapter，内置 Ubuntu/Alinux 规则且支持外部 catalog 覆盖
  ([#1484](https://github.com/alibaba/anolisa/pull/1484))。
- 新增 authenticated live-source resolver 和 notify v2 protocol，使 Skill Ledger
  可获得规范的 flat 或 Hermes Skill identity、event kind 和 changed path，
  同时不暴露 backing-root 细节
  ([#1517](https://github.com/alibaba/anolisa/pull/1517))。

### 变更

- Agent 可见访问检查现在遵循 activated snapshot 权限，live-source 权限继续控制写入
  ([#1517](https://github.com/alibaba/anolisa/pull/1517))。

### 修复

- SLS telemetry writer 现在会动态遵循 `/etc/anolisa/.telemetry_disabled`，
  且无法检查该 gate 时会 fail closed
  ([#1584](https://github.com/alibaba/anolisa/pull/1584))。
- Hermes symlink boundary、resolver path、socket ownership 和 peer authentication
  现在会在 discovery、read 和 mutation 过程中 fail closed
  ([#1517](https://github.com/alibaba/anolisa/pull/1517))。
- Control socket 前置条件诊断现在会统一显示公开参数名 `--control-socket`
  ([#1739](https://github.com/alibaba/anolisa/pull/1739))。

## [0.3.4] - 2026-07-16

### 修复

- CLI output pipe 提前关闭并触发 panic unwind 时，SLS ops logging 现在仍会准确保留
  一条 command record。

## [0.3.3] - 2026-07-10

### 新增

- 新增 Hermes workspace layout 兼容能力。SkillFS 现在可以识别 Hermes hub marker、
  保留 management path，并同时暴露嵌套的 `category/skill/SKILL.md` Skill 与顶层 Skill。
- Hermes 嵌套 Skill 现在支持 activation state、installer lifecycle write、
  notification、audit attribution、fallback snapshot 和 hidden visibility。

### 修复

- `skillfs validate --json` 现在会在 warning 和 error 中包含 source path，
  便于自动化流程定位无效 Skill。
- FUSE teardown 现在会限制 unmount 失败后的 cleanup，避免泄漏的测试 mount
  影响后续 session。

## [0.3.2] - 2026-07-03

### 修复

- CLI SLS ops logging 现在会记录 SkillFS mount 和 runtime operation。
- Runtime metric 现在会向 SLS consumer 发送实时 delta。

## [0.3.1] - 2026-07-03

### 新增

- Managed mount supervision 现在可以恢复 stale FUSE mount，并限制重复启动时的
  recovery retry。

### 变更

- 中英文 README 现在包含 managed mount、in-place operation、security boundary
  和 troubleshooting 指南。

### 修复

- Installer 完成后，post-publish grace read 会从 source path 读取 fallback Skill file。
- `skillfs validate` 现在会在 status summary 中报告 parse failure。
- In-place authoring 现在支持新 Skill 和 pending-install ownership change。
- Managed stop 和 runtime-dir 处理现在可避免 stale ownership 与无限 recovery retry。
- PrivateTmp 下 daemon-facing backing root 会在 mount 启动前被拒绝。
- FUSE smoke cleanup 现在能更可靠地处理残留 mount 和临时 path。

## [0.3.0] - 2026-06-26

### 新增

- 新增 agent Skill directory 的 runtime security integration。SkillFS 现在可从
  `.skill-meta/activation.json` 或 `user.agent_sec.skill_ledger.activation` xattr
  读取 activation decision，并将每个 Skill 显示为 current、hidden 或可信
  fallback snapshot。
- 新增面向外部 security daemon 的 file-change notification。通过
  `--activation-mode file`、`--notify-socket`、`--activation-events-log` 和
  `--activation-reload-mode poll`，SkillFS 可报告 Skill mutation、重新加载
  activation decision，并让已打开的 file handle 保持指向原 target。
- 新增用于写入 activation 的 trusted control socket。通过 `SO_PEERCRED`、
  executable identity 和 start-time check 验证的 daemon，可通过受限 request API
  更新 activation JSON 或 activation xattr，无需通过 agent-visible mount path
  写入 `.skill-meta`。
- 新增对常见 Skill 安装流程的 installer compatibility。Staging directory、
  direct write、quiet-timeout completion 和 post-publish grace window
  允许 installer 完成 Skill 写入后，再由 SkillFS 请求 security provider 扫描并激活。
- 新增面向 security daemon 的 in-place mount 支持。Ledger backing root 会以
  private bind 方式挂载并在启动时校验，使 scanner 读取真实 source tree，
  不经过 agent-facing FUSE view。
- Skill 的 canonical identity 现在基于 directory basename。Frontmatter `name:`
  继续作为 display metadata，不再改变 SkillFS store key 或 daemon-facing Skill ID。

### 变更

- `.skill-meta/**` 对普通 agent 隐藏，只能通过 trusted metadata path 或
  control socket 访问。
- Skill mutation notify 现在使用普通 filesystem event kind，包括 `create`、
  `write`、`rename`、`unlink`、`rmdir` 和 truncate event，不再使用单独的
  install-complete protocol event。
- POSIX passthrough 扩展了 symlink、hardlink、FIFO、path-length fallback、
  open-after-unlink、xattr 和 inode consistency 行为。

### 修复

- 结合 notify-triggered reload、polling 和 activation watcher convergence，
  避免 stale activation view。
- 通过 start-time 与 file-identity validation 加固 trusted-writer 和
  trusted-peer check，防止 process reuse 与 executable replacement。
- 修复 hidden Skill、fallback snapshot、staging path 和 backing-root propagation
  周边的 installer 与 daemon visibility 问题。

## [0.2.0] - 2026-05-09

### 新增

- 新增 Skill directory 上 `write`、`create`、`mkdir`、`rename`、`unlink`、
  `rmdir` 和 `setattr(size)` operation 的 FUSE write passthrough。
- 新增 background sync worker，在写入后重新解析 `SKILL.md`，并将 entry
  `upsert` 回 `SharedSkillStore`。
- 新建 Skill directory 现在会立即可见。`mkdir` 会先插入
  `ParseStatus::Degraded` placeholder，写入 `SKILL.md` 后由 sync worker
  替换为真实 entry。
- 新增通过 `/proc/self/fd/{n}` 访问底层 source 的 in-place mount mode，
  避免 over-mount self-loop。
- 新增 integration suite `crates/skillfs-fuse/tests/write_guard_tests.rs`，
  覆盖 normal 与 in-place write path。

### 变更

- Directory name 现在是权威 store key。`rename` 后，stale frontmatter `name:`
  不会再恢复旧 key。
- 读取 `SKILL.md` 时仍返回 compiled result，raw file 只用于 write 和 parse。
- Architecture doc 重构到 `docs/specs/skillfs-spec.md`、
  `docs/specs/core-spec.md` 和 `docs/specs/fuse-spec.md`。

### 移除

- 移除 `skillfs-core` 中 workspace 相关 code path 和未使用的 workspace config
  support（commit 6d604c7）。
- 移除旧的临时 test script，仅保留 `scripts/build.sh` 和 `scripts/test.sh`。

### 修复

- CLI tracing timestamp 现在使用本地 timezone，不再使用 UTC。

## [0.1.2] - 2026-04-29

### 新增

- 新增 read-only mount write protection，`mknod`、`symlink`、`link` 和 write
  callback 都会返回 `EROFS`。

### 修复

- Parser summary 截断现在遵循 multi-byte character boundary。

## [0.1.1] - 2026-04-29

### 新增

- 新增 `docs/skills/` 下的 `skillfs-mount` agent Skill，帮助用户设置、挂载和
  卸载 SkillFS instance。

## [0.1.0] - 2026-04-25

### 新增

- 首次发布 SkillFS workspace。
- `skillfs-core` 提供 `SKILL.md` parser、带 flat 与 categorized directory layout
  的 in-memory `SkillStore`、`skillfs-views.toml` configuration、条件式
  `compiler::compile` 和 environment probing。Parser status 包括 `Ok`、
  `Degraded` 与 `Error`。
- `skillfs-fuse` 提供 read-only FUSE filesystem，在 `/skills` 暴露配置的
  default view、始终可用的 virtual `skill-discover`，并在读取时编译 `SKILL.md`。
  Skill directory 中的其他 file 会透传到 physical source。
- `skillfs` CLI 提供 `mount`、`classify`、`validate` 和 `list` subcommand。
