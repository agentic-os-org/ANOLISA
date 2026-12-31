# anolisa CLI

`anolisa` CLI 是 ANOLISA 组件的统一生命周期入口。它负责解析组件来源、
维护按 scope 隔离的安装记录、将 RPM transaction 委托给 native package
manager，并诊断或修复状态漂移。

---

## 安装

### 方式 A：安装脚本（推荐）

```bash
curl -fsSL https://get.agentic-os.sh | bash
```

### 方式 B：YUM（Alinux）

```bash
sudo yum install anolisa
```

验证安装：

```bash
anolisa --version
```

---

## Scope 与可见性

`--install-mode user` 写入当前用户目录，`--install-mode system` 写入
system state，通常需要 root。未指定时，root 默认使用 system mode，普通
用户默认使用 user mode。

只读命令使用 user-plus-system 视图。因此普通用户可以看到和诊断 system
安装，adapter discovery 也可以使用其发布的 contract。修改命令仍然只写入
显式选择的 scope；同一组件的 user 安装和 system 安装可以共存。

---

## 命令

### install

通过配置的 raw 或 RPM backend 安装单个组件，或规划 index 中的全部组件：

```bash
anolisa --install-mode user install <component>
sudo anolisa --install-mode system install <component>
anolisa install --all
```

另一个 scope 中已有安装，不会让当前 scope 变成“already installed”。已有
记录的重装或变更由 lifecycle planner 处理，不会被静默覆盖。

raw 安装的 `--version <version>` 要求精确匹配已发布版本。指定版本不可用时，
命令返回 `INVALID_ARGUMENT`（退出码 2），并在存在可安装版本时列出适合当前
目标的版本。列表按降序排列：所有匹配版本都是合法 SemVer 时使用 SemVer
顺序，否则整个列表使用字典序。`--json` 保留标准错误 envelope。

RPM 安装支持 Yum 3 和 DNF 4。ANOLISA 优先使用 yum，不存在时使用 dnf。
安装前可使用 `sudo` 检查依赖和冲突：

```bash
sudo anolisa --install-mode system --dry-run install cosh-ng --backend rpm
```

此检查不会安装或更改软件包。请先解决报告的冲突再重试；检查通过不保证
后续安装一定成功。指定版本与系统版本锁等限制冲突时，命令会失败，不会
替换为其他版本。

如果 ANOLISA 无法识别系统包管理器，请按提示手工安装缺失依赖后重试。

自行管理依赖的 raw 安装可使用 `--no-deps`：

```bash
anolisa install tokenless --backend raw --no-deps
anolisa install --all --backend raw --no-deps
anolisa --dry-run install tokenless --backend raw --no-deps
```

此参数在 user 和 system 模式下均跳过 ANOLISA 的运行依赖解析、检查（包括
声明的平台要求）、自动安装和复验，仅作用于本次 install。制品校验、安装
契约及冲突检查、hooks 和服务设置仍会执行；使用组件前需自行确保所需依赖
可用。不传此参数时，依赖处理保持不变。RPM 不支持 `--no-deps`，包括由配置
或已有安装记录选中 RPM 的情况，都会明确报错。

实际安装成功后，stderr 会输出：

> Runtime dependency checks and installation were skipped (--no-deps). Ensure required dependencies are available before use.

即运行依赖检查和安装已跳过，使用前需确保依赖可用。`--quiet` 可隐藏此提醒，
`--json` 的 stdout 仍保持 JSON 格式。批量安装只要至少一个组件安装成功，就在
结果末尾提醒一次，部分成功时也如此。安装失败、已安装而无需操作及 dry-run
均不输出此提醒。提醒不改变退出码。使用 `--no-deps` 时，dry-run 计划也会省略
运行依赖补装步骤。

### uninstall

从所选 scope 移除一个安装：

```bash
anolisa uninstall <component>
anolisa uninstall <component> --purge
sudo anolisa --install-mode system uninstall <component> --remove-system-package
```

ANOLISA-owned 文件和 managed RPM package 由各自的 owner backend 移除。
adopted 或 observed system RPM 默认保留；只有确实要移除 native package 时
才使用 `--remove-system-package`。

### update

更新一个组件、全部已记录组件、CLI 本身，或运行只读 RPM 更新检查：

