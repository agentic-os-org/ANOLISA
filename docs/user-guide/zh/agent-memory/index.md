# Agent 记忆（agent-memory）

[English](../../en/agent-memory/index.md)

agent-memory 是 ANOLISA 的文件形态记忆 MCP 服务器，为 AI Agent 提供持久化、可搜索、受沙箱保护的记忆空间。Agent 像操作文件系统一样读写记忆，系统通过 BM25/向量混合检索、自动捕获与召回机制，把相关上下文注入后续对话，从而减少重复沟通并提升任务连贯性。

- **文件形态记忆**：通过 MCP 工具以文件系统语义读写记忆，支持命名空间隔离和路径沙箱。
- **混合语义搜索**：BM25 + 稠密向量 + RRF 融合，支持自动 fallback，召回相关记忆片段。
- **自动捕获与召回**：在对话结束时自动提取观察并去重，在下一轮构建提示时注入相关记忆。
- **安全注入机制**：对注入 LLM 提示的记忆内容做提示注入检测和转义包装，降低攻击面。
- **版本化与快照**：可选 git 自动提交 + tar.gz 快照，提供文件级与 mount 级回滚。

需要跨会话保留上下文时使用 Agent Memory。Tokenless 解决的是另一类问题：压缩
仍需进入当前上下文窗口的内容。

---

## 运行要求

- Linux x86_64 或 aarch64
- 支持 stdio MCP 服务器的 Agent 运行时

---

## 安装

### 通过 anolisa CLI（推荐）

```bash
anolisa install agent-memory
```

安装产物：`agent-memory` 二进制、默认配置、MCP 服务描述符、systemd user 模板、tmpfiles 规则、OpenClaw 适配器 bundle。

### RPM 包（AnolisOS / RHEL 系）

```bash
sudo yum install agent-memory
```

| RPM | 内容 |
|---|---|
| `agent-memory` | 兼容聚合包：对 core、plugins 的精确 version/release 依赖 |
| `agent-memory-core` | MCP server、默认配置、MCP descriptor、user unit、tmpfiles 规则、许可证及文档 |
| `agent-memory-plugins` | OpenClaw bundle、adapter manifest 及检测、注册、卸载脚本；依赖同版本 core |

只需要 stdio MCP 客户端接入时，选择 `sudo yum install agent-memory-core`。
user 服务仍为可选项，普通 MCP 客户端直接拉起 server。使用 OpenClaw 时添加
plugins 包，并由实际 Agent 用户另行注册。本地 RPM 通过
`yum install /absolute/path/to/matching-rpms/*.rpm` 在同一事务中安装或升级，
目录内应只放匹配 version/release 的产物集合。

RPM 安装到系统级 FHS 路径：

| 用途 | 路径 |
|------|------|
| 服务二进制 | `/usr/bin/agent-memory` |
| 默认配置 | `/usr/share/anolisa/agent-memory/default.toml` |
| MCP 服务描述符（自动发现） | `/usr/share/anolisa/mcp-servers/agent-memory.json` |
| systemd user 模板 | `/usr/lib/systemd/user/anolisa-memory@.service` |
| tmpfiles 规则（创建 `/run/anolisa/{,sessions}`） | `/usr/lib/tmpfiles.d/anolisa-memory.conf` |
| OpenClaw 适配器 bundle | `/usr/share/anolisa/adapters/agent-memory/` |
| 文档 | `/usr/share/doc/agent-memory/` |

