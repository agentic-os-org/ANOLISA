# OpenClaw

[English](../../../en/aw/agents/openclaw.md)

从 `src/aw` 运行源码示例；先按[接入教程](../integration.md)构建 AW。

经构建核验的 2026.9.6 Gateway 在固定策略下支持内嵌客户端直接压缩的 `compact.before`。AW 在客户端首次选出非空历史或轮次前缀后、调用摘要扩展前通知观察者。思考级别降级和备用模型重试沿用同一次请求，只通知一次。同一会话中的独立压缩请求各有独立标识。手动请求标为 `manual`。预算、溢出和超时恢复触发的请求标为 `automatic`，并在有原始运行标识时将其写入 `turn_id`。手动请求、缺少运行标识或触发原因未知（`unknown`）时省略 `turn_id`。

客户端在事件预算内等待观察者返回。该入口只发送元数据。空选段、服务端压缩、原生 CLI 后端和动态重载策略不在覆盖范围内。Gateway 较早的 `before_compaction` 通知无法确认已选出待压缩历史。

## 用户提交

经构建核验的 OpenClaw 2026.9.6 前台 Gateway 支持通过布尔 Hook 或 Provider 配置 `input.submit`。AW 在模型派发前读取 `before_agent_run` 中由用户触发的提示文本，用原生会话 ID 和 run ID 关联请求。备用模型用原文或原生固定重试前缀加原文重试时沿用该次决定。其他文本变化阻断重试。定时任务和心跳不会触发用户输入检查。阻断时 Gateway 向调用方返回原生错误。私有配置只向 AW 插件授予读取会话的权限，插件仅转发提示文本和身份。检查范围限该回调的文本，历史、系统提示、附件及其他入口不在范围内。reloadable 模式拒绝此事件。

## 启动 OpenClaw

单独安装 OpenClaw，已验证基线为 2026.9.6。其他版本接入时，AW 记录已安装版本，
要求原生插件完成注册并收到 Gateway 就绪回执。示例使用 `argv: [openclaw, gateway, run]`，必要时
改为可执行文件的绝对路径。显式传入已有原生 JSON 配置和已存在的绝对 state 目录。
AW 生成私有配置 overlay，保留该目录中的认证和会话；发现 Gateway 所有权冲突时
拒绝启动，不接管正在运行的实例。
AW 对受管 Gateway 禁用 Node 编译缓存，避免启动器重启子进程改变就绪 PID；
自定义包装器必须 exec Gateway。

每个 AW 步骤注册为一个原生插件 handler。OpenClaw 按原生优先级串行执行 before，
并发执行 after；其他插件的优先级保留。事件预算范围为 1..12,000 ms。被阻断的尝试
也可能带错误产生 after，因此 after 不代表执行成功。当前覆盖新 Gateway 内的 Agent
工具执行，operator `tools.invoke` 不属于完整前后接线入口。原生 Gateway startup
回调完成后才报告 Hook 已就绪，该状态与 AW 服务可连接分开判断。

```bash
target/debug/aw run --config crates/aw-service/examples/aw.openclaw.yaml --agent openclaw \
  --native-settings /absolute/openclaw.json --native-state-dir /absolute/openclaw-state
```

[OpenClaw 中性示例](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.openclaw.yaml)
在工具前后执行命令，不安装安全策略。受支持的适配器可复用同一份
`aw-provider/v1alpha2` 策略配置；原生 Hook 的输出格式与事件覆盖仍按框架分别说明。

## 工具结果替换

AW 通过 OpenClaw 的工具结果中间件应用 `tool.after` 替换，可替换整个字符串或单个文本块的正文。
对 `exec`（含别名 `bash`），当 `details.aggregated` 与 `content[0].text` 的字符串完全相同时，
AW 同步更新两处文本。两者不同时，AW 保留 `details.aggregated`，Provider 仍会检查该字段。
两处文本同步替换已在 OpenClaw 2026.9.6、Node 24.16.0 的前台 Gateway 上验证。

## 工具结果最终检查

当前开发实现对 OpenClaw 2026.9.5、2026.9.6、2026.9.7 精确构建提供实验性的 `security.violation` 观察与阻断，验证环境为 Node 24.16.0。使用受管前台 Gateway，显式将主模型 Provider 配置为 `openai-completions`，不配置模型 fallback，策略采用 `on_error: block`。启动器仅在配置最终事件时装配私有 preload，第三方安装文件保持完整。

stream resolver 同样经过指纹校验与插桩，只允许原生
`boundary-aware:openai-completions` 策略；Provider stream 覆盖和自定义会话
stream 在发送前被拒绝。缺少原生工具身份的 `bashExecution`、自定义消息、分支
及压缩摘要在转换前停止投影。会话结束或请求取消会终止活动回调、跳过后续 step，
并显式关闭未完成的最终事件。

最终检查读取结果 middleware、上下文转换及 payload Hook 之后的序列化文本；2026.9.7 还等待原生请求编码。策略拒绝、异常、超时或身份不符会暂扣工具文本，其他请求字段变化会停止模型请求。已经完成的工具副作用保留。未知构建、其他模型 API、reloadable、多模态、嵌套及后台交付不在此能力范围内。部署前针对实际安装包运行[原生验收夹具](../../../../../src/aw/docs/design/zh/js-final-gate-compatibility.md)。移除最终事件并重启受管 Gateway 可恢复普通 Hook 行为。

## 准备原生启动并更新策略

OpenClaw 2026.9.6 的前台 Gateway 可以在专用目录安装一次启动桥接，随后在专用终端中设置启动环境，并重启一次 Gateway。Node 版本需要满足所安装 OpenClaw 的运行要求。`aw.yaml` 中的 Gateway 参数应与原生命令一致。

