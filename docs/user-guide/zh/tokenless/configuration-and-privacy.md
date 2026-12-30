# Tokenless 配置与数据隐私

[English](../../en/tokenless/configuration-and-privacy.md)

Tokenless 默认启用压缩、本地统计和 SLS 度量。由于本地统计和 Stash 可能包含完整工具输出或被截断的原始 Payload，处理源代码、凭证和生产日志前应先确认这些默认值。

## 配置优先级

正常路径下，每个开关使用以下优先级：

```text
环境变量 > ~/.tokenless/config.json > 默认值
```

空环境变量视为未设置。Tokenless 解析布尔环境变量前会去除首尾空白，去除后为空时会回退到 `config.json` 或默认值。`1`、`true`、`yes` 不区分大小写，均表示 true。其他非空值表示 false。为了可读性，建议明确使用 `true` 或 `false`。对于保留天数环境变量（`TOKENLESS_STATS_RETENTION_DAYS`、`TOKENLESS_STATS_TEXT_RETENTION_DAYS`），正整数设置保留天数，`0` 表示停用保留策略（覆盖 `config.json`），空值或非整数值则回退到 `config.json` 或默认值。

当前实现有一个例外：在非命令路由子命令（`compress-schema`、`compress-toon`、`stats status`、`before_model`、`retrieve` 及 `TokenlessRuntime::new`）上，当五个基础配置项（`TOKENLESS_STATS_ENABLED`、`TOKENLESS_SLS_ENABLED`、`TOKENLESS_COMPRESSION_ENABLED`、`TOKENLESS_STATS_RETENTION_DAYS` 和 `TOKENLESS_STATS_TEXT_RETENTION_DAYS`）都提供了有效的非空环境变量覆盖时，代码会跳过配置文件读取，因为当前操作所需配置均已确定。对于 `PreTool`，仅当上述五个基础变量、包含全部 5 个域的合法 `TOKENLESS_RTK_ROLLOUT` 与合法 `TOKENLESS_EXCLUDE_COMMANDS` 均由环境变量提供时才跳过 `~/.tokenless/config.json`；对于 `PostTool`，只要五个基础变量与合法 `TOKENLESS_EXCLUDE_COMMANDS` 均由环境变量提供即跳过读盘（不依赖 `TOKENLESS_RTK_ROLLOUT`）。其余情况下仍会读取 `~/.tokenless/config.json` 补齐未覆盖的字段。

## 配置文件

配置路径：

```text
~/.tokenless/config.json
```

完整示例：

```json
{
  "stats_enabled": true,
  "sls_enabled": true,
  "compression_enabled": true,
  "stats_retention_days": 30,
  "stats_text_retention_days": 7,
  "rtk_rollout": {
    "search": "posttool_native",
    "vcs": "pretool_rtk",
    "build_test": "posttool_native",
    "lint": "pretool_rtk",
    "cloud_net": "pretool_rtk"
  },
  "exclude_commands": []
}
```

配置文件缺失或不可读时使用内存默认值（开关为 `true`，`stats_retention_days` 默认 `30` 天，`stats_text_retention_days` 默认 `7` 天，`rtk_rollout` 为默认域分配，`exclude_commands` 为 `[]`）。JSON 语法非法或顶层非对象时向 `stderr` 告警并回退默认值；单个字段非法（例如 `rtk_rollout` 某域拼写错误、保留天数非法或 `exclude_commands` 非字符串数组）时仅告警并回退该字段，保留 `stats_enabled: false`、`sls_enabled: false`、`stats_retention_days: 0` 等其他合法配置。手动编辑后可先验证：

```bash
jq . ~/.tokenless/config.json
```

| 字段 | 默认值 | 实际行为 |
|------|--------|----------|
| `stats_enabled` | `true` | 把压缩前后文本和度量写入本地 SQLite |
| `sls_enabled` | `true` | 目标 JSONL 文件已存在时追加仅包含度量的记录 |
| `compression_enabled` | `true` | 为 true 时返回压缩结果；false 时进入 dry-run 并返回原文 |
| `stats_retention_days` | `30` | 正整数启用采样自动清理（每 64 行触发，覆盖 CLI 压缩、`tokenless rtk` 与 `TokenlessRuntime`/Python SDK），删除超期 `stats` 行、关联 `compression_artifacts` 及超期 `retrieve_events`；设为 `0` 或 `null` 可停用（不限制） |
| `stats_text_retention_days` | `7` | 正整数启用采样自动清理，清除超期 `stats` 行的压缩前后正文载荷，保留数值度量与汇总；设为 `0` 或 `null` 可停用（不限制） |
| `rtk_rollout` *（自 `0.9.8` 起）* | `search`、`build_test` 为 `posttool_native`；`vcs`、`lint`、`cloud_net` 为 `pretool_rtk` | 按命令域配置二态开关（`pretool_rtk` 或 `posttool_native`），控制支持替换的宿主关闭该域的 PreTool RTK 改写以将原生输出交由 PostTool 处理，还是继续走 PreTool RTK 改写。切换为 `posttool_native` 仅关闭该域的 PreTool 改写；实际是否产生原生压缩取决于 PostTool 对所得输出格式是否已有对应压缩器（尚无原生压缩器覆盖的输出，如普通 `git status`，会在 PostTool 原样透传，不再保留原有 RTK 改写缩减）。`vcs` 覆盖 `git`/`diff`/`gt`/`yadm`；`cloud_net` 覆盖 `gh`/`glab`/`docker`/`kubectl`/`oc`/`aws`/`curl`/`wget`/`psql`/`helm`/`terraform`。无 PostTool 替换能力的宿主（`none`）仍保留 RTK 改写（命中 `exclude_commands` 除外）；`lossless_only` 宿主仅对 `search` 域应用 `posttool_native`。截至 `tokenless/v0.9.7` 的已发布版本会忽略此字段。 |
| `exclude_commands` *（自 `0.9.8` 起）* | `[]` | 双端免压命令列表（支持命令名或词前缀，如 `"custom-cli"`、`"cargo xtask"`、`"uv run pytest"`）：命中后同时跳过 PreTool RTK 改写和 PostTool 命令输出压缩（成功态与报错态均原样透传）。支持常见透明包装前缀（含 `env`、`timeout`、`uv run`、`npx`/`pnpx`）以及 Windows `.exe`/`.cmd`/`.bat`/`.ps1` 启动后缀归一化。截至 `tokenless/v0.9.7` 的已发布版本会忽略此字段。 |

`rtk_rollout` 与 `exclude_commands`同样支持通过环境变量 `TOKENLESS_RTK_ROLLOUT`（局部或完整 JSON 对象）与 `TOKENLESS_EXCLUDE_COMMANDS`（JSON 字符串数组，`[]` 可清空文件配置）覆盖。Python 生命周期 `TokenlessConfig` 会继承相同的文件与环境变量默认值，并将显式传入的 `rtk_rollout` / `exclude_commands` 同步作用于 `pre_tool` 与进程内 `post_tool`；直接构造 Rust `RuntimeConfig` 与原生 `TokenlessRuntime` 仍采用显式配置并接受用于 `post_tool` 的 `exclude_commands`（`rtk_rollout` 仅在执行 `PreTool` 的 CLI 与 `TokenlessSdk` 生效）。

Tokenless 写入配置文件时会把权限限制为 `0600`。手动创建文件后也应确认：

```bash
chmod 600 ~/.tokenless/config.json
```

`stats` 子命令只修改 `stats_enabled`。其他键按 JSON 值保留，不是逐字原文：数字会重新序列化，重复的键保留最后一个值：

```bash
tokenless stats status
tokenless stats enable
tokenless stats disable
```

执行这些命令后，环境变量覆盖仍然优先。例如 `TOKENLESS_STATS_ENABLED=0 tokenless stats enable` 会把文件保存为 `true`，但带有该环境变量的进程仍会关闭统计。

