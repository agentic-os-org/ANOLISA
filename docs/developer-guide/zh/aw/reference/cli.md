# CLI 自动化参考

[English](../../../en/aw/reference/cli.md)

本页面向脚本、CI 流水线与审计导出消费者，说明 `aw` 的机器可读输出合同。
公开命令与交互参数见用户手册的 [CLI 命令参考](../../../../user-guide/zh/aw/cli-reference.md)。
运行 `aw commands --json` 获取结构化命令清单，运行 `<子命令> --help` 查看条件约束。

## 隐藏的自动化与协议命令

脚本和 Adapter 可直接调用以下命令。上级命令帮助、Shell 补全和公开命令清单均省略这些入口。在完整命令后加 `--help` 可查看选项。

- `aw commands` 离线列出公开命令。加 `--json` 可获取参数元数据。清单省略 `aw commands` 自身。
- `aw request --socket ABS_PATH [--timeout-ms 1..60000]` 从 stdin 读取一条 JSON 请求并发往已有服务，返回 JSON。默认超时为 5000 ms。详见[本地服务契约](../../../../../src/aw/docs/design/zh/runtime/local-service.md)。
- `aw policy` 通过 stdin 和 stdout 运行 [command Provider 协议](../providers/hooks.md)。
- 应用属主进程直接创建子进程运行 `aw instance prepare --agent TARGET`。应用返回的 `environment` 并保存私有 `binding`。任务结束后，属主进程直接创建子进程运行 `aw instance release --binding FILE`。详见[独立实例接入](../deployment/independent-instances.md)。
- `aw config add-*`、`aw config remove-*` 和 `aw config native-sources` 见[配置编辑器](configuration-editor.md)。

## 输出选择

| 入口 | 输出合同 |
| --- | --- |
| `install`、`uninstall`、`list --installed`、`doctor`、`recover`、`config init/validate/add-*/remove-*` | 可选局部 `--json`（人类模式支持 `--quiet`、`--verbose`、`--color auto\|always\|never`） |
| `service status/stop`、活连接 `connect`、`disconnect`、`instance`、`request`、`config native-sources`、`config show`、`update` | 固定 JSON（不要加 `--json`） |
| 不带 `--pid` 的 `connect --agent TARGET` | 通过退出码判断持久 Hook 接线结果（可能打印设置提示） |
| `inspect` | 必须传 `--json` |
| `run` | 保留原生 Agent 输出、退出码与信号；原样透传 `--` 后参数 |

`--quiet` 与 `--verbose` 互斥，三项人类输出选项均与 `--json` 互斥；`--quiet` 保留错误与清理警告。
`aw uninstall --keep-changed --quiet` 完成卸载后，会为每个保留的路径向标准输出写入一行 `KEPT PATH`。

## 管理报告

```bash
aw config validate --config "$HOME/aw/aw.yaml" --json
aw doctor --prefix "$AW_PREFIX" --json
```

示例输出：

```json
{"format":1,"command":"config remove-hook","status":"succeeded","result":{"kind":"configuration_edited","changed":true}}
```

| 字段 / 状态 | 消费动作 |
| --- | --- |
| `format: 1` | 报告 Schema 版本 |
| `status: succeeded` | 退出码 `0`；读取结构化 `result` |
| `failed` / `cancelled` / `partial` | 退出码 `1`；读取 `error.code`（`partial` 表示恢复未完成） |
| `mutation.committed` | 包变更是否跨过持久提交点 |
| `mutation.recovery` | `not_attempted`、`complete` 或 `incomplete` |
| `warnings` | 检查资源路径并完成剩余清理（已提交卸载可能带警告退出 `0`） |
| `changed: false` | 编辑未改动配置字节 |
| `policy_update_scope: true` | 离线范围校验通过；仍须执行 `aw update` 激活 |
| `result.schema_only: true` | 缺少部署绑定，短策略仅通过 Schema 校验。启动前请指定 `--binding FILE` 重新校验交叉引用和能力。完整校验会省略此字段。 |
| `result.config_revision` | `v1alpha1` 为原始字节小写 SHA-256；已绑定 `v1alpha2` 为展开 JSON 的修订号（未绑定仅报原文摘要） |
| `result.policy_source_sha256`、`result.policy_mapping_sha256` | 短策略原文摘要与实际应用的 Adapter/目标映射摘要（未绑定时省略映射摘要） |
| `result.provider_versions` | 按 Provider ID 列出已启用能力的清单版本（空则省略） |
| `result.candidate_config_revision`、`result.baseline_config_revision` | `config validate --against` 的候选与基线修订号（候选值等于 `result.config_revision`） |

