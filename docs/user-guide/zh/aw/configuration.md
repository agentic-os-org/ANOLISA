# 配置与启动

[English](../../en/aw/configuration.md)

`aw.yaml` 用于声明 Agent 目标、Provider 和 Hook 规则。
请先完成[快速入门](index.md)与[安装指南](installation.md)；下文沿用其中的 `AW_HOME`、`AW_PREFIX`、`AW_EXTENSION_PREFIX` 和 `AW_QODER`。

## 选择策略格式与执行模式

| 决策项 | 选项 | 适用场景 |
| --- | --- | --- |
| 策略格式 | **`aw/v1alpha2` 短策略**（`--short`） | 常见策略推荐方式。`aw.yaml` 只写能力意图，路径与绑定存于同目录的 `aw.deployment.json`。 |
| 策略格式 | `aw/v1alpha1` 完整配置 | 需要自定义 `match.tools`、自定义 Provider 传输参数或逐事件步骤时使用。 |
| 执行模式 | `enforce` | 检测到风险或检查失败时阻断工具调用或扣留输出。 |
| 执行模式 | `best_effort` | 检查可用时生效；检查失败时放行原始内容。 |

## 选择能力

先安装所需 Provider，并将 `AW_TEMPLATE_DIR` 设为其解压归档内 `templates/` 目录的绝对路径。

<a id="使用provider-能力策略"></a>

### 使用 Provider 能力策略

将 `sec-core` 与 `Tokenless` Provider 安装到 `$AW_EXTENSION_PREFIX` 并准备好 `agent-sec-core` 后，可生成 `aw/v1alpha2` 短能力策略，默认启用 Shell 命令强制扫描与工具输出压缩。

1. 导出 Provider 扩展前缀与程序路径，执行 `aw config init --short` 生成独立的 `combined.yaml`（与快速入门的空配置 `aw.yaml` 分开，避免与已有文件冲突）。若 `aw config init` 返回非零退出码（例如 `File exists`），立即停止并排查原因，不要继续后续校验。

   ```bash
   export AW_EXTENSION_PREFIX="${AW_EXTENSION_PREFIX:-$HOME/.local/lib/aw/extensions}"
   export AW_QODER="$(command -v qodercli)"
   export AW_SEC_CORE_CLI="$(command -v agent-sec-cli)"
   export AW_TOKENLESS_CLI="$(command -v tokenless)"
   export AW_SEC_CORE_SOCKET="/run/agent-sec-core/daemon.sock"
   aw config init --prefix "$AW_EXTENSION_PREFIX" \
     --config "$AW_HOME/combined.yaml" --state-dir "$AW_HOME/combined-state" \
     --qoder "$AW_QODER" --short \
     --template "$AW_TEMPLATE_DIR/sec-core-tokenless.json" \
     --template-var "PROVIDERS_DIR=$AW_EXTENSION_PREFIX/libexec/aw/providers" \
     --template-var "SEC_CORE_CLI=$AW_SEC_CORE_CLI" \
     --template-var "TOKENLESS_CLI=$AW_TOKENLESS_CLI" \
     --template-var "SOCKET=$AW_SEC_CORE_SOCKET"
   ```

   `aw config init --short` 将能力意图写入 `$AW_HOME/combined.yaml`，并将目标与 Provider 绑定写入同目录的 `$AW_HOME/combined.deployment.json`：

   ```yaml
   apiVersion: aw/v1alpha2
   providers:
     sec-core:
       shell_scan: enforce
     tokenless:
       tool_output_compression: best_effort
   ```

2. 启动前先校验策略，并检查 Qoder 实际生效的 Hook。

   ```bash
   aw config validate --config "$AW_HOME/combined.yaml"
   aw config show --config "$AW_HOME/combined.yaml" --agent qoder
   ```

3. 确认 `aw config validate` 输出 `configuration valid`，并确认 `aw config show` 输出包含实际生效的 `scan_code` 与 `post_tool` 操作以及非空 `provider_versions`（而不是空 `hooks: []`）。