这些命令仅在完整写入并同步配置成功后才替换原文件。写入或替换失败会报告错误，
旧文件保持不变，已有的压缩、SLS、保留期和命令排除设置仍可用于重试。保存不会
修复已经损坏的文件，也不保证断电后的持久性。

保存需要对已有文件及其父目录具有写权限。最终路径的符号链接会保留，并更新其
目标。Unix 保存时创建私有 `0600` 文件，目标有多个硬链接时会拒绝更新。原子替换
会改变文件身份，不复制自定义所有者、ACL 或扩展属性。在 Windows 上请使用普通
配置文件，不要依赖自定义文件 ACL 或硬链接关系。并发保存仍会发布完整快照，不会
合并彼此独立的编辑。

若 `config.json` 不是合法的 JSON 对象，`stats enable` / `stats disable` 不改动文件并以状态码 1 退出（`Failed to save config: ... is not a valid JSON object`）。请先修复文件；在此之前使用默认值，可用 `TOKENLESS_STATS_ENABLED=0` 在当前会话关闭统计。

## 可选 Git Diff 压缩

Git Diff 压缩默认开启。在 Tokenless 或宿主 Agent 继承的环境中设置
`TOKENLESS_DIFF_COMPRESSION_ENABLED=0` 关闭。未设置或空值保留默认开启；
`1`、`true`、`yes`（不区分大小写）表示启用，其他非空值表示关闭。此开关独立于总压缩开关，
不是 `config.json` 字段。启用压缩后，设置 `TOKENLESS_COMPRESSION_ENABLED=0`
会测量候选，但仍返回原文。

Rust 使用 `RuntimeConfig.diff_compression_enabled`；Python 使用
`TokenlessConfig(diff_compression_enabled=False)` 或原生 `TokenlessRuntime`
的同名参数关闭。两者默认 true。`TokenlessConfig` 继承环境默认值，QwenPaw 和 AgentScope
也适用；显式参数优先。直接调用原生 Runtime 时采用其显式构造配置。

压缩器处理命令输出（含满足错误压缩门槛的非零退出输出，如 `diff -u` 退出码 `1`）或
shell 文件读取中收到的完整 Git Diff（含 `git show`、`git log -p` 以及标准内联
`git format-patch`，支持 `To:`/`Cc:` 邮件头与 `--base` 尾部标记）与裸 unified
`diff -u`/`diff -ru`，同时兼容 `diff.suppressBlankEmpty=true` 产生的空上下文行；
MIME 附件模式（`--attach`）或自定义非版本号 `--signature` 的 `format-patch` 输出
原样透传。压缩器需要文本替换能力。Stage 1 仅按生成工具（Git 与裸 unified diff）无损剥离
无歧义的外围 ANSI SGR 展示帧（`terminal_cleanup`、`lossless`），保留代码正文内所有字面
转义序列，不写 Stash、最小净省门槛为 1 个估算 token，因此在无恢复能力或禁用 Stash 时仍可
对无歧义带色 Diff（如裸 `diff -u --color=always`、纯删除带色 Git Diff 或
`--ws-error-highlight=none` 产物）生效；若带色 Git Diff 在外围帧清理后仍残留任何 SGR 序列（如 `+` sign-split、自定义
`color.diff.*`、尾随空格高亮或带色 Git Diff 正文内的字面转义），Stage 1
整份原样透传，避免输出半清理补丁。Stage 2 需要可用的 Stash 与受支持的恢复方式：除清理外围帧、`commit`/`tag` 前言中的
彩色 `--stat` 直方图及全 hunk 一致的 Git 默认 `+` sign-split 展示帧外（若任意非折叠段或
折叠段头部在清理后仍残留无法解释的 SGR，如自定义 `color.diff.*`、`--ws-error-highlight=all`
或尾随空格/CRLF 高亮，则整份原样透传），还会对非折叠代码按代价裁剪远端上下文（保留全部增删行、
提交头与提交说明、元信息、合并段 `diff --cc`/`diff --combined` 含 `--combined-all-paths`、
子模块以及修改附近两行可用上下文），并对四类高体积低信噪 `diff --git` 文件段按单文件独立
Stash 折叠（每条 Stash 保存该文件段完整的原始接收字节）：
- Tier-1 锁文件（`Cargo.lock`、`package-lock.json`、`pnpm-lock.yaml`、`yarn.lock`、
  `poetry.lock`、`uv.lock`、`Gemfile.lock`、`composer.lock`、`Pipfile.lock`、`flake.lock`、
  `go.sum`、`Podfile.lock`、`pubspec.lock`、`mix.lock`、`bun.lock`、`bun.lockb`）、
  protobuf/schema 生成产物（`*.pb.go`、`*_pb2.py`、`*.generated.*`）以及压缩资产/sourcemap
  （`*.min.js`、`*.min.css`、`*.min.js.map`、`*.min.css.map`），且正文不少于 30 行（覆盖
  普通修改、`new file mode` 与 `deleted file mode`；明确排除 `.snap`、`.svg` 与未命中
  Tier-1 的普通 `vendor/` 路径）。
- 经严格校验的 `GIT binary patch` base85 流（校验 `literal`/`delta` 块头、合法 base85
  编码及结束空行；Stage 2 折叠为声明字节数摘要，Stage 1 原样保留且不再影响周围文件；截断或
  畸形流仍整份透传）。
- 顶部生成注释头声明文件（`new file mode` 或首个 hunk 从 `+1,` 开始，且前 12 行新文件注释中
  显式含 `Code generated`、`automatically generated`、`auto-generated`、`Generated by` +
  `do not edit` 或 `@generated`），且正文不少于 80 行。
- 超大整文件删除（`deleted file mode` 且删除行超过 150 行；普通修改文件内的 `-` 行绝不折叠）。

`git diff --no-prefix` 或 Git 的 `diff.noprefix=true` 设置生成的文本补丁，只要文件头能确认路径，
也可使用同样的上下文裁剪与逐文件折叠。

每个被折叠文件段在计入占位说明与恢复指令后，须单独实现字节数、字符数严格下降且至少净省 32
个估算 token。当 Stage 2 同时对非折叠段执行了上下文裁剪或 Stage 2 清理时，顶部共享 Stash
仅保存非折叠段原始切片；若本次仅折叠了文件段而未在 Stage 2 修改任何非折叠段，则不写入顶部
共享 Stash。在每个裁剪 hunk 内，如果拆分增加的头部开销更大，可以多留上下文。Stage 2 仅在
字节数与字符数下降、且计入说明和恢复指令后至少节省 16 个估算 token（若 Stage 1 已产生无损
清理候选，则需较 Stage 1 再净省至少 16 个 token）时采用。此估算不调用运行时 tokenizer，不能
保证对所有模型 tokenizer 都减少 token。

