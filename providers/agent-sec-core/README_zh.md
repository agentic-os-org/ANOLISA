# sec-core Provider

[English](README.md)

`sec-core` Provider 将 AgentSecCore 的安全检查与工具失败诊断接入 Linux 上的 AW。
可按需选择代码扫描、PII 脱敏、Skill 校验、会话绑定、单次 Bash 沙箱或失败提示。
本目录维护 AW 桥接程序（`aw-provider-sec-core`），后端 CLI 与守护进程由 `src/agent-sec-core` 提供。

## 支持的操作

| 操作 | Hook 阶段 | 用途 | 文档 |
| --- | --- | --- | --- |
| `check_session_dir` | `tool.before` | 在本地检查显式路径是否超出会话根目录 | [会话目录检查](../../docs/developer-guide/zh/aw/providers/sec-core.md#在工具调用前检查会话目录) |
| `inject_violation_reason` | `tool.after` | AW 上报 `error` 时，查询 Agent 进程树近期的文件拒绝，并向可改写的文本结果追加可能原因 | [权限与限制](../../docs/developer-guide/zh/aw/providers/sec-core.md#工具失败诊断) |
| `scan_code` | `tool.before` | 执行前扫描代码或 Shell 参数 | [配置指南](../../docs/developer-guide/zh/aw/providers/sec-core.md#配置-provider) |
| `scan_prompt`、`scan_user_input` | `input.submit` | 模型调用前阻断提示词注入与敏感用户输入 | [提交检查配置](../../docs/developer-guide/zh/aw/providers/sec-core.md#用户提交检查) |
| `scan_tool_input`、`scan_tool_output`、`check_final_tool_output` | `tool.before`、`tool.after` | 阻断敏感工具参数，并对工具输出中的 PII 脱敏或替换 | [工具 PII 示例](examples/aw.tool-pii.yaml) |
| `check_skill` | `tool.before`、`input.submit` | 加载前校验原生 `Skill`（Hermes 为 `skill_view`，Pi 为斜杠 Skill 输入） | [Skill 校验](../../docs/developer-guide/zh/aw/providers/sec-core.md#加载前校验-skill) · [Pi 接线](../../docs/developer-guide/zh/aw/agents/pi.md#校验-skill-输入) |
| `sandbox_bash_approval` | `tool.before` | 须配置 `bash_sandbox_approval: true`；PDP 要求审批时向原生宿主询问一次，展示命令、目录与申请的权限 | [AW Bash 沙箱指南](../../docs/user-guide/zh/agent-sec-core/sandbox.md#为-aw-的-bash-调用启用沙箱) |
| `sandbox_bash` | `tool.before` | 通过 `replace_input` 为单次 Bash 调用准备沙箱权限；默认单步，配置 `bash_sandbox_approval: true` 时消费前一步 confirm 批准 | [AW Bash 沙箱指南](../../docs/user-guide/zh/agent-sec-core/sandbox.md#为-aw-的-bash-调用启用沙箱) |
| `bind_session` | `session.start` | 为 Linux 工具线程归属分配持久会话槽号 | [会话注册表约定](../../docs/developer-guide/zh/aw/providers/sec-core.md#绑定-linux-工具会话) |

## 选择传输方式与失败行为

| 选项 | 可选值 | 行为说明 |
| --- | --- | --- |
| `--transport` | `cli`（默认）\| `daemon` | `daemon` 直接经 `--socket` 执行扫描操作，不拉起 `agent-sec-cli` 子进程。启用 `check_skill` 或 `sandbox_bash` 时仍需传 `--cli`。切回 `--transport cli` 即可回退。 |
| `pii.output_mode` | `mask` \| `replace_result` \| `observe` | `mask` 脱敏敏感片段并保留上下文（需返回 `summary.ruleset_id` 的 V2 后端）；`replace_result` 用安全提示替换整段文本槽；`observe` 仅报告风险。 |
| `unmapped_tool` | 报错（默认）\| `observe` | 选中的工具缺少 `config.tools` 映射时，`scan_code` 默认返回错误。设为 `observe` 后仅观察不扫描。 |
| `on_error` | `report` \| `block` \| `withhold_result` | 可选诊断示例使用 `report`。必需的前置安全检查使用 `mode: block` 和 `on_error: block`。必需的输出检查使用 `on_error: withhold_result`。 |
| `bash_sandbox_approval` | `false`（默认）\| `true` | `false` 为仅支持 `replace_input` 的入口运行单步 `sandbox_bash`；`true` 为同时支持 `ask` 与 `replace_input` 的交互式入口启用 `sandbox_bash_approval` 加 `sandbox_bash` wrap。须配置 `bash_sandbox`。 |

`scan_code` 使用 `match.tools` 按标准名（如 `bash`）或精确选择器（`native:<adapter>:<name>`）匹配工具，并在 `config.tools` 中按规范化的 `event.tool.name` 映射输入。
随附的 [Qoder 示例](examples/aw.yaml)在前后两个阶段都匹配原生 `Bash`，未列出的工具保持原生行为。
启用 Skill 校验时，设置 `config.skill: true`，并在 `tool.before`（Pi 上为 `input.submit`）绑定 `check_skill`。

## 构建、安装与测试

在 Linux 的仓库根目录依次执行以下步骤：

1. 编译桥接程序。

   ```bash
   make -C providers/agent-sec-core build
   ```

2. 暂存安装到目标根目录。省略 `DESTDIR` 可按当前权限直接安装；设置 `AWPRJ` 可为私有路径添加命名空间。

   ```bash
   make -C providers/agent-sec-core install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
   ```

   安装只复制桥接程序（`aw-provider-sec-core`）、示例、私有 schema 和文档，不安装也不启动 `agent-sec-core` 后端。

3. 运行单元测试与 daemon 传输测试。

   ```bash
   cargo test --locked --manifest-path providers/agent-sec-core/Cargo.toml
   cargo test --locked --manifest-path providers/agent-sec-core/Cargo.toml --features testing --test daemon_transport
   ```

   确认两条 `cargo test` 命令均返回 `0 failed`。

在 `spec.providers.<id>.transport.argv` 的第一项填写已安装的 `aw-provider-sec-core` 绝对路径。诊断示例使用的 Provider ID 为 `security`。
独立归档构建步骤见[源码构建指南](../../contribute/zh/aw/building.md)。

## 维护信息与参考

- 维护人：`@kongche-jbw`（[CODEOWNERS](../../.github/CODEOWNERS)）
- 许可证：[Apache-2.0](../../LICENSE)
- 后端源码：[agent-sec-core](../../src/agent-sec-core/README_zh.md)
- 完整配置与运维：[sec-core Provider 指南](../../docs/developer-guide/zh/aw/providers/sec-core.md)
- 配置示例：[aw.yaml](examples/aw.yaml) · [aw.tool-pii.yaml](examples/aw.tool-pii.yaml) · [aw.violations.yaml](examples/aw.violations.yaml) · [协作与分发约定](../README_zh.md)