4. 使用核验后的策略启动 Qoder；结束后用同一配置文件停止服务。

   ```bash
   cd "$AW_HOME/workspace"
   aw run --config "$AW_HOME/combined.yaml" --agent qoder
   aw service stop --config "$AW_HOME/combined.yaml"
   ```

该短策略对受支持的 Shell 命令强制执行安全扫描（发现风险或故障时阻断），并以 best-effort 模式压缩受支持的工具输出；不开启 Tokenless 命令改写或重试建议。

同一目录下的策略文件请使用不同的主文件名。例如，`aw.yaml` 和 `aw.yml` 默认都使用 `aw.deployment.json`。AW 会核对生成的绑定中记录的策略文件名。若初始化因绑定冲突而保留了策略文件，请检查这两个文件。移走保留的策略文件后，使用不同的主文件名重试。

请保持 `combined.deployment.json` 为私有文件，目标或 Provider 安装位置变化时重新生成。非标准绑定路径可通过 `--binding FILE` 指定。需要按事件追加本地命令或已绑定 Provider 操作时，可在 `combined.yaml` 中添加可选的 `hooks` 字段。

其他短策略能力：

- **先脱敏，再压缩。** 同一目标可以同时启用这两项能力。
  在 `providers` 下，将 `sec-core` 写在 `tokenless` 前面。在 `sec-core` 下启用 `tool_output_mask`，在 `tokenless` 下设置 `tool_output_compression: best_effort`。
  在第 3 步中，确认 `aw config show` 列出的 `scan_tool_output` 位于 `post_tool` 之前。
  若 `enforce` 脱敏检查失败，AW 会扣留输出并跳过压缩。
  若压缩步骤未匹配该工具，或压缩 Provider 发生可恢复的故障，AW 会保留脱敏结果。
