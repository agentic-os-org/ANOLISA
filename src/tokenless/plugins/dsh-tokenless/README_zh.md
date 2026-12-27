# `@anolisa/dsh-tokenless`

[English](./README.md)

面向 DeepSeek Harness（DSH）的自包含 [Tokenless](../../README.md) 插件包。用户只需安装并启用一次，即可获得工具响应自动压缩、可选内嵌 RTK 命令优化建议、兼容只读沙箱的原文恢复、本地 SQLite 统计持久化、运行状态诊断、按 Agent 隔离的存储清理以及原生 DSH Web UI 统计面板，无需额外安装 ANOLISA、Tokenless CLI 或 RTK，安装与运行期间不联网下载任何组件。

## 环境要求

- DeepSeek Harness（DSH）`>=0.2.0 <0.4.0`（已基于 `@deepseek-ai/dsh@0.3.0-rc.4` 实测）
- 插件自身要求 Node.js `>=22.0.0`（仅使用内置 `node:sqlite` 与 `node:zlib`，零运行时 npm 依赖；注：`@deepseek-ai/dsh@0.3.0-rc.4` 自身声明 `^24.22.3 || >=26.13.1`）
- 使用 `dsh plugin` 安装或卸载时需在 `PATH` 中提供 `pnpm`（DSH 会将 `dsh plugin` 参数转发给 `pnpm`）
- 通用包内置以下 5 个平台的 Tokenless CLI（含内嵌 RTK）：
  - `darwin-arm64`（macOS Apple Silicon）
  - `darwin-x64`（macOS Intel）
  - `linux-arm64`（Linux aarch64，glibc）
  - `linux-x64`（Linux x86_64，glibc）
  - `win32-x64`（Windows x86_64）

## 安装

将构建产出的通用插件包直接安装到 DSH profile（支持离线安装，不修改全局 `PATH` 或用户已有的全局 `tokenless`）：

```bash
dsh plugin --profile web add ./anolisa-dsh-tokenless-0.9.9.tgz
```

如在无 Web UI 的 headless / TUI profile 中仅启用后台压缩：

```bash
dsh plugin --profile headless add ./anolisa-dsh-tokenless-0.9.9.tgz
```

首次启动时，插件会在后台异步将当前平台的内置 CLI 原子解压至 `<DSH_HOME>/cache/anolisa-tokenless/bin/<version>-<platform>-<arch>/`，校验压缩包与二进制 SHA-256 及 `--version`，并设置可执行权限。初始化完成前，所有工具调用会直接放行、不阻塞 DSH 正常使用；后续重启直接复用已校验的缓存二进制。

## 功能说明

- **自动压缩**：内置 CLI 就绪后默认启用。直接复用上游 DSH 适配器（`src/tokenless/adapters/tokenless/dsh/dist/index.js`）与 Tokenless Core，对符合条件的命令输出、工具响应与结构化命令错误进行压缩。关闭统计面板或处于 headless profile 时，后台压缩仍正常运行。
- **原文恢复**：注册静态宿主工具 `tokenless_retrieve`（对应 Protocol v2 `RecoveryMethod::Tool`），并在 `agent/pre-step` 中增量扫描模型可见的恢复标记。恢复命令在 Host 进程内直接调用内置 CLI 与当前会话数据目录，因此在无全局 `tokenless`、只读沙箱以及插件重启/升级后均可正常恢复原文。
- **可视化统计面板**：在 DSH 左侧导航栏点击 **Tokenless** 打开（通过 `sidebar.panellist` 与 `main` keyed slot 原生注册）。支持今天 / 近 7 天 / 全部切换、核心节省指标（含 128K 等效上下文数）、连续堆叠柱状趋势图（悬停查看详情、点击柱子筛选时段）、会话排序（最近 / 省最多，持久化记忆）、搜索（标题 / 项目 / 分支 / ID / 内容片段）、分页加载、展开懒加载调用明细、跳转 DSH 原始会话、右侧原文对比抽屉（复制、分段展开、原文已裁剪提示、复制对比摘要）以及导出 Markdown 报告。
- **权限隔离**：统计查询、诊断与存储清理接口仅通过 DSH 精确 Fetch 路由 `/api/tokenless/rpc` 暴露（由 DSH 强制校验 `owner` 身份），不会注册为模型可调用工具。

