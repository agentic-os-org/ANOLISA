# AgentSight Dashboard 指南

[English](../../en/agentsight/dashboard.md)

Dashboard 是内嵌在 `agentsight` 二进制中的 Web 界面。它读取 tracer 写入的同一批 SQLite 数据库，不需要
额外服务。默认地址：`http://127.0.0.1:7396`。

## 启动

```bash
# 仅本机（默认）
sudo agentsight serve

# 允许其他主机访问
sudo agentsight serve --host 0.0.0.0 --port 7396
```

安装包里的 `agentsight.service` 已经在 tracer 旁边运行了 `serve --host 0.0.0.0`，所以正常安装之后你只
需要打开地址。绑定 `0.0.0.0` 意味着端口暴露在所有网卡上，请先在防火墙或云安全组里限制访问。

## 认证

令牌认证默认开启。

| 访问方式 | 需要什么 |
|---|---|
| 本机访问 `http://127.0.0.1:7396`（或 `localhost`） | 只读页面请求通常免认证；部分 API 仍需要凭据 |
| 从其他机器访问 `http://<host>:7396` | 需要 Dashboard 令牌：URL 上带 `?token=<TOKEN>`、请求头 `Authorization: Bearer <TOKEN>`，或在登录框里输入 |

读取 `/api/security/` 下的安全可观测数据需要启用 Dashboard 认证并提供有效凭据，本机访问也一样。关闭 Dashboard 认证后，这些请求会返回 `401`，安全可观测页面无法加载数据。请启用认证并登录后再使用该页面。各接口只接受各自支持的筛选参数，未知参数会返回 `400`。URL 中的 Dashboard 令牌仅用于本地认证。

已保存的 Tokenless 记录列表即使从 loopback 访问也需要 Dashboard 凭据。这项变更约束
元数据访问；现有页面、登录流程及统计计算保持不变。

`GET /api/preferences?llm=true` 会使用服务端保存的 LLM 凭据，因此即使从 loopback 访问也需要
Dashboard 凭据。规则模式偏好查询、`/api/preferences/export` 和 `/api/preferences/turns`
的现有访问行为不变。

回环免认证只是给本地非浏览器调用方和 Dashboard 自身同源调用的位置捷径。从**其他源**加载的
浏览器页面不会继承这一捷径或关闭认证后的直通：Linux 上受保护 API 在没有有效凭据时返回 `401`，
无令牌本地查看器则返回 `403 cross_origin_forbidden`。`Origin` 与 `Host` 恰好一致也不受信任——
`Host` 必须命名回环端点本身，因此 DNS 重绑定域名或反向代理的公网名字不会继承回环捷径。

![Dashboard 登录页](../../../images/agentsight/zh/dashboard-login.png)

令牌在首次启动 `serve` 时生成（64 位十六进制），保存在数据库旁边的
`/var/log/sysak/.agentsight/.dashboard_token`，重启后复用。查看方式：

```bash
sudo agentsight dashboard --no-open
```

登录成功后令牌会换成 httpOnly 会话 cookie，因此不必一直把令牌挂在 URL 上。

无效令牌提示表示服务器拒绝了该令牌，请用上面的命令核对。连接错误提示也可能表示服务器或反向代理
返回了 HTTP 错误。请确认 AgentSight 正在运行且可以访问，然后重试登录。

关闭认证——只在可信内网、且只在本机直接回环访问时这样做；关闭认证后，经反向代理到达或
`Host` 不是回环端点的浏览器调用会被直接拒绝而不是放行，因此无令牌的公网绑定不再把数据暴露给
访问到的网页：

```json
{ "server": { "auth": { "enabled": false } } }
```

```bash
sudo systemctl reload agentsight.service
```

> `sudo agentsight dashboard --no-open` 会打印完整令牌；登录页也指向这个命令。

## 导航与页面可见性

导航栏只显示当前主机真正能提供的页面。AgentSight 每次加载页面都会探测伴生组件，并通过
`GET /api/auth/status` 返回结果：

| 页面 | 出现条件 |
|---|---|
| Agent 看板、Agent 可观测、会话列表、复用标签、优化分析、Skill 指标、轨迹查看、设置 | 始终显示 |
| Token 节省 | 装了 `tokenless`、其统计数据库已存在，或已配置 Tokenless API |
| 安全可观测、系统审计 | 装了 `agent-sec-core`（daemon 或 CLI 均可） |
| 风险拦截 | 装了 `agentsight-enforcer` 或其 socket 存在 |

所以看到的导航项比本文少并不是坏了——只是对应组件没装。

