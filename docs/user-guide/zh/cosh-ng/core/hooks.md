# Hooks

[English](../../../en/cosh-ng/core/hooks.md)

Hooks 在 Agent 事件前后运行命令，可用于策略检查、通知或补充上下文。只应从可信来源启用 Hooks。

## 启用和管理 Hooks

对于 `cosh-core`，声明 Hook 即默认启用，`hooks.enabled = true` 可省略。
显式设置 `hooks.enabled = false` 会禁用配置 Hook；存在 Hook 定义时会输出警告。
系统或用户配置中的禁用还会阻止 Extension Hook 自动启用。Core 会忽略项目
`.copilot-shell/config.toml` 中的整个 `[hooks]` 段，包括 `hooks.enabled`。
`--bare` 仍会禁用所有 Hook。

在 `~/.copilot-shell/config.toml` 中定义：

```toml
[[hooks.PreToolUse]]
name = "security-check"
command = "/usr/local/bin/my-security-hook"
matcher = "shell"
timeout = 60000
```

在交互式终端中运行：

```text
/hooks
/hooks history
/hooks trust-project
/hooks enable <id>
/hooks disable <id>
```

项目根目录受信任前，`.cosh/hooks` 下的项目 Shell Hooks 不会执行。使用 `/hooks untrust-project` 可以撤销信任。Shell Hook 状态只在当前会话有效；Agent Hook 状态由 registry 持久化。

## 事件名称

| 事件 | 运行时机 | 能否拦截 |
|---|---|---|
| `PreToolUse` | 工具调用前 | 可以 |
| `PostToolUse` | 工具返回结果后，包括执行失败的情况 | 可以 |
| `PostToolUseFailure` | 工具调用失败后 | 不可以 |
| `UserPromptSubmit` | 提交 prompt 时 | 可以 |
| `SessionStart` | 会话初始化后 | 不可以 |
| `Stop` | Agent 停止时 | 可以 |
| `BeforeModel` / `AfterModel` | 模型请求前后 | 不可以 |

`SessionStart` 在处理首个 prompt 之前运行：持久 `cosh-core --headless` 会话在 `initialize` 之后触发，一次性的 `cosh-core --headless PROMPT` 调用同样会触发。`cosh-shell` 自有的一次性传输（`--cosh-shell-transport`）不会由 Core 触发该 Hook。

使用 `matcher` 限制工具事件。Hook 命令从 stdin 接收一个 JSON 对象，其中包含 `hook_event_name`、`session_id`、`cwd`，以及 `tool_name`、`tool_input` 等事件数据。
执行前因参数格式错误被拒绝的调用仍会触发 `PostToolUse` 与 `PostToolUseFailure`，错误文本为拒绝原因。`tool_input` 在参数可解析时为其 JSON 值，否则为原始参数字符串。

处理 `PostToolUse` 时，读取顶层布尔字段 `is_error` 判断工具是否报错。Shell 命令有数字退出码时，顶层 `exit_code` 会保留该值，包括 0。超时、因信号退出或工具没有进程状态时，事件会省略该字段。即使退出码为 0，输出采集不完整等情况仍可能导致工具报错。原有文本仍在 `tool_response.llmContent` 和 `tool_response.returnDisplay` 中。

## 返回决策

向 stdout 写入一个 JSON 对象：

```json
{
  "decision": "block",
  "reason": "Dangerous command",
  "systemMessage": "Command blocked by security policy"
}
```

`allow` 表示继续，`block`/`deny` 表示停止操作，`ask` 请求用户确认。退出码 `2` 也会拦截。
在 `cosh-core` 中，配置 `PreToolUse` Hook 遇到空输出、非法 JSON、超时或非预期的非零
退出码时默认阻断，除非该 Hook 显式设置 `fail_open = true`。Extension Hook 成功时
允许空输出，但执行错误仍默认阻断。Extension Hook 可将 `require_output_when_env` 设为
环境变量名：该子进程变量已设置且不是 `0` 或 `false` 时，空输出视为失败；忽略大小写和
前后空白。未设置保留原行为，空值或非法值要求输出；Hook 的 `env` 覆盖继承的变量值。
这样可让安全模式开启后要求响应，同时保持扩展默认模式兼容。
Cosh 将 `COSH_HOOK_EMPTY_OUTPUT_POLICY` 设置为当次调用实际使用的 `block` 或 `allow`，
覆盖继承值及 Hook 的 `env` 声明。Hook 可通过该内部兼容信号拒绝缺少所需行为的宿主。
它不是认证机制或用户配置选项；若输出失败必须阻止执行，仍须保持 `fail_open = false`。
配置 Hook 可返回 `{}` 显式透传。
默认超时为 60 秒；需要快速完成的检查可以设置更短的 `timeout`。
同一事件的多个 Hook 需要按顺序运行时，设置 `sequential = true`。

如果 `PreToolUse` Hook 通过 `hookSpecificOutput.tool_input` 修改工具参数，
`cosh-core` 会按策略重新检查合并后的参数。修改可能触发审批或阻止调用，
但不能撤销已有的拒绝或审批要求，包括 Hook 的 `ask`。审批提示和执行审计记录
反映最终参数，`tool.requested` 事件保留原始参数的哈希值。

Hook 返回 `ask` 时，可以附带可选的 `approvalReason`：

```json
{
  "decision": "ask",
  "approvalReason": "network access",
  "systemMessage": "Review the full command before approving"
}
```

`approvalReason` 是用户拒绝请求后返回给模型的工具错误中的安全说明。Core 会针对该次
工具调用去除首尾空白、脱敏、限制长度并去重。不要在其中填写命令、权限预览或密钥；
`reason` 和 `systemMessage` 仍只用于 UI，不会复制到面向模型的拒绝信息中。

## 添加上下文或子进程变量

`hookSpecificOutput.additional_context` 会把文本加入 Agent 上下文：`PreToolUse` 和
`PostToolUse` 追加到工具结果，`PostToolUseFailure` 追加到失败的工具结果，
`UserPromptSubmit` / `SessionStart` 以上下文消息加入。`env` 只注入 Hook 子进程：

```toml
[[hooks.SessionStart]]
name = "load-context"
command = "/usr/local/bin/load-context"
env = { TEAM = "platform" }
```

宿主进程不会被修改。变量名必须符合 `[A-Za-z_][A-Za-z0-9_]*`，变量值不会被打印。Extension Hook 使用相同配置和协议，参见 [Extensions](extensions.md)。
