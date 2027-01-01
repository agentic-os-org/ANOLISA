# SkillFS

SkillFS 是面向 Agent Skill 的 FUSE 虚拟文件系统。它把物理 skill 源目录映射成
稳定的运行时视图，读取 `SKILL.md` 时返回编译后内容，普通文件仍由底层 source
树承载。

SkillFS 不做业务层安全判断。agent-sec-core 或 Skill Ledger 等外部组件负责扫描
skill 并写入 activation 状态。SkillFS 消费这些状态，将每个 skill 暴露为 live、
fallback snapshot 或 hidden。

## 适用场景

适合使用 SkillFS 的场景：

- 需要给 Agent 提供稳定的挂载路径；
- 需要隔离 source workspace 和 Agent 可见视图；
- 需要 default view 过滤，并通过 `skill-discover` 发现 secondary skills；
- 生产访问需要 in-place policy 和 audit 覆盖；
- 需要对接 Skill Ledger，提供 fallback / hidden 运行时视图；
- 需要保护 `.skill-meta`，避免普通 Agent 进程读取元数据。

不要直接对已有 hub workspace 做 in-place mount，尤其是该 workspace 同时包含
`.hub` 目录、外部 manifest 或 registry 元数据时。推荐分离 hub workspace 和
干净的 SkillFS source root。

## 环境要求

| 条件 | 说明 |
| --- | --- |
| OS | FUSE mount 需要 Linux |
| FUSE | FUSE3（`libfuse3-dev`、`fuse3` 或等价包） |
| 设备 | `/dev/fuse` 必须可用 |
| Rust | 源码构建需要 1.86+ |

macOS 可以运行 `validate`、`list`、`classify` 等不依赖 FUSE 的命令，但不能挂载
SkillFS。

## 安装

```bash
# 推荐包安装
sudo anolisa --install-mode system install skillfs

# Alternative: complete RPM installation from a configured repository
sudo yum install skillfs
```

| RPM | 内容 |
|---|---|
| `skillfs` | 兼容聚合包：对 core、skills 的精确 version/release 依赖 |
| `skillfs-core` | CLI、FUSE 运行依赖、许可证和文档 |
| `skillfs-skills` | 内置挂载 skill；依赖同版本 core |

只需要 CLI 和文件系统时，选择 `sudo yum install skillfs-core`。
不生成 plugin RPM。安装不会自动挂载文件系统，须按下文显式启动挂载。
本地 RPM 安装或升级应在同一事务中选择匹配 version/release 的产物。

### 源码构建（开发者）

在 Linux 的仓库根目录执行：

```bash
make -C src/skillfs build
```

可执行文件位于 `src/skillfs/target/release/skillfs`。构建完成后，如需安装到系统：

```bash
sudo make -C src/skillfs install
```

## Source 布局

SkillFS 期望 source 目录下每个子目录对应一个 skill：

```text
/path/to/skills/
  demo-weather/
    SKILL.md
    scripts/
      run.sh
  demo-search/
    SKILL.md
    config.json
```

目录名是权威运行时 skill id。`SKILL.md` frontmatter 里的 `name` 字段是展示元数据，
不会覆盖目录 key。

不要把 `.skill-meta` 当作普通 Agent 数据使用。它保存 SkillFS 和 ledger 元数据，
对普通调用方隐藏。

## 快速开始

```bash
# 验证源目录中的 skills
skillfs validate /path/to/skills

# 列出所有 skills
skillfs list /path/to/skills

# 生成 skillfs-views.toml
skillfs classify /path/to/skills

# 挂载虚拟文件系统
skillfs mount /path/to/skills /mnt/skillfs --foreground
```

normal mount 后，Agent 读取：

```text
/mnt/skillfs/skills/<skill-name>/SKILL.md
```

前台测试挂载可以用 `Ctrl+C` 停止，也可以执行：

```bash
fusermount3 -u /mnt/skillfs
```

## 挂载布局

### Normal Mount

普通挂载使用不同的源目录和挂载点。挂载会遮住挂载点下的内容，
因此 SkillFS 会拒绝位于挂载点下的源目录。检查时会解析符号链接。

```bash
skillfs mount /path/to/skills /mnt/skillfs --foreground
```

Agent 通过 `<MOUNTPOINT>/skills` 访问 skill。直接写 source 目录会绕过 SkillFS
policy 和 audit；通过挂载路径写入时会透传到底层 source 树。

适合本地开发、兼容性检查，以及 source workspace 由其他进程管理的环境。

### In-place Mount

In-place mount 使用同一个目录作为 source 和 mountpoint：

```bash
skillfs mount /path/to/skills /path/to/skills \
  --foreground \
  --security-mode \
  --audit-log /var/log/skillfs/audit.jsonl
```

SkillFS 会 over-mount source 目录，因此普通用户态访问会经过 FUSE policy 和
audit。In-place mount 不额外增加 `/skills` 层：

```text
/path/to/skills/<skill-name>/SKILL.md
```

生产安全集成建议使用 in-place mount。会替换或 rename mountpoint 目录本身的工具，
例如 workspace checkpoint 或 rollback 工具，必须在 mount 前或 unmount 后运行。

### Managed Mount

`--managed` 会启动 detached supervisor，将 desired state 保持为 mounted，并在
worker 意外退出后重新挂载：

```bash
skillfs mount /path/to/skills /mnt/skillfs --managed
skillfs stop /mnt/skillfs
```

`skillfs stop <MOUNTPOINT>` 会清除 desired state、终止 supervisor 和 worker，并
执行 unmount。该命令是幂等的，挂载已经停止时重复执行也安全。
挂载和停止操作需要独占该 managed 实例。挂载点已被其他文件系统占用时，启动会
失败，停止操作也会保留已有挂载。复用活动实例时，请求的挂载选项必须匹配。
若挂载点仍被文件或工作目录占用，释放占用后再次运行 `stop`。FUSE 卸载前，worker
持续提供控制 socket 和监测。若 worker 在清理 backing root 时退出，`stop` 可在原挂载命名空间
继续释放该实例记录的绑定挂载及空目录。若启动在记录资源身份前中断，请核实错误信息中的
backing 路径，将挂载和目录恢复到启动前的状态，再重试 `stop`。
清理成功后会删除运行时状态及冻结的挂载配置。管理同一挂载点时请使用相同的用户、
挂载命名空间和运行时目录。位置参数模式在启动时冻结 security TOML。再次请求相同的
配置值可复用已有实例。使用安全配置文件或外部决策命令时，在原工作目录再次发起请求，
以保持相对路径的含义。更新配置值时先停止再启动实例。

升级前先使用原版本停止旧 managed 实例。新客户端会拒绝卸载无名称标记的 FUSE 挂载。
若升级后仍保留旧实例，请在原挂载命名空间核实旧 supervisor、worker 和挂载的归属。
先停止 supervisor，防止其自动重挂，再停止已核实的 worker、卸载旧挂载，
最后运行 `skillfs stop` 清理残留状态。

Managed mode 还会在 worker 异常退出后检测 stale/dead FUSE endpoint，清理后按
有界重试重新挂载。默认 foreground mount 行为不变：收到 `SIGTERM` 或 `Ctrl+C`
时仍会退出并 unmount。

### 挂载配置

通过 TOML 文件聚合显式指定的源目录，例如 `/path/to/skillfs-mount.toml`：

```toml
mountpoint = "/mnt/skillfs"
sources = [
  "/path/to/workspace/skills",
  "/path/to/managed/skills",
  "/path/to/bundled/skills",
]
```

```bash
skillfs mount --config /path/to/skillfs-mount.toml
```

源按优先级从高到低排列。同名 skill 目录整体选用第一个来源，包括脚本和资源；
不合并被遮蔽 skill 的文件。重名日志记录选中和被遮蔽的路径。
视图位于 `/mnt/skillfs/skills`，discovery 输出挂载后的路径。
继续使用目录名作为 skill 标识，不实现 OpenClaw 的 frontmatter 名称优先级规则。

请为 `--config` 和 `skillfs-views.toml` 使用普通文件或指向普通文件的符号链接。
如果路径指向命名管道，SkillFS 会立即报错，无需等待写入端。
如果原来通过管道向 `--config /dev/stdin` 传入配置，或使用 shell 进程替换
（`<(…)`），请先将配置保存到普通文件。

配置 `mountpoint` 并至少指定一个源或插件包。所有路径必须为绝对路径，
不展开 `~` 或环境变量。源必须存在且可读；规范化后相同的源去重，保留原顺序。
源与挂载点不能相互包含。无法解析的 skill 或合并后超过现有数量上限会导致启动失败。

多个不同源自动启用只读挂载；单源仍可写，除非指定 `--read-only`。
该入口固定使用 flat 输出布局，保留现有 flat/category 源目录扫描深度。
只使用第一个源的 `skillfs-views.toml`；挂载不更新此文件。
未分配到任何 view 的 skill 会在内存中加入有效默认视图；显式分配到 secondary
view 的 skill 保持原有分组。
不合并源配置，不自动发现源，也不热加载。修改配置、views 或 skill 成员后需重新挂载；
读取结果不是不可变的内容快照。

挂载配置不能与位置参数或 security、activation、installation、layout 参数混用。
允许的可选参数为 `--foreground`、`--managed`、`--allow-other`、`--read-only`、
`--verbose` 和 `--log-file`。不含 `sources`、`packages` 或 `mountpoint` 的文件继续支持原有
位置参数用法 `mount SOURCE MOUNTPOINT --config security.toml`。

