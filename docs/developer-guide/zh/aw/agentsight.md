# AgentSight 接入参考

[English](../../en/aw/agentsight.md)

在 `spec.agents.<target>.evidence` 中配置可选 AgentSight 来源，让 AW 自动关联原生回调并采集有界证据。
首次安装与日常使用请看[用户指南](../../../user-guide/zh/aw/observability.md)。

自动观测覆盖 Qoder CLI、OpenClaw 与 Hermes（以及受限 `--reloadable` 模式下的 QwenPaw）；普通 Qoder SDK、QwenPaw 与 Pi/Claude 常驻入口要求 `evidence.mode: off`。
来源不可用时 AW 保留本地审计，不依赖动作 Provider 或 eBPF，也不启用语义评估。

## 前提与配置

1. 安装支持 `aw-service/v1alpha7` 的同构 AW 客户端、回调与 daemon（见[安装指南](../../../user-guide/zh/aw/installation.md)）。升级前退出会话并用旧二进制停止旧 daemon，保留 Journal 历史；Provider stdio 保持 `aw-provider/v1alpha2`。
2. 独立部署已启用认证的 AgentSight 查询服务（见 [AgentSight 部署](../../../user-guide/zh/agentsight/deployment.md)）。AW 校验 auth-status 与 `ATIF-v1.7`，不调用 `/health`，也不按产品版本准入。
3. 在 `spec.agents.<target>` 下添加 `evidence` 块（除 `mode` 外均为必填，省略 `mode` 默认 `auto`）：

```yaml
evidence:
  mode: auto
  source_id: local-sight
  endpoint: http://127.0.0.1:7396
  query_timeout_ms: 1000
  query_bytes: 1048576
  max_items: 32
  max_bytes: 262144
```

### 传输要求与字段上限

- **Endpoint**：远程地址必须使用 HTTPS 并校验证书/主机名；HTTP 仅允许字面量 loopback 地址（`loopback_unauthenticated`，忽略 `token_file`）。只填服务 origin，不带 `/api`、userinfo、query 或 fragment。
- **HTTPS `token_file`**：HTTPS 必填；须为当前用户所有、无组及其他权限的普通文件（`<= 4096` 字节，禁止符号链接）。切勿在命令行传入 token 正文。

| 字段 | 上限与说明 |
| --- | --- |
| `mode` | `auto` 或 `off`（能力准入实现前拒绝 `required`） |
| `source_id` | 1–128 位 `[A-Za-z0-9._-]`（仅作标签，不代表进程身份） |
| `query_timeout_ms` | `1..60000` ms（自动启动/观测读取上限 `1000` ms） |
| `query_bytes` | `1..4194304` 字节响应总量（含兼容探测） |
| `max_items` | `1..128` 条投影记录（含原生候选） |
| `max_bytes` | `4096..2097152` 字节完整投影上下文 |

## 运行与查看

1. 启动目标并在另一终端查看状态：

```bash
aw run --config ./aw.yaml --agent qoder
aw service status --config ./aw.yaml
```

2. 核对输出中的 `configured_sources` 与 `observations[].source`：
   - 来源状态：`unknown`、`ready`、`lost`、`unsupported`、`recovered`。
   - `ready` / `recovered` 仅说明查询通道可达；采集与 eBPF 覆盖在获得能力证据前保持 `unknown`。
   - 常驻实例在后台检测查询通道失联与恢复，失联时清空排队读取并保留本地审计元数据（`runtime.observed`、`runtime.exited`、`coverage.changed`）。

3. 离线检查覆盖缺口与调度归属时，将 `SourceCapability` 文件传给 `aw plan`：

```bash
aw plan --config ./aw.yaml --agent qoder --source ./native-source.json --source ./sight-source.json
```

### 观测上限与生命周期

- **无阻塞回调**：事件无动作步骤时，AW 注册纯观测回调并直接返回原生空操作，不等待后台来源读取（本地元数据仍在应答前落盘）。
- **单实例上限**：1 个 worker、2 个排队候选、1 份保留投影，每实例最多观测 `256` 个回调（超额记入 `gaps`，动作步骤继续执行）。历史按精确原生会话与[框架名称合同](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/zh/runtime/evidence-context.md#身份关联)关联；并发冲突实例返回 `source_session_conflict`。
- **退出收尾**：正常退出、信号处理或启动失败最多按 5 秒 launcher 时限收尾 1 个在途和 2 个排队读取，共享 AW daemon 与 AgentSight 继续运行。

## 来源或 eBPF 缺失

- `auto` 模式下凭据、服务或数据缺失时记录原因，Agent 执行与本地审计不受影响。
- 停用观测时将 `evidence.mode` 改为 `off`（或删除该块）并重启 daemon。
- 独立采集器支持目标 Agent 时无需 eBPF 也可读取用户态轨迹（默认采集器每 30 秒扫描一次，立即查询可能存在延迟）。AW 从不用晚到证据改写已完成决策。
- Linux AgentSight 也可直接导入 AW 公共审计导出，见 [AW 执行审计](../../../user-guide/zh/agentsight/integrations.md#aw-执行审计)。

## 固定活动 AW 事件的证据

嵌入客户端（普通 `aw run` 无需此操作）可冻结活动事件的原始候选、约束与所选证据（`aw.evidence-context/v1`、`aw.evidence/v1`）：

1. 将活动事件句柄写入 `operation.json`：

```json
{
  "method": "freeze_context",
  "event_id": "<active event ID>",
  "instance_id": "<owning instance ID>",
  "candidate_revision": "<candidate revision from the event handle>"
}
```

2. 向 daemon socket 发送请求：

```bash
aw request --socket /absolute/private/state/aw.sock --timeout-ms 5000 < operation.json
```

规则：普通 `open_event` 身份不能关联来源历史；重复成功调用复用同一不可变快照；事件关闭、超时、并发或版本过期均显式失败；返回正文未脱敏且不写入仅含元数据的 journal。未配置 `evidence` 时返回纯 AW 材料及 `source_not_configured`（默认上限 `32` 条 / `262144` 字节）。
