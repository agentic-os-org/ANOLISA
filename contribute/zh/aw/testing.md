# 原生与发行验收

[English](../../en/aw/testing.md)

[native-matrix.json](../../../src/aw/tests/native-matrix.json) 是固定版本、依赖、命令、负责人和报告清单。
日常开发先运行[AW 门禁](../../../src/aw/CONTRIBUTING_zh.md)。本页用于发布或原生接点变更的验收。

## 选择验证范围

| 层级 | 验证内容 | 入口 |
| --- | --- | --- |
| fixture 门禁 | 协议、失败路径、安全与压缩组合、生命周期 | `python3 src/aw/scripts/check.py` |
| 原生 SDK / CLI | 真实框架接线与效果采用 | `native_acceptance.py`，按 Agent 选择 |
| 真实后端兼容 | Tokenless/RTK 与 AW Provider 的四项合同 | `check_tokenless.py` |
| 集成发行 | 包、后端、原生清单与常驻容器 | AW Integration workflow |

夜间检查失败时，在运行摘要中打开 **AW / Integration result**，从对应 Agent 行找到首个失败用例，再打开该 Agent 的证据产物查看命令日志。若摘要提示缺少报告，先查生成报告的 job。遇到临时故障且构建产物仍可用时，选择 **Re-run failed jobs**；中间产物已过期时，在同一提交上重跑全部 job。

OpenClaw 自动验收覆盖官方 loader/Hook runner，完整 Gateway 模型流程需另验。
Qoder SDK 托管 MCP 仍有手工容器证据要求。以清单记录的实际边界报告结果。

## 用一份工具策略验证两套部署

在安装了 AW 开发依赖的 Linux 环境中，从 `src/aw` 执行以下命令。
测试使用本地 Python、Node 应用和模拟 Provider。

```bash
cargo test --locked -p aw-cli --test launch_service \
  profile_launcher::profile_launch_uses_explicit_short_policy_binding -- --exact
```

测试分别用两份显式绑定检查 `aw plan` 中 `tool.before` 的来源和效果，
再用同一份短策略启动应用。它核对放行时的实际返回值、拒绝时工具未执行，
以及每次尝试只调用一次 Provider。Python 绑定加入只能观察的 Profile 后，
准入应失败。静态覆盖检查保留运行时就绪状态为 `unknown`。

## Qoder 执行资产覆盖

`qoder-sdk` 原生目标包含以下必需用例组：

| 用例组 | 验收范围 |
| --- | --- |
| `resident-parser` | 固定 SDK parser：审批后发布 wrapper、原生模式拒绝、未使用票据回收及回调/消费者所有权 |
| `native-command` | 官方 Worker：Daemon/直接执行、逻辑权限与 Post 输入、应用拒绝、default/acceptEdits 命令级 deny、超时后台 EOF 和关闭/settle 顺序 |
| `declarative-profile` | 已安装 Bridge：释放提示前确认原生设置、声明式快照可见性、Daemon 复用和 Query 清理 |

Fixture 门禁另覆盖有界资产读取、非法声明、快照清理和缓存失效。Hosted 用例需在运行时提供测试凭据。
按下方目标 runner 执行，保留各组报告，并核验原生进程和 AW scope 已退出。
Parser 的本地 transport 测试需配合真实 Worker 验证原生授权行为。

## 用户提交验收

Qoder SDK 与 QwenPaw 包含 `input-submission`、`input-submission-backend-error` 和
`input-submission-timeout-block`，使用候选 AW/Provider 与真实 V2 CLI/daemon 的
fast 模式。基础场景检查提示词注入及用户 PII 在模型请求前被拒绝、正常输入、拒绝
后的新输入，以及原生配置保留。Qoder 另验原生提交拒绝；QwenPaw 检查实际模型请求，
Qoder 检查原生零轮次、零 API 时间及没有 assistant 消息。

从 `src/aw` 执行，先将四个候选二进制放入 `target/native-binaries`：

```bash
python3 crates/aw-cli/tests/fixtures/sec_core/input_submission.py \
  --agent qwenpaw --bin target/native-binaries \
  --agent-bin "$(command -v qwenpaw)" --image ubuntu:24.04 \
  --output target/input-submission-evidence
```

Qoder 改用 `--agent qoder-sdk --npm /absolute/path/to/private-sdk-install`，运行时提供
`QODER_PERSONAL_ACCESS_TOKEN`。另加 `--fault backend-error` 或 `--fault timeout-block`
可独立验证后端故障。每次使用新的输出目录；脚本保留结果、原生消息/模型请求与
清理报告，移除自己的运行目录和 daemon 容器。固定版本的 parser/middleware 套件
另覆盖回调取消与清理。

## 工具 PII 验收

