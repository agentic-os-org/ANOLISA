# 工作区快照（ws-ckpt）

[English](../../en/ws-ckpt/index.md)

ws-ckpt 利用文件系统 COW（Copy-on-Write）快照为 AI Agent 提供工作区检查点和回滚能力，支持安全实验和恢复；实际耗时取决于文件系统、工作负载和运行环境。

## 概述

AI Agent 修改代码、配置或数据文件时，误操作代价高昂。ws-ckpt 允许 Agent（和用户）：

- 在风险操作前创建 COW 快照
- 按需回滚到历史检查点
- 比较检查点之间的差异
- 通过原生插件或 AW 的 ws-ckpt Provider 自动创建检查点

## 前置条件

- Linux（x86_64 或 aarch64）。
- 工作区所在卷使用 btrfs 文件系统以创建原生 COW 快照，或使用其他文件系统，由 ws-ckpt 创建 btrfs loop image。
- 仅使用 Agent 插件时需要 OpenClaw >= 2026.4.24 或 Hermes；单独使用 CLI 不依赖这两种运行时。

**初始化前先确认工作区路径。** 不要使用 `/`、daemon mount_path 内部的路径或活跃的挂载点。
使用插件或 AW 时，工作区不能是 Agent 启动目录或其父目录。初始化前还应先卸载嵌套挂载，
详见[工作区路径限制](troubleshooting.md#重要注意事项)。

## 安装

已安装 anolisa CLI 时，按系统模式安装 ws-ckpt：

```bash
sudo anolisa --install-mode system install ws-ckpt
systemctl status ws-ckpt.service
ws-ckpt status
```

确认服务正在运行，且 CLI 可以连接 daemon 后再继续。其他安装渠道、RPM 拆包选择和结果检查
见[安装 ws-ckpt](installation.md)。启动失败时，参见[恢复与排障](troubleshooting.md#服务启动失败)。

## CLI 快速入门

把 `/home/user/projects/my-project` 替换为需要保护的已有目录，目录内至少应有一个文件。
初始化会先移走原目录，再准备受管工作区，建议先在可恢复的副本上试用。
按下面的编号顺序操作；[CLI 参考中的示例](cli-reference.md#示例)则是相互独立的单条命令。

### 1. 初始化工作区

```bash
ws-ckpt init -w /home/user/projects/my-project
```

### 2. 创建并查看检查点

```bash
ws-ckpt checkpoint -w /home/user/projects/my-project -m "before changes"
```

**仅在命令退出码为 0 且回执确认已创建快照后继续**（`Checkpoint created: <id>`）。
创建失败或提示 `Empty workspace, no snapshot created.` 时停止，解决原因并重试后再查看列表、预览或回滚。
列表里已有的快照不能证明本次创建成功。

将下面的占位符替换为本次成功回执中的快照 ID，后续命令在同一 shell 中使用
`SNAPSHOT_ID`；重试后，按新回执更新该变量。

```bash
SNAPSHOT_ID='<snapshot-id-from-successful-receipt>'
ws-ckpt list -w /home/user/projects/my-project
```

确认列表中出现这个准确的 ID 后，再修改工作区文件。

### 3. 预览回滚

```bash
ws-ckpt rollback -w /home/user/projects/my-project -s "$SNAPSHOT_ID" --preview
```

预览只报告文件变化，不会实际回滚。
**实际回滚会丢弃该检查点之后的工作区修改。** 确认要恢复到该状态后，再运行：

```bash
ws-ckpt rollback -w /home/user/projects/my-project -s "$SNAPSHOT_ID"
```

这会恢复工作区文件，不恢复 Agent 会话或外部服务状态。
分页、JSON 输出及其他命令见[CLI 参考](cli-reference.md)。

## Agent 快速入门

使用 Qoder 时，参见[通过 AW 自动拍快照](framework-integration.md#通过-aw-自动拍快照)。

使用 OpenClaw 或 Hermes 时，由实际 Agent 用户注册**一种**插件。下面两条命令是二选一，不是顺序步骤。
请在 Agent 空闲时安装或更新：gateway 重启可能打断正在执行的回合。

OpenClaw >= 2026.4.24，安装前先查看[版本限制](framework-integration.md#插件安装)：

```bash
ws-ckpt plugin install --runtime openclaw
```

Hermes：

```bash
ws-ckpt plugin install --runtime hermes
```

按对应的[插件配置](framework-integration.md#插件配置)设置受保护工作区。
安装 ws-ckpt skill 后，对 Agent 说「开始前先做个快照」，再请它列出检查点，确认新快照已出现。
仅安装组件不能证明插件已注册或自动检查点已生效。

权限、默认工作区、自动检查点和卸载步骤见[Agent 接入](framework-integration.md)。
回滚 OpenClaw 工作区前，还应阅读[安全阻断说明](troubleshooting.md#回滚-openclaw-工作区可能触发安全阻断)。

## 按任务查找文档

<a id="方式一anolisa-cli推荐"></a>
<a id="方式二yumalinux需配置-anolisa-yum-源"></a>
<a id="方式三源码编译开发者"></a>

- [安装](installation.md)：安装渠道、RPM 内容和服务检查。

<a id="cli-命令"></a>
<a id="查询大量快照"></a>
<a id="示例"></a>
<a id="回滚的-json-输出"></a>
<a id="diff-输出标记"></a>

- [CLI 参考](cli-reference.md)：命令、独立示例、分页、diff 和回滚输出。

<a id="插件安装"></a>
<a id="openclaw-插件配置"></a>
<a id="hermes-插件配置"></a>
<a id="回滚后的自动检查点"></a>
<a id="hermes-快照列表分页"></a>
<a id="自然语言用法agent-驱动"></a>

- [Agent 接入](framework-integration.md)：通过 AW 接入 Qoder、OpenClaw/Hermes 安装、插件配置、自动检查点和自然语言用法。

<a id="配置"></a>
<a id="daemon-配置"></a>
<a id="存储后端选择"></a>
<a id="cli-配置"></a>

- [配置](configuration.md)：存储后端、daemon 默认值、工作区保留策略和 sidecar 配置。

<a id="服务启动失败"></a>
<a id="cleanup-中断后的快照恢复"></a>
<a id="恢复中断的初始化与悬空注册"></a>
<a id="重要注意事项"></a>
<a id="工作区根目录不能是挂载点"></a>
<a id="回滚-openclaw-工作区可能触发安全阻断"></a>
<a id="常见问题"></a>

- [恢复与排障](troubleshooting.md)：操作中断、悬空注册、挂载限制、OpenClaw 恢复和常见问题。
