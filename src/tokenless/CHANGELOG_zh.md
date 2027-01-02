# 更新日志

[English](CHANGELOG.md)

Tokenless 的所有重要变更都会记录在此文件中。

从 0.7.2 版本开始，发布记录遵循
[Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式。

## [未发布]

### 修复

- L4 solve-rate 分析把 selection、metadata、predictions 和评估报告中不可读、嵌套过深或整数超长的 JSON 文档按无效 JSON 处理：在 stderr 告警并回退或跳过（保留清晰的 `invalid predictions document` 诊断），不再以异常堆栈崩溃（[#18626](https://github.com/agentic-os-org/ANOLISA/pull/18626)）。
- 命令领域分流分类现已识别 npm 和 pnpm 的测试及运行脚本别名（`t`、`tst`、`rum`、`urn`），并在 `npx`、`pnpx`、`npm exec`/`x` 与 `pnpm exec`/`dlx` 之间共享保守的内部运行器解析逻辑（支持 `--offline`/`--prefer-offline` 等已知无值选项与 `--package`/`-p`、`--workspace`/`-w` 等带值选项，遇到 `--call`/`-c` 或未识别选项时保守停止，避免在领域分类或 `exclude_commands` 中误匹配）（[#18296](https://github.com/agentic-os-org/ANOLISA/pull/18296)）。

## [0.9.12] - 2026-12-28

### 修复

- 启用 RTK 建议后，如果同一 Agent 在 DeepSeek Harness 中原样重试建议命令，且所有 RTK 回执都确认输出未变，Tokenless 可再次对输出做无损压缩（[#16964](https://github.com/agentic-os-org/ANOLISA/pull/16964)）。
- AgentScope 2.x 使用内置的 `Write` 和 `Edit` 时无需手动提供 `ToolContract`。AgentScope 1.x 也能识别内置的 Shell、Python 和文件工具（[#15763](https://github.com/agentic-os-org/ANOLISA/pull/15763)）。
- Codex、Copilot Shell、Cosh-NG 和通用适配器能识别含 `llmContent` 或 `returnDisplay` 的序列化工具结果中的 `isError` 标记。Tokenless 会保留嵌套或双重编码 JSON 错误中的诊断行（[#12362](https://github.com/agentic-os-org/ANOLISA/pull/12362)、[#12704](https://github.com/agentic-os-org/ANOLISA/pull/12704)）。
- 按需启用混合内容压缩后，Tokenless 会保留识别出的源代码，包括形似 JSON 数组的 Python 列表（[#12746](https://github.com/agentic-os-org/ANOLISA/pull/12746)）。
- 当同一元素带有多个引用时，Tokenless 原样保留 Playwright 快照和 `browser_find` 结果。`browser_find` 摘要前后的空行不再阻止压缩（[#12686](https://github.com/agentic-os-org/ANOLISA/pull/12686)、[#12706](https://github.com/agentic-os-org/ANOLISA/pull/12706)）。
- HTML 压缩会保留结束标签之后的缩进和空行。JSON 字符串开头的 `<!doctype html5>` 等相似声明会保留为原文（[#12700](https://github.com/agentic-os-org/ANOLISA/pull/12700)、[#12756](https://github.com/agentic-os-org/ANOLISA/pull/12756)）。
- Selective Claw 在缩短备用预览时保留完整的 emoji 和组合字符（[#12701](https://github.com/agentic-os-org/ANOLISA/pull/12701)）。
- L2 基准测试采用最后指定的 `--categories` 和 `--n` 值。L4 求解率分析会指出分片间的重复任务，报告生成器会拒绝将未提交预测的任务计为已解决的评分（[#12149](https://github.com/agentic-os-org/ANOLISA/pull/12149)、[#12462](https://github.com/agentic-os-org/ANOLISA/pull/12462)、[#12624](https://github.com/agentic-os-org/ANOLISA/pull/12624)）。

### 变更

- L4 分析和配对报告会跳过重复计算，比较口径保持不变（[#13692](https://github.com/agentic-os-org/ANOLISA/pull/13692)、[#13659](https://github.com/agentic-os-org/ANOLISA/pull/13659)）。

## [0.9.11] - 2026-12-23

### 升级说明

- **QwenPaw** 安装脚本升级受管插件时会备份整个旧目录。从 0.9.10 或更早版本升级时，若 `make setup` 提示 `ownership is unverified` 并停止，请先检查该目录。确认之前使用的是自带脚本后，在 `src/tokenless` 目录下沿用原安装设置，执行一次 `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1 make qwenpaw-install`。个人文件保留在脚本打印的备份目录中。重启 QwenPaw 加载新插件。之前使用 `anolisa adapter enable tokenless qwenpaw` 的用户请继续用该命令升级（[#11364](https://github.com/agentic-os-org/ANOLISA/pull/11364)）。

### 修复

- pytest 详细日志保留跳过的测试及其原因。启用 Shell 恢复后，带有 `[ 1/30]` 等计数进度的通过记录可再次压缩（[#14473](https://github.com/agentic-os-org/ANOLISA/pull/14473)、[#15046](https://github.com/agentic-os-org/ANOLISA/pull/15046)）。
- 启用 Stash 时，`tokenless compress-schema` 会保留规范化后不超过 256 个字符的函数描述和不超过 160 个字符的参数描述，避免过早截断和多余的 Stash 写入（[#14926](https://github.com/agentic-os-org/ANOLISA/pull/14926)）。
- Hermes 根据退出码识别失败的终端命令，保持工具结果的 JSON 格式有效，并保留全部待办事项（[#14493](https://github.com/agentic-os-org/ANOLISA/pull/14493)）。
- Claude Code、Qoder CLI 和 QwenWork 保留多模态 MCP 结果及压缩后的文本块结构，写入和编辑确认信息保持完整。Qoder CLI 保留 Bash 诊断信息，QwenWork 保留 macOS 上较长的 Bash 预览及指向完整输出的引用（[#14485](https://github.com/agentic-os-org/ANOLISA/pull/14485)、[#12232](https://github.com/agentic-os-org/ANOLISA/pull/12232)）。
- npm 无法核实原生平台包版本完全匹配时，会在更新启动器或共享适配器前停止安装。重新安装时启用可选依赖即可获取匹配的二进制文件（[#15003](https://github.com/agentic-os-org/ANOLISA/pull/15003)）。
- 较长的市场列表不再导致 Claude Code 重复注册或 Codex 漏掉已注册的市场。即使卸载助手缺失，卸载 RPM 也会保留本地 QwenPaw 文件（[#12820](https://github.com/agentic-os-org/ANOLISA/pull/12820)、[#12479](https://github.com/agentic-os-org/ANOLISA/pull/12479)）。
- L4 解题率分析将评分出错或缺少评分结论的已提交补丁列为未评分。无效的结束时间不会单独导致待完成的运行被判为失败，报告也不再显示负耗时。工具结果提取脚本会将无效的 `--since` 值报告为参数错误（[#11366](https://github.com/agentic-os-org/ANOLISA/pull/11366)、[#12817](https://github.com/agentic-os-org/ANOLISA/pull/12817)、[#14369](https://github.com/agentic-os-org/ANOLISA/pull/14369)、[#14899](https://github.com/agentic-os-org/ANOLISA/pull/14899)）。

## [0.9.10] - 2026-12-19

### 新增

- PostTool 默认无损精简标准英文 `git status` 输出，并精简 `git log` 和 `git show --stat`。宿主支持恢复时，大段日志还可折叠提交正文。设置 `TOKENLESS_VCS_STATUS_ENABLED=0` 或 `TOKENLESS_VCS_LOG_ENABLED=0` 可分别关闭对应功能（[#12050](https://github.com/agentic-os-org/ANOLISA/pull/12050)、[#12246](https://github.com/agentic-os-org/ANOLISA/pull/12246)）。
- Git 差异压缩支持 `--no-prefix` 补丁。启用 Stash 且宿主支持恢复时，Agent 可以逐文件取回被折叠的锁文件、生成文件、二进制补丁和被整段删除的大文件内容（[#12083](https://github.com/agentic-os-org/ANOLISA/pull/12083)、[#12053](https://github.com/agentic-os-org/ANOLISA/pull/12053)、[#12516](https://github.com/agentic-os-org/ANOLISA/pull/12516)）。
- Vitest 日志可折叠连续通过或跳过的测试，保留失败详情和汇总。搜索结果压缩支持 Windows 盘符路径，编译器诊断仍交由构建日志压缩器处理（[#11574](https://github.com/agentic-os-org/ANOLISA/pull/11574)、[#13570](https://github.com/agentic-os-org/ANOLISA/pull/13570)）。

### 变更

- 从 DSH `0.3.0-rc.3` 开始，0.3 系列配置也能加载 Tokenless 插件。DSH、Cosh-NG 和 Claude Code 更准确地识别宿主的命令输出格式。Claude Code 可以压缩单个 MCP 文本块内的 Playwright 快照，并保留文本块结构（[#13771](https://github.com/agentic-os-org/ANOLISA/pull/13771)、[#13470](https://github.com/agentic-os-org/ANOLISA/pull/13470)、[#11095](https://github.com/agentic-os-org/ANOLISA/pull/11095)）。
- Protocol v2 支持从只读 Stash 取回数据，查找时不会创建缺失的数据库。打开大型 Stash 时无需扫描所有缓存内容。在 Unix 上，RTK 统计和命令记录数据库仅限所有者访问（[#13832](https://github.com/agentic-os-org/ANOLISA/pull/13832)、[#9921](https://github.com/agentic-os-org/ANOLISA/pull/9921)、[#13387](https://github.com/agentic-os-org/ANOLISA/pull/13387)、[#13879](https://github.com/agentic-os-org/ANOLISA/pull/13879)）。
- L1 报告可按压缩类型单独计量，L2 报告展示质量检查覆盖率。L3 分开统计不同场景组，L4 比较时排除评测备份和归属有争议的用量（[#10236](https://github.com/agentic-os-org/ANOLISA/pull/10236)、[#12129](https://github.com/agentic-os-org/ANOLISA/pull/12129)、[#12144](https://github.com/agentic-os-org/ANOLISA/pull/12144)、[#12453](https://github.com/agentic-os-org/ANOLISA/pull/12453)、[#11821](https://github.com/agentic-os-org/ANOLISA/pull/11821)）。

### 修复

- JSON 压缩保留含重复对象键的原文。输入中的整数超出 64 位有符号或无符号整数的表示范围时，Tokenless 跳过 TOON 编码。解析会导致数值约束舍入时，Schema 压缩保留原文（[#12180](https://github.com/agentic-os-org/ANOLISA/pull/12180)、[#13617](https://github.com/agentic-os-org/ANOLISA/pull/13617)、[#12535](https://github.com/agentic-os-org/ANOLISA/pull/12535)）。
- `tokenless stats enable` 和 `tokenless stats disable` 仅修改 `stats_enabled`，保留符号链接，遇到无效配置时不改动原文件。`tokenless stats diff` 遇到无法读取的记录会报错，避免比较不完整的会话。SLS 会标明试运行的预估节省量（[#12502](https://github.com/agentic-os-org/ANOLISA/pull/12502)、[#13490](https://github.com/agentic-os-org/ANOLISA/pull/13490)、[#12542](https://github.com/agentic-os-org/ANOLISA/pull/12542)、[#12291](https://github.com/agentic-os-org/ANOLISA/pull/12291)）。
- 共享钩子保留宿主明确报告的错误。Qwen Code 识别序列化工具响应中的错误，QwenPaw 读取命令失败标头，QwenWork 可以处理携带额外元数据的命令结果（[#10152](https://github.com/agentic-os-org/ANOLISA/pull/10152)、[#11782](https://github.com/agentic-os-org/ANOLISA/pull/11782)、[#13012](https://github.com/agentic-os-org/ANOLISA/pull/13012)、[#13093](https://github.com/agentic-os-org/ANOLISA/pull/13093)）。
- Codex 安装前检查插件市场冲突，清理时保留本地文件。Qwen Code 在保存失败时保护原有设置，手动卸载时保留其他扩展（[#12885](https://github.com/agentic-os-org/ANOLISA/pull/12885)、[#11353](https://github.com/agentic-os-org/ANOLISA/pull/11353)、[#12839](https://github.com/agentic-os-org/ANOLISA/pull/12839)）。
- Hermes 和 OpenClaw 清理时，如无法确认可安全移除插件，会保留本地插件文件。QwenPaw 卸载脚本在删除前核对已安装的插件包，保留无关插件（[#12168](https://github.com/agentic-os-org/ANOLISA/pull/12168)、[#12883](https://github.com/agentic-os-org/ANOLISA/pull/12883)、[#10931](https://github.com/agentic-os-org/ANOLISA/pull/10931)）。
- Selective Claw 在缓存丢失后仍按已发布的范围召回内容，归档时对齐对话轮次，并重试临时摘要（[#9277](https://github.com/agentic-os-org/ANOLISA/pull/9277)、[#11820](https://github.com/agentic-os-org/ANOLISA/pull/11820)、[#11833](https://github.com/agentic-os-org/ANOLISA/pull/11833)）。

## [0.9.9] - 2026-12-06

### 新增

- PostTool 支持带颜色的 Git diff、`git show`、`git log -p`、内联 `git format-patch`、合并与子模块 diff、二进制变更摘要，以及 `diff -u` 或 `diff -ru` 输出的统一 diff。可无 Stash 移除含义明确的颜色边框序列；裁剪上下文及可恢复的颜色清理需要 Stash 和受支持的恢复路径，含义不明确的颜色序列与不支持的区段保留原始内容（[#11422](https://github.com/agentic-os-org/ANOLISA/pull/11422)）。
- Playwright MCP `browser_find` 结果可压缩为可恢复的表格，保留元素 ref、共享 URL 图例与匹配块编号，受现有浏览器快照压缩开关控制（[#10553](https://github.com/agentic-os-org/ANOLISA/pull/10553)）。
- 可基于选定的 L1–L4 基准测试产物离线生成产品报告和对比报告，无需调用模型。L3 新增独立 Tokenless 生产路径及显式恢复证据模式，独立的 L3 Rust 运行器仍存在已知构建问题（[#10239](https://github.com/agentic-os-org/ANOLISA/pull/10239)、[#10238](https://github.com/agentic-os-org/ANOLISA/pull/10238)）。

### 变更

- QwenPaw 将此前未列入显式契约的 MCP 工具、Skill、自定义插件及其他工具结果作为 API 响应交给 Core，支持结构化输出压缩及 `tokenless_retrieve` 恢复。显式文件读取、媒体及上下文回溯工具继续透传，Shell 工具保留原有命令处理行为（[#11154](https://github.com/agentic-os-org/ANOLISA/pull/11154)）。
- CLI 和 Python SDK 的统计摘要新增 `summary_scope`；仅选择部分记录时省略恢复成本与净节省量。完整历史摘要保留原有归因字段（[#8869](https://github.com/agentic-os-org/ANOLISA/pull/8869)）。

### 修复

- 独立命令 `tokenless compress-response` 和 `tokenless compress-schema` 在应使用的 Stash 无法打开或写入时保留完整内容，包括 SQLite 插入未影响任何记录的情形。后端诊断仍然可见，成功存储的原文仍可恢复（[#11317](https://github.com/agentic-os-org/ANOLISA/pull/11317)）。
- 统计记录为新输出的 Stash 产物标记实际使用的压缩器，包括重复引用的 Schema 恢复记录。历史记录保留（[#10941](https://github.com/agentic-os-org/ANOLISA/pull/10941)、[#8870](https://github.com/agentic-os-org/ANOLISA/pull/8870)）。
- Qoder、OpenCode、QwenWork、Claude Code 和 Cosh-NG 的共享 PreTool Hook 在无法使用 Stash 恢复时允许构建和测试命令走 RTK 路由。Hermes 使用原生整数 Shell 退出码推断状态，避免将非 Shell JSON 字段误判为失败（[#11043](https://github.com/agentic-os-org/ANOLISA/pull/11043)）。
- 同时包含表格、正文、标题或代码块的 Markdown 文档可进入混合内容压缩流程，独立 GFM 表格保留表格处理行为（[#10550](https://github.com/agentic-os-org/ANOLISA/pull/10550)）。
- Selective Claw 按本地 token 估算预算组装摘要，保留近期完整对话轮次，对超出预算的受保护尾部报错，同时加速旧版轮次迁移，并允许使用已知旧版 FTS 触发器的繁忙归档打开后续再尝试可选升级（[#9394](https://github.com/agentic-os-org/ANOLISA/pull/9394)、[#10438](https://github.com/agentic-os-org/ANOLISA/pull/10438)、[#10875](https://github.com/agentic-os-org/ANOLISA/pull/10875)）。
- Adapter 检测支持 HOME 未设置的情况，保留 OpenClaw 和 Hermes 显式配置的状态目录路径，包括根目录以及以换行符结尾的路径。Codex 检测忽略相对 HOME 路径（[#8692](https://github.com/agentic-os-org/ANOLISA/pull/8692)、[#8941](https://github.com/agentic-os-org/ANOLISA/pull/8941)）。
- Qoder 安装独立校验用户级注册，不受其他作用域影响。Qwen Code 卸载报告残留注册并保留资源供重试。npm 安装在辅助 Adapter 清理失败时仍保留原生 CLI 可用性；npm 卸载未完成且记录的可执行文件仍存在时保留 PATH 条目（[#10927](https://github.com/agentic-os-org/ANOLISA/pull/10927)、[#10921](https://github.com/agentic-os-org/ANOLISA/pull/10921)、[#10924](https://github.com/agentic-os-org/ANOLISA/pull/10924)、[#10940](https://github.com/agentic-os-org/ANOLISA/pull/10940)）。
- L4 基准测试分析支持带 glob 特殊字符的运行与评估路径、带特殊字符的 SQLite 证据路径、仅含文件名的输出路径，并正确标记重叠的测试区段。无效的重复实验选择保留现有报告，使用 `--since` 提取代理日志时排除缺失或无效时间戳的记录（[#10619](https://github.com/agentic-os-org/ANOLISA/pull/10619)、[#10896](https://github.com/agentic-os-org/ANOLISA/pull/10896)、[#10579](https://github.com/agentic-os-org/ANOLISA/pull/10579)、[#10622](https://github.com/agentic-os-org/ANOLISA/pull/10622)、[#11332](https://github.com/agentic-os-org/ANOLISA/pull/11332)、[#11471](https://github.com/agentic-os-org/ANOLISA/pull/11471)、[#11459](https://github.com/agentic-os-org/ANOLISA/pull/11459)）。

## [0.9.8] - 2026-11-27

### 新增

- PostTool 可压缩可识别的详细模式 CMake、Ninja 和 GNU Make C/C++ 构建日志中的重复参数与路径，无需写入 Stash。编译器诊断和构建失败信息仍然可见（[#10710](https://github.com/agentic-os-org/ANOLISA/pull/10710)）。
- 宿主支持输出替换并提供退出码时，PostTool 可压缩符合条件的失败 Shell 输出并保留失败诊断。省略日志记录需要 Stash 和受支持的恢复路径。发送新增可选字段的 Protocol v2 调用方须先升级 Core，或同步升级（[#10711](https://github.com/agentic-os-org/ANOLISA/pull/10711)、[#10775](https://github.com/agentic-os-org/ANOLISA/pull/10775)）。
- 可用 `rtk_rollout` 按命令域配置 RTK 路由，用 `exclude_commands` 按命令前缀同时跳过 PreTool 改写和 PostTool 压缩。CLI 和 Python SDK 都读取 `~/.tokenless/config.json` 中的配置，并支持环境变量覆盖（[#10848](https://github.com/agentic-os-org/ANOLISA/pull/10848)）。
- 可用 `tokenless stats prune` 手动执行保留策略，用 `tokenless stats compact` 回收数据库空间。`tokenless stats status` 会显示生效的保留期限及其来源（[#10780](https://github.com/agentic-os-org/ANOLISA/pull/10780)）。

### 变更

- 本地统计记录默认保留 30 天，保存的压缩前后正文默认保留 7 天。要长期保留现有历史，请在升级前将 `stats_retention_days` 和 `stats_text_retention_days` 设为 `0`。对应的环境变量 `TOKENLESS_STATS_RETENTION_DAYS` 和 `TOKENLESS_STATS_TEXT_RETENTION_DAYS` 也支持设为 `0`。数据库整理可截断统计 WAL，大批量清理过期 Stash 时可对其 WAL 执行检查点，并保留只读恢复能力（[#10780](https://github.com/agentic-os-org/ANOLISA/pull/10780)）。
- Hermes 和 DeepSeek Harness 默认关闭 PreTool RTK 的阻止并建议模式。Hermes 可设置 `TOKENLESS_HERMES_PRETOOL_RTK=1`，DeepSeek Harness 可设置 `rtkEnabled: true` 来启用该模式。PostTool 移除了单独的 `[tokenless:env]` 归因提示（[#10775](https://github.com/agentic-os-org/ANOLISA/pull/10775)）。
- **统一源码安装的破坏性变更：** 选择 AW 时安装 Tokenless Core 及其 AW Provider。同时选择 `cosh-ng` 可安装原生 Cosh 扩展。需要完整的独立适配器时，请单独选择 Tokenless，且不要选择 AW（[#9736](https://github.com/agentic-os-org/ANOLISA/pull/9736)）。

### 修复

- `tokenless stats clear` 的交互确认要求输入和输出均连接终端。自动化可使用 `--yes`（[#10104](https://github.com/agentic-os-org/ANOLISA/pull/10104)）。
- Core 返回的操作类型或协议版本不符合预期时，Python SDK 保留原始 PreTool 参数（[#10217](https://github.com/agentic-os-org/ANOLISA/pull/10217)）。
- macOS 上的 `TOKENLESS_SLS_PATH` 接受 `/tmp`、`/private/tmp` 和 `/private/var/log` 下受支持的路径，环境检查无需 Linux 的 `/proc` 即可报告文件读取权限（[#10530](https://github.com/agentic-os-org/ANOLISA/pull/10530)）。
- Selective Claw 会回滚失败的 SQLite 启动迁移以便重试，保存摘要时会跳过未变更消息正文的重建索引（[#10418](https://github.com/agentic-os-org/ANOLISA/pull/10418)、[#10263](https://github.com/agentic-os-org/ANOLISA/pull/10263)）。
- 预构建 wheel 校验要求包内仅包含一个与目标平台匹配且可导入的原生 SDK 扩展（[#10847](https://github.com/agentic-os-org/ANOLISA/pull/10847)）。

## [0.9.7] - 2026-11-22

### 新增

- PostTool 无需 Stash 即可压缩可识别的串行和并行 CTest 输出中的重复记录。压缩后的输出保留测试顺序、编号、名称、状态、用时、失败诊断和汇总。([#10342](https://github.com/agentic-os-org/ANOLISA/pull/10342))
- PostTool 无需 Stash 即可压缩可识别的 Ninja 和非详细模式 CMake Unix Makefiles 输出中的重复构建步骤。压缩后的输出保留步骤计数、目标路径、编译器诊断和构建失败信息。([#10383](https://github.com/agentic-os-org/ANOLISA/pull/10383))
- PostTool 可将 Playwright MCP 无障碍快照压缩成表格，并保留浏览器操作所需的元素 ref。压缩要求宿主支持文本替换和 Stash 恢复，可用 `tokenless retrieve <hash>` 取回完全一致的原文。Chrome DevTools MCP 快照原样透传。该功能默认启用，并在 Protocol v2 中新增 `browser_snapshot` 内容类型和 `browser_snapshot_reduction` 操作。如果客户端严格校验响应字段的取值，请同时升级 Core 和 Python SDK。设置 `TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` 或 Python SDK 的 `browser_snapshot_enabled=False` 可关闭该功能，使快照响应兼容旧版解析器。([#10439](https://github.com/agentic-os-org/ANOLISA/pull/10439))

### 修复

- 当运行目录路径包含方括号等 glob 字符时，L4 可复现性报告会读取指定的运行目录。([#10270](https://github.com/agentic-os-org/ANOLISA/pull/10270))

## [0.9.6] - 2026-11-19

### 新增

- PostTool 无需 Stash 即可压缩可识别的 Maven 和 Gradle 日志中的重复记录。压缩后的输出保留记录顺序、下载或任务详情以及构建诊断。由命令和退出状态标记的日志在没有适用的排版压缩且宿主支持恢复时，仍可精简进度记录并保留恢复能力。([#9975](https://github.com/agentic-os-org/ANOLISA/pull/9975)、[#10249](https://github.com/agentic-os-org/ANOLISA/pull/10249))
- 设置 `TOKENLESS_MIXED_CONTENT_ENABLED=1`，即可压缩其他压缩策略未处理的 PostTool 输出中嵌入的 JSON、CSV 和 TSV 围栏代码块，以及括号配对、无围栏的 JSON 文档。周围文本逐字节保留。该功能默认关闭，Python 调用方可通过 `mixed_content_enabled` 覆盖环境变量设置。([#9370](https://github.com/agentic-os-org/ANOLISA/pull/9370))

### 变更

- JSON 中符合条件的 HTML 字符串可混合使用 Markdown 和保留的标记，包括内联 SVG、JSON 数据脚本、语义属性和包含未分类内联样式的子树。可能影响可见性或其他元素的样式仍会使原始字符串保持原样。恢复可逐字节取回原始 HTML。([#10068](https://github.com/agentic-os-org/ANOLISA/pull/10068)、[#10183](https://github.com/agentic-os-org/ANOLISA/pull/10183))
- 在 macOS 上，QwenWork 使用原始参数执行普通 shell 命令。PreTool 处理独立的 `tokenless retrieve <hash>` 命令，并在可用时将其路由到插件内置的 CLI 和同一个 Stash。恢复路径不可用时，工作区 Shell 和插件私有运行环境使用无损压缩。([#10289](https://github.com/agentic-os-org/ANOLISA/pull/10289))

### 修复

- 当模型收到的结果同时减少字符数和估算 Token 数时，QwenWork 将符合条件的单流 Bash 输出替换为纯文本。失败、多流和多模态结果保留原始输出。([#10042](https://github.com/agentic-os-org/ANOLISA/pull/10042))
- `tokenless retrieve <hash>` 以只读模式打开已有的 Stash，并在数据库缺失时报告其路径。更新后的 Stash 写入方保留 SQLite 附属文件，以便之后在只读目录中读取。如果旧版写入方留下的 Stash 缺少附属文件，请先用新版插件或 CLI 执行一次写入同一 Stash 的压缩，再重试沙箱中的恢复命令。([#10289](https://github.com/agentic-os-org/ANOLISA/pull/10289))
- 打包校验遇到清单、安装契约或生成的依赖文件包含无法解码的 UTF-8 时，会报告文件路径和解码错误。([#9769](https://github.com/agentic-os-org/ANOLISA/pull/9769))

## [0.9.5] - 2026-11-12

### 新增

- JSON 工具结果可以将受支持的 HTML 字符串值渲染为紧凑的 Markdown 视图，同时保留周围的字段、类型、数字及记录顺序。每次替换都要求视图能够节省 Token 且原文成功写入 Stash，恢复提示可取回完全一致的原始字符串。不受支持或可能隐藏内容的值保持原样；文件读取输出不参与此转换。沿用现有的 `TOKENLESS_HTML_EXTRACTION_ENABLED` 开关控制（[#9757](https://github.com/agentic-os-org/ANOLISA/pull/9757)）。
- PostTool 可以在无需恢复能力时压缩可识别的原始 `pnpm install` 输出中的更新通知、依赖列表和装饰线，保留其中的事实但不保留原始排版。有恢复能力时还可缩减较长的进度序列；遇到未知输出则保留剩余日志。PreTool 命令改写保持不变（[#9791](https://github.com/agentic-os-org/ANOLISA/pull/9791)）。
- OpenClaw 注册会话范围内的原文恢复能力，并在上下文压缩后撤销旧的恢复授权。DeepSeek Harness 可以请求经过审计的 RTK 重试，无需修改宿主已批准的工具参数；实际可用性仍取决于宿主的输出替换及恢复能力（[#9633](https://github.com/agentic-os-org/ANOLISA/pull/9633)）。

### 变更

- 默认启用可恢复的 Git diff 压缩；设置 `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` 可禁用。Python SDK 的默认配置现在遵循全局压缩、搜索路径共享、HTML 提取和 diff 压缩环境开关；显式配置值优先（[#9633](https://github.com/agentic-os-org/ANOLISA/pull/9633)）。
- POSIX Python PreTool Hook 每次改写少启动一个 Tokenless 进程，同时保留超时、响应校验及失败时的透传行为。适配器与 Core 仍须版本匹配；Windows 沿用原有的进程管理方式（[#9789](https://github.com/agentic-os-org/ANOLISA/pull/9789)）。

### 修复

- 较短的 Shell 日志现在可以进入对应领域的压缩器，Cosh-NG 获得符合其宿主协议的字符串替换。缺失适配器和不受支持的 Schema Hook 直接透传，不借用其他宿主的协议（[#9633](https://github.com/agentic-os-org/ANOLISA/pull/9633)）。
- Qoder Bash 结果缺少 `stdout` 或其值不是字符串时保持原样，不再暴露会丢失 `stderr` 或元数据的替换结果；有效字符串替换继续保留结果封装（[#9893](https://github.com/agentic-os-org/ANOLISA/pull/9893)）。
- HTML 页面渲染保留浏览器可见的代码换行、链接边缘空格和表头表尾位置。有序列表遵循 `start`、列表项 `value`、空项及 `reversed`；列表项之间的内容不占用编号，`center` 独立成块。字母和罗马数字标记仍以数字显示；JSON 内 HTML 继续采用更严格的校验，无法准确表达的列表保持原样（[#9757](https://github.com/agentic-os-org/ANOLISA/pull/9757)、[#9799](https://github.com/agentic-os-org/ANOLISA/pull/9799)）。
- 多个会话并发首次打开 Stash 数据库时，会在忙等待超时内等待并重试 WAL 初始化，不再因数据库锁错误立即失去可恢复压缩能力（[#9757](https://github.com/agentic-os-org/ANOLISA/pull/9757)）。
- `tokenless rtk -- <command>`（包括 `-- --version` 和 `-- --help`）会消费命令前的选项结束标记，不再尝试执行 `--`。单独的 `tokenless rtk --` 返回缺少命令的用法错误；命令名之后的分隔符保留原有含义（[#9866](https://github.com/agentic-os-org/ANOLISA/pull/9866)）。
- 可选的 Selective-Claw 插件在 SQLite 仍可回滚时，回滚失败的启动及历史协调消息导入批次，避免已导入的部分前缀使重试跳过剩余历史。已有的不完整历史不会被修复；清理失败会与原始错误一起报告（[#9835](https://github.com/agentic-os-org/ANOLISA/pull/9835)）。
- Codex 适配器安装在未设置 `HOME` 时，不再因未绑定变量中止或误用根目录下的 marketplace 路径。二进制安装要求显式前缀或有效主目录；没有可用根路径时会报告跳过 marketplace 注册，dry-run 预览仍不写入文件（[#8795](https://github.com/agentic-os-org/ANOLISA/pull/8795)）。

## [0.9.4] - 2026-11-06

### 变更

- **源码安装的不兼容变更：** `make install`、框架注册和卸载现在默认使用 `AWPRJ=anolisa`，将适配器和扩展放入 ANOLISA 共享命名空间。要保留或卸载已有的独立安装，请显式传入 `AWPRJ=`，并沿用安装时的 profile 和路径覆盖。安装会拒绝覆盖其他安装拥有的资源；卸载会保留这些资源并发出警告。RPM/raw 布局和运行时配置路径保持不变（[#9462](https://github.com/agentic-os-org/ANOLISA/pull/9462)）。

### 修复

- JSON 深度限制现在保留数字、布尔值和 null 叶子的原始类型，不再将其替换为字符串标记。这些叶子不再写入 Stash，也不再计入截断次数；对象、数组和字符串沿用原有的深度限制行为（[#7743](https://github.com/agentic-os-org/ANOLISA/pull/7743)）。
- 可识别的原生 `grep` 和 `rg` 调用现在绕过 RTK 改写，PostTool 仅使用无损搜索压缩，包括受支持的包装命令和包含这些调用的复合命令。每条收到的匹配记录均会保留；搜索压缩被禁用、格式不受支持或无法节省时，即使启用 `force_json` 也保留原始输出。无法识别搜索边界的混合命令输出同样保持原样，因此结果可能更大（[#9615](https://github.com/agentic-os-org/ANOLISA/pull/9615)）。
- Qoder 原生 Bash 压缩现在仅替换字符串 `stdout`，包括较短或为空的值，保留 `stderr`、退出状态及所有其他结果字段（[#9615](https://github.com/agentic-os-org/ANOLISA/pull/9615)）。
- macOS 上的 QwenWork 即使在模型 Shell 中没有全局 `tokenless` 命令，也能通过插件私有可执行文件取回 Stash 原文。独立的 `tokenless retrieve <HASH>` 调用沿用 Hook 的数据目录和会话标识，恢复后的输出不会再次压缩。恢复能力要求私有可执行文件、有效状态目录和已注册的改写 Hook；Windows 和其他宿主保持原有行为（[#9622](https://github.com/agentic-os-org/ANOLISA/pull/9622)）。
- AgentScope 1.x 和 2.x 在可选的 PostTool 压缩失败时保留完整工具结果，包括协议错误和 SDK Wheel 签名不兼容。适配器会记录失败，不向调用方暴露部分替换文本或恢复提示；取消信号仍会向上传播（[#8928](https://github.com/agentic-os-org/ANOLISA/pull/8928)）。

## [0.9.3] - 2026-11-05

### 新增

- `tokenless rtk` 在 `tokenless` 可执行文件内运行带 Tokenless 补丁的 RTK v0.49.0；`tokenless rtk --version` 输出内置的版本（[#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)）。

### 变更

- **不兼容变更：** npm、RPM（`tokenless-core`）、ANOLISA raw、Windows ZIP 和 Python Wheel 软件包只提供 `tokenless`，不再安装单独的 `rtk`。PreTool 将命令改写为 `tokenless rtk <命令>`，并以绝对路径指向正在运行的 `tokenless`，因此改写和执行使用同一个 RTK 构建；它不再在 `PATH` 中查找 `rtk`。直接调用 `rtk` 的脚本需改为调用 `tokenless rtk`。升级会删除早期 Tokenless 版本安装的 `rtk` 辅助程序及其链接，保留单独安装的 RTK（[#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)）。
- **Rust 调用方的不兼容变更：** 移除 `TokenlessRuntime::pre_tool`。短生命周期进程继续使用 `dispatch_with_store`；长期运行的宿主改为运行 `tokenless compress`，因为 RTK 假定每条命令对应一个进程（[#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)）。
- Python SDK 的 `pre_tool()` 改为运行内置的 `tokenless compress`，不再运行 `rtk rewrite`。超时或子进程失败时，现在记录一条警告并原样返回参数，不再抛出 `TokenlessError`，工具调用仍会执行（[#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)）。
- PreTool 改写的时限仍为 5 秒。超时时，RTK 启动的进程（例如卡住的 `git`）现在随改写一起结束（[#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)）。
- 所有框架集成都通过单一的 `tokenless` 可执行文件运行 RTK。Claude Code、Qwen Code、Qoder CLI、QwenWork、OpenCode、Cosh-NG、OpenClaw 和 Hermes 原本就通过 `tokenless compress` 改写，现在得到的是 `tokenless rtk` 命令。Codex PreToolUse Hook 原先直接运行 `rtk rewrite`，现在同样通过 `tokenless compress` 改写；QwenPaw 和 AgentScope 则经 Python SDK 完成改写。Claude Code 和 Qwen Code 的检测以及 QwenWork 的安装不再要求 `rtk`。Hermes 将 `tokenless rtk` 包装视为 RTK 产生的输出，不再识别单独的 `rtk` 包装。DeepSeek Harness 只压缩工具结果，不受影响（[#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)）。
- 从源码构建（包括 curl 安装器的源码构建路径）需要 Rust 1.91 或更高版本，还需要 `git` 和 `patch` 来获取固定版本的 RTK 源码并打补丁。已有的 `third_party/rtk` 检出若来自其他补丁集会被拒绝，执行一次 `just clean-rtk` 即可重新创建（[#9279](https://github.com/agentic-os-org/ANOLISA/pull/9279)、[#9281](https://github.com/agentic-os-org/ANOLISA/pull/9281)、[#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)）。
- ANOLISA raw 软件包要求 ANOLISA 0.3.21 或更高版本，由它提供 Tokenless 的发现注册表（[#9351](https://github.com/agentic-os-org/ANOLISA/pull/9351)）。

### 修复

- HTML 渲染处理代码块中较长的反引号序列时，不再为每种可能的围栏长度重复扫描，避免耗尽 PostTool 的时间预算。渲染内容和恢复行为不变（[#9396](https://github.com/agentic-os-org/ANOLISA/pull/9396)）。
- PreTool 和 PostTool 识别 QwenWork 的限定工作区 Shell 名称 `mcp__qw-builtin__mcp__workspace__bash`，其纯文本结果可进入现有压缩路径，JSON 正文也可使用 TOON（[#9459](https://github.com/agentic-os-org/ANOLISA/pull/9459)）。

## [0.9.2] - 2026-11-05

### 变更

- 可通过 core 和 plugins RPM 分别选择安装命令行程序与框架集成。
- adapter 的注册和卸载使用所选的安装路径。

## [0.9.1] - 2026-10-29

### 修复

- Qoder 压缩 stdout 时保留原生 Bash 结果封装，保留退出状态和遥测字段，不再将它们序列化到模型文本中。其他结果形态保持原有替换行为（[#9226](https://github.com/agentic-os-org/ANOLISA/pull/9226)）。
- 可识别的 `head` 和 `tail` 命令现在保持原生执行，包括受支持的包装命令和包含它们的复合命令，从而保留请求的行范围。显式 RTK 调用和自定义 RTK 包装前缀保持原有行为（[#9226](https://github.com/agentic-os-org/ANOLISA/pull/9226)）。
- QwenWork 工作区 Hook 默认使用系统用户的 `~/.tokenless` 目录，并遵循绝对路径的 `TOKENLESS_DATA_DIR`，在工作目录变化时仍将状态保存在同一位置。已有工作区历史不会自动迁移。安装和检测命令会报告解析后的目录，并说明 Shell 沙箱权限可能导致 RTK 统计和执行凭据无法保存（[#9215](https://github.com/agentic-os-org/ANOLISA/pull/9215)）。
- unittest 和 Django 的详细测试日志现在可以压缩重复的成功测试记录，同时保留汇总、非通过结果、异常堆栈和数据库初始化输出。原文仍可恢复，多行描述和未知输出保持原样（[#9083](https://github.com/agentic-os-org/ANOLISA/pull/9083)）。
- HTML 表格中的 `rowspan="0"` 现在延伸到当前行组末尾，并使单元格保持在正确的列标题下。原始页面仍可逐字节恢复（[#9012](https://github.com/agentic-os-org/ANOLISA/pull/9012)）。
- Windows 构建现在从 Cargo 解析出的目标目录收集本次构建的 Tokenless 和 RTK 可执行文件，避免环境变量或配置重定向构建输出后出现产物缺失或误用旧文件（[#9018](https://github.com/agentic-os-org/ANOLISA/pull/9018)）。

## [0.9.0] - 2026-10-25

### 新增

- Windows x64 支持包括原生 CLI、内置 RTK、npm 启动器、Python ABI3 Wheel，以及用于本地会话的 QwenWork 适配器。发布构建生成 Windows ZIP 和 Wheel 产物；npm 安装仍需等待单独的 registry 发布。暂不支持 Windows ARM 和 QwenWork VM 会话（[#8853](https://github.com/agentic-os-org/ANOLISA/pull/8853)、[#9011](https://github.com/agentic-os-org/ANOLISA/pull/9011)、[#9015](https://github.com/agentic-os-org/ANOLISA/pull/9015)）。
- Intel Mac（macOS x86_64）现已纳入 raw 归档、npm 二进制和 Python Wheel 的发布构建目标。npm 安装仍需等待单独的 registry 发布（[#8770](https://github.com/agentic-os-org/ANOLISA/pull/8770)）。

### 变更

- **Rust 调用方的不兼容变更：** 从 `JsonCompressionConfig` 初始化代码中移除 `drop_nulls` 和 `drop_empty_fields`，从 `JsonCompressionContext` 初始化代码中移除 `preserve_top_level_shape`。完整 JSON 候选现在保留全部字段和空值，包括数组位置；部分输入的 Token 节省会减少或保持原样。显式截断和记录缩减保留原有恢复策略，CLI 参数不变（[#8814](https://github.com/agentic-os-org/ANOLISA/pull/8814)）。
- TOON 编码采用 spec v4.4，更紧凑地表示嵌套记录数组和按 ID 索引的对象。消费新的嵌套与键索引头部前，需将解码器使用的 `toon-format` 从 0.5.0 升级到 0.7.0。此前保存的无效空对象数组文档仍需从原始 JSON 恢复，codec 更新不会修复这些文档（[#7752](https://github.com/agentic-os-org/ANOLISA/pull/7752)）。

### 修复

- JSON 压缩和 Stash 恢复保留原始数字字面量，避免精度损失。TOON 候选必须保留留下的数值和数字类型，否则压缩保留精确 JSON，直接调用 `compress-toon` 则逐字节返回原始输入（[#7784](https://github.com/agentic-os-org/ANOLISA/pull/7784)、[#7752](https://github.com/agentic-os-org/ANOLISA/pull/7752)）。
- 所有被跟踪的 RTK 调用都明确报告输出逐字节未变，且实际执行命令匹配时，PostTool 可继续压缩。输出已变或证据缺失、过期、不匹配时仍跳过 RTK 结果；不支持恢复的适配器仍只使用无损候选（[#8901](https://github.com/agentic-os-org/ANOLISA/pull/8901)）。
- `compress-response` 和 `compress-schema` 现在逐字节输出载荷，不再追加换行。实际压缩模式的统计与输出字节一致；dry-run 仍输出原始输入并记录预测节省（[#7789](https://github.com/agentic-os-org/ANOLISA/pull/7789)）。
- stderr 不可写时，提示消息不再使已成功的压缩、原样输出或统计操作发生 panic（[#7796](https://github.com/agentic-os-org/ANOLISA/pull/7796)、[#7752](https://github.com/agentic-os-org/ANOLISA/pull/7752)）。
- Codex 适配器安装与卸载命令在 `ANOLISA_DRY_RUN=1` 下按真实生命周期分支预览操作，不修改文件或注册。二进制和源码目录均缺失时会提前失败，不再预览实际安装无法到达的步骤（[#7723](https://github.com/agentic-os-org/ANOLISA/pull/7723)）。

## [0.8.8] - 2026-10-21

### 新增

- 可选择启用的统计服务通过 Bearer 凭据提供只读记录，支持按会话和工具筛选、分页及按需读取内容，供 AgentSight 等集成使用。远程监听需使用私有网络或 TLS 代理（[#7303](https://github.com/agentic-os-org/ANOLISA/pull/7303)）。
- 原生 `find` 路径列表现在可在可逆视图中共享重复目录前缀，同时保留每条路径及换行细节；有歧义或无收益的输出保持原样（[#7953](https://github.com/agentic-os-org/ANOLISA/pull/7953)）。
- macOS 插件在新对话中加载后，QwenWorkCN 1.3.2 的 workspace Shell 调用可使用 Tokenless；原生 Bash 继续受支持，Linux VM 执行仍不支持（[#8725](https://github.com/agentic-os-org/ANOLISA/pull/8725)）。

### 变更

- CSV 和 TSV 压缩现在保留全部行与单元格，不再抽样，也不再为表格写入 Stash。部分输出的 Token 节省会减少；此前存储的缩减视图仍可恢复（[#8584](https://github.com/agentic-os-org/ANOLISA/pull/8584)）。

### 修复

- CLI 在 stdout 或 stderr 不可写时不再 panic。已完成的操作遇到关闭的输出管道会正常退出，其他输出失败会报告错误；统计清空提示未送达时也不会确认删除（[#7777](https://github.com/agentic-os-org/ANOLISA/pull/7777)、[#7773](https://github.com/agentic-os-org/ANOLISA/pull/7773)）。
- Qoder、Claude Code 和 QwenWork 的安装与卸载脚本在 `ANOLISA_DRY_RUN=1` 下只预览操作，不修改注册或文件；OpenCode 预览也会列出有条件创建的插件目录（[#7715](https://github.com/agentic-os-org/ANOLISA/pull/7715)、[#7731](https://github.com/agentic-os-org/ANOLISA/pull/7731)、[#7747](https://github.com/agentic-os-org/ANOLISA/pull/7747)、[#7750](https://github.com/agentic-os-org/ANOLISA/pull/7750)）。
- Qoder 现在会更早展开较短的 Shell 结果再压缩。QwenPaw 在任一 PostTool 内容块失败时保留完整原始响应，并遵守绝对路径的 `TOKENLESS_DATA_DIR`（[#8290](https://github.com/agentic-os-org/ANOLISA/pull/8290)）。
- QwenPaw 会在插件执行工具调用前拒绝缺少必需 SDK 构造参数的 Runtime Wheel（[#7744](https://github.com/agentic-os-org/ANOLISA/pull/7744)）。
- 直接替换工具响应的宿主现在会把完整原始响应字段交给 Core，不再在 Cosh 包装提取时丢失字段（[#7633](https://github.com/agentic-os-org/ANOLISA/pull/7633)）。
- Codex 适配器现在能识别正确的限定插件标识；解码后的 `tool_input` 不是对象时，PreToolUse 事件会原样通过（[#7565](https://github.com/agentic-os-org/ANOLISA/pull/7565)、[#6984](https://github.com/agentic-os-org/ANOLISA/pull/6984)）。
- Pipeline Worker 遇到无效请求类型时会返回错误，并继续处理后续请求（[#7569](https://github.com/agentic-os-org/ANOLISA/pull/7569)）。
- Git Diff 和 HTML 压缩在 Stash 写入失败时会保留原始工具结果并一致地报告 Stash 错误，不再将整次 PostTool 调用判为 Pipeline 错误（[#6619](https://github.com/agentic-os-org/ANOLISA/pull/6619)）。
- `stats show` 现在能区分压缩后内容为空、未存储压缩后内容，以及未发生压缩（[#7809](https://github.com/agentic-os-org/ANOLISA/pull/7809)）。
- QwenPaw 预发布 Wheel URL 现在使用符合 PEP 440、可被 pip 安装的文件名，同时保留 Release Tag 的原始拼写（[#7662](https://github.com/agentic-os-org/ANOLISA/pull/7662)）。

## [0.8.7] - 2026-10-15

### 修复

- 当 JSON 响应包含解析时无法保持精确数值的数字时，保留完整原文；仅在解码能恢复相同数值和类型时使用 TOON 转换，避免静默丢失数值精度（[#7069](https://github.com/agentic-os-org/ANOLISA/pull/7069)）。
- OpenCode Schema 压缩保留可执行的参数校验器，仅修改发送给模型的 JSON Schema；只提供运行时 codec 的旧版宿主会跳过 Schema 压缩（[#7048](https://github.com/agentic-os-org/ANOLISA/pull/7048)）。
- Qwen Code 和 OpenCode 卸载脚本遵守 `ANOLISA_DRY_RUN=1`，仅预览移除操作，不删除插件注册或修改启用设置（[#7348](https://github.com/agentic-os-org/ANOLISA/pull/7348)）。
- 压缩与检索在统计数据库无法打开时发出告警，同时继续返回正常结果；遗漏的统计不会重试或重放（[#7395](https://github.com/agentic-os-org/ANOLISA/pull/7395)）。
- Selective-Claw 将归档摘要与当前对话窗口的召回 ID 正确对应，不再用不完整或被改写轮次的摘要覆盖无关归档摘要（[#7042](https://github.com/agentic-os-org/ANOLISA/pull/7042)）。
- 发布校验接受规范化的 Python 预发布 wheel 文件名，同时独立校验原始 release tag 拼写，并拒绝 pip 无法安装的文件名（[#5271](https://github.com/agentic-os-org/ANOLISA/pull/5271)）。

## [0.8.6] - 2026-10-14

### 新增

- 新增 QwenWorkCN 本地模式适配器，支持命令改写、响应压缩和显式侧载桌面插件。适配器随 raw、npm 和 RPM 包分发；不支持安全工作区或 VM 会话（[#7257](https://github.com/agentic-os-org/ANOLISA/pull/7257)）。

### 变更

- **不兼容变更：** OpenClaw 适配器现在要求 OpenClaw 2026.6.6 或更新版本，并在同一轮模型请求前对支持的实时工具结果进行无损压缩。持久化时不再重复压缩结果。2026.8.2 等旧宿主可能在中间件执行前截断文本，Tokenless 无法恢复已丢失的内容，建议使用包含上游修复 `2f620b970a04` 的构建（[#7124](https://github.com/agentic-os-org/ANOLISA/pull/7124)）。

### 修复

- 使用长选项、组合短选项或多个表达式的静默、仅打印 `sed` 命令现在能正确保留 HTML 源码。修改内容或从文件读取脚本的命令不再被视为普通文件读取（[#4963](https://github.com/agentic-os-org/ANOLISA/pull/4963)）。
- HTML 行内代码包含连续反引号时，现在会使用足够长的 Markdown 分隔符，保持代码片段完整（[#6393](https://github.com/agentic-os-org/ANOLISA/pull/6393)）。
- 在 macOS 上，RTK 命令改写清理仅包含已退出组长的进程组时，不再拒绝原本成功的结果（[#7257](https://github.com/agentic-os-org/ANOLISA/pull/7257)）。
- 通用及 Codex stdin hook 现在会忽略非对象 JSON 载荷，Codex 响应诊断也会忽略结构无效的载荷，避免不支持的输入触发异常堆栈（[#6691](https://github.com/agentic-os-org/ANOLISA/pull/6691)、[#6663](https://github.com/agentic-os-org/ANOLISA/pull/6663)）。
- AgentScope 2.x 和 QwenPaw 现在会将格式错误的工具参数原样交给宿主处理，不再中止整次 Agent 回复；这些调用的响应处理仍保持无损（[#5288](https://github.com/agentic-os-org/ANOLISA/pull/5288)、[#5299](https://github.com/agentic-os-org/ANOLISA/pull/5299)）。
- stderr 不可写时，Stats 和 Stash 库的警告不再中断原本成功的压缩、统计读取或检索（[#6911](https://github.com/agentic-os-org/ANOLISA/pull/6911)）。
- Selective-Claw 对每个请求轮次只返回一次，并保留首次请求的顺序，避免重复召回输出和 Token 开销（[#4859](https://github.com/agentic-os-org/ANOLISA/pull/4859)）。
- Selective-Claw 历史对齐现在会区分工具结果的调用 ID、工具标识及错误状态，即使文本相同也能保留不同结果（[#7040](https://github.com/agentic-os-org/ANOLISA/pull/7040)）。

## [0.8.5] - 2026-10-11

### 新增

- 现在会在成功写入 SQLite Stash 时回收过期的载荷，只有压缩写入的工作负载无需先执行检索即可清理旧载荷。这不会立即缩小数据库文件，也不代表安全擦除已删除的数据（[#3565](https://github.com/agentic-os-org/ANOLISA/pull/3565)）。

### 变更

- CLI、Runtime 和 Python SDK 现在默认开启完整 HTML 页面的渲染。可通过 `TOKENLESS_HTML_EXTRACTION_ENABLED=0` 或 SDK `html_extraction_enabled=False` 关闭；环境变量为空时保留默认值。Git diff 上下文裁剪仍需显式开启（[#3473](https://github.com/agentic-os-org/ANOLISA/pull/3473)）。

### 修复

- 对于提供命令行的适配器，包括 OpenClaw、DSH、QwenPaw 和 AgentScope，`cat page.html` 等普通 Shell 文件读取现在会保持 HTML 源码原样。JSON、表格及其他支持的文件数据仍可压缩（[#3481](https://github.com/agentic-os-org/ANOLISA/pull/3481)）。
- 单个起始字节顺序标记不再阻止 HTML、JSON、表格或堆栈跟踪进入对应的内容处理器；支持恢复的转换会保留原始字节（[#3486](https://github.com/agentic-os-org/ANOLISA/pull/3486)、[#4888](https://github.com/agentic-os-org/ANOLISA/pull/4888)）。
- 首尾带括号但并非单个有效 JSON 文档的工具输出，包括拼接的文档和 NDJSON，现在保持原样，不再导致 PostTool 调用失败（[#4159](https://github.com/agentic-os-org/ANOLISA/pull/4159)）。
- 带有 `env -i`、`env -u` 或 Cargo `+toolchain` 的构建、测试命令现在会保留原生日志供构建日志压缩使用，不再交给 RTK（[#4270](https://github.com/agentic-os-org/ANOLISA/pull/4270)）。
- 即使父进程退出后子孙进程仍持有 stdout，RTK 命令改写也会遵守超时限制，并清理所属进程组（[#3552](https://github.com/agentic-os-org/ANOLISA/pull/3552)）。
- 并发 hook 初始化或迁移统计数据库时不再竞争添加相同的列，失败的迁移会整体回滚（[#3607](https://github.com/agentic-os-org/ANOLISA/pull/3607)）。
- 统计历史和会话差异报告现在按实际时间排序，包括混合 UTC 偏移及亚毫秒差异，使最新记录的数量限制和压缩链保持正确（[#3848](https://github.com/agentic-os-org/ANOLISA/pull/3848)）。
- 统计记录和检索事件写入失败时现在会输出 `[tokenless-stats]` 警告，同时继续完成压缩和检索；stderr 本身不可写时也不会中断（[#3587](https://github.com/agentic-os-org/ANOLISA/pull/3587)）。
- AgentScope 1.x 的全新安装现在包含较新 SQLAlchemy 所需的 `greenlet` 依赖。以位置参数传入的应用 postprocessor 也会正确衔接，并先于 Tokenless 处理执行（[#3496](https://github.com/agentic-os-org/ANOLISA/pull/3496)、[#3706](https://github.com/agentic-os-org/ANOLISA/pull/3706)）。
- Hermes 现在会为失败或已停止的 Shell 调用保留完整错误封装，避免丢失只存在于 output 字段之外的诊断信息（[#3815](https://github.com/agentic-os-org/ANOLISA/pull/3815)）。
- OpenCode 现在会转发非零 Bash 退出码供诊断，清理超时 hook 及其子孙进程，并按 UTF-8 字节执行 1 MiB 的 hook 输出限制。超限的 hook 响应会使工具输出保持原样（[#4398](https://github.com/agentic-os-org/ANOLISA/pull/4398)、[#3818](https://github.com/agentic-os-org/ANOLISA/pull/3818)、[#4757](https://github.com/agentic-os-org/ANOLISA/pull/4757)）。
- OpenCode 宿主对已返回工具 Schema 的修改不再影响后续调用使用的缓存 Schema（[#4731](https://github.com/agentic-os-org/ANOLISA/pull/4731)）。
- Qwen Code 适配器安装使用 `--dry-run` 时不再调用宿主 CLI、写入清单或改变当前扩展链接（[#4397](https://github.com/agentic-os-org/ANOLISA/pull/4397)）。
- `npm rebuild` 现在可替换失效的 `tokenless` 和 `rtk` 启动器符号链接，并支持重复执行（[#4711](https://github.com/agentic-os-org/ANOLISA/pull/4711)）。
- OpenClaw 查找二进制时现在会跳过 `PATH` 中的同名目录，继续找到后面的可执行文件或可执行符号链接（[#4855](https://github.com/agentic-os-org/ANOLISA/pull/4855)）。
- Selective-Claw 轮次召回现在按请求顺序合并实时与归档轮次，并绑定宿主会话，避免交错处理的会话将 `expand_turn` 重定向到另一段对话（[#4670](https://github.com/agentic-os-org/ANOLISA/pull/4670)、[#4782](https://github.com/agentic-os-org/ANOLISA/pull/4782)）。
- Selective-Claw 现在会区分开头的 system 或隐式轮次与后续 user 轮次，并将旧归档迁移为一致的序数轮次 ID（[#4673](https://github.com/agentic-os-org/ANOLISA/pull/4673)、[#4693](https://github.com/agentic-os-org/ANOLISA/pull/4693)）。
- Selective-Claw 首次创建全文索引时，现在会使已有归档消息也能被搜索到（[#4689](https://github.com/agentic-os-org/ANOLISA/pull/4689)）。
- Selective-Claw 重复执行生命周期调用时不再重复导入已替换的对话历史，重启引擎后也保持一致（[#4700](https://github.com/agentic-os-org/ANOLISA/pull/4700)）。
- Selective-Claw 从归档恢复结构化宿主消息，在组装存储上下文时保留工具标识、内容块、角色别名和元数据（[#4699](https://github.com/agentic-os-org/ANOLISA/pull/4699)）。
- Selective-Claw 现在会持久化不含 user 消息的轮次摘要，并将摘要与回退预览计入上下文 Token 估算（[#4698](https://github.com/agentic-os-org/ANOLISA/pull/4698)、[#4662](https://github.com/agentic-os-org/ANOLISA/pull/4662)）。
- Selective-Claw 现在遵循 OpenClaw 的 `pluginConfig` 选项并展开 `~/` 归档路径，包括禁用注册的设置（[#4822](https://github.com/agentic-os-org/ANOLISA/pull/4822)）。

## [0.8.4] - 2026-09-22

### 新增

- 在 npm 安装之外新增独立安装脚本及 `install-tokenless` OS Skill 入口。安装脚本在开始安装前选择 npm 或仅限 Linux 的源码构建，记录安装路径归属以供卸载，并在替换失败时恢复原有安装。源码构建仅安装 CLI；npm 还提供 RTK 和适配器（[#2322](https://github.com/alibaba/anolisa/pull/2322)）。

### 变更

- npm 安装现在要求 Node.js 16.7 或更新版本，并保留属于其他安装的共享适配器资源。用户可通过 `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1` 显式替换；否则安装程序会报告包内适配器的位置（[#2322](https://github.com/alibaba/anolisa/pull/2322)）。
- 独立卸载仅移除安装记录中仍归本次安装所有的资源，除非指定 `--purge`，否则保留运行数据；无法确认框架注册已移除时保留适配器资源。Codex 插件显示为 `not installed` 时视为已成功移除，使重复卸载可以正常完成（[#2322](https://github.com/alibaba/anolisa/pull/2322)、[#3412](https://github.com/alibaba/anolisa/pull/3412)）。

### 修复

- HTML 提取现在将页面 `</html>` 结束标签后的命令输出（如构建日志和 HTTP 状态码）保留在渲染后的页面之后，避免内容丢失。模仿页面边界标记的文本会被转义，并继续支持恢复原文（[#3386](https://github.com/alibaba/anolisa/pull/3386)）。
- HTML 提取不再将包含大量自闭合 SVG 元素的浅层页面误判为嵌套过深。深度限制现在依据解析后的页面结构，异常标记和宽表格也不会再触发可能拖慢工具结果返回的重复扫描（[#3396](https://github.com/alibaba/anolisa/pull/3396)）。

## [0.8.3] - 2026-09-20

### 新增

- Git diff 上下文裁剪可在保留全部变更行和文件元数据的同时缩减周边上下文，并支持恢复收到的原始内容。通过 `TOKENLESS_DIFF_COMPRESSION_ENABLED=1` 或 SDK `diff_compression_enabled=True` 启用；默认关闭，要求宿主支持文本替换和原文恢复（[#3299](https://github.com/alibaba/anolisa/pull/3299)）。
- 命令或 API 返回的完整 HTML 页面可渲染为 Markdown，提供原文恢复及被移除页面元素的计数。通过 `TOKENLESS_HTML_EXTRACTION_ENABLED=1` 或 SDK `html_extraction_enabled=True` 启用；默认关闭，要求宿主支持文本替换和原文恢复，文件读取保持原样，包括通过 Shell 文件读取命令输出的 HTML（[#3306](https://github.com/alibaba/anolisa/pull/3306)）。

### 变更

- npm 安装在 Claude CLI 可用时自动启用 Claude Code 适配器，注册未完成时给出重试指引（[#2193](https://github.com/alibaba/anolisa/pull/2193)）。
- QwenPaw 安装在交付插件包前检查对应 SDK wheel，确认资源缺失时报告版本和 URL。离线或镜像环境可通过 `ANOLISA_SKIP_WHEEL_PREFLIGHT=1` 跳过探测（[#3289](https://github.com/alibaba/anolisa/pull/3289)）。

### 修复

- Claude Code 检测在有界等待窗口内退避重试已部署插件，减少宿主注册表尚未更新时误报“未安装”的情况（[#3272](https://github.com/alibaba/anolisa/pull/3272)）。
- Raw 包现在声明并包含 OpenCode 适配器和适配器清单，使 ANOLISA 能发现并管理随包提供的插件。启用或禁用后需重启 OpenCode（[#3324](https://github.com/alibaba/anolisa/pull/3324)、[#3346](https://github.com/alibaba/anolisa/pull/3346)）。

## [0.8.2] - 2026-09-15

### 新增

- 支持的搜索结果列表（包括不带上下文行的 Claude Code 原生 `Grep` 结果）现在会共享连续重复的文件路径，同时保留每条已接收的匹配、行号和行尾。这项无损优化默认开启，要求宿主支持文本替换；可通过 `TOKENLESS_SEARCH_PATH_SHARING_ENABLED=0` 或 SDK `search_path_sharing_enabled=False` 关闭（[#3173](https://github.com/alibaba/anolisa/pull/3173)）。

### 变更

- 内置 RTK 升级至 0.49.0，采用保守的管道改写规则，并保持 `sudo` 命令不变。直接使用 `rtk grep` 时，须改用 `--max-len` 和 `--max` 设置 RTK 显示限制：`-l` 和 `-m` 现在保留原生 grep 含义，文件类型过滤改用 `rtk rg -t`（[#3273](https://github.com/alibaba/anolisa/pull/3273)）。
- 支持的 RTK 过滤器现在会通过 `rtk recall HASH` 提示恢复已保留的失败或截断输出。恢复存储以宿主 OS 用户为范围，受容量和过期限制；共用该用户的会话可以访问同一存储。RTK recall 与 Tokenless Stash 检索仍相互独立（[#3273](https://github.com/alibaba/anolisa/pull/3273)）。

### 修复

- Cosh-NG 和 copilot-shell 在 Protocol v2 下现在能正确归因 JSON 编码的 shell 结果中的失败，保留原始失败输出，并将错误详情送交诊断（[#2238](https://github.com/alibaba/anolisa/pull/2238)）。
- 内置 RTK 保留 pytest 启动和回退诊断，即使关闭恢复存储也不会丢失这些信息，并在 stderr 旁保留未发现测试的摘要（[#3273](https://github.com/alibaba/anolisa/pull/3273)）。

## [0.8.1] - 2026-09-09

### 新增

- CSV/TSV 工具输出现在可以通过精简引号和行结束符保留全部单元格；具备恢复能力时，较大的表格可以保留首尾行、诊断行及代表性采样。缩减视图会标明省略情况，并提供逐字节恢复原文的入口；完整枚举或计算必须使用原始表格。文件读取和缺少文本替换能力的宿主保持原样 ([#3089](https://github.com/alibaba/anolisa/pull/3089))。
- SLS 记录现在可以从 `TOKENLESS_TRACEPARENT` 或 `TRACEPARENT` 携带 `tokenless.trace_id` 和 `tokenless.span_id`，让可观测后端将 Token 节省关联到宿主 trace。上下文必须由启动 Tokenless 的宿主或适配器注入；没有有效值时记录保持未关联状态，本地 `stats.db` 数据不变 ([#3094](https://github.com/alibaba/anolisa/pull/3094))。

### 修复

- Claude Code 检测现在会在首次成功查询注册表却未列出已准备好的插件时进行短暂重试，避免刚安装后误报“未安装” ([#3085](https://github.com/alibaba/anolisa/pull/3085))。
- Hermes 现在会跳过 API 或调用签名与适配器不兼容的可信共享 hook 模块，继续寻找兼容候选；全部失败时会列出拒绝原因，避免旧安装或缓存模块破坏生命周期 hook ([#2249](https://github.com/alibaba/anolisa/pull/2249))。
- OpenClaw 安装现在会在宿主支持相应选项时接受声明的能力，并且仅在宿主声明 unsafe-install 标志仍有效时传入该标志。将其标记为 no-op 的宿主不会收到绕过标志，安装被拒绝时会提示检查 `security.installPolicy` ([#3126](https://github.com/alibaba/anolisa/pull/3126), [#3152](https://github.com/alibaba/anolisa/pull/3152))。

## [0.8.0] - 2026-09-06

### 新增

- 大型 JSON 记录数组现在可以按 32 条记录的基础预算保留代表性记录、错误、异常结构和数值离群点，并通过 Stash 恢复完整集合。若紧凑 JSON 或 TOON 候选可节省至少 15%，则优先采用，避免进一步缩减记录 ([#3047](https://github.com/alibaba/anolisa/pull/3047))。
- 现在可以压缩识别出的 Cargo、pytest、npm/Jest、Go、Make/C 和通用构建/测试日志，省略重复的常规进度，同时保留诊断、摘要、阶段信息和堆栈。支持的构建/测试命令会保留原生日志供此路径压缩，具备恢复能力时可取回省略的区间 ([#3067](https://github.com/alibaba/anolisa/pull/3067))。
- Cosh-NG、Claude Code、Qoder CLI、OpenCode、Hermes 和 DeepSeek Harness 现在可以通过已有 Shell 工具恢复省略内容。成功执行的独立 `tokenless retrieve HASH` 命令结果不会再次压缩；恢复要求 CLI 可用，且宿主能够替换当前工具结果，其中 Claude Code 要求 2.1.121 或更新版本 ([#3052](https://github.com/alibaba/anolisa/pull/3052))。
- 新增 QwenPaw 插件，在进程内提供 Schema 压缩、RTK 命令改写、响应/TOON 压缩和静态 `tokenless_retrieve` 工具。安装时选择匹配版本的 SDK Wheel，支持的内置工具表之外的工具保持原样 ([#3075](https://github.com/alibaba/anolisa/pull/3075))。

### 变更

- **不兼容变更：** `tokenless compress` 现在仅接受 Protocol v2 的 `before_model`、`pre_tool`、`post_tool` 和 `retrieve` 请求，移除 Protocol v1 和 `tokenless mcp serve`。Core、适配器和自定义调用方必须同步升级，并提供必需的显式恢复能力声明 ([#2978](https://github.com/alibaba/anolisa/pull/2978), [#3068](https://github.com/alibaba/anolisa/pull/3068))。
- **不兼容变更：** Rust 调用方现在使用 Runtime 生命周期方法替代 `TokenlessRuntime::compress`。直接调用响应压缩的代码需要从已移除的 `tokenless-pipeline` Crate 和 `tokenless_schema::ResponseCompressor` 迁移至 Runtime 或 `tokenless-compressors` API ([#2974](https://github.com/alibaba/anolisa/pull/2974), [#2978](https://github.com/alibaba/anolisa/pull/2978))。
- **不兼容变更：** Python SDK 现在通过类型化生命周期请求调用 `before_model`、`pre_tool`、`post_tool` 和 `retrieve`，移除旧的 `ModelRequest`、`ToolCall`、`ToolResult` 和 `ToolResponseCompressor` API。AgentScope 集成要求为自定义工具提供 `ToolContract` 元数据，并暴露一个静态恢复工具 ([#2986](https://github.com/alibaba/anolisa/pull/2986), [#3029](https://github.com/alibaba/anolisa/pull/3029))。
- 恢复提示现在直接给出可用的 Shell 命令或配置的静态工具名，并使用裸 Hash，便于 Agent 选择正确的恢复动作。历史 `<<tokenless:HASH>>` 标记仍可读取；自定义 `retrieve_tool_name` 必须符合工具名规则 ([#3068](https://github.com/alibaba/anolisa/pull/3068))。
- 生命周期 Schema 压缩现在要求提供授权静态恢复工具，并具备可用的 Stash。缺少该能力的 Common BeforeModel Hook 会保留原始 Schema ([#2978](https://github.com/alibaba/anolisa/pull/2978), [#2995](https://github.com/alibaba/anolisa/pull/2995), [#3029](https://github.com/alibaba/anolisa/pull/3029))。
- 生命周期压缩现在保留声明为文件内容的结果，以及已经由 RTK 优化的结果。Common Hook 会传递每次调用的优化状态，缺少稳定工具调用 ID 时保持命令参数不变 ([#2974](https://github.com/alibaba/anolisa/pull/2974), [#2978](https://github.com/alibaba/anolisa/pull/2978), [#2995](https://github.com/alibaba/anolisa/pull/2995))。
- **不兼容变更：** OpenClaw 现在使用 `post_tool_enabled` 控制 PostTool 优化，移除原有的响应、TOON、跳过工具和 Shell 工具策略配置。DeepSeek Harness 也改用共享压缩策略，替代适配器专用阈值和工具列表。OpenClaw 仍仅支持持久化记录的无损更新，不支持当前轮结果替换或恢复 ([#3009](https://github.com/alibaba/anolisa/pull/3009), [#3036](https://github.com/alibaba/anolisa/pull/3036))。
- Hermes 现在将 PreTool 改写和 PostTool 结果处理交给 Core，使用共享响应与 TOON 策略替代适配器本地决策；旧版 Hermes 仍保留阻止原命令并建议改写命令的兼容方式 ([#3018](https://github.com/alibaba/anolisa/pull/3018))。
- 压缩统计现在通过 `content_origin`、`applied_operations` 和 `recoverability` 替代 `seam` 与 `compressor_chain`；授权恢复事件也会记录 Agent、Session 和工具调用归属 ([#2978](https://github.com/alibaba/anolisa/pull/2978))。

### 修复

- OpenClaw 现在读取插件自身配置，即使全局配置存在冲突值，显式启用和禁用设置也能生效 ([#3009](https://github.com/alibaba/anolisa/pull/3009))。
- npm 包现在将共享 Hook 分发脚本作为可执行普通文件打包，避免 `npm pack` 忽略源码符号链接后，已安装插件无法调用 Tokenless ([#3068](https://github.com/alibaba/anolisa/pull/3068))。

## [0.7.14] - 2026-08-26

### 新增

- 协议 v1 的 `tokenless compress` 命令与 `TokenlessRuntime::compress` 现在为 Schema、Response 和 TOON 压缩提供统一入口，使 Adapter 最多调用一次子进程、只执行一次最终大小判定，并且只记录胜出的操作（[#2844](https://github.com/alibaba/anolisa/pull/2844)）。
- `tokenless stats summary` 现在会从活跃汇总中排除 Dry-run Row 并报告排除数量，同时新增总节省、Retrieve Token、净节省、Retrieve 命中/未命中/错误计数和不可恢复截断归因；JSON 输出使用 Schema 版本 1.1，Python `TokenlessStats` API 也开放相同的类型化字段（[#2885](https://github.com/alibaba/anolisa/pull/2885)）。

### 变更

- 截断 Marker 现在包含可直接运行的 `tokenless retrieve` 命令，通过 CLI、MCP 和内嵌 Runtime 执行的 Retrieve 都会计入归因，并且 MCP Retrieve 与 CLI 一样接受大写 Hash（[#2885](https://github.com/alibaba/anolisa/pull/2885)）。

### 修复

- Codex 集成不再在 Tool 使用后追加第二份压缩副本；它会保留环境诊断与 RTK 源头压缩能力，同时避免增加 Model 可见 Prompt（[#2866](https://github.com/alibaba/anolisa/pull/2866)）。
- `tokenless compress-toon` 与 Runtime/Python SDK 现在会一致地保持少于 500 字符的有效 Payload 不变，同时可用 `--min-toon-chars 0` 强制编码；格式错误的 JSON 仍会失败，CLI 输出也会精确保留输入末尾换行符的原有形式（[#2869](https://github.com/alibaba/anolisa/pull/2869)）。

## [0.7.13] - 2026-08-25

### 新增

- Rust 调用方现在可以使用 `tokenless-protocol` 与 `tokenless-pipeline` Crate，获得带版本的压缩 Request/Response、受限成本的内容探测、Registry 路由、分阶段执行和 fail-open 仲裁能力（[#2783](https://github.com/alibaba/anolisa/pull/2783)、[#2788](https://github.com/alibaba/anolisa/pull/2788)、[#2799](https://github.com/alibaba/anolisa/pull/2799)）。

### 变更

- CLI `compress-response` 命令、`TokenlessRuntime::compress_response` 与 Python Binding 现在通过共享 Pipeline 处理 Record 结构的 JSON；标量 JSON 根节点会保持原样透传，超时或被拒绝的候选结果会返回原始内容并回滚其 Stash 写入（[#2816](https://github.com/alibaba/anolisa/pull/2816)）。
- Runtime 与 Python 的 `disposition` 值现在使用协议定义的 snake_case 形式（如 `dry_run` 和 `no_savings`），并可能返回 `passthrough`、`timeout` 或 `error`；当未发生截断时，纯清理节省现在无需 Stash 也可在 `require_reversible` 下生效（[#2816](https://github.com/alibaba/anolisa/pull/2816)）。

## [0.7.12] - 2026-08-22

### 变更

- Response 压缩现在会在保留数组头部后继续保留可配置的尾部窗口（默认 8 项，可通过 `--array-tail-preserve` 和 Runtime API 控制），使最终状态与错误细节继续内联，而 Stash 只存储被省略的中间段（[#2433](https://github.com/alibaba/anolisa/pull/2433)）。
- 当 `BeforeModel` Payload 格式错误或未携带工具声明时，Schema Hook 现在会每个 Session 警告一次，使 Hook 被跳过与正常执行但未产生节省可以区分；显式空工具数组仍会静默透传（[#2606](https://github.com/alibaba/anolisa/pull/2606)）。
- L2 Benchmark 的 JSON、Markdown 与 Semantic Gate Finding 现在会列出保真失败时缺失的 Ground Truth 项，不再只报告计数（[#2433](https://github.com/alibaba/anolisa/pull/2433)）。

### 修复

- `tokenless stats enable` 与 `stats disable` 现在只基于磁盘配置持久化 Stats 开关，因此临时的压缩与 SLS 环境变量覆盖不会被写入 `config.json`（[#2592](https://github.com/alibaba/anolisa/pull/2592)）。
- 当任一 Session 没有记录时，`tokenless stats summary --compare` 现在会失败，并且 `--limit 0` 会被拒绝，避免拼写错误或空样本显示为成功的 0% 对比（[#2674](https://github.com/alibaba/anolisa/pull/2674)）。
- Schema 压缩现在支持包含顶层 `tools` 数组的完整请求对象，在保留非 Function 工具与数组外字段的同时压缩 Function Calling 条目（[#2758](https://github.com/alibaba/anolisa/pull/2758)）。
- 无 Stash 的数组截断 Marker 现在可以完整通过 TOON 往返，极大的尾部保留值也会保留完整数组而不再溢出（[#2433](https://github.com/alibaba/anolisa/pull/2433)）。

## [0.7.11] - 2026-08-20

### 修复

- `tokenless compress-toon` 现在用与 `stats summary` 以及 Python/SDK 路径相同的 CJK 感知字符估算器计算 TOON 节省，因此 dry-run 的 stderr 预测计数与记录的 `before_tokens`/`after_tokens` 一致。JSON 解析、超限输入和 TOON 编码失败仍以退出码 2 结束（[#2681](https://github.com/alibaba/anolisa/pull/2681)）。

## [0.7.10] - 2026-08-19

### 新增

- Gemini 原生 `functionDeclarations` 工具 Schema 现在可在 copilot-shell 等 `BeforeModel` 集成中压缩，包括使用 `parametersJsonSchema` 的声明，同时保留无关的 Gemini Tool 字段（[#2663](https://github.com/alibaba/anolisa/pull/2663)）。
- `anolisa-tokenless` Python SDK 现在通过 `TokenlessStats` 开放类型化的只读 Status、Summary、List、Show、Diff 和 Comparison 查询，复用同一个 Runtime 数据目录，并且只在显式 Show 和 Diff 调用中返回已存储的 Tool 内容（[#2666](https://github.com/alibaba/anolisa/pull/2666)）。

### 变更

- Raw、RPM、npm 和源码安装不再构建或提供未使用的独立 `toon` 可执行文件；TOON 编码仍可通过 `tokenless compress-toon` 与 `tokenless decompress-toon` 使用，升级时只清理 Tokenless 所属的旧版残留文件（[#2657](https://github.com/alibaba/anolisa/pull/2657)）。

### 修复

- AgentScope 集成 Wheel 现在声明 `tqdm` 依赖，因此使用受支持 AgentScope 1.x 范围的全新安装在搭配 OpenAI 3.3.0 及更高版本时可以直接导入，无需手动补装依赖（[#2665](https://github.com/alibaba/anolisa/pull/2665)）。

## [0.7.9] - 2026-08-18

### 新增

- `anolisa-tokenless` Python Wheel 现在开放框架无关的 `before_model`、`before_tool_call`、`after_tool_call` 和 `retrieve` 生命周期，内置 RTK，并提供原生 Schema 与 Response 压缩、TOON、受 Marker 授权的 Retrieve 和逐调用归属（[#2627](https://github.com/alibaba/anolisa/pull/2627)）。

### 变更

- AgentScope 1.0.11 至 1.x 以及 AgentScope 2.0.x 集成现在挂载相同的完整 SDK 契约，在已有 Response 压缩与 Retrieve 支持上增加 Schema 压缩、命令改写、TOON、环境错误提示和逐调用归属（[#2627](https://github.com/alibaba/anolisa/pull/2627)）。

### 修复

- Cosh-NG Extension 的 RTK 重写 Hook 现在直接匹配小写 `shell` 工具名，因此无需依赖宿主侧工具名别名也能重写 Shell 命令（[#2611](https://github.com/alibaba/anolisa/pull/2611)）。

## [0.7.8] - 2026-08-18

### 变更

- 当载荷少于 500 字符时跳过 TOON 编码；低于该阈值时 token 节省几乎为零，而每次事件的编码开销保持不变（[#2613](https://github.com/alibaba/anolisa/pull/2613)）。

### 修复

- npm 平台包（`@anolisa/tokenless-*`）不再声明 `tokenless`/`rtk`/`toon` bin 入口。与根包的同名冲突会导致 npm 在安装时删除所有冲突的 `.bin` 链接，使安装后没有可用的 `tokenless` 可执行文件（[#2613](https://github.com/alibaba/anolisa/pull/2613)）。

## [0.7.7] - 2026-08-17

### 新增

- 现在可从源码构建 `anolisa-tokenless` ABI3 Wheel，为 CPython 3.11+ 提供有状态的进程内 JSON Response 压缩和基于 Marker 的 Stash Retrieve，且无需启动 CLI 子进程（[#2501](https://github.com/alibaba/anolisa/pull/2501)）。
- AgentScope 1.0.11 至 1.x 以及 AgentScope 2.0.x 应用现在可以安装独立的同版本集成 Wheel，压缩成功的最终 Tool Response，并且只允许 Retrieve 当前 Agent 可见 Marker 对应的内容（[#2507](https://github.com/alibaba/anolisa/pull/2507)、[#2528](https://github.com/alibaba/anolisa/pull/2528)、[#2553](https://github.com/alibaba/anolisa/pull/2553)）。
- DeepSeek Harness Profile 现在可以启用随包提供的原生 Plugin，在保持环境错误归因与 fail-open 行为的同时，压缩成功的单 Block JSON Tool Result（[#2581](https://github.com/alibaba/anolisa/pull/2581)）。

### 变更

- Claude Code Adapter 探测现在会重试首次运行时暂时性的二进制文件与 Plugin Registry 初始化失败，减少预置完成后立即出现的错误未就绪结果（[#2519](https://github.com/alibaba/anolisa/pull/2519)）。
- Tokenless RPM 现在提供虚拟能力 `anolisa-component(tokenless)`，使 ANOLISA 在仓库组件索引不可用时仍可解析该 Package（[#2576](https://github.com/alibaba/anolisa/pull/2576)）。

### 修复

- Cosh-NG Extension 执行现在会把硬关闭的 Tool Ready Hook 所返回的空结果视为成功 no-op，而不再 fail closed（[#2506](https://github.com/alibaba/anolisa/pull/2506)）。
- 无节省的 Response 压缩现在只删除已丢弃候选结果所创建的 Stash Row，既避免孤立数据，也不会删除被其他进程刷新过的条目（[#2480](https://github.com/alibaba/anolisa/pull/2480)）。

## [0.7.6] - 2026-08-13

### 变更

- `TOKENLESS_DATA_DIR` 现在接受真实用户 home 之外的绝对非根目录；显式目录无效时会停用 SQLite 状态，不再静默回退到 home（[#2434](https://github.com/alibaba/anolisa/pull/2434)）。
- 所有 Adapter 的 Tool Ready 调用前检查、修复和阻断现已硬关闭，避免错误的就绪结果阻止有效工作；工具执行后的失败归因和其他 Tokenless 功能保持启用（[#2487](https://github.com/alibaba/anolisa/pull/2487)）。

### 修复

- 直接 JSON Schema 的 Description 现在只会 Stash 一次，因此一次 Retrieve 即可返回不含嵌套 Marker 的原始内容（[#2399](https://github.com/alibaba/anolisa/pull/2399)）。
- 通过环境变量设置 Stats 与 SLS 开关时，`config.json` 中的 Dry-run 压缩配置现在仍会生效（[#2380](https://github.com/alibaba/anolisa/pull/2380)）。
- `tokenless retrieve` 现在会逐字节写出已存储的 Payload，不再追加换行符（[#2396](https://github.com/alibaba/anolisa/pull/2396)）。
- Stash Retrieve 现在会跳过格式错误的 Marker 以查找后续有效 Key，并在对抗性输入下保持线性扫描（[#2386](https://github.com/alibaba/anolisa/pull/2386)）。
- RPM 安装现在包含 Codex Adapter 安装脚本所需的共享生命周期 Helper（[#2425](https://github.com/alibaba/anolisa/pull/2425)）。

## [0.7.5] - 2026-08-10

### 新增

- OpenCode 用户现在可以通过无冲突的本地 Plugin 启用 Tokenless，并复用现有的就绪检查、命令重写、Schema 压缩和响应压缩 Hook（[1233cfcf](https://github.com/alibaba/anolisa/commit/1233cfcfd863de4bca7819b0a98615c569da2c9a)）。

### 变更

- Qoder Adapter 现在使用原生 Plugin 和 Hook 约定，在保持 fail-open 行为的同时原位替换压缩后的 Tool Output（[13817938](https://github.com/alibaba/anolisa/commit/13817938f0a8cf2b8df78d3e59f97302e4fb1947)）。

### 修复

- 重写后的 Shell 命令现在使用解析出的 `rtk` 绝对路径，因此在 `PATH` 受限的 Agent 环境中仍可正常执行（[ae83f7d3](https://github.com/alibaba/anolisa/commit/ae83f7d3ef9c85d5f42e7b1c0fd6884a0ffc4869)）。
- Qoder 和 OpenClaw Hook 现在会跨命令重写与 Proxy 边界保留 Agent、Session 和 Tool 归因信息（[#2158](https://github.com/alibaba/anolisa/issues/2158)、[2f330656](https://github.com/alibaba/anolisa/commit/2f330656fe94fc5936e1ebcaf586d7ebcd7df0d5)）。
- Adapter 安装现在可识别旧版 `/usr/local` 布局、推荐使用 RPM 升级模式，并在升级时删除过期的已打包用户手册文件（[f7ce3878](https://github.com/alibaba/anolisa/commit/f7ce38786cfba318614849a73a7f9acb693ea803)、[ec25d516](https://github.com/alibaba/anolisa/commit/ec25d516b8c05ebd8e88a703f57708749c8032ab)、[917f151e](https://github.com/alibaba/anolisa/commit/917f151ea4157850b51162668b3e1a441fb04262)）。

## [0.7.4] - 2026-07-31

### 新增

- Tokenless 现在可通过 npm 安装到 Linux 和 macOS x64/arm64，并包含 `tokenless`、`rtk`、`toon` 二进制文件以及 Framework Adapter（[#1929](https://github.com/alibaba/anolisa/pull/1929)）。
- `tokenless stats diff` 现在可通过文本或 JSON 报告以及有界 Unified Diff，说明 Record、Session 和 Tool Use 的预计节省量（[#1991](https://github.com/alibaba/anolisa/pull/1991)）。
- `TOKENLESS_DATA_DIR` 现在可为统计数据库和可逆压缩数据库设置一个可信目录，同时保留各数据库的独立覆盖项（[#2038](https://github.com/alibaba/anolisa/pull/2038)）。

### 修复

- Qwencode Adapter 现在声明其提供的 `compress-toon` Capability，使 Adapter 发现结果与其压缩行为保持一致（[#1945](https://github.com/alibaba/anolisa/pull/1945)）。
- Hermes 副本安装现在可从可信的系统、XDG 和用户数据路径解析共享 Hook 资源，并在找不到安全候选路径时提供可操作的诊断信息（[#2058](https://github.com/alibaba/anolisa/pull/2058)）。

## [0.7.3] - 2026-07-28

### 新增

- ANOLISA 现在可在 macOS 上安装 Tokenless，并将 Qwencode 作为独立 Adapter 启用（[#1964](https://github.com/alibaba/anolisa/pull/1964)）。

### 变更

- Adapter Hook 现在可在用户、`/usr/local`、RPM 和旧版安装布局中发现 `tokenless`、`rtk` 和 `toon`（[#1957](https://github.com/alibaba/anolisa/pull/1957)）。
- Hook Launcher 现在优先使用当前安装中的资源，避免多个 Tokenless 安装共存时混用不同版本（[#1964](https://github.com/alibaba/anolisa/pull/1964)）。

### 修复

- Tool Schema 压缩现在读取 Cosh 和 Cosh-NG 的规范请求字段，因此 Schema 会被压缩，而不再静默原样通过（[#1894](https://github.com/alibaba/anolisa/pull/1894)）。
- 存在 Hook 环境变量时，Cosh-NG 压缩统计现在归因到 `cosh-ng`（[#1894](https://github.com/alibaba/anolisa/pull/1894)）。
- Qoder Plugin 安装现在展开缓存的 Hook 路径，避免无效的 `/rewrite_hook.py` 命令阻塞 Tool Call；用户手册也包含受影响升级的恢复步骤（[#1924](https://github.com/alibaba/anolisa/pull/1924)）。
- ANOLISA Package 现在包含 Tokenless Adapter 所需的共享 Hook 资源（[#1964](https://github.com/alibaba/anolisa/pull/1964)）。

## [0.7.2] - 2026-07-27

### 新增

- Tokenless 现在通过替换原有 Model 可见内容来压缩 Cosh-NG Tool Response（[#1669](https://github.com/alibaba/anolisa/pull/1669)）。
- Tokenless 现在可重写受支持的 Cosh-NG Shell 命令，以生成更紧凑的输出（[#1669](https://github.com/alibaba/anolisa/pull/1669)）。

### 变更

- Shell 环境检查现在只报告当前命令引用的推荐工具（[#1598](https://github.com/alibaba/anolisa/pull/1598)）。
- `tokenless env-check --fix` 现在只安装必需依赖，不会修改可选推荐项（[#1598](https://github.com/alibaba/anolisa/pull/1598)）。
- 自动依赖修复现在会针对认证、网络或权限问题快速失败并提供可操作信息，而不再提示输入 sudo（[#1598](https://github.com/alibaba/anolisa/pull/1598)）。
- Cosh-NG 压缩统计现在记录在 `cosh-ng` Agent 下（[#1669](https://github.com/alibaba/anolisa/pull/1669)）。
- Cosh-NG 压缩现在从 Model Context 中排除仅供显示的内容（[#1669](https://github.com/alibaba/anolisa/pull/1669)）。
- 无法检测版本的 Cosh-NG 运行现在会保持原始 Tool Response 不变（[#1669](https://github.com/alibaba/anolisa/pull/1669)）。
- 压缩结果不够小时，Tokenless 现在会保持 Tool Result 不变（[#1674](https://github.com/alibaba/anolisa/pull/1674)）。
- Tokenless 用户手册现在位于 ANOLISA 中央指南中，而不再随 RPM Package 提供（[#1586](https://github.com/alibaba/anolisa/pull/1586)）。

### 修复

- Claude Code 2.1.121 及更高版本现在会用压缩结果替换原始 Tool Result，避免 Context 重复（[#1674](https://github.com/alibaba/anolisa/pull/1674)、[#1686](https://github.com/alibaba/anolisa/pull/1686)）。
- 较旧或无法检测版本的 Claude Code 现在会原样传递 Tool Result，不再复制压缩后的 Context（[#1674](https://github.com/alibaba/anolisa/pull/1674)、[#1686](https://github.com/alibaba/anolisa/pull/1686)）。
- Claude Code 替换现在会保留内置 Tool Result 格式，包括空字段（[#1674](https://github.com/alibaba/anolisa/pull/1674)、[#1686](https://github.com/alibaba/anolisa/pull/1686)）。
- ANOLISA 现在可以正确识别已打包的 Tokenless 版本（[#1587](https://github.com/alibaba/anolisa/pull/1587)）。

## 0.7.1

- 修复 RPM Tarball，使其排除生成的 `.anolisa/component.toml`，确保 rpmbuild 始终从权威 `.toml.in` Template 重新生成 Adapter Contract；此前签入的过期副本会缺少 claude-code、codex 和 cosh Adapter 声明（关闭 #1470）
- 同步 Adapter Contract：在 `component.toml.in` 中声明所有已交付 Driver（qoder、claude-code、codex、cosh、qwencode），并增加 CI 检查 `check-component-contract` 以保持同步
- 将测试覆盖率从 75% 提高到 90%：为四个 Crate 增加约 170 个单元测试，覆盖压缩边界情况、Stash 往返、Schema Migration、SLS Writer 和 CLI Dispatch
- 强化测试隔离：使用 RAII `TempDbGuard` / `EnvGuard` 替换不安全的环境变量修改，避免测试接触真实的 `~/.tokenless` 状态；在 Makefile 中强制使用 `--test-threads=1`（Rust 2024 的 `set_var` 是 unsafe）

## 0.7.0

- 增加 MCP `tokenless_retrieve` stdio Server（`tokenless mcp serve`），使连接 MCP 的 Agent 可按需恢复截断 Payload；这是 `tokenless retrieve` CLI 的 MCP 对应实现，补齐与 Headroom CCR `headroom_retrieve` 的 Stash MCP 差距
- 完成其余有损路径的可逆压缩（Stash / CCR）覆盖：`ResponseCompressor` 字符串截断、`ResponseCompressor` 深度截断和 `SchemaCompressor` 描述截断现在都由 Stash 支持并使用 `<<tokenless:KEY>>` Marker；写入 Stash 前进行容量检查以避免孤立条目，共享的 `stash_suffix()` Helper 保持 Marker 预算一致
- 为 `compress-schema` 增加 `--no-stash` / `--stash-db` Flag（与 `compress-response` 一致）；Dry Run（`compression_on=false`）会跳过 Stash，确保没有可检索条目时 Marker 不会进入 LLM
- 为 `SqliteStore` 增加惰性 TTL 清理：在 Retrieve 查询前物理删除过期行，避免 Stash DB 无限增长
- 增加实际节省率展示：`StatsSummary::actual_savings_percent(session_total_tokens)`；`format_summary()` / `format_summary_json()` 接受可选的 Session 总量，并输出“Overall Savings vs Total Consumption”区段及新的 JSON 字段（`session_total_tokens`、`actual_savings_tokens`、`actual_savings_percent`）；未提供时保持向后兼容
- 为压缩统计增加 Stash 写入与大小计数器（扩展 `record_compression_stats`）；Retrieve 端的命中/未命中统计延后到出现明确使用场景时实现
- 增加 Qoder Framework Driver（qodercli 安装、settings.json Merge/Prune、`AdapterOps::read_file`、Symlink-safe 原子 `write_file`）；仅允许 Qoder 使用 `adapter_type=plugin`；对伪造 Receipt fail closed，并要求所有受管 Hook 存在
- 将测试覆盖率从 59% 提高到 75%：四个 Crate 新增 100 多个单元测试和 18 个 CLI 集成测试；测试代码通过 `include!()` 移至 `src/tests/`，使代码结构更清晰
- 增加可逆压缩用户手册（`docs/stash-reversible-compression.md`）并更新 README：为 `tokenless-ccr` 增加架构树条目，增加说明 Hash/Marker 输入和 `--no-stash` / `--stash-db` 的 Retrieve 小节，并按场景映射重写“适用场景与预期效果”章节
- 将 Tokenless 文档从 `*_CN.md` 重命名为 `*_zh.md`，增加双向双语链接，并创建 `README.md` 与 `README_zh.md`
- 处理 Adapter Review 发现：信任 Codex Symlink Target 的已打包数据目录 Root；按组件限定 Claude Code Marketplace 并 fail closed；启用前拒绝 Framework/Adapter Type 不匹配
- 消除 rustc 1.94 stable 在现有测试中发现的 Clippy Warning（tokenless-cli 中的 `field_reassign_with_default`，tokenless-stats 中的 `bool_assert_comparison` 和 `default_constructed_unit_structs`）

## 0.6.1

- 将 tool_categories.json 打包进 dist，用于 npm 安装
- 使用 node: Prefix，并在 OpenClaw Plugin 中移除 Shell Subprocess

## 0.6.0

- 在 JSON 输出中增加绝对保存值和 Schema Version
- 在 OpenClaw Plugin 中使用 import.meta.dirname 替代 __dirname
- 为 Qwen Code Extension 增加 Qwencode Adapter
- 修复 RTK pytest 的“No tests collected”回归
- 为 Codex Script 中的 hook_utils Import 增加可信 FHS Fallback Path
- 增加带配置开关的 SLS JSONL 数据收集
- 增加 Tokenless RPM Component Contract（发布元数据）
- 增加带 Dry-run 比较模式的压缩开关（`TOKENLESS_COMPRESSION_ENABLED`、`stats summary --compare`）
- 默认启用 SLS 记录并补充使用文档
- 对齐压缩模式的 Serde/DB 形式并去重配置加载
- 扩展 RPM Component Contract（bundle.entry + hermes）
- 将 SLS Writer 改为仅追加，并在日志文件不存在时跳过
- Qwencode Hook 优先使用 tool_call_id，而不是内部 tool_use_id
- 将 Vendored RTK 升级至 v0.43.0；针对重构后的 Runner 重做 pytest stderr 输出 Patch；删除 grep-fallback-fix（上游已修复根因）和 preflight-skip-python（上游已撤销）
- 将 Makefile 和 Spec 中的 toon-format 同步到 0.5.0（此前仍为 0.4.6）

## 0.5.1

- 为 `stats summary` 增加 `--json` 输出
- 实现统一 Tool 分类和三层压缩策略
- 增加 RTK grep Fallback Pattern 修复 Patch
- 增加 RTK pytest Error Report Patch

## 0.5.0

- 增加 Hermes Adapter Runner
- 移除 TOON Wrapper Prefix 并精简诊断 Tag
- 在各 Adapter 中统一 RTK Rewrite Exit Code 3 的处理
- 保护 env-fix 和 Hook 中的 Shell 变量插值
- 增加 Subprocess Return Code 检查，并提取共享 Hook Utility
- 保护 resolveBinaryPath 并改进 Binary Cache 失效逻辑
- 在测试中使用 mktemp 和安全的 Home 展开
- 限制 `SchemaCompressor` 递归深度，防止 Stack Overflow
- 传播 env-fix Subprocess Failure，不再只返回 stdout
- 基于 getpwuid_r 进行 Home 查询，并对候选 Binary 执行 Trust Check
- 使用 UID Trust Check 强化 env-fix 安装路径，并将 stderr 转存到日志
- Stats Recorder 从 Poisoned Mutex 恢复，不再直接失败
- 增加输入大小限制并校验 DB Path
- 在 Response Compressor 中预留 Truncation Marker 长度
- 将 OpenClaw Plugin Name 重命名为 Tokenless，ID 重命名为 tokenless
- 增加 Qoder CLI Adapter
- 支持对 Array Input 执行 compress-schema
- 压缩被跳过时发出警告
- 增加 Stats Command Syntax
- 增加 Claude Code Adapter Plugin
- TTY stdin 输入时返回错误，不再挂起
- 增加 Codex Adapter Plugin
- 修复压缩 Pipeline 的输出膨胀、截断和 Hook Timeout
- 强化 env-fix、版本提取、文件信任、Schema 和权限
- 处理 Review 发现：Trailing Newline、chmod Guard、Rate-limited Log 和 Comment
- 使 skip-tools 条目可进行环境归因
- 增加 selective-claw Context Engine Plugin
- 处理 selective-claw Plugin Review 发现
- 从 selective-claw 中移除无效的 `2` 依赖
- 恢复 compress_response_hook.py 中的缩进
- 强化 Hook Exit Code 处理和 Trust Model 一致性
- 只对真正异常的 RTK Exit Code 发出警告
- 去重 rewrite_hook，并从 hook_utils 导入

## 0.4.1

- 修复 env_check.rs 中 version_ge 的三段版本截断问题（比较所有分段）
- 增加 Qoder、Claude Code、Codex Adapter Plugin 和文档
- 将 manifest.json 与 Template 同步，以包含全部六个 Agent
- 更新 README 和用户手册，记录新的 Agent Integration
- 将 __pycache__ 加入根 `.gitignore`
- 更新 response-compression.md，记录全部 Agent Integration Path
- 从 Cargo.toml 派生 Makefile 版本，并修复 Spec Changelog 的星期
- 将 Adapter 版本号统一为 0.4.0
- 从 Cargo.toml 派生 Adapter Plugin 版本，不再硬编码

## 0.4.0

- 修复 Stats、命名、SQL、路径和权限中的 5 个 Bug
- 对齐 FHS 路径、重构 Adapter 目录并移除 install.sh
- 处理 Schema、env-check、Hook 和 Plugin 中的 Code Review 发现
- 增加 Hermes Agent Plugin
- 强化安全性并修复关键算法正确性
- 修复行为正确性和逻辑问题
- 去重、删除 Dead Code 并进行表面清理
- 支持 Staged Install
- 支持 Debian/Ubuntu FHS 路径并强化 Binary Resolution
- 将 OpenClaw Plugin 构建到 dist/index.js

## 0.3.2

- 使用 libc::getuid() Syscall 替换可伪造的 Home Directory UID 推导，保证 Trust Chain 完整性
- 使用进程内 toon_format::encode_default() Library Call 替换 Subprocess `toon -e` 调用
- 使用 crates.io Dependency 和内联 toon-format Source 替换 RTK/TOON Git Submodule
- justfile 的 setup-rtk Recipe 在 RTK Stats Patch 失败时 Hard Fail
- 统一 compress-toon、compress-schema 和 compress-response 的 Error Exit Code（均为 2）
- 从 Makefile 的 toon 安装中移除 `2>/dev/null || true`（Binary 缺失时 Hard Fail）
- 删除已具有 `#[from]` 的 thiserror Variant 上多余的 `#[source]` Attribute
- 将 Python Hook 的 FHS Path Constant 去重到共享 hook_utils Module
- 将 libc 加入 Workspace Dependency，用于 UID Syscall
- 在 spec.in 中增加 rust >= 1.89 的详细注释，说明 CI Pin 的原因

## 0.3.0

- 增加与 Cosh Extension 集成的 Tool-ready 四阶段环境预检查
- 无 Token 节省时跳过压缩和统计
- 通过 `.rewrite-context` 文件向 RTK Stats 传递 Caller Context
- 从 install.sh 中移除多余的 Cosh Extension 安装/卸载
- 按 Cosh 开发指南将 Cosh Hook 转换为 Extension 格式
- 跳过零压缩和统计记录
- 在 OpenClaw Plugin 中使用 isExecutable() 和解析后的路径
- 为 RPM 安装的 Plugin 解析 RTK/TOON Binary Path
- 修正 RPM 安装路径，使其符合 install.sh 预期
- 在 TOON Encoding 中保留 Tool Result Message 结构
- 将安装路径与 FHS 对齐
- 使用 Hook Payload 中真实的 tool_use_id 自动记录 Stats
- 重构 RPM 目录并移除自动 Plugin/Hook 安装

## 0.2.0

- 增加基于真实数据自动记录的压缩统计
- 增加 TOON Context 压缩支持
- 对 Skill 和内容检索 Tool 跳过压缩

## 0.1.0

- 将 Tokenless 引入 ANOLISA（#199）

[0.7.6]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.5...tokenless/v0.7.6
[0.7.5]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.4...tokenless/v0.7.5
[0.7.4]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.3...tokenless/v0.7.4
[0.7.3]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.2...tokenless/v0.7.3
[0.7.2]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.1...tokenless/v0.7.2
