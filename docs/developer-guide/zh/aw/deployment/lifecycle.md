# 服务与容器生命周期

[English](../../../en/aw/deployment/lifecycle.md)

本页指导 AW 服务与常驻 SDK worker 的容器持久化挂载、接流前就绪检查、优雅退出预算及并发上限规划。

## 启动与持久化

在镜像中安装相互匹配的 AW、Provider 与固定版本 Agent，准备好原生 profile 与凭据（Hermes 插件安装到实际运行 profile），并通过[原生效果验收](../validation.md)后再接流。

| 资源 | 建议部署方式 |
| --- | --- |
| 二进制、脚本、默认配置 | 镜像层或只读挂载 |
| 可编辑配置 | 持久卷，位于临时容器层之外 |
| `daemon.state_dir` | 可写绝对路径，属运行 UID、权限 `0700`（父目录同 UID 且他人不可写；卷须支持 `fsync`；每 daemon 独立目录） |
| `state_dir/journal` | 需要审计历史时持久化（仅元数据） |
| Socket、锁、`launch-*`、绑定 | 临时文件，每次启动重建（不可恢复会话） |
| 原生 profile、工作区、后端数据 | 由对应框架或 Provider 独立管理 |

- `endpoint: auto` 在 `state_dir` 显式配置时使用 `<state_dir>/aw.sock`；两者均为 `auto` 时使用 `$XDG_RUNTIME_DIR`（缺省 `/tmp/aw-<UID>`）。
- 按需启动选 `startup: on_demand`；由外部监督器拉起时选 `external` 并前台运行：

```bash
aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state
```

复用服务要求协议（`aw-service/v1alpha7`）与启动配置一致。修改配置后执行[策略更新](policy-updates.md)或先停止旧服务再重启。

## 接流前准备

分三阶段独立检查就绪状态，由应用或 supervisor 掌握最终接流开关：

1. **启动服务**：按部署身份并行启动 AW 与独立 Provider 后端，保持后端认证和 AW 审计健康检查开启。
2. **初始化请求对象与预热扫描器**：框架原生 daemon 就绪后，通过 AW 工厂初始化真实请求对象（如 [Qoder SDK](../agents/qoder-sdk.md) 的 `bridge.startup({options})`），同时执行 [sec-core 输入预热](../providers/sec-core.md#预热输入扫描器)。CPU 受限容器可在 daemon 初次加载后再预热。
3. **放行流量**：仅在全部必要准备成功后接流；任一准备失败时关闭已创建的预热对象。策略更新或停服前同样须先排空并关闭预热对象。

注意：受管子进程的 2 秒准入预算包含同步审计落盘；审计存储缓慢或不可用会阻止 Agent 进入 `exec`。

## 停止与升级

1. 停止派发流量、排空在途任务、关闭 SDK 客户端并退出全部 Agent。
2. 执行 `aw service stop --config FILE`，等待记录的 daemon PID 退出（崩溃后在原私有目录重启可回收拒绝连接的旧 socket 并保留 journal，见[本地服务演示](../local-service.md)）。
3. 升级或回退前先用旧版 `aw` 停止旧服务，再同步替换 CLI 与 daemon（协议 `aw-service/v1alpha7`，配置与 Provider 保持 `aw/v1alpha1` 与 `aw-provider/v1alpha2`）。跨版本升级使用新状态目录并留存旧备份。

## 设置 Agent 退出宽限期

`spec.agents.<target>.shutdown_grace_ms`（`1..120000` ms，默认 `2000`）限制 `aw run` 首次转发外部停止信号后强制清理进程组前的等待时间（重复信号不延长计时）。

- **Worker 优先投递（Qoder SDK）**：普通与 `--reloadable` 模式下，`aw run` 先将信号发给 worker PID，让其 `TERM`/`INT` 处理器按序关闭 Query 与原生 daemon。部署时不分配 TTY，且仅向 `aw run` PID 发送初始停止信号（systemd 使用 `KillMode=mixed` 与完整 `TimeoutStopSec`）。
- **其他模式与边界**：其他模式直接发给进程组；内部就绪/生命周期失败保持 2 秒宽限，自然退出立即回收子进程。修改该字段须重启 `aw run`（回退旧版 AW 时须移除该字段）。

## 配置常驻 SDK 容器的停止预算

[aw.sdk-security.yaml](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml) 为 Qoder SDK 设置 `shutdown_grace_ms: 90000`（Query 清理 `60 s` + 凭据回调 `12 s` + daemon 退出）。外层预算须逐层大于内层，且应用排空期间保持 AW 与 `sec-core` 在线：

| 层级 | 示例预算 |
| --- | --- |
| 应用排空（停止派发、调用受管 `daemon.stop()`） | `90 s` 内 |
| `aw run`：`shutdown_grace_ms` | `90000` ms |
| 看护等待 `aw run` 进程组 | `95 s` |
| 看护依次停止 AW 与 `sec-core` | `5 s`，随后 `75 s` |
| 容器总预算（`docker stop --time 185 CONTAINER`、K8s `terminationGracePeriodSeconds: 185`、Compose `stop_grace_period: 185s`） | `185 s`（含 `preStop`） |

```bash
docker stop --time 185 CONTAINER
```

Qoder 关闭入口后直接调用 `daemon.stop()`（切勿前置遇错即停的 `Promise.all(query.close())`，以免跳过 daemon 停止）。请单独记录 SDK 清理结果——退出码 `143` 或 `70` 不能证明回调已排空。

## 服务并发预算

针对 Pi 与 Claude 常驻 worker，可在 `spec.daemon.limits` 中调整上限（每项 `1..4096`，下为默认值）：

```yaml
spec:
  daemon:
    limits:
      bindings: 64
      events: 128
      calls: 64
      connections: 128
      invocations_per_binding: 256
```

| 字段 | 计量对象 |
| --- | --- |
| `bindings` | 宿主及准备中、空闲、排空中的客户端 |
| `events` | 活跃 Hook 事件 |
| `calls` | 活跃 Provider 调用 |
| `connections` | 活跃服务连接（另有 `16` 条保留连接专供控制与清理） |
| `invocations_per_binding` | 单个常驻客户端的活跃工具调用 |

通过 `aw service status` 监控 `resources.limits`、`resources.usage`、`peak_invocations_per_binding`、`admission_rejections` 与 `rejection_reasons`；修改后排空并重启服务。旧任务入口与受限 Qoder SDK 保留每实例 `1024` 条原生事件上限（触发 `native_event_limit` 时重启实例）。详见[常驻 SDK 合同](../../../../../src/aw/docs/design/zh/adapters/resident-sdk.md)。