Stage 1 上报 `terminal_cleanup` 且恢复等级为 `lossless`，从不折叠文件；Stage 2 按实际操作
上报 `terminal_cleanup`（清理了 ANSI）与 `diff_reduction`（裁剪了未修改上下文或折叠了高体积
文件段），恢复等级均为 `retrievable`。原文仍在 Stash 时，可按输出中的 shell 或工具指令取回
收到的原始内容；恢复需要额外工具调用。在错误状态调用中，若事实不变量守卫拒绝 Stage 2
候选，会自动回滚全部 Stage 2 Stash 写入并优先回退至可用的 Stage 1 无损候选。文件内容
结果和仍由 RTK 持有的输出直接透传。只有完整回执确认字节未变，Core 才解除 RTK 所有权；
回退执行 Stage 2 上下文裁剪与文件折叠仍要求宿主声明恢复能力。Common Hook、Hermes 和 OpenClaw
为 RTK 结果声明无恢复能力，其回退不能使用 Stage 2 Diff 缩减。启用此功能不改变 RTK
命令重写。不支持或不完整的 Diff（包括头部、hunk 中途或二进制 base85 截断）原样透传（即使包含
ANSI 序列）。若仅最后一个 hunk 内容行缺少末尾换行（例如宿主裁剪了 `Bash` stdout 的尾随换行），
Stage 1 保持严格并原样透传，可恢复的 Stage 2（原始切片完整存入 Stash）仍会执行压缩，连续保留
最后一条改动行直至 EOF 的尾部内容（或将末尾符合条件的文件按接收字节独立折叠）并省略
`[End diff]` 尾标；带色 EOF 行仍须以 SGR 重置收尾、改动行须含非空正文，且非折叠段仍须通过
Stage 2 残余 SGR 检查。重命名、合并 Diff、子模块和二进制摘要等特殊文件段保留收到的字节；合法
`GIT binary patch` 在 Stage 1 原样保留，在 Stage 2 达到净省门槛时折叠。Tokenless 不读取
宿主持久化输出文件以补全被截断的 Diff，也不改变宿主截断上限。

有限样本已验证局部压缩及原文恢复，尚未证实稳定的 Agent 整轮 token 收益，
因此该功能保持可选启用。

## HTML 页面转写

HTML 页面转写默认开启。在 Tokenless 或宿主 Agent 继承的环境中设置
`TOKENLESS_HTML_EXTRACTION_ENABLED=0` 关闭。未设置或为空时保持开启，`1`、`true`、`yes`
（不区分大小写）也表示开启；其他值均关闭。此开关独立于总压缩开关，
不是 `config.json` 字段。
转写开启时，设置 `TOKENLESS_COMPRESSION_ENABLED=0` 会测量候选，但仍返回原文。

SDK 与原生绑定不读取该环境变量。要在那里关闭转写，Rust 将
`RuntimeConfig.html_extraction_enabled` 设为 `false`，Python 传入
`TokenlessConfig(html_extraction_enabled=False)` 或原生 `TokenlessRuntime` 的同名参数。

压缩器处理成功命令输出或 API 响应中收到的完整 HTML 文档（以 `<!doctype html`
或 `<html>` 开头），例如 `curl` 抓取的页面或 MCP 工具返回的页面，需要文本替换
能力、可用的 Stash 和支持的恢复方式。`</html>` 结束标签之后的文本（如状态码或后续
命令的输出）保留在视图之后。页面转写为 Markdown 子集：标题、段落、列表、表格、
带语言的围栏代码、带目标的链接、图片 alt、引用和提示框。MathML 公式输出其 TeX 注解
或 `alttext`，两侧加 `$`；跨行或跨列的单元格在其覆盖的位置留空单元格，各行不补齐
到最宽行，表格的第一个表头组和表脚组按浏览器的绘制位置分别放在最前和最后；有序列表按
`start`、`reversed` 和列表项的 `value` 保留浏览器显示的编号；段落行首形似
Markdown 标题、列表项、引用、分隔线或代码围栏时加转义。正文根为 `<main>`、`role=main` 元素或唯一的最外层 `<article>`（其内部嵌套的
article，如评论，不计入），否则为整个 body。移除脚本、样式、`noscript`、模板、SVG、iframe、注释、
`nav`、`aside`、页面级 `header`/`footer`、role 为 navigation、banner、contentinfo、
complementary 的元素、表单控件（`button`、`input`、`select`、`textarea`、`datalist`、
`progress`、`meter`）、媒体嵌入（`audio`、`video`、`canvas`、`object`、`embed`、`map`）、
`dialog`；`menu` 按列表渲染，`label`、`legend`、`fieldset` 保留，因为内容标签页的标题写在其中。
视图首行写明根元素、根之外省略的节点数和每一类的移除计数。转写后正文少于 64 个字符的页面
（例如应用空壳）透传；标记嵌套超过 512 层的页面也透传，因为 HTML 解析耗时随
嵌套深度二次方增长，这类页面不做解析。仅在字符数减少、且计入说明和恢复指令后至少节省 16 个
估算 token 时采用。

行内代码的文本以反引号开头或结尾时，在定界符内两端各补一个空格；CommonMark
渲染时会去掉这两个空格。相邻行内代码之间插入空 HTML 注释（`<!-- -->`），
防止定界符合并，同时不增加可见空格。纯文本消费者会看到填充空格和注释标记；
禁用原始 HTML 的渲染器会原样显示注释，但行内代码仍保持分离。消费者可以将
这个生成的分隔符作为标记忽略。紧邻生成的行内代码起始定界符的字面反斜杠会加倍，
即使这串反斜杠从链接外延伸到链接的回退文本中也是如此。这样 CommonMark
既能保留反斜杠，也能将后面的内容识别为行内代码。JSON 字符串值中的 HTML
转写为 Markdown 时也使用这些规则。普通文本中的字面反引号仍未转义，
紧邻行内代码时仍可能干扰 Markdown 解析。
如果它们形成意外的行内代码，即使启用了原始 HTML，分隔符也可能作为代码内容原样显示。

采用后的操作名为 `html_extraction`，恢复等级是 `retrievable`，而非 `lossless`：
标记和被移除的元素不在可见输出中。原文仍在 Stash 时，可按输出中的 shell 或工具
指令取回收到的原始内容。页面通过脚本加载的内容在视图中不可见。内容来源由
adapter 分类：文件读取工具的结果透传；shell 工具的结果附带命令行，Core 据此把只打印本地
文件的命令（`cat`、`head`、`tail`、`nl`、`less`、`more`、`bat`，以及 `-n` 模式下只含
打印范围的 `sed`，可带 `cd … &&` 前缀）报告为 `file_read`。这类输出里的 JSON、CSV、构建
日志和 diff 照常压缩，但打印出的 HTML 页面是 Agent 可能要编辑的源码，保持原样。带管道、
重定向或其他命令的读取，以及 MCP 文件工具返回的页面，仍与抓取的页面一样被转写，需要取回
才能看到源码。

有限样本已验证局部转写及原文恢复。

### JSON 值中的 HTML

同一开关也作用于 JSON 结果中携带的 HTML，例如 API 记录的 `content` 或 `body` 字段中的
富文本或 UI 卡片。判断不依赖字段名：字符串值至少 256 个字符、以受支持的 HTML5 或 SVG
标签、注释或 `<!doctype html` 开头并以 `>` 结尾时才会考虑。文档类型名后须紧跟 `>` 或
ASCII 空白字符（包括换页符）。例如，HTML 提取会跳过以 `<!doctype html5>` 开头的字段。
打印本地文件（`file_read`）的结果中的 HTML 与上文一样保持原样。结果仍是 JSON，因此
不要求文本替换槽位，但要求 Stash 与受支持的恢复方式可用。

只替换该值。字段名、其他值、JSON 类型、精确数字字面量以及该值在记录中的位置都保持不变。
新值以类似 `[HTML rendered as Markdown; removed 1 style. If needed, run in shell: tokenless
retrieve <hash>]` 的一行开头，其后是混合 Markdown 视图。按该指令可取回这一个值，内容与收
到时完全一致。字符串中序列化的 JSON 绝不会变成对象或数组；符合条件时仅就地路由其内部字符串槽位并保持外层字符串表示不变（见下文）。

与页面不同，值会被完整转写，不移除任何可见内容。只移除纯外观样式表和注释并在首行计数，
纯外观行内样式（含不改变阅读顺序的 flex/grid 布局、间距、阴影、轮廓及表现属性）会被去
除。`br` 与块级元素带来的换行会保留，代码中也一样。普通按钮文字及相邻的 flex 或
`inline-block` 子项保留为彼此分开的文本，没有替代文字的图片和没有文字的链接保留其目标地
址，链接或图片的提示文字（`title`）作为 Markdown 标题输出，片段内部被引用的 `id` 或
`name` 锚点（例如 `#section` 链接或 `for`、`headers`、`aria-*` 引用）予以保留，未被引用
的锚点去除。

