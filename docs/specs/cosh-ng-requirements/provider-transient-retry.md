# Provider transient-failure retry for OpenAI-compatible providers

- 来源：GitHub issue #19472，提出者 yfeng1714，提出时间 2027-01-01
- 分析基线：`upstream/main` @ `aad907b537e3efbf1c0d4ded1711923415f42fb2`
- 状态：已分析

## 1. 诉求

A user running a long headless task through an OpenAI-compatible provider loses the whole task when the provider answers a single request with a transient rate-limit or overload status (429, 502, 503, 504); the user expects cosh-core to wait briefly and retry instead of ending the task.

## 2. 场景定位与价值

| 问题 | 结论 | 依据 |
| --- | --- | --- |
| 是否符合产品定位 | 是。cosh-core 已拥有 OpenAI-compat provider 的请求处理路径；在该路径内做有界重试是既有能力面内的行为收紧，不扩张新场景 | `src/cosh-ng/AGENTS.md`（cosh-core: Unified agent core, LLM provider integration (OpenAI-compat, SysOM/Aliyun)）；`src/cosh-ng/crates/cosh-core/src/provider/openai_compat.rs:264-330` |
| 核心使用人群 | headless / 自动化调用方（含 Gateway brokered profile 经 `cosh-core run` 的链路）对 OpenAI-compat 端点跑多步长任务；现在的绕过手段是整任务重跑或交互式重新提问 | issue #19472 正文（"For a long headless task this discards every earlier step"）；`src/cosh-ng/crates/cosh-core/src/headless/public.rs:71-145` |
| 业务目标 | 一次瞬时 provider 响应不再终止进行中的任务；可观察结果：今天一次 429/503 即以 `provider_error` 退出码 1 结束的同一输入，在 provider 于有界重试预算内恢复时成功完成 | issue #19472「What would a useful outcome look like?」；现状失败链见第 4 节 |

## 3. 使用场景

| 编号 | 触发者 | 前置条件 | 主路径 | 必须覆盖的分支 | 期望结果 |
| --- | --- | --- | --- | --- | --- |
| UC-1 | headless 调用方 | 多步长任务进行中，OpenAI-compat provider 首个请求返回 429 带 `Retry-After: 1`，第二个请求可成功 | core 发起 generate → provider 返回 429 → 等待 → 重发 → 流式成功，任务继续 | `Retry-After` 大于上限；`Retry-After` 缺失或不可解析；等待期间收到 SIGINT/SIGTERM | 任务完成；等待期间调用方能观察到 core 在等 provider；等待期间可取消 |
| UC-2 | headless 调用方 | provider 持续过载（503 无 `Retry-After`） | generate → 503 → 短退避重发 → 仍 503 → 重试上限耗尽 | 两次重试均失败 | 任务以原始错误失败：`provider_error`、`API error 503: ...`、退出码 1 |
| UC-3 | headless 调用方 | 429 响应体携带配额耗尽错误码（如 `insufficient_quota`） | generate → 429（配额耗尽） | 带 / 不带 `Retry-After` 均不重试 | 立即失败，无重试，错误与现状一致 |
| UC-4 | headless 调用方 | provider 返回 200 后流内出现 error 事件（部分内容已发出） | 现行 in-band 错误路径 | 与现状完全一致 | 不重试，按现行行为报错 |
| UC-5 | headless 调用方 | 剩余任务 deadline（`--timeout`，默认 120s/300s）小于重试所需等待 | generate → 429/503，需等待超过剩余预算 | 上限裁剪后仍放不下 | 立即以原始 provider 错误失败，不睡到 deadline |
| UC-6 | headless 调用方 | provider 返回 401 等认证失败 | 现行 auth 错误路径 | 与现状完全一致 | 不重试，走现行 `auth_required` / auth 分类路径 |

## 4. 现状与证据

分析基线 `upstream/main` @ `aad907b537e3efbf1c0d4ded1711923415f42fb2`，以下 `file:line` 均取自该基线（cosh-core 自该分支的上一基线以来无相关改动，差异仅在 cosh-gateway ledger）。

