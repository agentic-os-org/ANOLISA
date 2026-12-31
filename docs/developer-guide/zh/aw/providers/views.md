# Provider 只读展示

[English](../../../en/aw/providers/views.md)

`aw inspect --config ABS_FILE --json` 复用 AW 有界执行器与本地服务客户端输出单份只读 `aw-panel/v1alpha1` 桌面快照，不执行实例绑定、工具事件、配置修改或服务启动。

## 登记与兼容性

- 在 `spec.providers.<id>.view` 中可选登记 `protocol: aw-provider-view/v1alpha1`、`implementation` 及 stdio `transport`（绝对可执行路径），示例见 [Tokenless 示例](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml)。
- `aw-provider-view/v1alpha1` 独立于 `aw-provider/v1alpha2` 与 `aw-service/v1alpha7`，视图缺失或失败不影响事件准入与策略执行；请部署匹配的二进制（旧版会拒绝 `view` 字段）。

## 可执行合同

[view-v1alpha1.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/schemas/view-v1alpha1.schema.json) 定义 `$defs/request`、`$defs/response` 与 `$defs/panel`（`_ms` 为 Unix 毫秒，计数范围为 `0 .. 2^53 - 1`，拒绝重复键、嵌套超限与整数溢出）。

| 消息 | 合同 |
| --- | --- |
| `describe` 请求 | `protocol`、`operation`、`request_id`、`provider_id`、完整 `config_revision`、`budget_ms` |
| `query` 请求 | 同上身份 + `view: metrics.summary`、`parameters: {limit: 200}` |
| 响应 | 原样回显全部身份字段与 `operation`，附 `status`、`observed_at_ms`、`code`、`data` |
| `describe` 数据 | `implementation`、可空 `version`、支持的视图列表 |
| `query` 数据 | 白名单总计/`by_operation`、明确存储/窗口范围、`unknown` 录制状态、`unverified` 采用状态 |
| `Panel` | `api_version`、`generated_at_ms`、`config_revision`、`service`、`providers`、`recent_execution` |

预算：每 Provider 串行共享 `2 s`（`describe` + `query`），整份快照 `3 s`（另加 `1 s` 清理宽限），输出上限 `1 MiB`。Tokenless 视图终止时回收嵌套 CLI 进程组；消费者须合并刷新并丢弃迟到响应。

| 状态 | 含义 |
| --- | --- |
| `ok` | 按声明范围返回了有效数据 |
| `disabled` | 无启用的事件步骤引用此 Provider |
| `unsupported` | 未登记/不支持视图，或存在不支持的统计库覆盖 |
| `no_data` | 缺库（`code: store_absent`）或窗口内无记录（`code: null`） |
| `unavailable` | 查询、传输、输出、Schema 或身份失败 |
| `partial` | 保留给消费者部分可用快照（各卡片保留实际状态） |
| `stale` | 无法再确认服务观察，留存数据须标注陈旧 |

未知数值保留为空；静态配置健康不代表后端存活、准入或模型采纳。

## 数据来源与留存

- **Tokenless 视图**：对显式 `stats.db` 调用 `stats summary --json --limit 200`（schema `1.1`；缺库跳过执行不建空库；拒绝 `TOKENLESS_STATS_DB`/DSH 覆盖；排除 dry-run；不宣称会话/按日/计费节省）。
- **服务 `recent_executions`**：当前服务代次内最多 `20` 条已完成步骤的内存环形缓冲（最新在前，在持久 journal 写入成功后更新；重启清空但持久审计保留）。仅含元数据（Provider、步骤、方法、耗时、状态、失败分类/动作、阻断请求及可选 `kind`: `provider` \| `native` \| `skipped`），不含工具正文、环境变量或凭据。
- **一致性**：`aw inspect` 绑定 `config_revision` 与服务代次，视图采集后复核同一服务连接，确认失败时清空 `recent_execution`。

## 回归与客户端 fixture

[人工 fixture](https://github.com/agentic-os-org/ANOLISA/tree/main/src/aw/crates/aw-provider/examples/views)覆盖两种方法与全部六种 Panel 状态（校验、取消、不启动/不建库、代次重置与有界历史）。包 CI 还通过真实 Tokenless CLI 写入统计验证 dry-run 排除与摘要一致性。
