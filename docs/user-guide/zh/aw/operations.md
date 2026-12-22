# 日常维护

[English](../../en/aw/operations.md)

本页介绍如何查看和停止 AW 服务、检查本地 Provider 安装完整性、执行升级或卸载，以及排查常见运行故障。

## 查看状态与停止

> [!IMPORTANT]
> 停止 AW 服务前，先退出所有共享 `$HOME/aw/aw.yaml` 的 Agent。外部 `agent-sec-core` 与 AgentSight 服务由各自生命周期独立管理。

1. 查看运行实例与 Provider 摘要，并在结束使用后停止本地服务。

   ```bash
   aw service status --config "$HOME/aw/aw.yaml"
   aw inspect --config "$HOME/aw/aw.yaml" --json
   aw service stop --config "$HOME/aw/aw.yaml"
   ```

2. 再次执行 `aw service status --config "$HOME/aw/aw.yaml"`，确认服务已退出。

### 常驻 Scope 健康状态（`scope_validity` 与 `resident_scopes`）

常驻 Pi、Claude SDK、Qoder SDK 与 QwenPaw 任务在 `aw service status` 中输出 `instances[].scope_validity`，`aw inspect --json` 在 `service.resident_scopes` 中汇总 `native_alive`、`ready`、`failed`、`pending` 与 `unmonitored` 计数（旧版服务不提供时为 `null`）。

- `native_alive` 表示 worker 存活；`covered_bridge` 表示受监测的 AW 通路状态。
- 空闲巡检在上次检查结束 2 秒后执行；连续 15 秒未成功检查时，服务阻止该 Scope 执行。
- 若 `covered_bridge` 变为 `failed`，AW 阻断该任务覆盖范围内的调用，健康的兄弟任务不受影响。排空并关闭失败任务后创建新受管任务；若原生清理无法确认，重启任务 owner。AW 不会自动重放失败调用。

QwenPaw 原生前置 Hook 拒绝工具调用时，工具不会执行。结果检查完成后，Agent 可继续当前回复。
详见 [QwenPaw 常驻行为](../../../developer-guide/zh/aw/agents/qwenpaw.md)。

## 检查安装

沿用安装时的 `AW_EXTENSION_PREFIX` 检查本地 Provider 扩展清单与文件完整性：

```bash
aw list --installed --prefix "$AW_EXTENSION_PREFIX"
aw doctor --prefix "$AW_EXTENSION_PREFIX"
```

- `aw list` 读取已记录的 Provider 扩展。
- `aw doctor` 检查缺失、被修改或权限异常的文件（正常退出码为 `0`；异常退出码为 `1` 并列出受影响路径）。

AW CLI 与后端组件仍由各自原安装程序或 OS 包管理器维护。

## 升级与卸载

### 升级 AW 与本地 Provider 扩展

1. 退出全部 Agent，使用旧版 `aw` 二进制和原配置停止服务。
2. 备份配置文件与状态目录。
3. 通过原安装方式升级 AW CLI 与后端，并将新 Provider 包[安装](installation.md)到新的扩展前缀。
4. 使用新路径和新状态目录生成配置，通过一次实际工具调用验证生效。
5. 验证通过前保留旧安装与备份。

> [!WARNING]
> **回退前必做**：切回旧版 `aw` CLI 前，必须先用**新版** CLI 卸载新前缀下的 `v1alpha2` Provider 扩展。旧版 CLI 会校验整个共享用户包数据库，只要残留任何 `v1alpha2` 记录，查询或卸载旧前缀也会失败。清理完新记录后，再停止新服务并恢复旧路径与配置。

含 `.aw-packages` 的旧前缀可继续保留在共享用户数据库中，不影响安装新前缀。请加 `--prefix "$AW_EXTENSION_PREFIX"` 检查新安装（全局 `doctor` 仍会提示旧元数据不受支持；管理旧前缀需使用旧版 CLI）。

### 卸载本地 Provider 扩展

卸载前先停止持有包文件的 AW 进程。root 管理的扩展须使用 `sudo` 和显式 `--scope system`。

1. 移除 `$AW_EXTENSION_PREFIX` 中所有已登记扩展（在 `uninstall` 后指定精确包 ID 可仅卸载指定包）：

   ```bash
   aw uninstall --prefix "$AW_EXTENSION_PREFIX" --yes
   ```

   外部配置、审计日志、Agent 数据、AW CLI 与后端服务均保留不动。

