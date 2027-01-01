# V2 可观测单条采集契约与验收

状态：首批实现；以 `oss/main c7d3e5888` 的 OTel 集成为基线。
本批只有采集与落盘，不包含 Session/Run/Timeline 查询、report/review/schema 命令、
插件切换或 OTLP/Collector 导出。V1 Python 仅用于生成回归 oracle，不是 V2 运行依赖。

本分支后续增加的查询接口与 UDS UID 归属扩展见
[V2 安全事件与 Observability 查询设计](V2_SECURITY_OBSERVABILITY_QUERY_zh.md)
（obs 已实现）；当前 schema revision 2 包含可空 `uid` 与归属索引，
SQLite 与 JSONL writer 均要求显式传入可信 `uid: u32`。写入侧将 revision 1 升级到 2，
为缺少 UID 的旧表添加可空列，历史记录保持 `NULL`，不推断或补为 UID 0。
下文首批采集验收是历史基线，
本次查询扩展证据单列在该设计文档，不能将历史 PASS 等同于当前安装态验收。

## 1. CLI 兼容接口 [PRESERVE V1，时间戳类型见下文]

```bash
agent-sec-cli observability record --format json --stdin <<'JSON'
{
  "hook": "before_tool_call",
  "observedAt": "2030-01-02T03:04:05Z",
  "metadata": {"sessionId": "session-001", "runId": "run-001", "toolCallId": "tool-001"},
  "metrics": {"tool_name": "read_file", "parameters": {"path": "README.md"}}
}
JSON
```

`--stdin` 必须指定；`--format` 默认 `json`，只接受 `json`，一次读取一个 JSON object。
成功退出 0，stdout 无输出；输入、连接或写入失败退出 1，stderr 报错。
Clap 层未知选项等 usage error 仍退出 2。输入在解析前限制为 4 MiB；请求编码后还受
现有业务帧 4 MiB（含 LF）与 carrier 独立 32 KiB 限制。

