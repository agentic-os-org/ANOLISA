# Hermes

[English](../../../en/aw/agents/hermes.md)

## 准备

锁版 0.23.1 受管 chat 通过内部 Gateway 执行。使用固定启动策略时，已绑定会话在
排除历史交接信息并确认选段非空后、生成摘要前触发 `compact.before`。AW 沿用原生
尝试 ID。已绑定会话的摘要触发原因中，`auto`、`idle`、`turn_start_threshold`、
`engine_preflight`、`pre_api`、`post_tool`、`overflow` 和 `gateway_hygiene` 归为
`automatic`。手动压缩保留 `manual`，未识别的原因归为 `unknown`。
轮次进行中，事件携带原生 `turn_id`。轮次结束后手动压缩时省略该字段。观测结果不会否决摘要。
SDK 挂接、动态策略和绕过摘要派发的压缩路径暂未覆盖。

进程内基线为提交 `952c941e741e922a9be8fc403c8944c6e96318bb`。Hermes `0.23.1`
的原生验收固定在提交 `3b421578588243f920886e6fe79a6faa87ea026e`。其 CLI chat 轮次在内部 Gateway 执行；AW 在提交每轮消息前，将 Gateway 插件绑定到
当前会话。两个版本使用同一份 AW 配置。AW 记录实际检出的修订，其他具备所需原生接口
的修订也可接入。已跟踪文件保持干净，保留安装路径与加载环境检查。
安装 Python console script，使用绝对 Python shebang；入口为本地 `chat`。
按[教程](../integration.md)构建 AW，复制[Hermes 配置](../../../../../src/aw/crates/aw-service/examples/aw.hermes.yaml)，把 argv 改为该安装的绝对路径。
先用 Hermes 初始化 profile 和模型账号。

## 安装插件并启动

```bash
cd src/aw
target/debug/aw connect --config /absolute/aw.hermes.yaml --agent hermes \
  --native-profile /absolute/hermes-profile
target/debug/aw run --config /absolute/aw.hermes.yaml --agent hermes \
  --native-profile /absolute/hermes-profile
```

connect 备份配置后安装 AW 插件，报告 `backup` 和 `displaced` 路径。保留这两份文件。
运行时使用同一 profile。CLI 先报告 `AW hermes CLI plugin ready`；Gateway chat
在报告 `AW hermes Gateway callbacks active` 后，再按[原生验收](../validation.md)验证工具。

## 部署约束

| 项目 | 要求 |
| --- | --- |
| 入口 | Python console script 的本地 `chat --cli`，包括 `0.23.1` 的内部 Gateway；独立 Gateway 客户端、TUI、ACP 与会话/profile/worktree 切换不在此入口范围内 |
| 路径 | 工作目录、profile、venv、checkout 和 AW 路径须为 UTF-8；profile 与 `.env` 归当前用户且不可被他人写入 |
| Git 环境 | 取消 `GIT_DIR`、`GIT_COMMON_DIR`；HOME/XDG 和 Git 配置路径使用绝对路径；拒绝 filter 与 fsmonitor helper |
| 原生选项 | safe mode 和 chat 帮助参数会在接入前被拒绝；直接用 `hermes chat --help` 查看帮助 |
| 工具参数 | 接受经 AW 检查的 `replace_input`；其后原生 Hook 或 middleware 再次改写参数时，在执行前拒绝，包含 `execute_code` 内部调用 |
| 预算 | 事件最多 55000 ms，并须满足原生回调期限 |