```bash
anolisa update <component>
anolisa update all
anolisa update self
anolisa update --check
```

在 RPM 系统上，运行 `anolisa --install-mode system update --check --motd`
可查看简短的登录提示。软件包有更新或 ANOLISA 需要同步 RPM 记录时，命令会显示提示。
仅缺少默认组件时，命令保持静默。运行 `anolisa --install-mode system update --check`
可查看缺少的组件和检查错误。若登录检查指定了 `--target` 或 `--prefix`，请沿用相同的值。

`update all` 不更新 CLI 本身。delegated 成员会在可行时合并成一次 native
transaction，但每个组件仍保留独立的 recovery journal 和 record。若正在升级曾
运行过 `anolisa system setup` 的 Linux 主机，请按
[安装指南](installation.md#清理旧版-anolisa-system-helper)清理旧版
`anolisa-system-helper.service`。

### list 与 status

查看有效的 user-plus-system 视图：

```bash
anolisa list
anolisa list --installed
anolisa status
anolisa status <component>
```

直接用 `dnf` 更新后，RPM 包仍然装着，但版本或架构可能与 ANOLISA 的安装记录
不同。这些标为 `drifted` 的组件仍会出现在 `anolisa list --installed` 中，并保留
该标记；标为 `missing` 的组件不会出现在此列表中。

user view 中两个 scope 都有同名组件时，user record 为 active，system record
仍作为 shadowed state 可见。system-mode view 只读取 system root，不枚举其他
用户的 state。

所选 scope 的安装状态无法读取时，命令会报错。user view 中可见的 system
状态无法读取时会输出警告，结果可能不完整。状态文件不存在时按空状态处理。

未跟踪的 RPM 观察使用与安装相同的包解析器。index 映射优先于历史包 alias
和 capability：提供 `anolisa-component(cosh)` 的旧 cosh-ng RPM 显示在
cosh-ng 下。`action=install` 表示生命周期操作，
并不代表已检查 native 依赖；请通过 RPM install dry-run 检查这些包能否共存。

### env

`anolisa env` 显示检测到的主机信息。在 Linux 和 macOS 上，每次外部 `uname`
和 Linux `ldd` 探测的超时时间为三秒，每个输出流的上限为 64 KiB。探测超时或超出上限时，
kernel 显示为未知，或使用原有的 Linux libc 默认值。一个命令可能执行多次
检测，因此总耗时可能超过单次探测超时时间。

### doctor

运行只读的 health、dependency、service、state 与 recovery journal 检查：

```bash
anolisa doctor
anolisa doctor <component>
anolisa --dry-run doctor <component>
```

`doctor` 扫描当前 visibility view 中的全部 root：user mode 包含 user root 和
可读的 system root，system mode 只包含 system root。当前调用不能修改某个
system root 时，它会在修复建议中补全
`sudo anolisa --install-mode system`。`--fix` 在当前版本中仍为保留参数；请
显式执行输出的 `fix_plan`。

在 system mode 下，`doctor <component>` 会把绕过 ANOLISA 安装的 RPM 报告为
`observed`，依据的是与 `status` 相同的 rpmdb 事实和 package resolver。
如果检查未发现问题，`doctor` 会建议执行 `adopt` 记录该软件包。

如果旧记录已隔离，即使系统中没有匹配的 RPM，`doctor <component>` 也会报告
`component_quarantined`。执行 `repair` 可根据已安装的软件包或记录中的文件
重建组件记录。如果恢复失败，请先检查诊断信息，再用 `forget` 删除记录。
如果多条同名隔离记录中有组件记录，`doctor` 会优先建议执行 `repair`。
如果同名隔离记录都属于无法重建的旧对象类型，`doctor` 只建议执行 `forget`。

对于 raw 安装，`status` 和 `doctor` 允许修改声明为 `type = "config"` 的文件
内容。文件缺失、不安全路径、意外符号链接、权限或 capability 偏移仍会检查失败；
普通 data 和 executable 文件仍需通过 SHA-256 校验。旧安装记录会从保存的
component manifest 在内存中恢复无歧义的 config 声明。若重叠的目录声明混合了
config 和不可变类型，旧文件因缺少来源映射而继续进行摘要校验。
请先备份编辑过的配置，再重新安装组件以记录准确类型。诊断不会改写状态文件。

### restart

重启所选 scope 安装记录中的 service：

```bash
anolisa --dry-run --install-mode user restart <component>
anolisa --install-mode user restart <component>
anolisa --dry-run --install-mode system restart <component>
sudo anolisa --install-mode system restart <component>
```

`--dry-run` 只列出将要重启的 unit，不会执行 `systemctl daemon-reload`
或 `systemctl restart`。system 模式预览只读已记录状态，不获取排他安装锁，
因此不需要 state root 的写权限。

### upgrade

预览或应用 system/RPM image 升级。raw-managed 组件会报告为 skipped，不会被
迁移到其他 backend：

```bash
anolisa --install-mode system --dry-run upgrade
sudo anolisa --install-mode system upgrade
sudo anolisa --install-mode system upgrade --target <profile>
```

### adopt、repair 与 forget

在不混淆 package ownership 的前提下管理状态：

```bash
sudo anolisa --install-mode system adopt <component>
sudo anolisa --install-mode system repair <component>
anolisa --install-mode user forget <component>
sudo anolisa --install-mode system forget <component>
```

`adopt` 将已有 system RPM 记录为 delegated-adopted，不取得 native removal
authority。`repair` 协调指定 scope 的 record 与 rpmdb 或中断 journal。
`repair` 和 `forget` 优先匹配完整的记录名称，再匹配软件包别名。
`forget` 会删除所选作用域内该名称的全部记录，保留已安装的软件包和文件。
在用户作用域执行 `forget` 无法删除可见的系统记录。如果用 `--prefix`
指定了系统安装目录，权限错误中的重试命令会保留该目录。

有 pending operation 时，即使安装尚未创建安装记录就失败，`forget` 也会
引导先运行 `repair`。repair 会将 journal 与 rpmdb 协调；forget 不能丢弃
可能已经改变系统的 transaction 证据。

### adapter

管理组件 adapter：

```bash
anolisa adapter scan
anolisa adapter enable <component> [framework]
anolisa adapter disable <component> [framework]
anolisa adapter status [component]
```

`anolisa status <component>` 显示组件安装状态及关联的 Adapter。
`anolisa adapter status` 检查已有接入，并在有有效记录时显示启用时间。
通过 AW 运行 sec-core 或 Tokenless 时，两个命令都会提示使用
`aw inspect --config /path/to/aw.yaml --json`，组件索引不可用时也会给出该提示。
请以启动 AW 服务的用户执行查询，沿用相同的 `XDG_RUNTIME_DIR` 设置，并传入启动配置的
绝对路径，以查看 Provider 状态及最近执行记录。详见 [AW 命令参考](../aw/cli-reference.md#aw-inspect)。

对于 OpenClaw 插件，`adapter enable` 默认同意插件声明的能力。ANOLISA 仅在
对应命令的 help 列出 `--accept-capabilities` 时，将该参数添加到安装和激活
命令。可通过以下选项拒绝自动授予同意：

```bash
anolisa adapter enable tokenless openclaw --no-accept-capabilities
anolisa --dry-run adapter enable tokenless openclaw --no-accept-capabilities
```

dry-run 计划中的两条命令均不带同意参数。此选项仅适用于 OpenClaw 插件
adapter；其他框架和仅含 skill 的 adapter 会拒绝它。它不撤销 OpenClaw 中
已经授予的能力，未提供同意参数的宿主仍按自身策略处理。
`ANOLISA_ACCEPT_CAPABILITIES` 或 `AGENT_MEMORY_ACCEPT_CAPABILITIES` 等环境
设置不控制 `adapter enable`；此入口须使用 CLI 选项。

若 OpenClaw 需要新的授权，其拒绝仍作为执行失败报告（`EXECUTION_FAILED`，
退出码 1），adapter 收据会保留，可通过
`anolisa adapter disable tokenless openclaw` 清理。在另行授权前，请审阅宿主
报告的能力要求。Capability consent 不授予 `--allow-unsafe-plugin-install`
权限；同意被拒绝时会单独诊断，不归为插件安全扫描拒绝。

对于 OpenCode，可用以下命令管理已安装的 Tokenless 插件：

```bash
anolisa adapter enable tokenless opencode
anolisa adapter status tokenless
anolisa adapter disable tokenless opencode
```

driver 从 PATH 查找 `opencode`，也可通过 `OPENCODE_BIN` 指定。它将 manifest 中的
`.js` 或 `.ts` 入口注册为 `plugins/<plugin_id>.<扩展名>`，配置目录依次取
`OPENCODE_CONFIG_DIR`、`XDG_CONFIG_HOME/opencode`、`~/.config/opencode`。
自定义目录必须是绝对路径。后续 status 和 disable 应使用相同的目录配置；若配置
发生变化，需恢复原环境后重试清理。本 driver 不管理项目级插件安装或 npm 插件。

enable 会接管指向同一插件源的已有符号链接，包括 Tokenless 独立安装脚本创建的
链接；相对链接展开后必须与记录的源路径一致。目录别名链接会被拒绝，以确保包卸载后
仍能清理。接管后 disable 可以删除该链接。同名文件、目录或指向不同目标的链接会被保留；
清理失败时保留 receipt，解决冲突后可以重试。同路径升级以原子操作替换入口。
若 enable 或 disable 中断，保持相同配置重试命令即可恢复未完成的变更。如果错误
提示保留了某个条目，请保留其恢复目录，解决公开路径上的冲突后重试；恢复也支持
被移走的目录。切回独立安装脚本前，请先完成 ANOLISA disable 和恢复操作；独立脚本不会
处理这些 journal。配置目录所在的文件系统必须支持原子交换和不覆盖的 rename，才能完成
替换和清理；不支持时操作会失败，仅解决路径冲突不能补足文件系统能力。如果原安装脚本使用了
`TOKENLESS_OPENCODE_CONFIG_DIR`，通过 ANOLISA 启用前需将
`OPENCODE_CONFIG_DIR` 设置为相同目录。

启用或禁用后需重启 OpenCode。status 检查链接和安装源；若启用中断或清理仍需重试，即使
当前链接匹配也会保留 `cleanup_failed`，需重试 enable 或完成 disable 才能解除。
运行时加载状态报告为
`unknown`；链接存在不代表运行中的 OpenCode 已加载插件。`--dry-run` 仅预览操作，
不修改插件文件或 receipt。

#### Cosh

```bash
anolisa adapter enable sec-core cosh
anolisa adapter status sec-core
anolisa adapter disable sec-core cosh
```

enable 通过 cosh 原生 registry 选择并启用 ANOLISA 交付的用户扩展，兼容 RPM
同时提供系统副本的情况。cosh 需支持按身份清理 adapter 来源选择；旧版本会在修改文件前
报错，提示更新 cosh-ng。`COSH_CORE_PATH` 可指定原生程序，`COSH_HOME` 可指定扩展和状态根目录。

status 核对所选来源身份、catalog 启用状态和 receipt 文件。来源冲突或扩展禁用时报告
`degraded`；已有会话的加载情况报告为 `unknown`。enable 或 disable 后重启已有 cosh 会话。
disable 仅移除 ANOLISA 拥有的用户副本，并清除与该副本身份匹配的用户来源选择；包管理器
拥有的系统文件和用户后续选择会保留。组件升级改变扩展身份时，重新启用会先移除旧受管副本并清理匹配的来源选择，再替换
receipt。清理失败保留旧 receipt，激活失败保留新 receipt，供 disable 或重新启用时重试。
重新启用或禁用前，需先处理受管文件被修改的情况。

#### 千问办公 QwenWorkCN（macOS）

```bash
anolisa --dry-run adapter enable tokenless qwenwork
anolisa adapter enable tokenless qwenwork
anolisa adapter status tokenless
anolisa adapter disable tokenless qwenwork
```

driver 旁加载 receipt 归属文件，不修改桌面应用的激活状态。enable/disable 后重启千问办公，
开启新会话。status 将加载和激活状态报告为 `unknown`，文件存在不代表已激活。
后续操作保持相同的 `TOKENLESS_QWENWORK_HOME`；`TOKENLESS_QWENWORK_APP` 可覆盖检测到的
应用 Bundle。已有脚本安装需先用原卸载器移除，再通过 CLI 启用。修改过的文件和无关文件
会保留。依赖、迁移及 1.2.5 原生 Bash / 1.3.2 工作区 Shell 兼容性基线详见[千问办公集成](../tokenless/framework-integration.md#千问办公macos)。

### telemetry

管理遥测采集与上报：

```bash
sudo anolisa telemetry enable
sudo anolisa telemetry disable
anolisa telemetry status [--json]
sudo anolisa telemetry link
sudo anolisa telemetry unlink
```

`enable` 需要 root：它会移除 opt-out 标记、准备 ops 通道、重写
`anolisa-telemetry.service` unit、启用并重启服务（未运行时会启动），使
升级立即生效。`disable` 写入 opt-out 标记，随后停止并禁用 unit。
`status` 报告采集状态及具名上报的 link id。`link` 与 `unlink` 建立
或移除具名上报链接及缓存的身份信息。systemd 不可用时，`enable` 回退
为直接启动 uploader，并以警告形式报告。

在 Linux 上，初始化 ops 通道时会将 `/var/log/anolisa/sls/ops/` 下受管的
JSONL 文件权限设为 `0666`，恢复非 root 组件的写入权限并保留已有记录。
每个日志必须是硬链接计数为 1 的普通文件。通道初始化会拒绝符号链接。

#### 常驻 worker

安装会在 CLI 旁交付常驻 worker `bin/anolisa-telemetry`。服务 unit 优先
使用它；未包含 worker 的安装改由 CLI 执行同一 unit，两种布局对用户的
表现完全一致。

### logs 与 bug report

查看组件日志或生成诊断包：

```bash
anolisa logs <component>
anolisa logs <component> --limit 50
anolisa logs <component> --severity warn
anolisa logs <component> --since '2026-10-01T00:30:00Z'
anolisa bug
```

`--level` 是 `--severity` 的别名。

中央日志缺失时返回空结果。`anolisa logs` 会报告日志访问错误；`--limit 0` 不读取
文件，直接返回零条记录。`anolisa bug` 无法读取自身 scope 的日志时会报错；对于
其他 scope 的组件，它会标明最近日志不可用，并继续生成报告。日志读取保留源文件
及其权限。

`--since` 接受包含边界的 RFC3339 起始时间，按实际时间比较时区偏移和小数秒。
例如，`2026-10-01T08:30:00+08:00` 和 `2026-10-01T00:30:00Z` 选择相同的时间窗口。
`--limit` 按追加顺序保留最近的匹配记录。

无效的 `--since` 值返回 `INVALID_ARGUMENT`。启用时间筛选时，`started_at` 无法
解析为 RFC3339 的记录不匹配；省略 `--since` 可查看这些记录。格式错误的 JSON
仍会导致查询报错。查询不会修改日志文件。

`anolisa bug --limit N` 按 RFC3339 时间戳选择最近的 warn/error 记录，并将选中的
记录按时间从早到晚列出。小数秒和时区偏移按实际时间比较；同一时刻的记录保持文件
顺序。时间戳无效的记录仍可查看，但排在有效记录之前，避免占用小规模报告中最近
有效记录的位置。源日志不会被修改。

使用 `--component cosh-ng` 时，`anolisa bug` 还会调用已安装的
`cosh-shell` 二进制，将脱敏诊断包导出到全新的私有路径（`0600`，绝不
覆盖已有文件），并在报告中汇总其健康检查 finding ID 与清单摘要。二进
制从 cosh-ng 安装的私有 libexec 位置解析（raw 契约目录与 RPM 的
`/usr/libexec` 路径），可用 `COSH_SHELL_BIN` 覆盖，PATH 仅作为开发场
景回退；报告中的手工与复现命令使用解析后的绝对路径，保证可直接执行。
诊断包写入调用者本人的 state 根目录——即使诊断的是 system scope 安
装——且不会被上传；请在本地审阅后再附加到 issue。无法产出诊断包时，
报告会显式说明原因，并给出可手工执行的 `diagnostics export` 命令。

---

## 恢复行为

首次写入旧版安装状态（schema 4 或更早版本）时，ANOLISA 会先把原始字节保存在
同目录的 `installed.toml.v4.bak` 中，再迁移状态。备份写入并同步完成后才发布
最终文件名。备份写入失败时，旧状态保留并可重试。已有的普通备份文件会被保留，
包括早期版本创建的备份。如果备份路径被目录、符号链接或其他非普通文件占用，
迁移会停止，旧状态保持不变。请移走占用该路径的条目后重试。

install、uninstall、update、adopt 和 repair 会先在所选 state root 写入
recovery intent，再执行 lifecycle 副作用。native package 操作采用
forward-only 策略：如果 dnf 可能已经提交而 ANOLISA record 尚未提交，journal
会保持 pending，`anolisa repair <component>` 会重新观察 rpmdb。owned-file
操作保留已校验的 backup，并在失败时按逆序补偿。`forget` 是原子的 record-only
状态更新，不执行 package/file 副作用，也不创建 recovery journal。

`upgrade` 仍是兼容性 orchestrator，不是 planner/journal consumer。它会拒绝
已有的 pending recovery，并在 transaction 失败后重新观察 rpmdb，但不会创建
per-component recovery journal。`upgrade` 若被进程中断，应先运行
`anolisa doctor`，处理报告的 component drift 后再执行其他 lifecycle 修改。

不要为了解除阻塞而直接删除 pending journal。先运行 `doctor` 确认其 scope
和 subject，再执行带完整 scope 的 `repair` 命令。malformed 或 ambiguous
journal 会有意保持 pending，等待人工检查。

---

## 全局选项

| 选项 | 说明 |
|------|------|
| `--install-mode user\|system` | 选择修改 scope |
| `--prefix <PATH>` | 覆盖所选 scope 的安装前缀 |
| `--dry-run` | 输出计划但不执行 |
| `--json` | 输出机器可读的 JSON |
| `-v, --verbose` | 增加详细程度 |
| `-q, --quiet` | 隐藏非错误输出 |
| `--no-color` | 禁用彩色输出 |
| `--version` | 显示 CLI 版本 |
| `--help` | 显示命令帮助 |

`anolisa env`、`anolisa telemetry status` 和 `anolisa register status`
使用 `--quiet` 时会隐藏文本输出。同时指定 `--json` 时，命令仍会输出 JSON 响应。

---

## 示例流程

先安装需要使用的 Agent，再扫描它的 adapter，并用扫描结果中的名称替换
`<framework>`：

```bash
curl -fsSL https://get.agentic-os.sh | bash
anolisa env
anolisa install tokenless
anolisa adapter scan
anolisa adapter enable tokenless <framework>
anolisa doctor
anolisa status
```

---

## 配置

system mode 从 `/etc/anolisa/repo.toml` 读取 backend 选择和 endpoint，
user mode 从 `~/.config/anolisa/repo.toml` 读取：

```toml
schema_version = 1
default_backend = "raw"

[backends.raw]
base_url = "https://repo.example.com/anolisa/v1/"
```

如果上述文件和安装目录中的模板都不存在，发布版 CLI 在 `anolisa list` 等命令
首次需要仓库配置时，会下载已发布的 `repo.toml` 并尝试保存到上述路径。
发布版不会在构建机器的源码目录中查找 `repo.toml`。如果访问配置文件时被拒绝，
请检查文件权限后重试。

如果读取 `repo.toml` 时提示 `invalid base_url`，可根据错误中的后端名和原因
定位并修正配置项。CLI 将配置文件和 `--repo` 覆盖中校验失败的 URL 显示为
`<redacted>`。

raw backend 每次执行都会重新拉取 distribution index。当前不会使用缓存的 index 作为回退，因此仓库不可达时命令会直接失败。
旧的 `cache_ttl_secs` 和 `offline_fallback` 字段仍可正常解析以保持向后兼容，但当前 raw backend 不会使用这些值。

RPM 仓库需要代理或私有 CA 时，可在 `/etc/yum.conf` 的 `[main]` 段直接配置
`proxy`、`proxy_username`、`proxy_password` 或 `sslcacert`；该文件不存在时
使用 `/etc/dnf/dnf.conf`。未明确配置时，ANOLISA 使用环境代理（`http_proxy`、
`https_proxy`、`all_proxy`、`no_proxy`）和系统信任的证书。

CLI 参数只影响当前执行的操作，不存在 `[install] mode` 配置。

---

## 参见

- [安装指南](installation.md)
- [故障排查](troubleshooting.md)
