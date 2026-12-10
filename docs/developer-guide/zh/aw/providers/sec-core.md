# sec-core Provider 接入参考

[English](../../../en/aw/providers/sec-core.md)

本页用于组件接入与维护。安装和日常使用请阅读[用户指南](../../../../user-guide/zh/aw/security.md)。

`aw-provider-sec-core` 让 AW 策略通过公共 `agent-sec-cli`（`--transport cli`，默认）
或直接经由本地 V2 daemon Unix Socket（`--transport daemon`）调用 sec-core 安全能力。
配置指定哪些工具输入包含代码，以及发现风险后返回观察还是阻断候选效果。
sec-core 提供扫描器与规则，AW 负责配置、协议校验和有界调用。

安装和后台准备见[用户指南](../../../../user-guide/zh/aw/security.md)。下文说明输入映射、故障处理和独立桥接验证。

## 前置条件与构建

按 [sec-core 指南](../../../../user-guide/zh/agent-sec-core/index.md) 安装 sec-core。
两种传输模式执行扫描时均要求已有可访问的 Rust V2 sec-core daemon 正在运行（`--socket`）。
`--transport daemon` 直接经 Unix Socket 调用 daemon，无需 `agent-sec-cli`（`check_skill` 和 `sandbox_bash` 除外）；
`--transport cli`（默认）和 `check_skill` 还要求 Rust V2 CLI（`--cli`）支持
`--socket`、`--timeout-ms` 和 `scan-code --code --language --mode`。
请核对部署版本的帮助；旧 Python CLI 未通过本桥接验收。
AW 不向 sec-core 添加命令或依赖。

从源码构建 AW Provider 与本地 Host 示例：

```bash
cd src/aw
cargo build --locked --manifest-path ../../providers/agent-sec-core/Cargo.toml
cargo build --locked -p aw-host --example host
```

Provider 二进制位于 `../../providers/agent-sec-core/target/debug/aw-provider-sec-core`，启动参数为：

```text
aw-provider-sec-core [--transport cli|daemon] [--cli ABSOLUTE_PATH] --socket ABSOLUTE_PATH [--wait-for-backend]
```

`--transport` 选择 `cli`（默认）或 `daemon`。`--socket` 指定已有 daemon Unix socket，
始终必填且必须为绝对路径。`--cli` 指定公开的 `agent-sec-cli` 绝对路径，在
`--transport cli`（默认）或策略调用 `check_skill`、`sandbox_bash` 时必填，纯 `--transport daemon` 下可省略。`--help` 输出用法。进程从 stdin 读取一份以 EOF
结束的 AW Provider JSON 请求，并向 stdout 写入一份响应。通常由 Host 启动。

## 绑定 Linux 工具会话

常驻应用可以在同一进程内处理多个会话。`bind_session` 为每个已接入会话分配一个非零 u32 槽号，Python 或 Node.js SDK 在执行工具的原生线程上发布该槽号。请在受信任的父目录下创建权限为 `0700` 的专用目录，配置其规范化绝对路径。Provider 与 SDK 均以目录所有者身份运行。

在 security Provider 的私有配置中加入会话注册表。

```yaml
version: 1
mode: observe
session:
  registry_path: /run/aw-agent/sessions.json
  notify_daemon: false
```

在 `spec.events` 下配置生命周期步骤。QwenPaw 使用原生 `session.start`。支持 `session.end` 的生命周期管理方可配置相同步骤来结束会话。

```yaml
session.start:
  enabled: true
  required: true
  steps:
    - {id: bind, provider: security, operation: bind_session, effects: [observe], on_error: report}
```

注册表版本为 `aw-sec-session-registry/v1alpha2`，`next_slot` 从 1 开始。`sessions` 用 `identity.instance.instance_id` 中的准入根实例与原生会话 ID 作为键，两者以 NUL 分隔，JSON 编码为 `\u0000`。回调 Scope 不会产生额外会话记录，已有的单会话键继续归属原记录中的实例。Provider 可读取 `v1alpha1` 历史，并在下次变更时写入 `v1alpha2`；旧二进制在回滚时会明确拒绝新快照。升级或回滚前排空活跃会话并保留分配历史。注册表，记录 `slot`、Host 绑定的 `cwd`、`adapter`、`binding_id`、`instance_id` 和 `active`。启动成功返回 `session_bound`，重复提交同一活跃绑定沿用原槽号。元数据冲突或重新使用已结束的 ID 返回 `session_binding_conflict`。结束成功返回 `session_ended` 并保留停用记录。开始和结束都须匹配原工作目录、适配器、目标、实例及绑定 epoch。Provider 将原生 `session_binding_epoch` 保存为注册表的 `session_epoch`，省略绑定字段时沿用原生 `session_epoch`。QwenPaw 重试时保留绑定 epoch，为每次 AW 回调生成新的原生 `session_epoch`。归属匹配的待确认或活跃记录是 Provider 的绑定凭据。绑定回复丢失时，适配器保留其他启动步骤的确认结果。u32 槽号耗尽后，新会话绑定失败。

写入者通过同目录的 `.lock` 文件互斥，对临时文件执行同步后原子替换注册表。锁和注册表都必须是当前用户所有、权限为 `0600` 的普通文件。每个部署使用私有注册表，应用重启时保留分配历史。待生产者、继承归属的任务和内核策略全部退出后，才能更换注册表。