要让此挂载跨 launcher 重启继续运行，可在同一 TOML 文件上使用 `--managed`：

```bash
skillfs mount --config /path/to/skillfs-mount.toml --managed
```

managed 挂载配置模式在启动时冻结解析后的来源路径和顺序、挂载点、有效只读设置
（包括多源强制只读）和 `--allow-other` 设置。worker 恢复使用保存的配置，修改
或删除原始 TOML 文件不会改变恢复目标，也不会妨碍 worker 恢复。来源内容不会被
冻结：每个新 worker 都会读取这些来源的当前内容，以及首个来源的
`skillfs-views.toml`。

要应用挂载配置变更，必须显式停止现有实例，再通过更新后的文件启动。
若配置中的挂载点已更改，`stop` 应使用原挂载点：

```bash
skillfs stop /mnt/skillfs &&
  skillfs mount --config /path/to/skillfs-mount.toml --managed
```

从挂载配置启动的 managed 实例运行后不会被原地更新。对同一挂载点再次发起请求时，
来源路径和顺序、输入模式（挂载配置或位置参数）及 worker 的实际设置必须匹配。
两种模式都会比较只读权限、`--allow-other`、`--verbose` 和 `--log-file` 路径
（含 `{pid}` 模板）。位置参数模式下，显式填写默认值（如 `--skill-layout auto`）
仍可复用实例。更改已有实例的设置时，先停止再启动。

接入 OpenClaw 时，将所需 skill loader 指向挂载后的 `skills` 目录，并检查实际加载路径。
仅添加 extra directory 不会替代更高优先级的原生来源；直接访问源目录仍不受此挂载覆盖。
回退时，managed mount 使用 `skillfs stop /mnt/skillfs` 停止，foreground mount
使用 `fusermount3 -u /mnt/skillfs` 卸载，再使用原有单源命令。

### 挂载 Agent Plugins 包（Experimental）

使用支持 `[[packages]]` 的构建，可以为客户端保留完整的 Agent Plugins 1.0.0
目录结构。已发布版本截至 v0.6.1 尚无此挂载选项。将以下配置保存为
`mount.toml`，将路径替换成实际挂载点和包含 `plugin.json` 的包目录。

```toml
mountpoint = "/mnt/skillfs"

[[packages]]
root = "/srv/plugins/reports"
id = "reports"
```

```bash
skillfs validate --package /srv/plugins/reports
skillfs mount --config mount.toml --managed
ls /mnt/skillfs/plugins/reports
skillfs stop /mnt/skillfs
```

只读目录保留原始清单、有效 Skill 和资源。`SKILL.md` 沿用现有读时转换。
包根下的点前缀条目和扩展目录默认隐藏。顶层校验通过的 `mcp.json` 按原文呈现，
其中可能包含已跳过的服务。请先查看诊断，再通过客户端启用服务。
SkillFS 不启动服务。重启挂载可刷新发现结果和 JSON。更新同一 Skill 目录内的文件后，
重新打开文件即可读取最新内容。已打开的句柄保留打开时的转换结果。
替换 Skill 目录或更改目录链接的目标后，SkillFS 会在插件包和扁平投影中同时隐藏该 Skill。
请重新挂载以加载新目录。离线运行 `skillfs explain --config` 时，SkillFS 在扫描过程中
逐个释放 Skill 目录句柄。挂载期间，每个已接受的 Skill 占用一个目录句柄。
如果启动时提示 `Too many open files`，请提高进程的文件描述符上限或减少挂载的插件包。

Skill 目录链接的目标必须位于包内。指向 `skills` 目录本身或其任一上级目录
（包括包根）的链接会被跳过。其他 Skill 仍可用。挂载前，请从 `project`
移除被跳过的名称，或修正链接。

重复添加 `[[packages]]` 可挂载多个包。`id` 默认取清单名称，须为唯一的单个路径段。
各包根、来源和挂载点之间不得重叠。避免硬链接和绑定挂载别名。
混合挂载时在首个包之前添加 `sources`。仅传统来源提供视图配置和安装收件箱。
纯包挂载为只读。该模式不支持原地挂载和 Skill 激活。

如果 Agent 只读取扁平 Skill 目录，且包内有 `skills/summarize`，请在上述
`[[packages]]` 条目中添加一行。

```toml
project = ["summarize"]
```

运行 `skillfs explain --config mount.toml --skill summarize`，核对包 ID、
声明的版本（如有）和根目录。挂载后读取 `/mnt/skillfs/skills/summarize/SKILL.md`，
即可获得与包视图相同的转换结果。访问指向 Skill 目录外的链接时，请使用包视图。
省略 `project` 时，所有包内 Skill 仅在包视图中可用。

请填写精确的 Skill 目录名。名称无效、重复、与传统 Skill 或其他投影冲突，
或使用保留名称 `skill-discover`，都会导致启动失败。移除冲突项后重新挂载。
投影沿用现有视图配置，只读并保留名称直至重新挂载，安装收件箱也会保留该名称。

## CLI 工具

### explain