Markdown 无法表达其含义的元素或属性会作为紧凑 HTML 原地保留在已压缩的富文本子树周围，
而不再让整段字符串回退为原始 HTML：

- 行内 `<svg>` 图标与矢量图形（保留 `xlink:href` 等带命名空间前缀的属性，仅去除最外层纯
  外观 `style`/`class`），以及不带 `src` 且内容为合法 JSON 的 `<script type="application/json">`
  或 `<script type="application/ld+json">` 数据块。
- 语义容器（`nav`、`header`、`footer`、`aside`、`hgroup`、`search`，或携带 `data-*`、
  `aria-*`、非表现性 `role`、`cite`、被引用 `id` 的容器），保留外层 HTML 起止标签与语义
  属性，同时递归压缩内部的富文本子树。
- 无法用 GFM 表达的表格（多行表头、表体中途出现的表头行、单元格嵌套表格或多行单元格）以
  及 Markdown 会改变编号或任务状态的列表（`reversed`、`type`、`li[value]`、非常规
  `start`、空编号项或带 `data-*`/`aria-*` 的任务项）：保留成套的 HTML 表格或列表标签，当
  单元格或列表项内含可压缩富文本时继续将其转写为 Markdown。
- 表单控件及状态（`input`、`select`、`textarea`、`form`、`label`，以及携带 `name`、
  `value`、`disabled` 或 `data-*`/`aria-*` 的 `button`）、媒体（`audio`、`video`、
  `picture`、`canvas`）、局部短语语义标签（`del`、`ins`、`s`、`sub`、`sup`、`q`、`time`、
  `data`、带 `title` 的 `abbr`、`bdi`、`bdo`、`ruby`）、含文字的 `aria-hidden` 图标连字、
  行内删除线（`line-through`）、上下标或有界 `vertical-align`、保留空白的 `white-space`，
  以及 `javascript:`、`data:` 或方括号不平衡的链接与图片。

`text-indent` 的零值（例如 `0`、`0px` 和 `0%`）作为纯外观样式移除。其余未分类的行内
声明连同所在元素、原始 `style` 属性和完整子树保留为 HTML，独立的兄弟子树仍可转换为
Markdown。已知会影响可见性或其他元素的样式（包括非零缩进、逻辑尺寸、定位、网格位置、计数器和动画）
仍使整个值原样保留。`<style>` 样式表中的未知声明同样整值回退，因为选择器不匹配到具体元素。

无法验证全局安全性、视图可能暴露屏幕上隐藏的文字或掩盖可见文字，或没有任何子树可转换为
Markdown 时，整个值仍原样保留：

- 可执行或外部 `<script>`、行内事件属性（`on*`）、`javascript:` 或 `data:` 表单提交地址、
  `<template>`、框架与嵌入对象（`iframe`、`frame`、`object`、`embed`、`portal`、
  `fencedframe`）、MathML、HTML/SVG 之外的自定义元素或 XML 标签、`<base>` 与 `<link>`。
- 视图会丢弃的元数据：字符集、内容类型、兼容模式、视口和邮件排版提示以外的 `meta`
  （因此描述或自动跳转会原样保留），以及 head 之外或第一个之后的 `title`。
- 读者操作后浏览器才显示的内容：折叠的 `details` 中的正文，或没有 `summary`、用 `name`
  分组的 `details`。
- `<style>` 样式表中超出纯外观颜色、字体、对齐、边框、尺寸或间距的规则（选择器不做匹
  配，因此样式表规则无法局部化到单个元素）、`hidden` 属性、隐藏或生成内容、非零 flex/grid
  `order`、`flex-basis: 0` 裁切、Wingdings 等符号字体、为负或过宽的字间距或词间距，以及
  检查无法识别的 CSS 转义、厂商前缀、自定义属性或 `var()` 等函数。
- 样式让文字难以看清或完全看不见。颜色、字号和行高会沿值中的行内样式、`bgcolor` 或
  `font` 元素的 `color` 等表现属性、`<style>` 样式表和表格列背景，以及浏览器对链接、
  `mark`、按钮和表单控件的默认样式逐层推算（跳过不绘制文字的 `<script>`、`<style>` 及
  SVG 元数据/定义节点）。任何文字与其可能所处的颜色对比度低于 1.5（白底白字，或与页面同
  色的文字），或位于背景图片、渐变之上，或字号小于 6 像素，或行距小于字号的一半，该值都
  原样保留。固定宽高可能让文字溢出到其他内容上，行内元素超过 8 像素的上下内边距或边框、
  设置了粗细的文字装饰线可能盖住相邻行，这些情况同样原样保留。值背后的页面按浏览器默认处
  理：白底、16 像素黑字。值之外的样式表（例如显示该值的应用自身的样式表、深色模式或它加
  载的字体）无法得知，不在考虑范围内。外边距或内边距可能把文字向右或向下移到页面需要滚动
  才能看到的位置，显示该值的应用是否会把那里的文字裁掉同样无法得知。
- 任何可见文字、保留的 HTML 标签或链接/图片目标地址未按浏览器源码顺序出现在视图中，或浏
  览器中分开显示而视图会连在一起的文字。

每个改写值按 JSON 转义后的形式计算（含首行），须至少节省 16 个估算 token；改写后的整个
文档还须小于不改写时的 Compact JSON 或 TOON 结果。该比较发生在 15% 无损节省阈值结束搜索
之前，因此紧凑格式化不再掩盖字段内部的标记。结果同时被缩减（省略记录或限制字符串）时，
视图超过字符串上限的值改为截断。每个结果的工作量有界：值不超过 256 KiB、嵌套不超过
32 层、最多解析 128 个值和 2 MiB HTML。可读性检查对每一对文字颜色与背景颜色只比较一次，
需要超过 65,536 次不同比较的值原样保留。多条记录中重复的值只转写和写入 Stash 一次。

响应报告的操作为 `html_extraction`，内容类型为 `json`，恢复等级为 `retrievable`，因此
统计数据可区分嵌入片段（`json`）与转写页面（`html`）。上述规则已用合成片段和文档验证；
它们是防护手段，不能证明每个片段对模型都保持原意。

### JSON 值中的构建日志、表格与序列化 JSON

JSON 字符串值内的非 HTML 嵌入内容路由在 Stash 恢复可用时默认开启（含 `file_read` 来源——本地文件读取仅绕过 HTML，`file_content` 仍在入口整体透传）。可通过 `TOKENLESS_EMBEDDED_CONTENT_ENABLED=0`（或 SDK `TokenlessConfig(embedded_content_enabled=False)`／Rust `RuntimeConfig.embedded_content_enabled = false`）独立于 `TOKENLESS_HTML_EXTRACTION_ENABLED` 关闭。路由器仅检查长度在 256 个字符至 256 KiB 之间的值本身（从不参考字段名），处理三类非 HTML 形态：

- **构建与测试日志**：通过构建日志检测器的多行字符串复用终端清理、Stage 1 布局压紧与常规进度折叠，完整保留编译诊断、Stack Trace、警告与汇总行（携带 `exit_code` 的错误响应自动启用 `DiagnosticFailure` 模式以保护 `FactInvariantGuard` 事实锚点）。槽位首行为 `[Build log reduced; <recovery_instruction>]`；当改写视图净省至少 16 个估算 token 且满足当前外层字符串长度上限时写入 1 条 Stash 记录（若缩减结果或外层容器仍超出 `truncate_strings_at`，则回退为普通字符串截断且不产生孤儿 Stash 写入）。
- **CSV 与 TSV 表格**（仅非错误响应）：在未引号字符下界与渲染视图均未超出有效字符串上限、且计入 `[Tabular data compacted; <recovery_instruction>]` 首行与 JSON 转义后仍净省至少 16 个估算 token 时，去除冗余引号与规范化 CRLF 行尾并写入 1 条 Stash 记录；超限或低收益表格在写库前直接跳过。
- **序列化 JSON 容器（`{...}` 或 `[...]`）**：编码在字符串中的合法 JSON 对象或数组始终保持 JSON 字符串类型，绝不展开为对象或数组。当外层非槽位骨架字符数不超过有效字符串上限时，扫描器定位满足 RFC 8259 规范转义的内部字符串值字面量并递归路由（内部容器深度计入 32 层上限），其余外层空白缩进、键顺序、精确数字字面量及 `\u003c` 等非规范转义逐字节不变，恢复叶节点 Stash 后可逐字节还原外层字符串。

