---
name: skillfs-mount
description: >
  Help users configure, mount, and unmount a skillfs FUSE virtual filesystem
  on their local machine (e.g. for openclaw). Covers analyzing existing skill
  usage to suggest view configuration, generating skillfs-views.toml, mounting,
  and graceful unmount.
  Use this skill when the user asks to: set up skillfs, configure skill views,
  mount or unmount skillfs, check if skillfs is running, or get help organizing
  their skills directory (especially for openclaw users).
---

# skillfs 配置与挂载指南

## 前提条件

- `skillfs` 已安装（RPM 包），运行 `skillfs --version` 确认
- 系统已安装 `fuse3`（若缺失：`yum install -y fuse3`）
- 确认 skills 源目录路径（openclaw 用户通常为 `~/.openclaw/skills`）

---

## 操作流程

### STEP 1：了解用户类型，确定主视图

**有使用历史的用户（openclaw）：**

运行脚本分析历史调用频次，按调用次数决定哪些 skill 进主视图：

```bash
# 分析 openclaw session 日志中的 skill 使用频次（默认读 ~/.openclaw）
python3 <skill_dir>/scripts/skill_usage_from_session_logs.py

# 分析 copilot-shell (cosh) chat 日志中的 skill 调用统计（默认读 ~/.copilot-shell）
python3 <skill_dir>/scripts/skill_usage_from_chat_logs.py
```

两个脚本都支持 `--logs-dir` 指向自定义日志目录。
copilot-shell 报告按调用次数从高到低排列，次数相同时按名称升序排列，再截取
`--top N`（默认 50）项。`--all-tools` 增加的工具列表也单独按此规则展示。

OpenClaw 报告按请求估算使用次数。`cat skills/triage/SKILL.md` 和用原生 `read`
读取 `skills/triage/SKILL.md` 各计入 `triage` 一次，即使读取最终失败也会计数。
原生 `read` 使用 `path`，缺少该字段时使用 `file_path`。
读取 `docs/soft-skills/communication/SKILL.md` 不计入技能调用。

对一级分类下的 `skills/office/mail/SKILL.md`，当前脚本会把原生读取和
`cat` 命令都计入 `mail`。这要求 `office` 和 `mail` 都是非隐藏的真实目录，
且只有 `mail` 下的 `SKILL.md` 是普通文件。符号链接不算清单。
如果 `office` 自己就是技能，它的子目录不会被当成独立技能。
移动技能可能影响历史会话的统计结果。

输出示例：
```
=== Skill Invocation Statistics ===
  github: 42
  slack: 28
  tmux: 17
  weather: 3
```

调用频次高的 skill 建议放入主视图，频次低或从未使用的放入次级视图。

**纯新用户（无历史）：**

列出 skills 目录内容，按用途给出分类建议：

```bash
ls ~/.openclaw/skills/
```

常见分类建议：
- 主视图（高频核心）：代码工具、版本管理、常用 API 集成
- 次级视图：不常用工具、实验性 skill、特定场景用途

---

### STEP 2：生成 skillfs-views.toml

根据分析结果，运行 classify 命令生成初始配置：

```bash
skillfs classify ~/.openclaw/skills --primary-count 8
```

生成的 `~/.openclaw/skills/skillfs-views.toml` 结构（视图名称固定为 `major` / `other`）：

```toml
[[view]]
name = "major"
default = true
description = "Core skills shown at mount time"
skills = ["github", "slack", "tmux", ...]

[[view]]
name = "other"
default = false
description = "Additional skills accessible via skill-discover"
skills = ["weather", "notion", ...]
```

> 挂载行为由 `default = true/false` 决定，视图名称仅作为 skill-discover 中的分组标题显示。

**按分析结果手动调整**：直接编辑 views.toml，在两个 skills 列表之间移动 skill 名称。

> ⚠️ views.toml 中的字符串必须与 skill 的**目录名**完全一致，否则该技能将从视图中
> 消失。目录名是权威的 skill key；`SKILL.md` frontmatter 里的 `name:` 只是展示元数据，
> 不参与视图匹配，重命名目录后也不会覆盖目录 key。

---

### STEP 3：挂载

以下两种方式都在原目录挂载。请选择其中一种。

**前台模式**下，`&` 让 Shell 在后台运行命令。进程退出后，挂载服务随之停止。启动后记录进程 PID 与启动时间，供后续日志查看与卸载归属核验使用：

