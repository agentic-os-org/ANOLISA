# 工具审批

[English](../../../en/cosh-ng/shell/approval.md)

Agent使用受保护工具前，`cosh`可能显示审批卡片。允许操作前，请检查工具、输入内容、风险和Hook警告。

## 选择审批模式

运行时使用`/mode approval <mode>`切换，也可以设置`shell.approval_mode`。

| 模式 | 行为 |
|------|------|
| `recommend` | 只解释和建议；除显式 `allowed_tools` 外不自动执行有副作用的工具，只读检查仍可能运行。 |
| `auto` | 默认模式。符合条件的只读或低风险工具可以自动执行；高风险、受保护或外部操作会先询问。 |
| `trust` | 二次确认后，本次会话中的Provider工具请求自动执行。 |

显式配置的 `agent.allowed_tools` 条目优先于模式限制。

在 `auto` 模式下，符合条件的简单只读命令可以使用 `2>/dev/null` 或
`2>>/dev/null` 抑制 stderr，无需审批卡片。支持重定向操作符后的空格，
以及 `/dev/null` 外的引号，例如：

```sh
find /tmp -maxdepth 3 -name '*cosh*' 2>/dev/null
```

抑制 stdout（`>/dev/null`、`1>/dev/null`）、混合输出重定向和重定向到普通文件
仍需审批。命令仍须通过只读规则和风险检查；抑制 stderr 不会使修改类命令获得
自动执行资格。执行结果保留 stdout 和退出状态，命令失败时也不例外。

启用 tokenless RTK 重写后，被包裹的命令
（Tokenless 链接 RTK 时为 `env TOKENLESS_* … /usr/bin/tokenless rtk <命令>`；
使用单独的 RTK 时为 `env TOKENLESS_* … /usr/bin/rtk <命令>`，或 RTK 自己输出
绝对路径时的 `/usr/bin/rtk <命令>`）保持相同的豁免资格：
cosh 评估被包裹的只读命令，并执行包裹后的形态，
因此 RTK 的输出压缩在免审批路径上仍然生效。
`TOKENLESS_DATA_DIR` 与会话的 tokenless 状态目录不一致时，仍需审批。

这些自动命令在请求时的工作目录中使用受控环境执行。`HOME`、`LANG`、
`LC_ALL`、`LC_CTYPE` 和 `TZ` 来自 cosh 进程；交互 shell 后续通过 `export`
做出的修改不会同步，`GIT_*` 变量也不会传入。因此，时区、locale 和 Git
相关结果可能与在该 shell 中执行相同命令不同。需要 shell 当前环境的命令，
请直接在前台 shell 中执行。

`printenv` 不在内置只读白名单中。默认 `auto` 模式下它需要审批卡片：分类器无法
判断哪些变量名存有敏感值，而裸 `printenv` 会输出全部环境变量。该门禁只移除
`printenv` 的内置只读自动批准；显式信任设置与运行时只读配置仍然生效：匹配显式
命令信任键（`trusted_commands`）的请求在 `auto` 模式下仍可免卡执行，`trust` 在
二次确认后自动执行 Provider 工具请求，`shell.readonly` 覆盖与
`shell.readonly_disabled` 继续控制只读资格（见[配置](../configuration.md)）。

搜索敏感关键词的只读命令（`grep`、`rg`、`find`、`head`、`tail` 或 `cat` 带有
`password`、`token`、`secret`、`credential`、`apikey`、`api_key` 等参数）在默认
`auto` 模式下需要审批卡片。裸命令、`2>/dev/null` 形式、RTK 包装形式以及
`pwd && grep -rn password .` 这类复合命令都适用。

### auto 模式下的 git 命令

默认 `auto` 模式下，所有 git 命令都需要审批卡片，没有内建的 git 免审批
例外。git 会读取所在仓库的 `.git/config` 与 `.gitattributes`，而这些文件
可以指定 git 自行执行的程序：索引刷新时的 `core.fsmonitor`、生成补丁时的
`diff.<driver>.textconv`、验证签名时的 `gpg.program`、partial clone 按需
抓取缺失对象时的远端传输（`core.sshCommand`、凭据助手），以及分页器。
前台 shell 还可能把看似字面量的参数展开（bash 通配、zsh `EXTENDED_GLOB`）
成进入上述路径的选项。只读分类器看不到仓库配置，也看不到 shell 展开，
因此 git 命令改为先询问，而不是自动执行。

非 git 的只读命令保持原有免审批行为。如需让特定 git 命令免卡片执行，
请显式使用 trust 模式或 `shell.readonly` 覆盖；两者都是操作者的明确选择。

### auto 模式下的 cargo metadata 与 cargo tree