- OpenAI-compat 一次请求、无重试：`src/cosh-ng/crates/cosh-core/src/provider/openai_compat.rs:301-307`（单次 `send()`），`:321-329`（非 2xx 直接 `Err("API error {status}: {text}")`）。issue 在 main `4827c72ec` 的复现与该路径一致。
- `generate()` 的 Err 直接终止整轮：`src/cosh-ng/crates/cosh-core/src/core.rs:949-989`（auth 错误归 `provider_auth_error`，其余归 `provider_request_error`），此前所有步骤的结果随之丢弃。
- 公共失败映射：`src/cosh-ng/crates/cosh-core/src/headless/public.rs:404-419` —— 非 auth 错误码为 `provider_error`、退出码 1。
- 任务级 deadline 与取消已存在：`--timeout` 解析 `headless/public.rs:76-86`、默认值 `:482-485`（120s / 写文件 300s）；SIGINT/SIGTERM 注册 `:35-42`；`ContentGenerator::cancel` 契约 `provider/mod.rs:437`，中断到达 `headless.rs:716` 调 `engine.provider.cancel()`。
- 观测契约：`provider/mod.rs:411-425` —— 每个真实网络请求必须经过 `observe::tap_request` / `tap_response_head` / `tap_response_chunk`，重试的每次请求同样受此约束。
- headless JSONL 事件面现状：`headless/public/stream.rs:22-43`（AssistantDelta / ToolStarted / ToolFinished / Result），无「等待中」事件。
- 200 后的 in-band 错误存在且按现状报错：`openai_compat.rs:2587-2600`。
- SysOM 路径现状（本次不改）：`provider/sysom.rs:621-643、:903-927` 非 2xx 报错无重试；OAuth 凭据客户端显式关闭传输层重试 `provider/sysom/oauth/client.rs:93`；配额耗尽等可转发错误码白名单 `provider/sysom/stream.rs:550-570`（含 `insufficient_quota`、`QuotaExhausted`）。
- 用户指南成文约定：SysOM 自动访问的显式配额失败产生告警、不自动重试 —— `docs/user-guide/en/cosh-ng/core/providers.md:46-48`（中文对应页 `docs/user-guide/zh/cosh-ng/core/providers.md`）。
- 测试层既有模式：本地 `TcpListener` 假 server 的 provider 单测 `openai_compat.rs:2398、:2928`；注入超时的 `test_timeouts` 机制 `openai_compat.rs:23、:99-111`。

## 5. 功能要求

| 编号 | 对应场景 | 给定 / 执行 / 期望 |
| --- | --- | --- |
| FR-1 | UC-1, UC-2 | 给定一次 generate 请求在收到任何响应内容之前以 HTTP 429 / 502 / 503 / 504 失败，执行重试同一请求，期望最多重试 2 次（含首次共 3 次尝试）后仍失败则以原始错误失败 |
| FR-2 | UC-1 | 给定错误响应携带可解析的 `Retry-After`（delay-seconds 形式），执行等待后重发，期望等待时长为 `min(Retry-After, 30s)`；`Retry-After` 缺失或不可解析（含 HTTP-date 形式）时用短退避：第 1 次重试前 1s、第 2 次重试前 2s |
| FR-3 | UC-3 | 给定 429 响应体可识别为配额耗尽（错误码 `insufficient_quota` 或 `QuotaExhausted`），执行失败路径，期望不重试、立即以原始错误失败 |
| FR-4 | UC-1 | 给定处于重试等待中，执行 JSONL 流输出，期望流中出现该轮正在等待 provider 的可观察指示；该指示为增量记录，不改变任何既有事件记录的形态 |
| FR-5 | UC-1 | 给定等待期间收到 SIGINT/SIGTERM，执行取消，期望任务以取消语义结束（非 `provider_error`），且取消在 1s 内生效，不被等待拖延 |
| FR-6 | UC-5 | 给定所需等待超过剩余任务 deadline，执行失败判定，期望立即以原始 provider 错误失败，不等待到 deadline |
| FR-7 | UC-2 | 给定重试耗尽，执行失败输出，期望错误码 `provider_error`、错误文本与现行单次尝试的失败完全一致（如 `API error 503: ...`）、退出码 1 |
| FR-8 | UC-4, UC-6 | 给定 200 后的 in-band 错误或认证类失败（如 401），执行现行路径，期望行为与现状完全一致，不重试 |
| FR-9 | UC-1 | 给定发生重试，期望每次重试请求都经过既有 observe tap 三点上报，且该轮审计仍恰好产生一条 provider / turn terminal 记录，反映最终结果 |

## 6. 非功能要求

| 维度 | 要求 | 验证方式或不适用理由 |
| --- | --- | --- |
| 性能与资源 | 每次 provider 调用新增等待上限：≤2 次等待、单次 ≤30s，即新增等待 ≤60s；无新增常驻内存或后台任务 | 单测：注入时钟 / `test_timeouts` 机制断言等待上界（`openai_compat.rs:99-111` 既有模式） |
| 兼容性 | 无 wire 协议、配置、持久化格式变化；JSONL 至多新增一种增量事件记录，既有记录字节级不变；退出码不变 | 检查 + 既有测试套件回归 |
| 安全与隐私 | 重发请求体与原请求完全一致，不新增数据外发；`Retry-After` 仅作为钳制后的等待时长，不作为其他语义解释；错误文本仍走现行转发 / 脱敏路径 | 代码评审 + 单测断言两次请求体一致 |
| 可观测性 | 见 FR-9；重试次数与等待可在诊断面区分（观测 tap 每次请求各一条） | 单测 / 集成断言 tap 与审计记录数 |
| i18n 与可访问性 | 等待指示为结构化事件，无新增自然语言 CLI 文案；若用户指南新增说明文字，英文与中文对应页同一 PR 更新 | 文档评审 |
| 可靠性 | 仅在未收到任何响应内容前重试，输出与工具调用不可能重复；取消与 deadline 均被尊重（FR-5 / FR-6）；等待不引入持久化状态 | 单测覆盖各分支 |
| 可维护性 | 重试策略只存在于 cosh-core provider 层；cosh-shell 自有 adapter 不得引入第二套重试机制 | 评审检查 |

