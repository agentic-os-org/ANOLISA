# Policy CLI 使用指南

[English](../../en/agent-sec-core/policy-cli.md)

使用 `agent-sec-cli` 经 `asc-daemon` 管理带 revision 的 Policy Template 和不可变的
Scope 分配。Scope 保存所选 Policy revision 的完整内容；daemon 发现匹配的进程实例，
自动创建 Binding 并协调下发。Binding 仅支持查询。

这些命令由 V2 CLI 提供，已发布的 Python CLI 尚未包含。Policy、Scope 和 Binding 状态保存在 SQLite 中，daemon 重启后恢复；
Scope 受理不代表保护已生效。CLI 和 daemon 需一起升级：Scope update、Scope revision
参数和手动 Binding mutation 已移除。

## 连接 daemon

使用部署管理员提供的绝对 socket 路径。以下示例假设 `SOCKET` 已设置为该路径，
且当前用户已获得策略管理权限。未授权用户会收到 `permission_denied`；CLI 不负责
启动 daemon 或授予权限。

```bash
agent-sec-cli --socket "$SOCKET" policy list
```

## Lua-LSM 文件后端

正式包中的 daemon 遇到 `AGENT_SEC_FILE_BACKEND=lua-lsm` 会拒绝启动。
只有启用了 `lua-lsm-testing` feature 的 Linux 测试构建接受此设置，供新建文件 Binding 使用。
Lua-LSM 只接受 Cedar 策略。默认仍为 `agentsight`，已有部署保留原 route。该后端需要兼容的 Lua-LSM 内核、
初始 user namespace 中实际生效的 `CAP_MAC_ADMIN` 和可写的 securityfs，
旧版 inode 标签模板的 Translator/Client 直连内核用例已在 Alibaba Cloud Linux 4 上通过。随后在同机执行的
完整 daemon 测试在卸载模块时触发 Lua-LSM 已知内核问题。负责人正在回移修复，
修复版本和 systemd 部署待验证。切回正式包前，先用测试 daemon 清理 Lua-LSM Scope 并确认
模块已卸载。操作步骤见[后端说明](../../../../src/agent-sec-core/v2/crates/asc-lua-lsm/README_zh.md)。

Lua-LSM 在每次操作时匹配路径，也能保护下发后才创建的文件。已有硬链接不影响下发；通过保护范围外的硬链接名称访问，暂时不在防护保证内。

如果目标或受保护目录树内的子挂载位于 overlayfs，下发返回 `LUA_LSM_OVERLAYFS_UNSUPPORTED`；
位于 Btrfs 时返回 `LUA_LSM_BTRFS_UNSUPPORTED`。空目录也会检查。目标尚不存在时，按最近已存在的祖先判断挂载类型。

需要保护全部后代时，应在首次下发期间保持进程树稳定。如果一个尚未打标的后代在被客户端发现前
就被重新托管到树外，即使 Binding 进入 `Ready`，该后代仍可能不受保护。
首次下发未完成时，重试会卸载该模块并按根进程当前的进程树重新部署，已离开这棵树的后代会失去该模块的保护。

daemon 停止时 Lua 模块继续运行。发现根进程退出或管理员删除 Scope 时，daemon 会调度
Binding 清理。模块卸载后，仍存活的后代失去这条 Binding 的保护。同一 boot 内重启 daemon
会保留 Ready Binding。对禁写的文件，使用 rename 原子替换其内容也会被拒绝。
恢复时应同时保留 Client 状态目录和 Policy 数据库。切换默认后端不会迁移已有部署。
下发读保护时拒绝已有文件映射，写保护拒绝已有共享可写映射。已测系统调用、
语义差异和剩余验收项见后端说明的覆盖对照表。

## 内置凭据注入（未发布的 V2）

`agent-sec-cli inject-credential` 为随包 GitHub Cedar 模板合并 fake 生成、Policy 创建和
Scope 分配；原有分步命令保持不变。这是源码树中的新增功能，不是已发布的 Gateway
安装方式，要求匹配的 V2 CLI/daemon 和已安装的 gateway 资产。

```bash
sudo agent-sec-cli inject-credential --builtin github \
  --real-token-file /root/github.token \
  --owner agentuser --cmdline-arg /usr/local/bin/my-agent
```

以 root 执行，选择非 root Agent owner（`--owner` 或 `--owner-uid`），再用
`--cmdline-arg`、`--executable`、`--process-name` 三选一精确命中 Agent。
脚本型 Agent 使用完整命令路径，不选择共用解释器。real 文件必须私有且由 root 或 owner
所有，所有父目录必须可信且 group/other 不可写；同时确保 Agent 无法读取 real。
root 所有的随包模板不会被修改，也不会编入 CLI。

JSON 返回 ID、`fakeTokenFile`、网关状态和撤销命令，不输出 Token 值。
本次运行使用非默认 daemon socket 时，返回的撤销、恢复和后续命令都带同一 `--socket`。
并发的第二次运行会立即以锁冲突失败且不创建任何记录，待前一次结束后重试。
生成的 fake 默认放在 owner 的 `.config/agent-sec/gateway/`，可用 `--output-dir` 另选 owner 可写目录；
`--fake-token-file` 则使用现有私有 fake。原 real 文件不变，成功登记后删除暂存副本；
登记失败保留 root-only 恢复文件，按错误信息提供的人工恢复和清理命令处理。
保留交付的 fake 供 Agent 启动，自行配置 `GH_TOKEN`/`GITHUB_TOKEN`，不会生成 `agent.env`。