所有嵌入域共享同一单文档预算（深度 32 层、最多渲染 128 个值和 2 MiB），并复用既有的 `build_log_reduction`、`tabular_compaction` 与 `html_extraction` 操作标识（内容类型为 `json`）。

## 浏览器快照重编码

浏览器快照重编码默认开启。在 Tokenless 或其宿主 Agent 继承的环境中设置
`TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` 关闭。未设置或为空时保持开启，`1`、`true`、`yes`
（不区分大小写）同样开启，其他非空值关闭。该开关独立于压缩总开关，不是 `config.json`
字段。

生命周期 `TokenlessConfig` 继承该环境默认值；显式
`TokenlessConfig(browser_snapshot_enabled=False)` 参数优先。直接 `TokenlessRuntime` API
保持显式构造配置：Rust 调用方设置 `RuntimeConfig.browser_snapshot_enabled` 为 `false`，
Python 调用方传入同名原生关键字参数。

压缩器处理作为成功命令输出或 API 响应收到的 Playwright MCP（`### Page` 包装加围栏
YAML aria 树）无障碍快照，例如 MCP 浏览器工具返回的快照。需要文本替换槽、可用 Stash 和受支持的恢复方式。
文件读取保存的快照文件原样透传。chrome-devtools-mcp uid 快照（`## Latest page snapshot` 列表）
仅识别、原文直通：上游对 name 与属性值用裸双引号包裹且不转义内嵌引号与换行，记录边界字节歧义，
无损不可分解。

视图是 TSV 记录表，保留每个 ref、名称与 URL；包装与尾注逐字保留，
仅对交互角色去除冗余 `cursor=pointer` 标注，重复 URL 前缀仅在字符与估算 Token 双降时
经 legend 共享。无法解析的输入整体透传，节省不足 16 个估算 Token 的候选被拒绝。
完整原文经 Stash 可取回，故管线整体无损。开关关闭时，快照内容标注为 `plain_text` 并透传，
响应不携带新协议值。

## VCS 状态压缩

无损 `git status` 压缩默认开启。在 Tokenless 或其宿主 Agent 继承的环境中设置
`TOKENLESS_VCS_STATUS_ENABLED=0` 关闭。未设置或为空时保持开启，`1`、`true`、`yes`
（不区分大小写）同样开启，其他非空值关闭。该开关独立于压缩总开关，不是 `config.json`
字段。

生命周期 `TokenlessConfig` 继承该环境默认值；显式
`TokenlessConfig(vcs_status_enabled=False)` 参数优先。直接 `TokenlessRuntime` API
保持显式构造配置：Rust 调用方设置 `RuntimeConfig.vcs_status_enabled` 为 `false`，
Python 调用方传入同名原生关键字参数。

压缩器处理在宿主支持文本替换时作为成功命令输出收到的标准英文 `git status` 列表。由于
Stage 1 压紧完全无损且不写 Stash，因此在无恢复通路环境（如 `lossless_only` 宿主）中
同样生效。文件读取、API 响应、错误输出、`--short` / `--porcelain`、非英文 Locale、
`git status -v` 以及包含未识别尾行的输出均原样透传。

Stage 1 剥离 ANSI SGR 帧、Git CLI 用法提示行与冗余尾提醒，同时逐字保留分支、detached HEAD、
上游追踪、rebase/merge/cherry-pick/revert/bisect 状态、Submodule 注释、Stash 计数以及
`Unmerged paths` 的完整英文冲突描述。`Staged:` 与 `Unstaged:` 条目使用单字母状态码
（`M`、`A`、`D`、`R`、`C`、`T`），同区块同状态码下 3 个及以上共享目录的普通路径仅在严格
缩小字节数时使用 Shell 花括号语法（`dir/{a,b,c}`）合并（引号转义、重命名/复制、Submodule、
冲突及含特殊字符的路径不合并）。开关关闭时，状态输出标注为 `plain_text` 并透传，响应不携带
新协议值。

## VCS 日志压缩

两阶段 `git log` / `git show --stat` 压缩默认开启。在 Tokenless 或其宿主 Agent 继承的环境中设置
`TOKENLESS_VCS_LOG_ENABLED=0` 关闭。未设置或为空时保持开启，`1`、`true`、`yes`
（不区分大小写）同样开启，其他非空值关闭。该开关独立于压缩总开关，不是 `config.json`
字段。

生命周期 `TokenlessConfig` 继承该环境默认值；显式
`TokenlessConfig(vcs_log_enabled=False)` 参数优先。直接 `TokenlessRuntime` API
保持显式构造配置：Rust 调用方设置 `RuntimeConfig.vcs_log_enabled` 为 `false`，
Python 调用方传入同名原生关键字参数。

压缩器处理在宿主支持文本替换时作为成功命令输出收到的标准 `git log`（`medium`、`full`、
`fuller`、`short`，可选附带 `--stat` / `--summary`、`--shortstat`、`--numstat` 或
`--name-status`）。文件读取、API 响应、错误输出、受搜索保护的输出、`--graph`、`--name-only`、
`--raw`、`gpg:` 签名、`Notes:`、带注释的 `tag` 输出、`git log -p` 补丁（由 Diff 域处理）
以及复合命令尾行均原样透传。

中小型日志（`<= 10` 条 commit，或无损清理后 `< 1,500` 估算 Token）以及无 Stash 或恢复通路
环境（`lossless_only` 宿主）中的所有日志均停留在严格无损的 Stage 1 且零 Stash 写入：逐字保留
完整 40/64 位 SHA、分支/标签装饰、`Merge:` 父提交、完整作者与邮箱、完整日期字符串、完整提交
正文与 trailer 以及完整 `--stat` 柱状图，仅剥离 ANSI SGR 帧、冗余头标签、4 空格正文缩进与
`--stat` 对齐空白。在 Stash 与恢复通路可用且满足大型日志门槛（`> 10` 条 commit、Stage 1
输出 `>= 1,500` 估算 Token 且预检相对 Stage 1 净多省 `>= 500` 估算 Token）时进入 Stage 2：
将整份原始日志以单 Key 写入 Stash，折叠散文正文、样板 trailer（`Signed-off-by` /
`Assisted-by` / `Co-Authored-By`）、时间戳秒数以及 `medium`/`short` 格式下的作者邮箱，
同时保留全部 commit、完整 40/64 位 SHA、装饰、`Merge:` 父提交、`full`/`fuller` 下的完整
作者与提交者身份（含邮箱）及 `CommitDate`、保留分钟精度与原始 UTC 偏移的时间戳
（`YYYY-MM-DD HH:MM±HHMM` / `Z`，纯日期输入为 `YYYY-MM-DD`）、完整主题段落、展开后的关键
trailer（`Fixes` / `Closes` / `Resolves` / `Refs` / `Supplements` / `Revert` /
`cherry picked from` / 评审类 trailer / `BREAKING CHANGE`）以及
`--stat` / `--numstat` / `--name-status` 中的全部文件名，并在顶部横幅如实声明折叠与保留项。
开关关闭时，日志输出标注为 `plain_text` 并透传，响应不携带新协议值。