## 7. 范围

- 涉及：`src/cosh-ng/crates/cosh-core` —— OpenAI-compat 请求路径（`provider/openai_compat.rs:264-330`）；core 轮次处理中失败 surfaced 的位置（`core.rs:938-990`）；headless 公共 JSONL 事件面（`headless/public/stream.rs:22-43`）；用户指南 `docs/user-guide/en/cosh-ng/core/providers.md` 与中文对应页。重试位于 provider 层，cosh-core 内所有 OpenAI-compat generate 调用方（主轮次、compaction 摘要、trial access）自动获得同一策略；「等待中」可见指示仅要求覆盖 headless 公共 JSONL 轮次流。
- 不涉及：SysOM provider 与其 OAuth / 凭据路径（`provider/sysom.rs`、`provider/sysom/oauth/*`，含其成文的配额告警不重试约定）；cosh-shell 及其自有 provider adapter；cosh-cli；cosh-types wire 契约；Gateway 自身（经 cosh-core 自动获益，无需 Gateway 改动）；配置开关（固定策略，见第 2 节结论 3）。
- 兼容性：无公开 API、wire、配置或持久化变化；JSONL 增量事件对严格消费者为 additive，无需迁移路径，不涉负责人决定。

## 8. 验收标准

| 编号 | 对应功能要求或场景 | 验证层 | 判定方式 |
| --- | --- | --- | --- |
| AC-1 | FR-1, FR-2, FR-7 / UC-1, UC-2 | 单测 | 本地 `TcpListener` 假 server（模式同 `openai_compat.rs:2398/2928`）：429+`Retry-After: 1` 后 200 流式成功 → generate 成功；连续 3 次 503 → Err 文本与现行单次失败一致；`cargo test -p cosh-core` 通过 |
| AC-2 | FR-3 / UC-3 | 单测 | 429 响应体含 `insufficient_quota` / `QuotaExhausted` → 恰好 1 次请求即失败 |
| AC-3 | FR-2 参数上界 | 单测 | `Retry-After: 600` → 实际等待被钳制为 30s（注入时钟断言）；无 `Retry-After` → 1s/2s 退避 |
| AC-4 | FR-4 / UC-1 | 集成 | headless 公共流测试：等待期间发出等待事件；一次无重试运行的既有事件记录与改动前逐字节一致 |
| AC-5 | FR-5 / UC-1 | 单测 | 等待期间置取消标记 → 1s 内以取消语义结束，非 `provider_error` |
| AC-6 | FR-6 / UC-5 | 单测 | 剩余预算小于钳制后等待 → 立即以原始 provider 错误失败 |
| AC-7 | FR-8 / UC-4, UC-6 | 单测 | 既有 in-band 错误与 auth 错误测试（如 `openai_compat.rs:2587`、auth 分类测试）不改动仍通过 |
| AC-8 | FR-9 | 单测 | 重试场景下 observe tap 每次尝试各有一组 request/response 上报；该轮 provider/turn terminal 审计记录恰为一条 |
| AC-9 | 全场景 | 黑盒 | 按真实入口复现 issue 场景：本地 429-then-200 server + `cosh-core run`，任务完成退出码 0（真实 provider 测试不入默认 gate，遵循 `src/cosh-ng/AGENTS.md`，执行后记录实际输出） |
| AC-10 | 文档 | 人工 | `docs/user-guide/en/cosh-ng/core/providers.md` 与中文对应页新增重试政策说明，英文中文同一 PR |

## 9. 拆分与顺序

单任务可完成：行为集中在 provider 层一条请求路径，外加一个增量 JSONL 事件与文档同步；无跨 crate 契约变化，无并行依赖。

## 10. 未决问题

| 问题 | 需要谁回答 | 影响 |
| --- | --- | --- |
| 参数具体值（重试上限 2 次、`Retry-After` 钳制 30s、退避 1s/2s）为本次分析给出的提案值，实现或评审可在不突破「有界、尊重 deadline、可取消」约束下微调 | Developer / Reviewer | 仅参数值，不影响需求成立 |
| `Retry-After` 的 HTTP-date 形式不解析、回退短退避，为本次分析的决定；若要求支持 HTTP-date 属增量 | Developer | 次要行为分支，不阻塞 |

## 11. 变更记录

| 日期 | 变更 | 依据 |
| --- | --- | --- |
| 2027-01-02 | 初版：按 issue #19472 完成需求还原与分析 | 分析基线 `upstream/main` @ `aad907b537e3efbf1c0d4ded1711923415f42fb2` |