使用 stdio MCP 客户端时，请保持 `anolisa-memory@.service` 禁用，按下方的
[集成配置](#集成配置)让客户端直接启动服务。单独通过 `systemctl --user`
启动单元时，没有客户端发送 `initialize` 请求，服务会退出。只有客户端能建立新会话，
因此模板使用 `Restart=no`。如果之前按旧提示单独启用了该实例，切换到客户端之前，
先运行 `systemctl --user disable --now "anolisa-memory@$USER.service"` 停止并禁用它。

仅在启动器能将客户端请求送到服务的标准输入，并在整个会话中把标准输出传回客户端时，
才使用此模板。此时，首次启动前请以运行该单元的用户创建状态目录：

```bash
mkdir -p -m 700 "$HOME/.anolisa"
```

如果目录不存在，systemd 无法应用服务的可写路径，可能在启动 Agent Memory 之前报
`status=226/NAMESPACE`。

### 源码构建（开发者）

```bash
git clone https://github.com/agentic-os-org/ANOLISA.git anolisa
cd anolisa/src/agent-memory

make build         # cargo build --release --locked
make install       # install to ~/.local
```

以普通用户运行上述命令，可执行文件安装到 `~/.local/bin/agent-memory`。

仅 `INSTALL_PROFILE=system` 会安装 tmpfiles 规则，默认路径为
`$PREFIX/lib/tmpfiles.d/anolisa-memory.conf`。如需更改目录，请在安装和卸载时将
`TMPFILESDIR` 设为相同的绝对路径。用户服务将会话保存在
`%t/anolisa/sessions/%i`，启动时允许旧目录 `/run/anolisa` 缺失。

源码安装默认使用 `anolisa` 命名空间。旧源码安装的文件仍保留在原布局中；
使用 `make install AWPRJ=` 继续管理原布局，或先带上原安装的路径覆盖参数运行
`make uninstall AWPRJ=`，再安装到新的默认布局。

构建依赖：Rust ≥ 1.85（edition 2024；CI 钉到 1.89 与 monorepo 共享 toolchain）、cmake（libgit2 vendored 构建）、systemd-devel（journald 审计 fan-out）。

### 跨平台开发

运行时仅支持 Linux（依赖 user_namespace、mount(2)、cgroup v2、inotify、journald）。macOS / Windows 请用远端构建：

```bash
make remote-build   # push memory 分支并 ssh 到 Linux 主机执行 cargo build
make remote-test    # 同上 + 适配器安装测试 + cargo test --release + clippy
```

这两个目标通过 SSH 驱动 Linux 主机上的一个专用 checkout。默认值定义在组件
`Makefile` 中，可按次调用覆盖：

| 变量 | 默认值 | 含义 |
|------|--------|------|
| `REMOTE_REPO` | `shiloong` | 本地 monorepo checkout 中的 Git remote 名 |
| `REMOTE_BRANCH` | `memory` | 被 push、并在主机上检出的分支 |
| `REMOTE_HOST` | `aos2` | Linux 主机的 SSH 目标 |
| `REMOTE_PATH` | `/root/anolisa` | 主机上的专用 monorepo checkout |

前置条件：本地 monorepo checkout 中存在名为 `REMOTE_REPO` 的 Git remote、本地
存在 `REMOTE_BRANCH` 分支、能通过 SSH 访问 `REMOTE_HOST`，且主机上在
`REMOTE_PATH` 处有一个完整的 monorepo checkout、其 remote 与 `REMOTE_REPO`
一致。

每个目标先把本地 `REMOTE_BRANCH` push 到 `REMOTE_REPO`（`remote-push`），再
通过 SSH 连接：主机 fetch `REMOTE_REPO/REMOTE_BRANCH` 并把 `REMOTE_PATH`
hard-reset 到该提交，然后执行构建；`remote-test` 则在此基础上执行适配器安装
测试、`cargo test --release` 和 `-D warnings` 的 clippy。远端 checkout 有未
提交改动时会拒绝 reset，避免 `remote-test` 冲掉主机上的调试现场；确认无用时
可设 `REMOTE_FORCE=1` 覆盖。由于 reset 是硬重置，请把主机 checkout 专用于此
流程，push 前先提交本地改动。

在 Linux 上请改用本地构建与测试：在 `src/agent-memory` 运行 `make build` 和
`make test`（见上文[源码构建](#源码构建开发者)）。

---

## 集成配置

### Claude Code / Cursor / Continue / 任意 stdio MCP 客户端

在 MCP 客户端配置中添加以下内容。将 `alice` 替换为你的用户 ID，并将 `command`
设为已安装程序的绝对路径。示例使用 RPM 路径，源码安装时请使用 `make install`
输出的命令路径。不传参数时默认执行 `serve`。

```json
{
  "mcpServers": {
    "agent-memory": {
      "command": "/usr/bin/agent-memory",
      "args": [],
      "env": {
        "USER_ID": "alice",
        "MEMORY_PROFILE": "advanced"
      }
    }
  }
}
```

在客户端发起连接，确认初始化后 `tools/list` 返回 Agent Memory 的工具列表。
客户端断开连接时会关闭服务的标准输入，会话随之结束。

描述符列出工具名，支持自动发现的客户端可直接识别。普通用户源码安装的路径为
`${XDG_DATA_HOME:-$HOME/.local/share}/anolisa/agent-memory/mcp-servers/agent-memory.json`；
系统级源码安装默认使用
`/usr/local/share/anolisa/agent-memory/mcp-servers/agent-memory.json`。
RPM 使用 `/usr/share/anolisa/mcp-servers/agent-memory.json`。

### OpenClaw

以普通用户从源码安装后，使用以下命令注册插件，替换下文的 RPM 路径：

```bash
bash "${XDG_DATA_HOME:-$HOME/.local/share}/anolisa/adapters/agent-memory/openclaw/scripts/install.sh"
openclaw gateway restart
```

随包附带的插件把 4 个 memory contract 工具（`anolisa_memory_search`、`anolisa_memory_get`、`memory_observe`、`memory_get_context`）转发到 agent-memory：

```bash
bash /usr/share/anolisa/adapters/agent-memory/openclaw/scripts/install.sh
openclaw gateway restart
```

或通过 anolisa 适配器管理：

```bash
anolisa adapter enable agent-memory openclaw
anolisa adapter status agent-memory
```

**前置条件**：确保 `openclaw` CLI 在 `$PATH` 上。RPM 安装时选择
`agent-memory-plugins`。安装脚本在 CLI 缺失时输出明确日志并以 0 退出，
安装 OpenClaw 后重跑即可。若仅卸载兼容包、单独保留 plugins 包，
其插件注册也会继续保留。

通过独立脚本移除插件：

```bash
bash /usr/share/anolisa/adapters/agent-memory/openclaw/scripts/uninstall.sh
```

脚本调用 `openclaw plugins uninstall memory-anolisa --force`，由宿主处理配置目标和受管插件目录移除。
它不会在宿主执行后重写 `openclaw.json`，因此不会给 `$include` 配置添加覆盖项，
也不会在设置 `OPENCLAW_CONFIG_PATH` 时修改另一个配置文件。
CLI 缺失时现在会在修改任何文件之前返回 1；此规则同样适用于旧脚本会手工清理的普通 JSON 配置。
请恢复 CLI 后重试。CLI 返回 1 且完整诊断只有
`Plugin not found: memory-anolisa`（忽略首尾空白和大小写）时，表示插件已注销。
其他 CLI 失败会保留原退出码，不再额外清理。宿主成功或返回上述确切的未找到结果后，
脚本检查 `${OPENCLAW_STATE_DIR}/extensions/memory-anolisa` 和
`${OPENCLAW_STATE_DIR}/plugins/memory-anolisa`。任何路径仍存在（包括悬空符号链接）
都会被报告并返回 1。手动删除前请先检查；脚本自身绝不删除这些路径。
OpenClaw 可能已修改配置后才报错或留下文件。这不保证回滚。

成功表示宿主接受移除（或插件已经注销），且两个已知路径均不存在。
这不承诺删除外部源插件包、链接目录或自定义安装位置。使用 OpenClaw 2026.5.7 时，
随包提供的 `install.sh` 将插件包复制到受管 extensions 目录；卸载移除该副本、保留源插件包。
该版本宿主会将已选中的 `memory-anolisa` slot 重置为 `memory-core`，并保留原本为 `none`
的选择。slot 仍由宿主管理；包装脚本不在其他宿主版本中强制这些值。

`ANOLISA_DRY_RUN=1` 会预览宿主命令或缺少 CLI 时的拒绝执行，返回 0 且不修改文件。
移除 `agent-memory-plugins` 时，其 RPM `%preun` 会尽力调用脚本；
脚本失败不会中止软件包移除。如果 OpenClaw 中仍注册着插件，
请在移除 `agent-memory-plugins` 之前成功执行此脚本。

执行 `anolisa adapter enable agent-memory openclaw` 或 agent-memory 的 OpenClaw `install.sh` 即同意插件声明的能力。两个入口仅在 `plugins install --help` 列出完整的 `--accept-capabilities` 参数时传递它，以兼容旧版宿主。运行 `install.sh` 时设置 `AGENT_MEMORY_ACCEPT_CAPABILITIES=0` 可拒绝授予同意——带门禁的宿主将拒绝安装，直至自行授予（例如交互式执行 `openclaw plugins install`）。

安装期环境变量（运行期 `MEMORY_*` 变量见「环境变量」一节）：

| 变量 | 默认 | 作用 |
|---|---|---|
| `AGENT_MEMORY_ACCEPT_CAPABILITIES` | 接受 | `1`/`true`/`yes`/`on` 在宿主声明该参数时授予同意；`0`/`false`/`no`/`off` 拒绝授予，带门禁的宿主将拒绝安装；其他取值在安装前直接报错中止（退出码 2） |
| `AGENT_MEMORY_SAFE_INSTALL` | 未设置 | `1` 时拒绝 `--dangerously-force-unsafe-install`（只对仍会传递它的宿主有意义）；把它标注为 deprecated no-op 的宿主无论如何都不会收到该参数 |
| `OPENCLAW_BIN` | `openclaw` | 要调用的 openclaw CLI |
| `OPENCLAW_STATE_DIR` | `~/.openclaw` | 传递给每次 openclaw CLI 调用的 state 目录 |
| `OPENCLAW_HOME` | `~/.openclaw` | 仅作为 `OPENCLAW_STATE_DIR` 的默认值；不会传给 CLI（每次调用均 unset） |

独立的 `install.sh` 用同样的方式协商 unsafe-install 覆盖参数：只有安装器仍声明 `--dangerously-force-unsafe-install` 有效时才传递它。OpenClaw 2026.6.1 及更早版本会在安装期执行安全扫描，非交互场景下拦截使用 `child_process` 的插件（本插件通过 stdio 拉起 agent-memory MCP Server），这类宿主会收到该覆盖参数。OpenClaw 2026.6.5 及之后版本已移除安装期危险代码拦截，把该参数标注为 deprecated no-op，因此不会收到它——此时安装期安全由运维自有的 `security.installPolicy` 决定，任何脚本参数都无法覆盖。`AGENT_MEMORY_SAFE_INSTALL=1` 在该参数仍有效的宿主上拒绝这一覆盖，在当前宿主上不产生任何差别；安装日志会说明命中的是哪一种情况。如果 `plugins install --help` 探测本身失败，宿主就无法分类：脚本会保留该覆盖参数以便 2026.6.2 之前的宿主仍能安装，同时打印 WARNING，此时同样可以用 `AGENT_MEMORY_SAFE_INSTALL=1` 拒绝它。

安装失败时，脚本只报告它自己能核实的部分。`${OPENCLAW_STATE_DIR}/extensions` 不可写会被点名为足以独立导致安装失败的文件系统权限问题——应修目录权限，不要为此去动安全策略。其余情况以脚本提示上方的 `openclaw` 输出为准，`security.installPolicy` 只作为供运维在该输出中确认的条件句出现，绝不会被断言为失败原因：「宿主把该参数标注为 deprecated no-op」本身并不能说明安装为何失败。

OpenClaw 插件通过 `anolisa_memory_search` 和 `anolisa_memory_get` 访问 ANOLISA
记忆。`memory_search` 和 `memory_get` 仍属于 OpenClaw 自己的工具，新名称不会与它们
冲突。`install.sh` 与 `anolisa adapter enable agent-memory openclaw` 安装同一个插件包。
脚本不再显式禁用或重新启用 `memory-core`；OpenClaw 仍根据自身配置管理 memory slot
和插件加载。

升级时，请同步修改使用插件旧名称 `memory_search` / `memory_get` 的提示词、skill、
工具白名单和直接调用方。插件不保留旧名别名；重启 gateway 并开始新会话，让工具列表
和记忆指引使用新名称。内部 MCP 方法名与已存储的记忆保持不变。

插件在 manifest 的 `toolMetadata` 中声明全部四个契约工具适用于 `coding` profile。
OpenClaw 2026.9.2 的会话工具解析会采用该声明，因此两种安装入口都能提供搜索、读取、
记录观察和获取上下文的能力，无需修改用户的工具策略。显式 allow/deny 限制仍然生效。
`group:memory` 只展开为 OpenClaw 的 `memory_search` 和 `memory_get`，不包含 ANOLISA
的新名称。

支持 profile 元数据不是安装前提：旧宿主仍可显式授权工具。
OpenClaw 2026.5.7 不采用 `toolMetadata.profiles`；自动 profile 声明
在 2026.9.2 上单独验证。对于不采用该元数据的宿主或工具入口，请将
`anolisa_memory_search`、`anolisa_memory_get`、`memory_observe` 和 `memory_get_context`
追加到生效的 `tools.alsoAllow`（或对应 agent/provider 策略）。
请合并到已有列表，不要覆盖它。例如，尚未配置列表时：

```json
{
  "tools": {
    "profile": "coding",
    "alsoAllow": [
      "anolisa_memory_search",
      "anolisa_memory_get",
      "memory_observe",
      "memory_get_context"
    ]
  }
}
```

sandbox 会话还有一层独立策略：默认 sandbox 不开放记忆工具，旧名称也一样。
若希望允许 sandbox 会话搜索和读取 ANOLISA 记忆，还需将两个新名称追加到
`tools.sandbox.tools.alsoAllow`（或该 agent 的 sandbox 策略）。已有 sandbox
`allow: ["group:memory"]` 也需要追加新名称。只有确实需要记录观察和获取上下文时，
才在该列表中追加 `memory_observe` 和 `memory_get_context`。保留显式 deny 和其他 agent/provider
限制；`alsoAllow` 不会覆盖 deny。安装器不会自动授予这些权限。
修改策略后，请重启 gateway 并开始新会话。

如果旧安装脚本留下了
`${OPENCLAW_STATE_DIR}/.anolisa-memory-anolisa-disabled-memory-core`，新脚本会告警
并保留记录，供手动恢复。先检查 `plugins.slots.memory` 与
`plugins.entries.memory-core.enabled`。若希望允许内置 sidecar 加载并保留当前 slot，
通过 `openclaw config set` 将 `plugins.entries.memory-core.enabled` 设置为 `true`，
然后重启 gateway；sidecar 是否加载仍由宿主版本和策略决定。若希望卸载本插件后选择
`memory-core` 为活动后端，可执行 `openclaw plugins enable memory-core`。该命令会
切换 memory slot，因此需要保留 `memory-anolisa`、其他后端或 `none` 时不要执行。
确认达到期望状态后再删除记录，包括明确决定让 `memory-core` 继续禁用的情况。
新工具无需恢复它也能工作。

插件 contract 名 ↔ agent-memory MCP 工具映射：

| OpenClaw contract | agent-memory MCP 工具 |
|---|---|
| `anolisa_memory_search` | `memory_search`（BM25 默认；配置 embedding 后支持 `mode=vector\|hybrid`） |
| `anolisa_memory_get` | `mem_read` |
| `memory_observe` | `memory_observe` |
| `memory_get_context` | `memory_get_context` |

插件配置（通过 OpenClaw UI 或 `openclaw.json` 的 `plugins.entries["memory-anolisa"].config`）：

| 键 | 默认 | 作用 |
|---|---|---|
| `binaryPath` | 自动发现：`$PATH` → `/usr/bin/agent-memory` → `/usr/local/bin/agent-memory` → `~/.local/bin/agent-memory` | 二进制绝对路径 |
| `userId` | env `USER_ID` → OS `uid` → env `$USER` | 命名空间 `user_id`；校验规则与 Rust 侧一致 |
| `profile` | `advanced` | profile 门控，以 `MEMORY_PROFILE` env 启动子进程；仅支持 `basic` 与 `advanced` —— 插件在加载阶段拒绝 `expert`（见下文 Profile 含义） |
| `maxReadBytes` | `1048576`（1 MiB） | 单次 `mem_read` 上限，以 `MEMORY_MAX_READ_BYTES` env 传入 |
| `maxWriteBytes` | `16777216`（16 MiB） | 单次 `mem_write` 上限，以 `MEMORY_MAX_WRITE_BYTES` env 传入 |
| `sessionId` | env `MEMORY_SESSION_ID` → 新生成 `ses_<random>` | 命名空间挂载会话，必须固定 |
| `sessionDir` | env `MEMORY_SESSION_DIR` → `/run/anolisa/sessions` | session scratch + log 根目录 |

插件给子进程传最小 env allowlist（`PATH`、`HOME`、`USER`、`USER_ID`、`LANG`/`LC_ALL`/`LC_CTYPE`、`TZ`、`TMPDIR`、`XDG_RUNTIME_DIR` 及所有 `MEMORY_`/`RUST_` 前缀变量），其它 env 不泄漏。`USER_ID` 精确匹配，`USER_IDX` 等前缀变量不放行。

---

## MCP 工具集（38 个）

所有工具通过 MCP `tools/call` 调用，参数为 JSON 对象。错误以 `CallToolResult { isError: true }` 返回，客户端可据此区分"成功但内容含 failed 字面"与真实错误。Profile 在 `tools/list` 与 `tools/call` 两层校验。

### Tier A — 文件操作（11 个）

| 工具 | 必填 | 可选 | 返回 |
|------|------|------|------|
| `mem_read` | `path` | — | UTF-8 文件内容 |
| `mem_write` | `path`、`content` | `overwrite` | `wrote N bytes to <path>` |
| `mem_append` | `path`、`content` | — | `appended N bytes to <path>` |
| `mem_edit` | `path`、`old_str`、`new_str` | — | `edited <path>`（`old_str` 须唯一命中） |
| `mem_list` | — | `dir`、`recursive`、`glob` | `{path, kind, size}` 数组，上限 5000 条（仅在省略额外匹配条目时写入日志告警；恰好 5000 条不告警） |
| `mem_grep` | `pattern` | `dir`、`type`、`max`、`case_insensitive` | `{path, line, text}` 数组 |
| `mem_diff` | `path1`、`path2` | — | unified diff |
| `mem_mkdir` | `path` | — | `created <path>` |
| `mem_remove` | `path` | `recursive` | `removed <path>` |
| `mem_promote` | `session_path`、`store_path` | — | 把会话 scratch 文件复制到持久化仓的新文件 |
| `mem_session_log` | — | — | 当前会话 JSONL |

`mem_grep` 跳过含非法 UTF-8 字节的行，继续搜索同一文件的后续行。
返回的行号从 1 开始，按原文件中的位置计算，包含被跳过的行。

`mem_write(overwrite=false)` 和 `mem_promote` 拒绝覆盖已有目标。写入失败时，会删除
本次创建的不完整文件，以便重试同一请求；清理失败会与写入错误一起报告。这不是原子发布：
并发读取可能看到写入中的内容，进程崩溃也可能留下残缺文件。外部操作替换同一目标时，
应与这些写入及其清理串行执行。

`mem_edit` 和设置了 `overwrite=true` 的 `mem_write` 会先为已有普通文件
写好完整替换内容，再发布新文件；发布前的写入失败会保留原内容。
新文件仍按普通独占创建方式写入，并继承目标父目录的默认 ACL 和组。

替换需要目标目录和元数据目录可读、可写且位于同一文件系统，并需要 Linux
procfs 和容纳完整新内容的空闲空间。暂存在 `.anolisa/` 下的临时文件不会进入
普通列表、搜索、Git 历史和快照。写入中断后的清理见[配置](#配置)中的挂载打开清扫。
文件权限模式、POSIX access ACL 和 `user.*`
属性必须保留；复制失败会在替换前报错。所有者和组在权限允许时保留，否则会
记录警告，说明新文件保留了写入用户身份或暂存目录的组。身份变化也可能改变
基于所有者或组的访问权限。主机管理的标签和
完整性签名不复制，新文件使用主机默认策略，因此自定义 SELinux/IMA/EVM
策略需要针对主机验证。set-ID 位和文件 capabilities 不保留。其他硬链接和
已打开的文件句柄仍指向原内容。如果错误明确提示替换已发布但目录同步失败，
新内容已可见，请先读取文件再决定是否重试。

`mem_edit` 要求 `old_str` 仅出现一次，重叠匹配也计入次数。例如，`aba` 在 `ababa` 中出现两次，编辑会报错并保持文件不变。请增加前后文以确定要修改的位置。

### Tier B — 结构化检索（7 个）

关键词搜索时，向 `memory_search` 传入普通文本，例如
`{"query":"config.toml","mode":"bm25"}`。带点的文件名、域名和版本号均可作为
搜索词。`AND`、`NOT` 和 `OR` 按字面文本处理：搜索 `NOT NULL` 查找的是这些文字。
多个搜索词用空格分隔即可，无需插入 `OR`。多个搜索词优先要求全部匹配；没有匹配项时，现有回退策略可返回
部分词匹配的结果。短搜索词（包括双字中文词）仍使用子串搜索回退。

| 工具 | 必填 | 可选 | 返回 |
|------|------|------|------|
| `memory_search` | `query` | `top_k`（默认 5）、`mode`（bm25/vector/hybrid）、`category` | `{path, score, snippet, suspicious}` 数组 |
| `memory_observe` | `content` | `hint`、`type` | `observed at notes/observed/<ulid>.md` |
| `memory_capture` | `content` | `hint`, `type` | 记录路径，或 `automatic capture skipped by consent` |
| `memory_get_context` | — | `max_tokens`（默认 2048） | 最近修改文件的 markdown 预览，每条含 `suspicious` |
| `memory_sessions` | — | `limit`（默认 10） | 历史会话列表 |
| `memory_timeline` | `session_id` | `limit`（默认 50） | 指定会话的工具调用时间线 |
| `mem_index_refresh` | — | — | 刷新 MEMORY.md 目录索引 |

### Tier C — 治理与版本（7 个）

| 工具 | 必填 | 可选 | 返回 |
|------|------|------|------|
| `mem_snapshot` | — | `name` | `{id, name, created_at, size, backend}` |
| `mem_snapshot_list` | — | — | 按 `created_at` 升序数组 |
| `mem_snapshot_restore` | `id` | — | `restored <id>` |
| `mem_log` | — | `limit`（默认 20；`0` 返回 `[]`）、`path` | `{hash, summary, author, time}` 数组（需启用 git） |
| `mem_revert` | `path` | — | `reverted <path> (from commit <hash>)`（需启用 git） |
| `mem_consolidate` | — | — | `consolidation complete: N facts written` |
| `mem_compact` | — | — | `compacted N files to cold storage` |

`mem_revert` 仅从 HEAD 恢复指定文件的工作区内容，保持 Git 历史和暂存区不变（包括该文件已暂存的修改），返回恢复来源的 HEAD 哈希。因此，之后若不重新暂存就手动提交，仍可能提交恢复前的暂存区内容；若希望提交恢复后的文件，请显式重新暂存该文件。其他文件仍可单独撤销。此行为不受 `memory.git.auto_commit` 开关影响；普通写入工具保留原有的自动提交行为。

快照恢复会保留只读目录的权限模式。失败尝试的解包暂存目录会被清理，重试前
也会清理残留暂存内容。每次成功恢复都会将原有 live 内容保存在
`.anolisa/trash/` 下的独立目录中，并保留原权限；同一秒内重复恢复同一快照
也不会复用或覆盖已有恢复目录。如果 trash 创建或移动失败，尚未迁移的旧数据
会留在本次操作的 `.anolisa/.<id>.rollback.<timestamp>[-<suffix>]/` 目录中，
警告会指出保留路径。如果无法分配 rollback 目录，恢复会在移动 live 文件前
失败。旧版 rollback 残留原地保留，不会阻塞新恢复。快照恢复不会自动删除
保留的 trash 或 rollback 数据。手动清理只读目录时，可能需要先恢复所有者写权限。

恢复与快照回收通过挂载级锁在多个 `serve` 进程之间互斥。锁被占用时，恢复会在
修改文件前返回 `another snapshot restore or reclaim is in progress`；请等待当前
操作结束后重试。回收无法取得锁时，会跳过本次挂载打开时的清扫。
持锁进程退出时锁会释放，但 `.anolisa/.restore.lock` 文件会保留：任何进程仍在使用
该挂载时，都不要删除这个文件。升级后请重启共享挂载的全部 `serve` 进程，因为
旧版本不会遵守此锁。互斥范围覆盖恢复与回收；若需要恢复后的文件树保持不变，
请同时暂停其他文件写入方。

### 主权与导入导出（13 个）

| 工具 | 必填 | 可选 | 返回/说明 |
|------|------|------|------|
| `memory_about` | `topic` | `limit`（默认 10） | 按 topic 检索匹配记忆路径与 snippet |
| `memory_auto_created` | — | `limit`（默认 20） | 自动提取事实列表（JSON 数组） |
| `memory_consent` | — | `action`（query/allow/deny）、`scope`（all/consolidation/capture） | 同意/撤回记忆操作 |
| `memory_forget` | `topic` | `confirm`（默认 `false`=预览，`true`=删除） | 删除指定 topic 的记忆条目 |
| `mem_export` | — | `category`、`source` | 导出记忆仓为 AMA JSON 字符串（不写文件） |
| `mem_import` | `json_data` | `strategy`（skip-existing/overwrite，默认 skip-existing）、`dry_run`（默认 false） | 从 AMA JSON 字符串导入记忆 |
| `memory_task_save` | `title` | `status`、`progress`、`next_steps`、`blockers`、`files_modified`、`decisions`、`context`、`id` | 保存/更新任务，返回 task id（传 `id` 更新已有任务） |
| `memory_task_list` | — | `status`（in-progress/blocked/done/cancelled） | 任务摘要 JSON 数组，按实际更新时间从新到旧排列，缺失或无效的时间排在最后 |
| `memory_task_resume` | `id` | — | 恢复任务上下文（格式化为新会话续作用） |
| `memory_task_close` | `id` | `reason` | 关闭任务（标记 done） |
| `memory_summary` | — | `recent_limit`（默认 10） | 记忆仓统计概览 JSON |
| `memory_session_context` | — | `limit` | 会话启动上下文注入 |
| `mem_dream` | — | — | 用户画像合成 JSON |

在外部编辑器中修改 `tasks/<id>.md` 时，请让文件头两端的 `---` 各占一行。
任务工具和 `mem_export` 都能识别使用 LF 或 CRLF 换行的任务文件头，
文件开头可以带 UTF-8 BOM。读取任务时，正文保留原有换行符。

使用 `memory_consent` 的 `{"action":"deny","scope":"capture"}`（或 scope `all`）
可停止 OpenClaw 自动记录。钩子调用 `memory_capture`，每次都读取持久化授权设置，
因此另一个 MCP 客户端的修改也会生效。没有设置时保持默认允许；设置无法读取或格式错误时，
返回错误且不写入。允许的自动记录带有 `source: auto-capture`，可在
`memory_auto_created` 以及 `memory_summary` 的自动记录计数中查看。
撤销授权作用于后续采集，不会中止已经通过授权检查的采集。本设置限制自动钩子，
并不禁止所有写入：`memory_observe` 和 `mem_write` 不受此限制，agent 自主调用它们时亦然。
被拒绝或失败的尝试可在后续钩子调用时重试；成功记录以及同时进行的相同调用仍会去重。

来源字段标识自动记录；审计条目和 git 提交标签仍使用 `memory_observe`，以保持已有
版本管理和整合行为。授权在每次校验时重新读取、不做缓存，因此通过另一个客户端做的
修改会在下一轮生效。`consent.toml` **不存在**时默认为允许；文件存在但省略了某个键时，该键同样按 `allow`
处理（两个字段都是 `#[serde(default)]`）。只有文件存在却完全无法解释——零字节、只有
空白，或 TOML 无法解析——才会同时拒绝自动采集与自动整合，此时 `memory_consent query`
直接返回错误而不是设置视图。因此仅 `touch` 一个空文件就足以停掉自动写入，直到通过
allow/deny 修复。所有在运行时读取授权的校验（采集与整合一致）都走同一条沙箱读取路径：
文件无法读取或本身是符号链接时一律拒绝，把路径指向别处也无法撤销撤回。修复其中一个范围
不会顺带放开另一个：对此类文件做单范围 allow/deny 时，调用方未点名的那个范围保持拒绝，
与文件不可读期间各校验所执行的状态一致。授权更新以重命名发布，读取方只会看到改动前的设置
或改动后的设置，绝不会读到写了一半的内容。对于格式错误的普通设置文件，可通过显式的
`memory_consent` allow/deny 操作修复。若设置路径是符号链接，安全写入同样会拒绝：
请先检查并删除链接本身（不要删除目标文件），再执行 allow/deny 操作以创建普通设置文件。
服务端不会自动删除符号链接。

请同时升级服务端和适配器。OpenClaw agent 可见的四个工具不变；`memory_capture`
由钩子调用。服务端不支持此工具时，钩子记录失败，不会回退到 `memory_observe`。
已经保存的记录不会被重新标记或删除。

`memory_summary` 将 frontmatter 的 `concepts` 和 `files` 列表统计到
`top_concepts` 和 `top_files`。它接受 JSON 字符串数组以及 `mem_import` 写出的块列表（block list），
因此这些排名在 AMA 导出、导入往返后仍会保留。
例如，`concepts: ["parser, writer", "rust"]` 包含两个概念，
`files: ["src/a,b.rs"]` 包含一个文件引用。每个单行 JSON 字符串中的逗号、引号和反斜线
仍属于该条目。

`recent_memories`、`memory_auto_created` 和 `memory_sessions` 均按
`created_at` 表示的实际时间从新到旧排列。未指定时区偏移的日期时间按 UTC 处理，
日期和时间之间可用 `T` 或空格。只有日期的值按当天 UTC 零点处理。
没有可用时间戳的条目排在最后。

时间相同时，三个工具均按原始时间文本降序排列。若文本也相同，
`recent_memories` 和 `memory_auto_created` 按源文件路径升序排列。
`memory_sessions` 先按会话 ID 升序排列，会话 ID 相同时再按源文件路径升序排列。
它在排序后才应用 `limit`。三个工具均返回原始的 `created_at` 文本。

导入会先将换行等 ASCII 控制字符替换为空格，再存储 frontmatter。
摘要排名反映这些规范化后的条目；AMA 导入往返不会保留控制字符。

用 `mem_import` 导入任务后，可先用 `memory_task_resume` 核对内容，再更新任务。
某个步骤里的制表符会变成空格，其他步骤仍然可见。如果旧版服务没有显示某个列表，
请先升级，再保存或关闭任务。只要列表仍在任务文件中，升级后即可读取，无需重新导入。
如果此前的更新已经删除了列表，请从完整的归档或其他副本中找回缺失的条目。

笔记开头的两条 Markdown `---` 分隔线之间可以是正文，而不是元数据。如果这段文字
或重复字段无法完整放进 AMA 元数据表，`mem_export` 会把整篇笔记存入 `content`，
并将 `frontmatter` 留空。已识别的字段仍可用于筛选导出。`overwrite` 自动创建的
备份也遵循此规则。如果旧归档已经缺失正文，请从原笔记或其他完整副本重新导出。

记忆仓根目录缺失时，导出返回错误，不会返回空归档。扫描和读取失败会包含相关的仓内相对路径，并尽力记录审计；记忆仓不可用时，审计记录也可能无法持久化。

如果无法遍历目录，或无法将 Markdown 文件读取为 UTF-8 文本，`mem_export` 会返回包含相关路径的错误，不会将不完整的 AMA 归档作为成功结果返回。请检查文件权限或编码后重试。按类别或来源筛选时仍需读取元数据，因此读取失败也可能阻止筛选导出。元数据目录和非 Markdown 文件仍不参与导出。

`category` 筛选条件匹配文件头中的 `category` 字段或 `facts/<category>/...` 下的类别目录。例如，存放在 `notes/lesson/` 下的笔记只有在文件头中标明 `category: lesson` 才会匹配 `lesson`。

Rust API 调用者使用 `ExportFilter.include_tasks = false` 时，会在遍历或读取前排除 `tasks/` 子树，因此不可读的任务目录或文件不会阻止所请求的导出。MCP `mem_export` 工具包含任务，并继续报告这些任务的读取或遍历错误。

`mem_import` 会在 `overwrite` 清空已有 Markdown 文件之前检查记忆和任务路径。
空路径、非 Markdown 路径、重复路径、绝对路径、遍历路径、保留路径及符号链接路径
会使本次导入跳过整库清空。合法条目仍逐项导入，也会替换同路径文件；非法条目列入
错误列表。`dry_run=true` 只执行校验，不写入，也不创建备份。
对于合法归档的覆盖导入，将被清空的普通 Markdown 文件可以转换为目录，例如将
`notes/old.md` 转换为目录以导入 `notes/old.md/new.md`。预览也会考虑这类转换；
符号链接祖先路径仍会被拒绝。

对合法归档执行清空之前，`overwrite` 会将 AMA 备份保存到
`<mount>/.anolisa/import-backup-<ULID>.json`，仅文件所有者可读。
导出、写入或同步失败会在清空和导入之前中止。备份与清空成功后，返回结果包含
`Backup:` 路径。若要恢复缺失的记忆，请在宿主机上读取该文件，将内容作为 `json_data`
传给 `mem_import`，并使用 `strategy="skip-existing"`；已有路径不会被替换。
备份会一直保留，直到手动删除。这不提供自动回滚：后续写入失败仍可能留下部分导入
结果。执行覆盖导入时请暂停其他写入方，以保持备份与导入状态一致。

### 错误码语义

| MCP 错误码 | 含义 |
|------------|------|
| `-32601` METHOD_NOT_FOUND | 当前 profile 隐藏了该工具 |
| `-32602` INVALID_PARAMS | 缺参或类型错 |
| `-32603` INTERNAL_ERROR | 服务端故障 |
| `isError: true` | 工具运行了但返回业务错误（路径不存在、被沙箱拒绝、大小超限等） |

---

## 核心特性

### 文件形态记忆

Agent 用路径组织记忆，与人类文件系统模型一致：

```
notes/day1.md
decisions/2026-05/db-pick.md
context/project-overview.md
```

命名空间内的目录结构：

```
~/.anolisa/memory/user-<uid>/        # mount root
├── README.md                        # 自动生成的概览
├── notes/                           # 自由形态笔记
├── decisions/                       # 用户自定义子目录
└── .anolisa/                        # OS 管理，Agent 不可写
    ├── manifest.toml                # 命名空间元数据
    ├── audit.log                    # JSONL 工具调用审计
    ├── index.db                     # FTS5 SQLite
    ├── snapshots/                   # tar.gz 归档 + sidecar
    ├── trash/                       # restore 时保留的旧条目
    └── git/                         # bare git 镜像（启用 git 后才有）
```

会话目录（tmpfs，权限 0700）：

```
/run/anolisa/sessions/<sid>/
├── meta.toml
├── log.jsonl
└── scratch/                         # 仅会话内草稿，通过 mem_promote 持久化
```

### 沙箱保护

每次文件打开通过内核级 `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS)` 锚定 mount root：

- 拒绝 `..` 路径穿越
- 拒绝符号链接（含调用中途的 symlink 替换；递归删除用 `fdopendir` + `fstatat(AT_SYMLINK_NOFOLLOW)` + `unlinkat`，让 swap 无法 race）
- 拒绝访问元数据目录（`.anolisa`、`.git`、`.gitignore` 由 `TargetIsReserved` 拒绝）
- `mem_snapshot_restore` 中 tar entry-type 过滤拒绝 `Symlink`/`Hardlink`/`Device`/`Fifo`
- payload 超大按 `max_*_bytes` 配置拒绝

**Mount 策略**：

| 策略 | 适用 | 行为 |
|------|------|------|
| `userland` | 任意环境 | mount 仅普通目录，沙箱由 `openat2` 强制 |
| `userns` | Linux ≥ 4.6 且允许 unprivileged user namespace | `unshare` 进入新 user+mount namespace，挂私有 tmpfs 再 bind-mount backing 目录；宿主侧进程看不到 `/mnt/memory/<ns>/` |
| `auto`（CLI 默认值） | 运行时探测 | 先尝试 `userns`，遇到可恢复的错误时回退到 `userland` |

可选的用户单元 `anolisa-memory@.service` 设置了 `MEMORY_MOUNT_STRATEGY=userland`。
该单元的系统调用过滤器可能在 `auto` 探测回退前用 `SIGSYS` 终止进程。
单元直接使用存储目录。请确保该目录可写，并将客户端连接到标准输入和标准输出。
使用 stdio MCP 客户端时，建议让客户端直接启动 `agent-memory serve`。

### 版本控制

可选自动 Git 提交（libgit2 vendored）：

```bash
MEMORY_GIT_ENABLED=true MEMORY_GIT_AUTO_COMMIT=true agent-memory
```

启用后 `mem_log` 暴露变更历史，配合 `mem_revert` 给 Agent 一个真正的"撤销"按钮。`mem_snapshot*` 提供 mount 范围的 tar.gz 时间点备份，独立于 git。

### 全文搜索

SQLite FTS5 BM25 索引。后台线程通过 `inotify` 监听 mount，事件经 200 ms debounce 聚合，每个文件的索引更新在事务中完成。分词器用 `trigram`（对 ≥3 字符的子串匹配友好）。trigram 分词器以 3 字符滑窗生成 token，因此少于 3 字符的查询词（如中文的"花名""小云"）不产生任何 token，本会静默命中为空；`memory_search` 会识别这种情况并回退到 `body LIKE '%term%'` 子串扫描，确保短 CJK 查询仍能召回。`IN_Q_OVERFLOW` 时自动触发全量 rescan。

启动或增量更新期间的索引写入失败会触发自动重扫；连续失败时，重试间隔从 1 秒
逐步翻倍，最大为 64 秒。恢复无需再次修改文件或重启服务。已知失败尚未恢复时，
`memory_search` 会报告 `search index is incomplete`，不会将空结果或不完整结果
作为成功返回。恢复后重试搜索，或通过 `mem_grep` 直接检索文件。若错误持续，
检查 index worker 告警中的失败路径与数据库错误；记忆文件仍可通过文件工具访问。

索引仅收录不超过 4 MiB、格式受支持的 UTF-8 文本文件。已索引的文件超过此限制或变为非 UTF-8 后，旧的文本和向量条目会被移除并记录日志，文件本身不变。默认 16 MiB 写入限制和单次追加限制不保证文件可被索引：多次追加仍可能使文件超过 4 MiB。请将大型记忆拆分为较小文件以保持可检索。

### 混合向量搜索

BM25 + 稠密向量混合检索，通过 RRF（Reciprocal Rank Fusion, k=60）融合排序。向量由可插拔 Embedding Provider 生成：

| Provider | 配置方式 | 说明 |
|----------|---------|------|
| OpenAI | `MEMORY_EMBEDDING_BACKEND=openai` + `MEMORY_OPENAI_API_KEY` | 调用 OpenAI Embeddings API |
| Ollama | `MEMORY_EMBEDDING_BACKEND=ollama` + `MEMORY_OLLAMA_BASE_URL` | 本地 Ollama 实例 |

`memory_search` 支持 `mode` 参数：`bm25`（默认）/ `vector`（余弦相似度）/ `hybrid`（RRF 融合）。未配置 embedding 时 `vector`/`hybrid` 自动降级为 BM25，不报错。

### 自动 Consolidation

服务关闭时自动从会话审计日志中提取原子事实（`mem_consolidate`），使用 6 条启发式规则（零 LLM 调用）识别高频路径、搜索模式等行为特征并持久化为结构化记忆。也可通过 `mem_consolidate` 工具手动触发。含情景记忆提取与冲突检测（BM25 阈值）。 编辑验证情景只有在搜索、首次读取、编辑和验证读取全部成功时才记为成功；任一步失败，即使最后读取成功，仍记为部分完成。

### 审计与可观测性

每次成功工具调用向 `<mount>/.anolisa/audit.log` 追加 JSONL，启用会话还写入 `/run/anolisa/sessions/<sid>/log.jsonl`。`audit.journald=true` 时 fan-out 到 systemd-journald，带结构化字段（`MESSAGE_ID`、`AGENT_MEMORY_TOOL` 等），便于 `journalctl --user-unit=anolisa-memory@<user>` 过滤。

---

## 配置

### 配置文件

默认位置：`~/.anolisa/memory.toml`。该文件可选；文件不存在时，Agent Memory
使用内置默认值。通过 `--config` 指定的文件必须存在：显式路径不存在时启动直接
失败，不会改用默认值。所有 struct 启用 `serde(deny_unknown_fields)`，配置项拼写错误
会直接导致加载失败；排序参数越界同样加载失败：`[memory.index].time_decay_lambda`
必须是有限且 ≥ 0 的数值，`[memory.index].time_decay_alpha` 必须是 0.0–1.0 之间的
有限数值，与 `MEMORY_INDEX_TIME_DECAY_*` 环境变量的校验范围一致。启动时会直接报出
出错的配置项与取值，而不是静默地反转搜索排序。最小配置：

```toml
[global]
user_id = "alice"

[memory]
profile = "advanced"           # basic | advanced | expert
max_read_bytes = 1048576       # 1 MiB
max_write_bytes = 16777216     # 16 MiB
max_append_bytes = 4194304     # 4 MiB

[memory.paths]
base_dir = "~/.anolisa/memory"

[memory.session]
base_dir = "/run/anolisa/sessions"
end_action = "discard"         # discard | keep

[memory.mount]
strategy = "auto"              # auto | userland | userns

[memory.index]
enabled = true
time_decay_lambda = 0.01       # 有限数值，≥ 0（0 表示关闭时间衰减）
time_decay_alpha = 0.3         # 有限数值，0.0–1.0
cold_after_days = 30
exclude_cold_on_search = true

[memory.audit]
journald = false

[memory.cgroup]
enabled = false
memory_max = "512M"

[memory.git]
enabled = false
auto_commit = true

[memory.consolidation]
enabled = true
max_facts = 20
min_tool_calls = 3
episodic_enabled = true
min_episode_steps = 3
max_episodes_per_session = 10
conflict_detection = true
conflict_bm25_threshold = -2.0

[memory.snapshot_reclaim]
enabled = true
# 产物删除前的最短保留时长（秒）。硬下限：60。
# TOML 配置低于 60 会导致启动失败；env 覆盖低于 60 则 warn 后忽略。
min_artifact_age_secs = 86400
```

启用 reclaim 后，挂载打开时的清扫还会删除 `.anolisa/snapshots/` 下超过保留时长的崩溃残留：不完整的 `*.partial` 归档、缺 sidecar 的归档、缺归档的 sidecar，以及 restore 中断遗留的隐藏 `.<id>.staging` 目录。崩溃 restore 的 staging 目录包含整棵挂载树拷贝，因此 reclaim 也是防止该故障模式吃满磁盘的机制。

同一次清扫还会删除 `.anolisa/` 根目录下残留的普通 `.memory-write-*.tmp`
文件，即使 `.anolisa/snapshots/` 尚不存在。文件的最后修改时间距今至少达到
`min_artifact_age_secs`（默认为 24 小时）才会被删除。此门槛也保护进行中的前台写入。
若写入在最后一次修改暂存文件后停滞超过该时限，另一个进程打开同一挂载时可能清扫该暂存文件。
写入会在提交时失败，原文件仍然保留。在 `[memory.snapshot_reclaim]` 中设置
`enabled = false` 可禁用整个挂载打开清扫，包括这项临时文件清理。

清扫还会修复损坏的 sidecar：当其归档结构完整（gzip 流完整，且所有条目均通过 restore 提取前运行的同一套检查：仅含普通文件与目录条目、无 `..` 路径穿越、无重名文件条目、无文件落在已提取路径上的冲突）时，从归档自身的元数据重新生成 sidecar。即使 sidecar 可以正常解析，归档超过保留时长后也会接受这些检查。无效归档会被删除，并在清扫汇总中单独计数；其 sidecar 超过自身保留时长后也会被删除。有效的快照对会被保留，元数据不会被重写。这项校验会在挂载打开时完整读取每个符合年龄条件的归档。

如果归档打开或读取失败，清扫会保留归档及其 sidecar，记录警告并计入校验失败次数。权限或存储访问失败不能证明归档损坏；恢复访问后，可重新打开挂载以重试校验。

`mem_snapshot_list` 会排除没有普通归档文件的条目，但不会执行完整性校验。名为 `<id>.tar.gz` 的目录不能使超龄 sidecar 一直保留：清扫会在 sidecar 超过保留时长后将其删除，并保留目录及其内容。

修复本身会把替换内容暂存为归档旁边的隐藏 `.memory-write-*.tmp` 文件；修复中途被强杀遗留的此类文件会在超过保留时长后被后续清扫删除。

### 环境变量

环境变量优先于 `config.toml`，配置文件优先于内置默认值。
挂载配置合法时，`--mount-strategy` 优先于 `MEMORY_MOUNT_STRATEGY`。
程序先加载配置，再应用命令行参数，因此该参数无法覆盖非法的环境变量值。

对于 `MEMORY_PROFILE`、`MEMORY_SESSION_END` 和 `MEMORY_MOUNT_STRATEGY`，
agent-memory 会去除首尾空白并忽略大小写。空值或纯空白值视为未设置，
沿用配置文件中的值或默认值。其他无法识别的非空值或非 UTF-8 输入会使程序
在创建挂载或打开会话前终止启动，退出码为 1。

| 环境变量 | 说明 | 默认 |
|----------|------|------|
| `USER_ID` | 用户标识（校验；非法值 warn 后忽略） | — |
| `MEMORY_PROFILE` | 工具档位（`basic`、`advanced` 或 `expert`） | advanced |
| `MEMORY_BASE_DIR` | 记忆仓根目录 | `~/.anolisa/memory` |
| `MEMORY_SESSION_DIR` | 会话根目录 | `/run/anolisa/sessions` |
| `MEMORY_SESSION_ID` | 固定当前会话 id（`mem_promote` 必须设） | 新生成 `ses_<random>` |
| `MEMORY_SESSION_END` | 会话结束动作（`discard` 或 `keep`） | discard |
| `MEMORY_MOUNT_STRATEGY` | `auto`（别名 `default`）、`userland`（别名 `home`）或 `userns`（别名 `user-ns` 和 `namespace`） | auto |
| `MEMORY_MAX_READ_BYTES` | 单次读取上限 | 1 MiB |
| `MEMORY_MAX_WRITE_BYTES` | 单次写入上限 | 16 MiB |
| `MEMORY_MAX_APPEND_BYTES` | 单次追加上限 | 4 MiB |
| `MEMORY_INDEX_ENABLED` | 启用 FTS5 索引 | true |
| `MEMORY_INDEX_TIME_DECAY_LAMBDA` | 时间衰减系数（有限值，≥0） | 0.01 |
| `MEMORY_INDEX_TIME_DECAY_ALPHA` | 时间权重占比（0–1） | 0.3 |
| `MEMORY_INDEX_COLD_AFTER_DAYS` | 冷数据归档天数 | 30 |
| `MEMORY_INDEX_EXCLUDE_COLD` | 搜索排除冷数据 | true |
| `MEMORY_AUDIT_JOURNALD` | fan-out 到 journald | false |
| `MEMORY_CGROUP_ENABLED` | 启用 cgroup 限制 | false |
| `MEMORY_CGROUP_MEMORY_MAX` | cgroup 内存上限 | 512M |
| `MEMORY_GIT_ENABLED` | 启用 git 版本控制 | false |
| `MEMORY_GIT_AUTO_COMMIT` | 自动提交 | true |
| `MEMORY_EMBEDDING_BACKEND` | embedding 后端（none/openai/ollama） | none |
| `MEMORY_OPENAI_API_KEY` | OpenAI API key（空时回退 `OPENAI_API_KEY`） | — |
| `MEMORY_OPENAI_MODEL` | OpenAI embedding 模型 | text-embedding-3-small |
| `MEMORY_OPENAI_BASE_URL` | OpenAI 兼容服务地址 | https://api.openai.com |
| `MEMORY_OLLAMA_MODEL` | Ollama embedding 模型 | nomic-embed-text |
| `MEMORY_OLLAMA_BASE_URL` | Ollama base URL | http://localhost:11434 |
| `MEMORY_CONSOLIDATION_ENABLED` | 启用自动 consolidation | true |
| `MEMORY_CONSOLIDATION_MAX_FACTS` | 每次最多提取事实数 | 20 |
| `MEMORY_CONSOLIDATION_MIN_CALLS` | 最少调用次数门槛 | 3 |
| `MEMORY_EPISODIC_ENABLED` | 情景记忆提取 | true |
| `MEMORY_MIN_EPISODE_STEPS` | 情景最少步骤数 | 3 |
| `MEMORY_MAX_EPISODES` | 每会话最多情景数 | 10 |
| `MEMORY_CONFLICT_DETECTION` | 冲突检测 | true |
| `MEMORY_CONFLICT_THRESHOLD` | BM25 冲突阈值 | -2.0 |
| `MEMORY_SNAPSHOT_RECLAIM_ENABLED` | 挂载打开时清理快照残留和原子写入遗留的临时文件 | true |
| `MEMORY_SNAPSHOT_RECLAIM_MIN_AGE` | 产物删除前的最短保留时长（秒）；低于 60 秒下限的值 warn 后忽略（TOML 配置低于 60 则启动失败） | 86400 |

数据存储：`~/.anolisa/memory/<namespace>/`。

### Profile 含义

Profile 是 UX 提示而非安全边界，但在 `tools/list` 和 `tools/call` 两层校验：

- **basic** —— 38 个工具全部展示；弱模型也能用 Tier B 的结构化 API。
- **advanced**（默认）—— 38 个工具全部展示；强模型应优先使用 Tier A 文件操作。
- **expert** —— 隐藏 Tier B（`memory_search`、`memory_observe`、`memory_capture`、`memory_get_context`、`mem_consolidate`、`memory_forget`、`memory_consent`），`tools/call` 调用会以 `METHOD_NOT_FOUND` 拒绝。熟练操作文件系统的前沿模型只需 Tier A 与 Tier C.

`expert` 面向直连 MCP 的客户端——它们自己驱动 Tier A 文件工具。OpenClaw 适配器在插件加载阶段就会拒绝
`plugins.entries["memory-anolisa"].config.profile = "expert"`：它为宿主 memory 契约注册的 4 个工具有
3 个使用 Tier B MCP 方法（`anolisa_memory_search` → `memory_search`、`memory_observe`、
`memory_get_context`），替 agent 调用
`memory_search` 的两条路径（每轮 prompt 前的自动召回、`corpus=all` 语料补充）同样属于 Tier B。
若把该档位透传下去，memory slot 会照常加载，但上述调用全部返回 `METHOD_NOT_FOUND`；因此适配器选择
在启动时失败并说明原因。

### Embedding 配置

在 TOML 中选择 `backend` 后，可不设置 `MEMORY_EMBEDDING_BACKEND`，从而保留该
provider 的文件配置。对应的 `MEMORY_OPENAI_*` 或 `MEMORY_OLLAMA_*` 变量只覆盖
已提供的字段；例如只需设置 `MEMORY_OPENAI_API_KEY` 即可提供密钥，无需重复选择后端。
直接运行服务时，有效密钥为空仍会回退到 `OPENAI_API_KEY`；OpenClaw 适配器转发
带前缀的变量，不转发这个通用变量。显式设置 `MEMORY_EMBEDDING_BACKEND` 时保留
原有行为：provider 字段来自环境变量或 provider 默认值，不继承 TOML 中的值。
仅设置字段变量不会激活原本配置为 `none` 的后端。

未设置是指变量不存在：请从环境中移除 `MEMORY_EMBEDDING_BACKEND`，而不是将其设为
`""`。空值或未知后端选择器会保留 TOML 配置，并忽略 provider 字段覆盖。字段变量的
空字符串仍属于已提供的覆盖值，会替换对应的 TOML 值。例如，`MEMORY_OPENAI_API_KEY=""`
会清除文件中的密钥，随后使用通用密钥回退，或让 embedding 保持禁用。空模型名可能导致
请求失败。`MEMORY_OPENAI_BASE_URL=""` 会选择公共默认地址 `https://api.openai.com`，
而不是 TOML 中的地址，因此请求会发往公共服务而非文件中配置的代理。
`MEMORY_OLLAMA_BASE_URL=""` 会让服务地址保持为空，请求构造 URL 时失败。
若要保留文件中的字段值，请移除对应环境变量。

在准备好受控的重新嵌入方案前，已有索引应继续使用生成其向量的模型；即使维度相同，不同
模型的向量语义也可能不兼容。重启不会重新嵌入已有向量，`mem_index_refresh` 也只刷新
`MEMORY.md` 目录索引。[维度变化恢复方案](https://github.com/agentic-os-org/ANOLISA/pull/4077)
另行跟踪，本次配置修复不实现该能力。恢复旧模型设置也不会撤销已经使用新模型生成的向量。

```toml
[memory.embedding]
backend = "openai"                # 或 "ollama"
api_key = ""                      # 空时自动读 OPENAI_API_KEY 环境变量
model = "text-embedding-3-small"
# Ollama: backend = "ollama", model = "nomic-embed-text", base_url = "http://localhost:11434"
```

---

## 适用场景

- Agent 跨会话持久化笔记和决策（Claude Code、Cursor、Continue、自研 rmcp 客户端等）。
- 多 Agent 系统中 Agent A 写、Agent B 读的笔记跨进程共享。
- 操作审计和状态恢复（`mem_log`、JSONL 审计、journald、`mem_revert`、`mem_snapshot_restore`）。
- "先草稿、决定后才持久化"的多回合模式（`mem_promote` 从 session scratch 复制到持久化仓）。

---

## SDK / 客户端开发指南

### Python（官方 `mcp` SDK）

```python
import asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    server = StdioServerParameters(
        command="/usr/bin/agent-memory", args=[],
        env={"USER_ID": "alice"},
    )
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print([t.name for t in tools.tools])
            result = await session.call_tool(
                "mem_write",
                {"path": "notes/from-python.md", "content": "hello"},
            )
            assert not result.isError

asyncio.run(main())
```

### TypeScript（`@modelcontextprotocol/sdk`）

```typescript
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const transport = new StdioClientTransport({
  command: "/usr/bin/agent-memory", args: [],
  env: { USER_ID: "alice" },
});
const client = new Client({ name: "my-app", version: "1.0.0" }, {});
await client.connect(transport);
const result = await client.callTool({
  name: "mem_grep",
  arguments: { pattern: "TODO", recursive: true, max: 50 },
});
```

### Rust（`rmcp`）

```rust
use rmcp::transport::child_process::ChildProcessTransport;
use rmcp::ServiceExt;

let transport = ChildProcessTransport::new(
    tokio::process::Command::new("/usr/bin/agent-memory"),
).await?;
let client = ().serve(transport).await?;
let tools = client.list_tools(Default::default()).await?;
```

### Promote 工作流（多回合模式）

1. 每次 Agent 运行设 `MEMORY_SESSION_ID=<sid>` 和 `MEMORY_SESSION_DIR=/run/anolisa/sessions`。
2. Agent 把草稿写到 `/run/anolisa/sessions/<sid>/scratch/`。
3. Agent 决定"这条值得保留"时调用 `mem_promote` 复制到持久化仓，保留 scratch 中的原文件。

---

## 功能测试与验证

### 自动化测试

```bash
cd src/agent-memory
cargo fmt --check
cargo clippy -- -D warnings
cargo test                              # 全部 suite
cargo test --test e2e_agent_test        # 工具 E2E
cargo test --test mcp_integration_test  # 协议层
cargo test --test linux_userns_test -- --ignored  # 需 unprivileged userns
make smoke                              # 一键端到端冒烟
```

CI 跑 `fmt --check` + `clippy -D warnings` + `cargo test`，Rust 锁定 1.89。

### 交互式 `mcp-harness`

在 Linux 上先构建服务端，再让测试工具使用刚构建的二进制文件。如果不指定
`--binary`，测试工具会从 `PATH` 查找 `agent-memory`，可能启动的是另一个版本。

```bash
cd src/agent-memory
cargo build --locked --bin agent-memory --target-dir target
data_dir=$(mktemp -d)
cargo run --locked --example mcp-harness -- "$data_dir" --binary ./target/debug/agent-memory
```

| 命令 | 说明 |
|------|------|
| `list` | 列出当前可见工具 |
| `call <tool> <json_args>` | 调用工具 |
| `help` | 帮助 |
| `quit` | 退出 |

若要运行预置场景而不是进入交互模式，在最后一条命令后加上 `--scenario full`、
`--scenario git` 或 `--scenario promote`。`git` 场景会自动启用 Git 版本管理。
加上 `--verbose` 可打印原始 JSON-RPC 消息。

### 直发 JSON-RPC（协议级调试）

```bash
mkdir -p /tmp/mem-test/__sessions__
MEMORY_BASE_DIR=/tmp/mem-test \
MEMORY_SESSION_DIR=/tmp/mem-test/__sessions__ \
MEMORY_MOUNT_STRATEGY=userland \
USER_ID=tester \
agent-memory
```

握手 + 工具调用：

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"manual","version":"1.0"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"mem_write","arguments":{"path":"test.md","content":"hello"}}}
```

### 沙箱越界验证

```json
{"name":"mem_read","arguments":{"path":"../../etc/passwd"}}
```
→ `isError: true`，消息 `path outside mount root`。

```json
{"name":"mem_write","arguments":{"path":".anolisa/audit.log","content":"x"}}
```
→ `isError: true`，消息 `target is reserved`。

---

## 故障排查

### 诊断工具

```bash
# 组件级诊断（按输出的 fix plan 手动处理）
anolisa doctor agent-memory

# 适配器状态
anolisa adapter status agent-memory

# 启动调试
RUST_LOG=agent_memory=debug agent-memory
```

### 常见问题

| 症状 | 可能原因 | 处理 |
|------|----------|------|
| 启动报 `unshare(NEWUSER\|NEWNS): EPERM` | unprivileged user namespace 被禁 | `sysctl kernel.unprivileged_userns_clone=1`，或 `MEMORY_MOUNT_STRATEGY=userland` |
| `tmpfs /mnt: EBUSY` | 新 namespace 中 `/mnt` 已被占用 | 重启进程 |
| macOS / Windows `cargo build` 报 `libsystemd`/`nix` 错 | 宿主非 Linux | `make remote-build` / `remote-test` |
| `tools/call memory_search` 返 `METHOD_NOT_FOUND` | `MEMORY_PROFILE=expert` 隐藏 Tier B | 切回 `advanced`，或直接用 Tier A |
| 配置项 typo 被悄悄忽略 | — | 现已硬失败，看启动 stderr 报错并修正 |
| 启动时退出码为 1，或进程管理器反复重启服务 | `MEMORY_PROFILE`、`MEMORY_SESSION_END` 或 `MEMORY_MOUNT_STRATEGY` 值非法 | 查看 stderr 中的变量名、实际值和允许值。在启动配置中修正或取消设置该变量，再重启服务。 |
| `mem_log` 报告 Git 版本控制已禁用 | Git 版本控制已禁用 | 设置 `MEMORY_GIT_ENABLED=true` |
| 写入后 `mem_log` 返回 `[]` | 没有符合查询条件的提交 | 检查路径过滤条件，以及写入内容是否已提交 |
| 索引检索对刚写入的内容查不到 | 还在 200 ms debounce 窗口内 | 重试，或用 `mem_grep`（直接走文件系统正则，不依赖索引） |
| 启动警告 `index unavailable` 并包含 `duplicate column name`，之后检索一直不可用 | 旧版在多个客户端同时打开同一索引时可能重复执行数据库迁移 | 更新 agent-memory，等待其他客户端启动完成后重启受影响的 MCP 客户端，并保留记忆文件。若仍有同样警告，检查索引的 schema；旧竞态已经造成的不一致索引可能需要修复 |
| `mem_promote` 报 `session not found` | `MEMORY_SESSION_ID`/`MEMORY_SESSION_DIR` 未设或 scratch 不存在 | 见 Promote 工作流 |
| OpenClaw 插件未加载 | `openclaw` CLI 不在 PATH | 安装 OpenClaw 后重跑 `install.sh` |
| OpenClaw 调用了宿主记忆后端或报告 `plugin tool name conflict` | 插件包、gateway/会话未更新，或提示词仍使用旧工具名 | 更新插件、重启 gateway、开始新会话，并使用 `anolisa_memory_search` / `anolisa_memory_get` 访问 ANOLISA 记忆 |
| install.sh 报 `Plugin "memory-anolisa" requires capability consent` | OpenClaw >= 2026.8.1 的能力同意门禁；安装参数探测失败、设置了 `AGENT_MEMORY_ACCEPT_CAPABILITIES=0`，或脚本早于修复版本 | 查看安装输出中的探测 WARNING 或 opt-out 拒绝行；升级 agent-memory、取消该环境变量，或手动执行 `openclaw plugins install <插件目录> --force --accept-capabilities`。被拒绝授予且遭门禁拦截的安装以退出码 3 结束；若 OpenClaw 调整拒绝文案，脚本会退回退出码 1 并附带 opt-out 提示 |
| install.sh 报安装目标目录不可写 | `${OPENCLAW_STATE_DIR}/extensions`（或其最近的已存在父目录）对运行脚本的用户不可写，OpenClaw 的 `mkdir extensions/memory-anolisa` 因此以 `EACCES` 失败 | 修正该目录的属主/权限——或把 `OPENCLAW_STATE_DIR` 指向可写的 state 目录——后重跑。这是文件系统权限失败，不是策略拒绝：不要为此放宽 `security.installPolicy` |
| install.sh 在把 `--dangerously-force-unsafe-install` 标注为 deprecated no-op 的宿主上安装失败 | OpenClaw 2026.6.5 及之后已无安装期扫描，脚本没有传递覆盖参数，也就无法影响该宿主的安装期安全；原因在 `openclaw` 自己的输出里 | 阅读脚本提示上方的 CLI 输出。只有当它点名 `security.installPolicy` 时，需要放宽的才是这条运维自有策略——重跑脚本或设置 `AGENT_MEMORY_SAFE_INSTALL` 都无法覆盖它 |
| install.sh 报安全扫描拦截了插件 | OpenClaw 2026.6.1 及更早版本在安装期扫描插件源码，把插件用于 MCP 传输的 `child_process.spawn` 判为危险 | 取消 `AGENT_MEMORY_SAFE_INSTALL`，让脚本传递它原本被拒绝的覆盖参数，或升级 OpenClaw |
| 手动 dnf 操作后 system 状态不同步 | — | `sudo anolisa --install-mode system repair agent-memory`；仅在为仍存在的 RPM 重建记录时使用 system-scoped `forget` / `adopt` |

深入排查：`RUST_LOG=agent_memory=debug` 启动，检查服务端 stderr 与 `<mount>/.anolisa/audit.log`。

---

**许可证**：Apache-2.0
**版本**：0.2.10
**文档版本**：2.0（对齐 ANOLISA-design user-guide 结构）
