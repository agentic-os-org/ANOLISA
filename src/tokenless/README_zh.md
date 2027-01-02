# Token-Less

[English](README.md)

LLM Token 优化工具包——content-aware 压缩 + 命令重写 + 事实守卫错误日志压缩。Token-Less 是 [ANOLISA](../../README_zh.md) 的 Token 节省组件，通过多种互补策略最小化 LLM Token 消耗。

随包提供的 RTK 0.49.0 保留原生 `grep -l` / `-m` 语义，保守处理 Pipeline 重写，
并让 `sudo` 命令保持原样。RTK 恢复提示使用 `tokenless rtk recall`，保留的输出以宿主 OS 用户为作用域，
不按 Tokenless 租户或 Session 隔离。
Flag 迁移、Pipeline 行为和输出恢复详见
[随包提供的 RTK 命令](../../docs/user-guide/zh/tokenless/cli-reference.md#随包提供的-rtk-命令)。

当解析器无法保留某个 JSON 数字的值时，PostTool 会保持整个响应原样。其他响应仍可进行格式压紧和 Record Reduction；Core 仅在 TOON 解码后保留相同的值与类型时采用它。

进入 PostTool 的 Maven 输出可在保留全部记录的同时共享重复字面量模板及下载 URL 前缀，
无需 Stash。识别范围、输出还原方法与验证限制参见 [Maven 构建输出](../../docs/user-guide/zh/tokenless/index.md#maven-构建输出)。

进入 PostTool 的 Gradle 输出可在保留全部记录、失败任务与诊断输出的同时共享重复任务后缀与
模块路径前缀，无需 Stash。识别范围、输出还原方法与验证限制参见 [Gradle 构建输出](../../docs/user-guide/zh/tokenless/index.md#gradle-构建输出)。

进入 PostTool 的 CTest 输出可在保留全部测试顺序、失败状态、诊断输出与汇总尾注的同时共享重复
`/` 与 `::` 测试名前缀以及点线填充，支持串行 `Start`/结果成对行与 `-j` 并行交错流，无需
Stash。识别范围、输出还原方法与验证限制参见 [CTest 测试输出](../../docs/user-guide/zh/tokenless/index.md#ctest-测试输出)。

进入 PostTool 的 Ninja（`[k/N]`）与非冗长 CMake Unix Makefiles（`[PPP%]`）构建进度输出可在保留编译诊断、失败输出与记录顺序的同时共享重复动作词、目录前缀与目标后缀，无需 Stash。识别范围、输出还原方法与验证限制参见 [CMake 与 Ninja 构建输出](../../docs/user-guide/zh/tokenless/index.md#cmake-与-ninja-构建输出)。

进入 PostTool 的 CMake（`VERBOSE=1`）、Ninja（`-v`）与原生 GNU Make（`V=1`）下的 GCC/Clang C/C++ 编译命令行输出也可在保留编译诊断、失败输出、记录顺序及手写短 `Makefile` 路由的同时共享重复编译选项、目录前缀与目标后缀，无需 Stash。识别范围、输出还原方法与验证限制参见 [C/C++ 编译命令行输出](../../docs/user-guide/zh/tokenless/index.md#cc-编译命令行输出)。

## 核心能力

| 能力 | 节省率示例 | 说明 |
|------|-----------|------|
| Schema 压缩 | 参考 fixture 47.3% | 压缩 OpenAI Function Calling 工具定义 |
| Content-aware 响应压缩 | 取决于具体负载 | 把成功 JSON 路由给 `JsonCompressor`；完整候选保留全部字段与空值，节省达到 15% 时优先采用，可恢复的 Record Array 使用 32 条基础预算 |
| Build Log 压缩 | 取决于具体负载 | 清理 SGR 颜色，并可恢复地缩减已识别 Cargo、pytest、unittest/Django、npm/Jest、Vitest、pnpm、Go、Make/C 和通用命令日志的常规进度；pnpm 还可在无需恢复时压紧已识别的通知、依赖清单和装饰条布局，保留全部任务相关事实 |
| 搜索路径共享 | 取决于工作负载 | 默认开启：API 搜索记录及已识别的原生 Shell 搜索共享连续路径；命令或 API 的纯路径列表共享目录前缀，保留全部已收到路径和字节。文件读取跳过路径列表策略。通过 `TOKENLESS_SEARCH_PATH_SHARING_ENABLED=0` 或 SDK `search_path_sharing_enabled=False` 关闭 |
| Git Diff 压缩 | 取决于工作负载 | 默认开启，通过 `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` 或 SDK `diff_compression_enabled=False` 关闭；支持 Git Diff（`git diff`、`git show`、`git log -p`、内联 `git format-patch`）与裸 unified `diff -u`/`diff -ru`。Stage 1 无需 Stash 无损剥离无歧义外围展示 ANSI（外围清理后仍含残余 SGR 的带色 Git Diff 整份原样透传）；Stage 2 保留全部增删行、按 hunk 裁剪远端上下文并提供原文恢复。尚未证实稳定的 Agent 整轮 token 收益 |
| 混合内容区域压缩 | 取决于工作负载 | 跳过识别为源码的输出。通过 `TOKENLESS_MIXED_CONTENT_ENABLED=1` 显式开启：对既非完整结构化文档、也无法被其他领域处理的工具输出，识别显式定界的 typed region——标注 `json`/`csv`/`tsv` 的 fenced code block 与括号平衡的裸 JSON 文档——并用与独立文档相同的压缩器和策略逐段压缩。周围文本逐字节保留，压缩器拒绝的区域逐字节保留，选择 TOON 的 JSON 区域同步更新 fence label。默认关闭 |
| HTML 页面转写 | 取决于工作负载 | 默认开启：把命令或 API 返回的完整 HTML 文档转写为 Markdown，只移除可枚举的非内容元素（脚本、样式、导航、页眉、页脚、侧栏、表单控件、媒体嵌入）并在视图头部计数，提供原文恢复；同类来源中 JSON 字符串值里的 HTML 就地将受支持的富文本子树转写为混合 Markdown，同时原地保留行内 `<svg>`、JSON 数据 `<script>` 载荷、`data-*`/`aria-*` 属性、表单状态等局部 HTML 语义并保持外层 JSON 结构，对含屏幕隐藏/不可读文字或可执行脚本等全局风险的值保持原样；通过 `TOKENLESS_HTML_EXTRACTION_ENABLED=0` 或 SDK `html_extraction_enabled=False` 关闭；文件读取透传 |
| 浏览器快照重编码 | 取决于工作负载 | 默认开启：把命令或 API 返回的 Playwright MCP 无障碍快照无损重编码为 TSV 记录表，仅对交互角色去除冗余 `cursor=pointer`，重复 URL 前缀仅在字符与估算 Token 双降时经 legend 共享；包装、尾注与全部 ref 原样保留，无法解析的输入整体透传，完整原文经 Stash 可取回。chrome-devtools-mcp uid 快照仅识别、原文直通（上游裸引号无显式记录边界，无损不可分解）；通过 `TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` 或 SDK `browser_snapshot_enabled=False` 关闭；文件读取透传 |
| CSV/TSV 表格压缩 | 取决于具体负载 | 压紧引号和记录分隔符时保留全部单元格及行列顺序；无收益时返回原文。不采样删行，不写入 Stash。需要文本替换能力；文件读取透传 |
| TOON 上下文压缩 | 参考响应 17.6% | 将 JSON 编码为 TOON 格式；自 TOON spec v4.4 起也覆盖嵌套 Record 数组与按 ID 建键的对象映射——这两种形状此前编码后大于紧凑 JSON |
| 命令重写 | 60–90% | 通过 RTK 过滤 CLI 输出（支持 70+ 命令）；已识别的构建/测试命令，以及直接或经内置 Wrapper 调用的 `find`、`head`、`tail`、`grep`、`rg`，使整条命令保持原生形式，关闭搜索路径共享也不改变此行为；RTK 自定义 Wrapper 前缀不在此保护范围 |
| Tool Ready | 减少重试浪费 | 旧版调用前预检、自动修复与阻断；当前硬关闭 |

pnpm 布局压紧无需恢复，保留通知正文、全部依赖事实、包总数和完成信息；只有省略的进度
需要 Stash/retrieve。遇到警告、脚本或未知正文后，停止解析剩余后缀。
这不会让 `pnpm install` 豁免 PreTool RTK 改写：仅处理符合现有归属规则、实际进入 PostTool
的原始输出。详见 [pnpm 安装输出](../../docs/user-guide/zh/tokenless/index.md#pnpm-安装输出)。
布局压紧和进度缩减可同时生效，共用现有 `build_log_reduction` 标签；`recoverability` 区分
仅布局的 `lossless` 与包含省略的 `retrievable`。Protocol v2 和 SDK 枚举保持不变。

表中 Schema、响应和 TOON 数字是当前仓库内置参考 fixture 的独立测试
结果，既不是生产范围，也不能相加。实际压缩率取决于 Payload 的大小和结构、排版开销、可移除的 Schema 元数据、
配置阈值，以及工具数据在会话中的占比。短小或已经紧凑的 Payload 可能只节省几个百分
点，也可能直接原样透传。精确输入、命令、完整结果和限制见
[Tokenless 效果度量](../../docs/user-guide/zh/tokenless/measuring-savings.md#运行仓库参考负载)。

Tool Ready 当前在所有 Adapter 中无条件硬旁路，不会读取依赖规范、执行调用前检查、自动修复环境或阻止工具调用。任何环境变量都无法恢复旧行为；重新启用必须修改源码并重新发布。

工具执行后的失败归因、响应压缩、RTK 命令重写、TOON、Stash 和统计是独立能力，仍保持原有行为。

## 适用场景与预期效果

tokenless 优化进入 LLM 上下文前、由它实际处理的工具相关内容，包括工具 Schema、
工具/API 响应和受支持的 Shell 输出；它不触及模型推理与对话历史。收益高度取决于
这些内容在会话中的占比与形态。

### 哪些场景收益高

| 工作负载 | 主要受益策略 | 原因 |
|----------|-------------|------|
| Shell 密集（编译/测试/排查） | Build Log 压缩 + RTK | 已识别的构建/测试命令保留原生输出交给 PostTool 压缩，其他受支持 Shell 命令使用 RTK |
| API/抓取密集（REST、web_fetch） | 响应压缩 + TOON | 格式压紧和 TOON 减少表示开销，同时保留全部字段与空值 |
| 工具数量多的 Agent | Schema 压缩 | 大量 Function Calling 定义可能含冗长描述和可移除元数据 |
| 长响应需保真 | 可逆压缩（Stash） | 截断后可 `retrieve` 原文，端到端无损，可放心收紧阈值 |

### 哪些场景收益低或不适用

- **纯对话/少工具调用**：工具响应占比极低，整体节省接近 0。
- **没有固定最小 Payload**：`compress-schema` 和 `compress-response` 会为每个通过输入
  规则的合法 JSON 生成候选结果。在 Active 模式下，只有候选结果的估算 Token 数严格少于原文时
  才输出它。包含可移除内容的小输入仍可能被压缩，而已经紧凑的较大输入也可能原样透传；CLI 会把
  原因写入 stderr，且不记录统计。在 Dry-run 模式下，CLI 始终输出原文，并可能把较小的候选结果
  记为预测节省。[CLI 参考](../../docs/user-guide/zh/tokenless/cli-reference.md)
  中的描述、字符串、数组和深度阈值只决定单项转换何时触发，并不是整个 Payload 的最小大小；
  Agent Adapter 还可能应用独立的
  [预检门槛](../../docs/user-guide/zh/tokenless/framework-integration.md#adapter-处理规则)。
- **模型推理 token / 计费 token**：不在 tokenless 经手范围。

### 预期效果估算

> 下表比例为**示意性经验估值**，随任务差异很大，非实测常数。

| 会话组成 | 典型占比 | tokenless 能否优化 |
|----------|---------|-------------------|
| LLM 推理输出（文本生成） | ~35% | ❌ 不涉及 |
| LLM 输入（system prompt + 对话历史） | ~40% | ❌ 不涉及 |
| 工具调用参数 | ~5% | ❌ 不涉及 |
| **工具响应（API 返回 + 命令输出）** | **~20%** | **✅ 优化范围** |

**实际节省率 = 面板节省率 × 工具响应占比**

例如：面板显示压缩率 60%，若工具响应占总消耗 20%，实际节省率为 60% × 20% = **12%**。这也是为何在总消耗 1500 万 Token 的实验中节省量观感偏小——tokenless 只作用于其中约 300 万 Token 的工具响应部分。

> 可恢复省略会附带按需操作：`If needed, run in shell: tokenless retrieve HASH`。AgentScope 则看到 `If needed, call tool tokenless_retrieve with hash_or_marker=HASH`，其中 Tool 名称采用实际静态配置。数据仍在 Stash 时可以取回；恢复会增加 Token 开销，并非每次省略都要恢复。历史 `<<tokenless:HASH>>` Marker 仍可读取，但不再生成。建议用 `TOKENLESS_COMPRESSION_ENABLED=0/1` 双跑对照真实节省。至少 33 项且全为 Object 的数组使用 Record Reduction：完整数组进入 Stash，默认保留首尾、错误、结构/数值异常并稳定采样至 32 条基础预算；其他数组截断默认保留头部 32 项与尾部 8 项。完整参数见用户手册 CLI 参考。
> 对支持实时结果替换的 Agent，恢复提示通过已有 Shell Tool 执行裸 Hash 命令；成功的恢复结果原样返回，不会再次压缩。
> 各策略触发条件与阈值见 [用户手册](../../docs/user-guide/zh/tokenless/index.md)。

## 集成路径

### Agent Adapter

SDK、QwenPaw 和 AgentScope 继承与 CLI 相同的压缩环境开关，显式 `TokenlessConfig`
参数优先。Diff 裁剪默认开启。各宿主的剩余边界见
[压缩覆盖与协议限制](../../docs/user-guide/zh/tokenless/framework-integration.md#压缩覆盖与协议限制)。

- **OpenClaw 插件** — 通过 Core 执行 PreTool RTK 改写和实时 PostTool 优化，提供按会话授权的静态恢复工具；宿主 Prompt Hook 不支持替换 Schema
- **copilot-shell 钩子** — Tool Ready（已硬关闭）+ 命令重写；Cosh-NG 支持响应压缩和 Marker 命令恢复，旧 copilot-shell 透传 PostTool；Common BeforeModel 在授权 Retrieve 接入前透传 Schema
- **Hermes Agent 插件** — 把模型可见终端及错误结果优化委托给 Core，通过已有 Shell Tool 支持 Marker 命令恢复；PreTool 阻止后建议式改写默认关闭（`TOKENLESS_HERMES_PRETOOL_RTK=1` 按需开启），无 Schema 压缩
- **Qoder CLI 插件** — Tool Ready（已硬关闭）+ 命令重写 + 通过 `updatedToolOutput` 交付响应 Pipeline + Marker 命令恢复
- **Claude Code 插件** — Tool Ready（已硬关闭）+ 命令重写 + 响应压缩 + TOON；2.1.121 及以上版本支持 Marker 命令恢复
- **Codex 插件** — Tool Ready（已硬关闭）+ RTK 命令重写（PostTool 环境诊断脚本已下线为静默透传）；Codex
  协议不支持替换原始输出，因此不追加压缩副本
- **OpenCode 插件** — Tool Ready（已硬关闭）+ 命令重写 + 响应压缩 + TOON + Marker 命令恢复；V1 插件缺少静态恢复授权，Schema 透传
- **DeepSeek Harness 插件** — 通过 DSH 工具生命周期接入响应压缩与可替换命令错误压缩、按需开启的 RTK 重试建议（`rtkEnabled: true`）以及 Marker 命令恢复
- **Qwen Code Extension** — Tool Ready（已硬关闭）+ 命令重写；当前宿主不支持工具后输出替换，并跳过声明的 Schema 事件
- **QwenPaw 插件** — 通过 QwenPaw 插件系统注册 AgentScope 中间件，进程内调用 `anolisa_tokenless` wheel，提供 Schema 压缩、RTK 命令重写、响应/TOON 压缩和 `tokenless_retrieve` 静态工具恢复
- **Command Code Mod** — Tool Ready（已硬关闭）+ RTK 命令重写 + 响应/TOON 压缩 + Marker 命令恢复，通过 Command Code 的 ModApi 工具 Hook 接入；宿主没有工具 Schema 接缝，因此不提供 Schema 压缩

OpenClaw Plugin 只保留宿主事件转换与逐调用状态：`before_tool_call` 把 `exec` 参数交给
`tokenless compress`（并上报 `post_tool_replacement` 能力），`registerAgentToolResultMiddleware` 在同轮模型请求之前，把实时工具
结果（含 `command_output` 的整型 `exit_code`）交给同一 Protocol v2 入口。Core 持有 RTK、JSON 检测、格式压紧、错误日志压缩、TOON、阈值与最终仲裁；Plugin
把 PreTool 返回的 `output_optimization` 传到匹配的 PostTool。只有完整执行回执确认输出字节未变，且 PostTool 提供注册的完整执行命令，
Core 才恢复原命令以检查文件来源并继续处理；已改变或无法确认的输出保持旁路。
RTK 回退仅接受无损候选。其他结果可通过静态 `tokenless_retrieve` 工具恢复 HTML、Diff、浏览器快照、
日志缩减和 JSON 截断的原文；宿主工具策略需允许该工具。缺少工具注册 API 或会话 UUID 时
只接受无损候选。提交 prompt 时从当前历史刷新 Marker 授权；compaction 撤销旧授权，直到
下次提交 prompt 时根据保留历史重建。新压缩结果仍可立即恢复。会话结束清空授权，新会话不能沿用其他会话的
权限。取回原文不会再次压缩。插件声明 `contracts.agentToolResultMiddleware: ["openclaw"]`，并需在宿主中显式启用。
PostTool 替换单个文本块并保留结果其他字段；Media 与多个 Content Block 透传。不再注册
独立的持久化压缩 hook，避免重复压缩和重复统计。Fail-open 保留宿主交付的结果，
包括此前发生的截断。2026.8.2 等旧版宿主在注册 middleware 后会把文本限制在
100,000 个 UTF-16 Code Unit 内，仍在该限制下受支持；建议使用包含上游提交
`2f620b970a04` 的构建。宿主限制及关闭 PostTool 的方法见
[OpenClaw 兼容说明](../../docs/user-guide/zh/tokenless/framework-integration.md#openclaw)。

该 Adapter 要求 OpenClaw `2026.6.6` 或更高版本；安装脚本在安装前拒绝旧版和无法识别的
版本，Package Metadata 也声明相同下限。运行时缺少 middleware API 或注册抛错时，插件
告警并关闭 PostTool，PreTool 仍可运行；不回退到仅持久化优化。OpenClaw 配置只包含
`rtk_enabled`、`post_tool_enabled`、`tool_ready_enabled` 和 `verbose`；
默认值依次为 `true`、`true`、`true` 和 `false`。旧的 Response、TOON 与工具分类开关已经
删除，所有压缩策略由 Core 统一决定。

独立可选的 `selective-claw` 上下文引擎会持久保存最近一次成功组装的上下文窗口的召回编号。
其 `expand_turn` 工具在缓存淘汰或重启后仍能恢复归档角色和内容一致的完整轮次，保存的消息边界
可排除后来追加的消息。没有可用归档锚点的轮次在缓存丢失后不可用。旧窗口标签可能静默解析为
最新窗口中不同的轮次，同一会话的并发
运行也受此限制。配置与召回边界见[上下文引擎说明](../../docs/user-guide/zh/tokenless/framework-integration.md#openclaw)。

### Agent 开发框架集成

- **通用 Python SDK** — 面向任意 Agent 框架的生命周期 API、单项 Runtime 操作与统计查询。
- **AgentScope 专用层** — 基于通用 SDK，完整开放 Schema 压缩、RTK 改写、响应压缩、
  TOON、受 marker 约束的恢复和归属统计。

## 快速开始

首选 ANOLISA CLI 安装已发布的组件。

安装脚本会把 `anolisa` 放到 `~/.local/bin`。user mode 安装的 `tokenless`
也在这个目录。如果当前 Shell 还找不到命令，先把该目录加入 `PATH`。

```bash
curl -fsSL https://get.agentic-os.sh | bash

# 让默认安装目录在当前 Shell 中生效
export PATH="$HOME/.local/bin:$PATH"
anolisa --version
anolisa install tokenless
tokenless --version
```

已配置 YUM 源的 Alinux 用户也可以安装 RPM 包。

```bash
sudo yum install anolisa tokenless
sudo anolisa --install-mode system adopt tokenless
```

从同一 YUM 源安装 CLI 后，`sudo` 可以从系统路径找到 `anolisa`。`adopt` 会把
直接安装的 RPM 写入 system 状态，adapter 命令随后才能读取组件契约。

另外两条公开安装路径可以独立安装 CLI，但不会写入 anolisa 组件记录。npm 路径
提供预编译的 `tokenless` 二进制以及随包分发的 Agent adapter，需要
Node.js 16.7+（`fs.cpSync` 自该版本起提供，也是包的 postinstall 所需版本）。
curl 路径是独立安装脚本，优先使用 npm，失败时回退到源码构建：

```bash
npm install -g anolisa-tokenless

curl -fsSL https://raw.githubusercontent.com/alibaba/anolisa/main/src/tokenless/scripts/install.sh | bash
```

由于两者都不注册组件，`anolisa adapter enable` 对它们不适用；请改用
`~/.local/share/anolisa/adapters/tokenless/<framework>/scripts/install.sh`
下对应框架的脚本启用。curl 安装脚本会把它创建的内容记录到
`~/.local/share/tokenless/install-receipt`，`scripts/uninstall.sh` 依据该
回执只删除这些路径；其源码构建路径是 CLI-only（没有 adapter），并需要
Git 和 `patch` 下载固定版本的 RTK 源码。Agent 框架可以通过 `install-tokenless` OS Skill 执行同样的步骤。
完整的方式对照见 `docs/user-guide/zh/tokenless/index.md`。

`~/.local/share/anolisa/adapters/tokenless` 与 anolisa 管理的安装共享，因此两条
公开路径都不会盲目接管它。所有权必须被证明：npm 的 postinstall 只刷新带有它
自己或 curl 安装脚本写下的标记的目录，其余一律保留——受管组件安装、旧版本留
下的目录、手工拷贝的目录都一样——并提示包内资源的位置。
`ANOLISA_TOKENLESS_FORCE_ADAPTERS=1` 可强制接管。curl 安装
脚本会把其他所有者放置的目录恢复回去、不为它记录 Adapter 目录，并且用「每次安装
专属的标记」（`.tokenless-owner`）而不只是内容哈希来证明自己记录的内容归自己所有
——anolisa 或直接 npm
安装同一版本会留下逐字相同的字节，此时它的文件、Adapter 资源、框架注册与 npm
全局包都会被保留。中途失败的替换（tag 缺失、构建报错）会把原安装放回，而不是让
机器上没有可用 CLI。

已发布的 npm 软件包支持 Linux x86_64/aarch64、macOS Apple Silicon 和
Intel Mac，以及 Windows x64。`@anolisa/tokenless-darwin-x64` 和
`@anolisa/tokenless-win32-x64` 从 0.9.0 开始提供。独立安装脚本在 macOS 上使用
npm，并拒绝回退到源码构建：它会报错退出而不执行 `cargo`。Windows 请直接使用 npm。

通过 ANOLISA 管理的安装或已执行 `adopt` 的 RPM 会放置可用 adapter，但不会
直接改动 Agent 产品的用户配置。请用拥有该配置的用户执行以下命令，并且只启用
准备使用的 adapter。

```bash
anolisa adapter scan
anolisa adapter enable tokenless openclaw
anolisa adapter status tokenless
```

DeepSeek Harness 必须指定至少一个 profile。需要启用多个 profile 时，应在同一条
命令中列出全部名称，完整集合语义见下文。启动 DSH 时请使用已经启用的名称。

```bash
anolisa adapter enable tokenless dsh --profile <profile>
dsh --profile <profile>
```

### `compress` 压缩入口

共享 Agent Hook 会向 `tokenless compress` 发送生命周期请求；成功且未旁路的（以及显式携带 `exit_code` 的失败）PostTool JSON、符合条件的命令输出 Build Log 和 Diff 会进入 Runtime 内部 Pipeline，纯成功路径还会处理 CSV/TSV 表格、HTML、浏览器快照与混合区域。省略 `exit_code` 的 Tool Error 与 Level E1 硬退出/短错误会旁路压缩、保留原始输出（环境错误归因已下线，`additional_context` 恒为 `None`）；携带 `exit_code` 且满足阈值（默认 `400` 字符）的失败进入受 `FactInvariantGuard` 守卫的 Level E2 压缩。

在默认的 `post_tool_replacement: "full_retrievable"` 能力下，PreTool 会跨直接调用和内置 Wrapper（含 `env -C`/`-S`、`timeout`、`time`、`nice`、`nohup`、`uv run` 等）保持已识别的 Cargo、pytest、npm/Jest、Go、Make 构建/测试命令以及原生预览/搜索调用（`find`、`head`、`tail`、`grep`、`rg`）不变，使其输出只由 PostTool 处理。声明 `lossless_only` 的宿主仅对预览/搜索保留原生形式，声明 `none` 则关闭豁免并恢复 RTK 改写。其他受支持命令仍可由 RTK 改写；只有完整执行回执确认输出字节未变，且 PostTool 提供注册的完整执行命令，成功结果才继续进入 PostTool，并保留原命令对应的文件来源保护。

Claude Code 2.1.121 及以上版本、Qoder CLI、
OpenCode、Command Code 和 Cosh-NG 能替换实时结果；同时裸 `tokenless` 可从 Shell `PATH` 解析时，其
PostTool 请求才启用恢复能力。压缩 Marker 会提示模型通过已有 Shell Tool 执行精确的
`tokenless retrieve` 命令。Hook 只识别成功执行、参数为
有效 Hash 或 Marker 的单条恢复命令，并让其结果绕过压缩，避免二次处理。旧 copilot-shell 和
不能替换结果的宿主保持无损模式。BeforeModel Schema 压缩仍需要独立的授权恢复能力。
请求/响应契约和可执行示例见
[CLI 参考](../../docs/user-guide/zh/tokenless/cli-reference.md#compress)。

当已采纳的 `before_model` 压缩复用已有 Schema 恢复数据时，统计仍记录本次输出的
恢复关联，并标记为 `retrievable`。刷新数据不会把截断变成无损操作，也不会转移
回滚删除权限。未采纳的候选不记录已输出恢复关联；已有数据仍可供先前调用者恢复。
本次修正不重写历史统计记录。

### Schema 压缩 CLI

`compress-schema` 支持单个工具定义、工具定义 JSON 数组，以及包含顶层
`tools` 数组的完整请求对象。处理完整请求对象时不传 `--batch`；其中的 OpenAI
Wrapper、Gemini `functionDeclarations` 工具对象及裸 Function Calling 定义会被压缩，
非函数工具及 `tools` 之外的字段会原样保留。

```bash
# 单个工具定义
tokenless compress-schema -f tool.json

# 工具定义数组
tokenless compress-schema -f tools.json --batch

# 包含顶层 tools 数组的请求对象
tokenless compress-schema -f request.json
```

### TOON 压缩 CLI

`compress-toon` 将 JSON 编码为 TOON 格式（`decompress-toon` 解码回
JSON）。短于 500 字符的负载默认原样透传（与 Adapter Hook 应用的最小
长度一致）；传入 `--min-toon-chars 0` 可强制编码。含有 TOON 无法精确
承载的数值（`1e-400`、`-0.0`、`1e3`，或超出 `f64` 精度的小数）的负载
同样原样透传，与 PostTool 自动路径的闸门一致：

```bash
# TOON 编码（短负载，本次调用关闭最小长度门槛）
echo '{"name":"Alice","age":30}' | tokenless compress-toon --min-toon-chars 0
# name: Alice
# age: 30

# TOON 解码回 JSON
printf 'name: Alice\nage: 30\n' | tokenless decompress-toon
# {"name":"Alice","age":30}
```

从源码构建适合开发者。

```bash
git clone <repo-url>
cd Token-Less

# 完整安装，构建并安装二进制，随后部署所有 adapter
make setup
```

源码安装会把 `tokenless` 放在 `~/.local/bin`，并部署开发所需的全部 adapter。
RTK 已链接进 `tokenless`，改写后的命令通过 `tokenless rtk` 执行。

### 构建 Python SDK

框架开发者可以从源码构建 Python API：

```bash
make python-wheel
python3 -m venv /tmp/tokenless-python
/tmp/tokenless-python/bin/pip install target/wheels/anolisa_tokenless-*.whl
```

该目标要求系统可发现 CPython 3.11+ 开发环境，并默认通过 `uvx` 提供
Maturin。请先安装 [`uv`](https://docs.astral.sh/uv/)，或者在 `PATH` 中已有
兼容 Maturin 时执行 `make python-wheel MATURIN=maturin`。执行
`cargo test --workspace` 同样需要该 Python 环境；普通 Cargo workspace 默认
命令不包含 Python Extension。

`anolisa_tokenless` 模块支持 CPython 3.11 及更高版本，但只能在构建该原生
Wheel 的对应平台使用。它开放四个 Tokenless 生命周期接口，并内置对应平台的
`tokenless` 可执行文件来运行改写后的命令；TOON 已链接进原生 Runtime，
不依赖 Tokenless CLI 或系统 helper。仓库会构建并测试该包，
但目前尚未发布到 PyPI。可运行生命周期与 Stats 示例见
[Python SDK 指南](../../docs/developer-guide/zh/sdk/tokenless/index.md)，AgentScope 挂载见
[AgentScope SDK 集成](../../docs/developer-guide/zh/sdk/tokenless/agentscope.md)，产品 Adapter 见
[Agent 集成指南](../../docs/user-guide/zh/tokenless/framework-integration.md)，内部契约见
[Runtime 设计](docs/design/runtime-library_zh.md)。

同一个 Wheel 还提供不依赖 CLI 的只读 typed Stats 查询。可以让 `TokenlessStats` 指向
Runtime 使用的状态目录，或使用延迟创建的 `sdk.stats`：

```python
from anolisa_tokenless import TokenlessStats

stats = TokenlessStats("/absolute/path/to/tokenless-data")
summary = stats.summary()
print(summary.total.tokens_saved, summary.total.tokens_saved_percent)
```

Token 数量是估算值，并且只有产生正向节省的操作才会记录。`show()` 和详细 `diff()`
结果可能包含 `stats.db` 中保存的敏感工具输入与输出。这里的只读是指 API 能力；客户端
打开时遵循 CLI 初始化流程，可能创建或迁移 `stats.db`，因此数据目录必须可写。
`summary(limit=None)` 和 `compare(..., limit=None)` 最多查询最近 10,000 条记录；Session
或 Tool-use Diff 最多读取最近 10,000 条匹配记录。要获得有意义的对比，应先传入 dry-run
Session，再传入启用 Tokenless 的 Session。

### OpenCode 安装

V1 `tool.definition` 缺少按 Marker 授权静态恢复所需的会话／模型调用上下文，
Common Hook 因此保留原始 Schema。响应压缩和命令重写仍然可用；OpenCode V2 插件 API 需要单独迁移。

OpenCode 适配器通过 `tool.execute.before/after` 原生插件事件注册已硬关闭的 Tool Ready、
RTK 命令重写和响应/TOON 压缩；`tool.definition` 保持工具 Schema 原样。
压缩后的响应会替换原始模型可见输出，避免重复占用上下文。
响应中包含 Retrieve Marker 时，模型可以通过已有 Shell Tool 执行其中的
`tokenless retrieve` 命令；成功的恢复结果会绕过压缩并原样返回。

通过 ANOLISA 启用已安装的插件，然后重启 OpenCode：

```bash
anolisa adapter enable tokenless opencode
```

driver 按 `OPENCODE_CONFIG_DIR`、`XDG_CONFIG_HOME/opencode`、`~/.config/opencode`
的顺序选择目录并创建 `plugins/tokenless.js`。它不读取 `TOKENLESS_OPENCODE_CONFIG_DIR`；
如需共用自定义目录，请设置 `OPENCODE_CONFIG_DIR`。enable 会接管指向同一源路径且不经过目录别名的现有链接，
`anolisa adapter disable tokenless opencode` 会删除该链接。两种操作后都应重启 OpenCode。

独立源码安装可使用：

```bash
make opencode-install
```

Bundle 生命周期脚本额外支持最高优先级的 `TOKENLESS_OPENCODE_CONFIG_DIR` 覆盖。
两种方式都会拒绝冲突的文件或链接。在 ANOLISA disable 后若要恢复独立管理，重新运行
`make opencode-install` 或 Bundle 中的 `scripts/install.sh`。
完整生命周期参阅[框架集成](../../docs/user-guide/zh/tokenless/framework-integration.md#opencode)。

### Command Code 安装

Command Code（`cmd`）以松散文件的形式发现 `~/.commandcode/mods` 下的用户级 Mod，并用 jiti
编译，因此该 Adapter 只提供一个自包含的 TypeScript Mod，并用软链接完成注册。Command Code
从文件名推导出的 Mod 名称 `tokenless`，就是 `cmd mods list` 显示的名称，也是
`cmd mods disable tokenless` 接受的名称。

ModApi 只提供两个可变更的工具 Hook，没有工具 Schema 接缝，因此不支持 Schema 压缩；独立的
`tokenless compress-schema` 命令不受影响。

| 策略 | Hook | 行为 | 状态 |
|---|---|---|---|
| Tool Ready | `beforeToolCall` | 注册为静默透传；不检查、不修复、不注入、不阻断 | ⛔ 已硬关闭 |
| 命令重写 | `beforeToolCall`（`shell_command`、`powershell`） | 通过 RTK 重写 Shell 命令，并原样保留其余输入字段 | ✅ 生效 |
| 响应 + TOON 压缩 | `afterToolCall` | 替换结果中模型可见的文本，非文本块保持原位；文本块被非文本块分隔的结果整体不改写 | ✅ 生效 |
| Schema 压缩 | — | ModApi 没有工具定义 Hook | ⛔ 宿主不支持 |

当前尚未提供 `cmd` 的内置 ANOLISA Driver，因此 `anolisa adapter scan` 不会列出它，
`anolisa adapter enable tokenless cmd` 会报告未知 Framework。请改用随包生命周期脚本注册：

```bash
make cmd-install
```

脚本依次从 `TOKENLESS_CMD_MODS_DIR`、`COMMANDCODE_HOME`、`~/.commandcode` 解析 Mod 目录，
把 `mods/tokenless.ts` 建成指向随包 Mod 的软链接，并拒绝替换不属于它管理的文件或链接。
`make cmd-uninstall` 只移除该链接。当 `PATH` 上没有 `cmd` 时，安装脚本只打印提示并以 0 退出，
因此在没有安装 Command Code 的机器上 `make setup` 仍能正常完成。

这两个覆盖变量都只作用于安装脚本自身：Command Code 只扫描 `~/.commandcode/mods` 以及它自己
`mods.paths` 设置中列出的 Mod 文件，并不读取这两个变量，因此当解析出的目录不是
`~/.commandcode/mods` 时，安装脚本与 `detect.sh` 都会打印告警。请把 Mod 文件本身加入
`~/.commandcode/settings.json` 的 `mods.paths`——该设置接受的是 Mod 文件而不是它们所在的目录，
写成目录会被宿主以 `configured mod path not found` 拒绝——或用
`cmd --mod <mods 目录>/tokenless.ts` 按会话加载；路径含空格时要加引号，否则会被 shell
拆成多个参数。

Mod 在每个进程中只加载一次，因此安装或移除后需要开启新会话或执行 `/reload`。完整生命周期
参阅[框架集成](../../docs/user-guide/zh/tokenless/framework-integration.md#command-code-cmd)。

每次 Hook 调用都失败即放行：运行器缺失、Hook 超时或返回内容无法解析时，工具调用都会保持
Command Code 原本的行为。响应中含 Retrieve Marker 时，Command Code 可以通过自己的 Shell
工具执行内嵌的 `tokenless retrieve` 命令，适配器会让该恢复结果走 Core 旁路，不再二次压缩。

### 千问办公插件（Windows x64 本地模式）

Windows x64 支持原生 `tokenless.exe`、npm 启动器和千问办公 PowerShell
Hook，不支持 Windows ARM64。使用 `npm install -g anolisa-tokenless` 安装已发布的软件包。
源码构建请参阅 [Windows 构建说明](../../docs/developer-guide/zh/tokenless/windows.md#在-windows-上构建和测试)，
不需要 Git Bash 或 WSL。

Python Adapter 注册 PowerShell `PostToolUse` Hook。Bash 和 PowerShell 命令按原始参数执行。
PostTool 使用共享命令输出策略并保护文件内容。
参见[Windows 安装与验证](../../docs/user-guide/zh/tokenless/framework-integration.md#千问办公windows-x64-本地模式)。

### 千问办公插件（macOS）

`qwenwork` Adapter 同时支持千问办公 QwenWorkCN 的原生 Bash 和 macOS 工作区 Shell。
适配器为**所有工具**注册 `PostToolUse`，按公共策略压缩符合条件的完整结果。`mcp_list`、`mcp_get`、
`mcp_call` 仅包含遥测信息的回调保持透传，不会用遥测替换真实响应；完整 MCP 响应仍可压缩。
统计归属为 `qwenwork`。工作区 Shell Hook 的数据库使用系统用户的 `~/.tokenless`，
或 `TOKENLESS_DATA_DIR` 指定的有效绝对路径。仅用于恢复的 `PreToolUse` Hook 将独立的
`tokenless retrieve <hash>` 命令转发给插件自带的 CLI（如果存在），并以只读方式打开同一份 Stash。

运行 `anolisa install tokenless` 后，退出千问办公，再显式旁加载插件：

```bash
anolisa --dry-run adapter enable tokenless qwenwork
anolisa adapter enable tokenless qwenwork
anolisa adapter status tokenless
```

完成后重启千问办公并开启新会话，在应用内检查激活状态。CLI 验证受管理文件，
加载和激活状态保持 `unknown`。旁加载不修改 settings，也不自动启用已禁用的插件。
Linux VM 会话仍不受支持。工作区 Shell 的状态遵循 Tokenless 数据目录设置，
其单个 MCP 文本块按 Shell 输出处理。已有脚本管理的安装需先用原脚本卸载，再通过 CLI 启用；
CLI 管理的副本使用 `anolisa adapter disable tokenless qwenwork` 卸载。
安装、卸载及兼容性基线参见[千问办公集成](../../docs/user-guide/zh/tokenless/framework-integration.md#千问办公macos)。

### QwenPaw 安装

QwenPaw 适配器是一个原生 QwenPaw 插件：`plugin.py` 通过 `api.register_middleware` 注册
AgentScope 中间件，通过 `api.register_tool` 注册 `tokenless_retrieve` 工具，并直接调用进程内的
`anolisa_tokenless.TokenlessSdk`。`on_model_call` 压缩工具 Schema，`on_acting` 在 QwenPaw 审批之后
用 RTK 改写 `execute_shell_command` 的输入，并默认按 `api_response` 替换工具结果中的文本块（覆盖其余内置工具、MCP 工具、Skill 与自定义插件工具；显式的文件读取、媒体查看与上下文回溯内置工具原样透传）。

```bash
make qwenpaw-install
```

自带安装脚本在隔离的临时工作目录中准备插件，再发布到 `<工作目录>/plugins/tokenless/`
（`QWENPAW_WORKING_DIR`，否则 `COPAW_WORKING_DIR`，否则已存在的 `~/.copaw`，否则
`~/.qwenpaw`）。新安装带有 `.tokenless-owner` 归属标记；升级时，整个旧目录及用户文件会保留
在安装器打印的备份位置。无标记的旧目录或其他插件目录若文件不同，会被拒绝；检查内容后可设置
`ANOLISA_TOKENLESS_FORCE_ADAPTERS=1`，保留备份并安装新插件。符号链接和普通文件始终被拒绝，
旧目录冲突也会使 `make setup` 停止。启动或重启 QwenPaw 后插件才会加载。

**从 0.9.10 或更早版本升级时**，若 `make setup` 提示 `ownership is unverified`，
请先确认提示中的目录属于之前用 Tokenless 自带脚本安装的插件。然后在 `src/tokenless`
目录下执行一次 `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1 make qwenpaw-install`，单独重试
QwenPaw 安装步骤。记下脚本打印的备份路径以便取回个人文件，然后重启 QwenPaw。

独立的 `anolisa adapter enable tokenless qwenpaw` 会核验自己的归属凭据，升级受管插件时会
备份原目录。命令与脚本使用不同的归属标记，后续升级请沿用原来的安装方式。
冻结打包的 QwenPaw 桌面版本尚未验证，安装在临时目录中的
依赖可能随其清理而丢失。详情见[框架集成指南](../../docs/user-guide/zh/tokenless/framework-integration.md#qwenpaw)。
统计记录默认写入 `<workspace>/.tokenless`；可在 QwenPaw 环境中设置绝对路径
`TOKENLESS_DATA_DIR` 覆盖此目录。

在把 Bundle 交给 QwenPaw 之前，安装器会先探测这个 wheel URL，资产返回 `404` 时给出说明性报错并停止。
离线或镜像网络可用 `ANOLISA_SKIP_WHEEL_PREFLIGHT=1` 跳过探测；
`ANOLISA_TOKENLESS_PROBE_TIMEOUT` 用于设置单次探测的超时秒数（默认 15）。完整参考见
[故障排查](../../docs/user-guide/zh/tokenless/troubleshooting.md#qwenpaw-安装提示-sdk-wheel-不可用)。

### DeepSeek Harness 插件

DSH 原生 Bundle 默认关闭 PreTool RTK（`rtkEnabled: false`），设置 `rtkEnabled: true` 可按需
开启阻止后建议式重试。同一 Agent 原样执行建议命令时，DSH 保留重试的调用 ID。
适配器把原调用 ID 传给 Core，以便匹配 RTK 回执，判断是否继续压缩 RTK 未改动的输出。
在 `tools/post-execute` 阶段，适配器把可替换的单文本工具结果——以及非 `isError`、
无 signal、未超时的可替换结构化命令失败结果——连同 `exit_code` 交给 Tokenless
PostTool Core。内容检测、JSON 格式压紧、错误日志压缩、TOON 选择与最终接受均由 Core
负责；环境错误归因已下线，压缩开启且失败结果可替换时只返回优化后的输出。缩减结果包含 Retrieve Marker 时，模型可以通过已有 Shell Tool 执行其中的
`tokenless retrieve` 命令。Adapter 从 `exec.arguments.command` 检查成功执行的单条恢复命令，
并让其结果绕过 Core 压缩、原样返回。只有裸 `tokenless` 能从 Shell 的 `PATH` 解析到
`tokenlessBin` 或 `TOKENLESS_BIN` 为 Core 选中的同一个可执行文件时，Adapter 才启用可恢复压缩；
仅给 Plugin 配置绝对路径，或让裸命令指向另一个二进制，都不足以执行 Marker 恢复。
DSH 会从模型 Shell 命令中清除继承的 `TOKENLESS_*` 环境变量，因此 Adapter 会把选定的状态目录
以及可选统计库和 Stash 库覆盖作为受控 DSH Shell 信息发布，并让 Core 使用相同路径。默认目录
是会话工作区中的 `.tokenless`，其中包含自忽略的 `.gitignore`；如需覆盖，应在启动 DSH 前设置
`TOKENLESS_DATA_DIR`、`TOKENLESS_STATS_DB` 或 `TOKENLESS_STASH_DB`，且路径必须可从 DSH Shell
沙箱访问。关闭响应压缩后，错误指引仍会工作。

需要启用多个 DSH profile 时，应在同一条命令中重复传入 `--profile`。

```bash
anolisa adapter enable tokenless dsh \
  --profile web \
  --profile headless
```

每次 enable 或 re-enable 都会把本次传入的 profile 视为完整目标集合。旧 receipt
中已有但本次没有列出的 profile 会卸载 Bundle，因此每次都要列出需要继续使用
Tokenless 的全部 profile。每个名称必须与 `dsh --profile <profile>` 使用的名称
一致。配置写在对应 profile 的 `cordis.patch.yml` 中。全部配置项和默认值见
[DeepSeek Harness 集成参考](../../docs/user-guide/zh/tokenless/framework-integration.md#deepseek-harness-原生处理路径)。

### AgentScope 框架集成

AgentScope 1.0.11 至 1.0.x 及 AgentScope 2.0.x 应用需要显式安装两个相同版本的 Python
Wheel。框架集成直接调用 `anolisa-tokenless` Runtime，不会启动 CLI 子进程。两个 Python
包当前都尚未发布到包索引。当前应从源码 checkout 构建并同时安装两个 Wheel：

```bash
make python-wheel agentscope-wheel
python -m pip install \
  target/wheels/anolisa_tokenless-*.whl \
  target/wheels/anolisa_tokenless_agentscope-*.whl
```

两个大版本使用相同的公开入口和配置对象；由于 AgentScope 1.x 与 2.x 提供的生命周期
扩展点不同，仅最后的挂载方式不同。

AgentScope 1.x 使用 Tokenless Toolkit，因此在 Agent 构造前后动态注册的普通工具和
MCP 工具都会获得相同的生命周期处理。安装时必须显式提供 Session 标识。

```python
from agentscope.agent import ReActAgent
from anolisa_tokenless import ContentOrigin
from tokenless_agentscope import TokenlessAgentScope, TokenlessConfig, ToolContract

integration = TokenlessAgentScope(
    TokenlessConfig(
        data_dir="/absolute/path/to/tenant-tokenless-data",
    ),
    tool_contracts={
        "application_tool": ToolContract(ContentOrigin.API_RESPONSE),
    },
)
toolkit = integration.create_toolkit()
toolkit.register_tool_function(application_tool)
agent = ReActAgent(..., toolkit=toolkit)
integration.install(agent, session_id="conversation-id")
```

AgentScope 2.x 在构造阶段接收恢复 Tool 和中间件；该方式从 2.0.0 即可使用，不依赖后续
补丁版本才新增的 Toolkit 动态修改接口。

```python
from agentscope.agent import Agent
from agentscope.tool import Toolkit
from anolisa_tokenless import ContentOrigin
from tokenless_agentscope import TokenlessAgentScope, TokenlessConfig, ToolContract

integration = TokenlessAgentScope(
    TokenlessConfig(
        data_dir="/absolute/path/to/tenant-tokenless-data",
        # retrieve_tool_name="tenant_tokenless_retrieve",
    ),
    tool_contracts={
        "application_tool": ToolContract(ContentOrigin.API_RESPONSE),
    },
)
toolkit = Toolkit(tools=[*application_tools, *integration.tools])

agent = Agent(
    ...,
    toolkit=toolkit,
    middlewares=integration.middlewares,
)
```

AgentScope App 从 2.0.3 开始支持。它会在配置的绝对基础目录下，为每个
user/agent/session 派生独立的 Tokenless 数据目录：

```python
from agentscope.app import create_app

app = create_app(..., **integration.app_options())
```

`app_options()` 只提供一个 Middleware Factory。AgentScope 通过该 Middleware 实例的
`list_tools()` 发布静态 Retrieve Tool，并在 `AgentState.middle_context` 中持久化 Marker 授权。

如果应用已经定义 `tokenless_retrieve`，应在 `TokenlessConfig` 中设置唯一的
`retrieve_tool_name`；App 组装阶段不会把其他工具暴露给该 factory，无法预先检查重名。

AgentScope 2.0.0 至 2.0.2 只支持直接构造 Agent；这些版本的 App API 尚未同时提供由
Middleware 发布 Tool 和持久化 Middleware 状态的能力。原有 `TokenlessMiddleware` 2.x API
继续保留兼容；新代码应使用 `TokenlessAgentScope`。

AgentScope 为已知的 Shell、文件和 API 工具提供显式契约。每个自定义工具都必须注册
`ToolContract`：从 `COMMAND_OUTPUT`、`FILE_CONTENT` 或 `API_RESPONSE` 中选择来源，
并且只为可能由 RTK 改写的命令设置 `command_field`。未知自定义工具会在注册阶段或
Model 边界快速失败，不会根据输出文本猜测来源。压缩阈值、TOON 选择、诊断和 Retrieve
授权都保留在 Rust Core。

只读 Retrieve Tool 的声明保持静态，并在模型调用之间留在工具列表中；它只接受本次模型
调用保留的精确 Marker 集合中的 Hash。直接构造 Agent 时，每个用户或租户必须显式传入
不同的绝对 `data_dir`；省略 `data_dir` 时，`TOKENLESS_DATA_DIR` 只作为进程级回退。除非
应用有明确生命周期策略，否则保留默认一小时 Stash TTL，且不要依赖跨节点恢复。

两个 AgentScope Adapter 都启用 Schema 压缩、RTK 命令改写、响应压缩、TOON、恢复、
环境错误提示和逐调用归属。原生 Wheel 直接链接 TOON，并通过内置的 `tokenless` 可执行文件运行改写后的命令，不搜索系统可执行文件。
宿主对象和流式 chunk 保持不变，只转换复制后的调用参数和最终模型可见文本。Tool Ready
仍保持硬关闭。

## Raw 打包

Raw 打包接收同一目录中已经构建好的 `tokenless`，并按照
组件维护的稳定目录结构生成制品：

```bash
make package-raw \
  BIN_DIR="$PWD/target/release-bins" \
  TARGET_OS=linux \
  TARGET_ARCH=aarch64 \
  OUTPUT_DIR="$PWD/dist"
```

Raw 支持矩阵为 `linux-x86_64`、`linux-aarch64`、`macos-aarch64` 和 `macos-x86_64`。
输入可使用 `darwin`/`arm64`、`amd64`/`x64` 别名，产物名始终采用 ANOLISA
规范名称。脚本不会执行跨平台二进制，而是直接检查 ELF 或 Mach-O 架构，
并负责嵌入组件自维护的 `.anolisa/component.toml`、展开适配器 Hook 符号链接、
统一权限以及生成可复现的
`tokenless-<version>-<os>-<arch>.tar.gz`。需要固定其他时间戳时可传入
`SOURCE_DATE_EPOCH`。

Release 和 Preview 构建均在 Linux 上交叉编译两种 macOS 架构，最低支持
macOS 11.0。Intel Mac 使用已准备好的 `darwin11-x86_64` profile，同时生成
内置 RTK 的 `cp311-abi3-macosx_11_0_x86_64` Python wheel。新增构建支持
不会为此前已发布的版本补充 Intel 制品。
历史源码 tag 的 Preview 保留该源码的目标矩阵；共享矩阵引入前的 tag
继续构建原有的三个目标。

npm 打包同样从 `target/npm-prebuilt` 下读取预构建的 `linux-x64`、
`linux-arm64`、`darwin-x64`、`darwin-arm64` 四个二进制目录，并负责校验和组装：

```bash
node packaging/npm/package-npm.js --all
```

固定目录结构和单目标接口见 [npm/README.md](npm/README.md#packaging-for-npm)。

## 查看 Token 节省明细

`tokenless stats serve --data-dir /var/lib/tokenless --credential-file /run/secrets/tokenless-query`
提供独立的只读 HTTP 查询服务，默认监听 `127.0.0.1:7397`，通过 Bearer 凭据校验。
两个文件路径为部署占位值，统计数据库必须已存在。
接口、分页和内容访问约定见 [CLI 参考](../../docs/user-guide/zh/tokenless/cli-reference.md#只读-http-查询)。

`stats summary` 用于查看合计；`show` 用于原样打印完整的压缩前后内容；
`diff` 用于解释估算 Token 节省，并只突出发生变化的行：

```bash
tokenless stats summary
tokenless stats summary --limit 1000
tokenless stats summary --compare <baseline-session> <active-session>
tokenless stats show 42
tokenless stats diff 42
tokenless stats diff --session <session-id>
tokenless stats diff --session <session-id> --tool-use-id <tool-use-id>
tokenless stats diff 42 --json
```

摘要中的压缩节省量只覆盖选中的最新记录（默认最多 10,000 条），并排除 dry-run。
如果窗口未覆盖全部存储记录，则省略取回成本和净节省量，避免把全历史取回成本
错误归入有限窗口。文本输出会说明原因；JSON 新增 `summary_scope`，包含
`records_selected`、`records_total` 和 `complete`，这些条数在排除 dry-run 前统计。
完整窗口仍提供取回成本和净节省量。记录、条数与成本来自同一 SQLite 读取快照，
无需迁移已存储的数据。


`stats summary --limit` 必须为正整数；`--limit 0` 会在解析阶段被拒绝。
`--compare` 在任一 Session 没有记录时失败，而不是报告 0% 节省。Session
总览只包含指标；单记录和 tool-use 报告包含 unified content diff。只有相邻
active 阶段的输出与输入内容完全一致时才会串成一条链，从而避免重复计算中间
阶段的 Token。完整选项和度量限制见
[Tokenless 效果度量](../../docs/user-guide/zh/tokenless/measuring-savings.md)。

## Trace 关联

导出的 SLS 记录会带上产生它的宿主 span 的 trace 标识，AgentLoop
这类可观测后端因此可以把 Token 节省量归因到具体 trace。两个可选
环境变量负责传入该标识：

- `TOKENLESS_TRACEPARENT` —— 面向 Adapter 的覆盖项，优先读取。
- `TRACEPARENT` —— 标准 W3C 变量，覆盖项缺失、为空或无法解析时使用。

注入是启动方的责任：OpenTelemetry 只在进程内 carrier 中保存 active
span，不会导出到子进程，因此需要关联能力的宿主或 Adapter 必须
在启动 Tokenless 前写入其中一个。没有可用上下文时记录结构不变，
且该标识只写入 SLS JSONL，不会写入本地 `stats.db`。详见
[Tokenless 效果度量](../../docs/user-guide/zh/tokenless/measuring-savings.md)
与
[配置与数据隐私](../../docs/user-guide/zh/tokenless/configuration-and-privacy.md)。

## 数据库位置

Tokenless 默认将统计数据和可逆压缩数据分别存储在
`~/.tokenless/stats.db` 与 `~/.tokenless/stash.db`。可为两个数据库统一
指定目录：

```bash
export TOKENLESS_DATA_DIR="$HOME/path/to/tokenless-data"
```

该目录可以是当前用户有权访问的任意绝对路径，包括 `/var/lib` 下由服务管理
的目录；文件系统根目录、相对路径和父目录遍历会被拒绝。若只需自定义一个
数据库，现有的 `TOKENLESS_STATS_DB`、`TOKENLESS_STASH_DB` 和 `--stash-db`
覆盖项优先级更高，但必须位于真实用户 home 或选定的数据目录下。配置文件
仍位于 `~/.tokenless/config.json`。

## Tool Ready

旧版 Tool Ready 会在工具调用前预检 `tool-ready-spec.json` 中声明的环境依赖，
缺失时报告 `NOT_READY` 并提示跳过重试。当前已无条件硬关闭，Hook 会在读取规范、
检查、修复或阻断之前返回；工具执行后的失败归因保持独立。

```bash
# 报告单个工具对应的硬关闭状态
tokenless env-check --tool Shell

# 报告全部工具模式的硬关闭状态
tokenless env-check --all

# 报告清单模式的硬关闭状态
tokenless env-check --checklist

# 机器可读的硬关闭状态；不会输出 tools/summary 清单
tokenless env-check --checklist --json

# 为兼容性保留；不会检查或修复环境
tokenless env-check --tool Shell --fix
```

这些命令当前只报告 Tool Ready 已硬关闭，不会检查或修改环境。
所有 JSON 模式都只返回相同的三个字段：

```json
{"tool":"checklist","status":"UNKNOWN","enabled":false}
```

`tool` 表示指定的工具或 `all`/`checklist` 范围。硬旁路生效期间绝不会输出
休眠旧版实现的 `tools` 与 `summary` 清单字段。

## 架构

安装产物检查与可选的真实 Agent 任务见
[发布前回归测试](tests/release_regression/README_zh.md)，分别报告工具输出节省和恢复开销。

要回放 OpenClaw 插件加载和 compaction 契约，先运行 `make test-adapters` 构建 debug CLI
和插件。使用 Node.js 24.15.0，将宿主安装到临时目录，再运行显式的契约测试目标：

```bash
openclaw_test_root="$(mktemp -d)"
npm install --prefix "$openclaw_test_root" --ignore-scripts --no-audit --no-fund openclaw@2026.6.6
make test-openclaw-host-contract OPENCLAW_TEST_DIST="$openclaw_test_root/node_modules/openclaw/dist"
```

最低支持版 2026.6.6 和 2026.8.2 均已通过这项回放；将安装版本换成 `openclaw@2026.8.2`
即可验证后者。最低版本已在自动 compaction 时触发 `after_compaction`。此目标必须提供
`OPENCLAW_TEST_DIST`，缺少时直接失败，不会跳过宿主测试。它检查 manifest 工具注册、
compaction 立即撤权、新结果恢复，以及 Core 接受的三种恢复引用，包括历史
`<<tokenless:HASH>>` Marker。测试只调用本地 Core 和宿主回调，不调用模型。

要用本地脚本模型检查 OpenClaw 的实时交付边界，先构建 CLI 和插件，再执行
与本地 Docker 镜像对应的命令：

```bash
python3 tests/test-openclaw-gateway.py --image tokenless-test-agent-openclaw:2026.8.2 --host-output-policy legacy
python3 tests/test-openclaw-gateway.py --image tokenless-openclaw-full:2f620b970a04 --host-output-policy normalized
```

镜像需提供对应的 OpenClaw 构建和 Python 3.11+。本文的 2026.8.2 镜像使用 `legacy`；
源码包含上游修复 `2f620b970a04` 的构建使用 `normalized`。应根据源码来源选择，
不能仅依赖版本字符串。测试覆盖透传、立即替换、持久化、统计单次计数和 Core 失败恢复；
会打印证据目录，不发送云端请求。

- `crates/tokenless-schema/` — BeforeModel 工具 Schema 压缩：`SchemaCompressor`
- `crates/tokenless-ccr/` — 可逆压缩缓存（Compress-Cache-Retrieve）
- `crates/tokenless-runtime/` — 生命周期 API 与 Runtime 内部的 `PostToolPipeline`
- `crates/tokenless-protocol/` — 版本化 Adapter 契约与共享 `heuristic-v1` Token Estimator
- `crates/tokenless-compressors/` — 已接入 PostTool 的 `JsonCompressor`、`TabularCompressor` 与 `BuildLogCompressor`
- `crates/tokenless-cli/` — CLI 二进制
- `python/tokenless/` — 面向 CPython 3.11+ 的 PyO3 `anolisa_tokenless` 包
- `python/agentscope/` — 独立的 AgentScope 框架集成与 Wheel 元数据
- `adapters/tokenless/` — 面向具体 Agent/CLI 的 Plugin、Hook 与 Extension 适配器包
- `adapters/tokenless/dsh/`。DeepSeek Harness 原生 Bundle
- `adapters/tokenless/cmd/` — Command Code 适配器：jiti 加载的 TypeScript Mod 与生命周期脚本
- `third_party/rtk/` — RTK 命令重写引擎（vendored）
- `packaging/raw/` — Tokenless 自维护的 ANOLISA Raw 打包与目标校验

## 前置依赖

- **Rust** toolchain >= 1.91 — 工作区 MSRV，RTK 同样需要
- **just** — 用于下载并应用 RTK Patch
- **Git** — 用于通过 justfile 下载 RTK 源码
- **CPython 3.11+ 开发环境与 uv** — 仅构建 Python Wheel 或显式包含全部
  workspace member 的命令需要

## 许可证

Apache License 2.0 — 详见 [LICENSE](../../LICENSE)。