默认 `auto` 模式下，`cargo metadata` 与 `cargo tree` 同样需要审批卡片，
不再属于内置只读免审批白名单。Cargo 会读取当前仓库及其上级目录中的
`.cargo/config.toml`，而该配置可通过 `[build]` 下的 `rustc`、
`rustc-wrapper`、`rustc-workspace-wrapper`，以及凭据提供程序或 git
拉取器在解析依赖时执行任意外部程序。只读分类器看不到仓库内的 Cargo
配置，因此 `cargo metadata` 与 `cargo tree` 改为先询问，而不是自动执行
（诸如 `cargo --version` 等纯版本查询仍保持只读）。如需免卡片执行，请显式
使用 trust 模式或 `shell.readonly` 覆盖；两者都是操作者的明确选择。

使用下面的命令二次确认trust模式：

```text
/mode approval trust confirm
```

Trust模式不是无条件绕过。`reboot`、`shutdown`、`halt`等无法恢复的系统控制命令仍需审批卡片，高风险请求也不能创建持久trust key。无法排除这类程序时，命令同样需要审批卡片，例如`$(...)`里有控制流，或引号不配对（包括注释里的引号，如`ls # don't`）。

### auto 模式下的 Kubernetes 命令

内置只读白名单不会自动批准任何 `kubectl` 命令。集群命令（如 `get`、
`describe` 和 `top`）可能读取 kubeconfig，并由其中的 `exec` 凭据插件在本机
启动程序。白名单也会让 `version --client` 保持在审批路径中，避免依赖区分
仅查询客户端与连接集群的形式。操作者可以为可信的 kubeconfig 添加明确的
`shell.readonly` 覆盖；该覆盖也代表信任相应的凭据插件。

## 查看并处理卡片

检查工具名称、输入预览、风险和Hook警告，然后选择**批准**或**拒绝**。预览被截断时使用**详情**：同一张卡片切到分页详情，上下键查看完整命令和输出/授权边界，左右键返回操作视图；在详情上按 Enter 不会批准请求。有多个请求排队时，卡片会显示队列位置。

较长或多个 Hook 通知在主卡显示短摘要，优先显示最强的决定；**详情**保留每条通知的完整内容。

批准`shell`工具后，`cosh`会在前台bash或zsh中执行命令。命令输出和交互提示仍在终端显示，也可以按`Ctrl+C`中断。已批准的前台命令会逐个执行。

**终端输出不会脱敏**，可能留在滚屏记录中。普通静态资源检查不再重复警告，**详情**仍说明这一边界。能识别的环境变量值、敏感来源和完整进程参数会在批准前给出具体提醒；无法预判的输出保留中性说明。提示仅帮助阅读，不表示没有被提醒的命令就安全。

焦点移到**本轮全部允许**时，卡片说明会批准当前请求，并让同轮已排队及后来到达的合格 Shell 工具免逐条确认；选择其它动作时不重复展示这段范围正文。既有排除规则不变：高风险、强制 Hook、本地 Shell 请求、缺失执行绑定和被规则阻止的重试不继承授权。即使没有卡片，实时输出仍原样显示；不希望值出现在终端时，请拒绝请求。

模型预览和审计副本各有长度与脱敏边界。`preview_redacted` 也可能表示截断或家目录替换，不一定发现了凭据；`preview_included` 不证明没有凭据。这两个状态都不描述实时终端或滚屏。

已批准命令等待密码、pager或普通终端输入时，`cosh`可以显示提示，并在默认120秒后中断等待。设置`shell.input_wait_timeout_secs = 0`可关闭超时；全屏TUI和管道读取不受此限制。

审批决定会保存在运行日志中。启用审计日志后，脱敏副本也会写入审计时间线；需要追查时请看[审计指南](../cli/audit.md)。

## 配置

```toml
[shell]
approval_mode = "auto"
trusted_commands = ["ls", "cat", "echo"]
input_wait_timeout_secs = 120
```

将 `input_wait_timeout_secs` 设为非负整数。计时器只计算已批准的命令等待终端输入的时间。
例如，在配置文件中设为 `30`，再用 `COSH_SHELL_INPUT_WAIT_TIMEOUT_SECS=60`
启动 Cosh，本次会话的超时时间就是 60 秒。若环境变量的值无效（如 `60s`），
配置文件中的 30 秒仍然生效。两处都没有有效值时，默认等待 120 秒。

`trusted_commands`只匹配精确trust key，不按任意命令片段匹配，也不能绕过无法恢复命令的安全门禁。环境变量覆盖见[配置](../configuration.md)。

配置和环境变量也兼容旧值 `balanced`、`suggest` 和 `strict`，并按
`recommend` 处理。非法值会安全回退到 `recommend`；`/mode` 只接受三个
canonical 名称。
