# Hermes

[English](../../../en/aw/agents/hermes.md)

本指南说明如何将 Hermes（进程内基线提交 `952c941e741e922a9be8fc403c8944c6e96318bb`；
固定 `0.23.1` 验收修订 `3b421578588243f920886e6fe79a6faa87ea026e`）接入 AW，涵盖受管 CLI chat、
独立原生 Gateway、SDK Gateway 以及终端单次审批。

按场景选择接入方式：

| 方式 | 入口 | 核心能力 |
| --- | --- | --- |
| 受管 CLI chat | `aw connect` + `aw run --agent hermes --native-profile ...` | `tool.before`（`observe`/`block`/`replace_input`）、`tool.after`（`observe`/`replace_result`/`withhold_result`）、`compact.before`、`check_skill`、`input.submit`（quiet 单查询）、`session.start`/`turn.stop`/`session.end` |
| 原生启动 + 空闲更新 | `aw instance setup` + `aw update` | 保留 `/absolute/hermes-venv/bin/hermes chat --cli`；在确认结束的轮次间隙更新策略 |
| 独立原生 Gateway（后台挂接） | `aw connect` + `AW_HERMES_GATEWAY_CONFIG` + `hermes gateway run` | Gateway 就绪后后台登记，跨工作目录空闲更新，支持工具与生命周期事件 |
| 应用自管 SDK Gateway | [Hermes SDK 挂接](../deployment/python-sdk.md#hermes-gateway-工作进程)（`hermes-installed-native-hooks` 或 `hermes-gateway-approvals`） | 协作式 PID 挂接；可选 `terminal` 单次审批 |

## 准备

1. 按[接入教程](../integration.md)构建 AW。
2. 以绝对 Python shebang 安装 Hermes 控制台脚本，保持已跟踪文件干净，并先用 Hermes 初始化 profile 与模型账号。
3. 复制 [Hermes 配置](../../../../../src/aw/crates/aw-service/examples/aw.hermes.yaml)，将 `argv`
   改为该安装的绝对路径（本地入口为 `chat --cli`；`0.23.1` 在内部 Gateway 执行 CLI chat 轮次）。

### 上下文压缩（`compact.before`）

固定策略下的 `0.23.1` 受管 chat 在内部 Gateway 排除早期交接记录、确认选段非空且尚未生成摘要时触发
`compact.before`（空选段静默）。

- AW 沿用原生尝试 ID 和进行中的 `turn_id`（轮次结束后手动压缩时省略）。
- 触发原因映射：`auto`、`idle`、`turn_start_threshold`、`engine_preflight`、`pre_api`、`post_tool`、
  `overflow`、`gateway_hygiene` -> `automatic`；手动 -> `manual`；未识别 -> `unknown`。
- 观测不否决压缩。SDK 挂接、动态策略与绕过摘要派发的路径不在覆盖范围内。

## 安装插件并启动

1. 向 Hermes profile 安装 AW 插件，并使用同一 profile 启动 chat：

```bash
cd src/aw
target/debug/aw connect --config /absolute/aw.hermes.yaml --agent hermes \
  --native-profile /absolute/hermes-profile
target/debug/aw run --config /absolute/aw.hermes.yaml --agent hermes \
  --native-profile /absolute/hermes-profile
```

2. 保留 `aw connect` 输出的 `backup` 与 `displaced` 文件路径。
3. 在执行[原生验收](../validation.md)前确认就绪日志：先等待 `AW hermes CLI plugin ready`，
   `0.23.1` Gateway chat 再等待 `AW hermes Gateway callbacks active`。

## 部署约束

| 项目 | 要求 |
| --- | --- |
| 入口 | Python console script 的本地 `chat --cli`（含 `0.23.1` 内部 Gateway）；不含独立 Gateway 客户端、TUI、ACP 与会话／profile／worktree 切换 |
| 路径 | 工作目录、profile、venv、checkout 与 AW 路径须为 UTF-8；profile 与 `.env` 归当前用户且禁止他人写入 |
| Git 环境 | 取消 `GIT_DIR`、`GIT_COMMON_DIR`；HOME/XDG 和 Git 配置使用绝对路径；拒绝 filter 与 fsmonitor helper |
| 原生选项 | safe mode 和 chat 帮助参数在接入前即拒绝；请直接运行 `hermes chat --help` |
| 工具参数 | 接受经 AW 检查的 `replace_input`；之后原生 Hook 或 middleware 再次改写参数会在派发前拒绝（含 `execute_code` 内部调用） |
| 预算 | 单事件不超过 `55,000 ms`，且须满足原生回调期限 |

运行与绑定保障：

- **受管 `0.23.1` 使用专用 profile**：由本次 `aw run` 启动内部 Gateway。若同一 profile 留有旧 Gateway，
  等其会话结束后先停止；新受管 CLI 无法认证旧进程的回调（常驻 Gateway 请用
  [Hermes SDK 挂接](../deployment/python-sdk.md#hermes-gateway-工作进程)）。
- **绑定与七项回调核验**：确认绑定前，Gateway 检查原生注册表中工具、压缩和会话生命周期全部七个桥接回调均已就位
  （空策略亦然）。AW 绑定轮次内禁止强制重载插件；已提交压缩保留本轮 AW 绑定。CLI 退出时等待 queued、started 与
  unknown admission 结算后释放 launch 文件；若排空失败，AW 保留 launch 目录与 `hermes-sessions.json` 供对账
  （对账期间保持 AW Service 与 Gateway 运行；强杀进程无法完成握手）。
- **结果替换与扣留**：在固定 `0.23.1` 上，SDK 与严格 `tool.after` 路由在 Hermes 写入工具历史前检查结果
  （同时配置观察与替换时共用该边界；单一尽力替换沿用原生转换）。命中替换失败时，`report` 与 `withhold_result`
  均向模型返回 `AW result withheld`，模型可继续本轮（已执行副作用保留）。before 阻断后其他原生回调仍可能运行，
  after 可观察失败或被拒调用。

## 观察 Gateway 会话

Hermes `0.23.1` 的受管 CLI、独立原生 Gateway 与 SDK Gateway 支持三项生命周期观察事件：

| AW 事件 | Hermes 回调 | 触发条件 |
| --- | --- | --- |
| `session.start` | `on_session_start` | 受保护会话首次启动（含无工具轮次）；切换模型重建提示词沿用同一会话 |
| `turn.stop` | `on_session_end` | 轮次结束，带原生轮次 ID 与退出原因 |
| `session.end` | `on_session_finalize` | 会话终结（例如最后客户端关闭且待处理轮次结束） |

- **独立原生 Gateway**：启动时启用所需生命周期事件。若终结晚于轮次 Scope 关闭，插件会在已记录工作目录打开短期
  Scope。受管 CLI 会等待待完成 `session.end` 观察后再释放启动绑定。
- **SDK Gateway（`hermes-installed-native-hooks`）**：观察 `session.start` 时将
  `plugins.hook_callback_timeout` 设为 `0` 以等待 PID 挂接。使用正数超时时，`turn.stop` 须覆盖挂接等待 + 5 秒
  Task 准备 + 每个观察步骤（事件预算 + 5 秒），每个 `tool.before` 步骤须覆盖预算 + 5 秒清理（超限更新会被拒绝；
  修改原生超时后须重启 SDK 工作进程）。

## 终端单次审批

独立进程内 Hermes `0.23.1` Gateway（冻结修订 `3b421578588243f920886e6fe79a6faa87ea026e`）可将本地前台
`terminal` 调用交由宿主审批。后台／远端终端与无人值守 `aw run` 拒绝 `ask` 策略；`post_permission` 保持 `false`。

1. 按上文安装原生插件和 Python SDK。在 `/absolute/aw.yaml` 中将 `permission.request`
   （`steps: []`，复用 Hermes 内置审批通道）和／或 `tool.before` 的 `ask` 步骤（`on_error: block`）
   限定在 `native:hermes:terminal`，设置 `approval_timeout_ms`，核对两项超时后校验配置：
   - 有限 `plugins.hook_callback_timeout` >= `tool.before` 预算 + 每个询问步骤审批窗口 + 5 秒收尾。
   - `approvals.timeout`（秒）>= `permission.request` 预算 + 审批窗口 + 5 秒收尾。

```sh
aw config validate --config /absolute/aw.yaml
```

2. 确认 `/absolute/aw.yaml` 不再改动后，编译只读 `0400` 审批描述符：

```sh
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config /absolute/aw.yaml --agent hermes \
    --profile hermes-gateway-approvals > "$staged"
  install -m 0400 "$staged" /absolute/hermes-descriptor.json
)
```

3. 使用这套匹配的配置和描述符启动 Gateway，并在开放应用 API 前于事件循环安装
   `on_approval_requested=confirm_terminal`：

```python
from aw_sdk.hermes import listen

control = listen(runner, config_file="/absolute/aw.yaml",
                 descriptor_file="/absolute/hermes-descriptor.json",
                 on_approval_requested=confirm_terminal)
```

审批界面规则：展示 `toolCall.rawInputJson` 原文（或用 `json.loads(raw, parse_float=Decimal)` 解析）、调用 ID、
有效绝对目录与原因；返回 `allow_once`、`reject_once` 或 `cancelled`，收到取消信号关闭提示。每次答复仅结算一个请求 ID
（相同命令再次调用须重新审批）。`9007199254740993`、`1000.5` 与 Unicode 键可通过；会被舍入的
`1.0000000000000001`、重复键与未核实目录在展示和执行前即阻断。

## 原生 Gateway 启动与后台挂接

前提条件（固定修订的独立 Hermes `0.23.1` Gateway）：

- `aw.yaml` 目标保留 `chat --cli` 的 `argv` 供 Adapter 识别。
- 配置 `gateway.multiplex_profiles: false`、进程内工具，并将 `plugins.hook_callback_timeout` 设为至少 `60` 秒或
  `0`（无限制；启用 `session.start` 或 `turn.stop` 时，正超时须再加 `AW_HERMES_GATEWAY_WAIT_MS`，如默认 3 秒等待至少设 `63` 秒）。
- 本入口在准入时拒绝 AW Skill 检查（目录型 Skill 检查请用本地 `chat`）。

1. 以 Gateway 运行用户安装插件并启动 Gateway：

```bash
export HERMES_HOME=/srv/hermes/profile
export AW_HERMES_GATEWAY_CONFIG=/srv/hermes/aw.yaml
aw connect --config "$AW_HERMES_GATEWAY_CONFIG" --agent hermes --native-profile "$HERMES_HOME"
hermes gateway run
```

2. 若配置 `daemon.startup: external`，可在 Gateway HTTP 就绪探针通过后再由 supervisor 启动 AW Service 与 Provider。
3. 确认日志出现 `AW Hermes attach ready`。目标名非 `hermes` 时设 `AW_HERMES_GATEWAY_TARGET`，AW 路径非 `/usr/bin/aw`
   时设 `AW_HERMES_GATEWAY_BINARY`。

运行与停用：

- 模型请求可直接发出（无 `input.submit`）。每轮首次工具调用最多等待 `AW_HERMES_GATEWAY_WAIT_MS`（默认 3000 ms）
  完成挂接与工作目录准入，超时拦截本轮工具。空闲更新对各工作目录后续轮次生效。
- 挂接失败或 AW 重启后，重启 Gateway 重新登记。正常关闭排空后释放绑定。恢复原生运行时，停止 Gateway 并移除
  `AW_HERMES_GATEWAY_CONFIG`。

## 升级与清理

- **插件不匹配**：先停止 Hermes 与配置写入者，将 `<profile>/plugins/aw-native-hooks` 移出 `plugins` 备份，再重跑 `aw connect`。
- **回退**：核对 `backup` 与 `displaced` 恢复所需配置并保留后续有意修改（AW 无 Hermes 卸载命令）。退出 Hermes 后再停止 AW。
  详见 [Hermes 合同](../../../../../src/aw/docs/design/zh/adapters/hermes-adapter.md)。

## Skill 信任检查

通过 [sec-core Provider](../providers/sec-core.md#加载前校验-skill) 在 `tool.before` 为 `native:hermes:skill_view`
启用 `check_skill`。AW 核验规范化 Skill 目录的主 `SKILL.md` 后再交给原生渲染（保留原生禁用、平台与隔离规则）。
插件限定来源、旧式单文件与 `file_path` 引用返回解析错误（`on_error: block` 阻止加载）。斜杠命令、预加载、直接读文件与
Skill 内联命令需独立策略。

## 检查用户提交

1. 复制 [输入配置](../../../../../src/aw/crates/aw-service/examples/aw.hermes-submission.yaml)，填写 Hermes、
   `sec-core` Provider、CLI 与 socket 路径，并在同一 profile 安装插件。
2. 运行 quiet 单查询请求（`argv` 含 `chat --oneshot --quiet`；可用 `--query-file /absolute/prompt.txt` 替代 `--query`）：

```bash
aw run --config /absolute/aw.hermes-submission.yaml --agent hermes \
  --native-profile /absolute/hermes-profile -- --query 'Summarize the current task.'
```

策略拒绝以退出码 `2` 终止且模型调用为零。输入须为非空 UTF-8 且编码后回调数据不超过 256 KiB。
交互 chat、`--image`、Python 工厂、Gateway 会话与 `/steer` 不在此入口范围内。

## 准备原生启动并更新策略

前提条件：先完成 `aw connect`，并将原生 `plugins.hook_callback_timeout` 设为至少 `60` 秒或 `0`，以容纳上限
`55,000 ms` 的事件预算与回调清理。`aw.yaml` 中的目标参数须与实际命令一致（不匹配会中止启动）。

1. 将启动模块安装到专用 Hermes 虚拟环境的 `site-packages`（将 `python3.14` 替换为实际版本；AW 拒绝覆盖已有资产），
   导出 `AW_INSTANCE_BOOTSTRAP` 后启动 Hermes：

```bash
aw instance setup --config /absolute/aw.yaml --agent hermes \
  --directory /absolute/hermes-venv/lib/python3.14/site-packages \
  --native-profile /absolute/hermes-profile > hermes-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("hermes-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
/absolute/hermes-venv/bin/hermes chat --cli
```

2. 在确认结束的聊天轮次间隙更新策略（支持工具路由、quiet 单查询 `input.submit` 与增删 `check_skill`；
   交互目标拒绝新增 `input.submit`）：

```bash
aw update --config /absolute/aw.yaml --agent hermes
```

   若取消、异常或未完成回调导致更新门禁保持忙碌，排查后重启 Hermes 进程。

3. 移除原生启动准备前，先停止该 venv 中的 Hermes 进程，仅删除 `setup` 列出的三个文件：
   `aw-native-bootstrap.pth`、`aw_native_startup.py` 与 `aw-native-bootstrap.json`。插件回滚沿用
   [升级与清理](#升级与清理)。