## 配置项

可通过 DSH profile 的 patch 文件覆盖 `anolisa-tokenless` 节点配置（例如 `dsh --profile web --patch ./tokenless.patch.yml`）：

```yaml
- id: anolisa-tokenless
  config:
    rtkEnabled: true
```

以下字段均为可选：

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `responseCompressionEnabled` | `boolean` | `true` | 是否启用 PostTool 自动压缩。 |
| `rtkEnabled` | `boolean` | `false` | 是否启用 PreTool RTK 重试建议（`deny` + `[tokenless:rewrite] Re-execute as: ...`）。 |
| `agentId` | `string` | `"dsh"` | 写入与查询/清理 `stats.db` 时使用的 `agent_id`。 |
| `recoveryMode` | `"auto" \| "tool" \| "shell" \| "none"` | `"auto"` | 恢复能力声明，`auto` 优先使用 `tokenless_retrieve`。 |
| `timeoutMs` | `number` | `3000` | 单次 `tokenless compress` 调用超时时间（毫秒）。 |
| `maxBuffer` | `number` | `2097152` | `pre_tool` / `post_tool` 最大输出缓冲（字节；`retrieve` 至少 16 MB）。 |
| `tokenlessBin` | `string` | 内置 CLI | 手动指定 CLI 路径（同时支持 `TOKENLESS_BIN`），不会从 `PATH` 回退查找。 |
| `dataDir` | `string` | `<session.cwd>/.tokenless` | 覆盖状态目录（同时支持 `TOKENLESS_DATA_DIR`）。 |
| `statsDb` | `string` | `<dataDir>/stats.db` | 覆盖 `stats.db` 路径（同时支持 `TOKENLESS_STATS_DB`）。 |
| `stashDb` | `string` | `<dataDir>/stash.db` | 覆盖 `stash.db` 路径（同时支持 `TOKENLESS_STASH_DB`）。 |
| `includeDefaultHome` | `boolean` | `true` | 统计发现时是否包含 `~/.tokenless/stats.db`（仍严格按 `agentId` 过滤）。 |

`~/.tokenless/config.json` 中的 `compression_enabled`（设为 `false` 时进入 dry-run 模式）、`stats_enabled` 及对应环境变量 `TOKENLESS_COMPRESSION_ENABLED`、`TOKENLESS_STATS_ENABLED` 仍由 Tokenless Core 生效，并会在面板与诊断弹窗中如实展示。

## 数据存储与统计范围

- 默认在会话工作目录下使用 `.tokenless/{stats.db,stash.db}`（自动写入 `.gitignore` 含 `*`）。
- 面板按显式覆盖路径、DSH `workspaceRegistry`、DSH `sessionPersistence`、插件维护的已观察目录清单（`<DSH_HOME>/plugins/anolisa-tokenless/workspaces/`）、当前工作目录以及可选 `~/.tokenless/stats.db` 发现数据库；不会扫描整台机器，通过 `(dev, ino)` / `realpath` 去重，并严格按 `agent_id` 过滤。
- 统计排除 `dry-run` / `dryrun` 与未产生实际节省的记录，按 `sum(saved) / sum(before)` 计算节省率，并对同 `(session_id, tool_use_id)` 中内容衔接的多阶段记录折叠去重，避免重复计算。
- 存储清理支持 5 项操作（裁剪 30 天前原文、裁剪全部原文、删除 30 天前记录、删除 90 天前记录、清空全部 DSH 记录），清理前先预览影响范围并要求确认，仅修改 `agent_id` 匹配行，不删除共享数据库文件、不影响其他 Agent 记录，也不修改 `stash.db`。

