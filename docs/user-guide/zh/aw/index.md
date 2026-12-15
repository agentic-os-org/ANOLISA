# AW 快速入门

[English](../../en/aw/index.md)

AW 为 Linux 上的已有 Agent 提供工具安全检查、输出压缩和自定义 Hook 策略。
本页带你完成安装 AW、启动 Qoder CLI、验证一次工具调用，以及停止本地 AW 服务。
Agent 的界面、模型凭据和原生权限仍由原框架管理。

## 开始前准备

- **操作系统**：Linux 主机。CI 预编译归档要求 Linux `x86_64` 且 `glibc >= 2.39`（如 Ubuntu 24.04）。
- **Agent**：已安装并登录 Qoder CLI（`qodercli` 在 `PATH` 中，已验证基线为 `1.1.64`）。其他 Agent 见[配置与启动](configuration.md)。
- **账号权限**：以普通用户身份执行下文所有命令。

## 1. 安装 AW

1. 从 GitHub Releases、CI 产物或[源码构建指南](../../../../contribute/zh/aw/building.md)获取 `aw-core` 归档，并按[安装指南](installation.md#获取安装包)校验完整性。

   `anolisa install aw` 和公开 AW RPM 渠道尚未提供。若已安装 AW，将 `AW_PREFIX` 设为安装前缀后直接跳到第 2 步。

2. 解压归档并将 `aw` 安装到 `$HOME/.local`。

   ```bash
   export AW_PREFIX="$HOME/.local"
   make install PREFIX="$AW_PREFIX"
   export PATH="$AW_PREFIX/bin:$PATH"
   aw --version
   ```

3. 确认 `aw --version` 输出已安装版本号且退出码为 `0`。

## 2. 生成配置

将配置文件和运行状态保存在安装目录之外的私有目录（权限 `700`）中。
下方初始配置使用空策略启动 Qoder，不需要安装任何 Provider 或后端组件。

1. 设置环境变量并创建私有目录。

   ```bash
   export AW_HOME="$HOME/aw"
   export AW_QODER="$(command -v qodercli)"
   install -d -m 700 "$AW_HOME" "$AW_HOME/workspace"
   qodercli --version
   ```

   确认 `AW_QODER` 指向可执行文件的绝对路径。

2. 生成并校验 `aw.yaml`。

   ```bash
   aw config init --prefix "$AW_PREFIX" \
     --config "$AW_HOME/aw.yaml" --state-dir "$AW_HOME/state" \
     --qoder "$AW_QODER"
   aw config validate --config "$AW_HOME/aw.yaml"
   ```

   `aw config init` 不会覆盖已有的 `aw.yaml`。确认 `aw config validate` 输出 `configuration valid`。

<a id="一次运行"></a>

## 3. 启动并验证工具调用

1. 进入工作区目录并通过 AW 启动 Qoder（`qoder` 为 `aw.yaml` 中生成的目标名）。

   ```bash
   cd "$AW_HOME/workspace"
   aw run --config "$AW_HOME/aw.yaml" --agent qoder
   ```

2. 确认终端先输出 `AW instance ...; service ...`，再进入 Qoder 界面。

3. 请 Qoder 使用工具读取当前目录，按原生提示授权，并确认返回结果正常显示。

本次运行验证了基础启动链路。空策略不执行安全扫描或输出压缩；继续按[增加能力](#增加能力)启用对应 Provider。

## 4. 使用后停止

停止本地 AW 服务前，先退出所有共享 `$AW_HOME/aw.yaml` 的 Agent。

1. 退出 Qoder。
2. 查看状态并停止 AW 服务。

   ```bash
   aw service status --config "$AW_HOME/aw.yaml"
   aw service stop --config "$AW_HOME/aw.yaml"
   ```

3. 确认 `aw service stop` 退出码为 `0`。停止服务会保留配置和审计数据。

启动排障、升级与完整清理见[运行维护](operations.md)。

<a id="选择需要的能力"></a>

## 增加能力

安装所需 Provider 及其后端组件，使用 `aw/v1alpha2` 短能力策略（启用 Shell 扫描与工具输出压缩）或完整 `aw/v1alpha1` 模板启用策略，并通过实际工具调用验证效果：

| 目标 | 指南 |
| --- | --- |
| 压缩工具输出 | [使用 Tokenless](tokenless.md) |
| 检查命令、提示词、PII 与 Skill | [使用 sec-core](security.md) |
| 关联 AgentSight 运行记录 | [接入 AgentSight](observability.md) |

Agent 原生权限保持优先；AW Hook 检查不能替代 OS 沙箱隔离。

<a id="从这里开始"></a>

## 后续使用与参考

| 要做什么 | 阅读哪一页 |
| --- | --- |
| 选择其他 Agent、启用短策略或修改规则 | [配置与启动](configuration.md) |
| 查询子命令、参数、默认值与示例 | [CLI 命令参考](cli-reference.md) |
| 查看状态、停止服务、升级或排障 | [运行维护](operations.md) |
| 对比 Hook、MCP 与策略更新支持范围 | [能力支持矩阵](capabilities.md) |
| 接入 Python 或 Node.js SDK 应用 | [Runtime SDK](../../../developer-guide/zh/aw/deployment/native-sdk.md) · [Python SDK](../../../developer-guide/zh/aw/deployment/python-sdk.md) |
| 开发并挂接外部 Provider | [Provider 开发](../../../developer-guide/zh/aw/providers/index.md) · [执行协议](../../../developer-guide/zh/aw/providers/protocol.md) |
| 浏览全部接入与部署文档 | [开发指南](../../../developer-guide/zh/aw/index.md) |
