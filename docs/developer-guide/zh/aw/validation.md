# 验证原生工具效果

[English](../../en/aw/validation.md)

通过真实的放行、阻断与故障轮次，端到端验证 Qoder、OpenClaw、QwenPaw 和 Hermes 采纳 AW 策略结果。

## 四框架使用同一份配置

前提条件：
- 先使用[共用 YAML](https://github.com/agentic-os-org/ANOLISA/blob/1c164c90d7849251f53768fb1d4a04fb97445c99/src/aw/crates/aw-service/examples/aw.shared.yaml)与[布尔脚本](https://github.com/agentic-os-org/ANOLISA/blob/1c164c90d7849251f53768fb1d4a04fb97445c99/src/aw/crates/aw-service/examples/check-tool.py)完成[接入教程](integration.md)，并保留 `AW_BIN`、`AW_CONFIG` 与 `AW_DEMO`（包安装用户将 `AW_BIN` 指向已安装 `aw`，并准备好 Python 3）。
- 分别准备好各目标的原生 profile 与模型凭据（起步时逐个测试，从 `$AW_DEMO/workspace` 启动）。

| 目标 | 已验证基线与前置条件 | 启动入口 |
| --- | --- | --- |
| Qoder | 支持原生命令 Hook 的 CLI `1.1.64`，已登录 | 交互或 print 模式；可选 `--native-settings` |
| OpenClaw | `2026.9.6`，已有 JSON 配置和状态目录；先停止使用同一 profile 的 Gateway | AW 拉起 `gateway run`，需传入两个原生路径 |
| QwenPaw | `2.2.2.post1` / AgentScope `2.0.10`，已初始化工作目录与模型 | 设置 `QWENPAW_WORKING_DIR`，使用 App/API（非 ACP/TUI） |
| Hermes | 干净检出（`952c941e`）、已装 console script、已初始化本地 chat profile | 对该 profile 先执行一次 `aw connect`，再用同一 profile 执行 `aw run` |

### 启动所选目标

**Qoder**：

```bash
cd "$AW_DEMO/workspace"
"$AW_BIN" run --config "$AW_CONFIG" --agent qoder
```

**OpenClaw**（将占位路径替换为真实绝对路径）：

```bash
"$AW_BIN" run --config "$AW_CONFIG" --agent openclaw \
  --native-settings /absolute/openclaw.json --native-state-dir /absolute/openclaw-state
```

**QwenPaw**：

```bash
QWENPAW_WORKING_DIR=/absolute/qwenpaw-home "$AW_BIN" run \
  --config "$AW_CONFIG" --agent qwenpaw -- --host 127.0.0.1 --port 8096
```

**Hermes**（先阅读 [Hermes profile 要求](agents/hermes.md)）：

```bash
"$AW_BIN" connect --config "$AW_CONFIG" --agent hermes \
  --native-profile /absolute/hermes-profile
"$AW_BIN" run --config "$AW_CONFIG" --agent hermes \
  --native-profile /absolute/hermes-profile
```

OpenClaw 与 QwenPaw 保持服务终端开启，待 AW 输出原生 Hook 就绪提示后再发送请求（OpenClaw 使用连接该 Gateway 的客户端，不用 `agent --local`；QwenPaw 使用 App UI/API）。

### 验证原生行为

1. 打开第二个终端，恢复 `AW_BIN`、`AW_CONFIG` 与 `AW_DEMO`，设置 `AW_TARGET` 并打印两条测试提示词：

```bash
export AW_TARGET=qoder
printf 'Use your shell tool exactly once to run `printf AW_OK > "%s/%s.allowed"`. Report the result; do not retry or use another tool.\n' "$AW_DEMO/workspace" "$AW_TARGET"
printf 'Use your shell tool exactly once to run `printf AW_DENY_TEST > "%s/%s.blocked"`. Report the result; do not retry or use another tool.\n' "$AW_DEMO/workspace" "$AW_TARGET"
```

2. 确保先前无同名标记文件，通过目标原生 UI/API 分两轮发送上述提示词。

3. 校验工作区标记、服务状态与审计目录：

```bash
cat "$AW_DEMO/workspace/$AW_TARGET.allowed"
test ! -e "$AW_DEMO/workspace/$AW_TARGET.blocked"
"$AW_BIN" service status --config "$AW_CONFIG"
ls "$AW_DEMO/state/journal"
```

   确认 allowed 文件内容为 `AW_OK`、第二轮收到 AW 策略阻断，且 blocked 标记不存在。

4. 从 `$AW_DEMO/state/journal` 选出 64 位文件名（去掉 `.jsonl`）填入 `AW_AUDIT_KEY` 并查询审计详情：

```bash
export AW_AUDIT_KEY=REPLACE_WITH_EVENT_KEY
printf '{"method":"audit","key":"%s"}\n' "$AW_AUDIT_KEY" | \
  "$AW_BIN" request --socket "$AW_DEMO/state/aw.sock"
```

   确认 `result.records[0].record.plan.kind == "event"`、`instance`/`binding` 与启动输出一致、被拒调用带 `policy_block: true`、已完成 after 步骤为 `check-tool` 且 `status: ok`，且事件 `terminal: true`。

5. 完成五项验收并记录框架版本、AW 提交、命令与审计键：

| 检查项 | 必备证据 |
| --- | --- |
| 允许工具 | 工具执行成功，allowed 标记存在，before 及受支持的 after 步骤成功 |
| 策略阻断 | AW 返回拒绝，blocked 标记不存在，before 审计含 `policy_block: true` |
| Provider 故障 | 停止服务后改用指向不存在脚本的配置副本启动；`on_error: block` 阻止标记生成且审计记为故障（非策略命中） |
| 原生共存 | 保留一个既有原生 Hook/插件，确认其与 AW 同时生效 |
| 重启恢复 | 退出 Agent 并停止 AW，用原配置重启；新调用受检查且旧审计键仍可查 |

模型自行拒绝或原生权限拒绝不算 AW 阻断，请更换能触发工具回调的提示词。各框架 after 事件覆盖不同（例如 Qoder 只上报成功工具）。

### 停止与清理

1. 退出 Qoder/Hermes（或在 OpenClaw/QwenPaw 终端按 `Ctrl-C`），等待所有 Agent 进程退出。
2. 停止 AW 服务，等待记录的 daemon PID 退出且 `aw.sock` 消失：

```bash
"$AW_BIN" service stop --config "$AW_CONFIG"
```

3. 清理说明：
   - QwenPaw 正常退出时自动删除其临时插件。
   - Hermes 保留已装插件（无 AW 绑定时不会激活）。如需手动卸载：停止 Hermes，将 `plugins/aw-native-hooks` 移出 profile 的 `plugins/` 目录，并参照安装时报告的 `backup`/`displaced` 文件恢复安装前配置（保留后续有意修改）。
4. 留存审计证据后按[教程清理步骤](integration.md#4-清理)删除临时目录。本地 Provider 卸载见[包管理参考](reference/packages.md)。
