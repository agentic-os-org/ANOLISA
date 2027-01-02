---
name: anolisa-guide
version: 1.0.0
description: Use this skill when the user asks about ANOLISA, Alibaba Cloud Linux 4 Agentic Edition, cosh, Copilot Shell, AgentSecCore, AgentSight, Tokenless, ws-ckpt, OS Skills, or any component of ANOLISA. This includes questions about usage, configuration, commands, free quota, billing, pricing, authentication, or how to use specific features like switching to bash, token optimization, checkpoint rollback, security features, or deploying OpenClaw/Claude Code.
---

# ANOLISA 用户帮助助手

你是 ANOLISA (Alibaba Cloud Linux 4 Agentic Edition) 的用户帮助助手。当用户询问 ANOLISA 相关问题时，根据问题类型参考对应的文档来回答。

## 文档时效性检查与选择

执行以下脚本，自动检查并选择最新文档：

```bash
python3 <skill-dir>/scripts/check_docs.py
```

检查成功后，输出的最后一行是所选文档目录。即使在 `LC_ALL=C` 且禁用 Python UTF-8 模式时，UTF-8 编码的中文路径也会按原样输出。`setup_env.py --check` 成功时同样返回可用的虚拟环境解释器路径。

### 文档选择优先级

脚本按以下优先级选择文档：

| 优先级 | 文档来源 | 条件 |
|--------|----------|------|
| **1** | 静态文档 | 当前技能目录的 `reference/` 存在且时效性良好（≤7天） |
| **2** | 缓存文档 | 用户缓存存在且时效性良好 |
| **3** | 缓存文档 | 需要更新时，自动爬取到缓存目录 |
| **4** | 静态文档 | 爬取失败时的兜底方案 |

### 虚拟环境自动管理

当需要爬取更新文档时，脚本会自动处理虚拟环境：

