# 使用 Tokenless

[English](../../en/aw/tokenless.md)

Tokenless 压缩工具文本，减少后续模型上下文，也可以建议输出更精简的命令。
安全检查和原生权限继续生效。

## 安装并启用

按 [Tokenless 指南](../tokenless/index.md)安装后端 CLI。CLI 已内置此 Provider
要求的带补丁 RTK 0.49.0，无需另外安装 RTK。AW Provider bundle 只包含桥接程序、
示例与模板，不包含 Tokenless CLI。

按[安装页](installation.md)准备 AW CLI、`AW_HOME` 和 `AW_QODER`，再将桥接程序
安装到独立的扩展 prefix：

```bash
export AW_VERSION=0.2.3
export AW_TOKENLESS_BUNDLE="aw-provider-tokenless-$AW_VERSION-linux-$(uname -m)"
tar -xzf "$AW_TOKENLESS_BUNDLE.tar.gz"
export AW_EXTENSION_PREFIX="$HOME/.local/lib/aw/extensions"
install -d -m 700 "$HOME/.local/lib/aw"
aw install --prefix "$AW_EXTENSION_PREFIX" --bundle "$PWD/$AW_TOKENLESS_BUNDLE"
export AW_TEMPLATE_DIR="$PWD/$AW_TOKENLESS_BUNDLE/templates"
```

这些示例使用 user scope。root 管理的扩展写入需要显式 `--scope system` 与 root
权限。不要在同一会话叠加功能相同的 Tokenless 原生插件。

选择已安装的 Tokenless CLI，并检查其 RTK 版本：

