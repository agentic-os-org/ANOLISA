# 用 Ask 审批 Shell 调用

[English](README.md)

`Ask` Provider 会在策略开启后暂停每次命中的 Shell 工具调用，并把实际输入交给应用的审批回调。
只有返回 `allow_once` 才允许执行；拒绝、取消或超时都会阻止本次调用。
`Ask` 通过 `aw-provider/v1alpha2` 在 `tool.before` 实现 `confirm`，不依赖独立后端、界面或持久化状态。

## 试用策略热切换

前提条件：Linux 主机、仓库指定的 Rust 工具链，以及 Python 3.11 或更新版本。

1. 在仓库根目录运行热切换验证。

   ```bash
   make -C providers/ask check-switch
   ```

2. 确认[示例脚本](examples/switch.py)按顺序输出以下结果，并在退出时清理临时配置：
   - `initial not_configured`
   - `unrelated checked`
   - `reject denied`
   - `allow checked`
   - `off not_configured`

未映射的工具经过 Hook 时不会触发审批；示例不执行任何真实 Shell 命令。

## 首次绑定 Ask

1. 在仓库根目录构建并安装 `Ask` 可执行文件。

   ```bash
   make -C providers/ask build
   make -C providers/ask install PREFIX="$HOME/.local"
   ```

2. 在 `aw.yaml` 同目录的部署文件中添加三项配置（完整示例见 [examples/switch.py](examples/switch.py) 中的 `deployment()`）：
   - 将 `ask` 通过 stdio 绑定到 `$HOME/.local/libexec/aw/providers/ask/aw-provider-ask` 的展开绝对路径，并将 `config` 设为空对象。
   - 将安装目录下的 `share/aw/providers/ask/capabilities.json` 内容填入 `capabilities.ask`。
   - 在 `targets.app.shell_tools` 中映射应用的 Shell 工具。

   即使初始关闭审批，也保留以上部署绑定。

3. 在应用环境中将 `AW_SOCKET` 设为 Service 语义套接字（`io.sock`）路径，并在启动时注册审批回调。

   Python（`present` 为已有审批回调，负责向审批人展示工具与输入并响应取消信号）：

   ```python
   import os

   from aw_sdk.sources import LanguageSource

   source = LanguageSource.create(
       endpoint=os.environ["AW_SOCKET"], target="app",
       reloadable=True, on_approval_requested=present,
   )
   ```

   TypeScript：在 `LanguageSource.create` 中传入 `reloadable: true, onApprovalRequested: present`。

4. 保留默认的 `required` 可用性，并在每个会话固定策略版本。
   - 使用 Python 的 `async with source.session()` 或 TypeScript 的 `source.withSession()`，在业务代码运行前固定当前策略。
   - 手动管理会话时，先调用 `await session.prepare()`，并在 `finally` 中调用 `await session.close()`。
   - 只在 AW 返回放行决定后执行已检查的输入。

## 空闲时切换审批开关

1. 在完整的 `aw/v1alpha2` 短策略（`aw.yaml`）中启用审批。

   ```yaml
   apiVersion: aw/v1alpha2
   providers:
     ask:
       shell_approval: enforce
   ```

   需要关闭时，只删除 `ask` 条目并保留其他 Provider；若没有其他 Provider，则写 `providers: {}`。

2. 在控制端将 `AW_MANAGEMENT_SOCKET` 设为 Service 管理套接字（`aw.sock`）路径，暂停新任务派发，并等待现有会话关闭。

3. 在服务配置目录执行热更新。

   ```bash
   aw update --socket "$AW_MANAGEMENT_SOCKET" --agent app --policy aw.yaml
   ```

4. 核对生效版本与目标策略一致后，再恢复任务派发。

### 切换故障排查

| 现象 | 原因 | 处理动作 |
| --- | --- | --- |
| `aw update` 返回 `busy` | 仍有活跃会话或待处理审批 | 完成或取消待审批请求，关闭活跃会话后重新执行 `aw update`（更新请求不会排队）。 |
| 激活前被拒绝 | 策略校验或准入未通过 | 运行中的策略保持不变。修正 `aw.yaml` 后重试。 |
| 超时或响应丢失 | 激活阶段控制端未收到回执 | 先查询当前生效版本，再决定重试或恢复派发。 |
| 返回 `policy_activation_indeterminate` | 激活阶段审计写入失败 | 停止派发，修复审计故障后按目标策略重启 Service 和 worker。详见[失败与恢复](../../docs/developer-guide/zh/aw/deployment/policy-updates.md#失败与恢复)。 |

## 卸载

1. 重启 Service 前，从 `aw.yaml` 移除 `ask` 条目，并从部署文件移除对应绑定。
2. 删除 `$HOME/.local/libexec/aw/providers/ask/aw-provider-ask`、`$HOME/.local/share/aw/providers/ask/capabilities.json` 和 `$HOME/.local/share/doc/aw-provider-ask`。

关闭或卸载 `Ask` 不会影响其他 Provider 和原生 Agent 权限。
本目录随 AW 以 [Apache-2.0](../../LICENSE) 许可证维护，问题请通过仓库 AW Issue 反馈。