本地绑定可使用 `--transport daemon --socket /run/agent-sec-core/daemon.sock`，daemon 启动前即可工作。`notify_daemon: true` 需要后端支持 V2 方法 `session.bind`。参数包含注册表版本 `version`、`session_id` 和带目标 `active` 状态的 `binding`。后端会话 ID 使用稳定的 `identity.session.binding_generation`，同一原生会话的生命周期与工具回调跨任务 Scope 共用该身份。后端须持久应用绑定后再返回 V2 成功响应，并支持相同请求重试。仅入队尚未达到完成条件。普通模式下 Provider 检查成功响应，执行端是否已生效取决于后端合同。新分配的槽号在收到确认前保持 `pending: true, active: false`。结束时先停用本地记录，再通知后端。RPC 失败进入 AW 上报流程。Provider 在 RPC 返回后和每次重命名已同步的快照前检查剩余时间。激活前超时的会话尚未入表或仍待确认。若回复在重命名后丢失，使用原归属字段和 epoch 重试同一事件即可确认原槽号。新注册的应用可用相同原生会话 ID 建立独立绑定。SDK 无法解析活跃槽号时拒绝执行工具。

原生布局与子进程继承约定见 [ABI 头文件](../../../../../providers/agent-sec-core/include/tid_session_abi.h)。应用接入见 [Python 线程归属配置](../deployment/python-sdk.md#发布原生工具线程归属)。

### 要求执行端明确确认策略生效

如果 daemon 已保证普通成功响应发出时策略生效，使用 `notify_daemon: true` 即可。
需要在首个受保护工具前核验执行结果的部署，可在确认 daemon 支持后，额外设置
`session.require_policy_receipt: true`（默认 `false`）。后端为各绑定选择并持续维护适用策略。

Provider 在 `session.bind` 参数中增加 `require_policy_receipt: true`。
传输的绑定包含 `slot`、`cwd`、`adapter`、`binding_id`、`instance_id`、
可选的 `session_epoch` 和目标 `active` 状态。daemon 等执行端确认后，在 V2 成功响应的
`result` 中返回以下字段。

| 字段 | 要求 |
|---|---|
| `status` | 完整策略生效后返回 `installed`，撤销完成后返回 `removed` |
| `session_id` | 本次请求中的后端会话代次 |
| `slot` | 本次请求绑定中的整数槽号 |

同一私有注册表内，槽号唯一对应固定的归属和绑定 epoch，退役后不再分配。
Provider 还将后端代次保存为 `receipt_session_id`。更改该绑定的代次或回执模式会返回
`session_binding_conflict`。成功响应缺少回执或字段不匹配时返回
`session_policy_receipt_mismatch`。

首次开始和待确认重试期间，Provider 持注册表写锁等待 RPC。其他写入者在各自预算内等待，
读取者可继续使用已发布槽号。发布成功后，相同的开始事件直接复用活跃槽号，覆盖回复丢失后的重投。
后端负责在绑定存续期间持续执行策略，包括重启和策略变更期间。

生命周期管理方先排空工具和后代，再发起结束。Provider 先在本地退役槽号。
使用 `on_error: report` 时，管理方须检查 Provider 处理结果或向后端核实。
撤销失败或结果不确定时保留原身份并重试结束。注册表停用只记录本地退役，
确认远端撤销后才可释放绑定。保留分配历史。切换模式或回滚到拒绝新增字段的旧版 Provider 前，
先排空全部绑定和规则，再用独立注册表启动新实例。

### 自定义 SDK 工具的线程归属

应用使用 `availability: required`，在已确认的 SDK Task 上发送 `session.start`，提供 `session_id` 和新生成的 `session_epoch`，在 `session.end` 时沿用这两个值。工具采纳 `tool.before` 的决定后，把获准访问的绝对路径传给实际读写函数，完成后照常处理 `tool.after`。调用入口核对 Task 的本地状态，以及活跃注册记录的工作目录、适配器、目标、根注册实例和 epoch。回调 Task 的 Scope ID 与根实例身份分别保留。绑定缺失或不匹配时，工具函数不会执行。

应用代码须可信，运行在宿主机 PID 命名空间内。`pin` 指向可写的 ABI 表，`registry_path` 或 `registryPath` 指向已配置的注册表，均使用绝对路径。活跃记录和可写映射只能确认身份。部署方须在放行受保护操作前确认内核消费程序和对应会话策略已生效。所有工具和继承身份的子进程结束后，才能关闭 Task、会话和映射。

```python
from pathlib import Path
from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier

carrier = TidCarrier.from_bpf_pin(pin, SessionSlotResolver(registry_path))
# Inside an admitted tool
text = carrier.run_tool(task, session_id, epoch, Path(path).read_text)
```

工具为 `async def` 时，使用 `await carrier.run_tool(...)`，首次执行时检查绑定。协程单步和事件循环的线程池复用 Python 已有的身份传播机制。这个入口要求函数返回最终结果。工具全部结束后调用 `carrier.close()`。

Node.js 应用安装核心 npm 包后，在应用目录用 Linux C 编译器和匹配的 Node 头文件编译一次可选扩展。头文件不在默认位置时，将 `NODE_INCLUDE` 设为 `node_api.h` 所在目录。

```bash
sdk="$(npm root)/@anolisa/aw-sdk/dist"
cc -shared -fPIC -O2 -I"${NODE_INCLUDE:-/usr/include/node}" \
  "$sdk/tid-carrier.c" -o "$sdk/tid-carrier.node"
```

```js
import { readFileSync } from "node:fs";
import { TidCarrier } from "@anolisa/aw-sdk/tid-carrier";

const carrier = TidCarrier.fromBpfPin(pin, registryPath);
// Inside an admitted tool
const text = carrier.runToolSync(task, sessionId, epoch, () => readFileSync(path, "utf8"));
```

回调只执行当前线程上的同步操作。使用 `spawn()` 时，在回调中返回子进程对象，在回调外等待结束。子进程归属依赖内核继承。入口拒绝异步函数和生成器。返回 Promise 会报错，但已经派发的工作无法撤回。请勿在回调中派发 `fs.promises`、其他线程池任务或远端工具。同步文件操作会阻塞当前事件循环。

## 重叠后端与 Agent 启动

在 Provider 的 `transport.argv` 末尾追加 `--wait-for-backend`，后端维护者即可让
sec-core 与 Agent 并行启动。受保护工作开始前仍需完成 AW Service 就绪、策略准入和
原生 Hook 安装。daemon 的启动和停止继续由外部维护者负责。

```text
aw-provider-sec-core --cli ABSOLUTE_PATH --socket ABSOLUTE_PATH --wait-for-backend
```

可传入 `--transport daemon`（默认 `cli`），使 `scan_code`、`scan_prompt`、`scan_user_input`、`scan_tool_input`、`scan_tool_output` 和 `check_final_tool_output` 直接通过本地 sec-core V2 daemon Unix Socket 执行（包含 `SO_PEERCRED` UID 0 校验、严格 `DaemonRequest` / `TraceCarrierV1` `version: 1` 协议帧、单次有界超时且不重试）。当使用 `--transport daemon` 且未提供 `--cli` 时，`describe` 省略 `check_skill` 和 `sandbox_bash`，使依赖任一操作的策略在 Host 准备与准入期即被拒绝；切回 `--transport cli` 即可回退。

能力发现、配置校验和 `observe_tool` 不等待后端。扫描或 Skill 检查仅在配置的 socket
尚未出现时等待，等待与实际检查共享本次调用的总预算。socket 出现不代表健康或安全判定：
`--transport cli` 仍由公开 CLI 验证服务端身份、准备所需能力并执行检查，而 `--transport daemon`
在发送单帧严格 V2 `DaemonRequest` 前直接校验 `SO_PEERCRED` UID `0`；两种模式均不重试失败扫描。
到期仍无 socket、路径类型错误及实际检查失败均返回 Provider 错误，由已配置的
`on_error` 处理。未指定该参数时保留原有的直接 CLI 调用方式。

无需后端的路径保留本地结果：配置为 `observe` 的未映射工具、未请求 Skill 的 Pi
普通输入，以及空 Prompt 扫描均不等待。输入与效果校验也在等待后端之前完成。

需要稳定首请求延迟时，在 App 初始化期间后台预热策略实际使用的能力，分别记录 App
就绪、能力就绪和首个受保护响应。仅在首次请求中初始化会增加该请求的延迟。

## 外部后台与显式健康诊断

Provider 包包含桥接程序、schema、示例和配置资源，不包含 `agent-sec-cli`、
`agent-sec-daemon` 或 `agent-sec-daemon-health`。按
[sec-core 指南](../../../../user-guide/zh/agent-sec-core/index.md)安装并维护这些
程序，服务生命周期由后端负责。复用实际 socket；root 服务不能执行用户可写安装
中的程序。

安装器或诊断消费者可显式查询后端 helper：

```bash
AW_SEC_PROVIDER="$AW_EXTENSION_PREFIX/libexec/aw/providers/sec-core"
"$AW_SEC_PROVIDER/aw-provider-sec-core" --health \
  --helper "$(command -v agent-sec-daemon-health)" \
  --socket /run/agent-sec-core/daemon.sock
```

这是可选组件诊断接口，不增加 Agent 启动步骤；日常仍使用 `aw run`。
它只调用已有 `daemon.health` 探测，进程期限为一秒，每路输出限制为 4 KiB，
不会启动 daemon、扫描代码或执行目标准入。helper 校验后台的 root peer 凭据，
AW 移除 sec-core 测试绕过环境变量。helper 非零退出、无效/不健康响应、非 root
后台、组件缺失和超时均保持 unavailable；不返回 helper 私有输出。

独立 `aw-sec-core-health/v1alpha1` JSON schema 位于
`providers/agent-sec-core/schemas/health-v1alpha1.schema.json`，
`tests/fixtures/` 包含可达和不可用 fixture。`helper_installed` 只说明文件存在；
`socket_configured` 只说明传入了绝对 socket 路径。认证健康成功后才返回
`backend: authenticated_reachable`。`admission` 和 `check_result` 保持
`unknown`：后台健康和近期执行的 `status=ok` 都不能证明目标准入或扫描无风险。
现有 `aw inspect`、Provider view 协议及其 unknown 字段不变。诊断结果不会替代
每次调用的 `on_error` 配置；后台失联时 `on_error: block` 继续阻断。

AW 卸载只移除其管理的桥接程序/资源，保留独立管理的系统服务、`/etc`
配置及后台数据。后台升级/移除交给拥有它的系统包；AW 暂无自动服务安装、
升级或卸载衔接。

## 预热输入扫描器

目标使用 fast Prompt 和输入 PII 检查时，在接流前准备同一 daemon 中的 scanner。
以下命令已在 sec-core 1.2.0 验证；使用其他发行版本时先检查实际 CLI 的帮助：

```bash
SEC_CORE_SOCKET=/run/agent-sec-core/daemon.sock
agent-sec-cli --socket "$SEC_CORE_SOCKET" --timeout-ms 10000 \
  scan-prompt warmup --mode fast
printf 'AW startup readiness\n' | \
  agent-sec-cli --socket "$SEC_CORE_SOCKET" --timeout-ms 10000 \
  scan-pii --stdin --source user_input --format json
```

Prompt 预热须成功，无风险 PII 探针须返回 `verdict: pass`。daemon 健康响应只证明
服务可达。沿用后端实际身份、Skill 目录和启动配置，预热连接 `transport.argv`
使用的同一 socket。每次真实输入继续扫描；与框架已准入请求对象并行准备的方式见
[接流前准备](../deployment/lifecycle.md#接流前准备)。

## 配置 Provider

复制[完整示例](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/agent-sec-core/examples/aw.yaml)为
`aw.sec-core.yaml`，替换可执行文件与 socket 路径。示例用 `native:qoder:Bash`
选择 Qoder CLI 的 `Bash`，将 `Bash` 映射到 `/command`，并使用 `mode: block`、
`[observe, block]` 和 `on_error: block`。执行前扫描和执行后观察使用相同的明确范围。
其他原生工具、MCP 调用和新增工具名称保留原生行为，这些步骤记录为 `skipped`。
跳过检查不授予安全许可，原生权限拒绝继续有效。

步骤和事件选择器取交集。已选中调用的映射缺失、输入提取错误、超时、Provider
崩溃和后端故障通过 `on_error: block` 阻断执行。事件身份缺失在选择前作为输入错误处理。
扫描发现风险保留独立的 `code_risk` 结果。需要明确的只观察策略时，使用
`mode: observe` 和 `on_error: report`。

现有代码扫描模板按下表中的名称提取 `/command`。需要运行 Shell 时，请查阅[各 harness 的 Bash 沙箱接入范围](../../../../user-guide/zh/agent-sec-core/sandbox.md#为-aw-的-bash-调用启用沙箱)。

| 模板 | 原生选择器 | Provider 映射键 |
| --- | --- | --- |
| 发行模板 / Qoder CLI | `native:qoder:Bash` | `Bash` |
| 发行模板 / OpenClaw | `native:openclaw:exec` | `exec` |
| SDK 安全 / Qoder SDK | `native:qoder-sdk:Bash` | `bash` |
| SDK 安全 / QwenPaw | `native:qwenpaw:execute_shell_command` | `execute_shell_command` |

[SDK 安全示例](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)
还包含应用 Hook，各自保留选择器和错误动作。原生参数变化须经过 Adapter 现有的重新授权路径，
或在派发前拒绝；之前的扫描结果不能授权变化后的参数。结构化 MCP 授权使用独立策略合同，
shell/Python 输入映射不授予远端 MCP 权限。

Host 选择器支持 `*`、标准名称 `bash`、`file_read`、`file_write`，以及
`native:<adapter>:<native_name>`。原生选择器匹配事件的 Adapter 和保留的
`event.tool.native_name`。Provider `config.tools` 独立使用规范化的
`event.tool.name` 作为键，配置时须核对 Adapter 的这两个事件字段。
例如，Qoder 原生 `Bash` 调用可通过 `native:qoder:Bash` 选择，
对应的 Provider 映射使用规范化工具名称。

Provider 的私有 `config` 接受以下字段：

| 字段 | 含义 |
| --- | --- |
| `version` | 必填，固定为 `1` |
| `mode` | 必填，`observe` 或 `block`，影响 `scan_code` 和 `check_skill` |
| `unmapped_tool` | 可选，`error`（默认）或 `observe`，控制 `scan_code` 对已选中但没有映射的工具的处理 |
| `prompt` | 可选 `{mode: observe\|block, scan_mode: fast}`，用于 `scan_prompt` |
| `pii` | 可选 `{input_mode: observe\|block, output_mode: observe\|mask\|replace_result}`；输入模式用于用户及工具输入，输出模式用于工具结果 |
| `skill` | 可选布尔值，默认 `false`；启用 `check_skill` |
| `bash_sandbox` | `sandbox_bash` 使用的精确 Shell 选择器，引用步骤的 `match.tools` |
| `tools` | 最多 128 个精确的规范化代码工具名。配置 `skill`、`prompt`、`pii`、`session` 或 `bash_sandbox` 时可省略 |
| `tools.<name>.language` | `bash` 或 `python` |
| `tools.<name>.input_pointer` | 指向 `event.tool.input` 内部的 JSON Pointer，所选值必须为字符串 |

未知字段、不支持的语言和非法指针会被拒绝。空指针选择根字符串，`/command`
选择字段，`/items/0` 选择数组元素。工具名区分大小写，使用 `event.tool.name`；
`native_name` 不参与映射选择。已选中但未映射的工具默认返回 Provider 错误
`tool_unmapped`，没有候选效果。省略 `unmapped_tool` 的已有配置也采用此严格默认值。
需要为这些工具保留只观察、不扫描的行为时，显式配置 `unmapped_tool: observe`，
返回结果为 `observe/tool_unmapped`。

`mode: observe` 记录已映射工具的扫描结果，发现风险时返回观察效果。
缺少映射、提取失败和后端错误仍返回错误。已映射工具缺少代码或代码不是字符串时，
返回 `invalid_tool_input`；配置 `unmapped_tool: observe` 时也执行这一校验。
仅观察的错误处理策略须显式使用 `on_error: report`。

| 操作 | 事件 | 结果 |
| --- | --- | --- |
| `sandbox_bash` | `tool.before` | 授权后返回 `replace_input`，将命令改为携带一次性凭据的沙箱启动器。步骤允许 `block` 时，工具或工作目录超出授权范围会返回 `block`。 |
| `scan_code` | `tool.before` | `ok: true, verdict: pass` → `observe/code_pass`；`warn` 或 `deny` 按 `mode` 返回 `observe/code_risk` 或 `block/code_risk` |
| `check_skill` | `tool.before`, `input.submit` | 有效签名内容返回 `observe/skill_pass`；其他已完成的信任判定按 `mode` 观察或阻断 |
| `observe_tool` | `tool.after` | `observe/tool_observed`，不调用扫描器 |

`describe`、私有配置校验和工具后观察不访问 sec-core。工具前扫描使用字面参数和
`--mode regex`，不会把代码作为 shell 命令执行。CLI 退出 0 表示扫描完成，不代表
判定为 `pass`。非零或信号退出、非法 JSON、无效判定、超时和输出超限均返回
Provider 错误，不产生候选效果。

调用方必须限制整个 Provider 进程的期限，包括 stdin 接收和 stdout 输出。
`aw-host` 通过 `aw-exec` 提供这一保证。直接调用时也必须在请求发送完毕后关闭 stdin，
并在 I/O 停滞时终止进程；Provider 自身不保证独立调用的总耗时上限。
EOF 到达后，桥接从 invoke 预算（最多 60 秒）中扣除读取和解析已消耗的时间，
仅将剩余预算交给扫描。CLI stdout 上限为 1 MiB，stderr 上限为 64 KiB，
并向 CLI 传递 Host 为 Provider
选定的环境。响应仅携带原因码与绑定的输入摘要，不包含源码、发现详情或 CLI stderr。
代码经 argv 传递，受操作系统的参数可见性与大小限制；当前 CLI 合同不提供 stdin
或文件回退路径。

## 用户提交检查

Claude SDK 0.2.88 / CLI 2.1.161 前台与常驻工厂复用相同操作。[Claude 示例](../../../../../src/aw/crates/aw-service/examples/aw.claude-submission.yaml) 提供文本输入配置，[Agent 接入说明](../agents/claude-sdk.md#提交前检查用户文本) 定义支持的输入与恢复方式。

[SDK 安全示例](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)
为普通 resident Qoder SDK 1.0.56 / Worker 1.1.78 和 QwenPaw 2.2.2.post1 /
AgentScope 2.0.10 增加 `input.submit`。沿用原生应用的配置、权限、模型与初始化，
在配置中加入以下 Provider 设置与提交步骤：

```yaml
# spec.providers.security.config
prompt: {mode: block, scan_mode: fast}
pii: {input_mode: block, output_mode: observe}
# spec.events
input.submit:
  enabled: true
  required: true
  steps:
    - id: scan-prompt
      provider: security
      operation: scan_prompt
      effects: [observe, block]
      on_error: block
    - id: scan-user-pii
      provider: security
      operation: scan_user_input
      effects: [observe, block]
      on_error: block
```

`scan_prompt` 读取 `event.input.text` 并执行 fast 提示词扫描：`--transport cli`
（默认）下调用公共 V2 CLI 的 `scan-prompt --mode fast --source user_input --format json`
（文本经 stdin 传入）；`--transport daemon` 下直接经 daemon Unix socket 发送
`action.prompt_scan` RPC（`mode: "fast"`、`source: "user_input"`）。两种模式均使用
配置的 daemon socket 和剩余超时。fast 模式运行 L1 规则；私有配置校验
拒绝 `standard`、`strict`、ML 模型选项和 `multi_turn`。全空白文本无需调用扫描器。
其他响应须表明规则引擎完成了整个去除首尾空白后的输入扫描：截断、缺少检测层、
降级、空输出、非法输出或 CLI 失败均返回 Provider 错误。Prompt Scanner 的
`ok=false` 配合 `warn`/`deny` 表示已完成的风险判定。`prompt.mode` 决定风险的
观察或阻断；`on_error` 单独决定故障处置。响应只携带 `prompt_pass` 或
`prompt_risk`，不含原文与发现详情。

`scan_user_input` 将完整 `event.input.text` 交给共用 PII 扫描传输路径
（`--transport cli` 下调用 `scan-pii --stdin --format json --source user_input`，
`--transport daemon` 下直接发送 `action.pii_scan` RPC），保留当前 turn 的 trace context
和剩余预算。模块检查来源、字节数和扫描完成状态。`pii.input_mode` 控制风险阻断，
故障按 `on_error` 处理；响应仅携带 `pii_pass` 或 `pii_risk`。`output_mode` 属于共用
PII 配置，此操作保留用户原文。

Qoder 等待公开 `UserPromptSubmit` 快照的检查结果，拒绝时返回原生 block 决定，
已有原生 Hook 拒绝仍然有效。QwenPaw 在原生 reply 准入与记忆写入前等待检查。
新用户文本扫描一次；确认、中断及外部工具执行结果事件按原生流程恢复，不重扫
旧输入。QwenPaw 提交被拒绝后，清理 scope 即可继续接收下一条新输入。两端生成
新的轮次 UUID，保留会话身份，同一事件全部步骤共享预算，提交事件不带工具或调用身份。

当前覆盖文本提交。QwenPaw 的非文本用户块按映射错误交给 `on_error` 处理。
受限 reloadable 入口在准入时拒绝该事件，使用普通 resident 模式。PII/Prompt 每项
检查选择原生或 AW 管理，避免重复扫描；AW 保留用户 Hook。

## 工具 PII 策略

[双框架示例](../../../../../providers/agent-sec-core/examples/aw.tool-pii.yaml)在同一 Provider 上组合工具输入 PII、代码扫描和输出 PII。`scan_tool_input` 以 `tool_input` 来源扫描完整工具参数；`pii.input_mode: block` 时命中返回 `block/pii_risk`。`scan_tool_output` 以 `tool_output` 来源扫描工具实际完整结果。通过返回 `observe/pii_pass`；观察模式命中返回 `observe/pii_risk`。

配置增加 `pii.input_mode`（`observe` / `block`）和 `pii.output_mode`（`observe` / `mask` / `replace_result`），两者在配置 `pii` 时必填。此时 `tools` 可省略或为空；代码扫描仍依赖其工具映射。

结构化参数和结果先按 JSON 扫描以保留字段和值的上下文，再逐个扫描解码后的字符串值与对象键，保留换行、Tab 和自定义规则锚点的语义。普通字符串直接扫描。所有扫描及保留结构检查共用本次调用的剩余预算；预算耗尽时检查失败。

`pii.output_mode: mask` 需要 V2 agent-sec-core 后端（CLI 或 daemon）。同一次 `scan_tool_output` 调用中的每次扫描都须返回相同的非空 `summary.ruleset_id`。字段缺失时返回 `missing_ruleset_id`，标识变化时返回 `ruleset_changed`。两种错误响应均不含效果，由 Host 执行 `on_error`。`observe` 和 `replace_result` 继续支持省略该字段的 V1 响应。

`mask` 和 `replace_result` 都需要在步骤中准入 `replace_result` 效果。工具结果命中风险时，Provider 在私有副本中清空 Adapter 授权的文本槽，扫描保留的 stderr、元数据等字段。文本槽缺失、无法唯一定位或保留字段仍含风险时，返回 `unsupported_pii_result`。

收到显式的 `text_paths` 时，Provider 核对两处原文，清空两处后扫描保留字段，并复扫重建结果。
完整 JSON 的脱敏结果一旦改动授权位置之外的数据，检查即失败。

- `replace_result` 用固定提示 `Sensitive data detected by AW; content withheld.` 替换整个文本槽。
- `mask` 请求 sec-core 脱敏授权文本槽，并复核候选文本。对于嵌套文本槽，还要请求脱敏原始 JSON。如果原始 JSON 命中，改写必须局限于授权槽。完整 JSON 的脱敏结果缺失、被省略、为空或与原文相同，或改写涉及槽外字段时，返回 `unsupported_pii_result`。原始 JSON 在初扫时命中、脱敏时改判为通过，也返回此错误。只有候选放回槽后与完整 JSON 的脱敏结果逐字节一致（原始 JSON 命中时），且重建的结果通过复核，才采用局部脱敏文本。
- 风险仅涉及授权槽时，候选文本不可用、与原文相同、复核仍命中或超过协议上限，均使用固定提示。整段 JSON 投影还须能无歧义解码，保留原有结构和键名，且解码后的键和值均通过复核。每个改写后的字符串须与后端对其原始解码值的脱敏结果一致，包括含实际换行的字符串。任何阶段的传输故障或不完整扫描均按 `on_error` 处理。

按预期脱敏响应大小设置 Provider 的 `max_output_bytes`，例如 65536–524288 字节。超过此 Host 配置上限时，步骤按 `on_error` 处理。初次检查通过时直接返回 `observe/pii_pass`，省去脱敏请求。替换保留原生错误状态和元数据。
安全的失败工具结果保留原错误语义；Qoder 的 `PostToolUseFailure` 无法替换错误文本，含 PII 时停止交付。

必需检查使用输入 `on_error: block`、输出 `on_error: withhold_result`。CLI/后端不可用（含 `--transport daemon` 下非 root peer）、非零退出或 daemon/协议错误、空或损坏响应、来源不符、截断或不完整扫描、字节数不符、自定义规则无效或失败均返回检查错误，与风险命中分开。`--transport cli` 下文本经 stdin 传入，`--transport daemon` 下文本经 root 属主的 daemon Unix socket 传入，`mask` 响应携带用于替换的文本，findings 保留在后端。共用 PII 传输同时提供 `Source::UserInput`，供提交阶段消费者复用。

Qoder SDK 普通常驻 Query 返回原生 `updatedToolOutput` 替换指令；受限 `--reloadable` 模式在准入时拒绝替换。QwenPaw 普通 App 回复对选中替换或停止交付的工具流进行缓冲，Coordinator 的公开流同样等待最终采用。生产配置按实际工具选择范围。多文本块、媒体、托管 MCP 和后台结果交付需要分别完成原生验收；Post 回调本身不能证明这些模式采用了替换。

各工具阶段明确选择 AW 或原生 PII。AW 接管时显式移除原生 PII 的 PreToolUse/PostToolUse 注册，按用户文本保护需求保留 UserPromptSubmit。AW 保留原生设置，不自动删除 Hook；同时保留两套工具检查会造成重复扫描。

## 加载前校验 Skill

Qoder SDK、QwenPaw 和 AgentScope 可复用
[SDK 策略示例](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)中的 Provider。设置 `config.skill: true`，
在 `tool.before` 增加 `operation: check_skill`、`effects: [observe, block]`、
`on_error: block`，选择 `native:qoder-sdk:Skill`、`native:qwenpaw:Skill` 和 `native:agentscope:Skill`。
共用的 `mode: block` 只允许 `pass`。`tools` 继续映射代码输入，Skill 检查无需
输入指针；只检查 Skill 时可在启用 `skill: true` 后省略 `tools`。

Adapter 在 `event.native.aw_skill` 提供请求的 `name`、规范化 `directory` 和
`source`，解析失败时提供 `error_code`。Provider 使用这些字段调用
`agent-sec-cli skill-ledger check DIRECTORY`，期限受剩余预算限制。
daemon 管理员须授权实际规范化目录并保证文件可访问，AW 不扩展目录授权或签名。
内容评审、扫描和签名通过 [Skill Ledger 指南](../../../../user-guide/zh/agent-sec-core/skill-ledger.md)单独完成。

Pi Coding Agent 在 `input.submit` 复用此操作。Adapter 提供
`native.aw_skill_request` 与已解析的 `native.aw_skill`，两者名称必须一致。
Pi 还提供 `aw_skill.digest`，值为读取快照时原始 `SKILL.md` 字节的 `sha256:<hex>`。
现有 V2 `check` 响应提供已认证的 `manifestHash`。在 `pass` 后，Provider 读取
本地 `.skill-meta/latest.json` 普通文件（上限 8 MiB），移除 `manifestHash` 和
`signature`，递归排序对象键，再对紧凑 JSON 计算 SHA-256，结果必须与 CLI 返回值
一致。清单须绑定选中的规范目录、V2 格式和 `pass` 状态；其中的
`fileHashes["SKILL.md"]` 再与 Pi 快照摘要比较。Provider 身份需要该清单的读取权限。
清单缺失、不可读、变化、伪造或快照摘要不匹配均返回 `skill_drifted`，在 `mode: block`
下即使配置 `on_error: report` 也会阻断。CLI 返回摘要缺失或非法为 Provider 错误，
按 `on_error` 处理；必需信任检查应配置 `block`。此过程使用 Ledger 现有字段与产物。
两个字段都明确为 `null` 表示普通文本，返回 `observe/skill_not_requested`，不调用后端。
缺少字段会返回错误。该操作声明 `event_adapters: {"input.submit": ["pi"]}`，
其他 Adapter 在准入期被拒绝，`on_error` 不改变该结果。使用独立的 Pi 配置；
其他 Agent 保留适用的工具加载前检查。接线见 [Pi Skill 输入](../agents/pi.md#校验-skill-输入)。

| Ledger 状态 | 原因码 | `mode: block` |
| --- | --- | --- |
| `pass` | `skill_pass` | 继续原生加载 |
| `none` | `skill_unsigned` | 阻断 |
| `drifted` | `skill_drifted` | 阻断 |
| `warn`、`deny` | `skill_warn`、`skill_deny` | 阻断 |
| `tampered` | `skill_tampered` | 阻断 |
| `error`、非法或空输出、传输故障、超时 | Provider 错误 | 按 `on_error` 处置 |

Ledger 退出 1 时可能携带已完成的负向信任判定，Provider 按该状态处理。
非零退出却报告 `pass`、未知状态、信号退出或其他退出码均记为错误。
AW 审计分别记录风险判定与检查失败。`mode: observe` 只记录信任状态，
`ask` 尚未支持。同一项检查选择 AW 或原生 Skill Ledger Hook，避免重复执行；
原生权限拒绝继续有效。

Skill 校验使用已支持的普通 `aw run` 工厂；Qoder SDK 和 QwenPaw 的
`--reloadable` 接入会拒绝该配置。策略空闲更新沿用各 Adapter 已有支持范围与任务快照边界。仅选中 Skill 校验时执行解析与对象固定，
其他策略保留原生 Skill 行为。

Qoder SDK 1.0.56 / Worker 1.1.78 从 Query 的 `settingSources` 所启用的目录中
校验唯一的本地对象，包括显式启用的 `.agents/skills`。frontmatter `name` 用于显示，
嵌套目录使用末级目录名。多个目录出现同名对象时，包括仅大小写不同的名称，均返回
`skill_resolution_error`。原生解析器可能跳过其中某个对象；控制接口没有提供最终
选中的路径，因此这些冲突也会被拒绝。可使用唯一名称或限制启用来源来消除冲突。
AW 在检查前刷新原生缓存，并在刷新和 Provider 执行期间核对源文件变化。刷新响应
是 UI 列表，`user-invocable: false` 等模型专用 Skill 可正常参与检查，后续调用继续
遵循原生准入与权限规则。已启用的 user/project 目录中存在本地 Workflow 脚本时
返回解析错误，覆盖文件名与元数据名称不同的脚本及目录入口 `workflow.js`/`index.js`。
JavaScript 元数据可引入竞争 Skill，公共接口无法证明最终选中的签名根目录；
配置必需 Skill 检查时须移除这些资产或排除其来源。原生 Workflow 关闭时也采用
这一保守边界，因为控制接口没有暴露其实际开关状态。
原生 `Read` 可填充动态 Skill 缓存，`reload_skills` 不会清除它，控制接口也不提供
选中的路径。Query 尝试过 `Read` 后，启用项目来源的 Skill 检查返回
`skill_resolution_error`，Read 失败、被拒绝或后续空闲更新启用检查时也适用。
必需检查应新建 Query，或从创建时使用 `settingSources: ["user"]`；
再次读取来源与更新策略均不会清除此限制。
旧命令资源、动态祖先目录冲突、附加目录或无法解析本地
目录的来源返回解析错误；带插件命名空间的名称和内置 Skill 尚未支持。
后续原生改参沿 Adapter 已有的公开 Hook 输入快照合同处理。

独立 AgentScope 2.0.6 与 QwenPaw 2.2.2.post1 / AgentScope 2.0.10
复用同一实际 SkillViewer 解析器与已激活的 Toolkit
分组，按原生同名优先级选取对象。AW 核对内存中的 markdown 与 `SKILL.md` 一致，
校验规范化目录，并为本次调用固定该对象。校验期间修改源文件会阻断加载。
不可访问或仅存在于内存的来源返回解析错误；并发调用各自保留快照。
AW 对已提供的文件沿用 AgentScope 的 UTF-8-SIG 解码，支持 BOM。原版 QwenPaw
2.2.2.post1 App 的运行时缓存会在 AW 执行前跳过 BOM 资产，这条原生加载路径仍不支持。
独立 AgentScope 2.0.6 的原生加载器同样跳过 BOM 文件。其 `skill-objects`
验收实际 Toolkit；`skill-provider` 使用真实 AW、sec-core Provider、受控 Ledger CLI
与模型 HTTP 端点，覆盖信任状态、后端失败、超时和后续模型请求中的指令阻断。
真实签名与 daemon 目录授权沿用 Qoder SDK/QwenPaw 的 Ledger 验收。
通过读文件加载、自动注入上下文和 Skill 内部命令的执行需要各自配置策略。

Hermes 本地 chat 使用同一 Provider 与 `check_skill` 步骤，选择
`native:hermes:skill_view`。Adapter 获取实际原生工具注册项与 `_locate_skill`
选择结果，检查规范化目录，并在原生预处理前固定原始 `SKILL.md` 文本。
目录别名与原生项目优先级继续生效。来源变化、工具处理函数变化或竞争对象不能替换
受检内容；并发调用各自保留快照。原生禁用、平台限制和隔离规则继续有效。

支持本地目录的主 manifest；插件限定 Skill、旧式单文件与 `file_path` 引用返回解析
错误，通过 `on_error: block` 阻止加载。斜杠命令、预加载注入和直接读取需要独立接点。
Skill 脚本与模板在信任判定后沿用原生执行，并需要各自的执行策略。
`skill-provider` 使用真实 AW、Provider、Hermes CLI，以及受控 Ledger CLI 和本地
模型端点；真实签名与 daemon 授权沿用已有 Ledger 验收。

## Trace 关联

bridge 通过 JSON `--trace-context` 参数向 sec-core 传递原生 ID，`agent_name` 使用 Adapter 名称。从 `event.native` 读取 `trace_id`、`session_id`、`run_id`、`call_id` 和 `tool_call_id`，接受 snake_case 与 camelCase 别名。OpenClaw 依次读取 `native.event`、`native.context`；Hermes 依次读取 `native`、`native.extra`。
Qoder、Qoder SDK 和 Claude SDK 优先使用原生 `tool_use_id` 标识工具调用；Pi、QwenPaw 和 AgentScope 使用 `native.tool_call.id`。缺失的原生 ID 保持缺失，AW 生成的 ID 独立保留。
字段须为字符串，去除首尾空白后忽略空值；每项最多 256 个 Unicode 字符，包含超长时追加的 `...[truncated]`。字段优先级见 [trace_context.rs](../../../../../providers/agent-sec-core/src/trace_context.rs)。

## 本地验证候选效果

在 `src/aw` 中编辑好 `aw.sec-core.yaml`，将 `mode` 改为 `block` 后执行：

```bash
./target/debug/examples/host aw.sec-core.yaml tool.before Bash '{"command":"echo safe"}'
./target/debug/examples/host aw.sec-core.yaml tool.before Bash '{"command":"rm -rf /"}'
./target/debug/examples/host aw.sec-core.yaml tool.after Bash '{"command":"echo safe"}'
```

这些命令提交合成工具事件，不执行待扫描代码。使用内置 regex 规则时，预期候选效果
分别为 `code_pass`、`block/code_risk` 和 `tool_observed`。Host 输出的
`adoption: not_tested` 表明阻断候选效果尚不能证明 Agent 阻止了工具执行。
原生工具前后接线和持久化 AW 审计仍需 daemon 与适配器完成。

禁用时移除 Provider 及引用它的事件步骤即可，无需回退 sec-core 代码或打包改动。
已有 Agent 原生 sec-core Hook 继续使用相同的公开 CLI。
