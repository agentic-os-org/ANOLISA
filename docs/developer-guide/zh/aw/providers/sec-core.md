# sec-core Provider 接入参考

[English](../../../en/aw/providers/sec-core.md)

本页说明如何配置 `aw-provider-sec-core`，覆盖代码扫描、用户提交检查、工具 PII 脱敏、失败诊断、Skill 校验、会话目录检查与 Linux 会话线程归属。
快速安装与日常使用请先看[使用 sec-core](../../../../user-guide/zh/aw/security.md)。

## 前置条件与构建

使用[工具失败诊断](#工具失败诊断)时，须为 Provider 的 UID 授予诊断方法的调用权限。

- 已按 [sec-core 指南](../../../../user-guide/zh/agent-sec-core/index.md)启动可访问的 Rust V2 `agent-sec-core` 守护进程（`--socket`）。
- 使用 `--transport cli`（默认）、`check_skill` 或 `sandbox_bash` 时，需具备支持 `--socket`、`--timeout-ms` 和 `scan-code --code --language --mode` 的 Rust V2 `agent-sec-cli`（不支持旧 Python CLI）。

1. 在 `src/aw` 构建 Provider 二进制与本地 `aw-host` 示例：

```bash
cd src/aw
cargo build --locked --manifest-path ../../providers/agent-sec-core/Cargo.toml
cargo build --locked -p aw-host --example host
```

2. 生成的二进制位于 `../../providers/agent-sec-core/target/debug/aw-provider-sec-core`，命令格式：

```text
aw-provider-sec-core [--transport cli|daemon]
aw-provider-sec-core [--transport cli|daemon] [--cli ABSOLUTE_PATH] --socket ABSOLUTE_PATH [--wait-for-backend]
```

| 参数 | 要求 | 说明 |
| --- | --- | --- |
| `--transport cli\|daemon` | 可选（默认 `cli`） | `daemon` 直连 `--socket`（校验 `SO_PEERCRED` UID 0、`DaemonRequest` 与 `TraceCarrierV1`），不拉起 `agent-sec-cli`；切回 `cli` 即可回退。 |
| `--socket ABSOLUTE_PATH` | 调用 daemon 时必填 | V2 daemon Unix socket 的绝对路径。 |
| `--cli ABSOLUTE_PATH` | `cli` 模式的管理通道调用、`check_skill`、`sandbox_bash_approval`、`sandbox_bash` 必填 | `agent-sec-cli` 绝对路径（daemon 模式下省略时 `describe` 不宣告 `check_skill`、`sandbox_bash_approval` 与 `sandbox_bash`）。 |
| `--wait-for-backend` | 可选 | 并行启动阶段在调用预算内等待缺失的 socket 就绪。 |

**升级前**，请为 `describe`、`validate_config` 和 `invoke` 的每个完整响应预留足够的
`max_output_bytes`。Linux 上指定 `--socket` 后，未启用诊断时也会列出 `inject_violation_reason`，
上限过小可能在发现阶段触发 `OutputLimit`，导致检查无法执行。

## 在工具调用前检查会话目录

用 `session_dir_isolation` 检查所有 `tool.before` 事件中的显式路径。
为每个会话分配独立目录。将 Host 工作目录设为该目录。
如果只用这项检查，在 `transport.argv` 中只填 `aw-provider-sec-core` 的绝对路径。
这项检查无需 CLI 或守护进程。更新部署清单后，应用以下[短策略](../configuration.md)。

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    session_dir_isolation: enforce
```

| 策略模式 | 私有配置 `session_dir.mode` | 路径越界 | Provider 出错 |
| --- | --- | --- | --- |
| `enforce` | `block` | 阻断调用 | `on_error: block` |
| `best_effort` | `observe` | 报告越界 | `on_error: report` |

该策略仅绑定 `check_session_dir`，无需会话生命周期 Hook。
配置 `session.registry_path` 后，Provider 以根实例和会话对应的活跃绑定目录为边界。
Host 工作目录超出该边界时，Provider 判定越界。
没有活跃绑定时，Provider 使用 Host 提供的 `event.cwd`。
根目录必须是可解析且已存在的绝对目录。根目录无效或注册表无法读取时，Provider 返回错误。

检查范围包括嵌套路径字段、本地 `file:` URI 和 Shell 显式路径，包括可执行文件路径和重定向目标。
Provider 以工作目录为基准解析相对路径，也接受根目录内的 `workdir`、`cwd` 或 `working_directory`。
即使目标文件尚未创建，Provider 也会解析已有的符号链接。悬空链接和 `~/file` 等主目录简写按越界处理。
Shell 设备例外包括 `/dev/null`、`/dev/stdout`、`/dev/stderr`、`/dev/zero` 和 `/dev/fd/` 下的数字描述符。

在根目录分别检查 `cat ./notes` 和 `cat ../other/notes`。
预期依次返回 `session_directory_pass` 和 `session_directory_escape`。
检查仅覆盖执行前可见的参数。Shell 展开、程序动态计算的路径和后续文件系统变化超出检查范围。
如需运行时限制，请使用 [Bash 沙箱](../../../../user-guide/zh/agent-sec-core/sandbox.md#为-aw-的-bash-调用启用沙箱)。

可同时启用 `shell_scan` 和输出脱敏。保留这些操作所需的后端参数。
要停用目录检查，从策略中删除 `session_dir_isolation`。

## 绑定 Linux 工具会话

多会话共享同一进程时，通过 `bind_session` 为每个准入会话分配非零 `u32` 槽号，供 Python/Node.js 工具载体在原生线程上发布归属。

1. 在可信父目录下创建当前用户所有、权限为 `0700` 的专用目录（Provider 与 SDK 均以该属主运行，注册表与 `.lock` 权限为 `0600`）。
2. 在 Provider 私有配置中添加 `session`：

```yaml
version: 1
mode: observe
session:
  registry_path: /run/aw-agent/sessions.json
  notify_daemon: false
```

3. 在 `session.start`（以及支持退出通告的 `session.end`）绑定 `bind_session`：

```yaml
session.start:
  enabled: true
  required: true
  steps:
    - {id: bind, provider: security, operation: bind_session, effects: [observe], on_error: report}
```

注册表合同（`aw-sec-session-registry/v1alpha2`）：
- 键由根 `identity.instance.instance_id` 与原生会话 ID 以 `\u0000` 拼接（回调 Scope 不新建行；兼容读取 `v1alpha1` 并在下次写入升级——升级或回滚前排空活跃会话）。
- 开始返回 `session_bound`（重复相同元数据幂等，元数据冲突或复用已结束 ID 返回 `session_binding_conflict`）；结束返回 `session_ended`。将原生 `session_binding_epoch`（缺省回退 `session_epoch`）记为 `session_epoch`。
- 开启 `notify_daemon: true` 后，Provider 用 `identity.session.binding_generation` 调用 V2 daemon 的 `session.bind`。新槽在确认前保持 `pending: true, active: false`。回复丢失时，即使事件显示 `coverage=checked`，也要核对绑定状态。若事件已关闭，在同一注册下新建 Task，使用原会话 ID、归属和代次重试。复用已关闭的事件会返回 `native_event_closed`。
- 详见 [ABI 头文件](../../../../../providers/agent-sec-core/include/tid_session_abi.h)与 [Python 线程归属配置](../deployment/python-sdk.md#发布原生工具线程归属)。

### 自定义 SDK 工具的线程归属

使用受信任的 Linux 应用和已确认的 `availability: required` SDK Task。
为 `session_id` 生成新的 `session_epoch`，随 `session.start` 发送并保留至 `session.end`。
在工具体采纳 `tool.before` 后调用载体。保持 Task、会话和映射可用，直至所有归属子进程退出。

若 [`ProfileSource`](../deployment/native-sdk.md#标记同步工具的执行线程) 已包装获准执行的 `call: "sync"` 工具，
请将宿主持有的 `TidCarrier` 和派发时的会话代次传给 `probe()`。Python 使用 `thread_carrier` 和
`session_epoch`，TypeScript 使用 `threadCarrier` 和 `sessionEpoch`。该工具可省略下例中手动调用载体的步骤。
请让工具返回已完成的结果。原生回退、异步目标和迭代器目标均跳过标记发布。

SDK 写入工作进程可见的进程 ID 和线程 ID。如果消费者比对宿主机 ID，请在宿主机 PID 命名空间中运行应用。
如需在其他 PID 命名空间中运行，启动器必须为每个进程实例提供独立的全零映射。
消费者必须按进程实例选择映射，并在工作进程的命名空间内比对 ID。不同工作进程或重启后的进程可能使用相同的 PID。

如果工作进程无法打开 BPF pin，受信任的启动器可以传入可写的 BPF 数组描述符（`fd`）。
启动器必须确认映射、工作进程和消费者的对应关系。SDK 通过 `/proc/self/fdinfo` 检查[数组布局](../../../../../providers/agent-sec-core/include/tid_session_abi.h)。
如果无法访问 procfs，SDK 会查询 BPF 对象信息。用户态测试时，两种 SDK 的描述符入口也接受工作进程所有、
权限为 `0600` 的 16384 字节普通文件。保持文件大小不变。文件测试仅验证发布和清理。
内核强制执行要求 BPF 消费者加载对应的会话策略。

| 映射来源 | Python | Node.js |
| --- | --- | --- |
| 启动器传入的描述符 | `TidCarrier.from_fd(fd, resolver)` | `TidCarrier.fromFd(fd, registryPath)` |
| BPF pin | `TidCarrier.from_bpf_pin(pin, resolver)` | `TidCarrier.fromBpfPin(pin, registryPath)` |
| 测试文件 | `TidCarrier.from_mmap_file(file, resolver)` | `TidCarrier.fromMmapFile(file, registryPath)` |

使用绝对路径。将 `resolver` 设为 `SessionSlotResolver(registry_path)`。
构造期间保持描述符打开。调用方拥有原描述符，可在构造成功或抛出异常后关闭它。
Node.js 在首次获准调用时打开路径。即使路径或描述符编号被复用，两种 SDK 也会使用原映射，直至调用 `carrier.close()`。
每次工具调用仍会检查会话绑定。fork 后，请用子进程自己的映射新建载体。
线程标记生效时关闭载体会报 `tid_carrier_busy`。挂起的 Python 协程可能没有活跃标记。请等待所有工作完成后再关闭载体。可以重复关闭。
关闭后再次调用会报 `tid_carrier_closed`。

**Python**（`async def` 工具使用 `await carrier.run_tool(...)`，排空后调用 `carrier.close()`）：

```python
from pathlib import Path
from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier

carrier = TidCarrier.from_bpf_pin(pin, SessionSlotResolver(registry_path))
# Inside an admitted tool
text = carrier.run_tool(task, session_id, epoch, Path(path).read_text)
```

让工具返回已完成的结果。若工具返回异步可迭代对象，Python 的 `run_tool` 会抛出 `tid_carrier_unsupported_tool` 错误。

**Node.js**。每次升级 SDK 后，在应用目录编译可选原生扩展。如果 `node_api.h` 不在 `/usr/include/node`，请设置 `NODE_INCLUDE`。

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

仅使用同步叶子回调（`spawn()` 在回调内返回子进程并在外部等待；严禁在 `runToolSync` 中返回 Promise 或调用 `fs.promises`）。

#### 在 Node.js 工作线程读取文件

使用[文件读取示例](../../../../../src/aw/sdk/typescript/examples/file-worker.mjs)让调用方保持异步。
在工作线程内连接 SDK 实例，创建载体，再调用 `await serveFileReads(instance, carrier)`。
函数返回或抛出错误时，关闭载体和实例。

该实例的会话绑定生效后，由可信宿主发送 `worker.postMessage({ sessionId, sessionEpoch, path })`。
沿用派发时的代次，指定已获准读取的小型普通文件的绝对路径。
将应用原有的目录和大小检查保留在同步回调内。
工作线程在同一线程上完成打开、检查、读取和关闭，按请求顺序返回 `{ bytes }` 或文件错误 `{ error }`。
收到回复后再发送下一项请求。发送 `null` 停止工作线程。

如果工作线程在回复前报错或退出，将待处理请求标记为失败并停用该线程。
替换线程需要独立的绑定。

## 重叠后端与 Agent 启动

使用 `--transport daemon` 时，`scan_tool_output` 在每次扫描首次发送请求前等待缺失的 socket。
默认情况下，同一次调用中对工具结果的所有扫描共用最多 200 毫秒的等待时间，且受原截止时间限制。
如果路径无法表示为 Unix socket 地址，Provider 立即返回 `daemon_transport_error`。
指定 `--wait-for-backend` 后，等待可使用全部剩余预算。

在 `transport.argv` 末尾追加 `--wait-for-backend`，允许 `agent-sec-core` 与 Agent 并行启动，同时保持受保护任务开始前的 AW 就绪要求：

```text
aw-provider-sec-core --cli ABSOLUTE_PATH --socket ABSOLUTE_PATH --wait-for-backend
```

- 仅在 `--socket` 尚未出现时等待，共享调用预算。`describe`、`validate_config`、`observe_tool`、`inject_violation_reason`、配置为 `observe` 的未映射工具、普通 Pi 文本和空 Prompt 均不等待该 socket。
- 使用 `--transport daemon` 时，只有守护进程返回 `scan_busy`，明确在扫描准入前拒绝请求，四项 PII 操作（`scan_user_input`、`scan_tool_input`、`scan_tool_output`、`check_final_tool_output`）才会重试。
  重试沿用原截止时间，跳过 socket 等待。
  连接失败、响应丢失或执行状态未知时，Provider 不会重发请求。
  使用 `--transport cli` 时，Provider 不会重试。

## 外部后台与显式健康诊断

Provider 包仅含桥接程序、schema 与模板；`agent-sec-cli`、`agent-sec-daemon` 与 `agent-sec-daemon-health` 由 [sec-core 指南](../../../../user-guide/zh/agent-sec-core/index.md)独立维护。

执行显式只读健康探测（1 秒时限、4 KiB 输出上限，不启动 daemon 也不扫描代码）：

```bash
AW_SEC_PROVIDER="$AW_EXTENSION_PREFIX/libexec/aw/providers/sec-core"
"$AW_SEC_PROVIDER/aw-provider-sec-core" --health \
  --helper "$(command -v agent-sec-daemon-health)" \
  --socket /run/agent-sec-core/daemon.sock
```

输出符合 `aw-sec-core-health/v1alpha1`（`providers/agent-sec-core/schemas/health-v1alpha1.schema.json`）；`backend: "authenticated_reachable"` 仅证明已通过 root 对端认证的后端可达（`admission` 与 `check_result` 保持 `unknown`）。

## 预热输入扫描器

接流前在启用 fast Prompt + PII 检查的目标上预热同一 daemon socket（已验证 `sec-core 1.2.0`）：

```bash
SEC_CORE_SOCKET=/run/agent-sec-core/daemon.sock
agent-sec-cli --socket "$SEC_CORE_SOCKET" --timeout-ms 10000 \
  scan-prompt warmup --mode fast
printf 'AW startup readiness\n' | \
  agent-sec-cli --socket "$SEC_CORE_SOCKET" --timeout-ms 10000 \
  scan-pii --stdin --source user_input --format json
```

确认预热退出码为 `0` 且 PII 探针返回 `"verdict": "pass"`。详见[接流前准备](../deployment/lifecycle.md#接流前准备)。

## 配置 Provider

配置代码扫描时，复制 [examples/aw.yaml](../../../../../providers/agent-sec-core/examples/aw.yaml) 为 `aw.sec-core.yaml` 并替换可执行文件与 socket 路径。
Host `match.tools`（`native:<adapter>:<name>`）匹配 `event.tool.native_name`，而 Provider `config.tools` 键匹配规范化的 `event.tool.name`：

| 模板 | 原生选择器 | Provider 映射键（`config.tools`） |
| --- | --- | --- |
| 发行模板 / Qoder CLI | `native:qoder:Bash` | `Bash` |
| 发行模板 / OpenClaw | `native:openclaw:exec` | `exec` |
| SDK 安全 / Qoder SDK | `native:qoder-sdk:Bash` | `bash` |
| SDK 安全 / QwenPaw | `native:qwenpaw:execute_shell_command` | `execute_shell_command` |

各框架的 Bash 沙箱接入范围见[为 AW 的 Bash 调用启用沙箱](../../../../user-guide/zh/agent-sec-core/sandbox.md#为-aw-的-bash-调用启用沙箱)。

### 私有 `config` 字段

| 字段 | 合同 |
| --- | --- |
| `version` | 必填：`1` |
| `mode` | 必填：`observe` 或 `block`（控制 `scan_code` 与 `check_skill`） |
| `session_dir.mode` | 可选。用 `observe` 或 `block` 单独控制 `check_session_dir`，与 `mode` 和 `pii` 相互独立。 |
| `violation_diagnostic` | 可选。设为 `true` 启用[工具失败诊断](#工具失败诊断)。 |
| `unmapped_tool` | 可选：`error`（默认 -> `tool_unmapped`）或 `observe`（-> `observe/tool_unmapped`） |
| `prompt` | 可选 `{mode: observe\|block, scan_mode: fast}`，用于 `scan_prompt` |
| `pii` | 可选 `{input_mode: observe\|block, output_mode: observe\|mask\|replace_result}` |
| `pii.min_severity` | 可选。默认值 `warn` 处理 `warn` 和 `deny` 两档风险。设为 `deny` 时仅由 `deny` 触发处置。 |
| `pii.output_exempt_tools`, `pii.output_exempt_url_hosts` | 可选的精确工具名和可信主机列表。参见[保留签名下载链接](#保留签名下载链接)。 |
| `skill` | 可选布尔值（默认 `false`），启用 `check_skill` |
| `bash_sandbox` | 匹配步骤 `match.tools` 的精确 Shell 选择器，用于 `sandbox_bash_approval` 与 `sandbox_bash` |
| `bash_sandbox_approval` | 可选布尔值（默认 `false`）；设为 `true` 时启用 `sandbox_bash_approval`，并让 `sandbox_bash` 消费其一次性批准。须同时配置 `bash_sandbox`；省略时 `sandbox_bash` 采用单步模式 |
| `tools` | 最多 128 个规范化 `event.tool.name`（配置 `skill`/`prompt`/`pii`/`session`/`session_dir`/`violation_diagnostic`/`bash_sandbox` 时可省略） |
| `tools.<name>.language` | `bash` 或 `python` |
| `tools.<name>.input_pointer` | 指向 `event.tool.input` 中字符串的 JSON Pointer（`""` 表示根、`/command`、`/items/0`） |

### 操作与结果

| 操作 | 事件 | 结果 |
| --- | --- | --- |
| `sandbox_bash_approval` | `tool.before` | 须配置 `bash_sandbox_approval: true`；PDP 要求审批时返回 `ask`（命令、目录与权限摘要；超出范围且准入 `block` 时返回 `block`），否则返回空效果以继续链 |
| `sandbox_bash` | `tool.before` | 默认单步模式：只求值一次并固定一个决定，`allow`/`modify` 返回 `replace_input`，`step_up` 安全失败。配置 `bash_sandbox_approval: true` 时消费 confirm 步骤的一次性批准并返回 `replace_input`（超出范围且准入 `block` 时返回 `block`） |
| `check_session_dir` | `tool.before` | 通过时观察并返回 `session_directory_pass`。越界时返回 `session_directory_escape`，按 `session_dir.mode` 观察或阻断。 |
| `inject_violation_reason` | `tool.after` | 工具明确失败且有近期拒绝证据时，通过 `replace_result` 追加提示。无法安全改写时返回 `observe`。 |
| `scan_code` | `tool.before` | `pass` -> `observe/code_pass`；`warn`/`deny` 按 `mode` 返回 `observe/code_risk` 或 `block/code_risk`（使用 `--mode regex`，不执行代码） |
| `check_skill` | `tool.before`、`input.submit` | `pass` -> `observe/skill_pass`；不可信状态按 `mode` 观察或阻断 |
| `observe_tool` | `tool.after` | `observe/tool_observed`（不访问后端） |

已映射工具缺少输入或非字符串时一律返回 `invalid_tool_input`（即使 `mode: observe` 或 `unmapped_tool: observe`）。CLI 调用的 stdout 上限通常为 `1 MiB`，其中 `sandbox prepare-shell` 上限为 `32 KiB`，PII 脱敏上限为 `4 MiB`。stderr 上限为 `64 KiB`，调用预算上限为 `60 s`。

### Bash 审批展示

请同步升级 sec-core Provider、CLI 和 daemon。仅当宿主能在 confirm 和 wrap 两步之间保留同一会话、
原生调用 ID 和完整工具输入时，才启用两步模式。每次重试必须使用新调用 ID，即使原决定已经过期。
daemon 会拒绝仍在等待的重复申请。原决定释放后，仅凭输入摘要无法区分两次输入相同的调用。
即使只修改工具超时参数，恢复也会失败，原决定仍然有效。将 `approval_timeout_ms` 设为小于 300000
的值并丢弃迟到答复。AW 在审批步骤终止调用后，Provider 不会再收到请求。

处理 [Pi Bash 单次审批](../agents/pi.md#内建-bash-单次审批)时，`onApprovalRequested` 界面须展示
会话、原生调用 ID、工作目录和未经改写的
`request.toolCall.rawInputJson`，并同时展示 **`request.reason` 和
`request.toolCall.requestedPermissions`**。策略处理后的命令可能与原始输入不同。
审批正文展示最终解析出的可执行文件路径、完整参数列表（含 `argv[0]`）和工作目录（`cwd`），
以及权限列表无法容纳的文件权限条目。列表最多 32 项，每项最多 512 个字符。
仅获准进入私有 `cwd` 时，进程无权读取宿主目录本身，只能看到另行授权的宿主子路径。

允许用户选择 `allow_once` 前，须完整展示正文（最多 4096 个字符）和每项权限。
若界面无法完整展示或收到中止信号，应取消审批。

策略说明可以为空。若 CLI 回包缺少审批正文或网络模式等必要信息，Provider 返回
`incomplete_shell_approval`，不会发出 `ask`。两步都要配置 `on_error: block`。
待审批名额上限和到期回收规则见 [Bash 沙箱指南](../../../../user-guide/zh/agent-sec-core/sandbox.md#为-aw-的-bash-调用启用沙箱)。

## 用户提交检查

参考 [aw.sdk-security.yaml](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)（Qoder SDK / QwenPaw）或 [aw.claude-submission.yaml](../../../../../src/aw/crates/aw-service/examples/aw.claude-submission.yaml)（Claude SDK，见[提交前检查用户文本](../agents/claude-sdk.md#提交前检查用户文本)）：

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

- `scan_prompt`：仅支持 fast L1 规则（拒绝 `standard`/`strict`/ML/`multi_turn`），全空白文本跳过后端，返回 `prompt_pass` 或 `prompt_risk`。
- `scan_user_input`：经 `scan-pii --stdin --source user_input`（或 `action.pii_scan`）扫描全文，返回 `pii_pass` 或 `pii_risk`（不替换用户文本）。
- 仅限普通 resident 模式（`--reloadable` 拒绝 `input.submit`）；每项检查只保留 AW 或原生其一，避免重复扫描。

## 工具 PII 策略

### 选择输出能力

使用 [`aw/v1alpha2` 短策略](../configuration.md) 时，在 `providers.sec-core` 下选择输出能力。
例如，设置 `shell_output_mask: enforce` 可对已映射的 Shell 工具结果脱敏。
其余工具（包括映射范围外的 MCP 工具）跳过此项检查。
如需对所有工具的结果脱敏，请使用 `tool_output_mask`。若同时启用这两项能力，AW 会检查 Shell 工具的结果两次。
如果部署绑定中的清单缺少所选能力，请更新部署绑定。

| 仅 Shell 工具 | 全部工具 | 处置方式 | 最低严重度 |
| --- | --- | --- | --- |
| `shell_output_observe` | `tool_output_observe` | 报告风险，保留原始结果 | `warn` |
| `shell_output_mask` | `tool_output_mask` | 遮盖命中片段 | `warn` |
| `shell_output_withhold` | `tool_output_withhold` | 用提示语替换整个文本槽 | `warn` |
| `shell_secret_mask` | `tool_secret_mask` | 遮盖命中片段 | `deny` |

仅观察时使用 `best_effort`。若脱敏或扣留检查失败时必须扣留结果，请使用 `enforce`。
使用 `best_effort` 时，若发生可恢复的故障，AW 会保留该步骤收到的结果，其中可能包含未脱敏的文本。
如需在执行前检查命令，还可启用 `shell_scan`。

要在同一目标上先脱敏再压缩，请在 `providers` 下将 `sec-core` 写在 `tokenless` 前面。
将 `sec-core.tool_output_mask` 设为 `enforce`，将 `tokenless.tool_output_compression` 设为 `best_effort`。
检查 `aw config show` 的输出，确认 `tool.after` 中的 `scan_tool_output` 位于 `post_tool` 之前。
若脱敏失败，AW 会跳过压缩。若压缩 Provider 发生可恢复的故障，AW 会保留脱敏结果。

### 保留签名下载链接

使用 `aw/v1alpha1` 时，编辑 [aw.tool-pii.yaml](../../../../../providers/agent-sec-core/examples/aw.tool-pii.yaml) 中的 `spec.providers.security.config`。
在输出步骤保留 `on_error: withhold_result`。若只需保留下载链接，单独使用 `output_exempt_url_hosts`。只列出下载服务可信的主机。

```yaml
pii:
  input_mode: block
  output_mode: mask
  output_exempt_url_hosts: [downloads.example.com]
```

例如，`scan_tool_output` 可以完整保留 `https://downloads.example.com/file?token=Synthetic_1234567`，同时遮盖同一行中的其他密钥。若复查仍发现风险，Provider 会扣留整个文本槽。
Provider 在扫描时仅替换查询参数名。扫描器仍检查参数值、路径及周围文本。
主机列表适用于此步骤中的所有工具。Provider 不验证签名或文本来源。

- 使用精确的小写 ASCII DNS 名称，至少包含两段，总长最多 253 个字符。每段可使用 1 至 63 个字母、数字或位于段内的连字符。最后一段以字母开头。
- 使用独立的 `https://host/path?key=value`，以 ASCII 空白字符、双引号或文本边界分隔。使用全角空格（U+3000）或不换行空格（U+00A0）分隔时，链接按常规扫描处理。
- 只用一个参数，参数名可为 `token`、`access_token` 或 `sig`。路径和非空参数值可使用 ASCII 字母、数字和 `-._~`。路径还可使用 `/`。
- 其他形式按常规扫描，包括带用户凭据、端口、片段或额外参数的链接。待扫描文本已有 `?~` 时，Provider 跳过参数名替换，按常规扫描处理。脱敏改变带标记的链接或标记序列时，Provider 返回 `unsupported_pii_result`。

仅当工具的**全部输出**都可信时，才在 `pii` 下设置 `output_exempt_tools: [mcp__files__link]`。
Provider 先检查 `event.tool.name`，再检查主机列表。工具名区分大小写，完全匹配时，Provider 跳过整次输出扫描，返回 `observe` 和原因码 `pii_tool_exempt`。
即使主机也匹配，此步骤仍原样保留整个结果，包括链接旁的密钥。
每个名称最多使用 256 个 ASCII 字符，至少包含一个字母或数字。其余字符限于 `_.:-`。

每个列表最多包含 128 项，默认为空。删除两个列表即可恢复常规输出扫描。
这两个列表仅作用于 `scan_tool_output`。输入和最终输出检查仍然生效。使用 `replace_result` 时，其他命中达到配置阈值就会扣留整个文本槽。

### 设置 PII 阈值

在 `aw/v1alpha1` 中，`config.pii.min_severity` 适用于用户输入、工具输入、工具输出和最终输出检查。
例如，设置 `pii: {input_mode: block, output_mode: mask, min_severity: deny}` 后，仅命中 `warn` 时返回 `pii_pass` 并放行。
严重度由后端规则决定。省略 `min_severity` 可恢复默认阈值。

在 `mask` 模式下，命中 `deny` 时，V2 后端会遮盖全部命中片段，包括仅触发 `warn` 的片段。
如果获准文本槽包含整个 JSON 结果，其他字段中的邮箱地址也会一并遮盖。
如果脱敏改写了 `stderr` 等保留字段，即使该字段仅触发 `warn`，Provider 也会返回 `unsupported_pii_result`，不提供替换文本。
即使只有解码后的文本触发 `deny`，单路径和双路径也都遵循这一规则。

使用 `shell_secret_mask` 或 `tool_secret_mask` 时，`best_effort` 会报告此错误，保留含凭据的原始结果。
如需阻止原文交付，请在支持扣留结果的入口使用 `enforce`。
在 `aw/v1alpha1` 中，请为输出步骤设置 `on_error: withhold_result`，以获得相同的保护。

参考 [aw.tool-pii.yaml](../../../../../providers/agent-sec-core/examples/aw.tool-pii.yaml)（输入用 `scan_tool_input` + `on_error: block`，输出用 `scan_tool_output` + `on_error: withhold_result`）。

- 结构化参数与结果在共享预算内同时按 JSON 和逐个解码字符串/键扫描。
- `pii.output_mode: mask` 要求 V2 后端每次扫描返回一致的非空 `summary.ruleset_id`（缺失返回 `missing_ruleset_id`，变更返回 `ruleset_changed`）；V1 后端仍支持 `observe` 与 `replace_result`。
- 命中风险时清空获准文本槽（支持双 `text_paths`）并扫描保留元数据与 stderr；槽外存在风险时返回 `unsupported_pii_result`。
- `replace_result` 替换为 `Sensitive data detected by AW; content withheld.`；`mask` 在确认整段 JSON 脱敏局限于槽内且重建结果通过复扫后采纳局部脱敏文本（仅槽内有风险但脱敏不可用时回退到固定扣留提示）。
- JSON 转义或字段上下文可能改变匹配边界。只要整段 JSON 的脱敏结果（包括由解码槽 `deny` 触发、但整段 JSON 仅命中 `warn` 的脱敏结果）与槽位脱敏不一致，Provider 就会核对其中 V2 命中的类型和字符范围是否均由解码槽覆盖。命中记录不完整或存在解码槽未覆盖的命中时，Provider 会扣留整个槽，并在解码后的字段上下文中复扫脱敏文本。
- 按预期脱敏大小调大 `max_output_bytes`（如 `65536`–`524288`）。AW 接管工具阶段后，移除原生重复的 PreToolUse/PostToolUse PII 注册。

## 工具失败诊断

Linux 上的 [aw.violations.yaml 示例](../../../../../providers/agent-sec-core/examples/aw.violations.yaml)
只启用 `inject_violation_reason`，无需 `agent-sec-cli`、策略管理权限或 PII 配置。

1. 按[尚未发布的 V2 进程诊断 RPC 说明](../../../../user-guide/zh/agent-sec-core/policy-cli.md#查询进程文件拒绝事件未发布的-v2-功能)
   用 `--diagnostic-uid` 授权 Provider 的有效 UID。共享该 UID 和 socket 访问权限的
   Agent 或工具也可以跨 UID 直查原始原因。
2. 将 `aw.violations.yaml` 复制到工作目录，在 `transport.argv` 中填写 Provider
   绝对路径及与扫描共用的 daemon `--socket`。原先的诊断 socket 配置改为
   `violation_diagnostic: true`。仅向受信 Provider 授予 `include_process_identity: true`，
   此选项只传递进程引用，不授予 socket 访问权限。
   AW、Agent 和 SecCore 需要相同的 PID 视图，Agent 和 Provider 还要共享挂载和根目录视图。
3. 在 `tool.after` 步骤中保留 `observe` 和 `replace_result`。省略 `match.tools`
   可覆盖所有工具，无需配置 `config.tools` 映射。确认 `PATH` 中有 `qwenpaw`，
   并[初始化 QwenPaw 和配置模型](../agents/qwenpaw.md#启动-qwenpaw)。
   将下方示例路径替换为该已初始化目录的绝对路径。配置校验不会检查这项启动条件。

   ```bash
   aw config validate --config aw.violations.yaml
   export QWENPAW_WORKING_DIR=/absolute/qwenpaw-home
   aw run --config aw.violations.yaml --agent app -- --host 127.0.0.1 --port 8096
   ```

**查询条件**取决于 AW 上报的状态。只有 `event.tool.result_projection.status` 为
`error` 时，Provider 才会核验托管进程代际和 root 服务端，发送
`violations.query` 与 Agent PID，最多等待 250 毫秒。缺少可信身份或投影，
或投影为 `denied`、`interrupted`、`success` 时不查询。
OpenClaw 可将原生 `denied`、`cancelled` 或单独的非零退出码投影为 `error`。
QwenPaw 在工具执行前拒绝调用也可能上报 `error`。

**证据范围**限于当前 SecCore 返回的最近 5 秒内同一进程树的精确文件读取、写入、
删除拒绝，允许 `resource: null`。其他类型的工具也可触发查询，诊断端点不返回
网络拦截。查询没有调用 ID，也不匹配目标路径或工具动作，并发或先前调用均可能
产生这些事件，无法据此认定本次失败原因。

**启用前请确认结果的可见范围。** 即使 `resource: null`，模型和用户也可能看到
SecCore 返回的 `reason` 中的原始路径或内部信息。按响应顺序最多列出三条不同的
非空原因（每条最多 160 个 UTF-8 字节），均不可用时只提示近期发生过拒绝。

**改写条件**在查询后单独检查。Provider 仅向可核对的非空投影正文（最多 16 KiB）追加 `[AgentSecCore]` 提示。
若有两个 `text_paths`，两处内容均须与投影一致。Provider 只返回一次文本替换，
由 AW 和适配器保留其支持的状态、调用 ID 与退出信息。无访问权限、证据缺失或
异常、响应截断或超时时保留原结果。

注入操作不扫描或脱敏。要扫描合并结果，可在注入之后单独配置 `scan_tool_output`。

## 加载前校验 Skill

设置 `config.skill: true` 与 `mode: block`，并配置 `check_skill`（`effects: [observe, block]`、`on_error: block`）：
- `tool.before`：匹配 `native:qoder-sdk:Skill`、`native:qwenpaw:Skill`、`native:agentscope:Skill` 与 `native:hermes:skill_view`。
- `input.submit`：仅限 Pi（`event_adapters: {"input.submit": ["pi"]}`；核验 `manifestHash`、`.skill-meta/latest.json` 与捕获的 `SKILL.md` 摘要；普通文本双 `null` 返回 `observe/skill_not_requested`）。见 [Pi Skill 输入](../agents/pi.md#校验-skill-输入)。

| Ledger 状态 | 原因码 | `mode: block` |
| --- | --- | --- |
| `pass` | `skill_pass` | 允许原生加载 |
| `none` | `skill_unsigned` | 阻断 |
| `drifted` | `skill_drifted` | 阻断 |
| `warn`、`deny` | `skill_warn`、`skill_deny` | 阻断 |
| `tampered` | `skill_tampered` | 阻断 |
| `error`、非法输出、传输/超时 | Provider 错误 | 按 `on_error` 处置 |

各 Adapter 解析规则：
- **Qoder SDK `1.0.56` / Worker `1.1.78`**：在 `settingSources` 启用的目录中校验唯一本地对象（检查前刷新缓存，拒绝同名或大小写冲突、本地 Workflow JS 脚本、插件/内置 Skill，以及尝试过 `Read` 后的项目源 Skill 检查——需新建 Query 或使用 `settingSources: ["user"]`）。
- **QwenPaw `2.2.2.post1` / AgentScope `2.0.6`**：复用原生 `SkillViewer` 解析器并为本次调用固定 `SKILL.md`（原版加载器跳过 BOM 资产）。
- **Hermes 本地 chat**：使用原生 `_locate_skill`，校验规范目录并固定原始 `SKILL.md`（仅支持目录主 manifest；单文件/`file_path`/插件报解析错误）。

## Trace 关联

桥接通过 `--trace-context` JSON 传递原生 ID（`agent_name` 为 Adapter ID），从 `event.native` 提取 `trace_id`、`session_id`、`run_id`、`call_id`、`tool_call_id`（兼容 snake_case/camelCase；OpenClaw 读 `native.event` -> `native.context`；Hermes 读 `native` -> `native.extra`；Qoder/Claude 优先 `tool_use_id`；Pi/QwenPaw/AgentScope 用 `native.tool_call.id`）。字符串去首尾空白并截断至 `256` Unicode 字符（`...[truncated]`）。详见 [trace_context.rs](../../../../../providers/agent-sec-core/src/trace_context.rs)。

## 本地验证候选效果

在 `src/aw` 将 `aw.sec-core.yaml` 设为 `mode: block` 后运行：

```bash
./target/debug/examples/host aw.sec-core.yaml tool.before Bash '{"command":"echo safe"}'
./target/debug/examples/host aw.sec-core.yaml tool.before Bash '{"command":"rm -rf /"}'
./target/debug/examples/host aw.sec-core.yaml tool.after Bash '{"command":"echo safe"}'
```

确认合成结果依次为 `code_pass`、`block/code_risk` 与 `tool_observed`（`adoption: not_tested`，不执行真实命令）。停用时从 `aw.yaml` 移除该 Provider 及相关步骤即可。