此模板同时选择 Qoder 和 OpenClaw 的工具。按[配置说明](configuration.md#openclaw)将 `AW_NODE` 和 `AW_OPENCLAW` 设为已安装的 Node 可执行文件与 OpenClaw 入口脚本。

```bash
export AW_TOKENLESS_CLI="$(command -v tokenless)"
export AW_PROVIDERS_DIR="$AW_EXTENSION_PREFIX/libexec/aw/providers"
"$AW_TOKENLESS_CLI" rtk --version
aw config init --prefix "$AW_EXTENSION_PREFIX" \
  --config "$AW_HOME/tokenless.yaml" --state-dir "$AW_HOME/tokenless-state" \
  --template "$AW_TEMPLATE_DIR/tokenless.json" \
  --template-var "PROVIDERS_DIR=$AW_PROVIDERS_DIR" \
  --template-var "TOKENLESS_CLI=$AW_TOKENLESS_CLI" \
  --qoder "$AW_QODER" --node "$AW_NODE" --openclaw "$AW_OPENCLAW"
aw config validate --config "$AW_HOME/tokenless.yaml"
cd "$AW_HOME/workspace"
aw run --config "$AW_HOME/tokenless.yaml" --agent qoder
```

版本命令须输出 `rtk 0.49.0`。模板变量是 `PROVIDERS_DIR` 和 `TOKENLESS_CLI`。
原生包或 Makefile 安装时，`PROVIDERS_DIR` 取实际 Provider 根目录。同时需要安全
检查时，安装并启动 [sec-core](security.md)，选择
`sec-core-tokenless.json`，再提供该后端的 `SEC_CORE_CLI` 和 `SOCKET`。
仅使用 OpenClaw 时选择 `tokenless-openclaw.json` 或
`sec-core-tokenless-openclaw.json`，并使用[对应 Agent 参数](configuration.md#openclaw)。
这两个模板沿用阻断与重试建议，因为先前的审批插件可能冻结原始参数。
Qoder 和 OpenClaw 共用配置时，`tokenless.json` 让 Qoder 同次改写、OpenClaw 阻断后重试。
需要安全检查时选择 `sec-core-tokenless.json`，扫描两者的
Shell 工具。其他运行时见
[集成参考](../../../developer-guide/zh/aw/providers/tokenless.md)。

由 RPM 或其他管理者安装的 Provider 也可直接在 YAML 中通过绝对 `transport.argv`
配置。

## 压缩 DeepSeek Harness 的工具结果

将 [DeepSeek Harness 工具后配置](../../../../src/aw/crates/aw-service/examples/aw.deepseek-tokenless-post.yaml)复制到 AW 配置目录，填入 DSH、已安装的 Provider、Tokenless CLI 和两个状态目录的路径。使用这份配置时，原命令执行一次，下一次模型请求收到符合条件的压缩文本。可用 `aw run --config "$AW_CONFIG" --agent dsh -- "检查这个仓库"` 启动，也可以连接到启动时已加载 AW 插件的 DSH ACP 进程。描述文件、Cordis patch 和 PID 连接步骤见[原生 ACP 接入](../../../developer-guide/zh/aw/agents/deepseek-harness.md#连接原生-acp-进程)。

## 运行时会发生什么

- 启用输入替换后，Tokenless 在同次工具调用内改写受支持的命令，后续安全步骤检查候选参数，再交给原生权限流程与执行器。
- 已发布的 AW 0.1.0 使用重试建议。AW 0.1.1 支持输入替换，首个 before 步骤需声明
  `[replace_input]`，所有 before 步骤使用 `on_error: block`；见[集成参考](../../../developer-guide/zh/aw/providers/tokenless.md#pretool-与权限行为)。
- 执行后会处理受支持的成功文本结果。失败结果、图片和不支持的内容保持原样。
- 压缩失败、超时或没有收益时保留原结果。安全检查的拒绝不会被压缩步骤覆盖。

命令建议以绝对路径调用所配置的 Tokenless CLI，不会改用用户自行安装的 RTK。
当前 AW 接入不提供压缩结果的恢复入口。

## 查看效果

让 Agent 在工作区执行一条确实会返回文本的工具调用，例如读取文件或查看 Git 状态。
在另一个设置了相同 `AW_PREFIX`、`PATH` 和 `AW_HOME` 的终端查看摘要。

```bash
aw inspect --config "$AW_HOME/tokenless.yaml" --json
```

检查 Tokenless 卡片和最近的步骤记录。`no_data` 表示尚无统计记录，`unsupported`
表示当前配置没有可查询的指标；出现错误时先检查 Provider 和数据目录。
新生成的 Tokenless 配置已包含查询设置，旧配置的补充方法见
[查询接口参考](../../../developer-guide/zh/aw/providers/tokenless.md#panel-只读查询)。

Tokenless 统计使用 AW 配置中的 Agent 名称标记来源，也就是 `aw run --agent` 后指定的名称。
例如，`qoder-work` 和 `qoder-test` 即使都使用 Qoder，也会分别标记来源。
不同配置使用相同名称时，统计仍可能汇总到一起。

统计反映最近记录中的候选压缩收益，可能包含其他接入产生的数据。结合 Agent 的实际结果确认压缩内容是否进入模型上下文；当前会话的计费节省需按模型服务商的计费用量核算。

## 数据与隐私

AW 审计只保存元数据，Tokenless 使用独立的数据目录。
Tokenless 默认统计可能保存完整的压缩前后工具文本；本地 SLS 日志保存指标与归属信息。
已有遥测采集器可能继续收集这些日志。

Agent 名称可能出现在统计记录和日志中。命名时避免包含敏感信息，
分享统计或日志前请检查其中的名称和内容。

不需要录制时，在启动 AW 之前设置以下变量。若服务已经运行，先退出 Agent 并停止旧服务。

```bash
export TOKENLESS_STATS_ENABLED=0
export TOKENLESS_SLS_ENABLED=0
```

关闭录制不会删除历史数据，也不影响压缩功能。更多设置见
[Tokenless 配置与隐私](../tokenless/configuration-and-privacy.md)。

## 停用

退出 Agent 后停止服务。

```bash
aw service stop --config "$AW_HOME/tokenless.yaml"
```

删除配置中的 Tokenless 步骤及不再使用的 Provider，校验后重新启动。
数据目录按需要保留；只停用功能不会删除统计记录。