before 阻断后，其他原生回调仍可运行；after 可观察失败或被阻断的尝试。
AW 绑定的 Gateway 轮次内及进程内工具执行期间，强制插件重载会被拒绝。已提交的上下文压缩会延续该轮的 AW 绑定，保护后续工具调用。空策略仍须安装插件，运行时执行的 AW 工具步骤为零。
Gateway 在认领已准入轮次时建立绑定，原生执行返回后释放，包括自动 unknown 结算。人工处理的 unknown admission 在下一次认领或注销时释放绑定。CLI 退出时，AW 等待 queued、started 和 unknown admission 全部结算且会话关闭，再释放 launch 文件和服务实例。信号或 drain 故障阻止注销时，AW 报告并保留实例与 launch 目录。处理 admission 期间保持 AW 服务和 Hermes Gateway 可用；目录中的私有 `hermes-sessions.json` 列出待对账会话。进程强杀无法完成握手。
对于 `0.23.1` 的受管 chat，使用专用 profile，让本次 `aw run` 启动 Gateway。如果同一 profile 留有上次运行的 Gateway，等其会话结束后先停止该进程。新的受管 CLI 无法验证来自旧 Gateway 的工具回调。需要保留常驻 Gateway 时，使用 [Hermes SDK 挂接](../deployment/python-sdk.md#hermes-gateway-工作进程)。Gateway 未确认 AW 会话绑定时，CLI 会拒绝提交轮次。`transform_tool_result` 在模型收到工具结果前执行替换。
Gateway 确认绑定前会检查原生 Hook 注册表中的七个桥接回调，覆盖工具、上下文压缩与会话生命周期。空策略也执行此检查。
在固定的 0.23.1 修订上，SDK 和严格 `tool.after` 路由在 Hermes 写入工具历史前检查最终结果，受管策略同时配置观察与替换时，两步在同一位置读取同一份结果。单独的尽力替换沿用原生结果转换。命中替换步骤后，如果检查失败，`report` 和 `withhold_result` 都向模型返回 `AW result withheld`。工具已经执行，模型可以继续本轮。应用自行启动 API 时可按 PID 挂接，见[Hermes SDK 挂接](../deployment/python-sdk.md#hermes-gateway-工作进程)。

## 观察 Gateway 会话

Hermes 0.23.1 由 Gateway 工作进程执行受管 CLI 的对话。受管 CLI、独立原生
Gateway 和 SDK Gateway 支持以下三个观察事件。

| AW 事件 | Hermes 回调 | 触发条件 |
| --- | --- | --- |
| `session.start` | `on_session_start` | 受保护会话首次启动，无工具调用的轮次也可触发。切换模型并重建提示词时沿用同一会话。 |
| `turn.stop` | `on_session_end` | 一轮执行结束，回调带有原生轮次 ID 和退出原因。 |
| `session.end` | `on_session_finalize` | Hermes 完成会话终结，例如最后一个客户端关闭会话且待处理轮次均已结束。 |

独立原生 Gateway 在启动时启用所需的生命周期事件。工作目录 Scope 会读取这些事件当前生效的策略，包括更新后的观察步骤。会话终结可能晚于轮次 Scope 关闭，此时插件在已记录的会话工作目录中打开短期 Scope 来执行终结回调。受管 CLI 等待已登记的会话结束观察回调完成，再释放启动绑定。等待超时后，AW 保留绑定和启动文件，供后续清理。

SDK Gateway 使用 `hermes-installed-native-hooks` 描述符。观察会话开始时设置
`plugins.hook_callback_timeout: 0`，允许首次回调等待 PID 挂接。SDK
源码核验使用受保护的 Hermes 源码树和独立的依赖环境。原生回调超时为正数时，常驻策略的 `turn.stop` 需预留挂接等待时间和 5 秒 Task 准备时间，再为每个观察步骤预留事件预算和 5 秒。每个 `tool.before` 步骤单独校验，其预算需在原生超时内留出 5 秒用于清理。AW 在激活前拒绝超出注册时限的更新。修改原生超时设置后需重启 SDK 工作进程。

## 终端单次审批

Hermes 0.23.1 的独立进程内 Gateway 可将本地前台 `terminal` 调用交给宿主审批。
使用固定源码 `3b421578588243f920886e6fe79a6faa87ea026e` 的冻结部署，按上文安装原生插件和 Python SDK，再生成审批描述文件。

```sh
aw config descriptor --config /absolute/aw.yaml --agent hermes \
  --profile hermes-gateway-approvals > /absolute/hermes-descriptor.json
```

在事件或审批步骤的工具选择器中指定 `native:hermes:terminal`。原生危险命令使用 Hermes 内置审批通道，启用 `permission.request` 并设置 `steps: []`；策略审批在 `tool.before` 配置声明 `ask`、`on_error: block` 的 Provider 步骤。各事件可设置 `approval_timeout_ms`。若 Hermes 的 `plugins.hook_callback_timeout` 有限，它必须覆盖前置事件预算、每个可询问步骤的审批等待时间及五秒回调收尾时间。启用原生审批时，Hermes 的 `approvals.timeout`（秒）须覆盖 `permission.request` 的事件预算、审批等待时间及五秒收尾时间。准入时会检查这两个期限。

在 Gateway 事件循环内安装宿主回调，再开放应用 API。应用实现的 `confirm_terminal` 展示完整请求，返回 `allow_once`、`reject_once` 或 `cancelled`，收到取消信号时关闭对应提示。

```python
from aw_sdk.hermes import listen

control = listen(runner, config_file="/absolute/aw.yaml",
                 descriptor_file="/absolute/hermes-descriptor.json",
                 on_approval_requested=confirm_terminal)
```

宿主收到原生工具调用 ID、实际绝对工作目录、原因和 `toolCall.rawInputJson` 中的原始参数文本。可直接显示文本，也可用 `json.loads(raw, parse_float=Decimal)` 读取。桥接层在展示前核对 Hermes 的执行值。整数 `9007199254740993`、小数 `1000.5` 和 Unicode 键可完整保留。Hermes 会将 `1.0000000000000001` 解析成 `1.0`，因此该调用在展示前被阻断，工具执行次数为零。重复键和无法核实的工作目录也会阻断。

一次原生答复只结算一个待处理请求 ID。拒绝、撤销、超时和原生拒绝都阻止执行。相同命令再次调用时独立审批。此配置适用于本地前台终端。无人值守的 `aw run` 在准入时拒绝要求 `ask` 的策略。终端参数改写维持 `post_permission: false`。

## 原生 Gateway 启动与后台挂接

独立部署的 Hermes 0.23.1 Gateway 使用上文固定源码版本。部署前用
`aw connect` 安装 Hermes 插件。AW 服务和插件使用同一份 AW 配置，
目标保留 `chat --cli` argv 供 Adapter 识别，配置需要的工具事件。
Gateway 配置要求 `gateway.multiplex_profiles: false`、在本进程执行工具，
并将 `plugins.hook_callback_timeout` 设为至少 60 秒或零（无限制）。
启动策略启用 `session.start` 或 `turn.stop` 时，正超时需在 60 秒基础上加上 `AW_HERMES_GATEWAY_WAIT_MS` 指定的等待时间。默认等候 3 秒，因此至少需要 63 秒。Hermes 同步执行会话最终关闭回调。
插件沿用 Gateway 的启动 profile。每轮工具调用在会话的工作目录中打开 AW Scope，
继承 Gateway 当前生效的策略。空闲时更新策略后，各工作目录的后续轮次均使用新策略。
此入口在准入时拒绝 AW Skill 检查策略。目录型 Skill 检查使用本地 chat 入口。

用 Gateway 的运行用户执行下列命令，并替换为部署环境中的绝对路径。

```bash
export HERMES_HOME=/srv/hermes/profile
export AW_HERMES_GATEWAY_CONFIG=/srv/hermes/aw.yaml
aw connect --config "$AW_HERMES_GATEWAY_CONFIG" --agent hermes --native-profile "$HERMES_HOME"
hermes gateway run
```

配置 `daemon.startup: external` 时，进程管理器可以在 Gateway HTTP
就绪探针通过后启动 AW 服务和 Provider 后端。Hermes 发布运行时就绪后，
插件在后台登记，`AW Hermes attach ready` 表示挂接完成。AW 目标名
默认为 `hermes`，可用 `AW_HERMES_GATEWAY_TARGET` 指定。AW 默认使用
`/usr/bin/aw`，可用 `AW_HERMES_GATEWAY_BINARY` 指定其他绝对路径。

该入口支持工具事件，模型请求可以直接发出。每轮首次工具调用等待挂接与工作目录准入，
最长为 `AW_HERMES_GATEWAY_WAIT_MS`（默认 3000 ms），超时后本轮工具被拦截。
要求后端故障时阻断的 `tool.before` 步骤使用 `on_error: block`。
挂接失败或 AW 服务重启后，重启 Gateway 可重新登记。正常关闭 Gateway 时，
待工具执行排空后释放绑定。恢复原生运行时，
停止 Gateway，从启动环境移除 `AW_HERMES_GATEWAY_CONFIG` 后再启动。

## 升级与清理

插件不匹配时，先停止 Hermes 与配置写入者，把 `<profile>/plugins/aw-native-hooks` 移到 plugins 目录之外备份，再运行 connect。
回退时核对 `backup` 和 `displaced`，恢复所需配置并保留安装后有意修改。AW 没有 Hermes 插件卸载命令。
退出 Hermes 后停止 AW 服务；配置发布或清理失败按报告路径核对，不覆盖未知文件。
详细探测、原子发布与冲突处理见[Hermes 合同](../../../../../src/aw/docs/design/zh/adapters/hermes-adapter.md)。

## Skill 信任检查

通过[通用安全 Provider](../providers/sec-core.md#加载前校验-skill)，在 `tool.before`
为 `native:hermes:skill_view` 启用 `check_skill`。AW 使用原生工具注册项与本地目录
选择结果，检查规范化的 Skill 目录，再将受检 manifest 交给原生渲染。原生禁用、
平台限制和隔离决定继续生效。

支持目录型 `skill_view` 的主 `SKILL.md`。插件限定来源、旧式单文件和 `file_path`
引用返回解析错误，`on_error: block` 会阻止加载。斜杠命令、预加载、直接读文件与
Skill 内联命令需要各自的策略接点。

## 检查用户提交

使用[输入配置](../../../../../src/aw/crates/aw-service/examples/aw.hermes-submission.yaml)，填写 Hermes、sec-core Provider、CLI 和 socket 路径，然后在同一 profile 安装插件。`scan_prompt` 和 `scan_user_input` 会在 quiet 单查询 CLI 构造 Agent 前完成：

```bash
aw run --config /absolute/aw.hermes-submission.yaml --agent hermes \
  --native-profile /absolute/hermes-profile -- --query 'Summarize the current task.'
```

配置的 argv 已包含 `chat --oneshot --quiet`。可用 `--query-file /absolute/prompt.txt` 替换 `--query`。策略拒绝以状态码 2 退出 CLI，模型调用为零，受检文本不会进入原生会话。回调故障按 `on_error` 处理，派发或拒绝前关闭待完成的扫描。输入须为非空 UTF-8 文本，编码后的回调数据不超过 256 KiB。

启用 `input.submit` 时要求 quiet 单查询，拒绝交互 chat 和 `--image`。受检对象为原生 query-file 解析后、图片路由前的文本；其后的原生上下文与 Skill 展开沿用各自合同，原生 API request 插件自行负责改写行为。未配置输入步骤时继续保留原有 chat 选项。Python 工厂、gateway 会话和交互 `/steer` 不属于此 CLI 入口。

## 准备原生启动并更新策略

完成插件连接后，将启动模块安装到明确选择的专用 Hermes 虚拟环境。下面以 Python 3.14 为例，需使用该环境实际已有的 `site-packages` 路径。AW 创建三个新文件，遇到已有启动资产时拒绝覆盖。

```bash
aw instance setup --config /absolute/aw.yaml --agent hermes \
  --directory /absolute/hermes-venv/lib/python3.14/site-packages \
  --native-profile /absolute/hermes-profile > hermes-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("hermes-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
/absolute/hermes-venv/bin/hermes chat --cli
```

配置中的目标使用相同的原生参数；参数不一致时在原生分发前终止。准备完成后重启一次。启动模块保留原生 main，在同一进程复用 AW 的登记、参数完整性和完成检查。版本查询和管理命令保留原生行为。准备失败会阻止聊天分发。

```bash
aw update --config /absolute/aw.yaml --agent hermes
```

更新在确认结束的聊天轮次之间生效。请求占用包括模型调用、工具执行和回调清理。取消后没有回复、异常或仍在执行的回调会保留占用状态，处理原因后需重启进程。这条更新路径的事件预算上限为 55,000 ms。准备前将原生 `plugins.hook_callback_timeout` 设为至少 60 秒，或明确设为无限制，为完整事件预算和回调清理留出时间。AW 校验这项前提，保留用户的原生配置。

工具观察、阻断和结果替换使用稳定路由。安静单次文本查询还会在 `input.submit` 前登记请求，并将同一占用保留到聊天结束；交互目标拒绝新增输入检查策略。可在轮次之间启用或移除 `check_skill`，复用 [Skill 接入](#skill-信任检查) 的目录解析、源码完整性检查和受检内容渲染；未启用检查的轮次沿用原生加载行为。

移除原生启动准备前，先停止该专用环境的 Hermes 进程，再仅删除 `setup` 列出的三个文件：`aw-native-bootstrap.pth`、`aw_native_startup.py` 和 `aw-native-bootstrap.json`，保留环境和插件中的其他文件。插件回滚沿用[已有清理步骤](#升级与清理)。
