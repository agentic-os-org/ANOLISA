# 更新日志

[English](CHANGELOG.md)

## [0.3.2] - 2026-12-24

### 从 0.3.1 升级

1. 重启 AW 前，导出需要保留的审计记录。服务只保留最近释放的 4,096 条审计链。
   升级后定期运行 `aw audit-export`。
2. 将策略和部署绑定文件放在服务保留路径之外。运行 `aw config validate` 检查替换顺序。
   使用 `--against` 比较两份短策略时，为基线策略单独提供部署绑定。
3. 检查 `aw/v1alpha1` 策略中标有 `required: true` 的事件。即使所有步骤都使用
   `best_effort`，AW 也会拒绝为这些事件配置 `native_fallback`。
4. 在 Python 中，用列表传入 ACP 权限选项。传入元组会触发 `invalid_acp_permission`。
5. 为仅使用 `best_effort` 的 AgentScope 或 Qoder CLI 注册添加强制检查时，
   请创建新实例。`aw update` 会拒绝此类变更。

### 新增

- `aw config profile` 可离线生成工具配置。该命令会导入目标模块，请只使用可信的
  Python 或 JavaScript 软件包。`aw instance exec` 启动应用后，应用沿用 AW 的 PID。
- Qoder 可用 `--resume ID` 恢复已保存的会话。共享的 Node.js 工作进程可将工具调用
  绑定到已准入的会话。
- sec-core Provider 可单独检查 Shell 输出。将 `pii.min_severity` 设为 `deny`
  可放行仅触发警告的内容。
- 本地命令 Hook 可用 `reply: decision` 返回拒绝原因。设置
  `include_process_identity: true` 可向 Provider 提供已核验的 Agent 进程信息。
- Python 和 Node.js 宿主可向 AgentSight v3 发布会话标识。
  QwenPaw 可将一次回复中的工具调用绑定到原始会话。
- AW 的 RPM 构建新增 `aw-provider-ws-ckpt` 包。自动检查点仍需显式启用。

### 修复

- 仅配置 `best_effort` Hook 时，AW 服务退出后，已注册的 AgentScope 工作进程和
  Qoder CLI 会话仍可继续运行。已执行的工具保留结果，且不会重复执行。
- Python 和 TypeScript 的 `LanguageSource.create()` 在注册和打开任务 Scope 时
  都需要发现 Provider。两项操作的默认等待时间分别延长至 5 秒。
- Node.js 应用完成工作后，即使 `instance.start()` 仍在后台尝试连接，进程也可退出。
- TypeScript SDK 会拒绝包含无效 UTF-8 的 RPC 响应。
- 受保护的前台 Bash 命令以非零状态退出时，若策略使用 `on_error: report`，
  检查失败或诊断信息截断后，Qoder SDK 会保留退出码，用固定提示替换正文。
  同一会话的后续工具仍可执行。
- 默认情况下，sec-core 守护进程的 socket 暂时缺失时，同一次 Provider 调用中的输出扫描
  合计最多等待 200 毫秒，且受原截止时间限制。响应丢失后不会重发请求。
- SDK 清理时保留工具结果、异常、取消状态和退出码。Pi 工作进程关闭会话失败后
  仍可接受新会话。
- 慢客户端占用工作线程时，AW 仍可处理管理请求。重复审批只会恢复同一步骤一次。
- `aw instance setup` 更新失败时会提示原设置的恢复路径。
  移除时会保留其他进程已替换的文件。

## [0.3.1] - 2026-12-17

### 新增

