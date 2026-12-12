# 配置与启动

[English](../../en/aw/configuration.md)

`aw.yaml` 保存 Agent 入口、Provider 和工具规则。先完成[快速入门](index.md)，下文沿用其中的 `AW_HOME`、`AW_PREFIX` 和 `AW_QODER`。

## 固定应用工具函数

对 `adapter: sdk` 目标，在 `spec.agents.<target>.sdk.profile_files` 中列出自定义插桩 Profile。
每项填写无符号链接的绝对路径，以及完整 JSON 文件（含空白）的 SHA-256 小写十六进制摘要。
文件须为运行 AW 的用户所有的普通文件，权限设为 `0400` 或 `0600`，大小不超过 1 MiB。生成的完整启动文件也有 1 MiB 上限。
后续准入时 CLI 和 Service 仍须能读取该文件。

```yaml
sdk:
  profile_files:
    - path: /opt/app/profiles/tools.json
      sha256: "<output of sha256sum for tools.json>"
```

Profile 中设置 `origin: custom`，并用 `code_sha256` 固定每个目标函数。
每个目标最多可选 16 个内置和自定义 Profile，须使用同一运行时，ID 和目标函数均不能重复。
原生框架继续使用自身的工具 Hook。指纹命令和启动检查见 [SDK 部署](../../../developer-guide/zh/aw/deployment/native-sdk.md#自定义函数指纹)。

## 选择能力

先安装对应 Provider，将 `AW_TEMPLATE_DIR` 设为其解压归档中 `templates/`
目录的绝对路径，再为 `aw config init` 选择模板。

| 目标 | 参数 | 完整步骤 |
| --- | --- | --- |
| 启动 Agent | 不加模板 | [安装](installation.md) |
| 压缩工具输出 | `--template "$AW_TEMPLATE_DIR/tokenless.json"` | [Tokenless](tokenless.md) |
| 检查工具命令 | `--template "$AW_TEMPLATE_DIR/sec-core.json"` | [安全检查](security.md) |
| 同时启用两者 | `--template "$AW_TEMPLATE_DIR/sec-core-tokenless.json"` | [Tokenless](tokenless.md)和[安全检查](security.md) |

仅使用 OpenClaw 时，选择 `tokenless-openclaw.json` 或
`sec-core-tokenless-openclaw.json`。同一配置同时包含 Qoder 和 OpenClaw 时，
`tokenless.json` 让 Qoder 在同次调用中改写命令，让 OpenClaw 使用阻断后重试建议。
需要安全检查时选择 `sec-core-tokenless.json`，扫描两者的 Shell 工具。
`sec-core-tokenless-openclaw.json` 也扫描两者，
并对两个 Agent 都使用阻断后重试建议。

生成 Provider 配置时，`--prefix` 使用其实际安装前缀。按上述指南中的
`--template-var` 参数提供后端路径、socket 和 RTK 校验和；`PROVIDERS_DIR` 选择
实际安装的 Provider 程序，与 AW CLI 前缀独立。`--provider` 仅接受 `none` 或
`command`。生成器目前支持 Qoder 和 OpenClaw；SDK 应用及其他 Agent
见[接入指南](../../../developer-guide/zh/aw/native-agents.md)。

如果 Provider 数据安装在命名空间或自定义目录中，通过 `--template-var "CAPABILITIES_DIR=/absolute/path/to/aw/providers"` 指定各 Provider 清单子目录的共同上级目录。

### 使用Provider 能力策略

安装两个 Provider 并准备 sec-core 后，在组合模板初始化命令中加入 `--short`。
这个显式启用模式只把能力意图写入 `aw.yaml`；目标和 Provider 位置保存在同目录
生成的 `aw.deployment.json` 中。

```bash
export AW_QODER="$(command -v qodercli)"
export AW_SEC_CORE_CLI="$(command -v agent-sec-cli)"
export AW_TOKENLESS_CLI="$(command -v tokenless)"
export AW_SEC_CORE_SOCKET="/run/agent-sec-core/daemon.sock"
aw config init --prefix "$AW_PREFIX" \
  --config "$AW_HOME/aw.yaml" --state-dir "$AW_HOME/state" \
  --qoder "$AW_QODER" --short \
  --template "$AW_TEMPLATE_DIR/sec-core-tokenless.json" \
  --template-var "PROVIDERS_DIR=$AW_PREFIX/libexec/aw/providers" \
  --template-var "SEC_CORE_CLI=$AW_SEC_CORE_CLI" \
  --template-var "TOKENLESS_CLI=$AW_TOKENLESS_CLI" \
  --template-var "SOCKET=$AW_SEC_CORE_SOCKET"
```

生成的用户策略为：

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    shell_scan: enforce
  tokenless:
    tool_output_compression: best_effort
```

使用同一文件校验、查看 Qoder 的有效策略并启动：

```bash
aw config validate --config "$AW_HOME/aw.yaml"
aw config show --config "$AW_HOME/aw.yaml" --agent qoder
cd "$AW_HOME/workspace"
aw run --config "$AW_HOME/aw.yaml" --agent qoder
```

该策略扫描受支持的 Shell 命令，必需检查失败时阻断，并以 best-effort 方式压缩
可采纳的工具输出。它不会启用 Tokenless 命令改写或重试建议。请保持
`aw.deployment.json` 为私有文件，目标或 Provider 安装变化时重新生成。
非标准绑定位置使用 `--binding FILE`。可在 `hooks` 中追加本地命令或已绑定的 Provider 操作。

Qoder SDK 的 `qoder-public-hooks` Profile 使用 `providers.sec-core.tool_output_mask: best_effort`。AW 可脱敏受支持的成功输出和以 `Exit code N` 开头的[前台 Bash 失败结果](../../../developer-guide/zh/aw/deployment/native-sdk.md#按配置接入-qoder)。Worker 截断诊断或检查失败时，`best_effort` 可能交付原文。仅启用脱敏时，Descriptor 的可用性为 `native_fallback`。该入口无法扣留失败结果，`aw config descriptor` 会拒绝 `tool_output_mask: enforce`。

SDK 应用单独安装 [Ask Provider](../../../../providers/ask/README_zh.md) 并注册审批回调后，
在短策略中设置 `providers.ask.shell_approval: enforce`，即可对每次匹配的 Shell 调用请求确认。
删除 `ask` 条目即可关闭。两种变更都需在[会话间隙应用](../../../developer-guide/zh/aw/deployment/policy-updates.md)。

## 修改配置

先退出使用这份配置的 Agent，再停止服务并备份。

```bash
aw service stop --config "$AW_HOME/aw.yaml"
cp "$AW_HOME/aw.yaml" "$AW_HOME/aw.yaml.bak"
aw config show --config "$AW_HOME/aw.yaml"
```

直接编辑 YAML。路径写成真实绝对路径，AW 不展开 `$HOME` 等变量。文件和父目录归当前用户所有，避免其他用户写入。`show` 会显示私有配置值，分享前检查内容。

修改后校验并重新启动。

```bash
aw config validate --config "$AW_HOME/aw.yaml"
cd "$AW_HOME/workspace"
aw run --config "$AW_HOME/aw.yaml" --agent qoder
```

校验应输出 `configuration valid`，启动后进入 Qoder。用一次实际工具调用确认规则生效。回退时退出 Agent、停止服务，再恢复 `.bak` 文件并启动。

## 为 Hook 步骤选择工具

在已有 `tool.before.steps` 或 `tool.after.steps` 的某一步添加 `match`，只处理选中的工具。例如，配置已声明 Qoder 和 OpenClaw 时，可选择它们的 Shell 工具。

```yaml
match:
  tools: ["native:qoder:Bash", "native:openclaw:exec"]
```

事件和步骤的选择条件须同时匹配。省略 `match` 表示全部工具。原生名称区分大小写；扫描新工具时，还需配置 Provider 的[输入映射](../../../developer-guide/zh/aw/providers/sec-core.md#配置-provider)。完整选择器语法见[配置参考](../../../developer-guide/zh/aw/configuration.md)。

## 为 Hook 选择目标

如果同一份配置在 `spec.agents` 下声明了 `qoder` 和 `qwenpaw`，可以在 `spec.events` 下添加以下事件，仅为 `qoder` 启用会话开始观测。

```yaml
session.start:
  enabled: true
  match: { agents: [qoder] }
  steps: []
```

QwenPaw、Qoder SDK、Pi、DeepSeek Harness、Codex 和 Hermes 可以共用一份配置。省略目标选择器，在 `spec.events` 下添加以下步骤，即可在各适配器的[会话开始时机](capabilities.md)调用 `audit` Provider 的 `record` 操作。同一文件还可以配置 `tool.after`。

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

`--agent` 取 `spec.agents` 中的目标名称。Qoder 从当前工作目录启动，`--` 后的参数传给原生程序。

```bash
aw run --config "$AW_HOME/aw.yaml" --agent qoder -- -p 'Read the current directory with a tool.'
```

### OpenClaw

需要 OpenClaw 和已初始化的 profile；2026.9.6 为已验证基线，其他版本需提供相同的原生插件接口。先停止使用同一 profile 的 Gateway，将以下占位路径换成已有安装与配置的绝对路径。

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

等待 `AW openclaw native hooks ready` 后，通过连接该 Gateway 的客户端使用。`agent --local` 会绕过它。启用安全或压缩时，选择上表中的对应模板。

### QwenPaw

按照 [QwenPaw 接入指南](../../../developer-guide/zh/aw/agents/qwenpaw.md) 配置 App/API
目标，沿用已初始化的 `QWENPAW_WORKING_DIR`。每次 AW 启动使用独立临时插件，保留已有
插件名称和配置。`config.json`、插件配置及 MCP 动态更新继续由 QwenPaw 管理。
显式选择 AW 覆盖的工具，范围外工具继续遵循原生权限。

### DeepSeek Harness

已验证版本、`aw run` 命令与 sec-core 工具策略见
[headless DSH 接入指南](../../../developer-guide/zh/aw/agents/deepseek-harness.md)。

## 自定义规则与服务部署

自定义规则可读取工具事件并返回 JSON 布尔值，见[Hook 教程](../../../developer-guide/zh/aw/providers/hooks.md)。
常驻应用的[策略更新](../../../developer-guide/zh/aw/deployment/policy-updates.md)、[外部进程接入](../../../developer-guide/zh/aw/deployment/process-attach.md)和[退出、并发设置](../../../developer-guide/zh/aw/deployment/lifecycle.md)由应用部署方配置。

## 记录原生配置来源

接入通用 native-loader API 的应用可以在 AW 策略旁记录来源引用。原生配置继续保存在
原文件中。内置 `aw run` Adapter 仍通过既有选项选择来源，来源声明本身不会改变加载行为
或激活覆盖范围。

沿用安装步骤中的私有 `AW_HOME` 和 `qoder` 目标，为已经选定的原生项目来源建立记录：

```bash
cat > "$AW_HOME/native-source.json" <<'JSON'
{"id":"project","kind":"file","scope":"project","reference":"./native.yaml"}
JSON
chmod 600 "$AW_HOME/native-source.json"
aw config add-native-source --config "$AW_HOME/aw.yaml" --agent qoder \
  --definition "$AW_HOME/native-source.json"
aw config native-sources --config "$AW_HOME/aw.yaml" --agent qoder
```

预期输出 `declared_not_loaded` / `not_admitted` 以及来源序号和类别，不打印原生内容或
凭据。Adapter 负责相对路径解析和实际来源优先级。移除引用使用：

```bash
aw config remove-native-source --config "$AW_HOME/aw.yaml" --agent qoder --id project
```

原生文件继续保留。来源字段、原子编辑、加载与准入状态及当前接入范围见
[编辑器与 loader 参考](../../../developer-guide/zh/aw/reference/configuration-editor.md#原生配置来源)。
