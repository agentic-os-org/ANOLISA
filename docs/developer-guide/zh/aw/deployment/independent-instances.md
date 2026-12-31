# 连接业务自管实例

[English](../../../en/aw/deployment/independent-instances.md)

当应用自行控制进程启停、由 AW 负责策略准备、原生就绪与 Hook 清理时，使用 `aw instance`。
各 Adapter 在确认目标原生回调后，才将实例置为 `ready`。

## 准备原生启动

服务、原生启动与后续热更新共用同一份 `aw.yaml`。准备操作只为已配置入口安装接线，不会把任意未准备的运行中进程变成受管实例。

| 应用 | 首次接入 | 运行时归属 |
| --- | --- | --- |
| Qoder SDK、AgentScope、Pi、Claude SDK | 直接以子进程运行 `aw instance prepare --agent TARGET`，应用返回的 `environment`，在同一进程进入文档指定的 AW 工厂 | 每个任务/会话使用子 Scope |
| QwenPaw App | 在专用 venv 中执行 `aw instance setup`，然后重启一次 App | 复用既有 resident 插件与 reply Scope |
| OpenClaw Gateway、Hermes 本机 chat | 执行 `aw instance setup`，然后重启一次原生命令 | 根原生桥接预占完整 run/轮次并跟踪回调清理 |
| Qoder CLI | 执行 `aw instance setup` 供后续 TUI/print 启动（已有 TUI 可[首请求前 attach](process-attach.md)） | 每个进程在 `SessionStart` 登记根桥接 |

- `aw instance setup` 仅写入返回的 `files` 清单并输出 `environment`（不创建运行实例）。
- `aw instance prepare` 校验 Adapter 并返回 `instance_id`、`environment`、私有 `binding`、`command` 与 `state: pending_ready`。在原 owner 进程应用 `environment` 并确认就绪，切勿将 `command` 当作无关进程另行拉起。
- 就绪后暂停新任务派发、编辑 `aw.yaml` 策略字段并激活：

```bash
aw update --agent TARGET
aw service status --config aw.yaml
```

框架启动代码见 [Agent 指南](../native-agents.md)，排空规则见[策略更新](policy-updates.md)。

## 连接并选择服务代际

直接集成底层 `aw instance` 协议时：

1. 启动服务并发现其代际与配置摘要：

```bash
AW_SOCKET=/absolute/private/state/aw.sock
aw instance --socket "$AW_SOCKET" --connect
```

   确认返回 `api_version: "aw-instance/v1"` 与 `result.connected: true`，并保存完整 `identity` 供后续调用（不启动 daemon，也不执行目标 `argv`）。

2. 每次向 stdin 发送一条 JSON 请求（`<= 1 MiB`）并关闭 stdin（`--timeout-ms 1..60000`，默认 `30000`）：

```bash
aw instance --socket "$AW_SOCKET" --timeout-ms 10000 < request.json
```

## 请求与响应

`register` 请求示例（将 `identity`、`pid` 与 `start_ticks`——`/proc/PID/stat` 第 22 字段的字符串形式——替换为实时值）：

```json
{
  "api_version": "aw-instance/v1",
  "identity": {"generation": "DISCOVERED_GENERATION", "config_revision": "DISCOVERED_DIGEST"},
  "command": {
    "action": "register",
    "key": {"request_id": "application-instance-1", "owner": {"pid": 1234, "start_ticks": "5678"}},
    "target": "target",
    "capabilities": {
      "adapter": "qoder-sdk", "version": "1.0.56", "entrypoint": "sdk-worker",
      "events": {"tool.before": ["observe", "block"], "tool.after": ["observe"]},
      "failure_actions": {}
    },
    "cwd": "/absolute/application/workspace",
    "environment": {"PATH": "/usr/bin:/bin"}
  }
}
```

- **属主与对端核验**：daemon 固定 UID、PID namespace 与 `start_ticks`；须由 owner 进程本身或其直接 CLI 子进程发起调用（拒绝 Shell/代理中转），且准备与确认期间 owner 必须存活。
- **显式上下文**：`cwd` 须为绝对路径；`environment` 不从 daemon 继承。

| action | 必填 `command` 字段 |
| --- | --- |
| `register` | `key`、`target`、`capabilities`、`cwd`、`environment`，可选 `config`（YAML/JSON 字符串，仅策略字段可变更） |
| `register_native` | 同上（仅限已准入的 Qoder/OpenClaw/Hermes 根桥接） |
| `query` | 原请求的 `key` |
| `ready` | 原样返回的 `handle` 与 `policy_revision` |
| `release` | 原样返回的 `handle` |

响应固定包含 `api_version`、`service_protocol`、`identity`、`result`、`error` 与 `audit_key`（`error` 为 `null` 时退出 `0`，否则退出 `1`；即使退出 `0` 也须核对 `result.state`）。

## Ready 与任务 Scope