`qoder-sdk` 与 `qwenpaw` 目标均包含 `tool-pii`、`tool-pii-backend-error`、`tool-pii-timeout-block` 和 `tool-pii-cancel`，使用候选 AW/Provider 与真实 sec-core CLI/daemon。基础场景覆盖正常执行、输入拒绝且无标记副作用、实际输出替换、已有代码拒绝、原生错误和配置保留。QwenPaw 核对 SSE 与下一次模型请求；Qoder 核对已采用的 `tool_result` 与后续 assistant 消息。故障场景停止结果交付，取消发生在输出扫描已启动之后。

从 `src/aw` 执行，先将四个二进制放入 `target/native-binaries`，准备私有 SDK 安装或原生 App 依赖。单独验证 QwenPaw：

```bash
python3 crates/aw-cli/tests/fixtures/sec_core/tool_pii.py \
  --agent qwenpaw --bin target/native-binaries \
  --agent-bin "$(command -v qwenpaw)" --image ubuntu:24.04 \
  --output target/tool-pii-evidence
```

Qoder SDK 改用 `--agent qoder-sdk --npm /absolute/path/to/private-sdk-install`，运行时通过 `QODER_PERSONAL_ACCESS_TOKEN` 提供 PAT。另加 `--fault backend-error`、`--fault timeout-block` 或 `--fault cancel` 可独立验证输出故障。每次使用新输出目录。保留 `results.json`、`cleanup.json`、后端/进程记录与原生消息/模型请求；运行目录与自建 daemon 容器在结束后移除。多文本块、媒体、托管 MCP 和后台 PII 结果交付需另做原生验收。

## 验证原生子 Agent 身份

使用[探针](../../../src/aw/tests/subagent_probe.py)验证两个同类型的并发子 Agent
各自对应哪次父工具调用。回环地址上的本地模型在同一轮发出两次 `Agent` 调用，
等两个子请求都到达后再返回两个不同的结果。探针使用临时主目录和工作目录，
无需模型凭据或 AW Service。

在 Linux 上安装 Python 3.11 或更高版本。将待测 CLI 加入 `PATH`。
从仓库根目录执行对应命令。

```bash
python3 -B src/aw/tests/subagent_probe.py claude
python3 -B src/aw/tests/subagent_probe.py kimi
```

确认 JSON 摘要中的 `parent_calls` 和 `child_results` 均为 2。
探针在同一个原生会话内核对全部回调。

| 已验证的 CLI | `child_identity` | 原生依据 |
| --- | --- | --- |
| Claude Code 2.1.228 | `linked` | 每个 `tool_use_id` 对应唯一的 `PostToolUse.tool_response.agentId`。`SubagentStart` 和 `SubagentStop` 中的 `agent_id` 均与其一致。 |
| Kimi Code CLI 2.10.0 | `unknown` | 父调用各有 `tool_call_id`。两个同名子 Agent 的生命周期回调缺少稳定 ID。 |

两者的 `terminal_status` 均为 `unknown`。启动确认或返回消息不足以确认成功、失败或取消。
禁止根据名称、时间、回调顺序或文本推断归属。

若两个请求没有重叠或回调数量异常，探针以非零状态退出。
ID 冲突、同类回调中稳定 ID 重复或子结果重复也会导致验证失败。
Kimi 等 CLI 缺少稳定的子 Agent ID。若一条启动回调丢失，另一条重放一次，
探针看到的记录与两次不同的启动相同，仍报告 `child_identity=unknown`。
使用映射前，核对 CLI 版本和原生字段。
探针仅验证原生回调，AW Hook 注册表保持不变。

## 原生单目标

在干净、已提交的 checkout 中准备清单要求的 Python、Node 24.16.0、uv 0.11.13 和 SDK 依赖。
`target/native-binaries` 使用同一候选 SHA 的 nightly bundle 与校验文件。Qoder、QwenPaw 需要 Docker；Qoder 托管模型需运行阶段提供 PAT。
从 `src/aw` 运行，输出目录须尚未存在。

```bash
python3 -B scripts/check_native.py --candidate-sha "$(git rev-parse HEAD)"
python3 -B scripts/native_acceptance.py --agent agentscope \
  --candidate-sha "$(git rev-parse HEAD)" --bin target/native-binaries \
  --output target/native-evidence/agentscope
```

把 `--agent` 换成清单目标。测试失败或证据缺失需修复，不通过省略用例重报成功。

## 集成与常驻容器

完整主线验收使用已合入 main 的 40 位候选 SHA。fork 可运行无凭据模式，保留 Qoder 托管模型待验项目。

```bash
gh workflow run aw-integration.yml --ref main -f candidate_sha=<40-character-SHA>
gh workflow run aw-ci.yml --repo <owner>/anolisa --ref <branch> \
  -f integration=true -f credential_free=true
```

本地常驻容器复用候选 bundle，镜像输入须已提交。普通用户、合成数据和 loopback fixture 在无外网、无凭据、无宿主挂载的容器中执行。

```bash
python3 -B scripts/resident_container.py --candidate-sha "$(git rev-parse HEAD)" \
  --bin target/native-binaries --output target/resident-evidence
```

## 证据与清理