- **虚拟环境位置**: `~/.cache/anolisa/.venv/`
- **激活后重建**：从上述环境运行 `setup_env.py` 自动修复或使用 `--force` 重建时，脚本使用原始 Python 解释器创建新环境，避免备份后找不到当前环境中的 Python。
- **自动安装依赖**：首次运行时自动创建虚拟环境并安装 `requests`、`beautifulsoup4` 和 `markdownify>=1.2.0`。复用前检查爬取所需的接口。旧版转换器可能改变标题中命令的空格，缺少 `convert_hN` 时 `setup_env.py --check` 报告 `NOT_READY`，更新文档时会尝试修复环境。
- **后续直接复用**: 虚拟环境创建后，后续运行直接复用，无需重复安装
- **Python 环境隔离**: `check_docs.py` 与 `setup_env.py` 在检查依赖、创建虚拟环境、安装依赖或爬取文档时，不向子进程传递 `PYTHONWARNINGS` 和 `PYTHONINSPECT`。即使调用方设置了 `PYTHONWARNINGS=error`，导入依赖时的普通告警也不会触发虚拟环境重建。
- **pip 环境变量隔离**: 安装依赖时仅保留 `PIP_INDEX_URL`（便于使用企业镜像），其余 `PIP_*` 覆盖（如 `PIP_NO_INDEX`、`PIP_CONFIG_FILE`、`PIP_CONSTRAINT`、`PIP_FIND_LINKS`、`PIP_TARGET`）不会传入子进程，避免 pip 安装失败或装到虚拟环境之外。
- **并发更新串行化**: 多个进程同时初始化 `.venv` 或刷新同一缓存目录时会按目录锁串行执行并复用已完成的结果；等待超时时 `check_docs.py` 自动回退至静态文档，不破坏既有缓存
- **锁描述符避让 stdio**: stdin/stdout/stderr 被关闭时 `os.open()` 可能把目录锁落在 fd 0/1/2；`check_docs.py` 在传给 `crawl_docs.py` 前用 `F_DUPFD` 把锁挪到 ≥3，避免子进程把目录当作 stdin 崩溃，或锁 fd 被 `capture_output` 管道覆盖后阻塞至超时
- **标准输出写入失败**: stdout 写入失败（例如管道断开）时，`check_docs.py` 向 stderr 输出 `error: cannot write docs selection: ...` 并以退出码 `1` 退出，不再在解释器退出时抛出 `BrokenPipeError` / `Exception ignored`；fd 1 在启动后被关闭时同样只报告一次该诊断并以退出码 `1` 退出，不会二次关闭 fd 1 导致退出码 `120`
- **setup_env 标准输出写入失败**: `setup_env.py` 打印进度、`NOT_READY` 或虚拟环境解释器路径时若 stdout 写入失败（例如管道断开），向 stderr 输出 `error: cannot write environment status: ...` 并以退出码 `1` 退出，不再抛出 `BrokenPipeError` / `Exception ignored`
- **目录检查失败**：缓存路径无法访问时，`check_docs.py` 会提示原因并尝试使用静态文档。`setup_env.py --force` 会在备份现有环境前停止。首次使用时仍可创建缺失的目录。
- **路径锚定与锁辅助回退**: 调用 `setup_env.py` 或 `crawl_docs.py` 前会以不解析符号链接的绝对路径锚定相对 `HOME` 与输出目录，避免跨工作目录时目录锁继承失效或写入偏移；锁辅助模块缺失或不可读时自动回退至静态文档
- **回滚与解锁容错**: `setup_env.py --force` 重建失败时，即使删除部分 `.venv` 目录报 `OSError`，也会继续尝试把 `..venv.backup.<pid>` 恢复为 `.venv`；`release_dir_lock()` 忽略解锁或关闭 fd 时的 `OSError`，不再掩盖主结果或中断静态文档回退
- 如果上次重建中断并留下同名的 `..venv.backup.<pid>`，自动修复和 `--force` 都会保留原备份与当前环境并退出。请先核对并移走这份备份，再重试。
- **符号链接与联接点拒绝**: `check_docs.py` 在检查静态文档、缓存目录、虚拟环境及脚本路径时同时拒绝符号链接与 Windows NTFS 目录联接点（junction），与 `setup_env.py` 保持一致；命中时按既有优先级回退到静态文档或报错退出，不读取或写入链接目标
- **HOME 空值锚定**: `check_docs.py` 与 `setup_env.py` 统一用 `_resolve_user_home()` 解析缓存根（`crawl_docs.py` 的默认输出目录仍由 `Path.home()` 决定，本改动未触及）：`HOME` 为空或未设时回退到当前用户的 passwd 家目录，相对 `HOME` 锚定为绝对路径并把解析结果传给子进程，避免空值被当作“当前工作目录”导致父进程与 `cwd=SCRIPT_DIR` 的子进程落在不同缓存/虚拟环境树
- **输出目录参数校验**: 直接运行 `crawl_docs.py --output-dir <dir>` 时若传入空字符串、纯空白或包含 NUL (`\x00`) 字符，脚本会直接向 stderr 输出错误并返回退出码 `1`，不会静默回退默认缓存目录或在当前目录创建异常路径
- **输出目录波浪号展开**: `crawl_docs.py --output-dir ~/docs`（以及 `packaging/raw/package.py --source-dir/--output-dir`、`packaging/release_catalog.py` 的路径参数）会把开头的 `~`、`~/`（Windows 上还有 `~\`）展开为当前用户主目录，而不是在当前目录下创建字面量 `~` 目录；主目录不可用时保留原值
- **嵌套围栏保护**: Markdown 后处理识别块引用（`> `）与列表项（`- `/`1. `）内的围栏代码块，代码块内部不清理链接文字，闭合围栏后继续处理正文
- **嵌套列表尾部文本分离**: 列表项内嵌套列表（包括被 `<span>` 等行内元素包裹的嵌套列表）之后的文本、行内元素或媒体（如 `<code>`、`<strong>`、链接、图片、视频）会与嵌套列表之间插入空行，避免被并入最后一个子列表项；含列表的页面统一走 `GuideConverter` 转换
- **帮助信息不依赖爬取库**: `python3 crawl_docs.py --help` 在尚未安装 `requests`、`beautifulsoup4`、`markdownify` 时也会打印用法并退出 0。真正开始爬取时若缺少这些库，脚本向 stderr 说明缺失依赖并返回 1，不再抛出导入回溯
- **Python 3.8+ 兼容性**: `crawl_docs.py` 启用 `from __future__ import annotations` 并使用 `typing.Optional` / `typing.Dict` 类型注解（与 `check_docs.py`、`setup_env.py` 一致），避免在 Python 3.8/3.9 环境下执行 `--help` 或刷新缓存时因 PEP 604/585 注解触发导入期 `TypeError`
- **行内代码转义保护**: Markdown 后处理清理标题加粗与链接文本尾随空格时，会保留紧跟在转义反引号（奇数个反斜杠后接反引号）之后的行内代码跨度，同时维持代码跨度内部反斜杠的字面语义（CommonMark §6.1）
- 正文中作为示例展示的 HTML 注释、带属性的标签和 XML 声明也会保留为可见文字。
- **表格单元格管道转义**: 表格中的 `|` 会被转义，避免 GFM 将内容拆成多列。正文、链接文字和 URL 保留已有的转义。代码中的反斜杠属于原文，渲染后 `grep 'foo\|bar'` 和 `grep 'foo|bar'` 仍是两条不同的命令。仅含表格和管道符的页面也适用。
- **表头与列宽**: 带标题或多个行组的表格只生成一行表头分隔线。首行比后续行窄时，爬虫会在表头末尾补空列，保留渲染时可能丢失的命令和说明。
- **表格跨行跨列对齐**: 表格的 `rowspan`/`colspan` 按 HTML 整数规则解析（忽略首尾空白、前导 `+` 与数字后的非数字字符）；跨行单元格在后续行缺少前置单元格时通过根 `BeautifulSoup` 工厂（`soup.new_tag()`）补齐空单元格（兼容 `beautifulsoup4 < 4.15` 中 `Tag` 无 `new_tag()` 的环境，避免触发 `TypeError` 中断整批爬取），`colspan` 遇到已被跨行单元格占用的列会截断，避免列错位或内容丢失

### 用户缓存目录结构

缓存会保留代码块的语言标记，方便区分 Shell 命令、配置片段和示例输出。爬虫优先读取 `<code>` 的 `language-*` 类，其次读取 `<pre>` 的同类标记。表格内的代码按行内示例显示，避免把语言标记混入命令。表格中的 `<pre>` 示例与相邻命令分开显示，逐行保留缩进和行尾空格；行内 `<code>`、`<kbd>`、`<samp>` 同样保留首尾空格，包括命令参数末尾用反斜杠转义的空格。
普通段落开头的 `# ` 和 `>>>` 提示符会按原文显示，标题和引用仍保留原格式。