CLI 复用 `ObservabilityRecord` 的 Hook/metrics/metadata 校验及序列化：未知顶层字段、
metadata 额外字段和未知 metrics 被忽略；没有任何已知 metric 时拒绝。
[TARGET V2，#14553] `observedAt` 必须为带时区的日期时间字符串，与公开 schema 的
`string / date-time` 一致。CLI 和 daemon 共用 `timestamp::parse_iso_with_offset`，
保留时区偏移、微秒精度及原有 ISO 变体。CLI 在发送前拒绝数字和纯数字字符串，
提示字段与时区要求并退出 1。直接调用 `obs.record` 时同类输入返回 `invalid_argument`，
不写入 JSONL 或 SQLite。

[TARGET V2] `observedAt` 另接受已发布闰秒日的 `:60[.ffffff]` 及等价时区偏移；
普通日期以 `:60` 结尾仍拒绝。写入时保留原始文本（含偏移）为权威时间，并把闰秒
索引到其 `:59.999999` 共享桶，桶内顺序由文本派生 rank 决定，因此不会进位到次日。
该扩展是 V2-only：此前 V2 observability 行按 chrono 粗 epoch
（次午夜加小数）写入，读取侧仍由文本映射到同一桶，旧数据无需迁移；回滚到不识别
闰秒的旧版本前需确认其处理方式。查询侧的下界含、上界不含以及纳秒精度规则见
[查询契约 §4.1](V2_SECURITY_OBSERVABILITY_QUERY_zh.md#41-过滤分页与关联)。

CLI 用 `bind_metadata` 将本条输入的 metadata 绑定到 OTel Context，然后注入 carrier。
本条 session/run/call/tool 字段替换继承值，包括清除缺失的可选字段；技术父链路、
独立 agent.name 与兼容标签保留。不把 metadata 复制到 daemon params。
特殊字符按现有 Baggage 编码处理；metadata 字符串沿用 246 Unicode 字符截断、不 trim。

## 2. daemon 接口 [TARGET V2，新增]

UDS 请求采用既有单条 JSON + LF framing：

```json
{
  "method": "obs.record",
  "params": {
    "hook": "before_tool_call",
    "observedAt": "2030-01-02T03:04:05Z",
    "metrics": {"tool_name": "read_file", "parameters": {"path": "README.md"}}
  },
  "traceContext": {
    "version": 1,
    "baggage": "agentsec.session.id=session-001,agentsec.run.id=run-001,agentsec.tool_call.id=tool-001"
  }
}
```

`params` 三个字段均必填，拒绝额外字段（尤其是 `metadata`），不支持批量。
`hook` 与 `observedAt` 为字符串，`metrics` 为 object。
`traceContext` 完全复用已有 V1 carrier，可以携带 `traceparent`、`tracestate`。
没有有效技术父链路时 daemon 创建 root；必需 attribution 缺失则采集失败。

- 所有 Hook 都要求 Baggage 中的 `agentsec.session.id` 和 `agentsec.run.id`。
- `before_tool_call` / `after_tool_call` 额外要求 `agentsec.tool_call.id`。
- `agentsec.call.id` 对模型调用和工具调用可选；AgentRun 不落盘 call/tool 字段。
- `agentsec.agent.name` 可通过 OTel 传递；现有持久化 record metadata 不新增 agentName 字段。
- 沿用现有 metadata 存在性检查，空字符串属于字符串，不自动生成替代 ID。
- Baggage 不是授权身份；method 使用 `LocalUser`，身份来自已认证 UDS peer。

响应复用现有 `{requestId,result}` / `{requestId,error}` 信封：

```json
{"requestId":"daemon-generated-id","result":{}}
```

| 结果 | 错误码 / 语义 |
|---|---|
| 非法参数、Hook、时间、metrics 或必需 metadata 缺失 | `invalid_argument`，不写入 |
| embedding 未装配采集 service | `unavailable`，不写入；生产入口显式装配 |
| 写入前已取消 | `deadline_exceeded` |
| JSONL 或 SQLite 写入失败 | `internal`，提示 partial write is possible |

错误响应使用固定安全消息，不回显 payload 或文件路径。`requestId` 是调用关联标识，
不是记录 ID 或去重键。协议非法 carrier/envelope 继续使用既有 `invalid_request` 语义；
格式有效但 Baggage 内容被传播层丢弃后，缺少必需 metadata 则是 `invalid_argument`。

## 3. 数据路径与生命周期

`asc-cli → asc-daemon-handler → asc-daemon-core::ObservabilityService → ObservabilitySink`
由 daemon composition root 注入 `ConfiguredObservabilitySinks`；core/handler 不依赖具体
SQLite 或文件 writer。core 在请求的 OTel Context 中读取 metadata，交给现有领域 parser
校验、过滤并生成持久化记录。与 span sampling、Collector 和 exporter 是否启用无关。

文件使用 daemon 已解析的系统数据目录，默认 `/var/log/agent-sec`，部署可用绝对路径
`AGENT_SEC_DATA_DIR` 覆盖；不回退 HOME。文件为 `observability.jsonl` 和 `observability.db`，
复用现有仅所属 UID 可访问的文件权限。系统 obs schema 在启动时初始化或升级，JSONL 惰性创建；
复用现有 SQLite 与 JSONL writer，写入均要求 peer UID；JSONL 写入顶层 `uid`，
SQLite 将 UID 与新记录同次 INSERT，客户端不能指定或覆盖归属。数据库允许历史 `NULL` UID；
非 root 查询只匹配自身 UID，root 全量查询包含历史无归属记录，且不为其关联安全事件。
存储故障仍由调用显式返回，初始化或升级失败的查询返回 unavailable。

1. 先写 JSONL；失败就不尝试 SQLite。
2. 再写 SQLite；失败不撤销已追加的 JSONL。
3. 两次写入均成功后返回空对象 acknowledgement；不承诺跨文件原子性或断电级 fsync。
4. 不自动重试、不去重。连接中断或超时可能发生在写入后，调用方不得假定“失败即未写”。
5. shutdown 停止 admission、drain transport/blocking 工作后，对已初始化 writer 调用 close，
   沿用 SQLite 的关闭时保留期维护；现有默认保留期为 7 天，未新增后台清理任务。
   有界 drain 超时仍沿用现有进程退出语义，不保证所有在途操作完成。

## 4. 验收与变更记录

| ID | 验收 | executable evidence | 本次结果 |
|---|---|---|---|
| OBS-001 | V1 六种 Hook 输入、带时区日期转换与持久化投影兼容 | `v2/fixtures/observability/v1-records.json`；`v1-timestamps.json` / `v2_rejects_epoch_coercions_and_preserves_v1_iso_results`；CLI `v1_records_become_business_params_and_native_baggage`；E2E `test_v1_cli_records_persist_and_survive_restart` | PASS |
| OBS-002 | 元数据经 Baggage 传递，清除继承可选字段，保留 Unicode/空格和兼容标签 | 同一 CLI fixture test；同一 restart E2E（unsampled carrier） | PASS |
| OBS-003 | raw UDS 非法参数/缺少 metadata 无写入 | E2E `test_daemon_rejects_invalid_params_and_missing_metadata_without_writes` | PASS |
| OBS-004 | 并发隔离、无 carrier 不继承其他请求 | E2E `test_concurrent_ingestion_isolates_baggage_and_no_carrier_does_not_inherit` | PASS |
| OBS-005 | 双写失败不吞错、不重试；部分写入保留 | E2E `test_write_failures_surface_without_retry_or_rollback` | PASS |
| OBS-006 | CLI 非法输入失败、daemon 不可用不 local fallback | CLI `input_errors_precede_any_daemon_call`；E2E `test_cli_input_errors_and_unavailable_daemon_never_fall_back` | PASS |
| DPROC-022 | 显式系统目录、文件权限、重启后记录存续 | E2E `test_v1_cli_records_persist_and_survive_restart` | PASS |

E2E 文件：`tests/v2/e2e/test_observability_record_e2e.py`。
执行：在 `v2` 下 `cargo build -p asc-cli -p asc-daemon --locked`，然后从 agent-sec-core 执行
`PATH="$PWD/v2/target/debug:$PATH" agent-sec-cli/.venv/bin/python -m pytest tests/v2/e2e/test_observability_record_e2e.py -q`。
这些是源码构建本地进程/真实文件与 SQLite 验收，不代表 RPM/systemd、跨 UID 授权或断电恢复验收。

内部变化：新增 `ObservabilityRecordParams` / allowlisted `obs.record` / core service 与 sink port；
复用 OTel carrier 和现有领域 record；当前 writer 要求可信 UID，JSONL 新记录增加可信顶层 `uid`。
DB schema revision 2 允许历史 `NULL` UID；revision 1 的列、索引与版本收敛在同一事务完成，
失败时回滚并允许后续重试，已有 UID 不被覆盖。
外部变化：V2 CLI 新增 V1 风格 record 命令；持久化由 daemon 执行，失败不启动 daemon 或回退本地。
回滚先停止新 CLI 调用，再回退 daemon；旧 daemon 对该方法返回 unknown_method。
首批采集未修改 V1、插件、包或存量数据；后续 UID 扩展会升级已选定的 obs 数据库，
不自动发现或合并 V1 per-user 数据。回退不支持 schema revision 2 的二进制前，
须恢复升级前的配套数据库备份；不提供数据库逆向迁移。

本次本地验收：上述 OBS-001..006、DPROC-022 均通过；涉及 9 个 Rust crate 的 350 项测试通过，
采集/OTel E2E 与架构检查合计 23 项通过，Clippy、rustfmt、Python lint/格式检查通过。

### 内部 API 清理：可观测全局 writer

移除 V2 Rust 的 `record_observability`、全局 JSONL/SQLite accessors、初始化查询及
对应测试注入入口。唯一双写装配入口为 daemon 持有的
`ConfiguredObservabilitySinks::record`，关闭使用该实例的 `close()`；
`shutdown_sinks()` 仅处理遗留全局安全事件 writer。

兼容分类：内部 Rust API 有意删除；V1 Python、CLI、`obs.record` wire、落盘格式及
失败顺序不变。原双写成功/两类失败测试迁至
`configured::observability_tests`，另在成功用例校验惰性初始化和显式关闭维护。
直接消费者仍为 `asc-daemon`。回滚可整体恢复本次内部 API 清理，无数据迁移。

本次清理验收：`cargo test -p asc-event-sink --all-features --locked` 27 项通过；
CLI/daemon 重建通过；`test_observability_record_e2e.py` 7 项通过（允许 UDS 的沙箱外运行）；
该 crate 的 all-targets/all-features Clippy（`-D warnings`）通过。

### V1 CLI E2E 场景迁移回归

`tests/e2e/cli/test_observability_record_jsonl_e2e.py` 与
`test_observability_record_sqlite_e2e.py` 的输入、CLI 参数及落盘断言已移植到
`tests/v2/e2e/test_observability_record_e2e.py` 的两个 `test_v1_observability_record_*`
用例，通过真实 V2 CLI → daemon 执行。V1 测试文件未修改。

差异分类：V2 daemon 启动会预初始化安全事件存储，因此将 V1 的“安全事件文件不存在”
断言替换为“本次采集前后安全事件 JSONL 内容和 SQLite 行数不变”。其余业务断言保留。
源码 CLI/daemon 重建后，该文件全部 9 项通过（其中移植场景 2 项）；这是本地源码
二进制回归证据，不代表 RPM/systemd 验收或完整 V1/V2 等价。

### [TARGET V2] #14553 停止推断 `observedAt` 的单位

[HISTORICAL] V1 和原 V2 CLI 接受 Unix 秒、毫秒及十进制字符串。相同的值写成
`20000000000.1` 和 `"20000000000.1"` 会分别落在 2603 年和 1970 年。
V2 采集改为按公开类型校验。历史日期仍可用带时区字符串导入，不根据当前时间过滤。

| 验收 | 证据 | 本地结果 |
|---|---|---|
| V1 冻结样例与 V2 差异 | `v1-timestamps.json`、`cli_only_forwards_timezone_aware_timestamp_strings` 和 OBS-001 | 4 条 ISO 保持原输出，5 条继续拒绝，9 个数字和 6 个数字串改为拒绝 |
| CLI 与 RPC 拒绝数字及数字串且无写入 | `test_numeric_observed_at_is_rejected_without_writes` | 4 项通过 |

OpenClaw、Codex、Qoder 和 Hermes 默认生成带时区的日期时间。cosh 和 Qwen 扩展透传
非空的 `timestamp` 字符串，若上游发送数字串，需先按已知单位转换。
升级时先迁移生产者，再更新 CLI 和 daemon。旧 CLI 会在发往 daemon 前将数字转换为
日期时间字符串，单独更新 daemon 无法识别这类输入。回滚可恢复原 CLI 和 daemon，
无需迁移数据。历史记录及查询时间边界不变。