命令不启用网关。另行运行 `sudo agent-sec-cli gateway enable`，通过
`agent-sec-cli gateway ca` 获取共享 CA，并配置 Agent 的 TLS 信任。
Binding 受理不等于流量保护生效。`--wait-seconds N` 等待已有匹配进程达到 READY；
超时仍输出结果并以 1 退出。`--dry-run` 只读取模板，不读 Token、不连接 daemon。
撤销时执行返回的 Scope 删除命令，等待清理后再删除 Policy。
ready 条件、响应改写限制及部分失败恢复见
[网关契约](../../../../src/agent-sec-core/docs/design/V2_SECRET_GATEWAY_DESIGN_zh.md#22-scope-准备与发现)。

## Policy 数据库位置

未设置非空 `AGENT_SEC_DATA_DIR` 时，daemon 检查两处 Policy 数据库：
A 为 `/var/log/agent-sec/policy-state.db`，B 为
`/var/lib/agent-sec/policy/policy-state.db`。A 的目录安全时选择 A，
仅在 A 的祖先不安全且 B 的目录安全时选择 B。这兼容 Ubuntu `/var/log` 等组可写祖先，
不修改系统目录权限。仅 Policy 存储可回退，安全事件和可观测存储路径保持原状。

创建任何文件前，daemon 检查两处是否已有数据库：

- 两处都有数据库时拒绝启动，不自动选择或合并。
- 目录检查的选址会绕过另一处已有数据库时拒绝启动，包括使用 B 后 A 又恢复安全的情况。
- 其余情况打开所选位置的已有数据库或初始化新库。坏库、未知 schema、锁占用和 I/O 错误
  不会触发换库。

祖先检查通过后，daemon 会先把自己拥有的已有叶目录权限修复为 `0700`，再完成选址。
例如 `/var/log/agent-sec` 为 `0755` 时修复并继续使用 A；`/var/log` 为 `0775` 时才允许回退 B。
不修改祖先目录权限。叶目录属主错误或权限修复失败均报错，不作为回退理由。

目录诊断包含失败路径、实际 UID/GID/mode 和权限要求；冲突诊断列出两处数据库路径，
要求恢复原目录配置或显式执行离线迁移。不自动移动、删除或重建已有状态。
路径不可读取或仅剩 SQLite sidecar 均报错，不能当成数据库不存在。

在 daemon 环境中显式设置非空 `AGENT_SEC_DATA_DIR` 时，使用该固定数据目录，
不参与默认 A/B 发现或回退。数据目录必须由 daemon UID 拥有且为 `0700`，
数据库及辅助文件为 `0600`。祖先必须归 root 或 daemon UID 所有且不可组写或其他用户写，
root 所有的 sticky 目录除外。路径中的目录不能是 symlink。
显式路径没有回退候选，但主库缺失而 `-wal`/`-shm` 存在时同样在初始化前拒绝启动，
不会用新库覆盖中断写入仅存的 sidecar。

## 关联本地日志

V2 使用原生 OpenTelemetry 关联本地请求日志。`--trace-context` 保留原有扁平 Agent
metadata 输入，应放在命令名及其它选项的非选项值之前。可选的 `--otel-context` 接收
version 1 JSON carrier，包含 `traceparent`、`tracestate`、`baggage` 可选字段。
两者同时提供时，显式扁平 Agent 字段优先。

```bash
RUST_LOG=info agent-sec-cli --trace-context '{"session_id":"session-123","agent_name":"openclaw"}' \
  --otel-context '{"version":1,"traceparent":"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}' \
  --socket "$SOCKET" policy list
```

`RUST_LOG=info` 开启 stderr 上的有界 JSON 关联诊断；daemon 需要单独设置其进程环境。
默认 warn 不产生这些记录。背压下允许丢诊断；命令结果、错误及退出码保持原有语义。
当前不提供公开 OTLP exporter 或导出/采样/batch 配置；`OTEL_*` 设置不能开启导出或
改变固定的本地采样策略。`--otel-context` 是入站上下文，不是导出目标。
CLI 要求支持 carrier 的新 daemon，应先升级 daemon。

## Intent：从任务生成待审候选

`agent-sec-cli intent propose` 将任务转换为可组合的待审 Cedar policy，供人工
核对精确路径、目录子树、动作和条件。目前仅输出候选策略，不写入策略管理记录、不绑定执行
进程，也不下发执行。人工审阅后可将候选 Cedar 原文保存为文件，按下文示例使用
`policy create --file` 提交；Policy 准入仍会校验源码和 schema。

LLM 只接收任务文本和统一 `seccore.cedarschema`，直接返回
`{"policy":"...","unresolved":[]}`。Rust 检查草稿的绝对路径表达式，并执行官方 Cedar Strict 校验。
模型返回的 JSON 格式或字段无效，或 Cedar 存在可修正的校验错误时，在原截止时间内重试一次。混用两类 principal 头部时要求模型修正。按整份策略检查 PDP 文件权限投影和 AgentSight 文件保护转换。执行端的兼容性问题随候选报告；会扩大权限的确认规则保留原始草稿并返回待澄清。
命令启动前由 PDP 处理联网确认，sandbox 将普通网络许可投影为进程级网络模式。逐连接审批要求记入 `unresolved`。
`asc.intent.draft.v1` 草稿保存原始响应及任务来源。校验通过或 `unresolved` 为空均不证明
理解正确或完整；未解决要求由模型自报。任务候选会格式化 Cedar，并按语句顺序分配
`@id("1")`、`@id("2")` 等编号。JSON 输出中的模型草稿保留原文。
CLI 使用内嵌 schema 从草稿重建预期产物，
同时复核版本、来源、TTL 和哈希。CLI 与 daemon 须同步升级。
意图生成提示词位于
[`policy-generation.md`](../../../../src/agent-sec-core/v2/crates/asc-intent/prompts/policy-generation.md)，
随二进制嵌入，版本为 `cedar-policy@3`。生成的策略使用 `seccore.system` schema revision `3`。
带任务行引用的规则在数字 ID 前引用原文，发布候选前仍须人工核对。

任务启动许可通过 `resource.program` 匹配调用路径，可以再用解析后的路径缩小范围。
意图模块会拆分合并的写入和删除禁令，并去掉已有同范围禁令覆盖的读权限排除条件。
草稿有待澄清项时，在原截止时间内再检查一次。仍有歧义时，发布候选策略前需要人工核对。

管理员须在 daemon 启动环境中设置 `ASC_INTENT_ENABLED=true` 与 `DASHSCOPE_API_KEY`，
配置变更重启后生效。保留 `deepseek-v4.1-flash` 为默认模型，它响应较快，无需显式设置
`ASC_INTENT_MODEL`；实际延迟随机型、任务和服务而变化。Intent 不绑定 DeepSeek，
可通过 `ASC_INTENT_MODEL` 选择其它可用模型，例如 `qwen-plus`，不必修改响应协议或
Cedar 检查。默认 API base 为 `https://dashscope.aliyuncs.com/compatible-mode/v1`。
`ASC_INTENT_BASE_URL` 可切换其它 OpenAI-compatible HTTPS 服务；虽然变量沿用历史名称，
`DASHSCOPE_API_KEY` 此时应配置为所选服务的 API key。服务须接受 JSON chat-completions
请求参数，并在输出预算和期限内返回完整 policy/unresolved 响应。

`ASC_INTENT_THINKING` 接受 `disabled`（默认，发送 DashScope 扩展
`enable_thinking: false`）或 `provider`（省略该扩展）。服务不支持此扩展时应使用
`provider`。例如，在 daemon 启动环境中选择其它模型：

```bash
export ASC_INTENT_MODEL=qwen-plus
export ASC_INTENT_THINKING=provider
```

配置无效或模型响应不合法时返回不可用，不影响其它 daemon 功能。
自动选择模型和本地模型回退尚未实现；后续计划评估本地小模型以降低云端调用费用。

此功能只把任务正文发送给云模型，可能产生费用。
生成候选时不访问任务中提到的路径，也不读取这些文件。
任务中的绝对路径和敏感文本会发送，请先检查任务内容。

### 按明确的操作编写任务

1. **一行一个保护对象。** 每个文件或目录树各写一行。
2. **禁令点名操作。** 按需写「读取文件内容（`file.read`）」「修改文件内容（`write`）」或「删除（`delete`）」。
3. **写清目录的写入范围。** 写入许可覆盖整个目录树时，注明「目录本身及各层后代」。
4. **逐条命令审批。** 写「每条申请该权限的命令，在启动前确认一次」。
5. **路径采用统一基准。** 使用绝对路径，或为所有相对路径声明同一个基准目录。

以下几行供编写 `task.txt` 时参考，可按实际任务取用。

```text
基准：相对路径均以 /srv/work 为准。
启动：允许用 /bin/bash 启动命令。
允许读：允许读取 /usr/bin/ 和 /srv/work/ 两个目录本身及各层后代的文件内容。
允许写：允许写入 out/ 目录本身及各层后代。
保护：out/baseline.txt 只禁止修改文件内容（write）和删除（delete）。
审批：每条申请写入 out/release/ 目录本身或其后代的命令，在启动前确认一次。
```

```bash
agent-sec-cli intent propose \
  --task "$(cat task.txt)" \
  --agent-type cosh \
  --format cedar > task.cedar
```

发布前查看 `unresolved` 和执行端兼容性提示，并对照任务核对路径、操作和审批目标。

### 指定下发目标并发布候选

意图生成以自动下发为默认用法。文件保护有两种发布流程。

| 下发方式 | Cedar 主体 | 发布步骤 |
| --- | --- | --- |
| 自动下发 | `principal is SecCore::Subject`，并带精确的 `agentType` 条件 | `policy create`，由 daemon 根据已配置的 Agent 类别匹配目标进程 |
| 手动下发 | 裸 `principal`，条件中不含主体谓词 | `policy create`，再用 `scope create` 指定目标进程 |

`intent propose --task` 生成 `principal is SecCore::Subject` 规则。要自动下发受支持的文件保护规则，
必须传入已配置的 Agent 类别，例如 `--agent-type cosh`（别名 `--agent cosh`），CLI 会为每条任务规则添加对应的 `principal.agentType` 条件。
只生成候选或供 Sandbox 按请求求值时，可以省略该参数。省略后生成的 Subject 规则没有自动下发目标。

要一并导出 Gateway 凭据替换规则，以 root 运行 `intent propose`，同时传入
`--include-policy FILE`、`--agent-type` 和 `--format cedar`。
`FILE` 是管理员事先准备的本地 Cedar 文件，须由 root 所有、位于受信目录，且只包含一条与所选 Agent 类型匹配的规则。
业务需求和命令级联网审批继续写在 `task.txt`。

模型按任务中声明的基准解析相对路径，并用规范绝对路径表达目标。目标可以是稍后才创建的文件。
缺少相对路径基准或无法确定目标的要求写入 `unresolved`。请把路径和保护要求写在任务正文里。
用 `--socket` 或 `AGENT_SEC_DAEMON_SOCKET` 可覆盖 daemon 端点。

### Policy 和安全边界

- 只使用统一 schema：`file.read`、`file.write`、`file.exec`、`process.spawn`、`network.use`。
  修改请求通过 `WriteOperation` 区分 `write/create/delete/rename/setattr`；禁删不等于不可变。
  `file.read` 表示内容读取，不等于仅列目录名或读取元数据。
- 候选包含通过校验的任务规则。动态命令 Hook 自动生成只读启动基线。若有其他依赖，
  可通过 `AGENT_SEC_COSH_SANDBOX_RUNTIME_PERMISSIONS` 指定追加 Cedar 预设的绝对路径。
- 路径使用 `resource.path`、`context.input.program/cwd`，不使用 File UID。
  前端接受规范绝对字符串的 `==`/`!=`，或仅在目录末尾含 `/*` 通配符的 `like`。
  动态或非规范路径、未绑定模板、模型自报 Subject/File 身份及未知注解均被拒绝。任务 permit 可带 `@id` 和请求人工确认的 `@advice`，后者须含 `escalate` 和非空消息。
  路径属性只能从上述接收者直接读取，`{r: resource}.r.path` 这类 record 投影会被拒绝；
  与资源类型不匹配的 action 也会校验失败，与 Policy admission 保持一致。
- 提示词要求将无法表达的必要身份、条件、审批或义务保留于 `unresolved`，不能改成
  无条件 permit。工具调用不能替换为程序启动，裸程序名不能通过 PATH 猜测。
  这是模型指令，不是确定性的完整性或冲突检查。
- 条件可直接使用 schema 的 `program`、`cwd`、带索引的 `args` 与 `arg_count`，以及可选
  `mode/ownerUid/ownerGid`；可选字段须先用 `has` 判断。参数 index 0 对应 `argv[1]`，不含 `argv[0]`。
- Cedar 无匹配 permit 默认 Deny，forbid 优先。要为目录新增写入权限，请明确许可范围。
  如果希望即使其他策略授权也拦截范围外写入，请明确要求对应路径的 forbid。
  同时写明该禁令适用的操作和条件。
- 模型不为纯禁止要求补充 permit；程序不自动添加敏感路径黑名单、程序或网络禁令。
  请结合任务核对实际 Cedar；Strict 和模型自报 `unresolved` 均不证明每项要求已经落实。

### 查看结果

默认的 `--format text` 展示原任务和 `unresolved`，再按最终 Cedar 的语句逐条列出动作、
适用条件和确认提示。遇到无法准确转述的条件，直接显示该条 Cedar 原文。
核对文字之后列出完整 Cedar 和有效期；同一份核对文字也包含在 JSON 的 `candidate.notes` 中。`--format cedar` 输出待审 Cedar，注释中附未解决要求、逐项覆盖情况，以及适用的审批条件和兼容性提示；
仅当 stdout 是终端时转义 Cedar 中的控制字符。重定向或管道输出包含应用主体条件后的 Cedar。
`--format json` 输出完整结果，原始模型文本保留在草稿中。
空草稿不授予任何权限。可在 `HUMAN GATE` 中核对要求审批的路径及整网访问，在 `COVERAGE` 中核对哪些执行端可以承接每项规则。任何模式都不会读取键盘输入，也不发起审批。
默认通信预算为 45 秒；模型调用最多 30 秒，调大 `--timeout-ms` 不会延长模型预算。
`--ttl` 为 `1..=1800` 秒，默认 `1800`，从 daemon 收到请求时计时，不自动续期。

模型 JSON 响应最多 16 KiB；`unresolved` 最多 128 项，每项非空且最多
4096 字节。最终 Cedar 最多 1024 条策略、256 KiB；完整结果
最多 512 KiB。任一预算超限均整项失败，不截断输出。

`unresolved` 非空时随候选一并展示，没有可继续确认的动作。
任务需要澄清时，text 和 JSON 格式输出草稿和原因，退出码为 `0`。
Cedar 格式将原因写入 stderr，stdout 为空，退出码为 `2`。Ctrl-C 退出 `130`。

请求使用 `asc.intent.request.v1`，候选使用 `asc.intent.candidate.v1`，恒为
`status: "CANDIDATE"` / `authorization_required: true`。候选保留 `draft`（原始 `policy`、
`unresolved` 和任务来源）、TTL、哈希和 `notes`。
`artifact` 包含 `language`、`text` 和必填 `schema_sha256`。版本不匹配直接失败；已有候选须用
匹配版本的 CLI 和 daemon 重新生成。

`candidate_hash` 覆盖除自身外的完整候选，但不是签名或审批凭据。CLI 还从草稿重建最终产物，
即使重算哈希也能发现模型输出被替换。官方 Strict 仅证明 schema 一致性，
不证明任务完整性、可信身份或真实文件操作已被拦截。

| Intent 结果 | 退出码 |
|-------------|--------|
| `candidate`（`unresolved` 不论是否为空） | `0` |
| `needs_clarification`（草稿和原因，无候选） | `0` |
| 输入、传输、配置、模型或 Cedar 校验错误 | `1` |
| 收到时候选已过期 | `2` |
| 被中断（Ctrl-C） | `130` |

退出码只说明命令是否跑完，不说明任务能否表达；后一点看 `outcome` 和 `reasons`。

TTL 与可信进程身份由任务策略之外的机制提供。可信审批、具体进程绑定与到期撤销仍须由后段实现。执行端还须规范化路径、
处理符号链接/硬链接和命名空间，分别裁决 rename 的源与目标，并保证参数索引和
`arg_count` 一致、属性值有效。本命令不证明这些条件
已经实现，因此不能声称 `rm` 已被拦截。

### 单次命令候选（hook 集成）

`agent-sec-cli intent propose-command --command "<命令文本>" [--cwd <目录>]` 面向
hook 集成：只发送 hook 已有的 `command` 与 `cwd`，返回该条命令的未审批 Cedar。
输入是任意可执行命令行，不只 shell 内建：`python3 train.py`、`node app.js` 与
`rm -rf build` 同等处理，差别只在命令本身。
入口只有 `PreToolUse` 中带命令行文本的 shell 类工具：cosh-ng 的
`run_shell_command`/`shell`（`cosh-extension.json` 中 `sandbox-guard` 的 matcher
`^(run_shell_command|shell)$`）、Qoder 与 Codex 的 `Bash`、Qwen Code 的
`run_shell_command`；Python 脚本没有独立的工具入口，也经它提交。payload 提供
`tool_input.command`；cosh-ng 另提供 `tool_name` 与会话 `cwd`，未提供 `cwd` 的宿主
需显式传 `--cwd`。

对于通过 PATH 查找的外部程序，候选按程序名申请 `process.spawn`，例如
`cat a.txt` 中的 `cat`，并同时申请相应的文件或网络权限。可执行文件路径取决于运行时的
PATH，路径未知时在 `caveats` 中标记 `file.exec` 缺口。

简单的 `cat src/*.txt > out/all.txt` 和 `tar -czf out/a.tgz -C src .` 由 intent 在本地解析。
Bash 在执行时展开通配符。候选申请读取源目录，以及写入 cat 的目标文件或 tar 的输出目录。
如果归档输出目录是工作目录或其上级目录，只申请写入归档文件。
tar 的本地规则识别 `-C DIR` 或 `--directory DIR` 之后的 `.`。对于 `README.md` 等具名输入，
单凭命令无法确定文件类型，交由模型生成候选。PDP 按已发布的 PAP 策略核准申请。

对于使用字面目标路径的简单 `rm`、`rmdir` 和 `unlink` 命令，Intent 在本地解析命令，
申请每个目标父目录的写权限。PDP 按已发布的 PAP 策略核准申请范围。

以 cosh-ng 为例，该 hook 点目前能拿到的字段里，只有 `command` 与 `cwd` 会进入候选：

| 字段 | 用途 |
|------|------|
| `tool_input.command` | 命令文本，唯一的策略来源；不含 argv、环境变量或 `PATH` 解析结果 |
| `cwd` | 解释相对路径并解析为规范绝对路径，不是授权范围 |
| `tool_name` | 识别 shell 类工具，不写入候选 |
| `session_id`、`run_id`、`tool_use_id` | 会话与调用关联，供日志和审计使用 |
| `hook_event_name`、`timestamp`、`transcript_path`、`skill_context` | 协议字段；cosh-ng 的 `transcript_path` 仅为占位 |

payload 没有 argv、进程环境、`PATH` 解析结果、真实可执行文件绝对路径、重定向目标和网络
端点，所以候选只能表达命令字面量能确定的部分。需要这些信息时必须修改 hook 实现（在 hook
内解析命令行、读取环境或解析链接后传入新字段）；本接口不做补齐，CLI 也不在本地推断。

其它 `PreToolUse` 调用不适用：`Read`/`Write`/`Edit`/`Grep`/`Glob`/`Skill`/`Task`/MCP
等传入的是结构化参数，没有命令行，需要“工具参数 → 请求权限”的单独映射，本接口未提供，
后续会提供；用户输入、工具执行后、会话结束等 hook 点也没有命令文本。
若同一链路上在前的 hook 已改写 `tool_input.command`（例如 sandbox 包装），
应传入改写前的原始命令。
`--cwd` 默认为 CLI 进程的当前工作目录，并解析为规范绝对路径；它只用于解释相对路径，
不是授权范围。命令不会被执行，也不读取文件正文。

```bash
agent-sec-cli intent propose-command \
  --command 'read -r line < report.csv' \
  --cwd /work
```

因为调用方解析该输出，默认格式为 JSON：
`{"outcome":"candidate","policy":"Cedar 文本","caveats":["..."]}` 或
`{"outcome":"needs_clarification","reasons":["..."]}`。`caveats` 是不阻断候选的
已知缺口，例如 PATH 未解析或脚本内部行为未知，审批时必须一并查看；没有缺口时为空数组。
`--format text` 把候选按 read/write/exec/spawn/network 分组列出路径，未出现的类别显示
`none`，并在末尾单列 `Not covered by this candidate`；策略含无法摘要的条件时回退为原始
Cedar。`--format cedar` 把 `caveats` 写成 `// Not covered:` 注释；澄清时只输出注释，
不会把 permit 误当成结果。
当必要的文件目标依赖 shell 参数展开时，例如 `printf x > "$TARGET"` 或
`rm -rf "$DIR"`，请提供字面目标路径。此时返回 `needs_clarification` 和原因，不输出
部分策略。没有文件、进程、网络动作的命令（如无重定向的 `pwd` 或 `echo`）可生成空候选。
空候选不授予权限，保留 `caveats`。CLI 在渲染前重新执行一次 Cedar 校验。
两种结果退出码均为 `0`；daemon 会拒绝的输入在本地退出 `2`，不发出请求。

`--format cedar` 输出未审批候选原文，审批与执行不在本子命令范围内。候选只含命令自身需求，
program、cwd 与 loader 路径不在其中，需执行侧显式补齐；CLI 不做隐式补齐。PDP 将请求限制在
PAP 管理的 Cedar 策略授权范围内：`effective = 请求 ∩ PAP 策略授权`，匹配的 forbid 优先。

本路径不读取或改写 base policy，不在本地计算 `effective`，也不执行命令。

## Intent init：从显式规则本地生成 Cedar

`agent-sec-cli intent init` 在本机把显式的允许/拒绝规则编译为经过校验的
Cedar。无需 daemon、模型或网络，不向机外发送任何内容，也不读取规则中列出的路径。
与 `intent propose` 一样，它只输出未批准的预览：不写入策略管理记录、不绑定进程，
也不下发执行。

```bash
# 拒绝全部网络使用
agent-sec-cli intent init --deny-network

# 读取 data 目录树，只允许写其 out 子树，禁止网络
agent-sec-cli intent init \
  --allow-read '/data/**' \
  --allow-write '/data/out/**' \
  --deny-network

# 读取仅限一个解释器，并排除 secrets 子树
agent-sec-cli intent init \
  --allow-read '/srv/app/**' \
  --deny-read '/srv/app/secrets/**' \
  --program /usr/bin/python3
```

在 shell 中请给子树路径加引号，避免 `*` 被 shell 通配展开，确保原样传给 CLI。

规则也可以来自 JSON spec 文件（`-` 表示 stdin），与规则 flags 互斥：

```bash
agent-sec-cli intent init --spec-file spec.json --format json
```

```json
{
  "allow_read": ["/srv/app/**"],
  "deny_read": ["/srv/app/secrets/**"],
  "programs": ["/usr/bin/python3"],
  "deny_network": true
}
```

spec 格式为 `asc.intent.spec.v1`；省略字段默认为空或 false，未知字段会被拒绝。
等价的 flags 为 `--allow-read`、`--allow-write`、`--allow-exec`、`--deny-read`、
`--deny-write`、`--deny-exec`（均可重复），`--allow-network` / `--deny-network`
（互斥）以及 `--program`（可重复）。

### 规则语义

- 路径必须是规范绝对路径字面量；末尾 `/*` 或 `/**` 表示目录自身及所有后代，两种写法等价。
  例如 `/data/secrets/**` 包含 `/data/secrets`，但不包含 `/data/secrets-backup`。
  `/*` 和 `/**` 包含 `/` 及所有绝对路径。其它通配符、相对路径、`..` 和反斜杠均被拒绝。
- 拒绝规则渲染为 `forbid`，优先于 `permit`。Cedar 无匹配 permit 时默认拒绝，
  因此只含允许规则的 spec 已默认阻止未列出的一切；只含拒绝规则的 spec 在该默认
  之上追加显式禁令。
- `--program` 把 read/write 规则限定到列出的请求程序（精确路径）。它不影响
  `file.exec` 规则：schema 不记录执行的请求程序，执行的目标可执行文件本身就是
  规则的 resource 路径。只有 programs 而无文件规则的 spec 会被拒绝。
- 网络控制是整网开关（`SecCore::Network::"all"` 上的 `network.use`）；
  schema 没有 endpoint 粒度。
- 渲染是确定性的：规则按固定动作顺序输出并去重，相同 spec 产生逐字节一致的输出。
  结果通过与模型路径相同的官方 Strict 校验。

### 输出与错误

`--format cedar`（默认）输出 Cedar，首行为
`// LOCAL: generated by intent init; not approved, not effective.`。
`--format json` 输出 `asc.intent.init.v1`，包含规范化后的 `spec`、已校验的
`policy` 文本和 `schema_sha256`。路径和程序名中若含控制字符、Unicode 双向控制字符
（包括 U+202E 和 U+2066–U+2069）或 Unicode 行/段分隔符，两种格式均在输出前拒绝。
合法输入在终端和管道中输出一致，并保留 Cedar 模板的正常换行；错误消息会转义非法输入。

空规则集是错误，而不是空的默认全拒策略。网络开关矛盾、非法路径或程序、
超过 1024 条规则、大于 256 KiB 的 spec 文件都会在输出前被拒绝。输入与校验错误
退出码 `1`，错误消息指明出错的输入；参数冲突退出码 `2`；成功退出码 `0`。
任何一次运行都不会安装、记录或请求审批，输出也不能被描述为已拦截实际操作。

## 管理 Policy

准备 JSON 模板文件，例如 `policy.json`：

```json
{
  "specVersion": "0.1",
  "rules": [
    {
      "effect": "block",
      "category": "file",
      "action": "write",
      "target": {"type": "file", "path": "/workspace/important/**"},
      "where": {"operation": {"eq": "delete"}},
      "because": "Protect important files from deletion"
    }
  ]
}
```

PolicyTemplate 是可被多个 Scope 按 ID/revision 选用的可复用策略。`rules` 表达动作、
带类型的目标、决策、条件和可选理由。当前资源格式为 `{"type":"file","path":"..."}`，
每条规则一个路径。合法的文件 read/write/exec 规则、逻辑条件、历史条件以及
block/allow/require_confirmation 决策均可保存；Network 和 AgentHook 的目标格式尚未定义，
目前不能保存。

对于 SecCore 原生 JSON，AgentSight Translator 只支持不带历史条件的 block + file/write + operation=delete 规则。
任意规则不支持，整个 Binding 失败，例如返回有界错误码 `RULE_1_UNSUPPORTED_EFFECT`，
不发送受支持的规则子集。目标 DSL 不支持转义语法，because 包含引号、反斜杠或控制字符时
转换失败，普通 Unicode 文本保持原样；省略理由时使用 Translator 默认值。
策略创建成功不代表目标 PEP（策略执行点）支持这些规则。

生成的 DSL 表达禁止删除；真实内核是否仅阻止删除仍需单独验证，当前 ActPlane 的
unlink/write 共用底层操作映射。旧 kind JSON 和包含该格式的开发期数据库不提供迁移，
也不自动重建；已有部署应先用兼容的旧二进制完成清理，再安排新库。

```bash
agent-sec-cli --socket "$SOCKET" policy create --name "protect files" --language json --file policy.json
agent-sec-cli --socket "$SOCKET" policy get --policy-id "$POLICY_ID" --revision 1
agent-sec-cli --socket "$SOCKET" policy list --limit 100 --offset 0
agent-sec-cli --socket "$SOCKET" policy update --policy-id "$POLICY_ID" --name "protect files v2" --language json --file policy-v2.json
agent-sec-cli --socket "$SOCKET" policy delete --policy-id "$POLICY_ID" --revision 2
```

`--language` 决定 `--file` 的读取方式：`cedar`（缺省）读取 Cedar 原文，`json` 读取原生模板
或 JSON 源码封装。

**兼容性变更（Breaking change）**：除非传入 `--language json`，`policy create`、
`policy update` 现在都把 `--file` 当作 Cedar 原文读取。未加该参数而传入 JSON 文件的脚本
会被 daemon 以 `invalid_argument` 拒绝，Policy 不会变化；加上 `--language json` 即可保持原有行为。

ID 和 revision 使用成功命令返回的值。这些是参考示例，并非顺序执行脚本；应在目标
Policy revision 仍为 current 时创建 Scope。create/update 均要求名称和完整模板，
不是部分更新。名称或模板变化才增加 revision，相同内容不增版。只保留 current 完整
记录；get/delete 要求精确的当前 revision，旧版本返回 `not_found`。文件相对路径按
CLI 工作目录解析。

手工 Scope 和 Binding 保留创建时选定的快照。撤销手工分配应删除 Scope。已删除的已知
Policy ID 保留 revision 计数器；update 可按下一 revision 重建内容，未知 ID 不可 update。

## Cedar Policy 源码

同一组 `policy create`、`policy update` 命令可直接读取 Cedar 文件。将以下示例保存为
`cedar-policy.cedar`：

```cedar
forbid(principal, action == SecCore::Action::"file.write", resource)
when {
    context.input.operation == SecCore::WriteOperation::"delete" &&
    resource.path == "/workspace/important"
};
```

```bash
agent-sec-cli --socket "$SOCKET" policy create --name "Cedar protection" --file cedar-policy.cedar
agent-sec-cli --socket "$SOCKET" policy get --policy-id "$POLICY_ID" --revision 1
agent-sec-cli --socket "$SOCKET" policy update --policy-id "$POLICY_ID" --name "Cedar protection v2" --file cedar-policy-v2.cedar
```

Cedar 文件使用 UTF-8 编码，默认采用唯一的 `seccore.system` revision 3。
显式指定 `--schema-revision 3` 的效果相同。`policy get --revision` 中的数字是该策略的内容修订号。
`policy default` 输出内置 Cedar 原文，`policy default --json` 输出带 schema 引用的 JSON。

PAP 按每条语句的主体条件决定部署位置。

| 语句 | 生效范围 |
|---|---|
| 文件规则使用裸 `principal`，条件中也没有主体谓词 | 用 `scope create` 将该规则固定到选定进程。 |
| ActPlane 支持的文件规则包含 `principal has agentType && principal.agentType == "qoder"` | 自动绑定匹配的 Qoder 进程。可再用精确的 `ownerUid` 限定范围。Sandbox 收到请求时按原始条件求值。 |
| HTTP 凭据授权 | 自动下发要求同一条授权写明精确 Agent 类别和非 root UID。裸授权需创建手工 Scope 并指定非 root UID。 |
| `process.spawn` 或整网权限 `network.use` | 由 Sandbox 按请求求值。 |

如果一条裸主体语句既能匹配文件动作，又能匹配 `process.spawn` 或 `network.use`，请限定主体，
或拆成动作明确的多条语句。PAP 在创建和更新 Policy 时逐条检查，单独保存的语句也适用。

文件 `forbid` 语句可以带非空的 `@id("label")`。标签保留在源策略中，不影响文件保护。

一份混合策略可以产生自动 Scope，也可以将其中的裸规则手工绑定。
即使 `action` 使用通配，限定到 `SecCore::HttpEndpoint` 的 HTTP 规则也归入 Gateway 视图。
手工文件 Binding 可以独立下发文件规则。Scope 包含凭据授权时，Gateway 会检查完整的网络视图，
包括限定主体的 HTTP 规则。每个 ActPlane enforcer 同时只能有一条生效的 Binding，手工和自动绑定共用这个限额。

目标进程条件相同的自动文件策略共用一个 Scope。daemon 按 Policy ID 独立检查文件规则。
某个版本编译失败时，该策略之前已通过检查的版本会继续生效。同一 Scope 中的其他策略仍可下发、
更新或撤回。即使另一条策略在 `policy get` 中报告编译失败，删除文件策略仍会撤回它的 Binding。

一个自动文件 Scope 最多容纳 32 个 Policy。新增策略会使 Scope 超限时，可以在这些策略的
`policy get` 结果中看到容量错误。此时删除已生效的策略仍会撤回它的 Binding，其他已生效策略
继续执行。剩余候选策略都能放入该 Scope 后，daemon 会自动下发等待中的策略。

需要对所有 Sandbox 请求生效的通用文件规则写作 `principal is SecCore::Subject`。
Sandbox 请求通过 `context.agent.agentType` 提供已知的 Agent 类别，省略进程 UID。

**升级与回滚。** 停止旧 daemon 后备份 Policy 数据库。启动新版时，当前 Policy 及 Scope、Binding
中的策略快照在同一事务中迁移。已绑定的内容修订号与进程归属继续保留。改写后的当前策略获得新内容修订号，
迁移记录保留原文。直接访问旧属性 `principal.agent_type` 的表达式改用 `principal.agentType`；
原先对所有 Sandbox 主体生效的文件规则补上显式主体。旧手工策略中已指定 Agent 的文件规则也可自动下发。
当前 schema 包含 revision 1 中没有的 HTTP 动作，升级时请按当前 schema 核对通配规则的范围。
退役原手工绑定前，先核对 Scope、Binding 和实际执行回执。降级时恢复升级前备份。

提交升级前，daemon 会统计所有当前 Cedar Policy 的条数，以及转换后序列化数据的总大小。
超过 4096 条或合计超过 16 MiB 时，daemon 启动失败，升级事务回滚。
用旧版本打开原数据库。条数超限时删除策略，大小超限时删除策略或缩短策略内容，再重试升级。

**Cosh-NG 升级。** 内置的 `cosh` 映射现在匹配 RPM 安装的交互入口进程 `cosh`。
自动文件策略和符合条件的已有 Gateway 凭据授权都覆盖该进程树，包括交互 Shell。
Linux raw 安装的交互前端进程名为 `cosh-shell`，`cosh --headless` 运行时的进程名为 `cosh-core`。
这两种入口都需要显式配置选择器才能自动下发。

如果要为两个后端保留原先仅覆盖 Agent 后端的范围，请在升级 daemon 前，将以下条目合并到
root 拥有的 `/etc/agent-sec/agent-types.json` 中。

```json
{"cosh": {"processName": "cosh-core"}}
```

如果要覆盖整个 Linux raw 交互会话，将 `processName` 设为 `cosh-shell`。
`cosh` 条目中的一个选择器同时用于 ActPlane 和 Gateway。重启 daemon 后，用 `binding list`
和 `binding get` 核对实际根 PID 和 `READY` 状态。对于文件策略，在测试文件上验证预期行为。
如果使用 Gateway 凭据授权，用 `gateway status` 确认正在服务的 Scope。

要自动下发到 Qoder，由管理员在 root 拥有的 `/etc/agent-sec/agent-types.json` 中配置本机实际安装的入口，并重启 daemon。例如，Qoder 的可执行文件安装在 `/opt/qoder/bin/qoder` 时，可以这样配置。

```json
{"qoder": {"executable": "/opt/qoder/bin/qoder"}}
```

每项使用一种匹配条件，可选精确进程名 `processName`、绝对可执行路径 `executable`
或绝对路径参数 `cmdlineArg`。进程名和命令行参数用于发现进程，同 UID 的其他进程也可能
匹配。凭据工作负载若需要和其他用户进程隔离，请使用独立的非 root UID。类别尚未配置
时，可先保存 Policy，查询分配原因后再补上映射。文件缺失时使用内置映射。
文件格式错误或无法读取时，自动下发暂停，新启动的根进程无法获得自动文件 Binding，自动凭据路由保持
停用。修复文件后重启 daemon。手工 Scope 和 Sandbox 请求仍可用。

`policy get` 有自动分配结果时会返回 `automaticDiagnostics`，按策略修订列出规划状态、
原因和可用的 `scopeId`。用 Scope ID 查询 Binding，可以查看每个进程的实际安装结果。
进程发现无法验证主体条件时，诊断会标出相应语句和后端。更新凭据策略后，
用 `gateway status` 核对正在服务的修订。候选准入被拒时，旧修订仍可能提供凭据服务。
需要在候选失败期间撤销授权时，删除它的来源 Policy，再到 Gateway 确认撤销结果。

JSON 源码封装在文件内指定 schema，使用 `--language json` 导入：

```json
{
  "language": "cedar",
  "content": {
    "schema": {"schemaId": "seccore.system", "revision": 3},
    "text": "forbid(principal, action == SecCore::Action::\"file.write\", resource) when { context.input.operation == SecCore::WriteOperation::\"delete\" && resource.path == \"/workspace/important\" };"
  }
}
```

```bash
agent-sec-cli --socket "$SOCKET" policy create --name "Cedar protection" --language json --file cedar-policy.json
```

Get/list 返回保存的原文及精确 schema 引用。语法、schema 或公共子集校验失败时返回
`invalid_argument`，不修改已保存的策略内容及 revision。未知 schema revision 直接拒绝，
不回退到其他版本。原生模板继续使用原有形状。

策略通过 `file.*` 和 `network.*` 动作描述文件和网络要求。网络动作涵盖整体网络权限和
HTTP 请求，凭据注入只是其中一项能力。当前混合部署支持独立文件防护 `forbid` 规则与
HTTP 凭据注入 `permit` 规则。凭据管理要求
root。降级到不支持混合策略的版本前，先删除混合 Scope 并确认清理完成，再删除对应
混合 Policy 记录，恢复旧策略及分配。

策略创建成功不代表目标 PEP 支持该策略。当前 PEP Translator 支持限制删除、普通写入和文件禁读的
Cedar `forbid` 子集。`file.read` 的精确文件目标要求 AgentSight 报告 `file_read_protection`，
目录树目标要求 `directory_tree_read_protection`。参见 [AgentSight 禁读边界](../agentsight/integrations.md#禁止读取目录树)。
使用 AgentSight 文件后端时，`policy get` 的 `automaticDiagnostics` 会列出自动部署中跳过的每条文件 `permit`，
包括源语句 ID 和原因 `UNSUPPORTED_EFFECT`。如果一份策略的文件规则全是 `permit`，
它不会创建自动 ActPlane Scope 或 Binding。混合策略中受支持的文件 `forbid` 仍可部署。
如果被跳过的 `permit` 适用于 Binding 的整个进程范围，`binding get` 会在
`status.deployments[].translate.state` 显示 `PARTIAL`，并在 `translate.skipped` 列出这些语句。
Scope 覆盖所有 UID 时，可在 `policy get` 中查询限定了 UID 的跳过项。
手工 Binding 的文件视图只有 `permit` 时，AgentSight 会拒绝该计划。选中的文件视图包含不支持的禁令时，计划也会被拒绝。

Policy 更新或删除后，已有手工 Scope/Binding 快照仍保留原
Policy revision 和 schema。源码可重新加载为内存 PST，SQLite 不保存 AST/PST。
升级前请备份数据库。回滚到无法读取已保存的 Cedar 修订或自动快照中 `skipped` 字段的旧版 daemon 时，恢复与该版本匹配的备份。
深层嵌套源码导致 SDK 栈溢出的已知限制仍未解决，应使用管理员审阅的策略，避免不可信生成输入。

Sandbox 运行时授权复用同一组 Cedar Policy。OS 授权 PDP 支持 Agent 主体、`process.spawn` 及 permit 上约定的 advice。
授权默认启用，无独立权限上限配置。决定须在 60 秒内接收；接收后的审批等待和执行可稍后完成。
PDP 装载 Sandbox 选中的 Cedar 语句或片段。PAP 策略集版本不变时，
PDP 复用已装载的规则，由 Cedar 根据每次请求的属性求值。使用
`principal is SecCore::Subject` 和可选的 `agentType` 属性匹配请求。

更新和删除对后续请求生效。策略集为空时拒绝授权，读取或校验失败时停止新授权。
已有 Scope/Binding 快照和已经接收的决定保留各自绑定的版本。操作方式见 [Sandbox 指南](sandbox.md#接入策略授权)。

## 管理 Scope

创建时提供 Policy ID、精确 revision 和一个 selector：`--process-name` 精确匹配 Linux
进程名（1–15 bytes），`--executable` 精确匹配规范化绝对可执行路径，`--cmdline-arg`
精确匹配作为一个完整命令行参数出现的规范化绝对路径，或 `--pid` 选择一个进程实例。
名称、可执行路径和命令行 selector 持续发现已有和后续进程；PID 固定第一次观察到的实例，
不跟随 PID 复用。目前拒绝 cgroup assignment。

`--cmdline-arg` 用于在 node、python 等共享解释器下运行的脚本型 Agent：这类进程的
进程名和可执行路径只能标识解释器。传入用户实际运行的命令路径，即 `which` 的输出。
`/proc/PID/cmdline` 中任一参数与该路径逐字节相等即命中；不解析符号链接，子串或前缀
不匹配。例如在 shell 中运行 `qodercli` 得到 `node /usr/local/bin/qodercli ...`，
`--cmdline-arg /usr/local/bin/qodercli` 可以选中它；通过其他路径启动脚本（如解析后的
`.js` 文件或相对路径）不会命中。同一用户下以该路径为参数的其他进程（如用编辑器打开它）
也会被选中。命令行参数由进程自身设置，因此该 selector 用于在 owner UID 内识别进程，
不用于认证。

**兼容性变更（Breaking change）**：移除 `scope create --cgroup-id`，此前不支持 cgroup
assignment。继续传入该参数的脚本会在本地报错，退出码为 2；请改用 `--pid`、
`--process-name` 或 `--executable` 选择目标进程。

```bash
agent-sec-cli --socket "$SOCKET" scope create --process-name openclaw --policy-id "$POLICY_ID" --policy-revision 1
agent-sec-cli --socket "$SOCKET" scope create --cmdline-arg "$(which qodercli)" --policy-id "$POLICY_ID" --policy-revision 1
agent-sec-cli --socket "$SOCKET" scope get --scope-id "$SCOPE_ID"
agent-sec-cli --socket "$SOCKET" scope list --limit 100 --offset 0
agent-sec-cli --socket "$SOCKET" scope delete --scope-id "$SCOPE_ID"
agent-sec-cli --socket "$SOCKET" scope retry --scope-id "$SCOPE_ID"
```

Scope 没有 revision，不可 update；`policySnapshots` 保存所选 Policy 的完整内容。
若并发 Policy 更新/删除先于 Scope 准入提交，创建返回 `not_found`，不会静默替换版本。
准入成功后，后续匹配的新实例也使用该快照。CLI 每次分配一个 Policy，RPC 支持每个
Scope 1–32 个不同 Policy。

替换分配时，先创建新 Scope，查询所需实例的 Binding 达到 `READY` 后再删除旧 Scope；
这不是原子切换。

删除先关闭发现准入并停止 worker，再异步清理所属部署。未完成时返回
`{"scopeId":"...","completed":false}`，完成后返回 `completed:true`。
清理期间 Scope 保留 `DELETING` 状态，失败 Binding 仍可查询。重复 delete 不重置重试
预算；排除故障后使用 `scope retry` 重试终态失败，不修改分配或重启正在运行的工作。
已完成的删除及未知 Scope ID 的删除均返回 `completed:true`，daemon 重启后也可重复。
其它 Scope 和来源 Policy 不受影响。

## 查询 Binding

daemon 为每个 Scope、Policy 和具体进程实例创建一条 Binding，包含策略快照、Scope ID
和 selector、固定的进程身份及当前状态。通过 `spec.scope.scopeId` 识别所属分配。

```bash
agent-sec-cli --socket "$SOCKET" binding list --limit 100 --offset 0
agent-sec-cli --socket "$SOCKET" binding get --binding-id "$BINDING_ID"
```

用 `binding get` 查看 `status.deployments[]`，每一项按 `route` 给出当前修订最近一次 Apply 的结果。部分翻译的 `translate` 列出 Binding 策略快照中跳过的语句 ID 和原因码。翻译失败时省略 `deploy`；部署失败单独记录，`UNKNOWN` 表示远端结果尚未确认。单个 PEP 失败时，其他已选路由仍可继续执行。当前修订的所有已选路由均部署成功后，Binding 才进入 `READY`。部分翻译可以产生可部署的计划。重试由 worker 领取后，这些明细才被替换。旧记录没有阶段历史。

Binding 和各路由的 `error.code` 由 1 至 96 个 ASCII 大写字母、数字或下划线组成。
格式不符的错误码显示为 `RECONCILE_INTERNAL_ERROR`，`error.kind` 保留原值。

升级 daemon 时，请同步升级使用旧版 `BindingView` 严格解码响应的客户端。这类客户端遇到含部署明细的 `binding get` 响应会解码失败，`binding list` 一页中只要有一项含明细，整页就会解码失败。首次启动会将策略数据库升到版本 3，需要回退时请保留升级前的一致备份。

应用从 `PENDING_APPLY` 经 `APPLYING` 到 `READY`。永久或预算耗尽的失败显示为
`APPLY_FAILED`/`DELETE_FAILED`，原因在 `status.error`；查询命令仍成功退出。
Binding 进入 `APPLY_FAILED` 前已下发的策略可能继续生效，直到删除该 Binding 时清理。
进程退出或 selector 失配与 Scope 删除使用同一清理路径。部署结果不确定时，责任保留到
确认目标不存在。自动重试有界，`scope retry` 重试所属失败工作。目前没有 `--wait`。

## 公共参数

| 参数 | 用途 |
|------|------|
| `--socket PATH` | 必填的 daemon 绝对 socket 路径，可放在子命令前后 |
| `--timeout-ms N` | 正 32 位无符号整数，默认 `5000`；连接、发送、接收共用一次时间预算 |
| `--limit N` | 列表每页条数，`1..=1000`，默认 `100` |
| `--offset N` | 列表偏移量，32 位无符号整数，默认 `0` |
| `--help` | 顶层、命令组和具体操作的帮助，不连接 daemon |
| `--version` | 顶层版本信息，不连接 daemon |

支持 `--key value` 和 `--key=value`。带空格的名称、路径需使用引号；
以 `--` 开头的值使用 `--key=--value`。重复参数会被拒绝。
列表命令每次返回一页 `{items,total}`，`total` 是分页前总数。后续页需显式请求，
offset 按实际返回条数推进；达到 3 MiB 编码条目预算时可能提前结束一页。

## 输出与错误

| 结果 | 输出 | 退出码 |
|------|------|--------|
| 成功 | stdout 输出格式化的结果 JSON，stderr 为空 | `0` |
| 本地 `policy default` | stdout 输出 Cedar 原文；`--json` 改为 JSON 源码封装；不请求 daemon | `0` |
| daemon 拒绝 | stderr 输出 JSON `{requestId,error:{code,message}}`，stdout 为空 | `1` |
| 创建或更新 Policy 时指定了不支持的 Cedar schema | stderr 输出相同格式的 JSON，错误码为 `invalid_argument`，`requestId` 由 CLI 生成，以 `cli-` 开头。CLI 在联系 daemon 前拒绝该输入。 | `1` |
| 文件、连接、响应或输出失败 | stderr 输出错误说明 | `1` |
| 命令行参数错误 | stderr 输出用法错误 | `2` |

Policy 源码文件最大为 4 MiB。`--language json` 要求有效 JSON，不能包含未知或重复字段；
`--language cedar` 要求 UTF-8 Cedar 原文。
完整编码后的请求和响应各自另有 4 MiB 上限，包含行结束符。文件大小检查通过不保证
组装后的请求符合上限；请求超限时不会发送。daemon 另在保存前拒绝编码后超过
1 MiB 的 Policy 或完整 Scope。

超时预算覆盖 daemon 通信，包括等待 daemon 处理请求；不包含文件读取、请求编码、
响应解码和结果输出。CLI 不自动重试。发送后超时、响应缺失或非法，不代表请求没有
执行；再次提交变更前应先查询当前状态。