2. 若 `aw doctor` 或 `aw uninstall` 提示文件被修改或缺失，使用 `--keep-changed` 预览并仅移除未变化文件：

   ```bash
   aw uninstall --prefix "$AW_EXTENSION_PREFIX" --keep-changed --dry-run
   aw uninstall --prefix "$AW_EXTENSION_PREFIX" --keep-changed --yes
   ```

   预览输出 `KEEP PATH`，卸载完成输出 `KEPT PATH`。保留的修改文件、权限、文件类型及符号链接转由用户管理；重新安装到同一前缀前需移走冲突路径，或改用新前缀。剩余依赖、权限错误和不安全目录仍会阻止卸载。

3. 若报告 `needs_recovery`，停止所有包写入操作并按[包恢复步骤](../../../developer-guide/zh/aw/reference/packages.md)处理。

## 数据与排错

`state_dir/journal` 保存 AW 调用元数据。Tokenless 的文本留存控制见[数据与隐私](tokenless.md#数据与隐私)。

`aw-service` 合计保留最近释放的 4,096 条普通审计链和观察审计链。
服务会自动删除超出窗口的旧链及对应的 shadow 记录，重启恢复时也会执行清理。
尚未释放的活跃链和用于请求去重的生命周期幂等回执不计入此上限。
恢复时，服务还会保留未闭合的链以及无法识别或校验失败的记录。

如需长期留存，请定期运行 [`aw audit-export`](../../../developer-guide/zh/aw/reference/cli.md#公共审计导出)。
在链被淘汰前，将每页导出结果保存到日志目录之外。
如果服务在导出完成前删除了该链，下一次用该链的游标读取时会返回 `history_missing`。

| 现象 / 条件 | 原因 | 处理动作 |
| --- | --- | --- |
| 校验通过，但 `aw run` 启动失败 | Agent 版本不符、路径缺失或 Provider 配置有误 | 核对报错指出的 Agent 版本、可执行文件路径与 Provider 配置。 |
| Claude Python SDK 预检报 `command execution deadline exceeded` | Python 启动缓慢或 APM 自动插桩耗时过长 | 检查所配解释器环境的启动耗时与 APM 初始化设置。 |
| 配置修改未生效 | 旧 AW 服务仍在运行 | 退出 Agent，用原配置执行 `aw service stop`，再重新启动。 |
| 报配置或目录权限不安全 | 属主不符、组/其他用户可写或存在符号链接 | 改用当前用户所有、无符号链接的私有目录。 |
| 服务协议不匹配 | 运行中服务与当前 CLI 版本不一致 | 用旧版 `aw` 停止服务，再统一使用新版 `aw`。 |
| 强制退出后残留 socket | 上一次服务异常退出 | 在原私有状态目录重启。AW 会回收当前用户所有且拒绝连接的端点，并按保留上限清理日志。 |
| 报 `native_event_limit` | 受管 Agent 达到单实例事件上限 | 重启 AW 管理的 Agent 实例（仅新建原生会话不会重置计数）。 |
| Tokenless 统计为空 | 未触发受支持工具调用，或已关闭录制 | 触发一次文本工具调用，并检查 `TOKENLESS_STATS_ENABLED`。 |

### 运行时探测时限与环境隔离

- **Python 发现探测**：AW 探测脚本通过私有管道返回版本 JSON（单独捕获 stdout，超字节上限时中止）。仅在发现阶段，AW 设置 `OTEL_SDK_DISABLED=true` 并移除 `PYTHONPATH` 中以 `opentelemetry/instrumentation/auto_instrumentation` 结尾的目录；业务进程保持原环境。Hermes 在应用环境中读取 dotenv、插件选择和 Hook 回调时限。
- **QwenPaw 版本探测**：先静态检查生成的控制台入口脚本，无法静态读取时回退执行 `--version`（stdout 仅可输出 `QwenPaw, version <version>`），共享 5 秒时限。
- **Claude Python SDK 与 AgentScope 探测**：`aw run` 与 `aw instance prepare` 为版本探测预留 15 秒；内置 Claude CLI `--version` 限时 4 秒；启用 `security.violation` 时另增 15 秒指纹探测时限。

使用 `aw --help`、`aw commands` 与 `aw completion bash`（或 `zsh`、`fish`）查询命令与补全。自动化 JSON 报告见 [CLI 参考](../../../developer-guide/zh/aw/reference/cli.md)，持久化与容量规划见[部署指南](../../../developer-guide/zh/aw/deployment/lifecycle.md)。
