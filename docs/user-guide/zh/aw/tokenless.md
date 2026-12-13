# 使用 Tokenless

[English](../../en/aw/tokenless.md)

`Tokenless` Provider 在 Linux 上压缩工具文本输出以减少模型上下文占用，并可建议输出更精简的命令。
安全检查与 Agent 原生权限继续保持优先。

## 安装并启用

前提条件：
- 按 [Tokenless 指南](../tokenless/index.md)安装后端 CLI。它已内置所需的带补丁 RTK `0.49.0`，无需单独安装 RTK。
- 完成 [AW 安装](installation.md)并设置 `AW_HOME`、`AW_QODER`、`AW_NODE` 和 `AW_OPENCLAW`（见 [OpenClaw 配置](configuration.md#openclaw)）。
- 不要在同一会话中同时启用功能重叠的 Tokenless 原生插件。

1. 解压并将 `Tokenless` Provider 桥接程序安装到用户扩展前缀（root 管理的扩展前缀需使用 `sudo` 和显式 `--scope system`）。

   ```bash
   export AW_VERSION=0.2.4
   export AW_TOKENLESS_BUNDLE="aw-provider-tokenless-$AW_VERSION-linux-$(uname -m)"
   tar -xzf "$AW_TOKENLESS_BUNDLE.tar.gz"
   export AW_EXTENSION_PREFIX="$HOME/.local/lib/aw/extensions"
   install -d -m 700 "$HOME/.local/lib/aw"
   aw install --prefix "$AW_EXTENSION_PREFIX" --bundle "$PWD/$AW_TOKENLESS_BUNDLE"
   export AW_TEMPLATE_DIR="$PWD/$AW_TOKENLESS_BUNDLE/templates"
   ```

2. 核对 Tokenless 的 RTK 版本，生成并校验 `$AW_HOME/tokenless.yaml`，然后启动 Qoder。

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

3. 确认 `"$AW_TOKENLESS_CLI" rtk --version` 输出 `rtk 0.49.0`，且 `aw config validate` 输出 `configuration valid`。

### 模板与打包选择

| 需求 | 操作 |
| --- | --- |
| `aw/v1alpha2` 短能力策略 | 使用 `sec-core-tokenless.json` 并加 `--short` 启用 Shell 扫描与工具输出压缩（见[使用 Provider 能力策略](configuration.md#使用-provider-能力策略)）。 |
| 同时启用 sec-core 扫描 | 安装并启动 [sec-core](security.md)，改用 `sec-core-tokenless.json` 并补充 `SEC_CORE_CLI` 和 `SOCKET`。 |
| 仅使用 OpenClaw | 选用 `tokenless-openclaw.json` 或 `sec-core-tokenless-openclaw.json` 及 [OpenClaw 启动参数](configuration.md#openclaw)。这两个模板采用阻断后重试，避免与先前的审批插件参数冻结冲突。 |
| Qoder 与 OpenClaw 共用 | `tokenless.json` 对 Qoder 执行同次改写、对 OpenClaw 返回重试建议；`sec-core-tokenless.json` 同时为两者加入 Shell 安全扫描。 |
| RPM / Makefile / 其他运行时 | 将 `PROVIDERS_DIR` 设为实际安装根目录、在 YAML 中直接写绝对 `transport.argv`，或参阅 [Tokenless Provider 参考](../../../developer-guide/zh/aw/providers/tokenless.md)。 |

## 压缩 DeepSeek Harness 的工具结果

1. 复制 [aw.deepseek-tokenless-post.yaml](../../../../src/aw/crates/aw-service/examples/aw.deepseek-tokenless-post.yaml) 到 AW 配置目录，并填写 DSH、已安装 Provider、Tokenless CLI 与两个状态目录的路径。
2. 执行 `aw run --config "$AW_CONFIG" --agent dsh -- "检查这个仓库"` 启动，或挂接到启动时已加载 AW 插件的 DSH ACP 进程（见[连接原生 ACP 进程](../../../developer-guide/zh/aw/agents/deepseek-harness.md#连接原生-acp-进程)）。

该配置执行一次原始命令，并在下次模型请求前压缩符合条件的文本输出。

## 运行时会发生什么

- **前置改写**：首个 before 步骤启用 `replace_input` 且所有 before 步骤使用 `on_error: block` 时（AW `0.1.1+`；AW `0.1.0` 使用重试建议），Tokenless 在安全检查和原生权限前于同次调用内改写受支持的命令。见 [PreTool 与权限行为](../../../developer-guide/zh/aw/providers/tokenless.md#pretool-与权限行为)。
- **后置压缩**：压缩受支持的成功文本结果；失败结果、图片和不支持的内容保持原样。
- **失败兜底**：压缩报错、超时或无收益时保留原文；压缩永远不会覆盖安全拒绝。
- **边界说明**：AW 只调用配置中的 Tokenless CLI 绝对路径，不会调用用户单独安装的 RTK；AW 当前不提供压缩结果恢复入口。

## 查看效果

1. 请 Agent 执行一次返回文本的工具调用（例如读取文件或查看 `git status`）。
2. 在设置了相同 `AW_PREFIX`、`PATH` 和 `AW_HOME` 的另一个终端查询摘要：

   ```bash
   aw inspect --config "$AW_HOME/tokenless.yaml" --json
   ```

3. 核对 Tokenless 卡片与近期步骤记录：
   - `no_data`：尚无统计记录。
   - `unsupported`：配置缺少查询段（新生成配置已自带；旧配置补充方法见 [Panel 只读查询](../../../developer-guide/zh/aw/providers/tokenless.md#panel-只读查询)）。
   - 报错：先检查 Provider 路径与 Tokenless 数据目录。

统计按 `aw run --agent` 指定的 AW 目标名区分来源（如 `qoder-work` 与 `qoder-test` 分别记录，不同配置复用同一目标名则会汇总）。
请结合 Agent 实际输出确认上下文采纳，并以模型服务商账单核对计费节省。

## 数据与隐私

AW 审计只保存元数据；Tokenless 使用独立数据目录，默认统计可能保留完整的压缩前后工具文本，本地 SLS 日志则记录指标与目标名（可能被已有遥测采集器收集）。
避免在 Agent 目标名中包含敏感信息，对外分享统计或日志前请先检查内容。

如需关闭录制同时保留压缩功能：

1. 退出运行中的 Agent 并停止现有 AW 服务（`aw service stop --config "$AW_HOME/tokenless.yaml"`）。
2. 重新启动 AW 前设置两个环境变量：

   ```bash
   export TOKENLESS_STATS_ENABLED=0
   export TOKENLESS_SLS_ENABLED=0
   ```

关闭录制不会删除历史数据。更多隐私设置见 [Tokenless 配置与隐私](../tokenless/configuration-and-privacy.md)。

## 停用

1. 退出 Agent 并停止 AW 服务：

   ```bash
   aw service stop --config "$AW_HOME/tokenless.yaml"
   ```

2. 从 YAML 移除 Tokenless 步骤及不再使用的 Provider 条目，执行 `aw config validate` 后重新启动。

停用不会删除 Tokenless 数据目录中的既有统计记录。