- **AW**：更新至 v0.3.1，新增 `aw plan --require-complete` 离线 Hook 覆盖完整性检查，使 CI 与发布流水线在部署计划存在覆盖缺口或跳过可选步骤时立即报错阻断
  （[#12557](https://github.com/agentic-os-org/ANOLISA/pull/12557)）。
- **AW**：更新至 v0.3.1，支持在 Python 与 Node.js SDK 工作线程上传播作用域化的工具与会话派发身份，使多会话 SDK 应用与文件工具工作线程在主事件循环之外保留逐调用身份归属
  （[#12194](https://github.com/agentic-os-org/ANOLISA/pull/12194)、
  [#13174](https://github.com/agentic-os-org/ANOLISA/pull/13174)、
  [#13175](https://github.com/agentic-os-org/ANOLISA/pull/13175)、
  [#13176](https://github.com/agentic-os-org/ANOLISA/pull/13176)、
  [#13361](https://github.com/agentic-os-org/ANOLISA/pull/13361)、
  [#13362](https://github.com/agentic-os-org/ANOLISA/pull/13362)、
  [#13363](https://github.com/agentic-os-org/ANOLISA/pull/13363)）。
- **AW**：更新至 v0.3.1，支持 `sec-core` Provider 在应用 Bash 沙箱封装前请求交互式审批，使运维人员可在沙箱命令恢复执行前确认或拒绝该调用
  （[#12854](https://github.com/agentic-os-org/ANOLISA/pull/12854)）。
- **AW**：更新至 v0.3.1，打包可选的 `aw-provider-ws-ckpt` 工作区快照 Provider 归档与短策略模板，使已单独安装 `ws-ckpt` 后端的 Qoder 部署可在 `input.submit` 阶段自动创建工作区快照
  （[#10326](https://github.com/agentic-os-org/ANOLISA/pull/10326)）。

### 修复

- **AW**：更新至 v0.3.1，将 QwenPaw 原生工具权限拒绝隔离在被拒单次调用范围内，使 Agent 收到脱敏工具错误后可正常继续当前轮及后续轮对话而不再中断整轮运行
  （[#13641](https://github.com/agentic-os-org/ANOLISA/pull/13641)）。
- **AW**：更新至 v0.3.1，在服务释放活动注册后支持 Python 与 TypeScript SDK 监听器原位重新注册，同时优先响应显式解绑并忽略旧连接延迟返回的轮询超时，使常驻 SDK 宿主进程就地恢复而不中断新连接上的任务
  （[#12993](https://github.com/agentic-os-org/ANOLISA/pull/12993)）。
- **AW**：更新至 v0.3.1，在配置检查中校验守护进程路径、Adapter `shell_tools` 目标与路由效果／`on_error` 组合，并在 `aw status` 与 `aw stop` 中支持校验部署绑定文件，消除策略误配与服务控制目标错配
  （[#13356](https://github.com/agentic-os-org/ANOLISA/pull/13356)、
  [#13358](https://github.com/agentic-os-org/ANOLISA/pull/13358)、
  [#13359](https://github.com/agentic-os-org/ANOLISA/pull/13359)、
  [#13429](https://github.com/agentic-os-org/ANOLISA/pull/13429)）。
- **AW**：更新至 v0.3.1，在准入前后保留 Python SDK Profile 的轮次与工具身份、拦截不可投递的仅位置接收者绑定、归类回调输入体积超限并在 `aclose` 清理期间传递取消信号，避免归属丢失、无效回调参数与关闭挂起
  （[#12037](https://github.com/agentic-os-org/ANOLISA/pull/12037)、
  [#12725](https://github.com/agentic-os-org/ANOLISA/pull/12725)、
  [#13273](https://github.com/agentic-os-org/ANOLISA/pull/13273)、
  [#13355](https://github.com/agentic-os-org/ANOLISA/pull/13355)、
  [#13360](https://github.com/agentic-os-org/ANOLISA/pull/13360)、
  [#13389](https://github.com/agentic-os-org/ANOLISA/pull/13389)）。
- **AW**：更新至 v0.3.1，原子发布启动配置快照、对格式错误的请求帧返回结构化错误，并在 TypeScript SDK `json_string` 解析器中校验键与嵌套深度，避免残留半成品快照阻塞重试并干净拒绝非法协议载荷
  （[#10812](https://github.com/agentic-os-org/ANOLISA/pull/10812)、
  [#12255](https://github.com/agentic-os-org/ANOLISA/pull/12255)、
  [#12723](https://github.com/agentic-os-org/ANOLISA/pull/12723)）。

请配套升级同为 `0.3.1` 的 `aw`、所选 Provider 与应用 SDK 包。Provider 运行时协议保持 `aw-provider/v1alpha2`（若直接从 `0.2.4` 跨版本升级，需将策略从 `aw-provider/v1alpha1` 迁移并重新生成 Deployment Descriptor）。如需回退，请成套恢复上一版本包（若回退至 `0.2.4` 需重新生成 `v1alpha1` Descriptor），并重启服务与 SDK 宿主进程。

## [0.3.0] - 2026-12-14

### 变更

- **AW**：更新至 v0.3.0，将 Provider 运行时协议升级至 `aw-provider/v1alpha2`，并将私有管理端点
  （`aw.sock`）与窄钩子数据端点（`io.sock`）拆分且绑定调用方与 Provider 运行时身份，使同版本升级并重新生成
  Deployment Descriptor 的部署将控制面操作与单次事件数据流隔离
  （[#11796](https://github.com/agentic-os-org/ANOLISA/pull/11796)）。

### 新增

- **AW**：更新至 v0.3.0，支持基于 Provider `capabilities.json` 清单编译 `aw/v1alpha2` 短能力策略
  （提供 `enforce` 与 `best_effort` 保证等级）并在会话间切换 `ask.shell_approval`，使运维人员无需编写完整
  `v1alpha1` 事件图即可跨框架启停安全检查、输出压缩与命令审批
  （[#12086](https://github.com/agentic-os-org/ANOLISA/pull/12086)、
  [#12319](https://github.com/agentic-os-org/ANOLISA/pull/12319)）。
- **AW**：更新至 v0.3.0，支持准入 SHA-256 固定的自定义 Python 与 Node.js 函数插桩 Profile
  （`sdk.profile_files`）并按应用载荷字段绑定 Node 钩子会话，使 SDK 应用无需定制框架适配器即可对导出工具函数执行策略与多会话归属
  （[#12162](https://github.com/agentic-os-org/ANOLISA/pull/12162)、
  [#12234](https://github.com/agentic-os-org/ANOLISA/pull/12234)）。
- **AW**：更新至 v0.3.0，在 Python 与 TypeScript SDK 中提供显式 `model.before_request` 模型请求门控及模型白名单策略示例，使应用可在传输发送前审查或阻断外发模型请求
  （[#12327](https://github.com/agentic-os-org/ANOLISA/pull/12327)）。
- **AW**：更新至 v0.3.0，在 Claude SDK、Qoder CLI、Qoder SDK、Pi、AgentScope、OpenClaw、
  DeepSeek Harness、QwenPaw、Codex 与 Hermes 开放 `compact.before` 压缩前观测点，使 Provider
  可审计上下文压缩触发而不阻塞或改写会话内容
  （[#11434](https://github.com/agentic-os-org/ANOLISA/pull/11434)、
  [#11435](https://github.com/agentic-os-org/ANOLISA/pull/11435)、
  [#11436](https://github.com/agentic-os-org/ANOLISA/pull/11436)、
  [#11437](https://github.com/agentic-os-org/ANOLISA/pull/11437)、
  [#11438](https://github.com/agentic-os-org/ANOLISA/pull/11438)、
  [#11439](https://github.com/agentic-os-org/ANOLISA/pull/11439)、
  [#11440](https://github.com/agentic-os-org/ANOLISA/pull/11440)、
  [#11441](https://github.com/agentic-os-org/ANOLISA/pull/11441)、
  [#11442](https://github.com/agentic-os-org/ANOLISA/pull/11442)、
  [#11443](https://github.com/agentic-os-org/ANOLISA/pull/11443)、
  [#11444](https://github.com/agentic-os-org/ANOLISA/pull/11444)）。
- **AW**：更新至 v0.3.0，在 Qoder SDK 与 WarmQuery 会话中通过 `PostToolUseFailure` 脱敏前台 `Bash`
  非零退出诊断输出，使已配置的 `tool.after` 输出掩码覆盖失败命令的 stderr 与混合输出，同时保留
  `is_error: true` 与退出码首行
  （[#12603](https://github.com/agentic-os-org/ANOLISA/pull/12603)）。
- **AW**：更新至 v0.3.0，在 `aw` 与内置 Provider RPM 构建中封装并校验同源 `aw-sdk-candidate/v4`
  离线 SDK 收据，并在持有私有服务锁时自动回收残留的 `aw.sock` 与 `io.sock` 端点，使离线出包可核验 SDK
  一致性且异常中断的服务可在原位恢复接管
  （[#12042](https://github.com/agentic-os-org/ANOLISA/pull/12042)、
  [#12251](https://github.com/agentic-os-org/ANOLISA/pull/12251)）。

### 修复

- **AW**：更新至 v0.3.0，确保 QwenPaw 常驻插件仅加载一次并在后台落盘前缓冲或扣留待审工具流，保持 Qoder
  超大写入在可选 `tool.after` 策略下的原样投递，按策略选择性路由 Hermes 前置检查，并替换 OpenClaw
  镜像工具输出，消除重复加载、流式原文外泄与非预期的参数体积限制
  （[#12041](https://github.com/agentic-os-org/ANOLISA/pull/12041)、
  [#12238](https://github.com/agentic-os-org/ANOLISA/pull/12238)、
  [#12240](https://github.com/agentic-os-org/ANOLISA/pull/12240)、
  [#12315](https://github.com/agentic-os-org/ANOLISA/pull/12315)）。
- **AW**：更新至 v0.3.0，在既有扫描时限内对显式 `sec-core` `scan_busy` 响应执行短退避重试，在 SDK
  回调诊断中将 `event_size_limit` 归类为 `input_limit`，限制终态门控快照发布重试并在回复前关闭已收敛钩子，避免并发突发下的瞬态回退与清理竞态
  （[#11841](https://github.com/agentic-os-org/ANOLISA/pull/11841)、
  [#12251](https://github.com/agentic-os-org/ANOLISA/pull/12251)、
  [#12598](https://github.com/agentic-os-org/ANOLISA/pull/12598)）。

## [0.2.4] - 2026-12-08

### 新增

- **AW**：更新至 v0.2.4，在 Python 与 TypeScript SDK、QwenPaw、Qoder SDK、Pi、
  DeepSeek Harness、Codex worker、Hermes、常驻 Claude SDK、OpenClaw Gateway
  （新增 `@anolisa/aw-sdk-openclaw`，同源离线候选清单升级为八包 `aw-sdk-candidate/v4`）
  以及 AgentScope（新增 `anolisa-aw-sdk-agentscope`）打通单次 `permission.request`
  与 `tool.before` `ask` 审批经纪，支持运维与应用逐次审批或拒绝工具执行而无需放宽常驻权限
  （[#11184](https://github.com/agentic-os-org/ANOLISA/pull/11184)、
  [#11202](https://github.com/agentic-os-org/ANOLISA/pull/11202)、
  [#11203](https://github.com/agentic-os-org/ANOLISA/pull/11203)、
  [#11211](https://github.com/agentic-os-org/ANOLISA/pull/11211)、
  [#11213](https://github.com/agentic-os-org/ANOLISA/pull/11213)、
  [#11214](https://github.com/agentic-os-org/ANOLISA/pull/11214)、
  [#11221](https://github.com/agentic-os-org/ANOLISA/pull/11221)、
  [#11224](https://github.com/agentic-os-org/ANOLISA/pull/11224)、
  [#11225](https://github.com/agentic-os-org/ANOLISA/pull/11225)、
  [#11226](https://github.com/agentic-os-org/ANOLISA/pull/11226)）。
- **AW**：更新至 v0.2.4，支持按 PID 协作挂接标准 DeepSeek Harness `0.2.1-rc.5` 原生 ACP
  回合并为应用持有的 ACP `1.4.0` 客户端补齐已确认 `session.end` 关闭观测，使原生 ACP 宿主可通过
  `aw connect --sdk-pid` 接入、向后续模型请求交付脱敏或压缩后的 Bash 结果并审计会话结束
  （[#11158](https://github.com/agentic-os-org/ANOLISA/pull/11158)、
  [#11159](https://github.com/agentic-os-org/ANOLISA/pull/11159)）。
- **AW**：更新至 v0.2.4，在 CPython 3.11 下扩展 `mcp.client.python` 支持按发行版映射校验
  PyPI `mcp` `1.26.0`、`1.29.1`、`1.30.0` 与 `2.3.0` 方法指纹，并为自定义 Python 与
  Node.js SDK 工具提供可选会话归属信标（`aw_sdk.tid_carrier`、`@anolisa/aw-sdk/tid-carrier`），
  使锁定 `mcp` 1.x 或运行多会话自定义工具的应用无需改动框架源码即可启用工具策略与按会话归属
  （[#11210](https://github.com/agentic-os-org/ANOLISA/pull/11210)、
  [#11294](https://github.com/agentic-os-org/ANOLISA/pull/11294)）。
- **AW**：更新至 v0.2.4，在 `spec.events` 与 `aw-provider/v1alpha1` 定义
  `model.before_request`、`compact.before`、`compact.after` 元数据门控契约，并在
  `aw config validate --json` 输出 `config_revision`（搭配 `--against` 时输出
  `candidate_config_revision` 与 `baseline_config_revision`），便于集成方统一校验模型请求与上下文压缩策略并在部署前锁定配置修订摘要
  （[#11147](https://github.com/agentic-os-org/ANOLISA/pull/11147)、
  [#11686](https://github.com/agentic-os-org/ANOLISA/pull/11686)）。

### 修复

- **AW**：更新至 v0.2.4，隔离前台工具回收与回复流关闭完成后的 QwenPaw 等待方取消，并在仅配置
  `tool.after` 时按策略范围限定派发前参数校验，使重复取消不再误封禁健康 worker
  后续回复，且应用中间件可正常准备未命中工具入参或在参数不匹配时仅返回单次工具错误而不中断当前回复
  （[#11460](https://github.com/agentic-os-org/ANOLISA/pull/11460)）。
- **AW**：更新至 v0.2.4，将工具选择器匹配前置到载荷复制与事件大小／观察配额检查之前，将可选观察与原生回调故障收敛至单次调用，并在
  QwenPaw、Qoder SDK、Pi、DeepSeek Harness、Codex 与 Hermes 的受审计后置替换失败时扣留未校验输出，使未命中的大载荷工具调用不受干扰，且单次保护或
  Service 失联故障既不泄露原始结果也不影响同会话或同 worker 后续请求
  （[#11489](https://github.com/agentic-os-org/ANOLISA/pull/11489)、
  [#11524](https://github.com/agentic-os-org/ANOLISA/pull/11524)）。
- **AW**：更新至 v0.2.4，在瞬态端点检查失败与 `instance_release_timeout` 下保留未确认的 SDK
  子作用域释放凭据，将校验对端 Service 代次后的后台释放重试与 `Controller` 控制轮询解耦，并在
  Python 与 TypeScript SDK 的已关闭 `Task` 上清空缓存错误帧，使常驻 worker 安全收敛待释放作用域且不阻塞控制通道或滞留历史请求帧
  （[#11524](https://github.com/agentic-os-org/ANOLISA/pull/11524)、
  [#11794](https://github.com/agentic-os-org/ANOLISA/pull/11794)）。
- **AW**：更新至 v0.2.4，补齐 Qoder CLI 预装启动钩子的 `session.start`／`session.end` 观测投递，对齐受管、原生与
  SDK 三种 Hermes `0.23.1` Gateway 的 `session.start`、`turn.stop`、`session.end` 边界，并在请求排空前释放常驻
  Claude 同步流锁且隔离受阻的原生前置检查，保障会话观测与已挂接 Claude 会话稳定完成
  （[#11212](https://github.com/agentic-os-org/ANOLISA/pull/11212)、
  [#11217](https://github.com/agentic-os-org/ANOLISA/pull/11217)、
  [#11218](https://github.com/agentic-os-org/ANOLISA/pull/11218)、
  [#11417](https://github.com/agentic-os-org/ANOLISA/pull/11417)）。

## [0.2.3] - 2026-12-02

### 新增

- **AW**：更新至 v0.2.3，补齐 DeepSeek Harness（`@anolisa/aw-sdk-deepseek-harness`、
  `deepseek-cordis-hooks`）、应用持有 Codex Gateway worker（`@anolisa/aw-sdk/codex-worker`、
  `codex-gateway-hooks`）及冻结 Hermes Gateway（`aw_hermes`、`hermes-installed-sdk`）的协作式
  PID 挂接，并以 `aw-sdk-candidate/v3` 同源交付七个双语言离线 SDK 包，支持多框架运行时先原生启动再执行
  `aw connect --sdk-pid` 接入
  （[#10728](https://github.com/agentic-os-org/ANOLISA/pull/10728)、
  [#10729](https://github.com/agentic-os-org/ANOLISA/pull/10729)、
  [#10730](https://github.com/agentic-os-org/ANOLISA/pull/10730)、
  [#10801](https://github.com/agentic-os-org/ANOLISA/pull/10801)、
  [#10803](https://github.com/agentic-os-org/ANOLISA/pull/10803)、
  [#11102](https://github.com/agentic-os-org/ANOLISA/pull/11102)、
  [#11110](https://github.com/agentic-os-org/ANOLISA/pull/11110)）。
- **AW**：更新至 v0.2.3，新增 `sdk.profiles` 运行时埋点配置（`aw-hook-source/v1`、
  `application-hooks` Descriptor）及内置 `mcp.client.python`、`mcp.client.ts` Profile，
  支持 Python 与 TypeScript MCP 客户端完成输入改写与 Pydantic／对象工具结果脱敏，并在原生框架适配内自动避免重复拦截
  （[#10597](https://github.com/agentic-os-org/ANOLISA/pull/10597)、
  [#10784](https://github.com/agentic-os-org/ANOLISA/pull/10784)、
  [#10785](https://github.com/agentic-os-org/ANOLISA/pull/10785)、
  [#10889](https://github.com/agentic-os-org/ANOLISA/pull/10889)、
  [#11079](https://github.com/agentic-os-org/ANOLISA/pull/11079)）。
- **AW**：更新至 v0.2.3，打通 QwenPaw、Hermes SDK、DeepSeek Cordis、AgentScope 与 Codex
  的 `session.start`／`session.end` 会话生命周期观测，新增 `aw update --pid` 按进程热更新策略、
  16-Hook 覆盖视图、OpenClaw Gateway `input.submit` 检查以及单次 `permission.request` 审批契约
  （[#10593](https://github.com/agentic-os-org/ANOLISA/pull/10593)、
  [#10813](https://github.com/agentic-os-org/ANOLISA/pull/10813)、
  [#11013](https://github.com/agentic-os-org/ANOLISA/pull/11013)、
  [#11142](https://github.com/agentic-os-org/ANOLISA/pull/11142)、
  [#11149](https://github.com/agentic-os-org/ANOLISA/pull/11149)、
  [#11150](https://github.com/agentic-os-org/ANOLISA/pull/11150)、
  [#11153](https://github.com/agentic-os-org/ANOLISA/pull/11153)、
  [#11157](https://github.com/agentic-os-org/ANOLISA/pull/11157)）。
- **AW**：更新至 v0.2.3，在 `aw-provider-sec-core` 新增 `bind_session` 会话槽位注册表，配套可选
  Python 线程归属信标（`aw_sdk.tid_carrier`）、QwenPaw 治理工具与 MCP Driver 执行叶子节点绑定，
  以及 Pi 会话工作目录（`event.cwd`）前置交接，供安全后端隔离同进程并发会话
  （[#10782](https://github.com/agentic-os-org/ANOLISA/pull/10782)、
  [#11132](https://github.com/agentic-os-org/ANOLISA/pull/11132)、
  [#11223](https://github.com/agentic-os-org/ANOLISA/pull/11223)）。
- **AW**：更新至 v0.2.3，新增常驻 Claude SDK 直连传输与 `claude_sdk.allow_plaintext_http_hosts`
  配置，支持已挂接 Claude worker 访问显式授权的内部明文 HTTP 模型网关
  （[#10706](https://github.com/agentic-os-org/ANOLISA/pull/10706)、
  [#10834](https://github.com/agentic-os-org/ANOLISA/pull/10834)）。

### 修复

- **AW**：更新至 v0.2.3，同步脱敏 Pi 工具结果中镜像一致的 `content[0].text` 与
  `structuredContent.output` 文本槽，并在扣留结果时移除分歧结构化字段
  （[#11103](https://github.com/agentic-os-org/ANOLISA/pull/11103)）。
- **AW**：更新至 v0.2.3，支持跨不同 `tokenless` 二进制与封装脚本动态协商 Protocol v2 能力，保持原生命令改写与无损结果视图跨版本兼容
  （[#11007](https://github.com/agentic-os-org/ANOLISA/pull/11007)）。
- **AW**：更新至 v0.2.3，为本地 Claude 模型中继自动绕过环境 HTTP 代理、正确处理跨块 SSE 帧边界，并将非对象或异常工具入参透传至原生 Claude 校验而不中断会话
  （[#10715](https://github.com/agentic-os-org/ANOLISA/pull/10715)、
  [#10760](https://github.com/agentic-os-org/ANOLISA/pull/10760)、
  [#10817](https://github.com/agentic-os-org/ANOLISA/pull/10817)）。
- **AW**：更新至 v0.2.3，修复 shadow 预检忽略 `mode: off`、`PATH` 查找未核对可执行权限、符号链接 Python 虚拟环境父目录规范化、配置路径尾斜杠校验，以及断连 RPC 回复槽位与端点文件锁释放问题
  （[#10652](https://github.com/agentic-os-org/ANOLISA/pull/10652)、
  [#10695](https://github.com/agentic-os-org/ANOLISA/pull/10695)、
  [#10766](https://github.com/agentic-os-org/ANOLISA/pull/10766)、
  [#10842](https://github.com/agentic-os-org/ANOLISA/pull/10842)、
  [#11031](https://github.com/agentic-os-org/ANOLISA/pull/11031)）。

## [0.2.2] - 2026-11-25

### 新增

- **AW**：更新至 v0.2.2，在本地记录实例观测、退出和观测源覆盖状态变迁。Hook 计划和公开执行审计可查看
  AgentSight 等可选观测源的覆盖缺口，原生分发归属保持不变
  （[#10402](https://github.com/agentic-os-org/ANOLISA/pull/10402)）。

### 修复

- **AW**：更新至 v0.2.2，使用私有 `0600` FIFO 隔离 Claude SDK、AgentScope、QwenPaw、Hermes
  和 Codex Hook 清单的 Python 预检探针结果。Claude SDK 与 AgentScope 的版本探测采用相同的
  15 秒预算。临时运行时发现设置 `OTEL_SDK_DISABLED=true`，并从 `PYTHONPATH` 过滤标准
  `opentelemetry/instrumentation/auto_instrumentation` 路径，避免启动横幅和自动埋点干扰预检，
  同时保留业务进程原有环境
  （[#10641](https://github.com/agentic-os-org/ANOLISA/pull/10641)）。
- **AW**：更新至 v0.2.2，为携带显式结构化完成字段或标准 MCP `CallToolResult` 的 Codex
  `tool.after` 恢复公开审计投影（省略 `isError` 时按 `success` 处理）。
  `aw audit-export read` 导出含 `resultDigest` 和 `resultStatus` 的 `ExecutionEvent` 及对应
  `AuditRecord`。未携带退出码的纯字符串 Codex Shell `tool_response` 仍为
  `projection_unavailable`（`aw.native_metadata_unavailable`），不会推定
  `resultStatus: "success"`。这类 Shell 回调的原生 Hook 拦截与模型可见结果替换保持不变
  （[#10610](https://github.com/agentic-os-org/ANOLISA/pull/10610)）。

## [0.2.1] - 2026-11-24

### 新增

- **AW**：更新至 v0.2.1，支持 Qoder 公开 `tool.after` Hook 文本结果替换与 WarmQuery
  辅助导出（`qoderProfile`、`qoderCapabilities`、`qoderInstallRoutes`），并为
  `aw-provider-sec-core` 新增 `pii.output_mode: mask` 局部脱敏模式，保留敏感片段周围正常文本
  （[#10507](https://github.com/agentic-os-org/ANOLISA/pull/10507)、
  [#10533](https://github.com/agentic-os-org/ANOLISA/pull/10533)）。
- **AW**：更新至 v0.2.1，新增 `match.agents` 目标选择器、步骤级 `off`/`shadow`/`enforce`
  模式、`native:<adapter>:*` 通配符及 Provider 保护动作（obligation）路由，支持共享策略按目标隔离与灰度生效
  （[#10520](https://github.com/agentic-os-org/ANOLISA/pull/10520)、
  [#10404](https://github.com/agentic-os-org/ANOLISA/pull/10404)）。
- **AW**：更新至 v0.2.1，Python 与 TypeScript `LanguageSource` 支持 `replace_input`、
  `replace_result`、`on_error: withhold_result` 及有界流缓冲
  （[#10480](https://github.com/agentic-os-org/ANOLISA/pull/10480)）。
- **AW**：更新至 v0.2.1，在适配器和 SDK 接入 `session.start`、`turn.stop`、`session.end`
  生命周期钩子，并支持通过 `open_event.result_status` 向 `aw audit-export` 导出显式完成状态
  （[#10403](https://github.com/agentic-os-org/ANOLISA/pull/10403)、
  [#10174](https://github.com/agentic-os-org/ANOLISA/pull/10174)）。

### 变更

- **AW**：更新至 v0.2.1，精简 `scripts/build-all.sh` 默认统一构建中的独立插件包；单独选择后端时仍安装完整独立适配包
  （[#9736](https://github.com/agentic-os-org/ANOLISA/pull/9736)）。

### 修复

- **AW**：更新至 v0.2.1，未启用 `session.start` 与 `input.submit` 时延迟冷启动 Qoder Query 准入，使首轮模型请求可与 PID 挂接并行
  （[#10507](https://github.com/agentic-os-org/ANOLISA/pull/10507)）。
- **AW**：更新至 v0.2.1，加固双语言 SDK 运行稳定性：完成 RPC 后排空连接并串行记录共享连接、拒收已关闭会话的迟到生命周期响应，并将 Claude Python 探测时限延至 15 秒
  （[#10392](https://github.com/agentic-os-org/ANOLISA/pull/10392)、
  [#10474](https://github.com/agentic-os-org/ANOLISA/pull/10474)、
  [#10389](https://github.com/agentic-os-org/ANOLISA/pull/10389)）。

## [0.2.0] - 2026-11-20

### 新增

- **AW**：更新至 v0.2.0，交付 Python 和 TypeScript 运行时 SDK，以及可选的 Claude、
  QwenPaw、Pi 和 Qoder 适配包。应用按需安装对应适配包，沿用原生启动和配置
  （[#10211](https://github.com/agentic-os-org/ANOLISA/pull/10211)、
  [#10325](https://github.com/agentic-os-org/ANOLISA/pull/10325)）。
- **AW**：更新至 v0.2.0，支持通过 `aw config descriptor` 离线编译目标专用启动信息。
  SDK 应用可用一份策略配置接入多个目标，并在安装回调前校验各自的 Descriptor
  （[#10244](https://github.com/agentic-os-org/ANOLISA/pull/10244)）。
- **AW**：更新至 v0.2.0，支持应用持有的 Claude 和 Pi worker 在受保护任务开始前挂接，
  并为固定版本 Hermes 0.23.1 Gateway 提供后台挂接。常驻任务在回调和清理排空前继续使用
  开始时的策略（[#10290](https://github.com/agentic-os-org/ANOLISA/pull/10290)、
  [#10304](https://github.com/agentic-os-org/ANOLISA/pull/10304)）。
- **AW**：更新至 v0.2.0，新增 Codex 和 DeepSeek Harness 原生适配，并在已验证的
  Qoder SDK、Claude SDK、OpenClaw 和 DeepSeek Harness profile 中支持最终结果检查。
  具体版本、传输和结果类型见[能力说明](../../docs/user-guide/zh/aw/capabilities.md#hook-支持矩阵)。

### 变更

- **AW**：更新至 v0.2.0，统一实例连接、策略更新和服务控制命令。使用旧命令的脚本需在切换
  二进制前按下表迁移（[#10279](https://github.com/agentic-os-org/ANOLISA/pull/10279)）。
- **AW**：更新至 v0.2.0，从同一源码版本交付六个 SDK 包，附 `aw-sdk-candidate/v2` 校验记录。
  四个适配包均依赖对应语言的 0.2.0 核心 SDK，旧导入路径转发到已安装的适配包
  （[#10325](https://github.com/agentic-os-org/ANOLISA/pull/10325)）。
- **AW**：更新至 v0.2.0，Provider 合同支持决策、限定位置的修改与生命周期事件。
  原生执行需要对应 Hook 和效果通过接入准入
  （[#10321](https://github.com/agentic-os-org/ANOLISA/pull/10321)）。

### 修复

- **AW**：更新至 v0.2.0，恢复受支持 QwenPaw 工具结果在流式和模型交付前的受检文本替换。
  必需检查失败时扣留原始结果（[#10201](https://github.com/agentic-os-org/ANOLISA/pull/10201)）。
- **AW**：更新至 v0.2.0，将 Hermes 工具输出与发起调用对应起来，使生效策略检查对应的结果
  （[#10304](https://github.com/agentic-os-org/ANOLISA/pull/10304)）。

### 支持与部署

Linux 支持 [AW 受管启动、已准备的原生启动和应用持有的 SDK 接入](../../docs/developer-guide/zh/aw/deployment/lifecycle.md)。
各 Agent 和模式的观察、阻断、受检输入替换与文本结果替换范围见
[Hook 矩阵](../../docs/user-guide/zh/aw/capabilities.md#hook-支持矩阵)。
无框架的 `sdk/application` profile 支持输入和工具执行前观察及阻断，以及工具执行后观察。
各模式支持的来源、受管 MCP 路径与空闲更新条件见
[Skill 校验](../../docs/user-guide/zh/aw/capabilities.md#skill-校验)和
[MCP 与策略更新](../../docs/user-guide/zh/aw/capabilities.md#mcp-与策略更新)。

| 原入口 | 0.2.0 入口 |
| --- | --- |
| `aw agent connect` 或 `aw install --config FILE --agent TARGET` | `aw connect --config FILE --agent TARGET` |
| `aw instance attach` | `aw connect`，按原生 `--agent` 和 `--pid` 或 SDK 实例选择 |
| `aw instance attach --remove` 或 `aw instance detach` | `aw disconnect`，按原生目标和 PID 或 `--sdk-instance` 选择 |
| `aw instance update` | `aw update` |
| `aw serve`、`aw status`、`aw stop` | `aw service serve`、`aw service status`、`aw service stop` |
| `aw validate` | `aw config validate` |

应用运行时和凭据继续由原生环境管理。选装与 AW 同版本的 Provider 桥接包，并单独部署后端。
升级前停止受影响实例，使用新二进制校验配置，重新生成使用中的 Descriptor，再通过选定入口
启动服务和应用。回退所需的旧版二进制、Provider 和 SDK 包、配置及启动脚本应成套保留。

## [0.1.1] - 2026-11-12

### 新增

- **AW**：更新至 v0.1.1，管理八个 Adapter 已准备的原生实例，并在任务排空后更新策略。
- **AW**：更新至 v0.1.1，导出有界公共审计与运行事实，供应用查看实例状态和已完成任务。
- **AW**：更新至 v0.1.1，允许受支持的执行前 Provider 替换经过检查的工具输入，
  再交给原生权限检查与执行。
- **AW**：更新至 v0.1.1，允许 sec-core Provider 在检查预算内等待后端 socket，
  支持后端与 Agent 并行启动（[#9881](https://github.com/agentic-os-org/ANOLISA/pull/9881)）。

### 变更

- **AW**：更新至 v0.1.1，通过私有 Registry 注册缩短 QwenPaw 普通启动流程，
  并识别 pip／uv 生成的启动脚本（[#9959](https://github.com/agentic-os-org/ANOLISA/pull/9959)）。
- **AW**：更新至 v0.1.1，为 Qoder CLI、OpenClaw、Hermes、Pi、Claude SDK 和
  AgentScope 接入原生启动准备与空闲策略更新。
- **AW**：更新至 v0.1.1，在共享 Service 连接可读时立即唤醒，降低各 Adapter
  的控制调用延迟（[#9837](https://github.com/agentic-os-org/ANOLISA/pull/9837)）。

### 修复

- **AW**：更新至 v0.1.1，保留原生拒绝与事件超时的失败动作，避免受拒或超时的任务继续执行。
- **AW**：更新至 v0.1.1，允许新前缀安装 Provider 时保留共享数据库中的 0.1.0
  旧记录和回退副本（[#9763](https://github.com/agentic-os-org/ANOLISA/pull/9763)）。

### 支持与部署

Linux 上八个 Adapter 的支持范围见 [Hook 矩阵](../../docs/user-guide/zh/aw/capabilities.md#hook-支持矩阵)。
其中七个支持执行前受检输入替换，OpenClaw 暂不支持。执行后结果替换仅作用于获准的
文本位置，原生权限检查保持优先。各 Adapter 和启动模式的 MCP 与空闲策略更新边界见
[支持表](../../docs/user-guide/zh/aw/capabilities.md#mcp-与策略更新)。本地 Skill 检查按
[能力说明](../../docs/user-guide/zh/aw/capabilities.md#skill-校验)接入 sec-core Provider。
部署时分别安装所选 Provider 与后端，准备原生启动入口，并在 AW 配置中启用策略。
回退时保留上一版 0.1.0 包及配置。

## [0.1.0] - 2026-11-07

### 新增

- **AW**：首次发布 v0.1.0，用一份策略配置接入多个原生 Agent，统一审计、取消和实例清理
  （[#9222](https://github.com/agentic-os-org/ANOLISA/pull/9222)）。
- **AW**：将用户提交和工具 Hook 接入结构化 Provider、脚本及原生命令。
  提交前和工具执行前可阻断；结构化后置 Provider 可替换获准的结果文本。
- **AW**：独立提供 sec-core、Tokenless 桥接包。sec-core 检查提示词注入、输入／输出
  PII、代码及受支持的本地 Skill；Tokenless 压缩工具结果并提供命令重试建议。
- **AW**：支持多个已配置 Agent 共享本地服务、按实例停止，以及受支持常驻模式下任务排空后的策略更新。
- **AW**：通过 Makefile 分阶段安装并保留原生包管理器的文件归属，为独立 Provider 提供本地 bundle 安装入口。

### 支持范围矩阵

支持 Linux。下表适用于普通启动模式；受限热更新模式有额外准入要求。

| Adapter | 工具执行前观察／阻断 | 工具执行后观察／文本替换 | 用户提交观察／阻断 |
| --- | --- | --- | --- |
| AgentScope | 支持 | 支持 | 支持 |
| Claude SDK | 支持 | 支持 | 支持 |
| Hermes | 支持 | 支持 | 支持 |
| OpenClaw | 支持 | 支持 | 暂不支持 |
| Pi | 支持 | 支持 | 支持 |
| Qoder CLI | 支持 | 支持 | 支持 |
| Qoder SDK | 支持 | 支持 | 支持 |
| QwenPaw | 支持 | 支持 | 支持 |

提交检查覆盖各 Adapter 的已接入文本入口。结果替换作用于已接入的文本位置，保留原生元数据和失败状态。
Qoder CLI 后置检查覆盖成功的工具调用。Skill 检查覆盖 Qoder SDK、QwenPaw、AgentScope、
Hermes 的本地来源及 Pi 的 Skill 提交。Qoder SDK、QwenPaw 和 AgentScope 的普通常驻／工厂模式支持空闲策略更新。

MCP、原生配置、私有凭据及各模式的具体范围见[能力说明](../../docs/user-guide/zh/aw/capabilities.md)，
可复现版本基线见[原生测试矩阵](tests/native-matrix.json)。

### 部署

- 配置框架、业务工厂、模型及后端服务，安装 Provider 后通过配置启用策略。
- Provider 通过进程协议独立接入。
- 预览版升级时同步调整 Provider 路径与策略配置；保留上一版产物及配置用于回退。