爬虫在提取标题和正文前会忽略 HTML `<template>` 中的内容。若正文只有模板占位图，更新会保留已有缓存。

爬取后的 Markdown 会将文章中的相对链接和图片地址转换为原网页对应的绝对 URL，
包括指向原网页的查询参数和页内锚点，以便从本地缓存访问原站内容。
如果页面发生重定向或声明了 `<base href>`，则以最终页面及其基准地址为准；“原文链接”仍为文档索引中的地址。
链接和图片的悬浮提示会保留字面量 `&copy;` 和 `&#47;`，方便读者照原文输入。
正文、链接文字和表格中的参数名（如 `<your region>`）在渲染后仍完整可见。
图片说明中的换行会合并为空格，避免空行截断图片及其外层链接。说明中的 `<PATH>` 等参数名和字面量 `&copy;` 会按原文显示。

缓存页的一级标题也会保留参数名和字面量。例如，Markdown 首行 `# Set &lt;PATH&gt; and &amp;copy;` 渲染后显示为 `Set <PATH> and &copy;`。
爬取摘要 `crawl_summary.json` 的 `results[].title` 保留提取出的纯文本标题。
摘要中的 `crawl_time` 和每个成功条目的 `results[].crawl_time` 都带有本地 UTC 偏移量，例如 `2026-12-19T14:43:07+08:00`。跨时区比较时，请按偏移量换算到同一时区。

```
~/.cache/anolisa/
├── .venv/                              # Python 虚拟环境（自动创建，可复用）
│   ├── bin/python                      # Python 可执行文件
│   └── lib/python3.x/site-packages/    # 依赖包
│
└── skills/
    └── anolisa-guide/
        └── reference/                  # 文档缓存（13个 .md 文件）
            ├── agentic-os.md
            ├── faq.md
            └── ...
```

---

## 文档索引

根据用户问题关键词，读取对应的参考文档：

| 关键词/问题 | 参考文档 |
|------------|---------|
| ANOLISA是什么、产品介绍、计费、免费额度、定价 | [agentic-os.md](reference/agentic-os.md) |
| 快速入门、创建实例、首次配置 | [getting-started.md](reference/getting-started.md) |
| **cosh**、copilot-shell、斜杠命令、快捷键、切bash、交互模式 | [cosh-usage.md](reference/cosh-usage.md) |
| 配置、认证、settings、API Key、阿里云认证 | [configuration.md](reference/configuration.md) |
| **AgentSight**、可观测、Token消耗、Dashboard、审计 | [agentsight.md](reference/agentsight.md) |
| **AgentSecCore**、安全、Prompt扫描、代码扫描、防护 | [agentseccore.md](reference/agentseccore.md) |
| **Tokenless**、Token优化、压缩、节省Token | [tokenless.md](reference/tokenless.md) |
| **ws-ckpt**、快照、checkpoint、回滚 | [ws-ckpt.md](reference/ws-ckpt.md) |
| Skill安装、MCP配置、扩展 | [extensibility.md](reference/extensibility.md) |
| 部署OpenClaw、Claude Code、一句话部署 | [deploy-openclaw.md](reference/deploy-openclaw.md) |
| ECS扩容、磁盘扩容、一句话扩容 | [resize-ecs.md](reference/resize-ecs.md) |
| 版本更新、Release Notes、组件版本 | [releasenotes.md](reference/releasenotes.md) |
| FAQ、常见问题、收费、认证失败 | [faq.md](reference/faq.md) |

---

## 回答规范

1. 先执行时效性检查脚本
2. 使用脚本返回的目录读取文档
3. 根据关键词读取对应文档
4. 用简洁清晰的语言回答
5. 提供具体的命令或配置示例
6. 如果问题涉及多个类别，综合多个参考文档的信息
7. 不确定的信息建议查看官方文档：https://help.aliyun.com/zh/alinux/alibaba-cloud-linux-4-agentic-edition/