报告须包含候选和测试 SHA、包摘要、SDK 版本、执行命令、期限、逐用例结果与清理结果。
`unittest`/`tap` 核对测试数，JSON 核对具名用例或实际完成数；退出 0 之外仍需检查报告完整。
允许和阻断用例同时核对原生结果、工具标记与 AW 审计；失败和超时用例核对阻断及无延迟补执行。

执行器回收所属进程、临时 profile、socket、容器和唯一镜像标签。Docker 超时或清理失败时，按报告中的精确资源和命令核对后清理。
评审证据后删除本次创建的 `target/native-evidence/agentscope`、`target/resident-evidence`；保留共享构建缓存。
生产 endpoint、真实负载和部署退出链路另在实际部署环境验收。

提交取消验收在上述任一 runner 命令后追加 `--fault cancel`。测试暂停真实 daemon，
观察扫描进程进入后关闭原生 Query 或停止 App turn，核对 service 取消记录、扫描进程
退出和零模型请求。nightly 矩阵要求两端报告均通过。

## Python 工具回调延迟

在 Linux 上准备 Python 3.11+ 和 AW 构建依赖。使用 Cargo 默认输出目录时，可从仓库根目录运行以下可选对照。

```bash
cd src/aw
cargo build --locked --release -p aw-cli --bin aw
AW_TEST_BINARY="$PWD/target/release/aw" PYTHONPATH=sdk/python/src \
  python3 -B sdk/python/tests/tool_latency.py --warmup 5 --samples 50
```

`--warmup` 和 `--samples` 合计最多 64 轮。观察模式下，两条 SDK 路径每轮各触发一次调用前和调用后回调。
64 轮共 256 次回调，达到共享 Scope 的记录上限。需要更多样本时请重新运行命令，确保每轮都包含审计开销。

每轮以不同顺序调用同一个异步工具，分别直接调用、通过 `SourceSession.wrap_tool` 调用和通过 `ProfileSource` 调用。
两条 SDK 路径共用一个已就绪的会话和本地 Service。工具使用内存中的测试夹具。
计时从调用开始到结果交付结束，包含 SDK 事件计数、本地 RPC 和审计工作。
启动、激活和日志核验单独进行。

JSON 将无 Provider 的观察路径 `observe` 和执行改写的 `mutation` 分开报告。
后者每次放行还会运行三个 Python stdio 操作。
检查覆盖每次工具执行、前后回调、实际入参和交付结果。改写路径为两种 SDK 接入各检查一次拒绝。
计数包含预热，`rounds_ns` 仅包含正式采样。`summary` 按最近秩法给出耗时以及各 SDK 路径与同轮直接调用之差的 p50、p95，单位为纳秒。
请在同一机器上对照相同配置。结果仅适用于这一夹具，包含所选策略的开销。

## 应用持有的 SDK 包

默认 gate 执行共享协议消费者、Node 生命周期／传输测试与离线包外 npm 安装。
在仓库根目录构建核心与 Qoder 适配包的 tarball：

```bash
mkdir -p src/aw/target/sdk-package
npm pack ./src/aw/sdk/typescript --pack-destination src/aw/target/sdk-package
npm pack ./src/aw/sdk/typescript-adapters/qoder --pack-destination src/aw/target/sdk-package
```

真实 Qoder 验收在独立应用目录安装这两个 tarball 与所选原生 Qoder SDK，并复制
`src/aw/sdk/tests/native-qoder.mjs` 和 `src/aw/sdk/tests/fixtures/sdk-deny.py`。
将 `AW_TEST_BINARY` 设置为候选二进制绝对路径，原生 `QODER_PERSONAL_ACCESS_TOKEN`
沿既有凭据存储注入。执行 `timeout --kill-after=10s 300s node native-qoder.mjs`。
测试创建私有临时服务／工作目录，通过实际 Bash 副作用验证在线、失联、恢复及
AW／原生拒绝。应用负责 daemon／Query 清理。带凭据的原生验收与必跑离线包门禁分别记录。

默认门禁还会离线构建 Python wheel，并验证安装后的消费者。真实 QwenPaw App 验收需要将配套的
`anolisa-aw-sdk` 和 `anolisa-aw-sdk-qwenpaw` 两个 wheel 安装到仓库外的同一目录。
将 `AW_SDK_PYTHONPATH` 指向该目录，`AW_TEST_BINARY`、`AW_QWENPAW_BINARY` 指向候选可执行文件，
`AW_TEST_OUTPUT` 指向私有证据目录，然后
在仓库根目录执行
`timeout --kill-after=10s 180s python3 src/aw/sdk/tests/native_qwenpaw.py`。
测试使用原生 App、控制模型及 observer 插件，验证工具进入期间 AW 退出、恢复和拒绝。

两语言包 gate 均验证 CLI 发现、同 PID 独立实例、忙时 detach、Service 重启与过期 Ready。
Service 单元测试另验证伪造 owner、冲突请求和释放证明。
