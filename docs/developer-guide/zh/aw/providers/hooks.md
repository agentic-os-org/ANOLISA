# 编写自定义 Hook

[English](../../../en/aw/providers/hooks.md)

本页帮助你按需选择并在 AW 中接入自定义 Hook：轻量布尔脚本、已有框架原生命令，或结构化 `aw-provider/v1alpha2` Provider。

## 选择 Hook 形式

| 形式 | 协议 | 适用场景 |
| --- | --- | --- |
| 布尔规则 | `aw-hook/v1alpha1`（默认） | 只需返回 JSON `true` 或 `false` 的简单放行/阻断/观察脚本 |
| 原生命令 | `native-hook/v1alpha1` | 原样复用已有的特定框架 Hook 脚本 |
| 结构化 Provider | `aw-provider/v1alpha2` | 需要动态返回效果（`replace_input`、`replace_result`、`ask`）或校验私有配置 |

三种形式均遵守共享事件预算、`match.tools` 选择器与 Adapter 能力边界。

## 布尔规则

布尔规则从 stdin 读取一条标准化工具事件，向 stdout 输出 JSON `true` 或 `false`（上限 `32` 字节），将诊断写入 stderr，并以退出码 `0` 结束。

1. 将脚本保存到绝对路径（例如 `/absolute/check.py`）：

```python
import json
import sys

event = json.load(sys.stdin)
print(json.dumps("AW_DENY_TEST" in json.dumps(event["tool"]["input"])))
```

2. 在 `aw.yaml` 的 `spec` 下添加 Provider 与步骤（或在 `aw/v1alpha2` 短策略中使用 `hooks` 字段，见[配置参考](../configuration.md)）：

```yaml
providers:
  command:
    transport:
      type: stdio
      location: agent
      argv: [/usr/bin/python3, /absolute/check.py]
    timeout_ms: 1000
    max_output_bytes: 32
events:
  tool.before:
    enabled: true
    required: true
    steps:
      - id: check-command
        provider: command
        effects: [block]
        reason_code: demo_marker_denied
        on_error: block
```

- 返回 `true` 触发步骤声明的 `effects`，返回 `false` 不触发效果。
- 此示例省略了 `reply`。空输出、非零退出、超时、非法或超限输出按 `on_error` 处理。
- 若要静默通过或返回拒绝原因，请先确认退出码 2 的 stderr 可向调用方公开。然后在命令项中设置 `reply: decision`，并按需提高 `max_output_bytes`。参见[命令 Hook 回复](../configuration.md#命令-hook-回复)。
- 若要生成带布尔规则的新配置，在[安装指南](../../../../user-guide/zh/aw/installation.md)的 `aw config init` 末尾追加 `--provider command --check /usr/bin/python3 --effect block -- /absolute/check.py`，或按[配置编辑命令](../reference/configuration-editor.md)逐步添加。

## 复用原生命令

复用已有框架脚本时：

1. 在 Provider 上声明 `protocol: native-hook/v1alpha1` 和 `config: {}`。
2. 在步骤中填写 `native: {}` 和 `on_error`，省略 `operation` 与 `effects`。
3. 在 `transport.argv` 中传入字面参数数组（需要 Shell 语法时显式使用 `["/bin/sh", "-c", "..."]`）。

原生命令直接接收框架回调原始 stdin，输出与退出码由所选 Adapter 解释（例如 Qoder 退出码 `2` 可阻断工具）。

## 扩展为 Provider

需要结构化候选效果或校验私有配置时，请实现 [Provider 协议](protocol.md)。
新规则完成后，按[原生效果验收](../validation.md)验证允许、阻断、故障与清理。