## 可选混合内容区域压缩

混合内容区域压缩默认关闭。在 Tokenless 或宿主 Agent 继承的环境中设置
`TOKENLESS_MIXED_CONTENT_ENABLED=1` 开启；取消该变量或设为 `0` 关闭。`1`、`true`、
`yes`（不区分大小写）表示开启。此开关独立于总压缩开关，不是 `config.json` 字段。
开启时，设置 `TOKENLESS_COMPRESSION_ENABLED=0` 会测量候选，但仍返回原文。

对于已识别的差异补丁、构建日志和搜索结果，即使对应的压缩功能已关闭或不处理当前输入来源，
混合压缩也会跳过整个结果。例如，设置 `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` 后，
混合压缩会保留补丁上下文行中的 JSON 数组，确保补丁仍能应用。

Python `TokenlessConfig` 默认读取该环境变量，显式传入的 `mixed_content_enabled` 参数
优先。Rust 与直接使用原生绑定的调用方将 `RuntimeConfig.mixed_content_enabled` 设为
`true`，或传入原生 `TokenlessRuntime(mixed_content_enabled=True)` 参数。

该路由处理既不是完整结构化文档、也不归其他领域处理的工具输出。它识别边界显式可验证
的类型化区域——info string 标注 `json`、`csv` 或 `tsv` 的围栏代码块（缩进不超过
3 个空格，由同标记且长度不小于开 fence 的闭合 fence 终结），以及在首 3 列内以 `{` 或
`[` 开始且括号平衡的裸 JSON 文档——并让每个区域走与独立路由完全相同的压缩器和策略。
区域周围的散文、日志和分隔符逐字节保留；压缩器拒绝的区域保持原样；选择 TOON 的
fenced JSON 区域其 fence label 改写为 `toon`（仅改写 info word，其余属性保留原文与顺序）；未闭合的 fence 或不平衡的文档保护其余输出。

按行截取网页时，请包含起始标签。混合压缩会保留 `script`、`style`、`textarea`、
`title`、`xmp`、`noscript`、`iframe`、`noembed` 和 `noframes` 内的原文，
也会跳过 HTML 注释和 CDATA 区段。
脚本和带引号的属性（如 `data-products`）里的 JSON 即使跨行也会逐字节保留。
属性前有 `@click` 或 `[hidden]` 等模板绑定，或自定义元素名包含非 ASCII
字符（如 `x-café`）时也适用。
注释或带引号的属性中出现的 `<script>` 不会阻止后续行的独立数据压缩。
扫描从结束标记的下一行继续。找不到结束标记或遇到 `<plaintext>`
时，剩余内容保持原样。

区域只在与其他领域相同的
64 KiB / 200 行检测窗口内识别；开在窗口之外的区域逐字节保留。仅当输出既不来自 Grep
工具、也不来自已识别的 Shell `grep`/`rg` 命令，且宿主可以用文本替换输出时，区域才会
运行。关闭搜索路径共享也不会让搜索输出进入该路由。

混合压缩跳过识别为 `source_code` 的输出。例如，Python 列表可能符合 JSON 语法，
转为 TOON 后却会破坏脚本。源码检测仅查看开头 64 KiB 内的前 200 行。开头的 `#!`、
围栏外至少五行声明标记，或前三个非空行都是简单 Python 导入且至少一行采用
`from … import …` 形式，均可触发识别。每条导入语句须从行首开始，只导入一个模块或
成员，可以使用 `as` 别名并在行尾添加 `#` 注释。Markdown 报告用围栏引用代码时，其他独立
数据区域仍可压缩。缺少这些特征的脚本仍可能被当作普通文本。

整个候选仍需通过 Pipeline 的字符与
token 仲裁；没有区域发生变化、未产生暂存 Stash 写入且没有 Stash 错误时直接透传；
携带暂存写入的未变化候选按 `no_savings` 处置并回滚写入。任一区域写入 Stash 失败时，
会回滚本次请求的全部暂存写入，包括其他区域成功的写入，再由 Runtime 报告存储错误。

有限样本已验证区域压缩及原文恢复。

## 环境变量

### 用户常用变量

| 变量 | 用途 | 约束 |
|------|------|------|
| `TOKENLESS_STATS_ENABLED` | 覆盖本地统计开关 | 不影响 SLS 或 Stash |
| `TOKENLESS_SLS_ENABLED` | 覆盖 SLS 度量开关 | 不影响本地统计 |
| `TOKENLESS_COMPRESSION_ENABLED` | 覆盖真实压缩开关 | false 是 dry-run，不是完全停用 |
| `TOKENLESS_STATS_RETENTION_DAYS` | 覆盖 `stats.db` 记录保留天数 | 正整数设置天数；`0` 停用并覆盖 `config.json`；空值或非法值回退 |
| `TOKENLESS_STATS_TEXT_RETENTION_DAYS` | 覆盖 `stats.db` 正文载荷保留天数 | 正整数设置天数；`0` 停用并覆盖 `config.json`；空值或非法值回退 |
| `TOKENLESS_RTK_ROLLOUT` | 覆盖命令域 `rtk_rollout` 路由（`pretool_rtk` / `posttool_native`）*（自 `0.9.8` 起）* | JSON 对象，可按需覆盖 `search`/`vcs`/`build_test`/`lint`/`cloud_net` 中的部分或全部域；非法项向 `stderr` 告警并忽略 |
| `TOKENLESS_EXCLUDE_COMMANDS` | 覆盖双端免压 `exclude_commands` 列表 *（自 `0.9.8` 起）* | JSON 字符串数组（`[]` 清空文件配置）；非法 JSON 向 `stderr` 告警并忽略 |
| `TOKENLESS_DATA_DIR` | 存放 `stats.db`、`stash.db` 和 `rtk-outcomes.db` 的目录 | 可访问的任意绝对目录，但不能是文件系统根目录或包含父目录遍历 |
| `TOKENLESS_STATS_DB` | 覆盖统计数据库路径 | 必须位于真实用户 home 或选定的数据目录下 |
| `TOKENLESS_STASH_DB` | 覆盖 Stash 数据库路径 | 必须位于真实用户 home 或选定的数据目录下 |
| `TOKENLESS_SLS_PATH` | 覆盖 SLS JSONL 路径 | 必须位于 `/var/log/` 或 `/tmp/` 下 |
| `TOKENLESS_DIFF_COMPRESSION_ENABLED` | 启用 Git Diff 压缩（Stage 1 无损 ANSI 清理与 Stage 2 上下文裁剪／单文件折叠） | 默认开启；`0` 关闭；显式 SDK 参数优先 |
| `TOKENLESS_VCS_STATUS_ENABLED` | 无损英文 `git status` 压缩开关 | 默认开启；`1`、`true`、`yes` 开启，其他非空值关闭；不覆盖 SDK 参数 |
| `TOKENLESS_VCS_LOG_ENABLED` | 两阶段 `git log` / `git show --stat` 压缩开关 | 默认开启；`1`、`true`、`yes` 开启，其他非空值关闭；不覆盖 SDK 参数 |
| `TOKENLESS_HTML_EXTRACTION_ENABLED` | HTML 页面转写开关，包括 JSON 值中的 HTML | 默认开启；`1`、`true`、`yes` 开启，其他非空值关闭；不覆盖 SDK 参数 |
| `TOKENLESS_EMBEDDED_CONTENT_ENABLED` | JSON 字符串值内构建日志、CSV/TSV 表格与序列化 JSON 路由开关 | 默认开启；`1`、`true`、`yes` 开启，其他非空值关闭；不覆盖 SDK 参数 |
| `TOKENLESS_BROWSER_SNAPSHOT_ENABLED` | 浏览器快照重编码开关（Playwright MCP 快照；chrome-devtools-mcp 快照仅识别并直通） | 默认开启；`1`、`true`、`yes` 开启，其他非空值关闭；不覆盖 SDK 参数 |
| `TOKENLESS_MIXED_CONTENT_ENABLED` | 混合内容区域压缩开关 | 默认关闭；`1`、`true`、`yes` 启用；不覆盖 SDK 参数 |