语法错误写入 stderr、stdout 为空并退出 `1`。发布后若发生 I/O 故障，先查询状态再决定是否重试。

## 卸载、发现与独立实例

- **非交互卸载**：始终传入 `--yes`（`aw uninstall --prefix ABS_PREFIX --yes`；system scope 另需 `sudo` 与 `--scope system`）。`--dry-run` 仅预览。`needs_recovery`、`package_in_use` 与 `plan_blocked` 处理见[包管理](packages.md)。
- **命令发现**：`aw commands --json` 离线返回 `format`、`name`、`version` 与 `commands`（`required` 仅标无条件必填；例如运行 `aw config descriptor --help` 可查看全部 17 个内置 `--profile`，仅当目标声明 `sdk.profiles` 或 `sdk.profile_files` 时 `--profile` 可选）。`aw completion <shell>` 支持 `bash`、`zsh`、`fish`、`powershell`、`elvish`。`aw -V` 打印 CLI 版本。
- **独立实例**：`aw instance` 使用 `aw-instance/v1` 信封（`result.state`、操作错误、准备审计键），见[独立实例接入](../deployment/independent-instances.md)。
- **协作式 SDK 监听**：使用 `aw instance list`、`aw connect --sdk-pid PID`（单进程多监听时用 `--sdk-instance ID`）和 `aw disconnect --sdk-instance ID`。配合 `--config` 与 `daemon.startup: on_demand` 时按需启停或复用 AW，`--socket` 要求服务已运行。详见[协作式 SDK 控制](../deployment/native-sdk.md#协作式-attach-与-detach)。

## 公共审计导出

`aw audit-export` 从已有同用户服务状态目录离线读取一页数据（服务可处于停止状态）。

前提条件：
- 使用服务真实状态目录（切勿新建空目录替代）。
- Journal 目录属有效用户且权限 `0700`，源描述符与链文件权限 `0600`。
- 请求文件为普通文件且 `<= 16 KiB`。

1. 编写枚举请求并执行 `aw audit-export`：

```bash
AW_STATE=/absolute/private/state
AW_QUERY="$HOME/aw-audit-query.json"
cat > "$AW_QUERY" <<'JSON'
{"api_version":"audit-export.aw/v1alpha1","operation":{"type":"enumerate","cursor":null,"limit":64}}
JSON
aw audit-export --state-dir "$AW_STATE" --request "$AW_QUERY"
```

2. 将响应中的 `result.next_cursor` 填入下次枚举请求，直至返回 `null`（`result.changed` 提示键集合变化，续页仍推进；定期重扫以获取超出首轮 `through` 上限的新键）。
3. 对每个键，将 `operation` 替换为 `{"type":"read","chain_id":"KEY","cursor":null,"limit":64}`，沿 `result.cursor` 续读直至 `caught_up` 与 `terminal` 同时为 `true`。
4. 原子保存记录与游标，按生产者身份和 UID 去重，重放时比对摘要，结束后删除 `"$AW_QUERY"`。

响应永不包含私有 journal 记录；协议失败返回 `result: null`、稳定 `error` 码并退出 `1`。详见[导出合同](../../../../../src/aw/docs/design/zh/runtime/audit-export.md)。

## 普通 RPC 完成事件审计

同用户集成可通过 `aw request` 上报已完成的 `tool.after` 调用：有文本投影时使用 `event.tool.result_projection.status`，无投影时使用操作层 `result_status`（取值 `success`、`error`、`interrupted`、`denied`；同时提供或存在可识别原生状态时须一致；操作层 `result_status` 要求 `tool.after` 与合法公共工具调用身份）。

- 对 Qoder、Qoder SDK 与 Claude SDK 的 `PostToolUse` 事件，布尔值 `tool.result.isError: false` 或 `tool.result.is_error: false` 同样表达 `success`（显式失败或中断优先；缺失或字符串 `"false"` 不算成功）。
- 脱离框架上报时传 `native: {}` 并在 `tool.result` 保留任意 JSON。AW 保存 `resultStatus` 与原始 `tool.result` 摘要，不受后续 Provider 替换影响。
- 需匹配的 CLI 与 daemon 支持（Rust 调用 `aw_service::Operation::OpenEvent` 设 `result_status: None` 即省略）。

### 集成验证脚本

前提条件：已启动带 `tool.after` Provider 步骤（如 Tokenless `post_tool`）的私有测试服务，`aw` 在 `PATH` 中，已安装 Python 3。设置 `AW_STATE`、`AW_TARGET`、`AW_ADAPTER` 后执行（仅发送合成事件，不启动 Agent 或真实命令）：

```bash
export AW_STATE=/absolute/private/state
export AW_TARGET=openclaw
export AW_ADAPTER=openclaw
python3 - <<'PYTHON'
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid

state = Path(os.environ["AW_STATE"])
target = os.environ["AW_TARGET"]
adapter = os.environ["AW_ADAPTER"]

def rpc(operation):
    reply = subprocess.run(
        ["aw", "request", "--socket", str(state / "aw.sock")],
        input=json.dumps(operation), text=True, capture_output=True,
        check=True, timeout=10,
    )
    return json.loads(reply.stdout)["result"]

binding = rpc({
    "method": "bind", "target": target, "cwd": str(Path.cwd()), "environment": {},
    "capabilities": {
        "adapter": adapter, "version": "audit-example", "entrypoint": "manual-rpc",
        "events": {"tool.before": ["observe", "block"],
                   "tool.after": ["observe", "replace_result"]},
    },
})
instance = binding["instance_id"]
try:
    handle = rpc({
        "method": "open_event", "instance_id": instance, "result_status": "success",
        "event": {
            "name": "tool.after",
            "agent": {"adapter": adapter, "binding_id": target, "instance_id": instance},
            "session_id": "audit-example",
            "tool": {
                "name": "exec", "native_name": "exec", "call_id": str(uuid.uuid4()),
                "input": {"command": "printf AW_AUDIT_EXAMPLE"},
                "result": {"stdout": "AW_AUDIT_EXAMPLE", "exitCode": 0},
                "result_projection": {"text": "AW_AUDIT_EXAMPLE", "status": "success",
                    "content_origin": "command_output", "command": "printf AW_AUDIT_EXAMPLE"},
            },
            "native": {},
        },
    })
    try:
        for step in handle["steps"]:
            print(json.dumps(rpc({"method": "invoke_step", "instance_id": instance,
                "event_id": handle["event_id"], "step_id": step})))
    finally:
        rpc({"method": "close_event", "instance_id": instance, "event_id": handle["event_id"]})
    with tempfile.TemporaryDirectory() as directory:
        request = Path(directory) / "read.json"
        request.write_text(json.dumps({"api_version": "audit-export.aw/v1alpha1",
            "operation": {"type": "read", "chain_id": handle["event_id"],
                          "cursor": None, "limit": 64}}))
        subprocess.run(["aw", "audit-export", "--state-dir", str(state),
                        "--request", str(request)], check=True, timeout=10)
finally:
    rpc({"method": "release_instance", "instance_id": instance})
PYTHON
```

确认 `aw audit-export` 输出 `"error": null`、含 `details.resultStatus: "success"` 与 `details.resultDigest` 的 `ExecutionEvent`，以及每步的 `provider.completed`（因手工 RPC 不证明原生采纳，`event.closed` 保持 `incomplete`）。

### RPC 完成事件错误码

| 错误码 | 原因 | 处理动作 |
| --- | --- | --- |
| `result_status_conflict` | 声明状态、投影状态与原生识别状态冲突 | 统一状态字段后再打开新事件。 |
| `result_status_requires_tool_after` | 非 `tool.after` 事件附带了 `result_status` | 对其他事件类型省略 `result_status`。 |
| `event_invalid` | 归一化事件或结果投影不合法 | 按事件 Schema 修正字段。 |
| `public_event_invalid` | 使用操作层 `result_status` 但缺少有效公共身份元数据 | 补齐 `call_id` 等公共身份字段。 |

被拒绝的请求不会创建 journal 链，也不会执行 Provider。