```bash
skillfs mount ~/.openclaw/skills ~/.openclaw/skills --foreground \
  --log-file ~/.openclaw/skillfs-{pid}.log &
skillfs_pid=$!
skillfs_start=$(ps -p "$skillfs_pid" -o lstart=)
```

如需在挂载进程意外退出后自动重挂，选择**托管模式**。

```bash
skillfs mount ~/.openclaw/skills ~/.openclaw/skills --managed
```

挂载时将未分配到任何视图的新 skill 纳入内存中的默认视图，不改写 `skillfs-views.toml`。需要持久化分配时显式编辑配置，修改后重挂载生效。

---

### STEP 4：验证挂载状态

使用 `mountpoint`（util-linux）确认目录已挂载，再检查主视图中的 skill 和 `skill-discover` 是否可见。
使用 `&` 启动后，若挂载尚未就绪，请稍后重试。若仍未挂载，请检查日志。

```bash
mountpoint ~/.openclaw/skills && ls ~/.openclaw/skills/
```

前台模式下，同时记录当前挂载记录的挂载 ID（期望输出恰好 1 行，且 `FSTYPE` 为 `fuse`、`SOURCE` 为 `/dev/fuse`），并在启动命令所在的 Shell 中查看日志（按 `Ctrl+C` 退出 `tail`）：

```bash
findmnt -rn -o ID,FSTYPE,SOURCE,TARGET -M ~/.openclaw/skills
skillfs_mount_id=$(findmnt -rn -o ID -M ~/.openclaw/skills)
tail -f "$HOME/.openclaw/skillfs-${skillfs_pid}.log"
```

---

### 对比当前配置与运行中挂载的选源（只读）

在 Linux 上使用 `--managed` 挂载了包含多个来源或至少一个 `[[packages]]` 的配置时，
如果修改了 `mount.toml`、包版本或 views 文件，需要确认当前配置和运行中的 worker
各自选中了哪个副本，可以使用随 skill 提供的只读脚本：

```bash
# 对比当前配置和运行中挂载的选源与默认目录可见性
python3 <skill_dir>/scripts/compare_skill_sources.py \
  --config /path/to/skillfs-mount.toml --skill review

# 输出机器可读 JSON
python3 <skill_dir>/scripts/compare_skill_sources.py \
  --config /path/to/skillfs-mount.toml --skill review --format json
```

`--skill` 必须填写精确的 skill **目录名**（不是 frontmatter 名称）。如果 `skillfs`
不在 `PATH` 中，用 `--skillfs /path/to/skillfs` 指定构建。脚本使用配置查询报告中的
`mountpoint` 发起运行查询，对比两份 schema version 1 JSON 报告，输出配置侧和 worker
侧的选中副本（来源、包 ID、版本（如有）、`SKILL.md` 路径）、是否出现在默认
`/skills` 列表中，以及建议的下一步。脚本只调用 `skillfs explain`，不会挂载、停止、
重挂载或修改任何文件。

| 结论 (`verdict`) | 含义与下一步 |
| --- | --- |
| `match` | 两侧的选择结果和默认列表可见性一致。若两侧均未发现技能，请核对技能目录名和配置的来源。若两侧选中了同一副本，仍需读取挂载内的 `SKILL.md` 核实内容，并确认 agent 是否加载了该技能。 |
| `visibility_only` | 选中的来源/包/版本/路径一致，仅默认列表可见性不同。检查首个来源的 `skillfs-views.toml` 和默认视图；views 在挂载启动时读取，需要用户确认后停止并重新挂载。 |
| `selection_changed` | 当前配置与 worker 启动时选中的副本不同。核对 `mount.toml` 的来源顺序和包版本；如果当前配置是预期状态，停止现有托管挂载并重新挂载，不要自动重启。 |
| `unknown` | 配置诊断不完整或失败、运行查询为 `unavailable`、目标是生成的 `virtual` 条目（如 `skill-discover`）、报告版本不兼容或输出无法解析。此时不给出匹配/不匹配结论；先处理输出中的问题并重试。 |

退出码：`0` 表示得到 `match`、`visibility_only` 或 `selection_changed`；`1` 表示
`unknown`（包括查询失败或无法验证）；`2` 表示命令行用法错误。注意：挂载停止后运行
查询返回 `unavailable` 属于 `unknown`，不能当作空选择；只有两侧查询都成功且技能均为
`not_discovered` 时才表示两侧都没有选中副本。配置与运行查询都成功但存在生成的
`virtual` 条目时同样返回 `unknown`。

