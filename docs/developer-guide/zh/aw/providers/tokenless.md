# Tokenless Provider 接入参考

[English](../../../en/aw/providers/tokenless.md)

本页说明如何在 Qoder CLI/SDK、OpenClaw、QwenPaw、Hermes、Pi、AgentScope SDK `2.0.6` 与 Claude SDK 中接入、配置、构建和查询 `aw-provider-tokenless`。
快速安装与日常操作请先看[使用 Tokenless](../../../../user-guide/zh/aw/tokenless.md)。

## 安装与启用

- 从后端 owner 单独安装 Tokenless CLI（内置带补丁 RTK `0.49.0`，无需单独安装 `rtk`）。
- 用 Makefile 安装 AW core，并将可选 `aw-provider-tokenless` 装入独立扩展 prefix（或直接通过 `transport.argv` 引用 RPM/Makefile 安装的绝对路径）。完整命令见[用户指南](../../../../user-guide/zh/aw/tokenless.md)。
- 多目标配置可参考 [examples/aw.yaml](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml)（AgentScope SDK 见 [aw.agentscope-lifecycle.yaml](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml)与[启动合同](../agents/agentscope.md)；Pi 见 [Pi 启动指南](../agents/pi.md)）。

桥接合同：
- **启动参数**：`aw-provider-tokenless --cli ABS_FILE --data-dir ABS_DIR`（旧 `--rtk`/`--rtk-sha256` 在事件模式下忽略，在 `--view` 模式下拒绝）。
- **私有配置**：`version: 1`；短策略使用 `tool_output_compression: best_effort`。
- **协议协商**：通过 Protocol v2 调用 `tokenless compress` 并设置 `TOKENLESS_DATA_DIR`。若旧 CLI 因无损 PostTool 能力声明返回退出码 `2`，桥接在原预算内回退基础改写能力重试（ELF 目标缓存于可写 `--data-dir`，脚本包装器每次协商）。
- **数据隐私**：AW Journal 只保存元数据，Tokenless 独立维护统计目录，见[数据与隐私](../../../../user-guide/zh/aw/tokenless.md#数据与隐私)。

## PreTool 与权限行为

- 支持的 Shell 工具：`Bash`、`exec`、`terminal`、`shell`、`run_shell_command`、`execute_shell_command`（不区分大小写）且具备非空字符串 `command`。
- **同次调用改写（`replace_input`，AW `0.1.1+`）**：将 `pre_tool` 放在 `tool.before.steps` 首位且仅声明 `[replace_input]`，全部前置步骤用 `on_error: block`，并将 `sec-core` 放在改写之后。支持 Qoder CLI/SDK、Claude SDK、QwenPaw、Hermes、Pi 与 AgentScope，原生权限优先。
- **OpenClaw（`2026.9.6`）**：因先前审批插件可能冻结参数，适配器拒绝 `replace_input`，模板对 OpenClaw 使用 `effects: [block]` 重试建议（已有 `[block]` 配置保持不变）。
- **RTK 归属识别**：识别独立 `<已配置 tokenless> rtk`（支持引号转义及 `env`、裸 `sudo`、`noglob`、`command`、`exec`、`shadowenv exec --` 前缀）并向 PostTool 传 `output_optimization: rtk`。
- **恢复边界**：当前恢复能力为 `none`（pnpm 语义无损 `build_log_reduction` 可用且不写 Stash，需恢复路径的 `retrievable` 省略被排除），见 [pnpm 边界](../../../../user-guide/zh/tokenless/index.md#pnpm-安装输出)。

### 仅保留 PostTool 压缩、关闭 PreTool 改写

从 `events.tool.before.steps`（或 `spec.events.tool.before.steps`）删除下列步骤 ID：

| 模板 | 删除步骤 ID |
| --- | --- |
| `tokenless.json` | `rewrite-command`、`retry-command-openclaw` |
| `tokenless-openclaw.json` | `rewrite-command` |
| `sec-core-tokenless.json` | `rewrite-command`、`retry-command-openclaw` |
| `sec-core-tokenless-openclaw.json` | `rewrite-command` |

组合模板保留 `tool.before` 及 `scan-code`（`on_error: block`）；Tokenless 单独模板清空后删去整个 `tool.before` 事件；所有模板均保留 `compress-result`（组合模板同时保留 `observe-completion`）。

## 结果与故障行为

| 框架 | 模型可见结果替换入口 |
| --- | --- |
| Qoder | `PostToolUse` -> `hookSpecificOutput.updatedToolOutput` |
| OpenClaw | `registerAgentToolResultMiddleware`（先于完成观察执行；最多 32 个待观察快照与 `1 MiB` 回调帧；缺少 middleware 时以 `result_middleware_unavailable` 降级启动） |
| QwenPaw | Acting middleware 返回的最终 AgentScope `ToolResponse` |
| Hermes | `transform_tool_result` 最终字符串回调 |
| Pi SDK | Core `afterToolCall` content override |
| Claude SDK | `PostToolUse` -> `hookSpecificOutput.updatedToolOutput`（原生 Bash stdout、HTTP MCP 文本/`structuredContent` 及 `aw_claude.create_sdk_mcp_server` 单文本块；见 [Claude MCP 合同](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/zh/adapters/claude-mcp.md)） |
| AgentScope SDK `2.0.6` | 公共工厂 Bridge 返回的最终 `ToolResponse` |

关键规则：
- 仅投影单个受支持文本槽；媒体、多块、流式中间块及失败结果保持原样。
- `content_origin` 将带命令的调用与 Shell 工具归为 `command_output`（Tokenless 将 `cat` 类输出细化为 `file_read`），文件读取归为 `file_content`（跳过压缩），其余归为 `api_response`。
- 在 `tool.after.steps` 中将观察者与自定义 Hook 放在 `compress-result` **之前**（压缩必须位于末位）。`dry_run`、`no_savings`、超 `1 MiB` 投影及 CLI/超时故障在 `on_error: report` 下保留原文。
- 禁用重叠的 Tokenless 原生插件避免重复压缩与统计；OpenClaw 跨阶段关联请使用会话与工具调用 ID（after 会小写化工具名，如 `Bash` -> `exec`）。
- 停用 PostTool 时删去 `compress-result`（若 PreTool 未引用则一并删去 Provider）并重启 AW。

## Panel 只读查询

在不启动服务的情况下获取单个 `aw-panel/v1alpha1` 桌面快照：

```bash
aw inspect --config /absolute/path/to/aw.yaml --json
```

手工维护的旧配置先退出 Agent 并停止服务，再在 `transport` 同级（非 `config` 内）添加 `view`：

```yaml
view:
  protocol: aw-provider-view/v1alpha1
  implementation: tokenless
  transport:
    type: stdio
    location: agent
    argv:
      - /absolute/path/to/aw-provider-tokenless
      - --view
      - --cli
      - /absolute/path/to/tokenless
      - --data-dir
      - /absolute/path/to/tokenless-state
```

- 从登记目录的 `stats.db` 调用 `stats summary --json --limit 200`（schema `1.1`；设置 `TOKENLESS_STATS_DB` 返回 `unsupported`；缺库返回 `no_data` 且不建空库）。
- 预算：每 Provider `2 s`、整份快照 `3 s`、输出上限 `1 MiB`；刷新间隔不少于 `5 s` 并在隐藏时暂停轮询。回退旧版 AW 前先离线移除 `view`。
- 详见 [view-v1alpha1.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/schemas/view-v1alpha1.schema.json)、[视图 fixture](https://github.com/agentic-os-org/ANOLISA/tree/main/src/aw/crates/aw-provider/examples/views)与[只读展示合同](views.md)。

## 从源码构建

在 Linux 的仓库根目录执行：

```bash
cargo build --locked --manifest-path providers/tokenless/Cargo.toml
bash src/tokenless/packaging/build/setup-rtk.sh
cargo build --locked --manifest-path src/tokenless/Cargo.toml -p tokenless-cli
```

将配置指向 `providers/tokenless/target/debug/aw-provider-tokenless` 与 `src/tokenless/target/debug/tokenless`。构建独立桥接归档时，使用 `COMPONENTS=tokenless` 运行 `aw-packages`。