1. 登记成功返回 `state: pending_ready`、`handle`、`policy_revision`、`routes` 与 `confirmation_timeout_ms: 30000`；待就绪根实例不可执行 Hook。
2. 在原生入口安装 `routes` 后，用原 `handle` 和 `policy_revision` 发送 `ready`。
3. **普通 SDK 根实例**：由 owner（或后代 worker/直接 CLI 子进程）调用 `open_scope`，将 HookBinding 存于权限 `0600` 文件并在 `5 s` 内确认。单个 Scope 贯穿完整请求直至清理结束。
4. **原生根桥接（Qoder/OpenClaw/Hermes）**：工作前预占完整 run/轮次、清理确认后释放；回调对端须属 owner 进程树。
5. **证据采集**：可选证据在就绪或 Scope 确认后启动，实例生命周期内固定不变。
6. **释放**：先停止派发并排空原生工作，再关闭 Scope 或调用 `release`。`release` 仅回收 AW Provider 后代，不停止应用、兄弟实例或 daemon。生命周期失败或超时时不会放行工具。

## 恢复与错误

| 状态 | 含义与动作 |
| --- | --- |
| `preparing` | 登记仍在准备中；继续 `query` |
| `pending_ready` | 准备完成；在剩余窗口（`30 s`）内安装路由并发送 `ready` |
| `ready` | 已就绪；准入的 Scope 或原生桥接可接流 |
| `closing` | 已停止准入；清理排空中 |
| `released` | 资源已回收 |
| `expired` | 确认超时已回收；使用新 `request_id` 重新发起 |
| `failed` | 准备失败；检查内层 `error` 与 `audit_key` |

- **丢包与重放**：用原 `key` 与 `identity` 执行 `query`。相同输入重复 `register` 返回原状态，输入变化报 `registration_request_conflict`。每代 daemon 重放表上限 `4,096` 个 key（满后报 `registration_limit`，需排空并重启 daemon；重启使旧句柄全部失效）。

| 错误码 | 处理动作 |
| --- | --- |
| `stale_service`、`protocol_version`、`registration_protocol_version`、`registration_unsupported` | 对齐客户端与 daemon 版本后显式重连 |
| `registration_input_invalid`、`registration_input_unavailable` | 修正 JSON 或在超时前关闭 stdin |
| `registration_request_id`、`registration_request_conflict` | 修正 key 格式或换用新 `request_id` |
| `registration_owner_mismatch`、`registration_peer_mismatch`、`stale_process`、`bridge_process_mismatch` | 修正进程属主身份或直接子进程调用关系 |
| `registration_handle_mismatch`、`registration_unknown` | 使用完整返回句柄或原 key（`unknown` 非 `ready`） |
| `registration_not_ready`、`registration_confirmation_expired`、`registration_unavailable` | 查询、完成确认或清理后重新登记 |
| `registration_policy_mismatch` | 先安装返回的 `policy_revision` 再发 `ready` |
| `registration_requires_scope` | 通过任务 Scope 执行 Hook，用 `aw instance` 释放根实例 |
| `binding_preflight`、`registration_adapter_unsupported`、`registration_cwd` | 修正目标、能力声明、路由约束或绝对 `cwd` |
| `binding_limit`、`registration_limit`、`connection_limit` | 排空/释放资源或重启 daemon |
| `instance_release_timeout`、`transport_unavailable` | 视为状态未知，查询后再重试 |
| `audit_unavailable`、`service_failure` | 停止派发并排查服务或审计故障 |

## 可运行合同 fixture

在 `src/aw` 运行契约套件（通过真实 CLI 驱动 [independent_owner.py](../../../../../src/aw/crates/aw-cli/tests/fixtures/independent_owner.py)）：

```bash
cd src/aw
cargo test --locked -p aw-service --lib runtime::registration
cargo test --locked -p aw-cli --test service registration::
```

各框架的原生验收另记录于 [native-matrix.json](../../../../../src/aw/tests/native-matrix.json)。

## 清理与回退

通过 `aw instance setup` 接入的 Hermes 本地聊天和 QwenPaw App 在原生入口返回或抛出异常时，
自动调用一次 `aw instance release`。入口最多等待子进程 11 秒，其中包含 CLI 等待 Service 的 10 秒时限。
释放失败时保留原生返回值、异常和退出状态。QwenPaw 保留原有的自定义或忽略 SIGTERM 的处理方式。
使用默认处理方式时，清理后进程仍由 SIGTERM 终止。

释放未确认时，仅当标准错误可写且宿主忽略 SIGPIPE 时，AW 才输出 `AW: instance_release_unconfirmed`。
先检查 Service 状态。进程退出后，按第 2 步清理残留文件。

1. 停止派发并关闭原生工厂/任务后，在 owner 进程仍存活时直接调用 `aw instance release --binding FILE`（仅删除本次准备的私有 `native-*` 目录）。
2. 崩溃后，等待 Service 回收已退出 owner 的资源，再手动删除该次准备记录的暂存目录（已退出 owner 的 binding 不可用于认证 `release`）。
3. 移除持久 `setup` 接线：停止受影响应用，仅删除 `setup` 返回的文件，恢复原启动环境（保留无关 `NODE_OPTIONS`/Python/原生设置），按框架指南清理插件后重启。

协商式直接回调扩展见 [SDK 协议](../../../../../src/aw/docs/design/zh/runtime/native-sdk.md)。