```bash
aw instance setup --config /absolute/aw.yaml --agent openclaw \
  --directory /absolute/aw-openclaw-startup \
  --native-settings /absolute/openclaw.json \
  --native-state-dir /absolute/openclaw-state > openclaw-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("openclaw-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
export NODE_OPTIONS="$(python3 -c 'import json; print(json.load(open("openclaw-startup.json"))["environment"]["NODE_OPTIONS"])')"
openclaw gateway run
```

预加载模块在原生启动前准备绑定，插件在 `gateway_start` 确认就绪。私有配置覆盖层仅向 AW 插件授予会话 Hook 访问权，用于登记原生请求的占用状态。桥接保留会话、请求标识和策略元数据，不导出该生命周期 Hook 收到的会话正文。用户的原生配置保持完整。

在另一个终端中，使用同一份配置更新空闲实例：

```bash
aw update --config /absolute/aw.yaml --agent openclaw
```

从 `before_agent_run` 到工具回调完成且 `agent_end` 成功，同一请求固定使用一个策略版本。两个工具事件都支持在请求之间增删步骤，初始策略也可以为空。缺失完成回调、原生取消、活动请求标识重复或无法确认清理时，实例持续占用更新门禁，需要重启该 Gateway 后恢复管理。未获请求准入的工具调用会被阻断。原生 `tools.invoke` 仍不属于这个受管入口。

桥接保留已完成的请求标识，用于拒绝延迟回调和标识复用。每个 binding 最多接纳 4,096 个不同请求，包含活动和已完成请求。达到上限后阻断新请求；继续使用前需重启 Gateway，建立新的 binding。

稳定桥接顺序执行前置步骤，并发执行普通后置观察步骤；含结果替换时，在之前的观察步骤完成后执行最终替换步骤。被拒绝工具的原生完成回调仍会留下审计。事件预算上限为 12,000 ms。

退出 Gateway 和专用终端后，可删除 `setup` 输出中列出的启动文件。下一次原生启动使用原配置。已经运行的 Gateway 需要重启后才能使用这些准备结果。

## Gateway exec 单次审批

应用自持 OpenClaw 2026.9.6 前台 Gateway 时，可以选择
`openclaw-exec-approvals`。Provider 在原生 `exec` 的 `tool.before` 返回
`ask` 即可发起审批。已验证环境为 Linux、Node 24.16.0、固定版本的 npm
安装、原生 OpenAI Completions 模型传输和 Gateway 本地执行。应用安装版本匹配的
`@anolisa/aw-sdk` 与 `@anolisa/aw-sdk-openclaw`。模型参数支持
`command`，以及可选的 `workdir`、`timeoutSeconds`。

1. 使用 `aw service serve --config /absolute/aw.yaml` 启动 AW Service。
   为 Service 设置绝对路径的 endpoint 或状态目录。启用 `tool.before`，
   设置 `match.tools: ["native:openclaw:exec"]` 和 `approval_timeout_ms`。
   Provider 操作须声明 `ask` effect，各步骤使用 `on_error: block`。
2. 在应用目录运行下列命令，取出插件绝对路径并写入原生配置的
   `plugins.load.paths`。在 `plugins.allow` 中加入 `aw-native-hooks`
   并启用对应 entry。每个 Gateway 只加载一份该 ID 的插件。

   ```sh
   node --input-type=module -e 'import {openClawApprovalPluginDirectory as dir} from "@anolisa/aw-sdk-openclaw"; console.log(dir)'
   ```

3. 创建应用预加载文件，例如 `approval-app.mjs`。应用实现
   `showApprovalDialog`，展示会话、工具名、原生调用 ID、绝对执行目录和
   `request.toolCall.rawInputJson` 原文，根据用户选择返回 `allow_once`、
   `reject_once` 或 `cancelled`。收到取消信号时关闭弹窗。

   ```js
   import { installOpenClawExecApprovals } from "@anolisa/aw-sdk-openclaw";
   import { showApprovalDialog } from "./approval-ui.mjs";

   await installOpenClawExecApprovals({
     configFile: "/absolute/aw.yaml",
     onApprovalRequested: showApprovalDialog,
   });
   ```

4. 在加载 OpenClaw 前安装预加载文件。`aw.yaml` 的 Agent 命令使用相同的
   Node、原生入口和 Gateway 参数。

   ```sh
   OPENCLAW_NO_RESPAWN=1 NODE_DISABLE_COMPILE_CACHE=1 \
     node --import /absolute/approval-app.mjs /absolute/node_modules/openclaw/openclaw.mjs gateway run
   ```

展示前，Gateway 将原生调用对象与模型输入原文、实际工作目录绑定。构建指纹
不符、目录无法确认或 JavaScript 解析造成数值失真时，Gateway 终止调用。
原生 Hook 和工具 finalizer 完成后，执行器再次核对参数与目录，单次消费允许
决定。直接启动和宿主审批后的启动都将目录身份传到实际创建子进程的一端。
Linux 启动器或通过 IPC 接收请求的 spawn broker 打开目录、核对路径、设备号和 inode，
再通过 procfs 中的目录描述符设置子进程工作目录。需要额外 service-child relay 的
Gateway 模式会拒绝该调用。
插件否决、`requireApproval` 和宿主 exec 策略仍各自生效。AW 放行后，
原生 `exec.approval.resolve` 返回 `deny` 仍阻止执行。原生审批 RPC
携带命令或展示摘要，缺少模型工具参数原文；此入口不声明 `permission.request`，
`post_permission` 为 `false`。

常规 Gateway、operator 的 `tools.invoke` 和无人值守的 `aw run` 均无此审批
入口。停用时，先停止 Gateway，移除审批预加载和对应插件配置，再按原配置启动。