## 升级、禁用与卸载

- **升级**：使用 `dsh plugin --profile <name> add ./anolisa-dsh-tokenless-<new>.tgz` 安装新版本。新 CLI 解压至独立版本目录 `<new>-<target>`；旧版本目录 `<old>-<target>` 会保留在 `${DSH_HOME:-$HOME/.dsh}/cache/anolisa-tokenless/bin/` 中，以免影响同机共享 `DSH_HOME` 的其他运行中 profile，确认不再使用后可手动删除。
- **禁用 / 重新启用**：在 DSH 插件管理界面或命令行禁用/启用即可，所有 hook、工具、RPC 路由与前端 slot 会自动释放，已有统计数据不受影响。
- **卸载**：执行 `dsh plugin --profile <name> remove @anolisa/dsh-tokenless`。工作区 `.tokenless/stats.db` 与 `stash.db` 会保留；如需一并删除插件缓存与工作区索引，可执行：

```bash
rm -rf "${DSH_HOME:-$HOME/.dsh}/cache/anolisa-tokenless" \
       "${DSH_HOME:-$HOME/.dsh}/plugins/anolisa-tokenless"
```

## 构建与升级 Tokenless 版本

构建不依赖 `npm install`，仅需 Node.js `>=22`、`tar` 与 `python3`（或 `unzip`）：

```bash
# 自动选择最新稳定版 tokenless/v* 并构建通用 .tgz 安装包
./scripts/build.sh --version latest

# 指定 Tokenless 版本
./scripts/build.sh --version 0.9.9

# 离线构建（复用本地缓存或预下载目录与本地 ANOLISA 源码）
./scripts/build.sh --version 0.9.9 --anolisa-dir /path/to/ANOLISA --prebuilt-dir /path/to/archives --offline

# 仅构建当前宿主平台（使用 cargo 本地编译）并指定输出目录
./scripts/build.sh --version 0.9.9 --targets linux-x64 --build-local --output-dir /tmp/out --cache-dir /tmp/cache
```

后续升级 Tokenless 上游版本时，只需重新执行 `./scripts/build.sh --version <新版本>`（或 `--version latest`），脚本会自动完成版本解析、源码获取/复用、预编译产物下载与 SHA-256 校验、二进制头与宿主版本校验、gzip 压缩与清单生成、前端打包、许可证与第三方声明收集、自动化测试以及 `.tgz` + `.sha256` 打包。默认情况下，`build.sh` 始终使用检测到的本地 ANOLISA 源码树（`--version latest` 不会静默替换当前分支的适配器）；如需下载指定 tag 源码包，请显式传入 `--fetch-source --source-sha256 <sha256>`。使用 `--version latest` 时可设置 `GITHUB_TOKEN`（或 `GH_TOKEN`）避免 GitHub API 匿名限流。缓存目录与 `--prebuilt-dir` 中的每个发布包都必须附带对应的 `.sha256` 校验文件；指定 `--build-local` 时，当前宿主平台始终从 `--anolisa-dir` 本地编译（优先于缓存或预下载包），并先通过 `src/tokenless/packaging/build/setup-rtk.sh` 准备并校验 `src/tokenless/third_party/rtk`（与 `--offline` 联用时请先预先运行该脚本，且 `cargo build` 会自动传入 `--offline`）。

## 运行测试

```bash
# 运行全部单元测试、集成测试、前端包测试与 .tgz 冒烟测试
TOKENLESS_BUILT_PACKAGE=./out/anolisa-dsh-tokenless-0.9.9.tgz node --test ./test/*.test.mjs

# 在仓库根目录运行上游精简 DSH 适配器兼容测试
bash src/tokenless/tests/test-dsh-adapter.sh
```
