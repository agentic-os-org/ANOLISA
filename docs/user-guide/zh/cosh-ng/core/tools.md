# Agent 工具

[English](../../../en/cosh-ng/core/tools.md)

模型可以使用一组有边界的内置工具。审批模式、明确的允许名单和 Hooks 共同决定调用是否执行。

## 内置工具

| 类型 | 工具 | 常见用途 |
|---|---|---|
| ReadOnly | `read_file`、`read_many_files`、`grep`、`glob`、`list_directory` | 查看文件和路径 |
| FileEdit | `edit`、`write_file`、`save_memory` | 修改文件或保存记忆 |
| ShellExec | `shell` | 执行 Shell 命令 |
| Network | `web_fetch` | 获取 HTTP 资源 |
| Other | `skill`、`todo`、`ask_user_question` | 使用指令、跟踪工作、向用户提问 |

只有在启动 Core 时加入 `--enable-shell-evidence-tool` 才会提供 `cosh_shell_evidence`。已连接的 MCP 工具使用 `mcp__<server>__<tool>` 形式的名称；Extensions 也可以加入自己的外部工具名。

`read_file` 每次最多返回 1,000 行或 25,000 字节。还有剩余内容时，结果末尾会给出总行数和
继续读取所用的 `offset`。`offset` 超出文件末尾时返回错误。

`edit` 要求精确匹配 `old_string`，包括空白字符。默认情况下，匹配必须唯一：`aba` 在 `ababa` 中出现两次，因此 `edit` 不会修改文件。要指定其中一处，请在 `old_string` 中加入更多上下文。设置 `replace_all=true` 时，`edit` 从左到右替换互不重叠的匹配项：将 `ababa` 中的 `aba` 替换为 `X`，结果为 `Xba`。如果多行 `old_string` 只使用 LF 换行符且没有精确匹配，`edit` 会改用 CRLF 换行符再匹配一次，`new_string` 也以 CRLF 写入。包含 `\r` 的 `old_string` 只做精确匹配。

## 持久记忆

`save_memory` 默认将事实加入项目根目录下的 `.copilot-shell/CONTEXT.md`。
设置 `scope="global"` 时改用主目录。已经保存的事实不会重复加入。

Core 在加载会话时会跳过大于 64 KiB（65,536 字节）的上下文文件。项目和全局文件分别
计算大小。如果当前文件或更新后的 Markdown 超限，保存会失败，已有内容保持不变。
请缩短事实或精简文件后重试。

保存会先暂存并同步更新后的上下文，再替换已有文件。替换前发生错误会保留已有文件的
全部字节，存储恢复后可以重试加入该事实。如果替换成功但父目录同步失败，工具会提示
记忆已保存，并警告父目录同步失败。无需重复保存。

保存前，Core 会先锁定 `.copilot-shell/.cosh-memory.lock`，再打开当前上下文文件。
只要还有 Core 实例运行，就应保留该锁文件。所有并发写入者应使用更新后的版本和
同一 OS 账号，锁文件仅供其所有者访问。旧版本锁定上下文文件的 inode，不参与这套协调。

如果 `.copilot-shell` 或 `CONTEXT.md` 是符号链接，Core 仍会拒绝保存。上下文文件
必须是普通文件。为保持硬链接指向的内容一致，上下文存在多个硬链接时会拒绝更新。

原子替换要求对目标目录具有读取、创建和替换权限。它保留 Unix 模式位，但不会将所有者、
所属组、ACL 或扩展属性复制到新 inode。Markdown 格式保持不变，回退无需数据迁移；
降级前应停止并发写入者。

## 审批选择

| Core mode | ReadOnly | FileEdit | Shell、network、MCP、external |
|---|---|---|---|
| `trust` | 执行 | 执行 | 执行 |
| `auto` | 执行 | 执行（敏感写入需询问） | 询问 |
| `recommend` | 执行 | 询问 | 询问 |

在 `auto` 模式下，敏感 `FileEdit` 仍会请求审批：含敏感内容的 `write_file`，以及 `scope: "global"` 或含密钥/敏感信息的 `save_memory`。未知工具名会被拒绝。Core 和交互式 Shell 统一使用 `recommend`、`auto` 和
`trust`；旧的 `balanced`、`suggest` 和 `strict` 输入会归一为 `recommend`。

## 限制模型可见工具

使用 `--tools` 控制暴露范围；只有确实需要跳过审批的精确工具名才使用 `--allowed-tools`：

```bash
cosh-core --headless --tools read_file,grep,ask_user_question
cosh-core --headless --tools empty
cosh-core --headless --allowed-tools mcp__search__query
```

把 `shell`、网络工具或外部工具加入允许名单会授予真实权限，请按任务需要保持名单最小。

## 工作空间与输出边界

文件读取工具以 Core 启动时捕获的工作空间为根；之后在 Shell 中执行 `cd` 不会改变边界，越界路径会被拒绝。搜索结果有大小限制，不完整时会标记截断。进入 Agent 上下文的 MCP 输出上限为 64 KiB。

工具调用失败有两种形式：工具返回标记为错误的结果，或调用本身返回错误。对这两种情况，
Core 最多保留原始错误文本的 25,000 字节和 1,000 行。超出任一上限时，Core 会附加截断提示。

外部工具配置见 [MCP 设置](../mcp.md)，Extension 工具见 [Extensions](extensions.md)。
