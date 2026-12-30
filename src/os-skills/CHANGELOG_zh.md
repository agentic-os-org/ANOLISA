# 更新日志

[English](CHANGELOG.md)

本文档记录 OS Skills 的所有重要变更。

格式基于 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)，
项目遵循 [Semantic Versioning](https://semver.org/spec/v2.0.0.html)。

## [未发布]

### 修复

- 源码 `make install` 与 `make uninstall` 会拒绝符号链接形式的安装记录，
  处理末尾缺少换行的最后一条技能名，在合并记录失败时回滚而不是丢弃旧记录，
  并拒绝 `DESTDIR=//`、`SKILLS_DIR=/` 等根路径别名（#13950、#15541、#15631）

## [0.9.2] - 2026-12-24

### 修复

- OpenClaw 设备授权恢复可容忍非对象 JSON、孤立代理项、超大整数与深层嵌套，写入失败时明确报错而非崩溃（#14123、#14198、#14269、#14300）
- OpenClaw 配置读写、gateway 写入冒烟检查与子进程输出解码可处理 I/O 错误与非法 UTF-8，不再中断安装；provider API 响应增加校验（#14160、#14161、#14245、#14263、#14294、#14323、#14682、#15115）
- OpenClaw provider 与模型处理会剥离 extra model 的 provider 前缀，拒绝空或畸形 ID 与空白 API key，wrapper 的 provider 别名与 Python 脚本保持一致且不受 locale 影响（#14126、#14208、#14222、#14968、#15186、#15467）
- OpenClaw base URL 先去除空白再校验，拒绝含非法字符的主机、IPv6 zone 与错误 IPv4 形式，凭据不再泄漏到日志或错误报告中（#14256、#14752、#15147、#15210）
- OpenClaw 数值选项拒绝有损浮点改写，并强制模型 token 与并发数边界（#14212、#14257、#14595）
- OpenClaw 的 `--config` 路径与 gateway 选项在使用前完成校验（#14305、#14318）
- OpenClaw 额外技能目录在空 flag 或合并时不再丢失，畸形列表条目不再导致有效目录被丢弃（#14236、#14658）
- OpenClaw gateway 启动在就绪超时后明确失败，恢复日志回退，复制的检查固定到所选端口，并通过 lsof 检测占用端口的监听者（#14118、#14159、#14332、#14777、#14811、#15152）
- OpenClaw 预检拒绝 HTTP 重定向，sudo 命令保留代理环境变量（#14176、#14520）
- OpenClaw tokenless 插件安装与探测可处理 I/O 错误，打印的提示命令正确加引号（#14179、#14274）
- OpenClaw 命令查找跳过不可搜索的 PATH 条目，Node 版本探测失败会被拒绝（#14290、#14623）
- 钉钉策略选项与凭据在写入前先去除空白并校验（#15162、#15386）
- 畸形的 OpenClaw 技能配置段会被保留而非丢弃（#15569）
- install-openclaw 与 install-qwenpaw 解析脚本目录时忽略 CDPATH（#14622）
- setup-mcp 合并时校验 stdio 参数、防止数值有损改写、先暂存配置再备份畸形文件，并保留不可读的设置（#14138、#14162、#14209、#14950）
- MCP 配置路径拒绝末尾目录分隔符、不可跟随的目标、NUL 字节、空白值与 FIFO（后者同样适用于 install-openclaw）（#14241、#14278、#14291、#15512）
- 深层嵌套的 MCP JSON、超大整数与 Python 3.6 上的 UTF-8 BOM 输入均可正常处理，不再崩溃（#14180、#14248、#15466）
- 远程 MCP 地址与 URL 拒绝非法主机、错误 IPv4 形式、非法字符与 IPv6 zone（#14316、#14764、#15099、#15294）
- MCP env 与 headers 条目必须是值合法的对象（#14602、#14624、#14639）
- 拒绝不可用的 MCP stdio cwd 值，诊断信息以 UTF-8 输出，服务器名称拒绝空白或控制字符（#14362、#14524、#15458）
- python3 缺失时 Claude Code 安装明确失败：`--config` 写入不再被静默跳过，非普通文件的 settings.json 被拒绝（#14127、#14266）
- 传入 `--help` 或未知参数时不再触发 Claude Code 安装（#15575）
- Claude 设置拒绝孤立代理项与有损数值，保留非对象 env 值，拒绝阻塞的设置路径与非目录的 ~/.claude（#14182、#14280、#14603、#15138）
- Claude Code 版本检查防护数值比较，npm prefix 变更与 nvm 回退相互隔离，Debian 被 hold 的包不再触发重装（#14149、#14228、#14723）
- install-claude-code 与 install-hermes 解析 /etc/os-release 时不再 source 该文件（#14396、#14345）
- Claude Code 的 PATH 导出独占 .bashrc 一行，相似或行内注释条目不再导致更新被跳过，tokenless 适配器查找忽略 CDPATH（#14632、#14654、#15116）
- install-claude-code 与 install-openclaw 支持 Debian/Ubuntu 的 apt/dpkg（#14589）
- Hermes venv 处理保留被占用路径，复用时拒绝符号链接 venv（#13673、#15484）
- Hermes 更新保留已暂存的修改，失败时报告 autostash 引用（#13710、#14868）
- Hermes 安装探测校验 git、node、python、uv、rg、ffmpeg 的版本输出，托管 node 探测失败时优雅降级，--no-venv 下可在 PATH 之外定位 hermes（#14276、#14283、#14285、#14286、#14304、#14329、#14339）
- Hermes 下载强制 pipefail 与仅 HTTPS 重定向，pip 自升级使用阿里云镜像，Playwright 浏览器安装失败如实报告（#14237、#14275、#14348、#15163）
- Hermes 安装校验 Node、构建工具与 gateway 启动，解析 gateway 环境变量 flag，WhatsApp Bridge 超时实现可移植（#13788、#15135、#15236）
- Hermes 路径选项拒绝缺失或空值，--hermes-home 传递到 checkout 与子进程，$HERMES_CMD 调用正确加引号，命令链接使用 ln -n（#14142、#14177、#14193、#15159）
- Hermes 在 sudo 前先探测 /dev/tty 可用性，只读或相似的 shell 配置条目不再导致 PATH 更新被跳过或安装中止（#14143、#14747、#15085）
- QwenPaw 重跑时跟踪安装器 PID 并收紧 argv 解析，启动服务前拒绝目录形式的 qwenpaw.log（#14190、#14725、#15105）
- QwenPaw 在 venv 外执行 uv pip install 时传递 --system，并探测 uv 可用性带回退（#14221、#14402）
- QwenPaw 安装拒绝孤立 Unicode 代理项与非有限数值，并处理 I/O 错误（#14270、#14657）
- QwenPaw 安装拒绝符号链接目标，参考 Markdown 缺失或发布目标为目录时提前失败（#14753、#14969、#15142）
- QwenPaw 的 .bashrc 更新按字面匹配 .qwenpaw/bin 条目、保留末尾换行，~/.bashrc 只读时不再中断（#14630、#15238）
- kernel-dev 环境检查在依赖安装失败、构建目录不可用或不可读、输入缺失、探测失败时明确失败，检查 COMMON_PACKAGES，并容忍 nproc 缺失（#14150、#14354、#15125、#15145、#15345、#15489、#15544）
- kernel-dev 仅依据 os-release 身份字段判定 Alinux，安全处理 PRETTY_NAME 缺失与 EOF（#14152、#14189、#15182、#15520）
- kernel-dev 构建日志移出 /tmp 并拒绝符号链接，模块日志在示例 Makefile 过滤与 dmesg 截取下不再丢失，SRPM 状态日志从 LOG_FILE 读取，构建状态避免 SIGPIPE（#14130、#14168、#14191、#14905、#15161）
- kernel-dev 示例 Makefile 按序执行并行 reload 与 test 目标，-f 调用时保留 .ko 查找，保留 jobserver 与自定义 MAKE 覆盖，lsmod 失败时不再误报结果（#14196、#14789、#15123、#15140、#15522）
- kernel-dev 模块名校验拒绝非法与前导短横线名称，并忽略 CDPATH（#14139、#14628）
- kernel-dev 安装与 SRPM 流程在未知方式、产物缺失、版本不安全、源码缓存不完整、未知 CONFIG_TYPE、RPM 匹配非文件时明确失败，复用前先暂存内核源码，向 rpmbuild 传递并发限制，并丢弃不完整的 release 查询结果（#13734、#14229、#14785、#14913、#15237、#15310、#15312、#15394）
- kernel-dev 示例模块使用原子计数器，防止字符设备越界访问与读写竞态，限制 printk 循环次数，读取错误时测试明确失败（#14230、#14694、#14831、#15107、#15344）
- kernel-dev 支持 apt/dpkg 并快速失败，识别被 hold 的内核头文件包，仅有 dnf 而无 yum 时可用（#14580、#14663、#15089）
- anolisa-guide 的 venv 与缓存更新串行化，损坏的 venv 先清理再重建，pip 与警告策略与 cwd 及环境隔离，回滚与锁处理更健壮（#13655、#14125、#14227、#14247、#14338、#14951、#15207）
- anolisa-guide 的 setup_env 将 ensure_venv 超时设为大于安装预算，stat 检查防护 I/O 错误，拒绝互斥的 --check/--force，并在 check_docs 中暴露失败诊断（#14147、#14207、#14250、#14302、#15461）
- crawl_docs 在切换 cwd 前解析输出目录，校验 --output-dir 取值，解析 CLI 参数，--help 无需依赖即可运行，拒绝符号链接静态目录，爬取锁描述符不再混入 stdio，并处理摘要保存失败（#14211、#14232、#14243、#14259、#14261、#14651、#15460）
- anolisa-guide 缓存与新鲜度检查防护 STATIC_DIR stat 错误，按物理行数计算爬取时间，保留缓存换行，拒绝不可读或非 UTF-8 缓存文档，并锚定 HOME 而非把不可列目录的缓存当作空（#14527、#14748、#14909、#15176、#15459）
- 指南表格保留图片、纯图片单元格的段落换行、显式单元格换行与跨行单元格，转义单元格内竖线，并规范化跨行跨列（#14117、#14154、#14360、#14731、#15129、#15340）
- 指南行内代码跨多行与转义反引号时仍能保留，标题与行内命令中的代码间距不再丢失（#14265、#14292、#15336、#15504）
- 指南链接与标签保留转义括号与尖括号包裹的 URL，抓取的 HTML 目标去除空白（#14124、#14153、#14253、#14738）
- 指南爬虫保留原文 h1 标题、代码围栏语言标记与嵌套围栏内的代码（#14994、#15304、#15506）
- anolisa-register 恢复 JSON 外层结构（#13751）
- storage-resize 恢复安装后的命令链接（#15165）

## [0.9.1] - 2026-12-20

### 修复

- `install-openclaw` 以带 BOM 的 UTF-8 读取配置与缓存文件，Windows
  编辑过的文件可正常合并，不再被误判为非法（#12571, #13004）
- OpenClaw 配置更新先暂存再备份，可能丢失已有数据时拒绝执行，配置
  路径解析到预期位置（#13890, #14065, #13486, #13225）
- OpenClaw 健康检查、诊断与 dry-run 不再改动已有配置、额外技能目录
  与安装探测（#13499, #13507, #13509, #13894, #12905）
- OpenClaw 凭据以私有文件暂存后再写入（#11967）
- OpenClaw 端口处理清晰报告监听解析、选定端口冲突、gateway 超时与
  残留端口，不再模糊失败（#12198, #13248, #13431, #13960）
- OpenClaw 前置检查与 CLI 校验：预检复用的 CLI、保留路径后的查询、
  在 status 日志中记录 openclaw 缺失，并将 stderr 与 stdout 分离
  （#11973, #12855, #14040, #13970, #13964）
- OpenClaw sudo 命令转发 NO_PROXY 环境变量；Shell 包装器正确消费
  `--` 分隔符，之后的参数原样传给 CLI（#14003, #11964）
- `install-openclaw` 在 Windows 上遵循绝对 HOME 路径（#11988）
- OpenClaw 诊断在模型引用将被丢弃时给出警告（#12852）
- `setup-mcp` 以带 BOM 的 UTF-8 读取配置文件，配置目录错误清晰报错
  （#12584, #13016, #12628）
- `setup-mcp` 在任何写入之前拒绝非法 transport 值、stdio 参数类型错误、
  NUL 字节、孤立 UTF-16 代理对、非有限数字、重复 JSON 键与多余 CLI
  参数，并给出清晰错误（#4034, #12960, #12481, #14057, #13610,
  #13542, #12600, #13502）
- `setup-mcp` 备份以私有方式暂存、并发合并串行化，非法合并被拒绝时
  保留已有备份（#11976, #13283, #13284）
- Claude Code 设置以带 BOM 的 UTF-8 读取，同一秒内的备份不再互相
  覆盖，暂存的设置保持私有（#12992, #12923, #11971）
- Claude Code 安装拒绝已有设置文件中的非法 JSON 与重复键，不再直接
  覆盖写入（#13919, #13987）
- Claude Code 安装校验探测到的 CLI，npm prefix 查询失败时容错
  （#13367, #13933, #14019）
- QwenPaw 以带 BOM 的 UTF-8 解码 JSON 模板，解析用户安装的 uv，
  重跑时复用已下载的二进制（#13006, #13504, #13516）
- QwenPaw 拒绝多余参数，并将配置一起暂存（#13526, #13662）
- QwenPaw 拒绝符号链接的目录、日志与 markdown 模板（#13474, #13577）
- Hermes 以私有且安全的方式创建 `.env` 文件（#11977, #12011）
- Hermes 处理 Node.js 解压错误、被占用的 Node 路径、npm 与 apt 失败、
  依赖刷新及 `--full` 重装，不再放弃仍然可用的安装（#12835, #12967,
  #13989, #14007, #13611, #13210）
- Hermes 锚定相对安装路径，保留 clone 目标与选定的 data path，PATH
  条目精确匹配，在 Bash 登录 PATH 中保留自身，并以活动解释器解析
  setup Python（#12323, #12944, #12971, #13972, #13943, #13513,
  #13581, #13469）
- Hermes 更新仅恢复自身的 stash，并识别 linked Git worktree
  （#13239, #13936）
- Hermes 的 npm 镜像仅在 setup 期间生效，可选包名以可读方式连接
  （#12964, #12005）
- `anolisa-guide` 爬取保留标题中的行内代码、嵌套与正确缩进的围栏、
  编号续行、标题 URL、单元格段落与表格列标签（#11764, #12418,
  #12445, #12455, #13573, #12825, #14021, #12761）
- `anolisa-guide` 对 URL 中的空格编码、保留括号，并按最终重定向
  URL 解析链接（#12401, #14037, #14053）
- `anolisa-guide` 在 GBK 与非 UTF-8 页面上继续爬取，拒绝不完整响应，
  保存失败后继续，隔离转换失败，并拒绝空的离线回退（#12320, #14045,
  #13910, #12771, #13606, #12259）
- `anolisa-guide` 时区感知地比较缓存时间戳，保存带偏移的爬取时间，
  并处理极端时间戳，不再误判新鲜度（#4033, #13908, #12764）
- `anolisa-guide` 加固 venv 与超时，避免重复爬取，选择可创建的用户
  缓存目录（#12525, #12020, #11979）
- `anolisa-guide` 拒绝符号链接的环境、缓存与父路径（#13450, #13576,
  #13593）
- `anolisa-guide` 安装后校验导入（#13551）
- `kernel-dev` 缺少构建目录时安装依赖失败，校验构建目录及其
  Makefile，依赖失败时停止，可选工具探测失败时警告（#12617, #13599,
  #13583, #12092, #13594）
- `kernel-dev` gcc 探测失败时停止 setup（#13592）
- `kernel-dev` 拒绝损坏的构建目录符号链接（#12647, #13488）
- `kernel-dev` 加固源码获取与 SRPM 处理，只构建选中的 SRPM，并校验
  安装版本与 RPM 架构（#12860, #13540, #13475）
- `kernel-dev` 在状态与加载检查中匹配连字符与精确模块名
  （#11793, #13560）
- `kernel-dev` 校验工具版本，卸载后运行状态检查，rmmod 失败时快速
  失败，并清理并行重建（#13368, #13224, #13582, #13494）
- `storage-resize` 修正分区命名并修复失效的交叉引用（#13946, #12659）
- `ktuner` 文档与实际 CLI 契约一致（#13966）
- `sysom-diagnosis` 使用已安装的 agentsight CLI 路径（#13962）
- `docker-admin` 读取顶层 Docker RestartCount 字段（#13958）
- `redis-admin` 使用正确的慢日志阈值（#13955）
- `mysql-admin` 恢复 MariaDB 只读检查（#13953）
- 安装器拒绝通过不安全的符号链接写入配置（#12185）

## [0.9.0] - 2026-12-06

### 新增

- 默认技能包纳入 `docker-admin`，支持单机 Docker/Podman 诊断、受控日志读取、
  经确认且保护 named volume 的清理，以及 compose 生命周期操作；不覆盖
  Kubernetes 与 daemon 配置（#7657）
- 默认技能包纳入 `mysql-admin`，支持 MySQL/MariaDB 实例诊断、锁与慢查询分析、
  索引审计、备份/恢复治理，以及复制与表空间检查；先只读观察，变更须经确认（#7981）
- 默认技能包纳入 `redis-admin`，支持 Redis/Valkey 诊断、内存与淘汰分析、持久化与
  fork 健康检查，以及只读复制观察；限制 key 扫描范围，变更须经确认（#7987）

### 修复

- `install-openclaw` 在已有配置的 JSON 根节点不是对象时拒绝处理，保留原文件且
  不创建备份；正常的对象根节点合并保持不变（#11622）
- `install-openclaw` 在写入或备份配置前拒绝非法的 `plugins` 或 `plugins.allow`
  设置；合法插件列表的顺序与去重行为保持不变（#7774）
- OpenClaw 安装统一解析初始 `PATH` 之外探测到的命令，确保前置检查成功后
  Node.js、npm 与 OpenClaw 子命令能够执行（#11544）
- OpenClaw Shell 包装器支持 `--apikey=value` 与 `--provider=value`，拒绝空值，
  在 `--` 后停止转换，并兼容旧版 Bash 下的无参数调用（#11526）
- OpenClaw gateway、doctor、插件及冒烟检查命令使用 `--config` 选定的配置，
  不再读取无关的默认或继承路径（#7885）
- OpenClaw gateway 清理无法停止其他用户的监听进程时，报告监听 PID、端口与
  `--gateway-port` 指引，不再输出异常堆栈（#11162）
- Claude Code 安装在用户跳过 API Key 配置或标准输入关闭时继续执行；提供 Key
  时仍正常写入并备份设置（#7927）
- Claude Code 的兜底配置与轮换后的 Token 备份以仅所有者可读写的权限创建；
  已有正式设置文件保留用户选择的权限（#7841）
- Claude Code 的 nvm 兜底安装在缺少 curl 时支持 wget，可恢复不完整的 nvm 安装，
  并在下载或 Node.js 配置失败时停止，不再带着不可用的运行时继续执行（#11534）
- QwenPaw 配置保留凭据与模型名中的特殊字符，支持含空格或引号的家目录路径，
  并以仅所有者可读写的权限原子写入 JSON 配置（#11406）
- `setup-mcp` 对根节点不是对象的输入或待检查配置报告清晰错误，不创建或修改
  合并目标；合法对象输入仍可正常使用（#5787）
- `setup-mcp` 对已有的非对象 `mcp` 字段发出警告并重置，对不可读配置清晰报错，
  通过唯一的私有临时文件暂存合并设置，并保留已有目标权限（#11377）
- `setup-mcp` 在非 UTF-8 终端正确输出 Unicode 配置名，同时保留终端配置的
  编码错误处理策略（#9217）
- Hermes 更新在恢复安装器保存的 stash 后正确清理该条目，不删除其他 stash，
  也不再中断已经成功的更新（#5512）
- Hermes 安装保留已经指向预期文件的可执行文件或命令链接，避免自链接与
  符号链接循环（#5517）
- Hermes 安装在提示输入和配置前检查控制终端是否确实可打开，避免后台自动化中
  的终端重定向失败；可用终端中的交互保持不变（#5569）
- `anolisa-guide` 在 HTTP 错误或提取结果为空时保留缓存页面并报告刷新失败，
  使检查器可回退到静态参考资料，不再发布空白错误页面（#11542）
- 抓取的指南保留标题文本、围栏代码块、行内代码及非链接括号表达式，确保 Shell
  示例仍可使用（#11412, #11624）
- 抓取的指南链接与图片保留来源页面的 URL 上下文，在本地缓存中仍可正确引用
  （#4802）
- `anolisa-guide` 在用户或自定义路径安装后，从运行中的技能旁查找内置静态资料，
  不再假定安装在 `/usr/share`（#10737）
- `anolisa-guide` 仅在刷新结果完整且新鲜时接受缓存，否则回退到静态资料；
  刷新超时延长至 420 秒，以适应慢速网络（#9544）
- `anolisa-guide` 选择文档时不再信任来自未来的缓存时间戳，改为刷新或回退（#5739）
- `kernel-dev` 正确提取上游内核版本并选择请求安装的版本，同时报告构建失败，
  不再被日志采集掩盖（#11410）
- `kernel-dev` 环境配置在缺少 gcc 时给出可操作的错误并停止，不再虚报构建环境
  可用（#8508）
- `kernel-dev` 将包含空格或通配符的模块参数完整传给加载器；普通参数行为
  保持不变（#8209）
- `kernel-dev` 在加载与卸载检查中准确区分目标模块和共享前缀的更长模块名（#6641）
- `kernel-dev` 环境检查在临时编译工作区不可用时保留用户的 Makefile 与源码
  （#5737）
- `aliyun-ecs` 指引使用合法的 CLI 输出选项及探测到的实例地域，避免格式参数
  被拒绝或查询硬编码的错误地域（#8512, #10698）
- `sysom-diagnosis` 将安装器连接超时设为 5 秒，不再在端点不可达时等待最多
  1,000 秒；可达端点的下载行为保持不变（#9546）
- raw 包在 C locale 下仍保留 UTF-8 契约文本与文件名，确保归档与 SBOM 清单一致；
  非法 UTF-8 Git 路径会被拒绝并清晰报错（#10747, #10804）

## [0.8.1] - 2026-11-26

### 修复

- `setup-mcp` 技能在已有配置的 JSON 根节点为数组、字符串、数字、布尔值或 `null`
  时拒绝合并，报告错误并保留原文件及权限，不再静默替换其内容。正常的对象根节点合并
  与非法 JSON 的备份恢复行为保持不变；请先修复已有配置，再重试（#10668）

## [0.8.0] - 2026-11-22

### 新增

- 引入发布目录清单 `packaging/released-skills.txt`，统一决定哪些技能目录参与源码安装、
  raw 归档与 RPM 源码包，以及 COSH 扩展对外声明的技能集合。新技能可先留在源码树中
  供手动试用，维护者登记后再进入默认交付（#10023）
- 仓库内 COSH 根级与分类 `cosh-extension.json` 的技能列表由该清单生成
  （`packaging/cosh_manifests.py --write`），与清单不一致时 CI 直接失败（#10023）

### 变更

- `make -C src/os-skills install` 只安装已发布的技能集合，并要求 Python 3.6 及以上；
  写入任何文件前先校验解释器，可用 `PYTHON3=/path/to/python3` 指定（#10023）
- 打包时按清单过滤 OpenClaw 与 Hermes 的适配注册，不再原样复制（#10023）

### 修复

- `setup-mcp` 技能在配置文件无法按 UTF-8 解码时拒绝合并，不再用空配置重写——此前会
  删掉 `mcpServers` 之外的所有设置；语法非法但可解码的文件会先备份为 `<path>.bak`，
  并保留原文件权限与符号链接目标（#9769）
- `install-openclaw` 技能将不可解码的配置报告为 JSON 非法，对不可读的缓存配对文件与
  device-auth 文件改为忽略（device-auth 移到一旁），不再以异常退出（#9769）

## [0.7.0] - 2026-11-12

### 移除

- 为聚焦系统运维，将八个通用技能移出默认技能包，并结束对内置副本的常规维护。
  仍需这些能力的用户可使用上游技能、工具或官方文档：
  - `github` — 通用 GitHub CLI 工作流，参见 GitHub CLI 技能
  - `humanizer` — 写作指导，按需加载上游 Humanizer 技能
  - `image-gen` — 通用图像生成，百炼接入交由使用它的产品维护
  - `pdf-reader` — 通用 PDF 读取，由宿主工具 / PyMuPDF 适配提供
  - `xlsx` — 通用表格，已由 MiniMax XLSX 技能覆盖
  - `regex-mastery` — 通用正则指南，按需加载上游指南
  - `shell-scripting` — 通用 Shell 脚本，由上游项目提供
  - `upgrade-alinux-kernel` — ALinux 专用内核升级，交由发行版维护方
- 移除 `pdf-reader` 与 `xlsx` 的配套回归测试，以及不再使用的 PyMuPDF 测试依赖。
- 从 `alinux-admin` 的依赖列表移除已退场的 `shell-scripting`；其自带的 Shell
  参考文档保持不变。

## [0.6.6] - 2026-11-12

### 变更

- 源码安装会把自身安装的 Skill 目录记录到安装清单中，`make uninstall` 只删除清单
  记录的目录，手动添加或由其他安装器放入的同名 Skill 不再被静默删除；
  `make install` 也不再覆盖未记录的同名目录，除非传入 `REPLACE_UNOWNED=1`。
  本次发布之前安装的集合没有安装清单，首次升级需执行
  `REPLACE_UNOWNED=1 make install`，否则安装与卸载都会报错停止 (#9886)
- 当安装路径仍由 `HOME` 推导时，`make install INSTALL_PROFILE=user` 在 `HOME`
  未设置、为空、为 `/` 或为相对路径时拒绝执行，不再静默写入
  `/.copilot-shell/skills`；显式传入 `PREFIX`、`DATADIR` 和 `SKILLS_DIR` 时仍可在
  没有家目录的环境中安装 (#9886)

### 修复

- `install-openclaw` Skill 以 `0600` 权限写入 `openclaw.json`（其中以明文保存 API
  Key）、其备份、`identity/device-auth.json` 与 `devices/paired.json`，本地其他用户
  不再能读取 operator token，重复执行也不会把加固过的配置权限降回 `0644` (#7846)
- `aliyun-ecs` Skill 中的 `DeleteKeyPairs --KeyPairNames` 示例改为 API 要求的数组
  形式，示例命令不再被参数校验拒绝 (#9547)
- `kernel-dev` Skill 的 `check-env.sh` 不再把 `kernel-build-dir` 伪包混入
  `yum install` 提示，避免 dnf 环境下整条安装事务失败；缺失的软件包与缺失的内核
  构建目录改为分行提示 (#7922)

## [0.6.5] - 2026-11-09

### 变更

- 从源码安装时改为按有效用户 ID 选择安装位置：root 安装到
  `/usr/local/share/anolisa/skills`，其他用户安装到原有的
  `~/.copilot-shell/skills` 目录，使 `build-all` 与升级继续管理同一份技能集合；
  `make uninstall` 使用相同的布局，`make install AWPRJ=` 选择 cosh 原生的系统资源目录 (#9460)
- `install-tokenless` Skill 说明 0.9.2 之后的 tokenless 已将 RTK 链接进二进制：
  npm 包不再单独安装 `rtk`，RTK 以 `tokenless rtk` 运行，源码构建还需要 `git` 与 `patch` (#9461)

### 修复

- `setup-mcp` Skill 中的 `validate_mcp` 会拒绝同时设置多个传输字段的服务，
  也不再接受根节点不是 `mcpServers` 对象的配置 (#4588)
- `xlsx` Skill 可识别包含转义单引号的工作表名，引用工作表中的公式会校验到正确的表，
  不再被误判为错误 (#4210)
- `install-openclaw` Skill 不再将已废弃的 `ownerDisplay` 字段写入生成的 OpenClaw 配置 (#8798)

## [0.6.4] - 2026-11-03

### 修复

- 修正本地兜底文档中的 ws-ckpt skill 和 adapter 脚本路径。

## [0.6.3] - 2026-08-21

### 修复

- RPM 现在提供 `anolisa-component(os-skills)`，当仓库侧组件索引不可用时，
  `anolisa upgrade` 可通过 RPM metadata 为已有 OS Skills 组件解析软件包
  ([#2576](https://github.com/alibaba/anolisa/pull/2576))。

## [0.6.2] - 2026-08-07

- 新增 `ktuner` Skill，支持确定性的内核诊断、调优和回滚。（#1278）
- 从源码和 RPM 安装内容中移除旧版 OpenClaw 与 Hermes adapter 脚本。（#1172）
- 更新 `anolisa-guide`，补充带认证的 Skill Ledger 恢复与篡改检测说明。（#2185）

## [0.6.1] - 2026-07-03

- 重写 `sysom-diagnosis` Skill，并移除旧版 CLI。（#1241）
- 修复 `install-openclaw` Skill 对 OpenClaw gateway 写入范围的验证。（#1205）

## [0.6.0] - 2026-06-29

- 新增 anolisa 组件契约，包括 component.toml、Makefile 和 RPM spec。（#1159）
- 为 `install-openclaw` Skill 新增 OpenClaw bootstrap 指引。（#1051）
- 在启动 gateway 前为 `install-openclaw` Skill 新增模型 endpoint 预检。（#1031）
- 为 `anolisa-guide` Skill 新增静态知识库更新脚本。（#1010）
- 新增 `anolisa-guide` Skill。（#849）
- 修复 uv 和 qwenpaw 安装过程中的阿里云镜像 fallback。（#968）
- 将 `install-claude-code` Skill 的 DashScope proxy URL 更新为新的 Anthropic
  endpoint。（#858）
- 在 OS Skills 中将 `copaw` 重命名为 `qwenpaw`。（#968）

## [0.5.0] - 2026-06-11

- 新增 `anolisa-register` Skill。（#829）

## [0.4.0] - 2026-06-08

- 新增 Agent 安装 Skill 自动安装 Tokenless plugin 的能力。（#731）
- 新增 OpenClaw 依赖项预检。（#719）
- 改进 OpenClaw 非交互式配置流程。（#687）
- 新增 Hermes adapter runner。（#617）
- 新增独立的 ANOLISA adapter 入口。（#549）
- 修复 OpenClaw state dir 路径规范化。（#641）
- 改进 Makefile 安装路径与组件契约。（#541）

## [0.3.0] - 2026-04-26

- 新增 `hermes-agent-install` Skill。（#353）
- 新增 `clawhub-skill-mng` Skill，支持 npm 安装和 YAML 描述匹配。（#315）
- 修复 AgentSight 自定义数据库路径问题，改用默认路径。（#366）
- 修复 AgentSight Token 节省量查询支持。（#355）
- 修复 AgentSight 中断 CLI，并统一使用 `conversation_id` 命名。（#334）

## [0.2.2] - 2026-04-15

- 支持通过 `agentsight` Skill 启用 AgentSight dashboard。（#222）

## [0.2.1] - 2026-04-14

- 使用 MiniMax 开源实现升级 `xlsx` Skill。（#218）
- 将 Skill 描述中的“适用于 alinux4”更新为“适用于 RPM-based Linux”。（#182）

## [0.2] - 2026-04-12

- 新增 `humanizer`、`image-gen`、`pdf-reader` 和 `xlsx` Skill。（#178）
- 新增 `cosh-guide` Skill。（#23）
- 为 `sysom-diagnosis` Skill 新增网络、I/O 和系统负载诊断能力。（#163）
