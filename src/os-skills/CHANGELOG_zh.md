# 更新日志

[English](CHANGELOG.md)

本文档记录 OS Skills 的所有重要变更。

格式基于 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)，
项目遵循 [Semantic Versioning](https://semver.org/spec/v2.0.0.html)。

## [未发布]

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