新访问 `http://<host>:7396/` 会落在 Agent 看板（`#/health`）。根路径本身不渲染页面，而是重定向到
导航顺序中第一个「能力已广播」的页面，因此没有上报 `agent_health` 的主机会落在 Agent 可观测页。
无论是否为落地页，Agent 可观测都可以通过 `#/observability` 访问。

大多数页面共用同一个查询头：起止时间 + `最近 1 小时 / 6 小时 / 24 小时 / 7 天` 快捷按钮、Agent 过滤
和**查询**按钮。展示成本与节省数字的页面需要你先点**查询**；可观测类页面会直接加载最近 24 小时。

## Agent 看板

实时 Agent 健康状态 + 中断收件箱：列出每条未解决事件的类型、严重级别、会话与对话。**解决**用于关闭
事件，**详情**用于查看采集到的证据。延迟面板可在最近 24 小时、7 天、30 天之间切换。

Agent 卡片下方的 **提示词缓存** 面板使用同一时间范围。每行对应一个 Agent、提供方和模型，显示 Token 加权
命中率、前一个等长窗口的命中率以及状态；需要排查的行默认展开，列出低命中原因并附示例会话链接。数字与原因
和 [`agentsight cache`](cli-reference.md#agentsight-cache) 一致。

![Agent 看板与中断收件箱](../../../images/agentsight/zh/dashboard-agent-health.png)

显示「未发现 Agent」只代表此刻没有 Agent 进程在跑，历史会话仍然保留在其他页面。

## Agent 可观测

主分析页：会话数、输入/输出 Token、按严重级别统计的中断数、Token 时序（总量与按模型）以及会话表格。

![Agent 可观测页面](../../../images/agentsight/zh/dashboard-observability.png)

点击会话行会展开其中的对话。每条对话展示用户问题、Token、中断标记，以及质量评估入口：

![展开会话查看其中的对话](../../../images/agentsight/zh/dashboard-session-expanded.png)

展开的 Session 还会展示关联 Agent 进程的 CPU 与 RSS 内存曲线。蓝色背景区间表示采集到的 LLM 调用，
紫色区间表示已匹配结果的 Tool Call，橙色区间表示观测活动之间的空闲时间；关联多个 PID 时会汇总展示。
该图表达的是进程级运行环境，因此共享 Agent 进程同时服务多个 Session 时，无法拆分成严格准确的单
Session 资源消耗。

当该会话启用了 Tokenless 时，「节省 Token」列才会有数值。

## 会话列表

这是一个会话浏览器而不是指标页：可以按采集来源（`eBPF 采集` 与 `日志采集`）筛选、按 Agent 筛选，或者
按语义搜索会话——搜索会调用配置好的优化 LLM，按意图对候选会话排序，例如「修构建报错」。

eBPF 会话查询失败时，成功读取的日志会话仍会显示，同时保留错误提示；日志采集不可用时，
已捕获的 eBPF 会话仍会显示。

![会话列表页：来源筛选与语义搜索](../../../images/agentsight/zh/dashboard-sessions.png)

**分析**按钮会把该会话送到优化分析页。

打开同时来自两种采集来源的会话时，ATIF 查看器保留捕获侧的步骤和 Token 指标，并包含日志采集的
子代理轨迹。捕获侧的 Codex UUID 可关联到唯一匹配的日志 rollout 父会话；存在多个候选父会话时
不会将它们合并。子代理数据不可用时，捕获侧会话仍可读取。

### 在执行 Step 中查看工作区快照

已记录的 ws-ckpt 操作能够定位注册工作区时，ATIF 查看器会在**交互轨迹**标题旁显示路径，
并按时间戳将工作区快照关联到 Agent Step。其中可能包含其他会话或 CLI 用户创建的快照；
归入某个 Step 不代表由该会话创建。每个 Step 的快照按创建时间从早到晚排列，时间相同时按快照 ID 排列。
关联结果由服务端提供，页面核对其对应的轨迹后才展示。
本地 JSON 导入和内嵌子代理轨迹不会继承根轨迹的快照按钮。工作区未定位或快照查询不可用时，
原有轨迹仍可正常查看。
轨迹能定位到注册工作区且快照接口需要令牌时，页面会打开 Dashboard 登录表单，登录后返回原轨迹。

如果服务端以 HTTP 409 拒绝后续页游标，查看器会从快照列表第一页重新读取一次。

点击**查看快照 / 回滚**，浮窗显示目标快照与当前工作区的文件变化列表。
列表超过 20 个文件时分页显示，总数、翻页和回滚确认留在浮窗底部。
M/A/D/R 分别表示修改、新增、删除、重命名，回滚会反向还原这些变化，不展示逐行代码差异。
只有服务端开启恢复、且你确认回滚期间工作区没有其他写入后，才能点击**确认回滚**。
回滚会将整个受管工作区恢复到目标快照，也会覆盖其他会话的修改。
若确认前文件变化已改变，需要刷新列表后重新确认。
后台明确拒绝且确认未执行时，点击**查看回滚故障**回到原快照。点击**取消回滚**清除故障提示。
要重试，请重新确认没有其他写入，再点击**确认回滚**。执行前后台会重新核对文件变化。
结果不明时，浮窗会立即自动核对已提交的回滚。点击**查看待确认操作**可回到原快照并重新核对。
**关闭**会在本页保留该操作。结果未确认期间，**取消回滚**和**确认回滚**暂不可用，仍可查看其他快照及其文件变化。
刷新或离开轨迹查看页会清除页面上的待确认操作。
配置与平台要求见 [ws-ckpt 集成](integrations.md#ws-ckpt-工作区快照linux)。

## 复用标签

对已采集轨迹做复用分诊的审阅页：先跑确定性规则分诊，再逐条或批量确认、改写 `good`、`bad`、`useless`、`unknown` 标签。规则永远不会自动标 `bad`；该结论只能来自人工决定，或附带引用轨迹步骤的 LLM 判定。

可选的模型判定需要先开启 `features.reuse_llm_judge` 并在设置页配置优化 LLM 才会启用；判定会产生付费请求，批量执行时会展示进度。点击**当前项完成后停止**，已提交的请求会继续执行并可能产生费用，剩余项目不会再提交。该页面通过始终存在的 `reuse_labels` 能力上报；`reuse.db` 不可用时页面仍然可见，并说明标签暂时无法读取。

## Token 节省

把实际 Token 消耗与「不做压缩的基线」对比，按优化类型拆分，并给出节省排行和具体建议。

![Token 节省页面](../../../images/agentsight/zh/dashboard-token-savings.png)

选好时间范围后需要点**查询**；这个页面初始为空是设计如此。接入方式见
[集成](integrations.md#tokenlesstoken-节省)。

配置 `tokenless_api` 后，**查询**会先按已采集的 tool-call ID 刷新统计，再计算节省量，
现有页面与控件保持不变。只有本次源查询返回、具有唯一关联的 `active` 记录纳入统计；
源查询失败时显示错误，不返回旧的汇总值。即使从 loopback 访问也需要现有 AgentSight 登录。
已保存的元数据与显式请求的完整内容仍可通过[记录 API](integrations.md#通过-api-记录统计数据)查询。

点击输入 Token、输出 Token、节省或节省率的列标题，按数值从高到低排序；再点击一次
改为从低到高，第三次恢复查询顺序。节省和节省率使用表格显示的含复利数值。
相同数值保持查询顺序，排序选择也应用于下一次查询结果。箭头表示当前方向，
列标题支持键盘操作。

**导出 CSV** 将上次成功查询后显示的会话按显示顺序下载为 `token-savings.csv`，
包含 Session ID、Agent 名称、请求次数和 Token 指标；比例使用小数（如 `0.4` 表示 40%）。
导出不包含工具内容，采用带 BOM 的 UTF-8 编码以兼容电子表格。
以电子表格公式前缀开头的文本会添加单引号前缀。
查询期间、查询失败后或没有会话时，导出按钮不可用。

如需对比部分会话，可勾选各会话行前的复选框（或使用表头中的复选框全选/全不选），
再点击**导出所选（N）**。该导出与完整导出使用相同的列、转义、单位与文件生命周期，
保持显示行顺序，且只读取已加载的结果——不会发起额外请求。勾选复选框不会展开或收起该行；
选择以 Session ID 为键，新的成功查询替换当前快照时会自动清空。
查询期间、查询失败后或未选中任何会话时，该按钮不可用。

## 优化分析

对单个会话跑 LLM 辅助分析，共 6 个维度：`perf`、`perf-issues`、`cost`、`cost-waste`、`accuracy`、
`summary`。分析需要在设置页配置 LLM，耗时大约 10–60 秒；结果会持久化，因此页面同时列出历史分析。

![优化分析页面](../../../images/agentsight/zh/dashboard-optimization.png)

## Skill 指标

基于 GenAI 事件按需计算 Skill 采纳情况：分析的调用数、发现的 Skill 数、加载次数、使用率、每次调用的
Skill 数量分布，以及按周的热度排行。统计单位是一次 LLM 调用。

![Skill 指标页面](../../../images/agentsight/zh/dashboard-skill-metrics.png)

## 安全可观测与系统审计

装了 agent-sec-core 时出现。安全可观测按会话和运行展示扫描结论（提示词注入、PII、代码扫描）；
系统审计把审计事件聚合成可评审的案例，装了 enforcer 时还能执行处置。

![系统审计页面](../../../images/agentsight/zh/dashboard-system-audit.png)

## 密钥文件禁读模板

装了 enforcer 后，在风险拦截页的「策略模板」中选择「禁止读取密钥文件」，填写 Agent ID、根 PID
和普通文件绝对路径，然后下发。该策略固定使用拦截模式，不需要配置可信网络端点；读取拒绝记录
显示为 `read`。后端不支持 `file_read_protection` 或未就绪时，下发按钮不可用。
原有凭证外发模板仍保留。文件身份、已有映射及密钥轮换的边界见[禁读说明](integrations.md#禁止读取密钥文件)。

## 轨迹查看

把任意会话或对话加载为 ATIF v1.7 轨迹：Agent 元信息、步骤与 Token 汇总、Tokenless 对比，以及完整的
交互时间线——系统前置、每一轮、工具调用与结果。**下载 JSON** 导出轨迹，**导入 JSON** 可以回放在别处
采集的轨迹。

捕获轨迹导出遇到服务端错误时，如果日志中有同一会话的有效副本，查看器会打开该副本。
没有有效副本时，仍显示原始导出错误。

![单个会话的轨迹查看](../../../images/agentsight/zh/dashboard-session-trajectory.png)

需要确认「Agent 到底发了什么、收到了什么」时，就打开这一页。

**筛选轮次内容** 在当前选中的轨迹内进行本地搜索，对消息、推理、工具名称、参数和结果内容做不区分
大小写的字面子串匹配，并显示匹配轮次和总轮次。点击 **上一个匹配** 或 **下一个匹配** 可循环查看匹配轮次。
焦点在筛选框时，也可以分别按 **Shift+Enter** 或 **Enter**。选中匹配轮次后，计数会显示当前位置。编辑或清除
筛选时，当前轮次的详情保持打开。**清除筛选** 恢复完整列表，切换轨迹或导入、加载新文档会清除筛选。
搜索不会发起模型请求，也不会改变 **下载 JSON** 的内容。

## 设置

SQLite 存储卡片读取需要认证的 `GET /api/storage/status` schema v2。在 Linux 上，它包含所有 AgentSight
自有存储和外部 Tokenless 目标，也包含新增的复用与因果项。每张卡片展示当前生效的保留与容量策略、物理/逻辑占用、清理
状态和覆盖范围（`full`、`partial` 或 external）。轨迹、安全审计、复用、因果与拦截库显示为部分覆盖，
因为维护会刻意保护记账信息、活动案例图、最新缓存、人工决定或活动控制状态。

卡片还会展示 `scheduled`、`worker_running`、worker heartbeat、最近尝试、最近成功、`last_result`、连续
失败次数与下次运行时间。这些运行态字段只描述提供当前接口的进程；trace 负责的库显示未调度，并不能证明
另一个 trace 进程没有运行。`lock_busy` 表示另一个进程持有该数据库的维护锁。不要从 `within_policy` 推断
worker 健康：逻辑占用符合上限时，任务仍可能未调度、worker 已停止或最近尝试失败。逻辑占用会扣除可复用
的 freelist 页面，因此物理文件较大时也可能正常。接口不会返回文件路径。

本页也用于配置优化分析与语义搜索所使用的 LLM（供应商、Base URL、模型、API Key 以及语义搜索排序超时）。
排序超时时会返回空结果，并在服务端记录警告日志。Key 回读时会脱敏，保存在数据库旁边的
`optimization_config.json`。

## 语言

界面默认跟随浏览器语言，右上角可以手动切换，选择会在刷新后保留。

## 也可以直接调 API

页面上的所有数据都来自 HTTP API，而路由清单由服务自己提供：

```bash
curl -s http://127.0.0.1:7396/api/docs | python3 -m json.tool | head -30

# 非本机访问需要令牌
curl -s -H "Authorization: Bearer $TOKEN" http://<host>:7396/api/sessions
```

各类端点见[数据与存储](data-and-storage.md#http-api)。

## 相关页面

- [中断检测](interruption-detection.md)——界面上的中断标记是什么意思
- [配置](configuration.md#dashboard-认证)——认证开关
- [排查](troubleshooting.md)——401、端口不通、页面空白
