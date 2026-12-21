# 更新实例策略

[English](../../../en/aw/deployment/policy-updates.md)

使用 `aw update` 在受支持的空闲实例上激活新策略，无需重启宿主进程。
部署方负责暂停和恢复任务派发；AW 仅在确认实例空闲后激活完整策略。请先按 [Agent 接入页](../native-agents.md)配置受支持的 worker。

## 选择运行模式

| 模式 | 就绪条件 | 更新前排空边界 |
| --- | --- | --- |
| Python / TypeScript `sdk/application` | `LanguageSource.create(..., reloadable=True / reloadable: true)` 连接确认 | 全部会话关闭（含待审批与清理） |
| 普通或已准备 Qoder SDK `1.0.56` / Worker `1.1.78` | 受管 `startDaemon()`（无显式 daemon 时 `30 s` 内初始化 `createQuery()`） | 全部 Query 关闭，回调与租约清理完毕 |
| 普通或已准备 AgentScope `2.0.6` | 首次 `AwBridge.create_agent()` | 全部 reply、工具与 Scope 清理完毕 |
| 普通或已准备 QwenPaw `2.2.2.post1` / AgentScope `2.0.10` | 受管 App 插件启动 | 全部 reply 与清理完毕 |
| 已准备 Claude SDK resident | 独立进程组内调用 `prepare_native()` | 全部客户端断开，SDK、中继与 MCP 清理确认 |
| 已准备 Pi worker | `runNativeWorker()` 接入 `createSession` / `runWorker` | 全部 Session 关闭（准备、abort、dispose 完成） |
| 已准备 OpenClaw Gateway | 插件在 `gateway_start` 确认 | 成功 `agent_end` 且工具回调排空（预算上限 `12,000 ms`，不含 `tools.invoke`） |
| 已准备 Hermes 本机 chat | 插件已连接且受管 chat 启动 | 轮次完成且回调排空（预算上限 `55,000 ms`，`input.submit` 限 quiet 单查询文本） |
| 已准备 Qoder CLI（TUI/print），或 `--reloadable`/外部 attach TUI | 预装启动 Hook（或独占 profile 下[首请求前 attach](process-attach.md)） | 全部原生请求与后台清理完毕 |
| `--reloadable` Qoder SDK / QwenPaw，或外部 attach QwenPaw App | 原生稳定桥接（SDK 另需显式 daemon 与 Query） | 同受限桥接（无 resident 严格 Post 或私有租约） |

关键约束：
- `aw update` 仅作用于选定的活跃实例，无法给未接入进程新增 Hook 覆盖；普通 `aw run` 启动的 Pi、Claude SDK、OpenClaw 与 Hermes 仍需重启生效。
- `sdk/application` 要求 Service 支持 `register_sdk` 的 `scope_reload` 字段。启动时预先注册所有需要的回调，并用 `async with source.session()` / `source.withSession()`（或 `await session.prepare()` + `finally: await session.close()`）固定会话策略。示例见 [Ask Provider](../../../../../providers/ask/README_zh.md)。
- 新登记实例默认加载 Service 启动配置（除非自带快照）；恢复派发前先核对新实例的生效版本。

## 使用一份默认配置

在控制端工作目录维护 `aw.yaml`，待已准备实例就绪后：

1. 暂停新任务派发并等待活跃任务排空。
2. 编辑 `aw.yaml` 中的策略字段（或更新 `aw/v1alpha2` 短策略）。
3. 激活并核对新版本：

```bash
aw update --agent TARGET
aw service status --config aw.yaml
```

同一目标存在多实例时，用 `--instance ID` 或 `--pid PID` 指定；修改策略字段以外的配置须重启。

## 应用候选策略

1. 暂停目标实例的新任务派发并等待上方排空边界。
2. 准备 `next.yaml`，**只修改** `providers`、`events` 和 `execution.default_event_budget_ms`（保留启动、审计与观测字段）。
3. 离线校验、应用并核对状态：

```bash
aw config validate --config next.yaml --against current.yaml
aw update --config current.yaml --agent TARGET --policy next.yaml
aw service status --config current.yaml
```

4. 确认 `aw update` 返回新 `policy_revision`、前版本与 `audit_key` 后恢复派发。

使用 `--pid PID` 时须与目标进程同用户、同 PID 命名空间（可加 `--agent TARGET` 进一步限定）。`--policy` 不会改写 `current.yaml`；后续改用单文件更新前先写入完整期望策略。

## 失败与恢复

| 现象 / 返回结果 | 原因 | 处理动作 |
| --- | --- | --- |
| `busy` | 仍有活跃会话、Query 或待审批调用 | 旧策略保持生效；待排空后显式重试（更新不排队）。 |
| PID 不可用或命中 `0` / 多个实例 | PID 变化或多目标并存 | 执行 `aw service status` 排查，必要时改用 `--instance ID`。 |
| 准备失败、版本冲突或能力不支持 | 候选无效或基线已变 | 修正候选或查询当前版本后再决定是否重试。 |
| 超时或结果不确定 | 激活响应丢失 | 先执行 `aw service status` 核对实际版本再派发任务。 |
| `policy_activation_indeterminate`（激活后审计落盘失败） | 激活阶段审计写入异常 | 停止派发，修复审计存储后按目标策略重启服务与 worker。 |
| 清理无法确认、持续 `busy` | 原生清理停滞 | 停止 worker 并重建实例。 |

回退策略时通过同一 `aw update` 流程提交完整旧策略；升级 AW、SDK、凭据或启动字段请按[生命周期](lifecycle.md)重新部署。

## 控制器接入

使用 `--socket` 时搭配 `--instance`（或 `--pid`）、必填 `--policy` 与乐观并发守卫 `--expected-revision`：

```bash
aw update --socket "$AW_SOCKET" --instance "$AW_INSTANCE" \
  --policy next.yaml --expected-revision "$AW_POLICY_REVISION"
```

只读容器须为启动、更新、status 与 stop 共享同一个当前用户所有、权限 `0700` 的绝对 `XDG_RUNTIME_DIR`（连接元数据存于 `$XDG_RUNTIME_DIR/aw/connections`，未设置时为 `/tmp/aw-UID/connections`），直至 worker 与服务均退出。详见[策略更新合同](../../../../../src/aw/docs/design/zh/runtime/policy-reload.md)。
