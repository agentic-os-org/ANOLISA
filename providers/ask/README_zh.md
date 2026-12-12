# 用 Ask 审批 Shell 调用

[English](README.md)

开启后，**每次命中映射的 Shell 工具**都会请求审批。AW 暂停本次调用，把实际输入交给应用的审批回调。
只有 `allow_once` 能批准本次调用。拒绝、取消或超时都会阻止本次执行。

## 试用热切换

在 Linux 上准备仓库指定的 Rust 工具链和 Python 3.11 或更高版本，从仓库根目录运行以下命令。

```bash
make -C providers/ask check-switch
```

[示例](examples/switch.py) 启动独立的 AW Service，模拟工具调用和审批决定，退出时清理临时配置。
预期依次看到 `initial not_configured`、`unrelated checked`、`reject denied`、`allow checked` 和 `off not_configured`。
未映射的工具经过 Hook 时无需审批。只有两次命中映射的调用发起审批，示例不执行实际 Shell 命令。

## 首次接入

```bash
make -C providers/ask build
make -C providers/ask install PREFIX="$HOME/.local"
```

在 `aw.yaml` 同目录的部署文件中，将 `ask` 绑定到
`$HOME/.local/libexec/aw/providers/ask/aw-provider-ask` 展开后的绝对路径，
使用 stdio 和空配置。把安装目录下 `share/aw/providers/ask/capabilities.json`
的内容填入 `capabilities.ask`，在 `targets.app.shell_tools` 映射应用的 Shell 工具。
示例的 `deployment()` 给出了完整配置。初始关闭审批时也保留这些绑定。

使用配套版本的 Service 和 SDK。将应用的 `AW_SOCKET` 设为语义端点 `io.sock` 的路径。
启动时注册审批回调，向审批人展示实际工具和输入，并响应取消信号。
假设已有 Python 回调 `present`，可以这样接入。

```python
import os

from aw_sdk.sources import LanguageSource

source = LanguageSource.create(
    endpoint=os.environ["AW_SOCKET"], target="app",
    reloadable=True, on_approval_requested=present,
)
```

TypeScript 在 `LanguageSource.create` 中传入 `reloadable: true, onApprovalRequested: present`。
保留默认的 `required` 可用性。开启热更新后，Python 的 `async with source.session()`
和 TypeScript 的 `source.withSession()` 会在业务代码运行前固定策略。
手动创建会话时，先执行 `await session.prepare()`，在 `finally` 中执行 `await session.close()`。
应用只在检查通过后执行已检查的输入。

## 空闲时切换

在完整短策略中加入以下配置即可开启审批。

```yaml
apiVersion: aw/v1alpha2
providers:
  ask:
    shell_approval: enforce
```

关闭时只删除 `ask` 条目，保留其他 Provider。没有其他 Provider 时写 `providers: {}`。
在控制端将 `AW_MANAGEMENT_SOCKET` 设为服务管理端点 `aw.sock` 的路径。
暂停派发任务，等会话关闭后，在服务配置目录执行以下命令。

```bash
aw update --socket "$AW_MANAGEMENT_SOCKET" --agent app --policy aw.yaml
```

核对生效版本后再恢复派发。等待审批期间实例仍处于忙碌状态。
返回 `busy` 或在激活前明确拒绝时，运行中的策略保持原样。更新请求不会排队。
超时或响应丢失时先查询实际版本。若返回 `policy_activation_indeterminate`，停止派发，
修复审计故障后按期望配置重启服务和 worker。详见[失败与恢复](../../docs/developer-guide/zh/aw/deployment/policy-updates.md#失败与恢复)。

Ask 通过 `aw-provider/v1alpha2` 在 `tool.before` 提供 `confirm`，无需独立后端，不做风险分级，不提供界面，也不保存数据。
关闭 Ask 后，其他检查和原生权限仍然生效。卸载时在重启前移除部署绑定，删除安装目录下的可执行文件、能力文件和 `share/doc/aw-provider-ask`。

本目录由 AW 维护，采用 [Apache-2.0](../../LICENSE) 许可证。问题请通过仓库的 AW Issue 反馈。
