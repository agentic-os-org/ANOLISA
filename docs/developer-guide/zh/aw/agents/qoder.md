# Qoder CLI

[English](../../../en/aw/agents/qoder.md)

本指南说明如何将 Qoder CLI（已验证基线 `1.1.64`；终端在线附着 `1.1.73`；`compact.before` 支持 `1.1.91`）
通过受管启动（`aw run`）、原生启动预装（`aw instance setup`）或实时 TUI 附着（`aw connect --pid`）接入 AW。
先按[接入教程](../integration.md)构建 AW，再从 `src/aw` 运行源码示例。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管 TUI / print 模式 | `aw run --agent qoder` | `input.submit`、`tool.before`、`tool.after`、`compact.before`（`1.1.64`/`1.1.91` 固定 TUI）、`--native-settings` 合并 |
| 预装原生启动 Hook | `aw instance setup --agent qoder` + 常规 `qoder` / `qodercli` | 多进程共享配置目录、空闲时 `aw update --instance`、`--remove` 无损卸载 |
| 实时终端附着（`1.1.73`） | `aw connect --agent qoder --pid "$QODER_PID"` | 首次请求前附着独占私有 HOME 的 TUI；空闲 `aw update` 与 `aw disconnect` |

## 构建并启动 Qoder

前提条件：在 Linux 上用 `rustup` 和仓库固定工具链构建 AW（尚未通过 `anolisa install` 或 RPM 发布），
另行安装 Qoder CLI（依赖 `--settings`、字面 `args` 命令 Hook、`PreToolUse`/`PostToolUse`、回调身份与退出码 2 阻断）。

1. 从 `src/aw` 构建 AW、核对 `qodercli` 版本、校验
   [Qoder 中性示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.qoder.yaml)
   并启动：

```bash
cargo build --locked -p aw-cli --bin aw
qodercli --version
target/debug/aw config validate --config crates/aw-service/examples/aw.qoder.yaml
target/debug/aw run --config crates/aw-service/examples/aw.qoder.yaml --agent qoder
```

   如需固定特定二进制路径，在 `spec.agents` 下自定义目标名（`adapter: qoder` 决定框架类型）：

```yaml
agents:
  qodercli:
    adapter: qoder
    argv: [/absolute/path/to/qodercli]
```

2. 通过 `--` 传入只读工具提示以验证前后回调（不调用工具的回复不会触发工具 Hook）：

```bash
target/debug/aw run --config crates/aw-service/examples/aw.qoder.yaml --agent qoder -- -p 'Read the current directory name with a tool.'
```

3. Qoder 退出后可查看或停止共享 daemon：

```bash
target/debug/aw service status --config crates/aw-service/examples/aw.qoder.yaml
target/debug/aw service stop --config crates/aw-service/examples/aw.qoder.yaml
```

运行说明：

- **审计投影**：`PostToolUse` 与 `PostToolUseFailure` 均进入 `tool.after`。公共审计从退出码、信号或中断字段推导
  `resultStatus`，`resultDigest` 覆盖归一化结果；缺少元数据时在[审计导出](../reference/cli.md)中保留
  `projection_unavailable`。
- **上下文压缩（`compact.before`）**：CLI `1.1.64` 与 `1.1.91` 的固定策略受管 TUI 支持 `compact.before`
  （短策略 `best_effort` 或 `effects: [observe]` + `on_error: report`）。原生 `PreCompact` 在单一预算内等待观察步骤，
  共用操作 ID，仅传递会话与触发方式（不含正文、路径或自定义指令），失败不阻止压缩。print、预装与可重载入口未开放此事件。

## 恢复已保存的会话

上一个进程退出后，将 `SESSION_ID` 设为已保存的 Qoder 会话 ID。
在原工作目录中选择一条命令运行。

从 `src/aw` 受管启动时，将 `--resume` 放在 AW 分隔符 `--` 之后、`-p` 之前。

```bash
target/debug/aw run --config crates/aw-service/examples/aw.qoder.yaml --agent qoder -- --resume "$SESSION_ID" -p 'Summarize our previous conversation.'
```

已预装启动 Hook 时，直接运行 Qoder。

```bash
qodercli --resume "$SESSION_ID" -p 'Summarize our previous conversation.'
```

Qoder 恢复会话历史。AW 按本次启动的策略处理新输入和工具调用。
Provider 收到的事件保留原会话 ID。AW 也接受 `--resume=<id>`，
拒绝空 ID、未指定 ID 的 `--resume`、`-r`、`--continue` 和 `-c`。

## 单次工具审批