- **Qoder SDK `qoder-public-hooks` 输出脱敏**：设置 `providers.sec-core.tool_output_mask: best_effort`。AW 可脱敏受支持的成功输出以及以 `Exit code N` 开头的[前台 Bash 失败结果](../../../developer-guide/zh/aw/deployment/native-sdk.md#按配置接入-qoder)。若 Worker 截断诊断或检查失败，`best_effort` 可能交付原文。仅启用脱敏时，Descriptor 选择 `native_fallback`；由于该入口无法扣留失败结果，`aw config descriptor` 会拒绝 `tool_output_mask: enforce`。
- **使用 Ask 逐次审批 Shell 调用**：单独安装 [Ask Provider](../../../../providers/ask/README_zh.md) 并注册审批回调后，设置 `providers.ask.shell_approval: enforce`。删除 `ask` 条目即可关闭，变更需在[会话间隙应用](../../../developer-guide/zh/aw/deployment/policy-updates.md)。

### 从单项能力中排除工具

使用以下短策略，检查拟为 Qoder 签名下载链接设置的例外。
将 `mcp_download` 替换为实际的原生工具名。

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    shell_scan: enforce
    session_dir_isolation: enforce
    tool_output_mask:
      mode: enforce
      exclude_tools: ["native:qoder:mcp_download"]
```

按第 2 步运行 `aw config show`。确认只有脱敏步骤含有 `match.exclude_tools`。
在 Rust Host 匹配器中，该步骤跳过下载工具。这项例外会使其输出中的所有敏感信息可见。
其他工具仍匹配脱敏步骤。两项执行前检查的适用范围保持不变。

此选项仅供离线检查。`aw config validate` 检查配置。
`aw plan` 在步骤计划中列出适用的各项例外。当前本地检查和启动规则无法应用这些例外。
AW 会拒绝受影响目标的启动、进程接入和描述符编译。

选择器列表必须非空、无重复项，且区分大小写。可使用 `bash`、`file_read`、
`file_write` 或已配置适配器的 `native:<adapter>:<name>`。禁止使用通配符。
能力须覆盖全部工具，且只绑定 `tool.before` 或 `tool.after`。
使用完整配置时，在结构化步骤上设置 `match.exclude_tools`。
该步骤及其所属事件均须省略 `match.tools`。

### 使用完整 `aw/v1alpha1` 模板

需要显式编排 `aw/v1alpha1` 步骤时，去掉 `--short` 并选择模板：

| 目标 | `aw config init` 参数 | 完整步骤 |
| --- | --- | --- |
| 启动 Agent（空策略） | 不加模板 | [安装](installation.md) |
| 压缩工具输出 | `--template "$AW_TEMPLATE_DIR/tokenless.json"` | [Tokenless](tokenless.md) |
| 检查工具命令 | `--template "$AW_TEMPLATE_DIR/sec-core.json"` | [安全检查](security.md) |
| 同时启用两者 | `--template "$AW_TEMPLATE_DIR/sec-core-tokenless.json"` | [Tokenless](tokenless.md) · [安全检查](security.md) |

Qoder 与 OpenClaw 的模板行为差异：

- **仅 OpenClaw**：使用 `tokenless-openclaw.json` 或 `sec-core-tokenless-openclaw.json`。
- **Qoder + OpenClaw（`tokenless.json`）**：在同次调用中改写 Qoder 命令，对 OpenClaw 返回阻断后重试建议。
- **Qoder + OpenClaw（`sec-core-tokenless.json`）**：在执行前扫描两者的 Shell 工具，同时保留上述各自的 Tokenless 行为。
- **Qoder + OpenClaw（`sec-core-tokenless-openclaw.json`）**：扫描两者的 Shell 工具，并对两者均使用阻断后重试建议。

生成 Provider 配置时，`--prefix` 填写 Provider 的实际安装前缀，并通过 `--template-var` 传入后端路径、socket 与校验和。
`PROVIDERS_DIR` 独立于 AW CLI 前缀，用于定位已安装的 Provider 程序。若 Provider 数据安装在命名空间或自定义目录，再传入 `--template-var "CAPABILITIES_DIR=/absolute/path/to/aw/providers"`。
`--provider` 仅接受 `none` 或 `command`。生成器支持 Qoder 和 OpenClaw；SDK 应用与其他 Agent 见[接入指南](../../../developer-guide/zh/aw/native-agents.md)。

## 修改配置

> [!WARNING]
> 修改配置前，先退出所有使用 `$AW_HOME/aw.yaml` 的 Agent 并停止本地服务。AW 不会展开 YAML 中的 `$HOME` 等变量，所有路径须写为真实绝对路径。确保 `aw.yaml` 及其父目录归当前用户所有且禁止其他用户写入。

1. 停止服务、备份配置并查看当前生效内容。

   ```bash
   aw service stop --config "$AW_HOME/aw.yaml"
   cp "$AW_HOME/aw.yaml" "$AW_HOME/aw.yaml.bak"
   aw config show --config "$AW_HOME/aw.yaml"
   ```

   `aw config show` 会打印私有配置项，对外分享前请先检查内容。

2. 直接编辑 `$AW_HOME/aw.yaml`。
3. 校验修改结果并重新启动 Agent。

   ```bash
   aw config validate --config "$AW_HOME/aw.yaml"
   cd "$AW_HOME/workspace"
   aw run --config "$AW_HOME/aw.yaml" --agent qoder
   ```

4. 确认校验输出 `configuration valid`，并用一次实际工具调用验证规则生效。
5. 如需回退，退出 Agent、停止服务，将 `$AW_HOME/aw.yaml.bak` 覆盖回 `$AW_HOME/aw.yaml` 后重启。

### 共享 Agent 进程身份

确认受信任的 Provider 支持[根进程身份](../../../developer-guide/zh/aw/providers/protocol.md#根进程身份)后，在完整配置的 `spec.providers.<name>` 下设置 `include_process_identity: true`。该 Provider 即可接收已核验的根进程 PID、启动时钟计数、PID 命名空间和系统启动 ID。删除该设置可停止共享进程引用。

## 为 Hook 步骤选择工具

在 `tool.before.steps` 或 `tool.after.steps` 的步骤中添加 `match`，缩小该步骤覆盖的工具范围。例如，同时匹配 Qoder 与 OpenClaw 的 Shell 工具：

```yaml
match:
  tools: ["native:qoder:Bash", "native:openclaw:exec"]
```

事件级与步骤级选择器须同时命中；省略 `match` 表示匹配全部工具。
原生工具名区分大小写；扫描新增工具时还需同步配置 [Provider 输入映射](../../../developer-guide/zh/aw/providers/sec-core.md#配置-provider)。完整选择器语法见[配置参考](../../../developer-guide/zh/aw/configuration.md)。

## 为 Hook 选择目标

当 `spec.agents` 声明了多个目标（如 `qoder` 和 `qwenpaw`）时，可用 `match.agents` 将事件限定到指定目标：

```yaml
session.start:
  enabled: true
  match: { agents: [qoder] }
  steps: []
```

若要在 QwenPaw、Qoder SDK、Pi、DeepSeek Harness、Codex 和 Hermes 间共用同一事件，省略 `match.agents` 即可。以下示例在各 Adapter 的[会话开始时机](capabilities.md)调用 `audit` Provider 的 `record` 操作：

```yaml
session.start:
  enabled: true
  steps:
    - id: record
      provider: audit
      operation: record
      effects: [observe]
      on_error: report
```

## 选择 Agent

`--agent` 指定 `spec.agents` 中的目标名称，`--` 后的参数原样传递给原生 Agent 程序：

```bash
aw run --config "$AW_HOME/aw.yaml" --agent qoder -- -p 'Read the current directory with a tool.'
```

### OpenClaw

前提条件：已初始化 OpenClaw profile（已验证基线：`2026.9.6`，其他版本须提供相同原生插件接口）。启动 AW 前先停止使用该 profile 的现有 Gateway。

1. 将占位路径替换为实际的 Node、OpenClaw 入口脚本、配置和状态目录的绝对路径，然后初始化并启动。

   ```bash
   export AW_NODE=/absolute/path/to/node
   export AW_OPENCLAW=/absolute/path/to/openclaw.mjs
   export AW_OPENCLAW_CONFIG=/absolute/path/to/openclaw.json
   export AW_OPENCLAW_STATE=/absolute/path/to/openclaw-state
   aw config init --prefix "$AW_PREFIX" \
     --config "$AW_HOME/openclaw.yaml" --state-dir "$AW_HOME/openclaw-aw-state" \
     --node "$AW_NODE" --openclaw "$AW_OPENCLAW"
   aw run --config "$AW_HOME/openclaw.yaml" --agent openclaw \
     --native-settings "$AW_OPENCLAW_CONFIG" --native-state-dir "$AW_OPENCLAW_STATE"
   ```

2. 等待终端出现 `AW openclaw native hooks ready`，再使用连接到该 Gateway 的客户端（`agent --local` 会绕过 Gateway）。

需要安全检查或输出压缩时，选用[选择能力](#选择能力)中的 OpenClaw 模板。

### QwenPaw

沿用已初始化的 `QWENPAW_WORKING_DIR`，按 [QwenPaw 接入指南](../../../developer-guide/zh/aw/agents/qwenpaw.md)配置 App/API 目标。
每次 AW 启动都会安装独立的临时插件，保留现有插件配置、`config.json` 与动态 MCP 更新。未被选择器命中的工具继续遵循原生权限。

### DeepSeek Harness

已验证版本、`aw run` 命令与 `sec-core` 策略见 [headless DSH 接入指南](../../../developer-guide/zh/aw/agents/deepseek-harness.md)。

## 固定应用工具函数

对 `adapter: sdk` 目标，在 `spec.agents.<target>.sdk.profile_files` 中声明自定义 JSON 插桩 Profile。

文件要求：
- 无符号链接的绝对路径，归当前运行 AW 的用户所有，权限为 `0400` 或 `0600`，大小不超过 `1 MiB`（生成的完整启动文件同样不超过 `1 MiB`）。
- 完整文件（含空白字符）的小写十六进制 SHA-256 摘要。
- 后续准入时 CLI 与 Service 仍须能读取该文件。

```yaml
sdk:
  profile_files:
    - path: /opt/app/profiles/tools.json
      sha256: "<output of sha256sum for tools.json>"
```

Profile 内设置 `origin: custom`，并用 `code_sha256` 固定每个目标函数。
单个目标最多启用 16 个内置与自定义 Profile（须同属一个运行时，ID 和目标函数不可重复）。指纹生成命令与启动检查见 [SDK 部署](../../../developer-guide/zh/aw/deployment/native-sdk.md#自定义函数指纹)。

对于内置框架目标，Rust 解析器还可在同一计划中安排原生 Hook 和已固定的应用函数。
在应用独占的函数上使用固定工具名，例如 `"tool_name": {"const": "app.read"}`。
请为这些函数保留 `app.` 前缀。只声明具有控制权的 `tool.before` 和 `tool.after`。
在同一目标的所有 Profile 中，为每个函数指定唯一的工具名。
为每个函数声明适用的强制步骤所需的全部阶段和效果。原生客户端的包和函数由框架保留。

如果函数缺少某个 `best_effort` 步骤所需的阶段或效果，`aw plan` 会保留该函数支持的步骤。
如果该步骤仍适用于其他工具，报告会在 `unavailable_application_tools` 中列出该函数的工具名。
如果 AW 跳过整个步骤，报告会在 `unavailable_optional_steps` 中列出步骤 ID。

此组合仅供离线检查。`aw config validate` 检查声明。
`aw plan` 读取已固定的 Profile，并根据提供的来源检查各阶段的控制权。
运行时尚无法同时安装并验证两组 Hook。AW 会拒绝此类混合目标的启动、进程接入和描述符编译。

## 自定义规则与服务部署

- 如果 `aw config validate` 报告 [daemon 路径错误](../../../developer-guide/zh/aw/configuration.md#配置字段)，请修正提示中的路径或将该字段设为 `auto`。
- 要在 Shell 命令执行前检查它，请在 `aw/v1alpha2` 策略的 `hooks.tool.before` 中添加 `command` 项。使用可执行文件的绝对路径，设置 `tools: [shell]` 和 `mode: enforce`。将 `timeout_ms` 设为 1 至 55000 的整数（默认 1000）。
  默认情况下，命令须以退出码 0 输出 JSON 布尔值。若要静默通过或说明拒绝原因，请在命令项中设置 `reply: decision`。此时，以退出码 0 返回空 stdout 可继续原生检查。若要阻断，请以退出码 0 输出 `{"decision":"block","reason":"Command denied"}`，或保持 stdout 为空并以退出码 2 结束。退出码为 2 时，AW 会向调用方显示 stderr 中的原因。
  超时或回复无效时，`enforce` 模式会阻断调用。`best_effort` 模式会报告故障并保留原生判断。参见[命令 Hook 回复](../../../developer-guide/zh/aw/configuration.md#命令-hook-回复)。
- 常驻应用部署见[策略更新](../../../developer-guide/zh/aw/deployment/policy-updates.md)、[外部进程接入](../../../developer-guide/zh/aw/deployment/process-attach.md)与[退出和并发设置](../../../developer-guide/zh/aw/deployment/lifecycle.md)。

## 记录原生配置来源

接入共享 native-loader API 的应用可在 AW 策略旁记录原生配置来源引用，原文件留在原位不动。
内置 `aw run` Adapter 仍通过既有命令行参数选择来源；仅声明引用不会加载配置或扩大覆盖范围。

1. 创建权限为 `600` 的来源定义文件，为 `qoder` 目标添加记录并查看结果。

   ```bash
   cat > "$AW_HOME/native-source.json" <<'JSON'
   {"id":"project","kind":"file","scope":"project","reference":"./native.yaml"}
   JSON
   chmod 600 "$AW_HOME/native-source.json"
   aw config add-native-source --config "$AW_HOME/aw.yaml" --agent qoder \
     --definition "$AW_HOME/native-source.json"
   aw config native-sources --config "$AW_HOME/aw.yaml" --agent qoder
   ```

2. 确认 `aw config native-sources` 输出 `declared_not_loaded` / `not_admitted` 及来源序号与类别（不输出原生内容或凭据）。

3. 需要移除引用时执行以下命令（不删除原文件）。

   ```bash
   aw config remove-native-source --config "$AW_HOME/aw.yaml" --agent qoder --id project
   ```

来源字段、原子编辑与准入状态说明见[编辑器与 loader 参考](../../../developer-guide/zh/aw/reference/configuration-editor.md#原生配置来源)。