### Adapter 和诊断变量

| 变量 | 用途 |
|------|------|
| `TOKENLESS_AGENT_ID` | Adapter 注入的 Agent 标识 |
| `TOKENLESS_SESSION_ID` | Adapter 注入的 Session 标识 |
| `TOKENLESS_TOOL_USE_ID` | Adapter 注入的工具调用标识 |
| `TOKENLESS_TRACEPARENT` | 覆盖写入 SLS 记录的 W3C trace context |
| `TRACEPARENT` | 标准 W3C trace context 变量，由启动方宿主或 Adapter 注入 |
| `TOKENLESS_TOOL_READY_SPEC` | 覆盖 Tool Ready 依赖规范路径 |
| `TOKENLESS_ENV_FIX_SCRIPT` | 覆盖环境修复脚本路径 |
| `TOKENLESS_PACKAGE_MANAGER` | 覆盖包管理器探测，主要用于测试 |

当前构建已硬关闭 Tool Ready。依赖规范和修复脚本覆盖仅为休眠的旧版实现保留，运行时不会生效；这些路径会经过信任校验，也不建议普通用户修改。

`TOKENLESS_TRACEPARENT` 与标准变量 `TRACEPARENT` 用于为 SLS 记录提供 W3C trace context。注入是启动方的责任：OpenTelemetry 通过进程内 carrier 传播 W3C context，不会把 active span 导出为进程环境变量，因此需要关联能力的宿主或 Adapter 必须在启动 Tokenless 的环境中显式写入这两个变量之一，Tokenless 只负责读取：先看覆盖项，覆盖项为空或无法解析时回退到标准变量，因此一次拼写错误不会让整个会话失去关联能力。两者都是可选的：两个变量都没有可用上下文时，记录结构与之前完全一致，即以未关联形式写出；该标识只写入 SLS JSONL，本地统计数据库不保存。

数据库路径优先级如下：

- 统计库：`TOKENLESS_STATS_DB` > `TOKENLESS_DATA_DIR/stats.db` > `~/.tokenless/stats.db`
- stash 库：`--stash-db` > `TOKENLESS_STASH_DB` > `TOKENLESS_DATA_DIR/stash.db` > `~/.tokenless/stash.db`
- RTK 回执：`TOKENLESS_DATA_DIR/rtk-outcomes.db` > `~/.tokenless/rtk-outcomes.db`

RTK 回执独立于统计开关，保存原命令和实际执行的完整命令、Agent/会话/工具调用标识、执行批次及输出改变标记，
不保存工具输出正文。PostTool 命令与注册的执行命令完全匹配时消费一次后删除；未消费回执一天后过期，在后续改写时
清理。回执目录不可用时仅停用这项回退，PostTool 保留 RTK 所有权并返回原输出。

`TOKENLESS_DATA_DIR` 是显式的目录级迁移配置，可以指向真实用户 home 之外，包括 `/var/lib` 下由服务管理的目录。CLI 和随包 RTK 写入器都会拒绝文件系统根目录、相对路径、父目录遍历以及已存在的非目录目标。若没有有效的更高优先级文件覆盖项，显式数据目录无效时会停用本次操作的 SQLite 状态，不会静默回退到 home。

空值视为未设置。`TOKENLESS_DATA_DIR` 可以指向尚不存在的目录；Tokenless 会先规范化其最近的已存在父目录，再创建目标目录。文件级覆盖项只能位于规范化后的真实用户 home 或选定的数据目录下，且已存在的数据库软链接会被拒绝。该变量不会迁移 `~/.tokenless/config.json` 或 SLS JSONL 输出。

DeepSeek Harness 是默认数据库位置的例外：它的沙箱会移除继承的 `TOKENLESS_*` 变量，并且
可能无法访问 home 目录。未设置 `TOKENLESS_DATA_DIR` 时，Adapter 使用会话工作区下的
`.tokenless`，并为该目录以及 `TOKENLESS_STATS_DB`、`TOKENLESS_STASH_DB` 发布受控 Shell
别名。默认工作区目录包含内容为 `*` 的 `.gitignore`，因此完整工具文本、Stash Payload 和
SQLite sidecar 不会被 `git add -A` 暂存。Adapter 不会修改自定义路径；应确保 DSH Shell
沙箱可以访问它们，并按数据策略将其排除在源码管理或备份之外。

## 本地与外部数据

| 数据 | 默认路径 | 默认内容 | 保留方式 | 如何停止新增 |
|------|----------|----------|----------|--------------|
| 本地统计 | `~/.tokenless/stats.db` | 压缩前后完整文本、标识和度量 | 默认保留 30 天记录与事件、7 天正文载荷（CLI 压缩、`tokenless rtk` 与 `TokenlessRuntime`/Python SDK 均按每 64 行采样清理）；可通过 `stats_retention_days` / `stats_text_retention_days` 覆盖（`0` 或 `null` 表示不限制），或手动执行 `tokenless stats prune` / `clear` / `compact` | `tokenless stats disable` |
| Stash | `~/.tokenless/stash.db` | 截断时移除的原始字符串、截断数组中被丢弃的中间段、被缩减为采样集合的完整对象记录数组、深层子树、Schema 描述、build/log 间隙内容、被转写 HTML 页面的完整原文，以及 JSON 中每个被改写的嵌入字符串值（HTML、构建日志或 CSV/TSV 表格） | TTL 1 小时、最多 10,000 个有效条目；过期行延迟清理，批量或大 WAL 清理后自动执行非阻塞 WAL checkpoint | CLI 使用 `--no-stash`；Agent 场景禁用 Adapter |
| 配置 | `~/.tokenless/config.json` | 布尔开关、可选保留天数设置、`rtk_rollout` 及 `exclude_commands` | 持续保留 | 不适用 |
| SLS JSONL | `/var/log/anolisa/sls/ops/tokenless.jsonl` | 度量和标识，不含压缩原文 | 由 SLS/Logtail 设施管理 | `TOKENLESS_SLS_ENABLED=0` 或配置为 false |

### 本地统计的敏感性

`stats.db` 的 `before_text` 和 `after_text` 保存完整内容。`tokenless stats show` 会输出这些内容，单记录和 tool-use 级别的 `tokenless stats diff` 可以据此显示变化行。这些文本可能包含：

- 源代码和补丁。
- 命令输出中的路径、用户名或环境信息。
- API 返回的业务数据。
- 日志中的访问令牌、Cookie 或凭证。

在 Unix 上，两条写入路径都会在 SQLite 打开文件之前将 `stats.db` 及其已存在的 `-wal`、`-shm` 和 `-journal` sidecar 收紧为 `0600`，避免新建数据库或 SQLite 派生的 sidecar 暴露给其他用户：

- `tokenless` CLI 的 SQLite Recorder 会在打开 SQLite 之前创建或收紧 `stats.db` 及已存在的 sidecar，在 WAL 初始化之后再次检查 sidecar（并在空间回收时尽力重新收紧已存在文件），随后的常规记录写入直接复用已打开的连接。如果打开前无法收紧 `stats.db` 或已存在的 sidecar，或 WAL 初始化后的 sidecar 检查失败，打开流程会 fail-closed 拒绝写入（`tokenless stats` 命令返回错误，压缩路径发出告警并跳过统计写入）。
- 随包提供的 RTK 统计补丁在打开 `stats.db` 之前执行同样的打开前检查——若收紧失败则静默跳过统计写入并保持被包装命令的输出与退出码不变——并在写入尝试之后执行一次尽力而为（best-effort）的 sidecar 检查。