---

### STEP 5：卸载

按 STEP 3 的启动方式选择卸载命令。

**前台模式（进程仍存活，优先使用 `SIGTERM`）**：

如果进程在当前终端前台运行，直接按 `Ctrl+C`。如果是 STEP 3 通过 `&` 启动的后台任务，先核实 `$skillfs_pid` 的用户、启动时间（与 `$skillfs_start` 一致）和命令行仍为本次 `skillfs mount ... --foreground`，再发送 `SIGTERM` 让 worker 走自身卸载路径：

```bash
ps -ww -p "$skillfs_pid" -o pid=,user=,lstart=,args=
kill -TERM "$skillfs_pid"
```

**前台模式（仅用于已核实的残留断开挂载）**：

不要仅凭目录当前是挂载点就执行 `fusermount3 -u`。仅当仍在同一会话与原挂载命名空间、保有 STEP 3–4 的 `$skillfs_pid` / `$skillfs_start` / `$skillfs_mount_id`，且以下核验**全部通过**时，才可清理前台进程异常退出留下的残留挂载：

```bash
# 1. 确认原前台进程已退出（不再匹配原启动时间的 skillfs mount）
ps -ww -p "$skillfs_pid" -o pid=,user=,lstart=,args= || true

# 2. 确认挂载表中恰好 1 行，且 ID 等于 $skillfs_mount_id、FSTYPE=fuse、SOURCE=/dev/fuse
findmnt -rn -o ID,FSTYPE,SOURCE,TARGET -M ~/.openclaw/skills

# 3. 确认挂载端点确实已断开（预期报错：Transport endpoint is not connected）
LC_ALL=C stat ~/.openclaw/skills
```

确认以上全部满足后，再执行卸载：

```bash
fusermount3 -u ~/.openclaw/skills
```

> **无法可靠确认归属时必须停止自动操作（fail-closed）**：若跨会话丢失 `$skillfs_pid` / `$skillfs_mount_id`，或 `ps` 不匹配原启动记录，或 `findmnt` 行数不为 1、`ID` 不一致、`SOURCE` 不是 `/dev/fuse`（例如显示 `skillfs-*` 说明已由托管实例接管），或 `stat` 仍可正常访问（说明目标路径已由其他活跃挂载服务），**切勿执行 `fusermount3 -u`**。请停止自动卸载，将 `findmnt` 与进程核查输出报告给用户，由用户在原挂载命名空间人工处理。

**托管模式**下，使用启动时的用户、挂载命名空间和运行时目录执行以下命令，停止监督进程并卸载。

```bash
skillfs stop ~/.openclaw/skills
```

`skillfs stop` 只管理 `--managed` 启动的挂载。如果出现 `cannot establish ownership`，先在原挂载命名空间核实挂载归属，避免误卸载其他文件系统。

卸载后运行以下命令。预期命令返回非零状态码，并明确提示该目录已不再是挂载点。

```bash
mountpoint ~/.openclaw/skills
```

---

## 关键说明

- SkillFS **不是只读**文件系统：挂载期间对 skill 的写入（含 install / update / remove）
  会透传到底层 source 树，写 `SKILL.md` 还会触发重新解析
- 但 views.toml 是例外：挂载期间它对 FUSE 不可见，需修改时先卸载
- 不生成 views.toml 也可直接挂载，此时所有 skill 均在主视图中可见
- 该工作区不能同时作为 ws-ckpt 工作区根初始化 —— in-place 挂载会让 `rename(2)` 返回
  `EBUSY`。先 `init` 再挂载，或先卸载再 `init`

---

## 故障排查

| 错误 | 解决方案 |
|------|----------|
| `Package fuse3 was not found` | `yum install -y fuse3 fuse3-devel` |
| `Transport endpoint is not connected` | 托管模式先等待自动重挂。前台模式按 STEP 5 核验残留挂载归属后再清理并重启；无法确认归属时停止自动操作，交由用户人工处理。 |
| skill 消失于列表 | 统一 skill 目录名与 views.toml 字符串（不是 SKILL.md 的 `name:`） |
| skill-discover 不完整 | 重新运行 `skillfs classify` 或手动编辑 views.toml |
| 原地挂载后无法写 views.toml | 先卸载，编辑，再重新挂载 |