独立 `qoder` CLI 适配器在受管启动、预装启动 Hook 与 TUI 附着下均拒绝 `permission.request` 与 `tool.before` `ask`
策略。在 CLI `1.1.64` 与 `1.1.91` 上，原生 `PermissionRequest` 缺少 `tool_use_id`（`1.1.91`），回传已解析／舍入的
`tool_input`（如 `1234.5678901234567890123` 变为 `1234.567890123457`），且 Bash 执行 `cd` 后仍上报启动目录，
因此独立命令 Hook 无法满足单次审批完整性。需要单次 Bash 审批时，请改用
[Qoder SDK 指南](qoder-sdk.md#bash-单次审批)。

## 准备原生命令启动

将 `argv[0]` 设为实际的 `qodercli` 可执行文件。`$HOME/.qoder` 与启动目录须使用规范绝对路径，归当前用户所有，权限为 `0700`。

每次执行 `aw instance setup` 或 `aw instance setup --remove` 前，先停止 Qoder。
停止其他写入 `$HOME/.qoder/settings.json` 的程序，关闭该文件的所有可写句柄。
其他程序不得修改或替换 AW 的内部临时文件。命令结束后，按路径重新打开当前设置文件再编辑。
在线挂接、探测和解除挂接时，Qoder 可以继续运行。

1. 安装启动 Hook。安装成功后，使用 TUI 或 print 模式启动 `qoder`。

```bash
mkdir -p "$HOME/.local/state/aw"
target/debug/aw instance setup --config aw.yaml --agent qoder \
  --directory "$HOME/.local/state/aw/qoder-startup"
qoder
# 也可使用原生 print 模式：
qoder -p 'Review this harmless prompt.'
```

   原生 `SessionStart` 回调为每个进程独立准备并确认绑定（多 Qoder 进程可共享目录）。启动绑定缺失或过期会阻断输入与工具前回调。

   如果所有适用事件均为可选，且所有步骤都使用 `best_effort`，准备期间版本探测超时或 Service 连接失败时，
   已核验的会话继续按原生方式运行。重新启动 Qoder 可再次接入 AW。
   注册成功后，AW 回调故障时 Qoder 继续执行原生权限检查并交付原生结果。
   每次策略查询的时限为 2 秒。清理单独计时。
   如需添加强制检查，启动新实例。直接热更新会返回 `native_fallback_policy_conflict`。

2. 实例空闲时，编辑允许更新的策略字段并执行：

```bash
target/debug/aw update --config aw.yaml --instance INSTANCE_ID
```

   print 请求保持启动时的策略；自定义设置源、关闭 Hook、worktree 与远程入口不在范围内。

3. 全部进程退出后，按上述要求关闭设置写入程序和可写句柄。异常退出时，等待 Service 清理完成。执行移除命令：

```bash
target/debug/aw instance setup --remove --config aw.yaml --agent qoder \
  --directory "$HOME/.local/state/aw/qoder-startup"
```

   移除会拒绝存活进程，按精确匹配移除 AW Hook 组（被手动改动的 AW 组须先恢复）并保留用户设置。
   TUI 附着另见[独立实例](../deployment/independent-instances.md)。

### 处理安装或移除错误

恢复期间保持 Qoder 停止运行。目录锁只协调同一启动目录下的 AW 安装与移除操作。
发布前检测到冲突时，AW 拒绝发布。交换设置文件后，如果目录同步失败、无法安全读取旧文件或旧文件内容与原始内容不同，AW 会保留旧文件并报告恢复路径。

AW 可能漏检并发修改。通过旧句柄写入的数据可能落在已移除的文件中。
对于这些写入或其他程序放在 AW 临时路径上的替换文件，AW 无法保证完整恢复。

- 如果 AW 报告了被替换的设置文件路径，先检查该文件的所有者和权限。将其与 `$HOME/.qoder/settings.json` 比较。合并需要保留的用户修改。
- 如果 AW 保留了启动描述符，使用原安装参数执行第 3 步的移除命令。确认设置中仍有自己的 Hook。
- 清理期间，如果其他程序替换了正式路径上的描述符，AW 会尝试恢复该替换文件，并避免覆盖更新的文件。如果 AW 报告了恢复路径，请比较两份文件，检查 Hook 引用的配置。

## 检查用户提交

普通 print、TUI、reloadable 与附着 TUI 均通过 `UserPromptSubmit` 命令 Hook 支持 `input.submit`。
按[检查用户提交](../../../../user-guide/zh/aw/security.md#检查用户提交)添加 `sec-core` 的 `scan_user_input`：

- `block` 效果或 `on_error: block` 故障使 Hook 以退出码 `2` 终止并阻止模型请求（`on_error: report` 记录后放行）。
- 原生 `session_id` 与 `request_set_id` 关联同次提交的各步骤。已有原生 Hook 继续启用，其后续追加的上下文不在此快照中。
- 普通 CLI 绑定最多保留 **1,024 次不同受检提交**的防重放记录，达限前请开启新 CLI 会话。

## 纳入原生终端会话

前提条件（Qoder CLI `1.1.73`）：使用独占私有 `HOME` 启动终端（拒绝 print 模式、headless fast hooks 与共用配置目录），
并在 `aw.yaml` 的 `spec.agents.qoder.argv` 中配置匹配的可执行文件。

1. 在首次请求前按 PID 附着，后续在请求间隙空闲更新（多实例用 `--instance INSTANCE_ID`）：

```bash
aw connect --agent qoder --pid "$QODER_PID"
aw update --agent qoder
```

   支持 `input.submit`、`tool.before` 与 `tool.after`；活动请求、工具调用或未确认清理会拒绝更新。

2. 终端空闲后移除附着（仅恢复 AW 自有配置条目，不关闭终端）：

```bash
aw disconnect --agent qoder --pid "$QODER_PID"
```

版本校验与中断恢复见[策略更新](../deployment/policy-updates.md)。

## 保留已有 Hook 与调度

Qoder 继续正常加载 user、project 与 local 配置，AW 仅生成会话级回调条目而不改动这些文件。

1. 如原通过 `--settings` 传入额外 JSON，改用 `--native-settings` 合并：

```bash
target/debug/aw run --config ./aw.yaml --agent qoder --native-settings ./qoder.settings.json
```

2. 如需强制所有匹配的同步 Hook 组按顺序执行，设置 `spec.agents.qoder.qoder.sequential: true`（同事件步骤共享预算）。

约束边界：

- **不支持顺序输入改写链**：若前置命令返回 `updatedInput`，后续收到变更输入的 AW 回调将按 `on_error` 拒绝。
- **拒绝冲突参数与范围**：AW 拒绝直接传 `--settings`、`--setting-sources`、`--headless-fast-hooks` 与禁用 Hook 的设置。
  自定义配置根目录、远程会话与 worktree 不在当前范围内。短选项须拆分传入，并在目标工作目录启动。