在挂载前或排查来源优先级时，检查现有[挂载配置](#挂载配置)，也支持单源配置：

```bash
skillfs explain --config /path/to/skillfs-mount.toml
skillfs explain --config /path/to/skillfs-mount.toml --skill demo
skillfs explain --config /path/to/skillfs-mount.toml --skill demo --format json
```

这些命令要求所用构建包含 `explain`；使用已安装的 release 时，先通过
`skillfs explain --help` 检查是否可用。配置中的 source 和 mountpoint 路径遵循
上文的绝对路径规则。`--skill` **精确匹配 skill 目录名**，而非 frontmatter 名称；
省略时报告所有已发现的 skills。默认输出文本；`--format json` 在 stdout 输出一个
JSON 对象。日志默认写入 stderr，显式指定 `--log-file` 时写入对应文件。

`--config` 读取当前文件。运行中的 worker 可能已加载不同的来源或视图。
并发修改期间的配置读取不构成原子快照。
诊断不会创建挂载点、修改配置/source/managed state、写入 SLS operation records，
也不会启动 supervisor、watcher 或 FUSE session。显式请求的日志文件仍遵循现有的
创建/追加规则。诊断结束后无需执行 stop 或回退操作。

诊断依次解析配置、验证并规范化**全部**来源、按来源顺序加载 skills、应用包投影，
最后读取首个规范化来源的 `skillfs-views.toml`。阻断错误会停止后续阶段，例如后续来源验证
失败时，不会报告之前来源的 skill 加载证据。筛选在诊断后进行，不能隐藏其他 skill
的阻断错误。同名 skill 整体选用较早来源；被遮蔽的损坏副本保持现有的非阻断处理，
扫描深度和加载上限不变，规范化后相同的来源去重。完整报告按名称排序 skills，按来源
优先级及路径排序遮蔽副本；不完整报告只保留已确认的证据。

| Exit code | 含义 |
| --- | --- |
| `0` | 完整诊断，包括扫描完成但没有精确名称匹配 |
| `1` | 诊断不完整，或输出失败 |
| `2` | CLI 用法错误，例如同时指定两种诊断目标 |

配置报告的 JSON schema version 1 使用以下字段。参数解析后的诊断错误仍会输出报告，前提是
stdout 可写。

| 字段 | 含义 |
| --- | --- |
| `schema_version`、`target`、`status` | `1`、`"configuration"`，以及 `"complete"` 或 `"incomplete"` |
| `config_path`、`mountpoint`、`sources` | 输入配置路径、规范化挂载点（或 `null`），以及已确认的 canonical 来源顺序 |
| `phase`、`blocker` | 不完整报告中提供：`config`、`source_validation`、`source_loading`、`package_loading` 或 `views_loading`，以及带上下文的错误 |
| `requested_skill`、`selection_status` | 请求的精确名称（或 `null`）；状态为 `all`、`discovered`、`not_discovered` 或 `unknown` |
| `views` | 首个来源的 views `path`、`status`，以及有效默认 view 名称（或 `null`） |
| `skills` | 已确认的胜出副本，仅在全部诊断工作结束后筛选 |
| `skills[].selected`、`skills[].shadowed` | 副本的 canonical `source`、`SKILL.md` `path`、`parse_status`、`parse_message` 和 `enabled` 元数据 |
| `skills[].effective_default`、`default_reason` | 布尔成员关系或 `"unknown"`，以及下表中的原因 |
| `skills[].configured_views`、`secondary_views` | 按配置顺序排列的全部 configured/secondary view 名称；未知时为 `null` |

如果包未通过校验，`blocker` 会包含第一条 `reject-plugin` 消息。
运行 `skillfs validate --package DIR --format json` 查看全部诊断。

投影的 `selected.source` 是包根目录的规范路径。配置报告和支持的运行报告都包含
`selected.package_id` 及清单中声明的 `selected.version`（如有）。
仅在包视图中可用的 Skill 没有扁平视图选中记录。

选中副本的 parse status 为 `ok` 或 `degraded`。遮蔽副本还可能是 `error` 或
`unloadable`；无法加载的副本使用 `enabled: null`。Parse message 为字符串或 `null`。
`enabled: false` 只是元数据，不是额外的可见性条件。已确认身份但被拒绝的 skill
可以是 `discovered`，同时没有已确认的胜出记录。`not_discovered` 表示 skill 扫描
已完成且没有匹配，即使后续 views 阶段失败也是如此；扫描中断且尚未确认匹配时为
`unknown`。不会推断未发现的名称到底不存在还是被忽略。

Views 阶段执行前的状态为 `unknown`，执行后为 `absent`、`loaded` 或
`invalid_or_unreadable`。只有真正缺失才使用现有的无 views 配置行为。格式错误、
权限失败以及悬空的 views 符号链接会使成员结论保持 unknown，并返回 exit 1，同时
保留来源证据。同样的错误也会导致新挂载失败。只有首个来源
的文件生效，不会回退到后续来源的 views 文件。

| `default_reason` | 有效默认视图成员关系 |
| --- | --- |
| `explicit` | 出现在第一个标记 `default = true` 的 view 中 |
| `unassigned` | 没有分配到任何 view，自动纳入；没有默认 view 时也如此 |
| `assigned_secondary` | 仅分配到有效默认 view 之外，不出现在默认目录列表中 |
| `no_views_configuration` | Views 文件缺失，纳入所有已发现的 skills |
| `unknown` | 诊断在确定成员关系前中断 |

成员关系不互斥：同一 skill 可以同时属于有效默认 view 和多个 secondary views。
后续标记 `default = true` 的 views 仍是 secondary。没有默认 view 时，显式分配的
secondary skills 保持 secondary，未分配的 skills 仍纳入有效默认视图。

#### 检查同名 skill 的生效来源

无需创建挂载点或启动 FUSE 会话，即可在本地磁盘上验证多源优先级。在 Linux 临时目录中
准备两个均包含有效 `demo/SKILL.md` 的源目录，使用绝对路径写入挂载配置，然后对比反转
`sources` 顺序前后的 JSON 输出：

```bash
tmp=$(mktemp -d)
mkdir -p "$tmp/source-a/demo" "$tmp/source-b/demo"

cat > "$tmp/source-a/demo/SKILL.md" <<'EOF'
---
name: demo
description: Demo skill from source A
---
Body from source A.
EOF

cat > "$tmp/source-b/demo/SKILL.md" <<'EOF'
---
name: demo
description: Demo skill from source B
---
Body from source B.
EOF

cat > "$tmp/mount.toml" <<EOF
mountpoint = "$tmp/mnt"
sources = ["$tmp/source-a", "$tmp/source-b"]
EOF

skillfs explain --config "$tmp/mount.toml" --skill demo --format json

cat > "$tmp/mount.toml" <<EOF
mountpoint = "$tmp/mnt"
sources = ["$tmp/source-b", "$tmp/source-a"]
EOF

skillfs explain --config "$tmp/mount.toml" --skill demo --format json
rm -rf "$tmp"
```

两次执行均返回退出码 `0`，且 `status` 为 `"complete"`、`selection_status` 为
`"discovered"`。第一次输出中，`skills[0].selected.source` 为 `"$tmp/source-a"` 的
规范路径，`skills[0].shadowed[0].source` 为 `"$tmp/source-b"` 的规范路径（对应
`path` 字段分别指向各自的 `demo/SKILL.md`）。反转 `sources` 顺序后，
`skills[0].selected.source` 与 `skills[0].shadowed[0].source` 互换位置：
`"$tmp/source-b"` 成为胜出副本，`"$tmp/source-a"` 移入 `shadowed[0]`。

#### 查询运行中的挂载

要查询 Linux `--managed` 挂载，配置中需有至少两个不同的源或至少一个 `[[packages]]` 条目。
如果包挂载的源少于两个，请使用 `skillfs explain --help` 中注明支持包的版本启动挂载并查询。
使用挂载者的用户身份、挂载命名空间和运行目录，按精确技能名查询。

```bash
skillfs explain --mountpoint /mnt/skillfs --skill demo
skillfs explain --mountpoint /mnt/skillfs --skill demo --format json
```

请传入挂载根目录或指向它的符号链接。即使工作进程暂时没有响应，命令也能读取它
先前保存的选源结果。如果传入挂载内的子路径，查找该路径时仍可能等待工作进程。

如果 A 和 B 都提供 `demo`，调整 TOML 优先级后，`--config` 可能选中 B，
而已有挂载仍提供 A。运行报告显示 FUSE 启动时工作进程的选源结果和默认 `/skills`
目录列表。后续对源的修改不会更新报告。次级技能仍可能通过已知路径读取。
如果挂载后移走赢家的 `SKILL.md`，报告仍可显示 `selected`，技能名也可能仍在目录中，
而读取正文会返回 `ENOENT`。排查内容可读性时，请从挂载路径读取该文件。

JSON 报告包含 `schema_version: 1`、`target: "runtime"`、`mountpoint`、
`instance_id` 和 `requested_skill`。状态为 `available` 时退出码为 0，并返回
`worker.pid`、Linux 进程启动时钟计数 `worker.start_ticks`、内核挂载标识
`worker.mount_id` 和默认目录成员标记 `effective_default`。当 `selection_status`
为 `selected` 时，`selected` 和按优先级排列的 `shadowed` 各项给出来源根目录及清单路径。
自动生成的 `skill-discover` 状态为 `virtual`，找不到的名称为 `not_discovered`，
两者的 `selected` 字段均为 null。

同一路径的实例 ID 保持稳定。监督进程恢复工作进程或重新挂载时，可通过工作进程代次区分。
内核可以复用挂载标识，比较代次时应一起使用 `pid`、`start_ticks` 和 `mount_id`。
如果挂载期间给它的父目录改名，挂载可继续提供文件，但用新路径查询会返回 `unavailable`。
挂载已停止、旧版工作进程缺少运行记录，或当前代次无法核验时，命令返回
`status: "unavailable"`、原因和退出码 1。工作进程切换完成后可以重试。
对于旧版挂载，使用 `explain --help` 中包含此选项的二进制重新挂载，即可启用运行诊断。

#### 比较当前配置与运行中的挂载

随 `skillfs-mount` skill 提供的只读标准库脚本会按精确 skill 名执行两次
`explain` 查询，使用配置查询报告的挂载点发起运行查询，并比较两份 schema
version 1 JSON 报告。脚本不会挂载、停止、重挂载或修改文件。

```bash
python3 <skill_dir>/scripts/compare_skill_sources.py \
  --config /path/to/skillfs-mount.toml --skill demo
python3 <skill_dir>/scripts/compare_skill_sources.py \
  --config /path/to/skillfs-mount.toml --skill demo --format json
```

`skillfs` 不在 `PATH` 时用 `--skillfs /path/to/skillfs` 指定。`--skill` 必须精确匹配
skill 目录名。输出会列出两侧选中的副本（来源、包 ID 与声明的版本（如有）、
`SKILL.md` 路径）、是否出现在默认 `/skills` 目录，以及建议的下一步。

文本报告会转义控制字符，并将每个反斜杠显示为两个反斜杠。
如需原始值，请解析 `--format json` 的输出。

| 结论 | 含义与下一步 |
| --- | --- |
| `match` | 两侧的选择结果和默认列表可见性一致。若两侧均未发现技能，请核对技能目录名和配置的来源。若两侧选中了同一副本，仍需读取挂载内的 `SKILL.md` 核实内容，并确认 agent 是否加载了该技能。 |
| `visibility_only` | 选中的副本一致，仅默认列表可见性不同。检查首个来源的 `skillfs-views.toml` 和默认视图。views 在挂载启动时读取，修改后需要停止并重新挂载。 |
| `selection_changed` | 当前配置与 worker 选中的副本不同，包括来源顺序、包 ID 或包版本变化。核对当前 `mount.toml`；如果当前配置是预期状态，停止托管挂载后重新挂载。 |
| `unknown` | 配置报告不完整或失败、运行报告为 `unavailable`、条目为生成的 `virtual`（如 `skill-discover`），或报告版本不兼容/无法读取。此时不给出匹配或不匹配结论。 |

退出码：`0` 表示 `match`、`visibility_only` 或 `selection_changed`；`1` 表示
`unknown`（包括查询失败或无法验证）；`2` 表示命令行用法错误。挂载停止后运行报告为
`unavailable`，属于 `unknown`，不能当作空选择；两份成功报告均为 `not_discovered`
时，才表示两侧都没有选中副本。脚本只读，不会自动重启挂载。

### validate

```bash
skillfs validate /path/to/skills
skillfs validate /path/to/skills --format json
```

`validate` 会报告 successful、degraded 和 failed skill parse。Parse failure 会
进入状态汇总并返回非 0 exit code；仅 degraded 的 skill 会被报告，但 exit code 仍为
0。

source 目录存在但其中没有任何 skill 时不算错误：命令以 0 退出，并报告
`total: 0`。路径不存在，或指向普通文件时，命令会以 1 退出，且不写任何 JSON 报告。
因此，只检查 exit status 的 CI job 无法区分空 source 和健康 source。应改为断言报告
内容：

```bash
skillfs validate /path/to/skills --format json \
  | jq -e '.total > 0 and .failed == 0 and .degraded == 0'
```

该过滤条件会放行健康的非空 source，并拒绝空 source、含 degraded skill 的
warning-only source，以及含 failed skill 的 source。

load failure 和 parse failure 都计入 `failed`，也都列在 JSON 输出的 `errors`
下，并通过 `status` 字段区分：

| `status` | 含义 |
| --- | --- |
| `load_error` | 文件无法加载，例如文件不可读、内容不是合法 UTF-8，或文件超过大小限制。该条目不带 `name`，因为 skill 从未注册。 |
| `error` | skill 已加载，但其 `SKILL.md` 解析失败，例如 YAML frontmatter 格式损坏。该条目带有 skill `name`（frontmatter 缺失时回退为目录名）。 |

degraded skill 出现在 `warnings` 下，`status` 为 `"degraded"`，不计入 `failed`。

`SKILL.md` 中的 `## Parameters` 和 `## Returns` 标题允许带可选的闭合 `#`
序列，例如 `## Parameters ##` 或 `## Returns #`。闭合序列与标题文字之间须有
空格或 Tab，序列之后也只允许空格或 Tab。这些标题下的契约条目会正常解析，
格式错误的 bullet 会产生 warning，并使状态变为 `degraded`。

JSON 输出中，error 和 warning entry 都包含 `path` 字段，方便调用方定位具体出错的
skill 文件。

#### 验证 Agent Plugins 包（Experimental）

`--package` 需要高于 `v0.5.9` 的 `skillfs` 构建（`skillfs/v0.5.9` 及更早版本仅支持
`skillfs validate <SOURCE>` 模式），可运行 `skillfs validate --help` 确认当前构建是否支持。

指定包含 `plugin.json` 的包根目录。

```bash
skillfs validate --package /path/to/package
skillfs validate --package /path/to/package --format json
```

该命令校验 Agent Plugins 1.0 manifest，发现有效的 skill 和 MCP server 配置，并输出诊断。
校验过程离线运行，包文件保持原样。MCP 校验仅检查配置，不启动 server 或连接端点。

当 `skills/` 下的链接指向该目录或其祖先目录时，SkillFS 会报告 `skip-skill`。
如果直接子目录为空且目录名是有效的 UTF-8 字符串，SkillFS 也会报告 `skip-skill`，
指出缺少 `SKILL.md`。缺少 `SKILL.md` 的非空目录可能存放共享资源，SkillFS 会忽略这些目录。
同级的有效 skill 仍可使用。

stdio 服务的 `env` 键名不能为空，也不能包含 `=` 或 NUL。SkillFS 保留
`PLUGIN_ROOT` 和 `PLUGIN_DATA`。如果键名违反这些规则，SkillFS 会跳过该服务，
并在 `diagnostics` 中指出对应的键。

每个 `plugin.json`、`mcp.json` 和 `SKILL.md` 文件的大小上限均为 1 MiB。
离线校验以虚拟数据目录为根检查 `${PLUGIN_DATA}` 路径，实际数据目录的路径边界由
MCP 消费端在运行时校验。此实验功能使用 `serde_yaml` 读取 skill frontmatter，
将带显式 YAML 标量标签的值（如 `!!int 42`）按字面字符串处理。

退出码 0 表示包根目录和 manifest 通过校验。报告仍可能包含警告、禁用的组件或跳过的
skill 和 server。退出码 1 表示包被拒绝。指定 `--format json` 后，两种结果都会输出
包含 `accepted` 和 `diagnostics` 的报告。

### 从 Shell 运行插件工具（实验功能）

只有 Shell 能力的 Agent 也可以用命令调用可信的本地 stdio 服务。此功能需要 Linux、
FUSE 3、Bash、支持 `skillfs tools` 的构建，以及单独安装在 `PATH` 中的
[mcpfs-fusefs](https://github.com/openai/mcpfs/tree/48b359f59fb58b7d679594d42dadaa205fd2e62c)。
请只使用可信的插件包和服务。选定服务后，服务代码会以你的账号运行并继承环境变量，
与 Skill 激活相互独立。启动前先检查 `mcp.json` 中的配置和服务依赖。

每个服务使用一个独立的空目录作为挂载点。每个已安装的插件包使用一个持久数据目录。
两个目录都放在包外，路径互不包含。SkillFS 会按需创建数据目录并将其设为
`PLUGIN_DATA`，将解析后的包路径设为 `PLUGIN_ROOT` 和默认工作目录。
单个服务启动失败时，其他工具挂载仍可使用。

#### 使用 Agentlas-OS 查找本地插件

使用 [Agentlas-OS](https://github.com/agentlas-ai/Agentlas-OS/tree/914bc10a24909cef8ccf5097e4860855c218dddd)
包读取 Skill 并查找本地插件。本例使用 [SkillFS 开发构建](https://github.com/agentic-os-org/ANOLISA/tree/ef1983d49fa28f1fb185efd5ed8c7283819383b7/src/skillfs)。
准备 Python 3.9 或更高版本、curl、tar、sha256sum 和两个 Bash 终端。
两个挂载点都必须允许执行文件。

在第一个终端下载约 145 MiB 的归档。校验 SHA-256 后再解压。

```bash
work=$(mktemp -d "$HOME/agentlas.XXXXXXXX") && cd "$work"
rev=914bc10a24909cef8ccf5097e4860855c218dddd
digest=3a0fed0d8b743d19b34de49a1852b4acbe5af65255c8846f342cddcf177b3547
mkdir source view mcp
curl -fsSL "https://codeload.github.com/agentlas-ai/Agentlas-OS/tar.gz/$rev" -o plugin.tar.gz &&
  printf '%s  plugin.tar.gz\n' "$digest" | sha256sum -c - &&
  tar -xzf plugin.tar.gz --strip-components=1 -C source
skillfs validate --package source
```

确认报告中包含 `agentlas` 和 `hephaestus-network`。挂载插件包，将
`agentlas` 显示在扁平视图中。

```bash
cat > mount.toml <<TOML
mountpoint = "$PWD/view"
[[packages]]
root = "$PWD/source"
project = ["agentlas"]
TOML
skillfs mount --config mount.toml --managed
head view/skills/agentlas/SKILL.md
cat view/plugins/hephaestus/mcp.json
```

Skill 文件头中应有 `name: agentlas`。确认 `hephaestus-network` 运行
`./bin/hephaestus mcp serve`。在前台启动服务，保持此终端打开。

```bash
printf 'cd %q\n' "$PWD"
skillfs tools "$PWD/view/plugins/hephaestus" hephaestus-network "$PWD/mcp" \
  --data-dir "$PWD/data"
```

在第二个终端执行第一个终端打印的 `cd` 命令。等到 `mcp/tools` 目录出现后，
列出工具并在本地搜索 `hephaestus`。

```bash
ls mcp/tools
mcp/tools/agentlas_resolve_plugins --help
printf '%s\n' '{"need":"hephaestus","use_hub":false}' | mcp/tools/agentlas_resolve_plugins
```

仅安装此插件时，JSON 结果中 `local.count` 为 `1`，`hub.status` 为 `skipped`。
先卸载工具，再停止插件包挂载。

```bash
fusermount3 -u -- "$PWD/mcp"
skillfs stop "$PWD/view"
```

查看帮助只读取工具说明，不会触发调用。工具将结果输出到 stdout，出错时返回非零退出码。
后端还可能在 `tools/` 同级提供 `resources/` 和 `skills/`，这些文件不参与 SkillFS 的
发现和激活。卸载后前台会话结束。重新启动可刷新工具目录。

### list 和 classify

```bash
skillfs list /path/to/skills
skillfs list /path/to/skills --enabled-only
skillfs classify /path/to/skills --primary-count 6
skillfs classify /path/to/skills --dry-run
skillfs classify /path/to/skills --diff /path/to/candidate.toml
```

`list` 输出发现的 skills 及其元数据。`classify` 生成或预览
`skillfs-views.toml`；前 N 个 skills 进入 default view，其余进入 secondary view。

使用 `--diff` 可以只读预览配置差异。SkillFS 在同一次源目录扫描上比较现有的
`skillfs-views.toml` 和候选配置，显示这两个文件会如何改变默认视图和命名次要视图
中可见的技能。扫描报告加载错误时，`--diff` 以状态码 1 退出，不输出预览。
请修复报错后重试。普通 `classify` 和 `--dry-run` 仍会发出警告，并继续处理
已加载的技能。

选择默认视图中的技能时，可使用 `skillfs-mount` 技能附带的
`skill_usage_from_session_logs.py` 分析 OpenClaw 日志。当前源码中的脚本会统计
`cat skills/triage/SKILL.md` 等 shell 命令中的技能引用，以及通过原生 `read`
读取 `skills/<name>/SKILL.md` 的请求。脚本优先使用 `path`，缺少该字段时使用
`file_path`。读取 `docs/soft-skills/communication/SKILL.md` 不计入技能调用。
报告按请求估算使用量，即使读取最终失败也会计数。v0.6.1 随附的脚本只检查 shell 命令。

JSON 报告中的 `by_session` 先按代理 ID、再按会话文件名升序排列，均区分大小写。
工作目录汇总优先使用 `openclaw.json` 为该代理配置的目录。
未配置时，汇总显示按文件名顺序找到的第一个有效 `cwd`。
各会话仍保留自身记录的 `cwd`。

使用当前源码中的脚本导出 JSON 时，请用 `--output` 指定独立的报告文件。
脚本会覆盖已有报告，但会拒绝覆盖 `openclaw.json`、会话日志及其链接，
即使日志在扫描期间发生轮转，其硬链接也受保护。若提示输出文件与输入冲突，
请更换输出文件后重试。

对于 copilot-shell 聊天日志，`skill_usage_from_chat_logs.py` 按技能调用次数从高到低排列，
次数相同时按名称升序排列，再截取 `--top N`（默认 50）项。
`--all-tools` 增加的工具列表也单独按此规则展示。
如果已发现的聊天日志无法打开或未能完整读取，脚本会向标准错误输出该文件的路径，
仅汇总完整读取的会话并以状态码 1 退出。没有完整读取的会话时，不输出统计结果。

## Views 与 Discovery

source 目录下的 `skillfs-views.toml` 控制可见性：

```toml
[[view]]
name = "major"
default = true
description = "Core skills shown directly in /skills"
skills = ["github", "notion", "slack"]

[[view]]
name = "other"
default = false
description = "Additional skills accessible through skill-discover"
skills = ["apple-notes", "blogwatcher"]
```

顶层只允许使用 `view`。每个 `[[view]]` 只接受 `name`、`default`、
`description` 和 `skills`。遇到未知字段时，`skillfs mount` 会失败。
请先更正或删除该字段，再挂载源目录。

default view 会直接出现在挂载后的 skill 视图中。Secondary views 由虚拟
`skill-discover` skill 列出，其 `SKILL.md` 包含 skill 名称和 source path。
启用安全激活后，`skill-discover/SKILL.md` 只列出激活后可读取的 skill，
并显示其已批准版本的描述。Secondary view 中的 `source_path` 默认指向可读取的
SkillFS 挂载视图。

Hermes 布局使用 Skill 目录名配置视图。例如，`apple/notes/SKILL.md` 对应的名称是
`notes`。目录列表会隐藏只属于次级视图的 Skill，同时保留分类目录。
虚拟的 `skill-discover` 在 `--skill-discover-root` 下保留分类路径。
Hermes 将顶层目录 `skill-discover` 留给自动生成的 `SKILL.md`。
如果源目录中有同名分类，发现列表会忽略其中的 Skill，挂载点也无法直接读取该分类的内容。
请在源目录中重命名该分类并重新挂载，即可访问其中的 Skill。
普通调用者在目录列表中看不到保留目录 `.skill-meta`。
直接对该目录执行 `stat` 会返回 `ENOENT`，Skill 根目录下的同名目录也遵循这一规则。

未分配到任何 view 的 skill 会纳入内存中的有效 default view。挂载不改写
`skillfs-views.toml`；需要持久化分配时显式编辑配置，修改视图配置后重挂载生效。

## 读写语义

| 操作 | 行为 |
| --- | --- |
| `readdir` | 由 views 和 runtime activation state 控制 |
| 读取 `SKILL.md` | 默认返回编译后的内容，所有转换均关闭时返回原文。daemon 只读取所选 source 或快照下的普通 manifest，写入或重命名后刷新发现信息时也遵循这一规则。 |
| 读取普通文件 | 透传到底层物理 source 树 |
| 写入 `SKILL.md` | 写透传，并重新解析 store |
| 写入普通文件 | 写透传，不改变 skill 元数据 |
| rename skill 目录 | 目录名是权威 key |
| 读取或创建符号链接 | 目标必须是相对路径。开头的 `..` 可以回到同一 skill 的上级目录。具名路径分量也可能是链接，因此后续出现 `..` 时会被拒绝。已有符号链接同样适用。 |
| 创建硬链接 | 仅限同一 skill 中的普通文件 |
| `user.*` xattr | 普通路径上保守透传 |

在 flat 布局中，创建或重命名 Skill 目录时，请勿以点号开头。
SkillFS 扫描时会跳过以点号开头的目录，因此会拒绝这类名称。已配置的安装暂存目录除外。
Skill 内部的普通文件和目录仍可用点号开头。

安装器的暂存目录和待安装目录都必须是真实目录。通过挂载点读取文件或列出暂存目录时，daemon 从配置的 source 逐级打开目录，途中不跟随符号链接。发现分类时，`_category.yaml` 必须是普通文件，元数据不可用则沿用目录名。

In-place authoring 支持新建 skill 目录。刚创建但尚未写入 manifest 的目录不会暴露
phantom `SKILL.md`；写入 `SKILL.md` 后，SkillFS 会重新解析并暴露编译后的视图。
Pending 或 direct-final install 可以保留普通顶层 skill 目录的 mode、timestamp 和
ownership 等元数据。`.skill-meta/**` 仍只允许 trusted metadata path 访问。

无安全集成时，skill 默认读取 live source 树。启用 security activation 后，
可见性受 active mapping 限制：

- current：读取 live source 树，例如旧 decision-command resolve 路径产生的状态；
- fallback：读取 `.skill-meta` 下的可信 snapshot；
- hidden：对普通调用方隐藏 skill。

Activation file mode 下，Activation JSON 表达 fallback 和 hidden 两种状态，不写
current/live 状态。如果该模式下某个 skill 没有 activation JSON 或 activation
xattr，SkillFS 会按 fail-safe 默认值将其视为 hidden。

### 权限判定来源

可见性决定读**哪一份**内容，权限决定**能不能**读写。自 0.4.0 起两者的判定来源是分开的：

| 操作 | 权限来源 |
| --- | --- |
| Agent 可见的读取 | 当前激活目标的权限，即 fallback 时用 snapshot 自身的权限 |
| 写入 | live source 的权限 |

因此一个 skill 可能 snapshot 可读、live source 不可写。升级到 0.4.0 前若依赖读取跟随
live source 权限，需要复核 snapshot 的权限位。

## 读时转换

在解析出激活目标之后，`SKILL.md` 字节会先经过一条固定顺序的转换流水线，再交给
agent：

1. **directive** stage 执行条件编译（`@if` / `@else` / `@endif` 以及启发式命令
   归一化），**默认开启**；开启时始终第一个执行，输出与旧版本一致。可通过
   `[transforms.directive] enabled = false` 关闭。
2. 可选的 **OS 适配器** stage 第二个执行，且只作用于 `SKILL.md`，在 Ubuntu/Debian
   与 Alinux/Anolis 约定之间改写发行版相关字面量。

uv 可用时，启发式归一化保留 `pip install --user` 和 `pip3 install --user`，因为 uv
不支持 pip 的用户目录安装模式。该选项可以位于包名以及 `2>&1` 等文件描述符
重定向之前或之后。普通 pip 安装仍可改写成 `uv pip install`，包括相邻的 shell
命令、列表或散文中的行内代码，以及后接括号说明的命令。每个行内代码片段单独
检查。指定解释器的 `python -m pip` 调用保持不变。未结束的参数、续行和命令
替换也会保留原始 pip 调用。例如，SkillFS 会保留 `echo $(pip install requests)`
和 `pip install $(cat reqs)`。

挂载启动时的环境快照中存在 `PIP_USER`，或同一行调用前的文本引用了该变量时，
也会保留 pip，包括 `PIP_USER=1 pip install requests` 和
`export PIP_USER=1; pip install requests`。此检查采用保守策略：空值、假值、
覆盖赋值或 `unset` 后仍保留 pip，不求解 shell 状态。更改挂载进程的环境后需重新
挂载；文档前面行中的赋值不在此检查范围内。

已知 pip 专属选项 `--root`、`--report`、`--platform`、`--implementation`、
`--abi` 和 `--upgrade-strategy` 也会保留 pip，同时支持 `--option value` 和
`--option=value` 写法。例如，`pip install --root=/tmp/rootz requests` 保持不变。
`uv pip install` 不接受的 pip 选项同样保留 pip：`-I`/`--ignore-installed`、
`--no-warn-script-location`、`--no-warn-conflicts`、`--root-user-action`、
`--prefer-binary`、`--progress-bar`、`--timeout`、`--retries`、`--resume-retries`、
`--proxy`、`--client-cert`、`--exists-action`、`--no-input`、`--src`、`--no-clean`、
`--log`、`--global-option`、`--use-pep517`、`--check-build-dependencies`、
`--require-virtualenv`、`--no-python-version-warning`、`--use-feature`、
`--use-deprecated` 和 `--debug`。
这些选项按每次调用的参数范围检查，相邻命令中的普通安装仍可使用 uv。

Python 可以一次创建多个环境。由于 `uv venv` 只接受一个目标目录，SkillFS 会保留
`python3 -m venv build test`。每条命令单独判断。例如
`python -m venv --prompt 'CI job' .venv` 只有一个目录，仍可使用 uv。
改写后的 `python -m venv` 和 `virtualenv` 使用 `uv venv --allow-existing`，重复执行
安装步骤时与 Python 一样保留已有环境；直接用 `uv venv` 会按 uv 版本替换环境或报错。
带 `--clear` 的调用保留 `uv venv --clear`，因为 0.8.0 之前的 uv 在带
`--allow-existing` 时会忽略 `--clear`。

启发式归一化选择 Yarn 时，仅把不带参数的 `npm install` 改写成 `yarn install`。
带包名、选项或重定向的安装命令保持原样：Yarn 使用 `add` 添加依赖，并不支持所有 npm
选项。例如，`npm install lodash` 保持不变；如果技能要求使用 Yarn，请直接写出对应命令。

`npm run` 和 `npm test` 使用 `--` 转发参数时，SkillFS 会保留 npm。例如，
`npm run build -- --mode local` 会把 `--mode local` 传给构建脚本。
换成 pnpm 或新版 Yarn 后，脚本可能多收到一个 `--`，导致选项解析器忽略指定的模式。
脚本名后带选项时（如 `npm run lint --if-present`）也保留 npm：npm 把它当作自身设置，
pnpm 和 Yarn 会把它传给脚本。
同一行的其他命令仍会单独判断。

两个 stage 都是可选的：可以两者都开、仅 directive（默认）、仅适配器（关闭
directive），或两者都关闭——空流水线原样返回选中的字节。初始化诊断会报告实际
启用的 stage 列表。

| Directive | OS adapter | Agent 可见的 `SKILL.md` |
| --- | --- | --- |
| 开启（默认） | 关闭（默认） | 旧版 compiler 输出 |
| 开启 | 开启 | compiler 输出，再执行 OS 适配 |
| 关闭 | 开启 | 对选中的原始字节执行 OS 适配 |
| 关闭 | 关闭 | 选中的原始字节 |

流水线只影响 agent 读到的字节。源文件、可信 snapshot、激活元数据与规则文件都不会
被修改。Hidden 技能保持隐藏且不进入流水线；fallback 读取只转换可信 snapshot，绝不
回退到 live source。flat `<skill>/SKILL.md` 与 Hermes
`<category>/<skill>/SKILL.md` 布局使用相同的流水线与 activation 顺序。snapshot 读取只
解析、读取并转换选中的 snapshot；若 snapshot target 解析/定位失败，或其中的
`SKILL.md` 无法读取，操作会返回错误（虚拟读取边界通常为 `ENOENT`），绝不会重试 live
source。`getattr` 大小、部分读取与完整读取始终基于同一份转换结果。只有 `SKILL.md`
会被适配——其他 Markdown、shell、Python 与配置文件原样透传。

directive stage 在挂载启动时记录命令可用性。Linux 上直接检查 `PATH` 中的
可执行文件，不依赖 `which`，也不会执行被探测的命令。可执行符号链接及相对或
空 `PATH` 项按常规查找位置处理；目录、断链及有效用户无权执行的文件不算可用命令。
未设置 `PATH` 时使用平台默认搜索路径。
固定命令白名单保持不变。更改 `PATH` 或安装命令后需重新挂载；读取技能时不会重新探测环境。

### 关闭 directive stage

directive/compiler stage 默认开启，除非显式关闭：

```toml
[transforms.directive]
enabled = false
```

`[transforms.directive]` 段不存在时保持开启，因此现有配置不受影响。关闭它只影响
compiler stage；OS 适配器仍是独立的 opt-in 项。

### 启用 OS 适配器

OS 适配器默认关闭，通过现有的 `--config <PATH>` TOML 文件配置（不新增 CLI flag）。
启用且未设置 `rules_path` 时使用内置规则目录：

```toml
# /etc/skillfs/skillfs-security.toml
[transforms.directive]
enabled = true

[transforms.os_adapter]
enabled = true
target_os = "alinux" # auto | ubuntu | alinux
# rules_path = "/etc/skillfs/ubuntu-alinux.custom.yaml"
```

```bash
skillfs mount /path/to/skills /mnt/skillfs \
  --config /etc/skillfs/skillfs-security.toml
```

SkillFS **内置一份 311 条规则的 Ubuntu/Alinux 规则目录**，通过仓库资产嵌入二进制，
因此源码构建、RPM 与容器中无需额外文件即可工作，且仍是 opt-in。目录中 257 条为
`auto_apply: always`，54 条为 `auto_apply: never` protection rule；编译后面向 Alinux
有 223 条 active substitution，面向 Ubuntu 有 192 条。高置信度规则会应用；中/低
置信度规则仅用于保护匹配 span。

- `target_os = "auto"` 在挂载启动时读取一次 `/etc/os-release` 的精确 `ID` 选择
  目标：`ubuntu`/`debian` 映射为 Ubuntu，`alinux`/`anolis` 映射为 Alinux。检测是
  fail-closed 的：不参考 `ID_LIKE`，因此 RHEL 系衍生版（Rocky、AlmaLinux、CentOS
  等）不会被静默判定为 Alinux，无法识别的宿主会拒绝挂载。其他发行版请显式设置
  `ubuntu` 或 `alinux`。
- `rules_path` 是可选的外部覆盖。省略即使用内置目录；设置非空路径则改为加载该外部
  只读规则文件。留空会被拒绝，而不会当作默认值。SkillFS 在启动时一次性加载并校验所选
  规则；读时路径只做内存内替换，不解析 YAML、不读取 `/etc/os-release`、不启动进程、
  不访问网络或调用 LLM。
- TOML 控制启用哪些 stage、目标 OS 与规则文件；YAML 规则文件控制单条映射及其资格。
  TOML 不支持逐条启用规则。

### 启用受保护规则和添加自定义规则

规则文件（内置或外部）是顶层 YAML 序列。每条规则声明两侧 OS 的字面量、`direction`
以及必填的 `auto_apply` 标记：

```yaml
- ubuntu: "apt-get install -y "
  alinux: "dnf install -y "
  direction: bidirectional          # bidirectional | ubuntu_to_alinux_only | alinux_to_ubuntu_only
  match: literal                    # literal | token —— 可选，默认 literal
  auto_apply: always                # always | never —— 必填
```

`rules_path` 是**完整替换**，不是 overlay。若要保留全部内置映射，只定制选中的条目，
请从源码 checkout 复制仓库资产：

```bash
cp src/skillfs/crates/skillfs-core/assets/ubuntu-alinux.yaml \
  /etc/skillfs/ubuntu-alinux.custom.yaml
```

然后在 TOML 配置中设置
`rules_path = "/etc/skillfs/ubuntu-alinux.custom.yaml"`。使用绝对路径可避免依赖挂载
进程的工作目录。

若要按本地策略启用一条受保护的中/低置信度规则，请在复制的规则文件中修改其
`auto_apply` 值。例如：

```yaml
- ubuntu: "ufw"
  alinux: "firewalld"
  direction: ubuntu_to_alinux_only
  auto_apply: always
  confidence: low
  notes: "enabled by local policy"
```

追加字段完整的条目即可定义本地映射：

```yaml
- ubuntu: "acme-agent-dev"
  alinux: "acme-agent-devel"
  direction: bidirectional
  auto_apply: always
  confidence: high
  notes: "local package mapping"
```

`ubuntu`、`alinux`、`direction` 和 `auto_apply` 是必填字段；`match` 是可选字段；
`confidence` 与 `notes` 是不影响行为的可选注解。外部文件还必须保留所有仍需使用的
内置规则：SkillFS 不会将其与嵌入目录合并。规则只在挂载启动时加载一次，修改后需要
重新挂载。当前没有 catalog overlay、hot reload、逐条规则 id 或 export 命令。

- `auto_apply` 在每条规则上都是必填的（外部覆盖文件同样如此）；只有
  `auto_apply: always` 的规则会被应用，且仅在目标允许的方向上生效。缺少
  `auto_apply` 的规则文件会被拒绝，并给出指明出错规则序号的错误信息。
- `confidence` 与 `notes` 作为注解被接受，但不影响行为——资格完全由 `auto_apply`
  决定。
- `match` 默认 `literal`，所以既有规则文件继续按子串匹配。`match: token` 会在两个
  方向上检查 source 字母数字边缘的 ASCII 字母数字边界：`cron` 可在 EOF、空白、
  换行或标点前匹配，但不会命中 `micron`、`crontab`、`cronutils` 或 `cron2` 的内部。
- 替换是单遍非级联扫描：每个位置优先匹配最长的模式，因此重叠模式不会连锁改写，
  且与文件顺序无关。
- 不生效的模式（`auto_apply: never`、identity、方向不允许）仍会参与匹配并原样输出，
  保护整个 span，使更短的可用规则无法改写其内部。protection 按 `(source, match)`
  去重：substitution 只移除相同 source 和 mode 的 protection。不同 mode 可以共存；
  只有 substitution 自身的 mode 命中当前输入时才优先，否则命中的 protection 仍会
  保留整个 span。
- 多对一的正向映射必须显式解决反向歧义：将一条标为 `bidirectional`（规范反向），
  其余标为 `ubuntu_to_alinux_only`。无论 `target_os` 取何值，SkillFS 都会在启动时
  检查两个方向的有效映射。每个方向上，同一源模式只能有一条有效映射。

启用后，缺失或不可读的外部 `rules_path`、留空的 `rules_path`、YAML 格式错误、缺失或
非法的 `direction`/`auto_apply` 值、非法的 `match` 值、重复或冲突的模式，或
`target_os = "auto"` 无法识别宿主，都会在挂载开始前以可执行的错误信息拒绝挂载。

## 安全集成

### Activation File Mode

当外部 daemon 接收 SkillFS mutation event、扫描 source 树并写入 activation 元数据
时，使用 activation file mode：

```bash
skillfs mount /path/to/skills /mnt/skillfs \
  --foreground \
  --security \
  --activation-mode file \
  --notify-socket "$XDG_RUNTIME_DIR/agent-sec-core/daemon.sock" \
  --activation-events-log /var/log/skillfs/activation-events.jsonl \
  --activation-reload-mode poll
```

流程：

```text
Agent 或 installer 通过 SkillFS 写入
  -> SkillFS 发送 notify event
  -> Skill Ledger 扫描并写 activation state
  -> SkillFS reload activation state
  -> skill 变为 live、fallback 或 hidden
```

在 `.skill-meta/activation.json` 中，将快照的 `target` 设为
`.skill-meta/versions/<version>.snapshot`。如果路径包含 `.` 或 `..` 分量、连续的斜杠
或末尾的斜杠，SkillFS 会隐藏该技能。

`--activation-reload-mode poll` 需要 `--notify-socket` 或
`--activation-events-log`，因为 SkillFS 需要触发源来启动 polling。

在 poll 模式下，监视器检测到 `.skill-meta/activation.json` 被移除时，如果没有有效的
activation 扩展属性提供目标，SkillFS 会隐藏该技能并发出 `activation_invalid_hidden`
事件。恢复有效的快照目标后，技能会重新可见，无需重新挂载。已打开的文件句柄仍指向原快照。

`--notify-socket` 指向的是**外部 daemon 监听的** socket，而不是 SkillFS 自己创建的
socket。与 Skill Ledger 联合部署时，它就是 agent-sec-core daemon 的 endpoint，默认为
`$XDG_RUNTIME_DIR/agent-sec-core/daemon.sock`，可用 `AGENT_SEC_DAEMON_SOCKET` 覆盖。
注意 notify 投递失败只记 warning，不会中断 FUSE 服务，因此指向错误路径的表现是 skill
一直停留在 hidden 而没有明显报错。

对于 in-place activation 和 notify mount，需要设置 `--ledger-backing-root`，给
daemon 一个可见的 backing source path，并启用 authenticated resolver。Notify v2
只携带 canonical identity，因此缺少 authenticated control-peer 配置的 in-place
notify 配置会在启动阶段被拒绝。out-of-place notify mount 如果显式配置
`--ledger-backing-root`，同样必须启用 resolver：

```bash
skillfs mount /path/to/skills /path/to/skills \
  --security-mode \
  --security \
  --activation-mode file \
  --notify-socket "$XDG_RUNTIME_DIR/agent-sec-core/daemon.sock" \
  --trusted-peer-exe /usr/bin/python3.11 \
  --ledger-backing-root /run/user/$UID/skillfs-ledger/source
```

当 daemon 使用 `PrivateTmp=true` 运行时，避免把集成路径放在 `/tmp` 或
`/var/tmp`；这些路径对 daemon 不可见，并会被启动校验拒绝。

### Control Socket

可信 control socket 是生产环境推荐的 activation 写入路径，也承载只读的
resolver 查询：

```bash
skillfs mount /path/to/skills /mnt/skillfs \
  --security \
  --activation-mode file \
  --control-socket /run/skillfs/control.sock \
  --trusted-peer-exe /usr/bin/python3.11
```

该 socket 要求 `--security --activation-mode file`，与 `--decision-command` 互斥，
并且必须恰好配置一种 peer authentication mode。宿主机模式使用 Linux peer
credential 和 executable identity。

packaged AgentSecCore daemon 使用 `sys.executable` 启动 Skill Ledger worker，该路径
解析为 `/usr/bin/python3.11`；worker 并不是 `/usr/bin/skill-ledger` executable。
使用自定义 virtual environment 时，请用启动 daemon 的同一个 interpreter 执行以下
命令，并配置它输出的真实路径：

```bash
/path/to/ledger/python -c 'import os, sys; print(os.path.realpath(sys.executable))'
```

这个 M1 executable gate 信任的是 Python interpreter，而不是某个特定 module。请让
SkillFS 与 Ledger worker 运行在相同 UID/security domain，并注意同一 UID 下使用相同
interpreter 的其他进程也会通过 executable identity 校验。

#### Endpoint 与优先级

control plane 是 opt-in 且需认证的。endpoint 按优先级解析：

1. CLI `--control-socket <PATH>`
2. 配置文件 `[control_socket].path`
3. 默认的每用户 endpoint `/run/user/<uid>/skillfs/control.sock`

请为控制套接字指定专用目录。绑定前，SkillFS 以 `0700` 权限创建缺失的目录。
如果父目录已存在，SkillFS 会检查属主，并将权限设为 `0700`。卸载后该权限仍然生效。
如果父目录属于其他用户，或 SkillFS 无法保护该目录，启动会失败。套接字权限为 `0600`。

executable peer 未给显式 path 时使用默认 endpoint；HMAC mode 要求显式 path。仅给
显式 path 而未配置 peer mode 为配置错误；两者都没有则 control plane 保持关闭。默认
endpoint 绝不 fallback 到 `/tmp` 或 `/var/tmp`——若 `/run/user/<uid>` 不可用，启动会返回明确且可操作的
错误，此时必须显式传入 `--control-socket`。第二个实例绝不会 unlink 处于活跃状态
的 endpoint；只有确认属于 SkillFS 且为 stale 的 socket 才会被回收。

无需 `register`、`mountId` 或 `generation` 握手——endpoint 按 UID 稳定，resolver
可直接查询。

#### 容器 HMAC profile

可信 peer 运行在独立 PID 或 mount namespace 时，SkillFS 侧可以使用 HMAC
profile。两个进程必须从只挂载给可信容器的私有文件读取同一个 secret：

```bash
skillfs mount /var/lib/skillfs/source /var/lib/skillfs/shared/mount \
  --foreground --allow-other \
  --security --activation-mode file \
  --notify-socket /run/anolisa/peer/notify.sock \
  --notify-auth-key-file /run/anolisa/auth/skillfs.key \
  --control-socket /run/anolisa/skillfs/control.sock \
  --trusted-peer-key-file /run/anolisa/auth/skillfs.key
```

Secret file 必须是绝对路径、nonblocking、no-follow 的普通文件，由 effective user
所有，不给 group 或 other 任何权限，并包含 32–4096 个 raw bytes。FIFO 等非普通
文件会立即导致启动失败，不会阻塞。HMAC mode 不会 fallback 到 executable 或
plain authentication。双向认证后，session-bound tag 会在双方解释 raw business
request/response 前验证其完整性。Authenticated notify 要求 daemon socket 由
SkillFS 的 effective UID 所有，不给 group 或 other 任何权限，并直接位于 owner
匹配且不给 group 或 other 任何权限的目录下，目录推荐使用 `0700`。兼容的
agent-sec-core listener 会以 `0600` 创建该 endpoint；SkillFS 每次连接前都会检查
这些属性。因此首版 profile 要求 SkillFS 与 agent-sec-core 使用相同的 effective
UID。Runtime socket volume 只能以 read-write 方式挂载到可信容器；负向测试中的
workload 可以只读挂载，但不能替换 socket entry。
resolver 仍返回 `transport: shared_path`，因此
SkillFS 和 resolver peer 必须在同一个绝对路径看到物理 source。不要把 source 或
Secret 挂载到 workload 容器。

本仓库改动只实现 SkillFS server/client surface，不配置或实现 agent-sec-core。
Peer-side 行为是
[容器 Peer 认证](../../../../src/skillfs/docs/design/container-peer-authentication_zh.md)
中的拟议合同，仍需 sec-core maintainer 确认。在其后续实现合入前，应使用独立
probe 和
[单方面验证计划](../../../../src/skillfs/docs/testing/container-peer-authentication-unilateral-validation_zh.md)，
不能把 sec-core 联动描述为已经可用。

支持的 JSONL 请求示例：

```json
{"schemaVersion":"1","method":"ping"}
{"schemaVersion":"1","method":"status"}
{"schemaVersion":"1","method":"meta.writeActivation","skillName":"demo-weather","activation":{"schemaVersion":1,"target":null}}
{"schemaVersion":"1","method":"meta.setActivationXattr","skillName":"demo-weather","activation":{"schemaVersion":1,"target":null}}
{"schemaVersion":"1","method":"skill.resolveLiveSource","canonicalSkillDir":"/path/to/skills/apple/apple-notes"}
```

#### `skill.resolveLiveSource`

只读查询，将 canonical Skill 目录映射到其物理 live/backing source。业务参数只有
`canonicalSkillDir`，结果分三态：

- **`managed=true`**——路径位于受管 canonical root 内且对应有效 live Skill 目录。
  响应包含推导出的 `skillId`、`relativeSkillDir`、物理 `liveSkillDir`、live 目录的
  `identity`（`device`、`inode`）以及 `transport`（`shared_path`）。查询是只读的：
  不触发 scan、manifest、policy decide 或 activation write。
- **`managed=false`**——请求格式合法且 `canonicalSkillDir` 是位于受管 root 之外的
  合法绝对路径（`reason: not_managed`）。这是正常成功响应，调用方可直接管理该目录。
- **structured error**——非绝对或非规范路径（包括重复或末尾 `/`）、非法 `..` 段、
  symlink/path 逃逸、管理/保留目录、Skill 目录不存在、布局无效/缺少 `SKILL.md`、
  live source 不可安全访问，或 peer 认证失败。这些绝不会伪装成 `managed=false`。

skillId 由 canonical 相对路径推导，因此 flat（`my-skill`）和 Hermes nested
（`apple/apple-notes`）布局都会解析为完整 id。S1 只实现单 source runtime；该 endpoint
在未来多 canonical root 场景下仍共享。

> 说明：`skill.resolveLiveSource`（SkillFS S1）是只读 resolver。notify v2 与删除态
> 语义不属于 S1。

#### Notify v2

`skill_ledger.skillfs_notify_change` 使用 schema version 2。业务 payload 只包含
`canonicalSkillDir`、完整 `skillId`、`eventKind` 和相对 `paths`。Flat id 保持完整
（`weather`），Hermes id 保留两个分量（`category/weather`）。SkillFS 会排序、去重
paths；空数组表示需要重新扫描整个 Skill，也用于超过路径数量上限的情况。

canonical 目录由不跟随 source-root symlink 的绝对、词法规范化 source identity
推导。物理 live/backing root 只供 activation 和 S1 resolver 使用，因此通知不会暴露
backing 路径。daemon 必须直接接受 v2，并返回 `schemaVersion=2` 与
`accepted=true`；不提供 v1 fallback 或协商。

### Trusted Mount-path Writer

`--trusted-writer-exe <PATH>` 是 mount path 可信写入兼容门禁。新生产集成优先使用
control socket。

`--trusted-writer <NAME>` 已废弃，仅匹配 Linux 进程 `comm` 名称。兼容条件允许时，
应使用 executable identity。

### Decision-command Mode

`--security --decision-command <COMMAND>` 是旧的兼容路径。SkillFS 调用外部命令执行
scan 和 resolve 决策。
使用 `--decision-command` 或在安全配置的 `[decision]` 节中设置 `command` 时，
必须同时指定 `--security`，否则挂载会在启动时失败。

Decision-command mode 与 activation file mode、`--notify-socket`、
`--activation-events-log`、`--ledger-backing-root` 和 `--control-socket` 互斥。

对分类 source 原位挂载时（`SOURCE` 和 `MOUNTPOINT` 指向同一目录），
SkillFS 会在启动时拒绝 `--decision-command`。原位挂载后，刷新子进程访问的是扁平 FUSE 视图，无法读取 `<source>/<category>/<skill>`。
请使用独立挂载点，或在原位挂载时使用 `--activation-mode file --ledger-backing-root`。

## Install 协议

SkillFS 支持面向 installer 的生命周期路径：

- staging roots 可从普通 listing 隐藏，但精确 staging 路径仍可写；
- direct-to-final install 可在 activation 出现前保持 hidden；
- `/.skillfs-inbox/<skill>/...` 是 hidden 或 new skill 的 install/repair 入口；
  写入会落到 source tree，并可触发外部安全流程；
- quiet-timeout notification 可在配置的 quiet window 后聚合 install mutation；
- post-publish grace 可允许发布后有界的 installer 元数据写入；
- fallback skill 的 post-publish grace 路径会路由到 live source，便于 installer
  在 publish 后完成元数据更新。

这些行为通过 SkillFS TOML config 配置，并需要 `--notify-socket` 或
`--activation-events-log` 等 notify source。

## 可观测性

### Audit 和 Activation Logs

`--audit-log <PATH>` 写 filesystem audit events JSONL。
`--activation-events-log <PATH>` 写 daemon-driven activation 流程中的 activation
protocol events JSONL。这两个选项填写实际日志文件的路径。若最后一级文件名是
符号链接，日志写入器会拒绝打开，挂载启动失败。全局选项 `--log-file` 指定的
进程日志也要求直接填写文件名。

如果日志文件有多个硬链接，使用 `--audit-log`、`--activation-events-log` 或
`--events-log` 时挂载启动失败。使用 `--log-file` 时，SkillFS 会报告错误并将
进程日志写入 stderr。请为每种日志指定独立的新文件。

请为 `--audit-log`、`--activation-events-log`、`--events-log`、`--log-file` 和
`--pid-file` 使用普通文件。如果指定命名管道，即使已有读端连接，`skillfs mount`
也会以状态码 1 退出。如果打开进程日志时发生其他错误，CLI 会报告错误并继续将日志写入 stderr。
SkillFS 会拒绝 `--audit-log /dev/null`。如需停用审计日志，请省略 `--audit-log`，
并移除安全配置中的 `audit.log_path`。

日志写入器会保持文件打开。
通过重命名轮转日志后，重启相应进程或重新挂载，
使其打开新的日志文件。收集进程日志也可以省略 `--log-file`，直接采集 stderr。

启用 OS adapter 后，成功以只读方式打开 flat 或 Hermes 虚拟 `SKILL.md` 时，Open audit
event 的 `detail` 会包含 content-free adapter context：
`transform=os_adapter target_os=<target> rule_digest=<sha256>`。其中只记录启用的 stage、
目标 OS 与规则文件 digest，绝不记录 source content、转换后 content、diff 或规则字面量。
成功的逐 syscall Read event 仍不输出，避免高频 audit flooding。

### SLS Ops 和 Runtime Metrics

SkillFS 会 best-effort 写 SLS records 到：

```text
/var/log/anolisa/sls/ops/skillfs.jsonl
```

该文件由部署侧/SLS 组件拥有并预创建。SkillFS 只在文件存在时追加写入；不会创建该文件
或父目录，写入失败也不会改变 CLI 或 FUSE 行为。ops 日志应直接指定实际文件，
通过 `SKILLFS_SLS_OPS_PATH` 设置路径时也遵循此规则。文件名是符号链接时会跳过写入。
轮转时重命名旧文件，并在原路径创建新的普通文件。下一条 ops 或 runtime metric
记录会重新打开该路径。

以下 CLI 命令会追加 ops records：`mount`、`list`、`validate` 和 `classify`。mount
存活期间，runtime metric record 使用 `record_type = "runtime_metric"`，覆盖 mount
lifecycle、view pruning、skill hits 和 security policy outcomes。兼容旧消费者的
mount-session summary 仍共享同一个文件。

## 常用参数

| 参数 | 作用 |
| --- | --- |
| `--foreground` | 前台运行 |
| `--managed` | 启动 detached supervised mount |
| `--security-mode` | 要求 source 和 mountpoint 是同一路径 |
| `--skill-layout <MODE>` | `auto`（默认，按 source-root marker 探测 Hermes）、`flat` 或 `hermes`；`hermes` 与 `--decision-command` 互斥 |
| `--security` | 启用安全集成 |
| `--activation-mode file` | 消费 activation JSON/xattr 状态 |
| `--activation-reload-mode poll` | notify trigger 后 poll activation |
| `--notify-socket <PATH>` | 向外部 daemon 发送 mutation event |
| `--notify-auth-key-file <PATH>` | 使用 owner-only 共享 key file 双向认证 notify 连接 |
| `--activation-events-log <PATH>` | 写 activation protocol events JSONL |
| `--audit-log <PATH>` | 写 filesystem audit events JSONL |
| `--audit-queue-capacity <N>` | 将审计队列长度设为 1–65536 条事件。设为 `0` 时使用默认值 1024。仅 `--audit-log` 使用此队列。 |
| `--events-log <PATH>` | 写旧 decision 流程的 security decision events JSONL，仅配合 `--security --decision-command` 生效 |
| `--control-socket <PATH>` | 覆盖 control socket endpoint（executable mode 默认 `/run/user/<uid>/skillfs/control.sock`） |
| `--trusted-peer-exe <PATH>` | 固定可信 control socket peer（未给 path 时在默认 endpoint 启用 control plane） |
| `--trusted-peer-key-file <PATH>` | 启用双向认证的容器 peer mode；要求显式 control socket，并与 `--trusted-peer-exe` 互斥 |
| `--trusted-peer-uid <UID>` | 额外约束 control socket peer 的 UID（取自 `SO_PEERCRED`） |
| `--trusted-peer-gid <GID>` | 额外约束 control socket peer 的 GID（取自 `SO_PEERCRED`） |
| `--trusted-writer-exe <PATH>` | 固定可信 mount-path writer |
| `--ledger-backing-root <PATH>` | 提供 daemon 可见的 source view |
| `--decision-command <CMD>` | 使用旧 external decision 模式。必须同时指定 `--security`。 |
| `--pid-file <PATH>` | 将进程 ID 写入普通文件。如果路径的最后一级是符号链接，挂载启动失败。 |
| `--allow-other` | 允许其他用户访问 FUSE mount |
| `--read-only` | FUSE 挂载以 `EROFS` 拒绝修改；独立的物理源目录仍可由其所有者写入 |
| `--config <PATH>` | 加载 SkillFS TOML 配置 |
| `-v`, `--verbose` | 启用 debug logging |
| `--log-file <PATH>` | 将日志写入文件 |

## 排障

**新安装的 skill 不可见。**
启用 security activation 后，新 skill 可能保持 hidden，直到 ledger 写入 activation
state。检查 notify 投递和 activation reload events。

**Fallback 读到旧版本。**
这是预期行为。Fallback 读取 `.skill-meta` 下的可信 snapshot，而不是 live source。

**看不到 `.skill-meta`。**
普通调用方看不到该目录是预期行为。可信 peer 可以通过配置的 trusted path 访问元数据。

**日志里出现 notify socket 失败。**
Notify 失败只是 warning，不会停止 FUSE 服务，但外部 daemon 可能收不到 mutation
event，直到 socket 修复。

**In-place activation 启动失败。**
检查是否设置了 `--ledger-backing-root`，以及该路径对 daemon 可见。使用
`PrivateTmp=true` 的服务不要使用 `/tmp` 或 `/var/tmp`。

**Managed mount 在 launcher 重启后仍然存在。**
这是预期行为。使用 `skillfs stop <MOUNTPOINT>` 停止。

## 更多参考

- [SkillFS README](../../../../src/skillfs/README_zh.md)
- [External decision protocol](../../../../src/skillfs/docs/security/external-decision-protocol.md)
- [Runtime activation plan](../../../../src/skillfs/docs/security/runtime-activation-implementation-plan.md)
- [FUSE crate layout](../../../../src/skillfs/docs/architecture/fuse-crate-layout.md)