旧版本遗留的 `0644` 文件会在下一次写入时收紧；不要依赖进程 umask，仍应检查部署后的数据库及 sidecar 文件：

```bash
ls -l ~/.tokenless/stats.db*
```

### Stash 的敏感性

Stash 保存压缩时被截断的原始内容，而不是摘要。记录缩减写入的条目是缩减前的完整原始数组，而不仅是被省略的记录。JSON 字段不因名称或空值而删除；字段名称和空值本身不会触发 Stash 写入，显式截断和记录缩减仍可能写入。`tokenless` CLI 会把路径限制在真实用户 home 或选定的数据目录下，但仍应确认数据库及 SQLite sidecar 文件不会被其他本机用户读取：

```bash
ls -l ~/.tokenless/stash.db*
```

TTL 表示条目超过一小时后不能再通过 `retrieve` 返回。过期行会在后续成功写入 Stash 或取回时延迟删除，因此只进行压缩的工作负载也会回收旧条目。TTL 不应被理解为立即安全擦除磁盘数据，删除行也不会立即缩小 SQLite 文件。当有效条目超过 10,000 个时，存储会优先淘汰到期时间最早的条目，因此高负载下可能不到一小时就无法取回。

### SLS 不包含原文

Tokenless 的 SLS JSONL 只写入组件、Operation、Session/Tool Use 标识、宿主传入的 trace 标识（若存在）、压缩模式（`active` 或 `dry-run`）和字符/Token 度量，不写 `before_text` 或 `after_text`。但标识字段本身仍可能属于组织的运行元数据，应按照平台日志策略管理。

## 敏感工作负载建议

JSON 压缩保留 `debug`、`trace`、`logs` 等诊断字段，宿主可能将这些值发送到配置的
模型端点。字段中若包含凭据或内部信息，应在工具或宿主边界完成脱敏，再提交给模型。
原先按字段名删除内容不能可靠地完成脱敏；禁用压缩或 Stash 也不会清除外发内容。

### 只压缩，不保存统计

```bash
TOKENLESS_STATS_ENABLED=0 \
TOKENLESS_SLS_ENABLED=0 \
  tokenless compress-response --no-stash -f response.json
```

这适用于独立 CLI。Agent Adapter 默认可能使用 Stash；如果框架没有合适的排除规则，应对敏感任务禁用 Adapter。

### 保留 Adapter，但不实际压缩

在启动 Agent 的环境中设置：

```bash
export TOKENLESS_COMPRESSION_ENABLED=0
```

这是 dry-run，仍可能写入本地统计或 SLS。若不希望落盘，还需同时关闭：

```bash
export TOKENLESS_STATS_ENABLED=0
export TOKENLESS_SLS_ENABLED=0
```

Dry-run 不会创建 Stash 条目，但也不会关闭 RTK 重写。Tool Ready 已独立硬关闭。需要停止全部 Hook 行为时应禁用 Adapter。

### 完全停止 Agent 中的 Tokenless

```bash
anolisa adapter disable tokenless <framework>
```

禁用后重启 Agent。仅设置 `compression_enabled=false` 不会停止 Hook/Plugin 执行。

## 清理数据

按年龄非破坏性清理旧统计记录或旧正文载荷，并回收空闲磁盘页：

```bash
# 删除超过 30 天的记录、孤立 artifact 和 retrieve 事件
tokenless stats prune --older-than 30 --compact

# 仅清除超过 7 天的压缩前后正文，保留统计汇总与数值度量
tokenless stats prune --older-than 7 --trim-text --compact

# 立即应用配置的 stats_retention_days / stats_text_retention_days
tokenless stats prune --compact

# 显式压缩空闲页并截断 stats.db-wal
tokenless stats compact
```

清空全部本地统计记录：

```bash
tokenless stats clear --yes
```

`stats clear` 会清空当前环境解析到的统计库记录，并尽力执行 WAL 截断与 `VACUUM` 压缩（保持 `stats.db` 的 `0600` 权限），但不会删除数据库文件或 SQLite sidecar。Tokenless 当前没有 Stash clear 子命令。需要不可逆地删除本地数据库时：

1. 先禁用所有 Tokenless Adapter。
2. 退出仍可能使用数据库的 Agent 和 Tokenless 进程。
3. 确认不再需要历史统计和 Stash 取回。
4. 备份需要保留的数据。
5. 在启动 Agent、服务和 Tokenless 的实际环境中检查路径覆盖：

```bash
env | grep -E '^TOKENLESS_(DATA_DIR|STATS_DB|STASH_DB)='
```

统计库按 `TOKENLESS_STATS_DB`、`TOKENLESS_DATA_DIR/stats.db`、`~/.tokenless/stats.db` 的顺序解析；Stash 按命令行 `--stash-db`、`TOKENLESS_STASH_DB`、`TOKENLESS_DATA_DIR/stash.db`、`~/.tokenless/stash.db` 的顺序解析。把最终路径写成经过确认的绝对路径，不要把未经验证的环境变量直接展开到删除命令中。

下面的命令同时适用于默认路径和自定义路径。先替换并再次打印两个路径，确认它们都是需要删除的 Tokenless 数据库：

```bash
stats_db='/absolute/path/to/resolved/stats.db'
stash_db='/absolute/path/to/resolved/stash.db'
printf '%s\n' "$stats_db" "$stash_db"
rm -f -- \
  "$stats_db" \
  "$stats_db-wal" \
  "$stats_db-shm" \
  "$stats_db-journal" \
  "$stash_db" \
  "$stash_db-wal" \
  "$stash_db-shm" \
  "$stash_db-journal"
```

该操作不可恢复。不要把数据目录或 `~/.tokenless/` 作为递归删除目标，因为其中还可能包含希望保留的配置或其他文件。

## OpenClaw 的细粒度控制

OpenClaw Plugin 还提供框架级选项：

| 选项 | 作用 |
|------|------|
| `rtk_enabled` | 通过 RTK 改写支持的 Shell 命令 |
| `tool_ready_enabled` | OpenClaw 侧的 Tool Ready 注册门槛 |
| `post_tool_enabled` | 在模型请求前替换支持的实时工具文本 |
| `verbose` | Plugin 诊断日志 |

OpenClaw Plugin 不压缩工具 Schema，也不提供内容恢复。无法在不恢复内容的情况下安全优化的
结果会原样透传。

RTK、OpenClaw 侧的 Tool Ready 注册门槛和 PostTool 默认开启，verbose 日志默认关闭。由于
Tokenless 已硬关闭底层检查，Tool Ready 选项当前没有实际效果。Tokenless 会自动判断 JSON
格式压紧或 TOON 是否有收益，以及哪些工具输出必须原样透传。已经删除的
`response_compression_enabled`、`toon_compression_enabled`、`skip_tools` 和 `shell_tools` 不再
控制 Adapter。

这些值由 OpenClaw Plugin 配置管理，不属于 `~/.tokenless/config.json`。Adapter 要求
OpenClaw 2026.6.6 或更高版本，且插件须显式启用。Manifest 声明
`contracts.agentToolResultMiddleware: ["openclaw"]`；不支持或无法识别的版本在安装前被拒绝。
运行时缺少 middleware 时，PostTool 告警并关闭，不回退到仅持久化压缩。修改后按 OpenClaw
提示重启 gateway。旧版宿主可能因注册 middleware 而在 Tokenless 收到结果之前截断
内容，Fail-open 无法撤销该预处理；符合 API 要求的宿主仍可在此限制内使用。
建议的上游修复见 [OpenClaw 兼容说明](framework-integration.md#openclaw)。设置
`post_tool_enabled: false` 可停止 Tokenless 注册结果 middleware，RTK 仍可独立配置。

## 相关文档

- [效果度量](measuring-savings.md)
- [CLI 参考](cli-reference.md)
- [Agent 集成](framework-integration.md)
- [故障排查](troubleshooting.md)
