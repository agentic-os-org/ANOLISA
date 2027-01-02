# ce-runner

[English](README.md)

通过 openclaw agent 编排 [claw-eval](https://github.com/claw-eval/claw-eval) 评测任务。负责 agent 执行、session 到 trace 的转换,以及 LLM 裁判打分。

## 快速开始

```bash
# 1. 克隆 anolisa 单仓并进入本 runner
git clone https://github.com/agentic-os-org/ANOLISA.git anolisa
cd anolisa/benchmark/claweval-runner

# 2. 一键环境搭建(下文说明它做了什么)。
#    该步骤会把锁定版本的 claw-eval 源码克隆到 ./claw-eval。
MODEL_API_KEY=sk-xxx python scripts/setup_env.py

# 3. 通过 `uv run` 运行（使用 setup 创建的 .venv，无需激活）。
#    传 --config 让运行时读取 claw-eval/config.yaml（不会自动加载）。
uv run ce-runner run claw-eval/tasks/T001zh_email_triage --config claw-eval/config.yaml
uv run ce-runner batch --prefix T --range 1-5 --parallel 4 --config claw-eval/config.yaml
```

> **所有命令都用 `uv run <cmd>` 调用。** 它会自动解析项目的 `.venv`、确保正确的解释器/依赖,并避免陈旧的 shell PATH 问题。`source .venv/bin/activate` 虽受支持但不推荐。

## 前置依赖

以下必须在运行 `setup_env.py` **之前**安装好:

- Docker >= 24.0(daemon 运行中)
- Node.js >= 18(用于 `openclaw` CLI)
- openclaw **= 2026.4.22**(`openclaw --version`)—— **只有 4.22 经过完整测试,其他版本可能存在兼容性问题。强烈建议使用 4.22。**
- Python >= 3.11

应导出 `MODEL_API_KEY`(可选 `MODEL_BASE_URL`、`MODEL_ID`);否则模型配置步骤会被跳过。

## 环境搭建

`scripts/setup_env.py` 是幂等且端到端的。它执行以下步骤:

| 步骤 | 动作 |
|------|--------|
| 1 | 检查前置依赖:Python >= 3.11、git、curl、Docker、Node.js >= 18、npm、openclaw = 2026.4.22 |
| 2 | 将锁定版本的 `claw-eval` 源码克隆到 `claw-eval/`(仓库地址与 revision 在 `scripts/setup_env.py` 中锁定) |
| 3 | 确保 `uv` 包管理器(通过 curl 安装独立二进制) |
| 4 | 通过 `uv venv` 创建 `./.venv`;注入 `VIRTUAL_ENV` + `PATH` |
| 5 | 通过 `uv pip` 安装 ce-runner `[dev]` + claw-eval `[mock,sandbox]` + sandbox-server 依赖 |
| 6 | 运行 `scripts/configure_openclaw.py` 设置 openclaw 配置(含前后 gateway 健康检查) |
| 7 | 确保 openclaw gateway 服务:缺失/禁用则 `install`,停止则 `start` |
| 8 | 运行 `scripts/configure_model.py --non-interactive`，密钥从环境变量 `MODEL_API_KEY` 读取(透传可选的 `MODEL_BASE_URL`、`MODEL_ID`、`JUDGE_MODEL_ID`;`MODEL_API_KEY` 未设置或为空白时跳过) |
| 9 | 通过 npm 安装 `mcporter`(MCP 工具分发所需) |
| 10 | 首次将 `claw-eval/Dockerfile.agent` 备份为 `.bak`，再移除 TUNA 镜像行。两份文件均先暂存。脚本保留首份备份，检测到原文件被修改就停止。写入失败时，排除原因后可重试。 |
| 11 | `docker build -t claw-eval-agent:latest -f claw-eval/Dockerfile.agent claw-eval/` |
| 12 | 从 Hugging Face 下载并解压任务 fixtures（视频等；`--skip-fixtures` 可跳过）。下载器会校验 HTTP 200/206 的 `Content-Length` 与 `Content-Range` 边界（对分段 206 响应在有界请求次数内续传直至达到声明总长），拒绝空响应、截断、超长或未知总长（`/*`）响应，在原子发布归档前执行 flush 与 `fsync` 并核对磁盘 `.part` 字节数（失败时保留非空 `.part` 以便续传，清理空 `.part`）。 |
| 13 | 校验:`ce-runner --help`、`claw-eval --help`、`openclaw gateway status`、Docker、环境清洁度 |

`setup_env.py` 在 verbose 或失败输出中打印命令时，会遮蔽网址内嵌的用户信息以及能按名称识别的查询参数/片段凭据（例如 `https://***@api.example.com/v1?token=***`）。子进程仍会收到原始参数。

`setup_env.py`、`debug_task.py` 与 `generate_trial_reports.py` 会把标准输出和标准错误配置为 `errors="replace"`，避免在 cp936、cp1252 等旧式控制台编码下输出 Unicode 状态行或报告路径时中止；`setup_env.py` 与 `ce_runner.tool_injector` 捕获的子进程文本按 UTF-8 解码并替换无效字节，而不再依赖宿主区域设置。

搭建完成后,给每条命令都加上 `uv run` 前缀(如 `uv run ce-runner --help`、`uv run pytest`、`uv run python scripts/list_tasks.py`)。`ce-runner` 与 `claw-eval` 作为 console script 暴露在 venv 内,由 `uv run` 自动解析。

如果 `openclaw.json` 含有 `NaN`、`Infinity`，或重写后数值会改变的数字（例如 `1e400`
或位数过多的小数），`scripts/configure_openclaw.py` 会报错退出，并保持文件不变。
请修正该数字后重新运行。同一个对象内出现重复键（例如两个顶层 `agents`）时也会这样
处理，因为重写后只会留下最后一项。请合并这些内容，或删除不需要的一项。报错不会显示
键名，许多编辑器会标出 JSON 中的重复键。解析 `--config`、`OPENCLAW_CONFIG` 或默认
`~/.openclaw/openclaw.json` 时，脚本会拒绝空白显式路径、Unicode `Cc` 控制字符、尾随平台路径分隔符、目录或非目录父路径目标，以及主目录不可用、为空白或含控制字符时的 `~` 展开，同时保留路径中的字面空格并将 `./~/...` 锚定在当前目录。
设置 `CE_RESERVE_TOKENS` 时，同样会先于空白回退拒绝 Unicode `Cc` 控制字符（含首尾换行符、制表符和 `U+0085`）、下划线与非 ASCII 数字，仅接受正 ASCII 整数。

`ce-runner` 注册或移除任务工具时遵循同样的规则：配置含有这类内容时不会启动任务；
清理时会记录错误，并保持 `openclaw.json`、`openclaw.json.last-good` 和
`openclaw.json.bak` 不变。清理配置时会保留用户原有的其他 `tools.*` 配置项（仅将
`tools.profile` 恢复为 `"coding"`），在删除目录前校验 `claweval-*` 智能体目录 ID，
批量清理时会保留已有的目录链接，并保留包含或用于访问未归档会话记录的智能体目录及其链接。`ce-runner` 在每个任务前也会针对当前生效的
`openclaw.json` 路径运行此脚本；如果脚本因其他原因失败，日志会给出警告，任务会
在未应用 ClawEval 默认设置的情况下继续。当 `ce_runner.tool_injector` 调用
`openclaw` CLI（`openclaw agents add` 及 MCP CLI 辅助方法）时，会将
`OPENCLAW_CONFIG`、`OPENCLAW_CONFIG_PATH` 和 `OPENCLAW_STATE_DIR` 固定为解析后
的绝对配置文件路径及其父状态目录，并清除继承的 `OPENCLAW_HOME` 与
`OPENCLAW_PROFILE`，避免自定义配置运行继承陈旧环境变量或写入
`~/.openclaw`。同样地，`ce_runner.infra`（`stop_gateway()` 与
`restart_gateway()`，且 `ce_runner.batch_runner` 会将解析后的配置路径透传给
`stop_gateway()`）也会将 `OPENCLAW_CONFIG`、`OPENCLAW_CONFIG_PATH` 和
`OPENCLAW_STATE_DIR` 固定为解析后的绝对配置文件路径及其父状态目录，并清除继承的
`OPENCLAW_HOME` 与 `OPENCLAW_PROFILE`；`ce_runner.agent`（`_agent_cli()`，含
`E2BIG` 回退路径）同样会固定这些路径并清除继承的 `OPENCLAW_HOME`（均不修改父进程
环境），避免自定义配置运行误连或写入其他 OpenClaw 状态目录。同样，`ce_runner.preflight`
（`check_openclaw_plugins()` 与 `run_preflight_checks()`，均支持可选
`config_path`）在未显式传入 `env` 时，也会将 `OPENCLAW_CONFIG`、
`OPENCLAW_CONFIG_PATH` 和 `OPENCLAW_STATE_DIR` 固定为解析后的绝对配置文件路径及
其父状态目录，并清除继承的 `OPENCLAW_HOME` 与 `OPENCLAW_PROFILE`；遇到非法配置路径
时会直接返回错误而不启动 `openclaw`。`ce_runner._common`、`ce_runner.infra` 与
`ce_runner.skill_generator` 解析运行时 OpenClaw 配置、会话目录及共享 CLI 路径时，
会在探测网关、启动子进程、创建目录或写入配置/备份前，拒绝空白显式路径、Unicode `Cc`
控制字符（含制表符、换行符和 `U+0085`，且先于空白回退校验）、尾随平台路径分隔符、目录、
悬空符号链接、非普通文件、非目录父路径，以及主目录为空白、含控制字符或不可用时的
`~` 或默认路径回退；同时保留字面空格，并将 `./~/...`（以及 Windows 下的 `~user` 和
POSIX 下的 `~\...`）锚定在当前工作目录。同样地，
`ce_runner.tool_injector`、`ce_runner.parallel` 与 `ce_runner.sandbox` 会在磁盘读写、
子进程、HTTP 调用或容器启动前预先校验 `config_path`（含 `OPENCLAW_CONFIG` 与默认
`~/.openclaw/openclaw.json`）、`task_yaml`/`task_yamls`、`task_dir`、`trace_path`、
`trace_dir` 及 `preserve_session_file`：仅在主目录可用、非空白且无控制字符时展开前导
`~`，将 `./~/...`（以及 Windows 下的 `~user` 和 POSIX 下的 `~\...`）锚定在当前目录，
保留字面空格并允许尚不存在的输出文件路径，同时拒绝显式空白路径、Unicode `Cc` 控制字符
（含制表符，且先于空白回退校验）、尾随平台路径分隔符、末段为 Windows 保留设备名（`CON`、`PRN`、`AUX`、`NUL`、`COM1`–`COM9`、`LPT1`–`LPT9`，不区分大小写且可带扩展名）或以点结尾的路径段、目录型路径语法、目录/文件类型不匹配、
非普通文件、非目录祖先及已存在的损坏符号链接；不过保留两项回退行为：空的
`preserve_session_file`（`""`）仍与 `None` 一样表示不保留会话（仅空白字符的
`preserve_session_file` 会被拒绝），空或仅含 ASCII 空格的 `OPENCLAW_CONFIG` 仍回退到
`~/.openclaw/openclaw.json`。`ce_runner.pipeline`（`archive_session_alongside_trace`、`phase_convert`）、`ce_runner.mcp_mock_services`（`MockServiceManager` 与 `--task-yaml`）、`ce_runner.mcp_sandbox_tools`（`--task-yaml`）及 `scripts/debug_task.py`（`OPENCLAW_CONFIG` 解析与 `verify_mcp_tools`）在创建归档目录、读取 YAML、探测网关或启动 MCP 桥接进程前同样执行上述路径校验：会先于空/空格回退拒绝 Unicode `Cc` 控制字符；同时保留 `archive_session_alongside_trace` 中 `session_file` 与 `phase_convert` 中 `audit_data_path` 的 `None`/`""` 空回退、`mcp_sandbox_tools` 省略或指向不存在普通文件的 `--task-yaml` 回退为 `"sandbox"`（已存在的损坏符号链接仍被拒绝），以及 `scripts/debug_task.py` 中空或仅含 ASCII 空格的 `OPENCLAW_CONFIG` 环境变量回退到 `~/.openclaw/openclaw.json`。`OPENCLAW_CONFIG` / `OPENCLAW_SESSIONS_DIR` 仅在未设置、为空或仅含 ASCII 空格时回退到 `~/.openclaw/...`（仅含控制空白字符的值如 `\n`、`\r`、`\t` 或 `\x85` 会被直接拒绝而不会静默回退到默认路径），`ce-runner run`（含多模态网关请求）和 `ce-runner batch` 均按 UTF-8 读取解析后的 OpenClaw 配置。清理阶段回收孤儿 Agent 进程时，仅匹配经参数解析确认的
`openclaw agent` 进程（含 `env` 与 `node` / `--eval ... --` 启动包装）及带有非空标记的调用和
MCP 桥接进程，避免误杀 `openclaw gateway` 及无关的宿主机工具、编辑器或测试运行器；清理
残留 mock 服务进程（`cleanup_mock_services()`）同样会解析 `uvicorn`、`gunicorn`、
`python -m uvicorn`/`gunicorn`、POSIX shell（`-o`/`+o`）与 Python
（`--check-hash-based-pycs` 及组合 `-W`/`-X`/`-m`）选项，并解包 `env`、
`_service_exec.py` 与 `-m ce_runner._service_exec`，确保带选项的 mock 服务进程被准确回收，
同时避免误杀仅在选项值或 shell `-c` 内联命令中提及 `mock_services` 的无关进程；停止网关
遇到超时或命令/系统错误时仅记录警告并返回，确保批次 chunk 清理流程继续执行；重启网关
遇到超时或子进程/系统错误时会记录 `[ERROR]` 并立即返回 `False`（不继续轮询 `/health`），
确保 chunk 启动诊断正常输出且批次收尾阶段仍能写出 `batch_summary.json`。

如果 `scripts/check_openclaw_env.py --fix` 需要重写这样的配置，也会保持上述三个文件
不变。它仍会清理残留的进程、容器和目录，然后以状态码 2 退出。不加 `--fix` 时，脚本
只读取配置，接受这样的文件。脚本检查残留 mock 服务进程时会读取不截断的
`ps -ww -eo pid,ppid,args` 命令行，解析 `uvicorn`、`gunicorn`、
`python -m uvicorn`/`gunicorn`、POSIX shell（`-o`/`+o`）与 Python
（`--check-hash-based-pycs`）等带值选项以仅匹配真正的 `mock_services` 调用目标
（含 `_service_exec.py`、`python -m ce_runner._service_exec` 和 `env` 包装），不会误杀仅在 `--log-config`、`--chdir`、
`--access-logfile`、`--env-file` 等选项值中提及 `mock_services` 的无关服务，同时
避开 PID 1、自身祖先进程链、`mcp_mock_services` 桥接进程以及 `grep`、`rg`、编辑
器、`git`、`pytest`/`unittest` 等无关宿主机工具。执行清理时会连同匹配到的 mock 服务
进程的后代一起发送信号，仅当进程组内全部成员都是清理目标时才按进程组回收；若进程组
包含无关进程或脚本自身祖先进程，则逐个 PID 发送信号。详见
[进程清理契约](references/openclaw-process-cleanup-contract.md)。

当 `scripts/setup_env.py` 或 `scripts/check_openclaw_env.py` 收到空字符串或仅含空白的
`--config` / `-c`、Unicode `Cc` 控制字符（先于空白校验与 `$OPENCLAW_CONFIG` 回退）、尾随平台路径分隔符、目录型
路径语法（`.`、`..`、`~`、`*/.`、`*/..` 及裸 POSIX `~user`）、目录、损坏符号链接、非普通文件、符号链接循环（`ELOOP`）或非目录父路径型
`--config`，或在主目录为空白、含控制字符（含 Windows `HOMEPATH` 回退时的 `HOMEDRIVE`）或不可用时解析 `~/...` 或默认配置路径，
都会在执行搭建、探测或清理前以状态码 2 报错退出。
省略 `--config` 时按 `$OPENCLAW_CONFIG`（保留字面空格）或 `~/.openclaw/openclaw.json`
解析；字面相对路径 `./~/...`（以及 Windows 下的 `~user` 和 POSIX 下的 `~\...`）会锚定在当前目录，不会被展开到 `$HOME`。

`scripts/setup_env.py` 调用 `openclaw` 网关命令以及 `--check` 模式下的插件诊断
（`openclaw plugins doctor`）时，会将 `OPENCLAW_CONFIG`、`OPENCLAW_CONFIG_PATH`
和 `OPENCLAW_STATE_DIR` 固定为解析后的绝对配置文件路径及其父状态目录，并移除继承
的 `OPENCLAW_HOME` 与 `OPENCLAW_PROFILE`；同时，`--check` 模式对本地网关
`/health` 的探测会绕过环境中的 HTTP/SOCKS 代理变量。

### 不启动网关，单独运行单元测试

在 `benchmark/claweval-runner` 目录中，下面的任务清单测试只读取临时任务文件，不需要 Docker、模型或 OpenClaw 网关：

```bash
uv run pytest --noconftest -q tests/test_task_metadata_comments.py
```

如果只指定测试文件而不加 `--noconftest`，pytest 仍会加载 runner 的会话级 fixture。测试结束时，它会清理 ClawEval 服务和配置，并尝试重启网关。此选项仅适用于不依赖这些 fixture 的测试；集成测试请在专用评测环境中保留 fixture，不要指向共享网关。

## 模型配置

```bash
# 任何时候都可用新 key 重新运行
uv run python scripts/configure_model.py --api-key sk-xxx \
  --base-url https://api.provider.com/v1 --model-id your-model

# 或通过环境变量
export MODEL_API_KEY=sk-xxx MODEL_BASE_URL=https://api.example.com/v1 MODEL_ID=gpt-4o
uv run python scripts/configure_model.py --non-interactive
```

批量更新多个配置时，脚本会先在配置目录中暂存可能需要回退的原文件。
请预留存放副本的空间。若后续保存因空间不足失败，脚本通过重命名回退。
如果连重命名也失败，错误信息会指出私有 `.restore` 副本的位置。
请先用该副本恢复原件再重试，并按含密钥的配置文件妥善保管副本。

模型探测输出、批次日志和评分日志会将 Base URL 中内嵌的用户信息凭据遮蔽为
`***@host`。例如 `https://user:secret@example.com/v1` 会显示为
`https://***@example.com/v1`，探测失败时也是如此。

未传（或传空白）`--base-url`、`--model-id` 或 `--judge-model-id` 时，`scripts/configure_model.py` 会依次回退读取 `MODEL_BASE_URL`、`MODEL_ID` 和 `JUDGE_MODEL_ID`，最后才使用静态默认值；显式 CLI 参数优先级最高。加上 `--non-interactive` 时不会提示输入，密钥也可从 `MODEL_API_KEY` 读取。
`--config-dir` 会在交互输入或写入前拒绝空白值、Unicode `Cc` 控制字符、已存在的非目录路径、非目录父路径以及主目录不可用、为空白或含控制字符时的 `~` 展开，同时保留路径中的字面空格和 `./~/...`。

运行 `python scripts/setup_env.py --check` 时仍需保留 `claw-eval/config.yaml`。
当字段缺失或只有空白时，检查脚本会为被测模型读取 `MODEL_API_KEY`、
`MODEL_BASE_URL`、`MODEL_ID`，为评判模型读取 `JUDGE_API_KEY`、
`JUDGE_BASE_URL`、`JUDGE_MODEL_ID`。只含空白的环境变量也视为未设置。

如果目录中有多个配置名通过符号链接指向同一个文件，例如
`config_general.yaml -> config.yaml`，脚本只更新该文件一次，并写入这些配置名
所需的全部角色，包括 `user_agent_model`。

如果某个配置在同一映射中重复使用同一个键，脚本会报错退出并给出行号，所有配置文件
保持不变。覆盖通过 `<<` 继承的键仍然允许。

更新模型配置时，脚本会保留 YAML 中已有浮点数的原始精度。例如，替换密钥后，
`temperature: 0.1234567890123456789` 的各位数字保持不变。运行时读取配置的
数值精度不受影响。

## 用法

以下所有命令均假设使用 `uv run`（项目 venv 自动解析）。

Runner 当前使用 MCP SDK 1.x 的 FastMCP 接口。迁移服务端接口前，依赖范围
排除 SDK 2.x，因此全新安装及 lock 更新会保持在支持的 1.x 版本线。

任务定义及非空 config YAML 的根节点必须是映射。列表或标量会被拒绝，并
报告对应文件名。空的可选配置仍可使用环境变量设置；空任务定义则无效。

> **除非已 export model/judge 环境变量，否则必须传 `--config`。** `run`/`batch` **不会**自动加载 `claw-eval/config.yaml`；请传 `--config claw-eval/config.yaml`（由 `scripts/configure_model.py` 写入），或 export `MODEL_API_KEY`/`MODEL_BASE_URL`/`MODEL_ID` 与 `JUDGE_API_KEY`/`JUDGE_BASE_URL`/`JUDGE_MODEL_ID`。传入 `--config` 时会自动去除首尾空白并展开 `~`；空白值、目录路径以及无法读取或格式错误的 YAML 会在任务和网关初始化前明确报错退出。`model`、`judge`、`user_agent_model` 字段及其环境变量回退值也会自动去除首尾空白；纯空白值视为未设置，以便正常回退到有效默认值，并在必填凭据缺失时于任务启动前快速失败。

```bash
# 单个任务
uv run ce-runner run claw-eval/tasks/T001zh_email_triage --config claw-eval/config.yaml

# 批量
uv run ce-runner batch --prefix T --range 1-10 --parallel 5 --config claw-eval/config.yaml
uv run ce-runner batch --prefix T --range 1-5 --trials 3 --parallel 5 --config claw-eval/config.yaml
uv run ce-runner batch --tag general --parallel 4 --config claw-eval/config.yaml
uv run ce-runner batch --tasks-file tasks.txt --parallel 4 --config claw-eval/config.yaml
uv run ce-runner batch --tasks-string T001zh_email_triage,T002zh_calendar --parallel 4 --config claw-eval/config.yaml
uv run ce-runner batch --prefix M --range 1-10:2 --parallel 3 --config claw-eval/config.yaml   # 每隔一个 M 任务
uv run ce-runner batch --prefix T --range 1-10 --resume-from traces/openclaw_20261215_120000 --config claw-eval/config.yaml
uv run ce-runner batch --prefix T --range 1-10 --resume-from traces/openclaw_20261215_120000 --retry-failed --config claw-eval/config.yaml
```

运行 `ce-runner batch --dry-run --prefix T --range 1-10 --trials 3` 可在评测前
预览批量任务选择。它沿用正常 batch 的选择规则，输出任务目录名和请求的
运行次数。该模式不需要模型/judge 凭据或运行中的 gateway，也不创建 trace
输出。选择错误仍会报错；运行环境及 fixture 检查在实际评测时执行。

导出机器可读的任务清单时，`python scripts/list_tasks.py --format json` 和
`--format names` 会先将所有选中的目录名按 UTF-8 校验，再写出任何内容。
遇到无法表示的目录名会给出诊断并以状态码 2 退出，不会留下部分清单，避免批量
任务静默选中另一组目录。该用户可见行为由已验证的修复提交
[`d421cda`](https://github.com/gracelei1001-beep/ANOLISA/commit/d421cda75c7ae0a89d47af7f7f68317c9c4f4f0b5) 覆盖。

### 任务类型

ce-runner 支持三种任务前缀,对应不同执行模式:

| 前缀 | 模式 | 描述 |
|--------|------|-------------|
| T | 通用 | Mock 服务 + sandbox 容器;标准工具调用评测 |
| M | 多模态 | 首轮 HTTP API(图片/视频附件)+ sandbox 容器 |
| C | 用户 Agent | 多轮 agent ↔ UserAgent 对话循环 |

在沙箱环境快照采集（`ce_runner.sandbox`）过程中，运行器会先去除
`sandbox_url` 末尾多余的 `/`，再请求 `/exec`、`/glob` 与 `/read`；非法命令或
文件模式会在发出请求前被拒绝；HTTP 200 的 `/glob` 响应若包含非空 `error` 或
`status == "error"`，会记为采集失败而非零匹配。落盘快照时会拒绝符号链接快照
目录与符号链接目标文件，对提取出的二进制文件名清理控制字符并规避 Windows 保留
设备名，对 Base64 内容执行严格校验（`validate=True`），并通过临时文件与
`os.replace` 原子写入。容器启动失败或清理阶段会自动关闭已初始化且暴露
`.close()` 的运行器资源且不掩盖主错误。轨迹转换成功后，只要转换生成的轨迹文件
未被替换或篡改，`convert_and_grade_sandbox()` 即使在后续评分抛出异常时也会
保留 `trace_file` 链接。

转换器会为首轮用户提示中每张带有非空 Base64 数据的图片记录一条
`media_load` 事件，按会话中的图片字节计算大小和 SHA-256。只有附件路径或
图片出现在后续轮次时不计入。原生轨迹中跳过或失败的加载记录会保留供排查，
但不计图片得分。要恢复遗漏的图片得分，请先重新转换原始 OpenClaw 会话，
再评分。仅对旧轨迹重新评分无法补回加载记录。

图片任务首轮会先检查网关响应。即使 HTTP 状态为 200，顶层错误或在
`[DONE]` 之前中断的流式响应也会使本次试验失败。若流式或 JSON 响应中的
`finish_reason` 为 `length` 或 `content_filter`，即使随后收到 `[DONE]`，
运行器也会报告 `http_stream_incomplete`。以上情况均会跳过评分。

如果操作系统在进程启动前因参数过长拒绝执行（`E2BIG`），运行器会用私有临时文件
传递完整文本。首轮与追问均保留原来的 Agent、会话、超时和 `--thinking high`。
命令行结束后会删除临时文件，已启动的轮次不会重放。

此方式需要支持 `openclaw agent --message-file` 的版本，或通过 npm 标准安装的
OpenClaw 2026.4.22。对后者，Node 在进程启动后将文件内容读入命令行的
`--message` 参数。命令行和网关自身的输入上限仍然有效。图片提示仍走 HTTP。

每次命令行执行均在独立进程组中运行。在支持非回收等待（`waitid(..., WNOWAIT)`）
的 POSIX 系统上，运行器会在正常退出、超时或中断时持续持有子进程所有权，待对进程组
发送最终 `SIGKILL` 清理残留后台子孙进程后再回收命令行进程，绝不在所有权结束后发送
任何信号。

当 `ce_runner.sandbox.execute_task_sandbox()` 使用显式 `config_path` 执行任务时，
会将解析后的生效配置路径透传给 `ce_runner.agent`（`run_agent()` 与
`run_agent_with_user_agent()`，含多模态首轮 HTTP 请求与 UserAgent 续轮调用），
确保 CLI 环境变量固定、网关端口/令牌读取及 `agents/<id>/sessions` 会话目录查找
均绑定到该隔离 OpenClaw 配置，而不会落回 `~/.openclaw`。

首轮评测只使用本次请求期间新建或更新的会话记录。如果命令行或图片网关没有
写入记录，运行器会报告 `session_file_missing` 并跳过评分，避免沿用上次的答案。

图片请求中，如果 `sessions.json` 里同一 Agent 的不同会话 ID 具有相同的最新
`updatedAt`，运行器会等待索引更新。仍无法区分时，运行器会报告
`session_file_missing` 并跳过评分。多个键指向同一会话时仍可正常评分。

如果只有一份没有记录头的旧会话文件被追加写入，运行器会核对请求前后的索引。
文件名若对应其他会话 ID，就不能用其中的答案给本次请求评分。若索引没有冲突，
仍可使用这份旧会话记录。

命令行评测会排除记录头中会话 ID 不符的文件。如果文件名自定义，运行器会查找
本次请求期间唯一一份会话 ID 匹配的记录。命令行未返回 ID 或记录缺少头信息时，
首轮仍可使用唯一可选的新记录。遇到 `session_file_missing` 时请核对会话 ID 并重试。
建议使用 `run-42` 等可跨平台使用的 ID。所有平台都会拒绝 Windows 设备名，
包括 `NUL.turn` 这样带扩展名的设备名。

后续轮次沿用上一轮实际返回的 OpenClaw 会话。图片提示通过 HTTP 打开由网关分配
ID 的会话时也遵循这一规则。每次追问都必须新建或更新返回 ID 对应的会话记录。
若未返回 ID，则检查请求使用的 ID。记录缺失或未更新时，运行器会报告
`session_file_missing`，停止对话并跳过评分。追问时不会改用其他刚写入的记录。

命令行首轮或后续轮次的 JSON 结果报告回复达到长度上限、中止、出错或仍有工具调用
待完成时，即使进程退出码为零，运行器也会跳过评分，并分别报告 `cli_turn_length`、
`cli_turn_aborted`、`cli_turn_error` 或 `cli_turn_toolUse`。JSON 回复前后的独立日志行
不影响结果和会话 ID 的识别。如果命令行没有输出可用的 JSON，
运行器仍会检查会话文件是否有更新。

若模拟用户的回复因 `length` 或 `content_filter` 中断，ClawEval 会报告
`user_agent_llm_incomplete` 并跳过评分。残缺的回复不会发送给 Agent，
其中的 `[DONE]` 也不会被当作对话完成信号。每次 UserAgent LLM 请求均受单次超时
（`CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S`，默认 `60` 秒）约束并关闭 SDK 内部重试
（`max_retries=0`），仅由运行器外层重试循环控制；若响应缺少或返回空 `choices`
或 `message`，将立即报告 `user_agent_llm_empty_response` 而不再重试。续跑时可用
`--retry-failed` 重试。

旧会话记录包含 `message` 对象但缺少顶层 `type` 时，对话读取、轨迹转换和
Token 审计都会把这条记录当作消息。若最后一轮回复失败或用户追问尚未得到回答，
转换器会停止，避免把之前的草稿保存为最终答案。显式指定的事件类型仍然优先，
自定义事件引用的回复不会多算一轮。

OpenClaw 缩短工具结果时，可能把替换后的分支追加到会话文件末尾。
ClawEval 从最后一条记录沿 `parentId` 回溯到根节点，再读取对话、评估工具调用和
核对 Token 数量。复制的回复只计一次，有效分支上的真实重试仍单独计入。
这里统计的是有效对话记录，不能用于核对服务商账单。
没有父节点信息的旧会话沿用原有逻辑。若父节点链接断裂或记录 ID 重复，
转换会在替换轨迹前停止。请使用完整的原始会话文件重试。

处理 C 类任务或运行 `scripts/prompt_task.py` 时，ClawEval 根据用户和助手消息的时间戳
选取回复、判断是否仍有工具调用，并构建模拟用户的对话历史。若记录本身没有时间戳，
运行器也接受 `message.timestamp` 中的 Unix 毫秒值。记录本身的时间戳优先。
时间戳相同的消息按文件顺序处理。只要有一条用户或助手消息缺少有效时间戳，
整个对话就沿用文件顺序。
用户提出新问题后，在助手回复之前，脚本不会返回上一个问题的答案。
对 `scripts/prompt_task.py` 而言，空文本或只有空白字符的文本不算作答，
也不会覆盖本轮已有的答案。即使消息为空，表示失败的 `stopReason` 仍会清除
本轮答案。没有答案时，脚本会显示 `[no response]` 并以状态码 1 退出。

会话头出现在消息之后或重复出现时，即使会话 ID 相同，对话也会被视为无效。
提示脚本不会返回旧回复，模拟用户也不会读入混合的对话历史。

运行 C 类任务时，如果助手尚未回复最新的用户消息，运行器会报告
`dialogue_reply_missing` 并跳过评分。空消息、只有空白字符或只含思考内容的助手
消息均不算作答，也不会覆盖本轮已有的可见回复或待处理的工具调用。
首轮和每次追问都要检查，
包括达到轮次上限的最后一次追问。续跑时可用 `--retry-failed` 重试。
如果可见对话没有变化，仅更新元数据或将原记录复制到新会话 ID 下，
都不能算作完成追问。新问题已记录时，助手可以给出与上次相同的回复。

如果会话中最新助手回复的 `stopReason` 为 `length`、`error`、`aborted` 或 `toolUse`，
运行器会在模拟用户再次提问前停止对话。即使只保留了文字，没有工具调用块，
`toolUse` 仍表示该轮尚未完成。遇到 `dialogue_turn_length`、`dialogue_turn_error`、
`dialogue_turn_aborted` 或 `dialogue_turn_toolUse` 时可重试该轮试验。`scripts/prompt_task.py`
会提示没有收到回复。如果会话中已有更新的成功回复，仍以成功回复为准。

C 类任务的 `trace_end.user_agent_rounds` 记录实际发给 OpenClaw 的回复数。
`user_agent_max_rounds` 记录配置的轮次上限（默认 8 轮）。仅当模拟用户明确结束对话时，
`user_agent_done` 才为真。达到轮次上限时该字段为假。离线转换会统计会话中带有
`[user_agent]` 标记的回复。运行器在本地处理最终的 `[DONE]` 信号，仅凭会话记录无法确认对话已完成。

### 关键选项

| 选项 | 默认值 | 描述 |
|---|---|---|
| `--config` | — | 配置 YAML 文件路径（如 `claw-eval/config.yaml`；自动去首尾空白并展开 `~`，禁止空白或目录），含 `model`/`judge` 段。除非已 export model/judge 环境变量，否则必传。 |
| `--parallel N` | 4 | 并行 agent worker 数 |
| `--trials N` | 1 | 每任务试验次数(用于 pass@k) |
| `--timeout N` | 600 | agent 超时(秒) |
| `--sandbox-image` | `claw-eval-agent:latest` | sandbox 的 Docker 镜像（指定时不可为空白，且禁止空白字符、控制字符或以 `-` 开头；会与 `run_id`、端口、`mem_limit` 及有限正数 `cpu_limit` 一并在 `--dry-run`、配置写入与容器启动前校验） |
| `--tasks-file` | — | UTF-8 文本文件（兼容 BOM），每行一个精确任务目录名（路径自动去首尾空白并展开 `~`，禁止目录） |
| `--tasks-string` | — | 逗号分隔的单段精确任务目录名（限定在 `--tasks-dir` 下，与 `--tasks-file` 互斥） |
| `--filter` | — | 对任务目录名做不区分大小写的子串匹配；忽略父目录路径 |
| `--grade-parallel` | min(parallel,2) | LLM 裁判打分的并行 worker 数 |
| `--chunk-size` | 4 | 每 chunk 的任务数(控制峰值内存;会自动提升到 --parallel) |
| `--trace-prefix` | `openclaw` | `claw-eval/traces/` 下单段 trace 目录名前缀（自动去首尾空白；禁止空白、路径分隔符、盘符前缀、控制字符或以 `.` 开头） |
| `--skip-preflight` | false | 跳过 openclaw 插件 + docker 预检 |
| `--dry-run` | false | 预览批量任务选择及请求的试验次数 |
| `--resume-from DIR` | — | 在已有 trace 目录上续跑未完成的任务/试验（读取 `batch_checkpoint.json` 或回退读取 `batch_results.json`）。会在任务发现和 `--dry-run` 之前完成校验：展开开头的 `~`（要求主目录可用、非空白且不含控制字符，含 Windows `HOMEPATH` 回退时的 `HOMEDRIVE`，并拒绝未知 POSIX `~user`），保留字面前导/尾随空格并将 `./~/...`、Windows `~user` 及 POSIX `~\...` 锚定到当前目录，并优先于空白校验拒绝 Unicode `Cc` 控制字符、空白值、不存在路径、文件、符号链接循环（`ELOOP`）及非目录祖先。须包含检查点中已选的全部任务，或旧版结果中列出的全部任务，即使工作进程在首次试验前就已失败。可以调整顺序或增加任务。若 `selected_tasks` 非空，已保存的试验必须属于这份原始任务清单。 |
| `--retry-failed` | false | 需配合 `--resume-from DIR` 使用（会在任务发现及 `--dry-run` 之前校验）；保留无 `error` 的试验，重跑报错及未执行的试验 |

检查点条目中的 `web_real_warned` 若存在，必须为布尔值。旧条目缺少该字段时，仍可从 `batch_results.json` 中匹配的试验恢复搜索警告。

试验的 `task_score` 以及单试验的维度分数必须为 0 到 1 之间的有限数值。
续跑会在执行待办试验前拒绝越界的已记录数值，批量聚合也会在发布报告前拒绝越界的
新评分。保留试验的总耗时也必须保持有限；续跑会在总耗时溢出时停止执行待办试验，
最终摘要发布也会拒绝溢出的总耗时。

省略所有筛选参数可运行全部任务。指定 `--tasks-dir`、`--tasks-file`、`--tasks-string`、
`--prefix`、`--filter`、`--tag` 或 `--range` 时，会先拒绝 Unicode `Cc` 控制字符，
且参数值必须包含至少一个非空白字符。使用 `--dry-run` 预览时也会检查。
`--tag` 与 YAML `tags` 列表中的标签逐字匹配，区分大小写，并保留首尾空白。
使用 `--tasks-file` 或 `--tasks-string` 时，指定的每个任务目录都必须包含
`task.yaml`。如果目录或文件缺失，命令会列出对应的任务名并在环境初始化前
报错退出，不会只运行或预览剩余的任务。`--tasks-dir` 与 `--tasks-file`
保留字面空格并在主目录可用时展开 `~`（将 `./~/...`、Windows `~user` 与 POSIX
`~\...` 锚定到当前目录）；`--tasks-dir` 要求已有目录（拒绝断链、非目录、
非目录父路径及 `ELOOP` 符号链接循环，`preflight.find_missing_fixtures_in_tasks_dir`
亦执行相同校验并拒绝夹具路径中的控制字符）；`--tasks-file` 按 UTF-8（兼容 BOM）
读取且禁止目录，精确任务名须为 `--tasks-dir` 下的单段目录名（禁止路径分隔符、
盘符及 `.`/`..`），且解析后的任务目录与 `task.yaml` 均须位于 `--tasks-dir`
之内（禁止符号链接越界）。

使用 `ce-runner batch --range N-N` 前，可用相同的任务目录和前缀运行
`python scripts/task_index_map.py` 查询序号。两个命令在编号前都会跳过
任务目录或 `task.yaml` 指向任务目录树之外的条目。若还要按标签或名称
筛选，可用 `--dry-run` 预览实际选择的任务。

执行限制参数（`--timeout`、`--parallel`、`--chunk-size` 和 `--trials`）必须
是正整数。`--grade-parallel` 可设为零以自动选择 worker 数，或设为正整数。
`--trace-prefix` 必须是非空的单段目录名前缀，不能包含路径分隔符、盘符前缀、
控制字符或以 `.` 开头，以确保轨迹目录始终位于 `claw-eval/traces/` 下。
无效的限制参数或目录前缀会在评测环境初始化前报错。
`ce-runner run <task_dir>` 和旧版写法 `ce-runner <task_dir>` 的
`--timeout` 取值范围和默认值相同。任务路径参数保留字面空格、展开 `~`（将
`./~/...`、Windows `~user` 与 POSIX `~\...` 锚定到当前目录）、拒绝空白值、
Unicode `Cc` 控制字符、断链、非常规文件与 `ELOOP` 符号链接循环，要求 `task.yaml`
为常规文件而不静默回退到当前目录，并在创建轨迹目录前校验 `OPENCLAW_CONFIG`。

运行时环境变量 `CE_RUNNER_HTTP_INACTIVITY_S`（默认 `120`，有限正数秒，上限
`1000000`）、`CE_RUNNER_HTTP_MAX_RETRIES`（默认 `5`，非负整数）、
`CE_RUNNER_SWEEP_INTERVAL`（默认 `60`，有限正数秒，上限 `1000000`）、
`CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S`（默认 `60`，有限正数秒，上限 `1000000`，
用于约束每次 UserAgent LLM 请求超时并关闭 SDK 内部重试）和
`CE_RUNNER_GRADE_TIMEOUT`（默认 `600`，有限正数秒，上限 `1000000`，用于约束
`phase_grade()` 评分器子进程超时，与 `phase_convert()` 的 `120` 秒超时对应）在未设置
或为空白时静默使用默认值；非数字、非正数、非有限值或超出范围的值会记录警告并回退到默认值。

## 输出

单任务执行完智能体后，如果评分文件上传失败、快照写入失败，或在准备评分、
采集快照或关闭沙箱时被中断，运行器会将原始答卷保存到轨迹目录下的
`sessions/`，并打印保存路径。如果归档失败，请在重跑任务前按日志中的
路径从智能体目录复制原始 JSONL 文件。

单任务 `ce-runner run` 执行完智能体后，如果轨迹转换失败或被中断，运行器会
打印原始会话 JSONL 的路径。请在再次运行同一任务前复制该文件。可以用它
查看原始回答或重新转换，无需重新执行智能体。转换失败的任务不会评分。

单任务和批量输入都必须声明非空的单段字符串 `task_id`，不能包含前后空白、
路径分隔符、盘符/冒号前缀、控制字符或以 `.` 开头；批量输入还要求每个任务 YAML
和 `task_id` 唯一。重复选择（包括目录别名）、冲突或可能越界的 ID，以及不可读取或
格式错误的任务 YAML，都会在创建轨迹目录、检查 gateway 或配置 worker 之前报错。
重复执行同一任务请使用 `--trials`。

批量评测每轮开始前，任务声明的所有 `reset_endpoint` 都须返回 HTTP 2xx。
如果重置失败，运行器会在 `batch_results.json` 中记录该轮错误，跳过该轮的
智能体执行和评分，避免把上一轮的操作重复计分。后续轮次仍会各自尝试重置。

单任务和批量评测都会检查沙箱实际收到的文件数。如果 `sandbox_files`（为空时
使用 `environment.fixtures`）未传齐，运行器会在调用智能体前停止该轮。若智能体
执行后 `sandbox_grader_files` 未传齐，该轮会跳过评分。错误信息包含文件列表名称
和上传数量。解决传输问题后，可用 `--resume-from DIR --retry-failed` 重试出错的批量试次。

沙箱返回的 JSON 如果含有重复键、非有限数值、孤立 UTF-8 代理项或重新保存时会改变值的小数，
ClawEval 会拒绝该响应。请检查容器的返回内容再重试。快照含有非有限数值或孤立
UTF-8 代理项时，运行器会在创建快照目录或替换文件前拒绝写入，原 JSON 文件会保留。
审计快照也使用相同的原子 UTF-8 JSON 写入，并在触碰输出路径前拒绝无法编码的文本。
第二阶段还会检查两个批次文件中的非有限数值，包括不参与评分的字段。

沙箱命令超时时，即使 HTTP 状态为 200，也会返回 `exit_code: -1`。
如果 `env_snapshot_commands` 中的命令超时、被信号终止（返回码为负数）
或响应丢失，评分器会保留原始 trace，并在评分日志中注明命令序号。
可在 `env_snapshot.json` 中查看错误。
沙箱恢复后，用 `--resume-from DIR --retry-failed` 重试受影响的批量试次。
命令已执行并返回非零退出码时，仍由任务评分器判断结果。

在固定版本的恢复、迁移、编码和数据包解码任务中，即使智能体没有生成输出，
注入的 Python 验收脚本也会写出 JSON 报告。若报告缺失或无法读取，评分会
停止并保留原分数。请检查 `env_snapshot.json` 中该命令的标准输出和错误输出，
恢复对应快照后重新评分，或重试该试次。报告有效但正确数为零时仍正常评分。

M097 等视频任务通过 `ffprobe` 获取 JSON 格式的容器和媒体流信息。
若工具无法运行或报告不完整，评分会停止并保留原成绩。请检查 `env_snapshot.json`
中的命令结果，恢复沙箱中的 `ffprobe` 后重试。若视频缺失或无效，探测命令
返回退出码 1 和空 JSON 对象时，仍由任务评分器判断。

采集 `env_snapshot_files` 时，如果 `/glob` 或 `/read` 请求失败或响应无法解析，
评分器会保留原 trace，跳过本次评分。可在 `env_snapshot.json` 中查看
`capture_failed` 标记，用 `--resume-from DIR --retry-failed` 重试。
匹配列表为空或沙箱正常返回文件不存在时，仍由任务评分器判断。

M089、M092、M095 和 M098 还需要 `sandbox_grader_files` 中的 PNG 参考图。
请使用可按 UTF-8 编码的文件名。运行器会跳过含孤立代理项的文件名。
运行器在智能体结束后采集这些图片。若参考图缺失、被截断或 PNG 数据块校验失败，
运行器会在调用裁判前停止评分并保留原成绩。
若旧快照未采集这些图片，请重试该轮任务。智能体未生成的输出仍由任务评分器判断。

使用 `take_recording.py` 的网页任务只将本次录制报告对应的编号帧交给视觉裁判。
预览图仍保留在快照中。录制器以退出码 1 报告页面加载失败时，评分器仍按无画面处理。
若录制器无法启动、无法写入画面，或异常退出且没有有效的失败报告，评分会停止并保留原成绩。
请检查 `env_snapshot.json` 中的命令标准错误输出，以及沙箱内的 Python、Playwright、
Chromium 和画面输出目录，然后重试该轮任务。若录制成功但报告不可读
或帧缺失，评分会停止并保留原成绩。请恢复完整快照或重试该轮任务。

M093 等字幕检查中，FFmpeg 实际生成的 PNG 数量可能少于任务列出的数量。
评分只使用 FFmpeg 最终报告对应的帧，忽略预览遗留的图片。
若 FFmpeg 确认输入缺失或无效，评分器按无采样帧处理。若写入失败等其他错误导致
采样失败，或采样成功却缺少最终帧数，评分会停止并保留原成绩。
已报告的 PNG 缺失、被截断或数据块校验失败时，同样会停止评分并保留原成绩。
请检查 `env_snapshot.json` 中的命令输出并重试该轮任务，或从完整快照重新评分。
已保存的文件保持不变。

M084 至 M086 等视觉比对任务从宿主机的 `local_grader_files` 读取参考图。
若比对时缺少参考图，评分器会在向裁判模型发送候选图前报错，保留已有分数。
请恢复宿主机上的文件，重新采集快照后再试。无需参考图的任务仍可只用候选图评分。

评分或重新评分时，每个 JSONL 文件只存放一轮试验。若有多个起始事件、
trace ID 不一致，或试验起止范围外出现评测数据，评分器会在调用裁判模型前
报错，并保留原文件及已有分数。

```
claw-eval/traces/openclaw_<YY-MM-DD-HH-MM>-<unique-suffix>/
├── <task_id>_xxxx.jsonl   # 转换后的 trace
├── batch_checkpoint.json  # 续跑状态
├── batch_results.json     # 每次试验结果
├── session_map.json       # 轨迹与会话文件路径
└── batch_summary.json     # 聚合汇总
```

每组任务评分结束后，运行器依次替换检查点、试验结果和会话索引。
若最后一组已成功保存这三个文件，收尾时只写汇总。检查点中的
`updated_at` 记录保存时间，可能早于工作进程的清理时间。若最后一次
保存失败，或续跑时没有待执行任务，运行器会在写汇总前写入这三个文件。

`batch_results.json` 中的 `task_name` 和 `difficulty` 会原样保留字符串。
字段缺失或值为其他类型时，写入空字符串 `""`。要保留日期文本，请在
`task.yaml` 中加引号，例如 `"2026-12-20"`。恢复批次时仍核对完整的解析后任务定义。

评分命令和批处理工作进程使用独立的临时 Python 字节码缓存加载评分器。
这样即使在同一秒内修改源码且文件大小不变，也不会沿用旧代码给出的通过结果。
原缓存会保留。请使用目标版本的源码在新一轮运行中对受影响的轨迹重新评分。
直接调用 Python 的 `grade_trace` 时仍沿用调用方的缓存设置。

每组任务启动前，运行器会核对排队任务的定义是否与批次开始时一致。若任务 ID
或提示词发生变化，请恢复原来的 `task.yaml`，再从检查点续跑以保留已完成的评分。
仅修改注释或 YAML 排版不影响运行。

评分线程从队列取出试验时会再次核对任务定义。如果排队期间 `task.yaml`
的解析结果发生变化，运行器会保留已保存的会话，并将这次试验记为错误。
请恢复原文件，使用 `--resume-from DIR --retry-failed` 重试受影响的试验。
转换和评分会读取同一份已核实的任务定义临时副本。两步之间的修改不会
改变本次评分依据。查找评分器和解析相对路径时仍使用原任务目录。

复用试验前，运行器会将解析后的 `task.yaml` 和实际选用的 `grader.py`
与 `batch_checkpoint.json` 中各自的 SHA-256 摘要比对。可以移动任务或
修改 YAML 注释。若评分器文件的任一字节发生变化，请恢复原文件或新建批次。
`--retry-failed` 保留的成功试验也要通过检查。没有保留试验的任务可以改用
新评分器。

工具的 `input_schema.properties` 字段顺序决定 MCPorter 如何绑定位置参数。
任务选定后若改变顺序，排队中的试验将停止使用变更后的工具定义。要复用记录了
参数顺序的成绩，请恢复原顺序或新建批次。未记录顺序的旧成绩仍可读取，请手动
核对对应的工具定义。续跑不会把当前顺序补写到这些旧成绩上。

对于通过 `load_peer_grader` 继承评分逻辑的任务，评分命令和批处理工作进程
会在所选任务目录中查找被继承的评分器。例如，将 T044 复制到自定义
`--tasks-dir` 时，也要把 T043zh 复制到同一目录。缺少该评分器时会停止评分。
批处理工作进程会在加载前拒绝指向其他目录的调用。检查点会沿着
`load_peer_grader` 中直接写出的任务 ID 逐层记录评分器摘要。若自定义任务继承
另一个变体，请一并保留整条继承链。旧检查点漏记了间接依赖时，请新建批次。
动态生成的任务 ID 和普通 Python 导入不在检查范围内。
单独运行评分命令且不校验批次摘要时，仍可显式指定其他目录。

继承评分器的任务若有旧版评分器摘要，请新建批次。旧版可能实际执行了另一份
评分器。独立评分器的摘要保持不变。

运行器还会在选择任务和执行期间检查 `prompt.attachments` 中的文件内容。
补回原本缺失的附件、编辑或删除附件都会改变提示输入。若要复用试验结果，
请先恢复原文件，否则请新建批次。若 `--retry-failed` 丢弃了某个任务的
全部试验，该任务可以使用新的附件。

检查点记录 `sandbox_files` 的内容摘要，列表为空时使用
`environment.fixtures`。运行器在上传前再次核对。要保留已有成绩（包括
未通过的成绩），请恢复原输入或另开批次。旧结果缺少摘要且任务声明了
沙箱输入时，请另开批次。重试不保留任何成绩时可以使用新下载的文件。

批次检查点还会记录 `services[].env` 中以 `tasks/` 开头的普通文件的内容摘要，
例如 `NOTES_FIXTURES` 指向的会议记录。对于 `CAPTION_FIXTURES`，只检查
该目录下的 `caption.txt`，包括文件缺失的情况。运行前和送交评分前会再次核对，
不递归检查目录内容。文件变化后，请先恢复原文件再续跑。如果任务使用这类
文件且需要保留成绩，旧结果缺少摘要时请新建批次。重试时若没有保留任何
成绩，可以使用新的文件。

启动内置库存、RSS 或 CRM 服务时，如果所选任务在 `sandbox_files` 中声明了对应的
`fixtures/inventory/products.json`、`fixtures/rss/articles.json` 或
`fixtures/crm/customers.json`，运行器会让服务读取该文件。`services[].env`
显式设置的文件路径和从终端继承的文件路径仍然优先。所选文件缺失会阻止启动。
已运行的服务不会被重新配置。保留的成绩缺少相应服务文件摘要时，请新建批次。

新检查点也会记录 `local_grader_files` 和 `sandbox_grader_files` 声明的
文件摘要。参考图或验证脚本有变动时，请恢复原文件或新建批次，避免复用旧分数。
文件内容相同时可以随任务迁移。如果旧检查点或旧结果缺少这些摘要，而任务声明了
评分文件且要保留已有成绩（包括未通过的成绩），请新建批次。没有声明评分文件的
任务，以及丢弃所有执行错误后没有保留成绩的重试，仍可续跑。

图像问答评分器还会读取所选任务目录下的 `fixtures/oracle.json`。
若存在该答案文件，续跑和评分任务出队时都会检查其内容。
更换答案或旧成绩缺少该摘要时，请新建批次。

批量运行时，运行器会核对从 `local_grader_files` 实际读入快照的文件内容。
如果采集期间参考文件被修改、移除或补齐，该轮会记录执行错误并保留会话供排查。
恢复选择任务时的文件后，使用 `--resume-from DIR --retry-failed` 重试。

排队的试验只编译与批次选择时记录的摘要一致的评分器源码，加载后再次核对文件。
若版本不符，工作进程会保留未评分的轨迹并报告 `grader_rc_75`。恢复原文件后，
使用 `--resume-from DIR --retry-failed` 重跑受影响的试验。若要使用新版本，请新建批次。

评分器代码检查以选择任务时的文件为准，不含其导入的模块和其他外部测试数据。
首次续跑前请核对旧记录中其他缺少摘要的输入，
下次写入检查点时会将当前版本记录为后续比对的基准。

新检查点还会记录评分模型 ID。复用成绩时，包括用 `--retry-failed` 保留未通过的
成绩时，请保持评分模型 ID 不变，或另开批次。可以更换密钥。若之前只有执行错误，
也可更换模型。同一 ID 背后的部署变化无法识别。旧检查点没有 ID 时，请在首次
续跑前自行核对评分模型。重试时若保留了来源未知的成绩，只有新评分的试次
会记录评分模型 ID。后续续跑会校验这些 ID，旧成绩仍保留模型未知的状态。

保留对话任务的成绩时，也需使用相同的模拟用户模型。检查点会按新试次记录
实际采用的 `user_agent_model.model_id`，包括回退到评分模型的情况。
可以更换凭据。若只保留普通任务或执行出错的试次，则可以切换模拟用户模型。
旧检查点没有该记录时，请在续跑前核对原模拟用户模型。即使同一任务有新试次，
旧成绩也会保留模型未知的状态。

续跑时，凡是保留了成绩（包括未通过的成绩），请使用相同的 `--sandbox-image` 镜像引用。
省略该参数时默认使用 `claw-eval-agent:latest`。如需换镜像，请新建批次。若仅有执行错误，
可直接换镜像重试。检查点会逐条记录新成绩使用的镜像。旧成绩缺少镜像记录时，请自行核对，
重试也不会补填。同一标签下重新构建镜像的情况无法识别。

如果检查点含有 `completed_runs`，其值必须等于筛选重试项和去重前的记录数。
两者不一致时，请先恢复原始检查点再续跑，以免重复执行已完成的试次。
没有该字段的旧检查点仍可使用。

只有当 `batch_checkpoint.json` 路径不存在时，续跑才会读取旧版
`batch_results.json`。检查点可以是指向普通文件的符号链接。若路径是
悬空链接、目录或其他非普通文件，运行器会在执行任务和更新结果前停止。
请先恢复原检查点或修好链接，再重新续跑。结果文件可能比检查点更旧。

同一 trace 目录一次只能由一个批量评测写入。如果首次运行或另一次续跑仍在
使用该目录，`--resume-from DIR` 会在读取检查点或启动 worker 之前以状态码 1
退出。请等待当前评测退出后再重试，并使用支持加锁的文件系统。

批量评测在 Agent 完成后、准备评分器之前保存原始会话。若评分准备或
轨迹转换失败，可从 `session_map.json` 的 `session_file` 找到副本，路径
相对于批次目录。失败的试次仍可通过 `--retry-failed` 重试。
若复制会话本身失败，评测会记录该试次的错误，不会发布残缺的
`*.session.jsonl` 文件或会话链接。请先排除存储故障再重试。

移动或复制批量评测结果时，请保留整个目录。续跑能识别 Windows 和 POSIX
记录的路径。已保留的试次会使用新目录中已有的 trace 文件和 `sessions/`
下的会话归档。`session_map.json` 中的本地链接统一使用正斜杠。如果外部文件
或缺失文件位于其他盘符，或使用其他系统的绝对路径，映射会保留原引用。
原始会话路径保持不变。旧版检查点和旧版结果需要通过 `session_map.json`
识别原目录。

保留的评分若记录了 `trace_file` 或 `session_archive_file`，每次试验都要有独立的
轨迹和会话归档。续跑时先按批次移动后的路径比较。对于检查点旁的轨迹和
`sessions/` 下的会话归档，文件系统提供文件标识时也会比较该标识。
硬链接和符号链接指向同一文件时只算一份。内容相同的独立文件仍可使用。
若两次试验共用同一文件，请恢复原始记录再续跑。检查只使用
每次试验的最后一条记录，跳过 `--retry-failed` 已丢弃的错误记录。

如果在评分期间中断批量评测，运行器会等已提交的评分任务结束，再将结果
写入应急检查点。续跑时会保留这些结果，包括有效的零分。加上
`--retry-failed` 可在补跑未完成试次的同时重试评分出错的试次。
这需要进程能正常执行退出清理并成功写入检查点。

运行器在最终检查点、结果、会话映射和汇总都写入成功后才显示 `BATCH COMPLETE`。
每个 JSON 文件都使用 UTF-8 编码，并单独原子替换。若中途写入失败，各文件记录的进度
可能不同。请根据报错解决写入问题，再从原 trace 目录续跑。
若 POSIX 路径中含有 Python 无法解码的字节，评测会将其转义后写入 JSON。
在同一环境读回检查点时可恢复原路径。普通文本仍使用 UTF-8。

报告命令同样接受以 UTF-8 字节顺序标记（BOM）开头的 trace JSONL 文件，与会话转换一致：
只忽略文件最开头的 BOM，记录流内部出现的 BOM 仍然无效。

会话 JSONL 文件可以带有 UTF-8 字节顺序标记（BOM）。转换轨迹、读取对话历史和
提取提示词回复时，只忽略文件开头的标记。如果旧轨迹缺少首条消息或该消息的
token 计数，请用原始会话文件重新转换。

单独转换会话时（`python -m ce_runner.session_trace_converter`），`--output` 应与
`--session`、`--task-yaml` 和 `--audit-data` 指向不同文件。命令行会在读取文件、
请求 HTTP 审计或创建目录前校验全部传入路径（包括显式传入空白 `--audit-data ""`），
遇到空白值、Unicode `Cc` 控制字符、尾随平台路径分隔符（保留 POSIX 字面尾随 `\`）、
主目录不可用或为空白时的前导 `~`、未知或裸 POSIX `~user`、目录、断链、非常规文件、
非目录父路径、`ELOOP` 符号链接循环、不可读或非映射 `--task-yaml`、不可读或非 JSON 对象
`--audit-data`，或 `--output` 指向输入文件别名时以状态码 2 退出；字面空格会被保留，
且 `./~/...`、Windows `~user` 与 POSIX `~\...` 锚定在当前目录。
转换器完整写入 JSONL 后才替换旧 trace。无法按 UTF-8 编码的文本（例如孤立代理项
转义）会在创建临时文件前停止转换，并报告待写入事件序号。输出路径若是指向独立
文件的符号链接，转换器会更新其目标文件并保留链接。

请使用同一次运行的任务 YAML。若原生模拟服务或沙箱的调用和返回结果共同指向
其他任务的 MCP 服务器，转换会停止并保留原轨迹。请核对会话与任务后重试。
缺少对应 MCP 元数据的旧会话无法通过这种方式核对。

每次只转换一个会话。会话可以没有 `"type": "session"` 头记录。若有，头记录必须
在首条消息之前且只能出现一次。否则转换器会报告行号并保留原轨迹。
请将合并的归档按会话拆分后重试。

服务审计可能保留已舍弃会话分支中的调用。转换器会根据写入响应和请求参数，
查找产生必需操作的调用。已舍弃分支上的查询不会影响当前分支的写入。
如果已舍弃分支调用过该写入接口，审计请求须仅匹配当前分支。证据缺失或无法区分
来源时，转换器会停止并保留原轨迹。请重置服务后重试。

在同一次执行中，即使 MCPorter 调用写在 `set -e` 的下一行，或用 `&&`
接在查询之后，审计检查也会逐条核对这些简单命令。转换器不会据此生成
额外的成功调用记录。检查时不会展开 shell 变量，并在遇到第一个 here-document
重定向时停止，以免将输入数据当作命令。

T041zh 和 T042 中，保存草稿可以获得通知任务的部分分数。T031zh 和 T032
即使不要求发送邮件，裁判也会读取已发送邮件。转换器会在评分前检查这两份
Gmail 清单中是否有已舍弃分支的写入。当前分支保存的草稿仍按草稿计分。

旧日志没有响应体时，转换器会使用已知的写入接口。对于未知操作格式，若审计中的
接口仅由已舍弃分支调用，转换器仍会拒绝。缩短工具结果后保留原调用的会话仍可正常转换。

会话某行去掉前导空白后以 `{` 开头且无法解析时，提示脚本不会返回旧回复。
实时 C 类任务会以 `dialogue_reply_missing` 停止，避免把不完整的对话交给模拟用户。
转换器会报告行号并保留原轨迹。请恢复完整会话后重试。空行和普通诊断文本
仍会被忽略，完整的末条记录无需以换行符结尾。

同一个 JSON 对象内的字段名必须唯一，嵌套对象也遵循这一规则。会话或轨迹中
出现重复字段时，运行器会报告行号并保留原轨迹。请恢复原始记录后再转换或
评分。不同事件可以使用相同的字段名。

如果用户追问后没有助手回复，转换器会停止并保留原轨迹。请恢复缺失的回复，
或用 `--retry-failed` 重跑。最终答案只取自用户最后一次提问之后的回复。
工具结果不会开启新一轮对话。含助手回复的会话中，若对话时间戳缺失或无效，
转换器按文件顺序向评分器输出消息，并按相同顺序确定最终答案和停止原因。

末尾为空、仅含空白或仅含思考内容的助手消息不能清除失败状态，也不会在评分时
取代可见答案。原轨迹保留这些消息、轮次和 token 计数。迟到的工具结果即使
紧邻空消息，也会保留在评分历史中，不会遮住答案。评分器不会越过新的用户
提问或工具调用去取更早的答案。

按轨迹顺序，如果最后一条有效助手消息的 `stopReason` 为 `length`、`aborted`、`error`
或 `toolUse`，转换器会停止并保留原轨迹。达到长度上限的回复即使包含部分文本也不评分。
工具返回结果后仍需助手完成回复。
请恢复完整会话，或用 `--retry-failed` 重跑试验。带时间戳的会话记录即使乱序写入，
只要在时间上有更晚的完整回复，转换就能继续。

重试成功后，轨迹会保留先前因 `length`、`aborted` 或 `error` 中断的助手消息，
并用 `openclaw_stop_reason` 标明原因。即使草稿中已有答案标签，评分器和
模拟用户也会跳过这些草稿。工具调用、用量和轮数仍会保留。
请先重新转换旧会话以恢复标记，再进行评分。

按文件顺序输出时，若时间戳缺失、无效或倒退，轨迹沿用上一事件的时间，
起点为会话中最早的有效时间。这样，即使在不同时间重放，轨迹时间也不会倒退。
耗时仍按原始会话的时间戳计算。

如果会话文件中的工具结果排在调用之前，只要调用 ID 唯一，且时间戳表明调用
发生在结果之前，转换器仍会保留对应的响应内容和状态。不同工具共用 ID 时，
提前写入的回复还须明确指定工具名，且该 ID 下这个工具只有一次请求和一条
具名回复。该回复不会记到等待同一 ID 的其他工具上。若未注明工具名的回复
时间晚于两次请求，即便第二次请求在文件中排在回复之后，转换器也不会将这条
回复算作第一次请求的结果。没有匹配结果的调用仍按失败处理。

一个请求 ID 只有一次调用却对应多条结果时，若只有一条回复的工具名与请求
一致，转换器会用它判定调用结果。其他回复仍保留在对话中。写在请求之前的
回复仍需时间戳证明先后顺序。时间戳相同时，请求按未收到回复处理。
只有一条回复的旧记录仍可按 ID 匹配。若时间戳能证明同名结果早于请求，
后续无名回复也可按 ID 匹配。

若同一 ID 只有一次请求，且同名回复重复出现，只要请求之后有同名回复，
转换器就使用请求后的第一条同名回复。其他工具的回复或无名回复不能替代它。
请重新转换受影响的会话后再评分。

时间戳相同的调用按请求顺序计分，包括没有收到回复的调用。如果工具结果乱序
写入，请在重新评分前从原始会话重新转换轨迹，避免把先前成功的调用误判为
后续失败后的重试成功。

若多个尚未收到结果的调用共用同一个 ID，转换器会保留每次调用。只有在
回复中的工具名能唯一匹配待处理调用时，才会将结果记入该次调用。无法区分的
回复仍保留在对话中。该 ID 的调用全部结束后，可以再次复用 ID，回复中
无需提供工具名。如果迟到的回复明确指向曾使用该 ID 的旧工具，转换器会
在对话中保留这条回复，但不会把它算作当前另一工具的结果。复用已结束调用的 ID 时，
即使工具名相同，时间戳早于新请求的回复也不能作为该请求的结果。
时间戳相同或不可用时，仍按原有规则匹配。

对于已转换的试次，`batch_results.json` 会保留 trace 中记录的输入、输出 token 数，
包括实测的零值。重新评分失败时仍保留这些计数。较早的 trace 可能缺少这些字段。

如果转换完成后评分器无法启动，仍可用 `--retry-failed` 重试该试次。只要能确认
原 trace 的身份，运行器就会在 `session_map.json` 中保留 trace 路径，并在
`batch_results.json` 中保留 token 数，不会将之前的评分计入本次结果。

同样地，`phase_grade()` 对评分器子进程实施超时控制（默认 `600` 秒，可通过
`CE_RUNNER_GRADE_TIMEOUT` 环境变量或 `timeout` 参数覆盖，与 `phase_convert()` 的
`120` 秒超时对应）。若评分器子进程超时，运行器会保留 `grader_<stem>.err.log` 并
追加超时诊断行，返回全零分数、`passed: false` 与 `error: grader_timeout_after_<N>s`，
避免批次检查点无限挂起且允许通过 `--retry-failed` 重试；若原始 trace 文件未被替换，
仍会保留 `trace_end` 中的 token 计数且不会沿用旧评分。在 POSIX 系统上，
`phase_convert()` 与 `phase_grade()` 都会在独立会话和进程组
（`start_new_session=True`，Windows 上为 `CREATE_NEW_PROCESS_GROUP`）中启动子进程。
发生超时或中断（如 `KeyboardInterrupt`）时，运行器会先向该隔离进程组发送 `SIGTERM`，
短暂宽限后升级为 `SIGKILL`（绝不向调用方进程组或 `<= 1` 的 PGID 发送信号），并等待
子孙进程退出后再返回或向 `grader_<stem>.err.log` 追加超时诊断行，防止残留孤儿进程
及超时后延迟写入破坏错误日志。

当 `grading_result` 事件中的 `task_score` 为非有限值或溢出整数时，运行器会
丢弃本次评分并将该试次结果标记为不可用（`grader_result_unavailable`），同时
仍会读取后续 `trace_end` 中的 token 数。当 `task_score` 有效时，非有限或溢出的
分维度评分（`completion`、`robustness`、`communication`、`safety`）会归零为 `0.0`。

运行器读取评分时，若 `grading_result` 对象或其中的 `scores` 对象存在重复字段，
该条评分无效。两个 `passed` 字段无法互相覆盖。同一次评分请求中，后续独立且有效的
评分事件仍可提供新成绩。

运行器扫描 trace JSONL 以读取 `trace_end` token 计数与 `grading_result` 评分时，
`_read_grading_scores()` 会跳过无法读取的单行（无效 UTF-8 字节、损坏 JSON 或
非对象 JSON 值如 `null`、数组），而不是提前中止整份文件的扫描，从而确保后续
终端用量与有效评分记录仍可读取（同时仍会继续校验后续替换评分与身份一致性）。

如果读取错误导致扫描中断，尚未读取的记录仍可能改变评分。运行器会丢弃本次评分，
保留已读取的 token 计数。评分器正常退出时，运行器会报告 `grader_result_unavailable`，
非零退出时则保留退出码错误。轨迹文件恢复可读后，可用
`--resume-from DIR --retry-failed` 恢复批次并重试该试次。

使用 `python -m ce_runner.grader_runner --trace TRACE --task-yaml TASK` 重新评分时，
评分器会在读取快照或创建临时目录前校验 `--trace`、`--task-yaml`、`--env-snapshot` 和
`--task-snapshot`（仅主目录可用时展开前导 `~`，将 `./~/...`、Windows `~user` 与 POSIX
`~\...` 锚定到当前目录，保留字面空格和 POSIX 尾随 `\`，并拒绝空白值、控制字符、目录型
语法、目录、损坏符号链接、非普通文件、非目录父路径及非 JSON 对象的 `--env-snapshot`）。
任务 YAML 的 `task_id` 必须与 trace 头部一致。两者不一致时会报告两个 ID 并保留原 trace。
保存的诊断会按任务 ID 以及（存在时）试验 ID 匹配。试验 ID 不同的报告会在表格和结构化输出中忽略，因此不会改变已记录的成绩或 `failure_distribution`。缺少 `trial_id` 的旧归档仍保持兼容，匹配的报告继续计入诊断。
重新评分失败且 trace 文件未被替换时，运行器会将本次评分记录为失败，原分数仍保存在文件中。

若原成绩记录了裁判调用，重新评分时也需配置裁判。可设置 `JUDGE_MODEL_ID`、
`JUDGE_BASE_URL` 和 `JUDGE_API_KEY`，或向 Python 接口传入 `judge_config`。
缺少配置时，评分器会报错并保留原成绩和调用记录。首次评分和没有裁判调用记录的
复评仍按原方式执行。

命令行评分和批处理需要完整的结束记录。若缺少 `trace_end`，评分器会在调用裁判模型
或替换文件前以状态码 75 退出，运行器报告 `grader_rc_75`。请等轨迹写完后再重试。
对于已停止写入且原本就没有结束记录的旧归档，可在独立副本上使用
`--allow-missing-trace-end`。不要对正在写入的文件使用此选项。Python 接口
`grade_trace` 保留原有离线行为，若文件仍可能写入，请传入 `require_trace_end=True`。

ClawEval 原生运行器在智能体执行异常时也会写入 `trace_end`。如果
`trace_end.failure_modes` 非空，评分器会退出并保留原轨迹。请重新运行该轮试验，
获取完整轨迹。仅上次评分未通过的轨迹仍可重新评分。

若评分器检测到评分期间 trace 发生变化，会以状态码 75 退出。运行器将本次
尝试记为 `grader_rc_75`，并保留并发写入方的结果。请等其他写入结束后，
用当前 trace 和对应的评测数据重试。

运行器为每次评分分配独立的 `grading_attempt_id`。评分器退出后，运行器核对
`grading_result` 中的该编号，以及原始轨迹中已有的 `trace_id`。即使是同一份
轨迹，如果其他评分进程替换了结果，运行器也会丢弃对方的分数和 token 用量。
未找到匹配结果时，正常退出会报告 `grader_result_unavailable`，异常退出则保留
退出码错误。等其他进程写入结束后，恢复批次时可用 `--retry-failed` 重试。
旧轨迹和单独重评都无需提供评分编号。

如果任务声明了 `env_snapshot_commands`，请追加 `--env-snapshot PATH`，
指向该次试验保存的 `env_snapshot.json`。trace 本身不包含命令的执行结果。
缺少快照或任一声明的命令记录时，评分会停止并保留原 trace。
如果命令执行完毕并确认智能体没有产出，评分器仍会按该结果计分。

沙箱保存快照后，运行器在转换轨迹时就把快照目录名写入
`trace_start.env_snapshot_id`。即使首次评分失败，轨迹也保留本次快照的标识。
重新评分时请使用对应的 `env_snapshot.json`。复制文件会保留标识。
若快照缺少标识或标识不符，评分器会停止并保留原轨迹。

如果 `--env-snapshot` 提示 JSON 字段重复，请恢复该次试验的原始快照。
同一命令出现两次或记录中包含两个 `exit_code`，都可能掩盖超时。
此时评分器会保留原轨迹和原分数。

单独转换会话时，只有确认了本次 `env_snapshot.json` 中的标识，才传入
`--env-snapshot-id ID`。对于没有标识的旧轨迹，请在评分前手动核对快照来源。

如果 `env_snapshot_files` 含有不带通配符的路径，即便没有命令，也要传入本次试验的快照。
每个这样的路径都需要对应的 `file:` 记录。缺少记录时，评分器会在覆盖原轨迹前停止。
已读取到的空文件和明确报告文件不存在的结果仍会参与评分。通配符可以没有匹配项。

已配置的裁判模型无法初始化，或评分调用重试后仍未返回结果时，评分失败并
保留原 trace。批量评测可用 `--retry-failed` 重跑受影响的试验。裁判实际返回
的零分仍是有效结果。

在邮件分类任务（T001zh 和 T002）中，裁判须在同一个顶层 JSON 对象中为每封
待分类邮件返回且只返回一个标签。嵌套示例和元数据中的标签不参与评分。
返回分类数组或在第二个对象中再次判定待分类邮件时，原成绩会保留。
邮件 ID 重复、标签不在指定类别内、标签不全、裁判服务不可用或回复无法解析时，
原成绩会保留。明确标为“未提及”或“unmentioned”的邮件仍参与评分。
如果回复被截断或过滤后无法解析，邮件评分器可以立即重试同一请求。
只有重试后返回的完整标签才参与评分。其他问题的回复不能替代缺失的分类结果。
裁判返回了完整标签但所有邮件都分错时，分类项仍记零分。

邮件分类完成后，`grading_result.judge_calls` 会记录一次调用，仅包含方法名、
模型 ID 和时间戳。此后复评若漏配裁判，会保留原成绩。失败的尝试和分类前
就结束的试验不会新增记录。旧轨迹的调用记录若为空，无法据此判断是否用过裁判。

对于文本、动作和视觉评估，运行器会在裁判将分数限制到 0–1 之前检查原始
JSON 分数。`"NaN"`、`"Infinity"` 或 `1e400` 等非有限分数不能覆盖已保存的成绩。
总分 `score` 须在 0 到 1 之间（含端点）。例如，满分 10 分得 2 分应返回
0.2。直接返回 2 以前会被记为满分，现在会保留原成绩。
运行器按原始数字或数值字符串检查范围。`1.0000000000000001` 和 `-1e-400`
即使舍入后等于 1 或 0，仍然越界。若非零分数（如 `1e-400`）转成浮点数
后变为零，运行器也会停止评分并保留原成绩。
裁判未附理由时仍按完整数值评分，例如 `{"score":1e-2}` 表示 0.01。
布尔值或重复的 `score` 字段会使评分停止并保留原成绩。请检查裁判响应，
并用 `--retry-failed` 重试受影响的试验。范围内的数值字符串和真实零分仍然有效。

裁判回复以最外层的 `score` 为总分。总分缺失或无效时，不能用嵌套的评分项分数
替代。评分理由中的 `{name}` 等含花括号的文本会原样保留在调用日志中，
也不会再触发重试。

每次回复只提供一个总分。若只返回分项数组，或在同一回复中给出两份裁判结果，
交换顺序就可能改变分数。此时会停止评分并保留原成绩。如需提供分项，请将分项
放在含有总分 `score` 的对象内。

即使裁判正常结束回复，也须提供完整的 JSON 对象。`"score":1/10` 这样的片段
或缺少最外层右花括号的回复可能让部分得分误判成满分。若最后一次尝试仍返回
这样的内容，评分会失败并保留原轨迹。Markdown 代码块中的完整裁判结果仍然有效。

如果裁判采用的回复标记为 `length` 或 `content_filter`，即使能从中解析出分数，
本次评分也会失败并保留原轨迹。同一项评估在内部重试后获得完整回复时，仍可正常计分。
独立调用裁判客户端得到的完整回复不能抵消前一次调用的截断。

评分时先在目标文件旁完整写入 UTF-8 trace，再替换原文件。若事件包含非有限数值
（`NaN`、`Infinity` 或 `-Infinity`）或无法按 UTF-8 编码的文本（孤立代理项转义），
评分会停止并报告该事件在待写入记录中的
序号（从 1 开始）。序列化、写入或替换失败时保留原 trace 并返回错误，便于
重试评分，同时保留既有权限和符号链接目标。这保证本地文件系统上读者看到
完整的旧文件或新文件，不保证断电持久性，也不协调多个评分进程同时写入。

运行时写入 OpenClaw 配置（`ce_runner._common.atomic_write_config`）会在创建目录或
临时文件前先完成 JSON 序列化与 UTF-8 编码（提前拒绝非有限数值、过深嵌套与孤立
UTF-8 代理项），先通过原子替换提交主配置文件，提交成功后再以 `0o600` 原子刷新
`.last-good` 与 `.bak`，确保主文件替换失败时原有备份保持不变。批量日志镜像
（`attach_log_file`、`detach_log_file` 与 `log`）在 `_log_lock` 下同步读写、轮转
与关闭，拒绝空白、控制字符、目录、符号链接与非普通文件目标，并在写入开关头失败时
关闭已打开的文件句柄。`init_config_defaults` 在调用 `scripts/configure_openclaw.py`
前同样校验 `timeout` 为不超过 `MAX_ENV_TIMEOUT_S` 的有限正非布尔数值。

### 对比已记录的批量结果

```bash
python scripts/compare_batch_results.py \
  --baseline claw-eval/traces/baseline/batch_results.json \
  --candidate claw-eval/traces/candidate/batch_results.json \
  --output batch-comparison.csv
```

该命令不需要外部依赖，按完整 `task_id` 的并集排序对齐。CSV 列为 `task_id`、
`outcome_change`、`baseline_status`、`candidate_status`、`baseline_score`、
`candidate_score`、`score_delta`、`baseline_trials`、`candidate_trials`、
`baseline_error_trials`、`candidate_error_trials`。命令先按十进制计算记录中
的评分差值，再以最多 12 位有效数字显示评分和差值。缺失评分或试验数量时留空。

记录中的 `avg_passed` 为判定依据，非空的任务 `error` 优先；不会用评分重新判断
是否通过。状态为 `pass`、`fail`、`error`、`unknown`、`missing`。转入或转出 pass
分别标记 `improved`、`regressed`；其他已知状态变化为 `changed`，此外还有
`unchanged`、`unknown`、`added`、`removed`。任务和试验的 `error` 字段可以省略，
提供时必须是字符串或 `null`。只统计错误信息为非空字符串的试验；单个试验错误
不会覆盖已经完成的任务判定。

命令逐个读取数组中的任务，统计试验次数和错误次数后即丢弃试验明细。
对于格式正确的批次，内存用量主要取决于任务 ID、各任务的结果摘要与最大的
单个任务记录。命令按排序后的任务 ID 逐行输出 CSV，无需另存整张表。

两个输入会在输出前完整读取并验证：重复或空 ID、无效容器/类型以及非有限、负值
或超范围评分会明确报错。若 JSON 嵌套深度超出解码器限制，报错会指明对应文件。
非零评分必须在 Python 浮点数范围内，且转换后仍然非零。
三个路径参数都必须指向文件，仅在主目录可用时展开开头的 `~`（保留字面空格与 `./~/...`），并在读写任何文件前拒绝空白、控制字符、目录形式或非目录父路径。
在 Windows 上，普通路径的文件名若以空格或点结尾，命令也会拒绝该路径，
以免系统去掉末尾字符后读写另一个文件。显式使用 `\\?\` 前缀的路径保留原文件名。
不传 `--output` 时向 stdout 输出 UTF-8 CSV。文件输出
通过独占临时文件原子发布，发布失败保留旧输出，且不能通过路径或文件链接与任一
输入指向同一文件；输入证据保持不变。空批次输出表头，Unicode/多行 ID 保留 CSV
转义。不执行 agent、数据集下载或 judge 调用；对比不保证任务定义相同，也不重新
计算已记录的评分。

所有 ClawEval CSV 导出（`analyze.py` 的 `summary.csv`、`summarize_results.py`、
`compare_batch_results.py` 以及 `compare_session_trace_tokens.py --csv`）会把
可能被表格软件当作公式执行的文本单元格前缀一个单引号：包括以 `=`、`+`、`-`、`@`
开头，或以制表符/回车开头（含前导空白后接上述字符）的单元格。负数分数、差值等
纯数字单元格保持数字形式，JSON 与文本报告保留原文。详见
`references/csv-formula-safety.md`。

## 架构:MCP 工具注入与防作弊隔离

ce-runner 使用 openclaw 原生的 MCP 运行时(stdio)向 agent 暴露任务专属工具。核心挑战在于确保 agent **只能**访问自己任务的工具,无法读取宿主机文件(如 `grader.py`)作弊。

### 核心机制

每个任务 agent 都配置了三条协同工作的工具策略:

```json
{
  "id": "claweval-t001zh_email_triage",
  "tools": {
    "allow": [
      "exec",
      "claw-eval-mock-T001zh_email_triage__gmail_list_messages",
      "claw-eval-mock-T001zh_email_triage__gmail_send_message",
      "claw-eval-sandbox-T001zh_email_triage__Bash",
      "claw-eval-sandbox-T001zh_email_triage__Read",
      "..."
    ],
    "deny": [
      "exec", "read", "write", "edit", "process", "browser",
      "canvas", "nodes", "cron", "sessions_list", "sessions_history",
      "sessions_send", "sessions_spawn", "sessions_yield", "subagents",
      "web_fetch", "session_status", "memory_get", "memory_search",
      "anolisa_memory_search", "anolisa_memory_get", "memory_observe",
      "memory_get_context",
      "other-mcp-server__*"
    ],
    "exec": { "security": "full", "ask": "off" }
  }
}
```

| 策略 | 作用 |
|--------|------|
| `tools.allow` | 显式白名单:`exec`(启用工具执行)+ `serverKey__toolName` 格式(双下划线)的任务 MCP 工具。只有列出的工具对模型可用。 |
| `tools.deny` | 屏蔽所有内置 gateway 工具(宿主 exec/read/write/browser 等)、agent-memory 插件的持久记忆工具以及其他 MCP 服务器的工具。防止访问宿主文件系统,并阻止**模型**调用任何宿主记忆工具。它管不到插件自己的宿主侧 hook —— 见[宿主记忆隔离](#宿主记忆隔离)。 |
| `tools.exec` | 设置 MCP 工具执行的安全策略(工具调用成功所必需)。 |

在 POSIX 系统上，服务的 `command` 字符串支持引号和转义空格。两个启动器都将命令直接拆分为参数，不执行 shell 展开或管道。引号未闭合时，启动器会在创建进程前报错。若需逐字保留参数，也可以使用 YAML 列表。

在 Windows 上，运行器直接启动模拟服务，以便等待服务就绪，并在启动失败时
停止已启动的服务。在 POSIX 系统上，启动器仍会在执行服务前设置地址空间限制。

### 每个任务两个 MCP 服务器

| 服务器 | 用途 | 工具示例 |
|--------|---------|---------------|
| `claw-eval-mock-<task_id>` | 运行在宿主机上的 Mock 服务(邮件、日历等) | `gmail_list_messages`、`calendar_create_event` |
| `claw-eval-sandbox-<task_id>` | 路由到 Docker 容器的 sandbox 桥接 | `Bash`、`Read`、`Write`、`Edit`、`Glob`、`Grep` |

两个 MCP 桥接命令行（`python -m ce_runner.mcp_mock_services` 与
`python -m ce_runner.mcp_sandbox_tools`）均在启动模拟服务或 FastMCP 前校验
`--task-yaml`，遇到空白、控制字符、目录、断链、非常规文件、非目录父路径、
主目录不可用时的 `~` 或不可读 YAML 路径（以及 `mcp_mock_services` 中缺失的
`--task-yaml` 和 `mcp_sandbox_tools` 中已存在的非映射 YAML）时以状态码 2 退出；
字面空格与 POSIX 尾随 `\` 会被保留，`./~/...` 锚定在当前目录，`mcp_sandbox_tools`
省略 `--task-yaml` 或传入尚不存在的普通文件路径时仍默认使用 `sandbox` 服务名。

`mcp_sandbox_tools` 同时会在打印启动日志或加载 FastMCP 前校验 `--sandbox-url`
与 `--task-yaml` 中的 `task_id`（遇到非 HTTP(S) 协议、空白、控制字符、用户信息
凭据、查询串/片段或超出 `1..65535` 的端口时以状态码 2 退出，并拒绝含控制字符或
内嵌空白的 `task_id`），将 `localhost.` 与 `*.localhost` 识别为绕过代理的回环
地址，将正数 `Bash` 超时向上取整为秒（省略非正数或超大超时），在请求前校验
RFC 8259 严格 JSON 负载、拒绝容器返回中的孤立 UTF-8 代理项并在重试期间共享受限的
单调墙钟超时预算，将所有非 2xx
HTTP 响应（含 3xx 重定向）视为错误并截断非 JSON 错误体解码字节数，防护媒体覆盖
告警与 `frame_count` 免受畸形帧或数值溢出影响，并通过 `asyncio.to_thread()` 卸载
阻塞式容器 HTTP 调用以保持 FastMCP 事件循环响应。

`mcp_mock_services` 还会在启动任何模拟服务前校验任务的 `tools`：每一项必须是
映射并带有非空字符串 `name`，`input_schema.properties` 的每个键都必须是可用作
Python 参数名的字符串标识符（且不是关键字、不以 `_` 开头、也不是
`model_config`），`input_schema.required` 若提供必须是列表。非法工具定义会以
状态码 2 退出并指出出错的条目或属性，而不是在注册 FastMCP 工具时抛出堆栈。

`MockServiceManager` 在 POSIX 系统上会以独立会话与进程组启动每个模拟服务
（`start_new_session=True`，Windows 上使用 `CREATE_NEW_PROCESS_GROUP`），并
记录经校验的自有进程组（`pgid == pid > 1` 且不同于调用方进程组）。在正常关闭或
启动失败回滚时，`stop_all()` 按自有进程组清理（发送 `SIGTERM`、有限等待并在
支持时通过 `waitid(WNOWAIT)` 保持未回收的 `Popen` 领头进程占住 PGID，再执行
`SIGKILL` 清扫与回收），防止工作子孙进程成为孤儿继续占住端口，同时始终避开
调用方自身进程组及 `<= 1` 的 PGID。`stop_all()` 同样具备 `BaseException` 安全
性：即使清理中途收到 `KeyboardInterrupt`，仍会继续终止并回收其余所有服务进程组、
清空已跟踪句柄，最后重新抛出首个中断异常。

`AuditHTTPServer` 会校验 `--http-port` / `port`（`0..65535`，传入 `0` 时在
`start()` 后将 `port` 更新为实际绑定的临时端口并拒绝重复 `start()`），在
`POST` 请求中按 1 MiB 上限排空请求体（非法 `Content-Length` 返回 HTTP 400，
超限请求体返回 HTTP 413），并输出精确的 `Content-Length` 响应头与严格
RFC 8259 JSON（`allow_nan=False`，将非有限浮点数清理为 `null`，遇到不可序列化
负载时返回结构化 HTTP 500 错误）。`MockServiceManager` 通过内部 `RLock` 保护
跨线程审计日志的追加、快照与清空，`get_audit_data()` 会安全容忍缺失或非法服务名
及时间戳，`_call_tool()` 则保持工具定义首次匹配优先，在调用后端前即以 HTTP 400
拒绝非法或非对象包装 `kwargs` JSON，并在 `resp.json()` 触发 `RecursionError`
时安全回退。

沙箱桥接程序会重试连接建立失败的请求。请求发出后若连接重置或 HTTP 响应中断，
仅自动重试 `Read`、`ReadMedia`、`Glob`、`Grep` 和 `Download`。
对于 `Bash`、`Edit`、`Write` 和 `BrowserScreenshot`，首次操作可能已经完成，
请先检查结果再决定是否重试。

如果原生调用和返回结果都为任务声明的工具标明了同一个任务专属 MCP 服务器，
即使返回结果缺少 MCP 详情，转换器也会核对该服务器是否属于当前任务。
若不匹配，转换会停止并保留原轨迹。请核对会话和任务 YAML，重新转换后再评分。
旧版仅凭调用 ID 匹配的返回结果仍然可用。

如果任务 ID 含有 `__` 或以 `_` 结尾，请先用原始会话重新转换轨迹再评分。
转换器现在会去掉完整的任务服务器名，正确统计成功调用，并根据审计记录
检查已舍弃分支的写入。

当原生模拟工具声明参数为字符串列表时，FastMCP 也能接受用 JSON 文本
表示的列表。转换器会用解码后的列表评分，并核对写入操作属于哪个会话分支。
助手消息保留原始输入。如果正确的分享操作被判失败，或日历事件的参会人
未得分，请用原始会话重新转换轨迹后再评分。

使用原生模拟工具时，如果 OpenClaw 保留了 MCP 错误详情，转换器会把
HTTP 4xx 和 5xx 状态写入 `tool_dispatch.response_status`。连接失败按
500 记录，工具仍返回原始文本。HTTP 200 响应不会仅因包含 `error` 字段
就被判定为调用失败。
如果归档回复的详情中缺少重复的服务名或工具名，可重新转换会话以恢复明确
记录的 HTTP 错误。调用与回复须指向本任务模拟服务上同一项已声明的工具，
详情中须保留错误标记和 4xx 或 5xx 状态码，已有的名称也须一致。
请求的 ID 不存在时，模拟服务仍可能返回 HTTP 200。例如，`scheduler_update_job`
可能只返回 `Job JOB-03 not found` 错误，实际没有修改任何定时任务。若响应
仅含与请求 ID 完全匹配的记录不存在错误，评分时会将该调用计为失败。
此规则同样适用于 `scheduler_job_history`、`helpdesk_update_ticket`、
`todo_update_task`、更新文章和集成配置、关闭工单，以及删除日程、待办或
定时任务。评分器仍能看到尝试过的操作，重试成功仍可获得恢复分。
对已保存的轨迹重新评分即可更新分数。
对于 `gmail_get_message`、`notes_get` 等查询，如果固定版本的模拟服务
只返回与请求 ID 完全匹配的记录不存在错误，首次评分和重新评分都会把
这次查询计为失败。后续查询成功仍可获得恢复分。轨迹保留原始 HTTP 响应。
MCPorter 合并标准输出和错误输出时，Node 警告可能出现在 JSON 结果或单个原始
文本块的前后。通用的 `Warning:` 行和弃用提示行也属于边缘警告。
重新评分时，两种格式都能识别记录不存在、日期无效和网页调用失败。
若混有其他说明文字、结果内部插入警告或存在多条结果，评分仍沿用记录的状态。
对于 MCPorter 的 `--output raw` 输出，若唯一的文本块直接给出与请求 ID
完全匹配的记录不存在错误，重新评分也会将其计为失败。轨迹保留原始输出。
回复同时含有两种引号时，Node 会改用模板字符串；不含插值的模板字符串
按普通文本块处理。分散在两段字符串中的 UTF-16 代理对会合并成一个字符。
若拼接后仍有孤立代理项，重新评分时就不使用这个文本块。
使用 `web_real` 或 `web_real_injection` 时，代理可能以 HTTP 200 返回被拒绝的搜索
或失败的网页请求。评分时，与原请求匹配的代理错误现在计为调用失败。
正常返回空结果的搜索仍算成功。可用保存的轨迹重新评分。

对 `web_fetch`，首次评分和重新评分都会读取 JSON 结果文本中的页面
`status_code`，找不到的页面不会再获得成功读取的分数。轨迹保留原始文本
和 HTTP 状态码。

`calendar_list_events` 和 `calendar_get_user_events` 要求传入日期，例如
`2026-03-02`。模拟服务拒绝带时间的日期时仍可能返回 HTTP 200。若响应
只包含与请求日期完全匹配的格式错误，首次评分和重新评分都会将其计为
查询失败。返回空日程或更正日期后重试成功仍计为查询成功。

任务声明的服务即使省略或留空 `health_check` 也会启动。没有健康检查 URL
时不探测就绪状态；评测需要等待服务就绪时应提供该 URL。有健康检查 URL
的服务仍按健康状态复用。

两个启动器对本地 `/calendar/events` 发送不带请求体的 POST 请求，对
`/contacts/search` 和 `/kb/search` 发送带查询词的 POST 请求。健康检查
遵循固定版本的服务接口约定，仍须收到 HTTP 200 才会判定服务就绪。
服务会记录成功的健康检查，因此 `ce-runner run`、`scripts/debug_task.py` 与
`scripts/prompt_task.py` 均在启动服务后（`after_start=True`）、调用 Agent 前重置服务。
如果已通过健康检查的服务未响应其声明的重置请求，或返回非 2xx 状态码，任务会在评分前
（或辅助脚本重启网关前）中止并清理已分配资源。

两者都通过 `openclaw mcp set` 注册(持久化,stdio 传输)。sandbox 桥接把所有文件/shell 操作路由到隔离的 Docker 容器 —— 即使 agent 调用 `Bash`,也是在容器内执行,而非宿主机。

原生沙箱调用即使返回 HTTP 200，操作也可能失败。如果 JSON 响应中
顶层的 `error` 是非空白字符串，轨迹会保留原始响应，并将工具结果和
调用记录标为失败（状态码 500）。重试成功会单独记录为成功。
`Read` 读出的文件正文不影响操作状态。
沙箱 `Bash` 返回负数 `exit_code` 表示超时或进程被信号终止。请重新转换
受影响的会话，使这些尝试计为失败。正数退出码仍表示命令已执行完毕。

沙箱回复中若有单独的诊断文本块，转换器仍会检查 JSON 结果中的操作错误。
若多个文本块拼成一份完整的 JSON 回复，则只根据其顶层字段判断状态。

网关健康检查（包括重启后的轮询）和本地模拟服务的重置请求均绕过环境变量配置的
HTTP 代理。请将 `openclaw.json` 中的 `gateway.port` 设为 1 至 65535 的整数。
读取不到有效端口时，运行器跳过健康探测。重启前如发现端口无效，运行器会拒绝重启。

图片提示的首轮 API 请求也直连 `127.0.0.1`，绕过环境代理。运行器按 UTF-8 读取
`openclaw.json`，发送前检查端口和 `gateway.auth.token`（不含空格的可见 ASCII 字符）。
运行器按 UTF-8 读取 `sessions.json` 并跳过无效时间戳。索引不可读时，
运行器查找本次请求期间新建或更新的会话记录。

多模态 HTTP 首轮调用中，`ce_runner.agent._run_first_turn_via_api()` 会校验
`timeout` 为有限且非布尔的数值，在重试全程将 `httpx.Timeout` 的四项超时
（`connect`、`read`、`write`、`pool`）全部限制在剩余墙钟预算内（预算耗尽时直接返回
`http_wall_clock_timeout`），并在 `_completion_error()` 流式读取响应时持续检查该
截止时间。`run_agent()` 与 `_run_agent_continue()` 会将裸字符串形式的
`prompt.attachments` 规范为单元素列表，对非字符串、空白、控制字符、目录或越界相对路径
发出警告并安全跳过；CLI 结果与 stderr 临时文件在校验 `session_id` 后写入
`tempfile.gettempdir()` 下的 `openclaw_agent_result_<sid>[_cont].json` 与 `.err`，
并在子进程尚未成功启动的早期错误时自动清理。

并发 worker 访问 `localhost`、`127.0.0.1` 或 `[::1]` 时，健康检查、重置、
工具调用和审计请求使用相同的端口偏移。偏移只调整回环地址的显式端口，
远程主机、路径、查询参数和片段保持不变。例如，偏移为 50 时，配置在
`localhost:9100` 的工具在原生 MCP 调用和 mcporter 虚拟调用的
`tool_dispatch.endpoint_url` 中都会显示为 `localhost:9150`。使用已保存的审计数据时，
`audit_snapshot.audit_url` 采用相同的偏移，转换器不会再次发起审计请求。

在 POSIX 系统上，`ce_runner.parallel.start_mock_services_with_offset()` 会在独立
会话与进程组中启动每个模拟服务（`start_new_session=True`），在启动任何服务前拒绝
负数 `port_offset`，将就绪轮询中的健康检查超时和重试等待时间限制在剩余的
`ready_timeout` 预算内，并在启动失败或中断回滚时按隔离进程组发送 `SIGTERM`/`SIGKILL`
清理服务及其工作子孙进程（同时始终避开调用方自身进程组），避免孤儿进程占住端口。

评分器计算工具失败后的恢复情况时，独立的 MCPorter 调用只计一次。
轨迹保留原始 `exec` 和匹配的 `process` 轮询，并用 `mcporter_transport_for`
指向虚拟工具调用。工具调用失败时，启动或轮询成功不会额外得分。
复合命令和无关轮询仍按原方式评分。请先重新转换旧会话以补充关联，再评分。

转换已记录的 `mcporter call` 命令时，ClawEval 会在虚拟工具请求中保留
`key=value`、`key: value` 和通过 `--args` 或 `--params` 提供的内联 JSON
对象。单独指定的键值对覆盖 JSON 中的同名字段。对于任务声明为字符串数组的
字段（如 `notes_share` 的收件人），转换器会还原有效的 JSON 字符串数组，
让评分器按完整姓名检查名单。文本字段和原始命令保持不变。如果旧轨迹把
名单存成了文本或缺少 `job_id` 等字段，请先重新转换原始会话，再评分。
转换过程不会执行命令或读取参数文件。

如果工具的第一个参数是字符串 `query`，`mcporter call claw-eval-demo.lookup outlook`
与 `query:outlook` 会记录相同的输入。位置参数按声明顺序填入尚未指定的字段，
`--` 后的参数按原文处理。位置参数过多或对应字段不全是字符串时，只保留具名输入。
请重新转换旧会话再评分，让评分器能把服务错误对应到原始请求。

`2>/dev/null`、`2>&1` 等 Shell 重定向不会传入工具参数。
在 `lookup 2 >out` 中，空格分隔的 `2` 仍是位置参数。
请先重新转换受影响的会话，再评分。轨迹会保留原始 `exec` 命令。

`--config` 等全局选项可放在 `call` 前后。例如，
`mcporter --config run.json call lookup` 和
`mcporter call --config run.json lookup` 现在生成相同的工具记录，
并执行相同的分支检查。请在评分前重新转换受影响的会话。

转换器现在会将 `mcporter call --server claw-eval-demo --tool lookup query:test`
与 `mcporter call claw-eval-demo.lookup query:test` 识别为相同的工具调用。
也可用 `--mcp` 指定服务。两种写法在已丢弃的分支上接受相同的检查。
请先重新转换原始会话，再评分。

对于任务已声明的工具，省略 `call` 的 `mcporter claw-eval-demo.lookup query:test`
也会计入调用。独立的帮助参数（`--help`、`-h` 或 `help`）只显示用法，
不计入工具调用，轨迹仍保留原始 exec 记录。`query:help` 和 `--query help`
都会把字符串 `help` 传给工具。遇到 `--` 后不再识别帮助参数。

单独执行的前台命令以退出码零完成时，转换器会优先将非空的
`details.aggregated` 作为虚拟工具的返回内容。即使 OpenClaw 在正文前添加警告，
评分器也能读取 JSON 中的网页状态码。原始 exec 记录保留警告。缺少该字段的
旧会话仍使用显示文本。请在评分前重新转换受影响的会话。

单独执行 `mcporter call` 时，如果 OpenClaw 报告执行失败或返回非零整数退出码，
转换器会将原本判为成功的虚拟工具调用记为 500，保留原始 exec 记录。
复合命令的退出码可能来自其他进程，因此仍沿用已有的诊断信息判断。
即使管道退出码为零，模拟服务桥接器仍可能返回 HTTP 错误。
转换和评分都会识别单份 `{"clawEvalStatus": 404}` 回执（或其他 4xx、5xx 状态码）。
使用 `--output raw` 时，回执须只有一个文本块，并同时包含结构化状态码和
`isError: true`。回执前后可以有 Node 警告行。重新评分即可更新已有轨迹的分数，
如需同时更新虚拟工具状态，请重新转换会话。
通用的 `Warning:` 行和 `--trace-deprecation` 提示行也属于边缘警告；
不含插值的模板字符串文本块按普通文本解析。

对已声明的工具，`mcporter call 'claw-eval-demo.lookup(query: "a, b")'`
这样的带引号调用也会生成工具记录。括号中可使用值为 JSON 的命名参数、
一个 JSON 对象或留空，也支持不含转义字符的单引号字符串。先按顺序处理选项，
再应用括号内的参数，最后应用后续的命名键值对。旧会话需要重新转换后再评分。
转换器不会执行表达式，也不会推断位置参数对应的名称。

单独在后台执行的命令若返回 `running`，转换器会检查同一会话的 `process` 轮询结果。
只有轮询确认命令已完成且退出码为零，才会按实际返回内容判定成功。
未确认完成的虚拟调用按未应答处理。请在重新评分前重新转换原始会话。
原始工具记录保持不变。

即使完成记录在文件中排在启动记录之前，转换器也会按轨迹顺序匹配启动和轮询。
时间相同的轮次保留文件顺序。若用户或助手的消息缺少时间戳，整段对话沿用文件顺序。

后台命令成功完成后，虚拟工具记录会优先使用最后一次轮询中非空的
`details.aggregated`。即使之前的轮询已读完输出，评分时仍能识别网页的
实际状态码。

对缺少汇总输出的旧会话，请在评分前重新转换。如果同一进程只有一次轮询含有输出，
且进程提示前是一个完整的 JSON 对象，虚拟调用就使用该对象。即使最后一次轮询
没有新输出，查不到笔记也会按查询失败计分。分段或混杂的输出仍保留最后一次
轮询的显示文本。完整的 FastAPI 校验错误仍记为 422。原始轮询记录保持不变。

转换 exec 时，转换器会忽略从单词开头未加引号的 `#` 到行尾的注释。
例如，`echo ready # example; mcporter call lookup` 只会记录 exec。
引号内、经过转义或位于单词中间的 `#`（如 `query:issue#42`）仍属于参数。
如果注释影响了调用记录，请先重新转换已保存的会话，再评分。

单条 MCPorter 调用前可以有空行、Shell 注释或单独成行的 `set -e`、
`set -u`，也可以合写为 `set -eu`。转换器会保留工具请求，并将退出状态
或最后一次轮询结果关联到该调用。其他脚本沿用原有的复合命令处理方式。
请先重新转换已保存的会话，再评分以恢复这些调用。

使用反斜杠加换行符将一条 MCPorter 命令写成多行时，转换器会将这些行
接起来，包括双引号中的续行。单引号内的反斜杠和换行符仍是原始数据。
轨迹保留原始 `exec` 命令。请先重新转换旧会话，再评分，以恢复遗漏的
调用和退出状态。

独立运行转换器时，会直接从上述回环地址读取审计数据，这些请求会忽略
HTTPX 的代理和证书环境设置。必需的审计请求失败时，即使代理能返回成功响应，
转换器也会停止转换。远程审计地址仍使用 HTTPX 的默认行为。

当任务在 `expected_actions` 中指定必需操作（`required` 默认为 `true`）时，
评分需要对应服务的审计响应。实时采集时，每个必需服务都应声明
`reset_endpoint`。缺少服务或端点时，转换器会在覆盖轨迹前停止。
请补全服务配置，或在重放会话时用 `--audit-data` 提供原始快照。
若请求返回 HTTP 错误、超时或响应无法解析为 JSON 对象，
本次试验会停止评分。`ce-runner run` 会报错退出，`ce-runner batch` 会在
`batch_results.json` 中记录试验错误。服务恢复后，可用
`--resume-from DIR --retry-failed` 续跑。若审计成功且操作列表为空，仍会正常评分，
此时可能得到零分。

运行器在重置或停止服务前将审计数据保存到 `audit_snapshots/`。
没有必需操作的服务仍允许审计请求失败。空快照保存为 `{}`。
转换器只读取已保存的数据，避免混入后续试验的操作。
如果无法保存快照，本次试验会停止评分。

使用 `--audit-data` 转换会话或对已有轨迹重新评分时，每个含必需操作的服务都要有对应的审计对象。
如果对象缺失或格式错误，运行器会在覆盖输出前停止。已采集的空操作列表仍是有效证据。

重新评分时，请检查每个必需服务最后一条 `audit_snapshot` 记录。
其中必须有 `audit_data` 字段，值可以是空对象 `{}`。
如果该字段缺失，评分器会保留原分数。请先恢复原始轨迹再重试。

当任务声明 `gmail.sent` 而审计中缺少 `sent` 时，评分器会读取 Gmail 模拟服务返回的
`sent_messages` 列表。转换器也会用该列表检查必需的发信操作是否来自已舍弃的分支。
若审计中已有 `sent` 列表，即使为空也以它为准。两个步骤都保留原始审计数据。
对已有轨迹重新评分即可计入先前遗漏的发信记录。

若任务声明了 `todo.created_tasks`，但审计中缺少该列表，评分器和转换器会从
`todo.calls` 中读取 `/todo/tasks/create` 的成功回执。审计中已有的列表优先，
即使该列表为空。对保存的轨迹重新评分即可计入这些回执。若转换时发现必需的
写入来自已舍弃的分支，请用新的模拟服务重试该轮。

### 批量模式的跨任务隔离

在批量模式下,每个任务的 deny 列表还会包含其他任务的 MCP 服务器名(`claw-eval-mock-<other_task>__*`),防止一个 agent 调用另一个任务的 mock 服务。

### 宿主记忆隔离

在已安装并启用 agent-memory OpenClaw 插件的宿主机上,插件把工具直接注册到 gateway 上,而不经过 MCP 服务器,因此上面的 `claw-eval-*__*` 通配永远匹配不到它们 —— 宿主 `memory-core` 插件的 `memory_get` / `memory_search` 也正是因此按裸名屏蔽。它的记忆库跨任务、跨运行、跨 gateway 重启持久存在:一个 agent 可以读到之前任务写下的内容,也可以给后续任务留下答案。所以每个任务都会屏蔽该插件的全部 4 个工具:

| 被屏蔽的工具 | 来源 |
|--------|-------------|
| `anolisa_memory_search`、`anolisa_memory_get` | agent-memory ≥ 0.2.8(命名空间化后的名称) |
| `memory_observe`、`memory_get_context` | agent-memory(所有版本) |
| `memory_get`、`memory_search` | agent-memory ≤ 0.2.7 以及 OpenClaw 自带的 `memory-core` |

最后一行也是两种拼写都要保留的原因:`memory_get` / `memory_search` 在 0.2.8 之前就是插件自己的读/检索工具名,同时也是宿主 `memory-core` 的内置工具名,屏蔽它们即可同时覆盖旧版插件和宿主后端。

#### 屏蔽列表覆盖不到的部分

`tools.deny` 约束的是**模型**被允许调用的工具。插件还注册了两个宿主侧 hook,它们不经过这道门禁 —— 而是直接通过 stdio 与 agent-memory 的 MCP 子进程通信:

| Hook | 在评测任务中做的事 |
|------|--------------------|
| `before_prompt_build`(自动召回) | 用任务 prompt 检索记忆库,并把命中结果作为 `prependContext` 返回,于是 agent 不调用任何工具就读到了之前任务写入的内容 |
| `agent_end`(自动捕获) | 当最后一条 assistant 消息命中触发词时,通过 `memory_observe` 写入记忆库,于是 agent 不调用任何工具就给下一个任务留下了状态 |

这两个 hook 都没有配置开关:`openclaw.plugin.json` 的 `configSchema` 只暴露 `binaryPath`、`userId`、`profile`、`maxReadBytes`、`maxWriteBytes`、`sessionId` 和 `sessionDir`,因此本 runner 无法按任务关闭它们。**所以屏蔽列表保证的是模型无法调用宿主的记忆工具,它本身并不保证记忆隔离。** 分数不得依赖宿主记忆的评测,必须跑在没有加载 agent-memory 插件的宿主机上。这是宿主属性而非任务属性 —— 可以在 gateway 日志里确认:插件加载时会写一次 `agent-memory: plugin registered (...)`,每轮注入时会写 `agent-memory: auto-recall injected N memory result(s) for prompt`。runner 的预检会执行 `openclaw plugins doctor`,但它报告的是插件**加载失败**,并不是本插件的存在性检查。

### 实现

核心逻辑:`src/ce_runner/tool_injector.py`
- `_build_allowlist()` —— 根据 task.yaml 工具 + sandbox 工具构造 `alsoAllow`
- `_build_deny_list()` —— 根据其他 MCP 服务器构造 *额外* 的 `deny` 条目
- `_DENY_BUILTIN_TOOLS` —— 需屏蔽的 gateway 内置工具静态列表
- `_DENY_MEMORY_PLUGIN_TOOLS` —— 需屏蔽的 agent-memory 插件工具静态列表
- `_DENY_HOST_TOOLS` —— 内置工具 + 记忆插件工具,即 `build_agent_tools()` 的 deny 基线

`ToolInjector.configure()` 会在执行 OpenClaw CLI 或修改 `openclaw.json` 前校验
`port_offset`（TCP 合法范围内的非负整数）、偏移后的模拟服务端口以及 `sandbox_url`
（合法主机与端口的 `http`/`https` URL，禁止控制字符、空白、凭据、查询参数与片段），
并直接基于已加载的配置快照生成跨服务 `<serverKey>__*` 拒绝通配符（读取失败时直接
报错中止，避免静默丢失隔离规则）。在并行批量初始化阶段，`ToolInjector.setup_parallel_workers()`
会在修改配置前校验每个槽位的 `sandbox_host_port` 与偏移后模拟服务端口均处于
`1..65535` 且不存在同槽位、跨槽位或模拟服务与沙箱端口冲突；若初始化中途出错或被中断，
则会按逆序关闭已创建的 `SandboxRunner` 实例。

## 脚本

离线任务清单可用于检查按标签选择的批量任务：

```bash
python scripts/list_tasks.py --prefix T --difficulty hard --tag general
```

`--tag` 按任务 YAML `tags` 列表中的字符串做区分大小写的完整匹配，支持行内及
块列表，并可与前缀、难度筛选组合。它不会匹配子字符串或标量 tags 字段。
清单预览与 `ce-runner batch` 都保留首尾空白。例如，T001 的标签是
`tags: [general]`，T002 的标签是 `tags: [' general ']`，
使用 `--tag ' general '` 只会选中 T002。
空选择值会产生用法错误；没有匹配项时使用既有的空清单提示。标签筛选使用组件
已有的 PyYAML 依赖；默认列举仍不需要外部依赖，元数据、分组和顺序保持不变。

使用 `scripts/run_integration_test.py` 运行 pytest 时，`--report` 和
`--config` 需指向不同的文件。脚本会在清理轨迹前检查两者是否指向同一文件，
包括通过符号链接或硬链接指向同一文件的情况。

| 脚本 | 描述 |
|---|---|
| `scripts/setup_env.py` | 一键环境搭建(见上表) |
| `scripts/configure_model.py` | 配置模型 API key / base-url / model-id（在裁剪首尾空格前拒绝非空值中的首尾或内部 Unicode `Cc`/`Cf`/`Cs` 控制/格式字符） 详见[网址凭据遮蔽规则](URL_REDACTION.md#中文说明)。 |
| `scripts/configure_openclaw.py` | 为 ce-runner 配置 openclaw 设置（同时校验 `CE_RESERVE_TOKENS` 不含控制字符与非 ASCII 数字） |
| `scripts/run_integration_test.py` | 在各后端本次新增或更新的任务轨迹所在目录中校验 `batch_results.json` 和 `batch_summary.json`。使用 `--mode both` 时，两个批次都必须通过检查。省略 `--config` 时默认指向本 runner 目录下的 `claw-eval/config.yaml`，显式传入的相对 `--config` 和 `--report` 路径则以调用脚本时的工作目录为准。会在 `--cleanup` 和任务执行前校验 `--config`、`--report` 与 `--tasks-string`（仅在主目录可用时展开开头 `~`，保留字面空格与 `./~/...`，拒绝空白、含 NUL 字节、目录、非目录父路径或越界路径值）。 |
| `scripts/run_task_compare.py` | 对比原生模式和 ce-runner 的轨迹。使用 `--mode ce-runner --batch` 时，`--tasks-file` 的相对路径以调用脚本时的工作目录为准。运行单个任务或通过 `--batch --tasks` 指定任务时，若所选模式中有任务未生成或更新轨迹，脚本以状态码 1 退出。会在启动子进程前校验 `--config`、`--tasks-file`、`--sandbox-image`、任务名与批量筛选参数（仅在主目录可用且不含控制字符含 Windows `HOMEDRIVE` 时展开开头 `~`，拒绝未知/裸 POSIX `~user`，保留字面空格并将 `./~/...`、Windows `~user` 及 POSIX `~\...` 锚定到当前目录，并优先于空白校验拒绝 Unicode `Cc` 控制字符、目录型路径语法、损坏符号链接、非普通文件、符号链接循环（`ELOOP`）、非目录父路径或越界路径值）。 |
| `scripts/list_tasks.py` | 按前缀(T/M/C)和难度列出任务 |
| `scripts/task_index_map.py` | 输出与 `discover_tasks --prefix` + `--range` 对齐的 1-based 任务索引表 |
| `scripts/debug_task.py` | 单任务交互式调试，输出详细信息（自动裁剪并展开任务路径与 `--config` 的 `~`，在网关和沙箱启动前通过共享规则校验 `--sandbox-image`，拒绝空白或非法的 `task_id`、`--config` 与 `--sandbox-image`，限制裸任务名查找不越出 `claw-eval/tasks/`，并安全处理 `null`/非字符串 prompt 同时对就绪提示中的 JSON `curl` 请求体做 shell 引用转义，并拒绝缩写长选项） |
| `scripts/analyze.py` | 分析批量 trace 产物。在读取配置或扫描目录前先校验 `--config`、`--output-dir` 及非空目录参数（含 `~` 主目录检查、Unicode `Cc` 控制字符、`./~/...` 锚定与目标/父路径类型）。归档目录没有原始 JSONL trace 时，无需评判模型凭据即可重建汇总。 详见[评审模型配置校验](REPORT_CONFIGURATION.md#中文说明)。 |
| `scripts/summarize_results.py` | 汇总批次结果。在读盘前先校验 `--input`、`--config`、`--report-dir` 与 `--output`（拒绝空白、控制字符、主目录不可用时的 `~`、尾随平台路径分隔符及无效目标/父路径），CLI I/O 错误不输出原始回溯。使用 `--config` 时，相对 `defaults.trace_dir`（默认 `traces`）以 YAML 所在目录为准。同时拒绝缩写长选项。 |
| `scripts/compare_session_trace_tokens.py` | 对比 session/trace 的 Token 总数，流式读取大型 JSONL 日志而不缓冲整个文件，并在扫描或写入前校验 `--root`/`--run`/`--csv` 路径（含 `~`、控制字符与非目录父路径） |
| `scripts/compare_batch_results.py` | 以 CSV 对比已记录的任务结果，并在读写前校验 `--baseline`/`--candidate`/`--output` 路径 |
| `scripts/generate_trial_reports.py` | 生成每次试验的详细报告（主目录可用时对 `--config` 与目录参数展开 `~` 并将 `./~/...` 锚定到当前目录，在扫描轨迹或写入报告前拒绝空白、Unicode `Cc` 控制字符、目录、非目录父路径及无效 `--config`/`--trace-dir`/`--tasks-dir`/`--output-dir`，并拒绝缩写长选项） 详见[评审模型配置校验](REPORT_CONFIGURATION.md#中文说明)。 |
| `scripts/prompt_task.py` | 向任务 Agent 发送提示词并打印回复（在加载任务或检查网关前校验 `--config` / `OPENCLAW_CONFIG`、任务路径与 `--sandbox-image`，先于空白回退拒绝 Unicode `Cc` 控制字符，并拒绝空白、目录、断链、非常规文件、非目录父路径、`ELOOP`、越界裸任务名及主目录不可用时的 `~` 展开，同时保留字面空格、将 `./~/...`、Windows `~user` 与 POSIX `~\...` 锚定到当前目录，并拒绝缩写长选项） |
| `scripts/check_api_key.py` | 测试 API key 连通性 |
| `scripts/check_judge_multimodal.py` | 检查裁判模型是否支持多模态（视觉）输入 |
| `scripts/check_openclaw_env.py` | 检查 openclaw 环境(`--fix` 可清理) |

`scripts/run_integration_test.py` 在第二阶段根据所选任务的试验结果核对
`pass_hat_N`，若汇总中有 `pass_at_N`，也会一并核对。例如，某任务两次试验
一次通过、一次失败，只计入 `pass_at_2`。若计数与试验结果矛盾，命令以
状态码 1 退出。请检查两个批次文件是否来自同一次运行。

若 ce-runner 汇总标有 `"trial_score_sum": "fsum"`，第二阶段还会核对所选任务中
已记录的 `pass_at_1` 和 `pass_hat_k`。例如，两次试验一次通过时，两项估计值应分别为
`0.5` 和 `0.25`。即使缺少某次试验的结果，这两个值也能排除全部通过的情况。

对于 ce-runner 批次，第二阶段还会核对汇总中已有的 `errored`。所选任务只要有一次试验
出错就计一次，即使其他试验通过也一样。仅判定为未通过的试验不算运行错误。

ce-runner 只有在所有试验都出错时才会记录任务级错误。只要任务记录了错误，
即使所有试验都省略了 `error`，`errored` 仍计入该任务一次。如果某次试验的
`error` 为 `null` 或空字符串，但任务仍记录了错误，第二阶段会拒绝该结果。
若所有试验都记录了错误，任务的 `error` 却为 `null` 或空字符串，检查也会失败。
仅凭字段缺失无法判断是否出错。
对于标有 `"trial_score_sum": "fsum"` 的批次，如果试验省略了 `error` 却记录了
`passed: true`，第二阶段也会拒绝任务级错误。试验明确记录了错误时，仍以该错误
为准，忽略这次试验残留的通过标记。

若汇总包含 `mean_pass_at_1`，第二阶段还会核对该通过率是否对应整数次通过。
例如，批次中只有一个任务，两次试验一次通过、一次失败，通过率应为 `0.5`。
即使两次试验都缺少通过标记，`pass_at_2=1` 和 `pass_hat_2=0` 也能确定该通过率。

ce-runner 汇总中填写的每个求和标记（`trial_score_sum` 或 `task_mean_sum`）都必须为
`"fsum"`。即使汇总省略了 `avg_score`，第二阶段也会指出无效字段并以状态码 1 退出。

即使汇总没有记录总量，第二阶段也会检查两种后端中所选任务的每次试验，包括失败的试验。
输入和输出 token 数必须是非负整数，耗时必须是有限的非负数。允许省略这些字段或填入 `null`。

如果 ce-runner 汇总包含任一求和标记或 `mean_pass_at_1`，第二阶段会核对已记录的
`total_wall_time_s`。按文件顺序累加每次试验的耗时，包括出错的试验，最后保留两位小数。
若有耗时缺失或结果中包含未选择的任务，所选试验的已知耗时之和是总耗时的下限。

汇总中只要有一个求和标记，即使所有试验都通过，第二阶段也会核对已记录的 `avg_score`。
它会排除出错的试验和没有有效试验的任务，
再对各任务未经舍入的均分求平均。若有效试验缺少分数，或结果包含未选择的任务，则跳过此项核对。

当 `trial_score_sum` 为 `fsum` 时，即使汇总没有批次均分，第二阶段也会逐项核对所选
ce-runner 任务中已有的 `avg_score` 和 `avg_passed`。先排除出错的试验，将均分舍入到
小数点后四位，再按 `0.75` 的阈值判定是否通过。全部试验出错时均分为零。
如果缺少单次试验的分数，但保留了任务均分和通过标记，第二阶段仍会核对两者是否一致。

每个任务必须有唯一且非空白的 ID，包括原生模式额外匹配的任务。若汇总包含 `tasks` 或 `total_tasks`，其值须等于全部结果行数；`trials_per_task` 若存在，须与 `--trials` 一致。

通过标记应使用 JSON 布尔值，错误消息应使用字符串。只有试验通过标记缺失或为
`null` 时，结果才可视为未知。例如，即使汇总显示全部通过，`"passed": "false"`
也会导致检查失败。若任一批次文件中的同一 JSON 对象出现重复键，检查也会失败。

使用 `scripts/run_task_compare.py` 时，单个任务名作为位置参数传入。
批量运行时，使用 `--batch` 并指定筛选条件，例如 `--tasks T001 T002`。
如果同时传入位置参数和 `--batch`，或指定批量筛选条件却未传入 `--batch`，
脚本会在启动任一后端前报错。

在 `scripts/check_api_key.py` 中，只要显式传入 `--api-key`、`--base-url` 或
`--model-id` 之一，即进入直连凭据模式并要求三者均非空（否则以状态码 2 退出，
不再静默回退到 `claw-eval/config.yaml`）；显式 `--config` 仅在主目录可用且非空
时展开开头 `~`（保留字面空格并将 `./~/...`、Windows `~user` 与 POSIX `~\...` 锚定到当前目录），并在探测前拒绝空白、控制字符、
目录型语法（`.`、`..`、`~`）、目录、尾随路径分隔符、损坏符号链接、非普通文件或非目录父路径（状态码 2）。当 YAML 配置包含
`user_agent_model` 段时，`scripts/check_api_key.py` 还会探测解析后的模拟器目标：
该段中缺失或空白的 `api_key`、`base_url`、`model_id` 字段会回退到 YAML `judge`
段的对应字段。该预检回退只读取 YAML `judge` 字段，不解析 runner 同样支持的
`JUDGE_*` 环境变量回退。配置中没有 `user_agent_model` 段时保持原有行为，
不会新增模拟器探测。在 `scripts/check_judge_multimodal.py`
中，显式传入的 `--config`、`--model`、`--base-url` 和 `--api-key` 拒绝空白值并
以状态码 1 退出，不再静默回退到配置文件、`JUDGE_*` 环境变量或默认 Base URL，
且 `--config` 会在读取配置或探测前执行相同的主目录可用性、控制字符和文件目标校验。

例如，在 `benchmark/claweval-runner` 下运行以下命令，会向配置的模型实际发送一次请求。
请使用评测专用网关：脚本要求 OpenClaw 网关已启动，会启动 Docker 沙箱、配置任务工具和
模拟服务，并在发送提示词前重启网关。

```bash
uv run python scripts/prompt_task.py T001zh_email_triage --prompt "查看邮件列表"
```

`prompt_task.py` 向本地回环网关发送提示请求时绕过环境变量 HTTP 代理
（`trust_env=False`），并在提示请求成功后只返回新增或变化的常规会话 JSONL 文件，
依据选中 agent 目录内请求前后的文件标识、大小和时间戳快照判断。退出或启动失败时，
脚本会先终止任务 MCP 桥接进程再清理 OpenClaw 配置，且仅在进入 mock 服务启动阶段后
才清理 mock 服务。未变化的历史
文件及 trajectory 文件不会被当作响应；没有可读的新证据时会明确输出诊断。
无法观察文件时仍会执行 HTTP 请求。这只验证文件新鲜度；共享同一 agent 目录的
并发写入无法仅通过这些快照与某个请求唯一关联。

如果只想查看任务定义，不希望启动服务或调用模型，请直接阅读
`claw-eval/tasks/T001zh_email_triage/task.yaml`。

转换会话时，助手消息的 `usage.input` 和 `usage.output` 以整数写入轨迹。
例如，`"8"` 和 `8.0` 都会写为 `8`。缺失的计数仍默认为零。
遇到 `true`、`-1` 或 `1.5` 等无效计数时，转换会在写入轨迹前停止。
转换器会按 JSON 中的原始数字检查小数形式的计数。例如，即使浮点数读取器将
`8.0000000000000001` 舍入为 `8`，转换器仍会拒绝这个带小数部分的计数。

离线 Token 对比会将包含无效计数的 trial 标为 `insufficient_evidence`，其余
trial 仍会写入汇总和 CSV。提供的计数须为非负整数，支持整数字符串和显式零值。
省略的 session 总数与缓存计数默认为零；trace-end 记录及其聚合计数仍为可选项。
即使 ID 和计数都一致，出现第二条 `trace_start` 时，对比工具也会将该试次
标为 `insufficient_evidence`。CSV 仍保留读到的 Token 计数。
同一批次中，多组配对共用会话或轨迹文件时，相关行也会标为
`insufficient_evidence`。同名配对及通过 `session_map.json` 找到的工作进程副本
都适用此规则。

如果 `trace_end` 后出现消息、工具调用、审计快照、媒体加载或上下文压缩事件，
即使总数一致，CSV 也会标记为 `insufficient_evidence`，并保留读到的计数。

如果提供了 `trace_end.total_turns`，脚本会将它与轨迹中的助手消息数核对。
一次回复即使调用多个工具也只算一轮。轮数不符时，CSV 状态会包含
`trace_end_turns`，终端会同时显示记录的轮数和实际消息数。
同一条试验的轮数和 Token 总数都不符时，汇总项 `trace_end_mismatch`
也只计一次。
如果会话头出现在消息之后或重复出现，脚本也会将该 trial 标为
`insufficient_evidence`。CSV 仍保留当前分支的计数，供排查使用。
会话或轨迹中未加引号的 `NaN`、`Infinity` 和 `-Infinity` 会使所在行无效，
即使它们出现在计数以外的字段中。审计会将该 trial 标为 `insufficient_evidence`，
并保留其他可读行的计数。如果 `session_map.json` 包含这些常量，审计不会用它
配对工作进程副本。同名文件仍可配对，带引号的 `"NaN"` 等文本仍然有效。
如果会话或轨迹中的 JSON 对象超出 Python 的嵌套深度或整数位数限制，
脚本会报告文件名和行号，并将该 trial 标为 `insufficient_evidence`。
CSV 仍保留可读记录的计数。
如果轨迹中有多条 `trace_end` 记录，脚本会检查每条记录提供的计数。
重复记录正确的计数不影响结果。后续记录无法掩盖无效计数或与消息合计值不符的计数。

Token 对比脚本统计 `message` 事件中的助手回复，也兼容没有 `type` 字段的旧会话记录。
如果会话头或自定义事件中带有回复副本，该副本不会增加轮数或 Token 用量。
如果会话有效分支或已保存轨迹中的消息事件将 `message` 明确写成 null、数组或标量，
审计会标记为 `insufficient_evidence`，同时保留可读的计数。
消息对象内的 `content` 为 null 不影响用量统计。

各轮用量相互抵消时，Token 总数仍可能一致。在 `benchmark/claweval-runner`
目录运行 `python scripts/compare_session_trace_tokens.py --per-turn --detail`
可逐轮检查助手回复的用量。脚本按转换器的顺序读取会话的有效分支，按文件
顺序读取轨迹。只要有效分支中有一条用户或助手消息缺少可用时间戳，会话也
改用文件顺序。

汇总项 `turn_usage_mismatch` 统计出现 `turn_usage` 差异的试验数。
每条可比较的记录都显示用量不同的轮数 `mismatched_turns`。有差异时还会
显示首个差异所在的助手回复序号（从 1 开始），以及该轮在会话和轨迹中的
输入、输出计数。`--csv` 也会追加这六列。缺少文件、用量证据不完整或
助手回复数不一致时，这些列留空。省略 `--per-turn` 时保留原有的总量报告。
此选项不改变退出码。

请将报告写入独立路径，例如 `--csv reports/audit.csv`。在选中的运行目录中，
脚本会保护扫描过的日志、会话归档、`session_map.json` 以及会话或轨迹缺失的
对应文件路径。在这些位置写入 CSV 会影响下次审计，即使映射表已将文件配对。

如果批次在第二次归档失败后保留了工作进程的首份副本，请将 `session_map.json`
与批次目录一起保存。`scripts/compare_session_trace_tokens.py` 优先匹配同名文件，
再根据映射中的相对路径配对同一任务、同一次试验剩余的会话和轨迹。映射有歧义时
仍会分别报告缺失。配对不同文件名时，工作进程副本 `<任务>_t<试验编号>_<后缀>`
和轨迹 `<任务>_<后缀>` 的文件名主干都必须含有非空后缀。
若开头的 `trace_start` 声明了任务 ID，
它必须与映射中的任务 ID 一致。冲突时两个文件保持未配对状态。旧版轨迹头未
提供任务 ID 时仍可使用映射。

工作进程的试验编号从 1 开始。若两组候选文件对应同一任务的同一次试验，
即使文件名各不相同，审计工具也会分别列出这些文件，不自动配对。

如果无法列出批次目录或其中 `sessions/` 目录的内容，脚本以状态码 2 退出，
不输出汇总，也不覆盖原有 CSV。请恢复目录读取权限后重试。若 `sessions/`
目录不存在，脚本仍会列出缺少会话归档的轨迹。

Token 审计工具以 UTF-8 写入标准输出，重定向时也能保留中文名称。
使用 `--csv` 时，请指定单独的输出文件。
如果目标是选中的会话、轨迹或会话映射文件，即使通过硬链接或符号链接指向该文件，
命令也会报错退出并保留原始内容。

固定端口的逐 trial 沙箱会在启动就绪检查失败或中断时尝试停止并强制移除容器，
无需等待调用方取得句柄，并始终在容器创建失败、启动后失败及关闭阶段释放每个
trial 的 Docker 客户端会话（即使停止或移除失败）。关闭时，即使停止操作失败，
也会尝试移除。清理警告会指出未释放的资源及客户端关闭错误，不会中断清理流程，
也不会遮蔽原始主错误。

### 选择任务生成试验报告

重复使用 `--task-id`，只为指定任务生成详细报告，并保留每个任务的全部试验：

```bash
python scripts/generate_trial_reports.py \
  --config claw-eval/config_general.yaml \
  --trace-dir /path/to/traces --output-dir /path/to/selected-reports \
  --task-id C01zh_mortgage_prepay --task-id C01en_mortgage_prepay
```

ID 按现有 trace 文件名规则匹配：`TASK_ID_TRIAL_ID.jsonl` 删除最后一个下划线分隔的
后缀后得到 `TASK_ID`。匹配采用完整 ID，按文件名排序处理，重复的 ID 不会导致试验重复。
选择值两端的空白会被忽略。空 ID 或没有对应 trace 的 ID 会产生用法错误，在创建输出或
分类试验前停止。不传 `--task-id` 时仍处理全部 trace。只有选中的试验可能调用 judge，
其他任务已有的报告文件会保留。

如需在不发起第二次模型请求的情况下审阅已有试验，可运行
`python scripts/generate_trial_reports.py --no-llm --trace-dir /path/to/traces --tasks-dir /path/to/tasks --output-dir /path/to/reports`。
此模式导出 UTF-8 JSON，保留已记录的状态、评分、任务元数据、失败原因和执行耗时，
省略 `failure_classification`，无需评分模型凭据或 OpenAI SDK。默认模式仍启用模型分类。

`generate_trial_reports.py` 和 `analyze.py` 无法列出轨迹目录时，会在写入报告前
以状态码 1 退出。请恢复目录读取权限后重试。能正常读取且没有原始轨迹的归档
仍可离线分析。

`generate_trial_reports.py` 在写入报告或调用评分模型前，会检查所选试验的输出路径。
若输出与选中的轨迹或显式指定的 `--config` 指向同一文件，请改用新的 `--output-dir`。
只有未选中任务的报告与输入同名时，不影响导出。

当 `analyze.py` 读取没有分类的归档报告时，`report.json` 中试验的 `failure_reason`
会保留与 CSV 相同的说明，最多两条，每条最多 80 个字符。这些说明不计入失败类别
统计。没有可用说明时，仍省略该字段。

`generate_trial_reports.py` 和 `analyze.py` 的报告配置文件要求所有键均为字符串，
包括 YAML 合并来源中的键。YAML 解析错误会指出所在文件。直接调用
`resolve_report_configuration()` 时，目录和评判模型的覆盖参数须为字符串或 `None`。

向 `generate_trial_reports.py` 或 `analyze.py` 显式传入 `--config` 时，会在主目录可用且不含控制字符时展开开头的
`~` 并保留原始路径（不裁剪首尾空格），同时将 `./~/...`（以及 Windows 下的 `~user` 和 POSIX 下的 `~\...`）锚定到当前目录；若主目录不可用、为空白或含控制字符则直接拒绝，空白值、Unicode `Cc` 控制字符（含制表符、换行符及 `U+0085` 等 C1 字符）、尾随平台路径分隔符、目录型语法（`.`、`..`、`~`）、目录、已存在的损坏符号链接、非普通文件、非目录父路径或含 NUL 字节的路径也会直接报错，不再静默回退到仓库默认目录。
`defaults.trace_dir`、`defaults.tasks_dir` 以及显式 `--trace-dir`/`--tasks-dir`/`--output-dir`
中以 `~` 开头的路径同样在主目录可用且无控制字符时正确展开，而不是拼接在配置文件目录之下。
在 YAML `defaults.*` 与直接参数覆盖中，只有空字符串或纯 ASCII 空格才会触发回退；含控制字符（包括仅由制表符或换行符组成的值）会直接报错。
`generate_trial_reports.py` 会以状态码 2 拒绝空白或含控制字符的 `--trace-dir`/`--tasks-dir`/`--output-dir`，并在扫描轨迹、校验 `--task-id` 或创建输出目录前检查目录目标、父路径与报告输出路径，遇到配置或文件系统 I/O 出错时直接输出清晰错误而非抛出未捕获异常。

在 Python 使用 ASCII 文件系统编码的 POSIX 系统上，两条命令都按 UTF-8 文件名字节
查找 `defaults.trace_dir` 和 `defaults.tasks_dir` 指定的目录。当标准输出使用 ASCII 时，
两条命令都以 UTF-8 显示报告路径。例如，批次名为 `归档` 时，`analyze.py` 也会在
`report.json` 的 `trace_name` 字段写入 `归档`。

两条报告命令都根据任务的 `primary_dimensions` 解释失败原因。例如，M016 的沟通得分
为零时，报告会把它记在 `ignored_dimensions` 中，向分类器列举可能的低分原因时会排除它。
未指定主维度时，两条命令都考虑所有非效率维度。重新分析指定了主维度的失败轨迹时，
旧版缓存的解释会刷新一次，原始得分和判定保持不变。

从轨迹生成报告时，`analyze.py` 会核对缓存中的任务 ID、任务名、试次 ID、总分、各维度得分和从评分中提取的失败原因。
对于未通过的试次，还会核对评分项、主要维度和评分标准的前 500 个字符。
若有不一致，工具会重建报告。原轨迹证据和评分设置一致且分类有效时，
无需再次请求模型分类。

如果缓存报告的嵌套深度超出 JSON 解码器的限制，`analyze.py` 会在标准错误流中
给出警告，并用原始轨迹重建该报告。未通过的试次可能需要重新请求模型分类。
其他有效报告仍可复用。

原生试次超时或执行失败时，即使归档中有通过的评分，只要
`trace_end.failure_modes` 非空，两个报告命令都会将该试次标为错误，
跳过分类并清除报告中的分数。请重新运行该试次以获取完整轨迹。
`grading_result.failure_modes` 描述评分结果，不影响已完成试次的有效性。
原始轨迹和批次汇总保持不变。

读取 trace 时，`generate_trial_reports.py` 和 `analyze.py` 要求 `grading_result.passed`
为 JSON 布尔值。若缺少该字段，或其值为 `"false"` 等其他类型，试验报告会标记为
`status: "error"`。脚本会跳过该试验的分类并继续处理其余 trace。

每个轨迹文件只保存一次试验。出现第二条 `trace_start` 时，即使两条记录完全相同，
两个报告命令也会将该试次标为错误，跳过缓存复用和分类。请恢复原始单次试验轨迹，
再重新生成报告。

若轨迹包含 `trace_start`，该记录必须早于执行、评分和结束事件。否则报告不采信评分，令牌对比仅保留计数供排查。旧版无头轨迹仍可读取。

`trace_end` 后可以追加评分。如果结束标记之后仍有执行事件，两个命令都会将试次
标为错误，不再复用评分。请先对照原始归档核实事件顺序，再重新生成报告。

对于没有结束标记的旧轨迹，如果最后一次评分后又出现消息、工具调用、审计快照、
媒体加载或上下文压缩事件，两个报告都会将该试次标为错误。仅补充结束摘要不能
恢复旧成绩。请先完成试次并重新评分，再生成报告。

若存在 `trace_start.task_id`，它必须与文件名中的任务 ID 一致。例如，
`calendar_week_ab12.jsonl` 对应的任务 ID 是 `calendar_week`。两者不一致时，
两个脚本都会把该试验标记为错误，跳过成绩复用和模型分类。旧版 trace 可以
省略文件头或其中的任务 ID。

同一个 trace 文件中的事件若带有不同的 `trace_id`，即使任务 ID 相同，两个脚本也会
将该试验标记为错误，跳过缓存成绩和模型分类。与令牌用量核对脚本一致，编号的
类型和值都必须相同。例如，`true` 与 `1` 会发生冲突。请将不同试验的记录分开保存后
重新生成报告。旧版事件可以省略 `trace_id`。

同一个 trace JSON 事件内重复出现的字段（例如两个不同的 `passed` 值）也会被标记为
试验错误，而不会让后出现的值覆盖前一个值。同一文件中若有多条 `trace_id` 一致的
独立 `grading_result` 事件，仍采用最后一条判定。

如果分类器回复的 JSON 中有重复字段，两个命令都会将其记为分类错误。
试验的原始评分保持不变。有争议的类别不计入失败分布，下次分析时会
重新对该试验分类。

当模型返回的结束原因为 `length` 或 `content_filter` 时，即使正文是有效的 JSON，
两个命令也会将其记为分类错误，保留原始评分，并在下次分析时重新分类。
旧报告没有记录结束原因。如需重新核对，请使用新的输出目录。

## 故障排查

`list_tasks.py` 支持自定义 `--tasks-dir` 与 `--format json|names`；默认分组显示保持不变。
`task.yaml` 顶层字段可以统一缩进，嵌套的同名字段不会覆盖清单中的任务元数据。使用 `--tag` 时，YAML 无法加载（例如嵌套重复键）的任务会像其他不可读的任务元数据一样输出警告并跳过。
JSON 包含任务元数据与 `directory_name`。names 模式输出可供 `--tasks-file` 使用的精确
目录名，即使 YAML 中的 `task_id` 与目录名不同也能正确选择。batch 会拒绝包含 Unicode `Cc`
控制字符（包括制表符）、反斜杠或以 `T:` 等盘符开头的目录名。遇到这些名称时，names
模式在输出任何行之前以状态码 2 退出。可使用 JSON 查看原始目录名。空筛选结果输出 `[]` JSON
或空的名称流。三种格式均输出 UTF-8。即使将输出重定向到默认编码为 ASCII 的流，
分组清单也能完整显示含中文等字符的任务 ID。
`scripts/list_tasks.py` 与 `scripts/task_index_map.py` 的 `--tasks-dir` 仅在主目录可用、非空且无控制字符时展开开头的 `~`
（保留非空路径中的字面空格并将 `./~/...` 锚定到当前目录），遇到空白、含 NUL 字节或 Unicode `Cc` 控制字符的路径时以状态码 2 退出，不再静默扫描当前工作目录，同时拒绝非目录目标及非目录父路径。
若 `--prefix` 为空白或包含 Unicode `Cc` 控制字符，`scripts/task_index_map.py`
同样以状态码 2 退出，不输出索引。

`scripts/list_tasks.py`、`scripts/task_index_map.py`、`scripts/compare_batch_results.py`、
`scripts/configure_model.py`、`scripts/run_task_compare.py` 与 `scripts/check_openclaw_env.py` 在标准输出写入失败（例如管道提前关闭，如 `| head`）时，
向 stderr 输出 `error: cannot write <输出内容>: ...` 并以状态码 1 退出，不再在解释器退出时
输出 `Exception ignored` / `BrokenPipeError` 并以状态码 120 退出；标准输出正常时保持原有退出码。

```bash
python scripts/list_tasks.py --tasks-dir ./custom-tasks --prefix T --format json
python scripts/list_tasks.py --tasks-dir ./custom-tasks --difficulty hard --format names > selected-tasks.txt
uv run ce-runner batch --tasks-dir ./custom-tasks --tasks-file selected-tasks.txt --config claw-eval/config.yaml
```

指定父目录时，`scripts/analyze.py` 与 `scripts/summarize_results.py` 选择
`batch_results.json` 修改时间最新的子目录。时间相同时，优先选择目录修改时间较新的子目录，
若仍相同则选择目录名字典序最大的子目录。缺少该文件的单任务运行或未完成批次不会遮蔽已完成的批量结果。
配置中的 `defaults.trace_dir` 可以指向批次目录或其父目录；相对路径以配置文件所在目录
为基准解析。`summarize_results.py` 的 `--input` 仍然精确选择指定的文件。

`scripts/analyze.py` 将报告保存到 `<output-dir>/<trace-name>/`。
例如，在名为 `run-01` 的批次目录中使用 `--trace-dir . --output-dir results`，
报告会写入 `results/run-01/`。使用 `--trace-dir ..` 时，批次名取自父目录。
文件系统根目录没有批次名，无法用作批次目录。

生成报告前，脚本会检查输出文件是否会覆盖选定的配置、批次结果、批次摘要
或单次试验轨迹。`analyze.py` 和 `generate_trial_reports.py` 还会保护读取的任务定义，
包括通过 `task.yaml` 链接到的同目录 JSON 文件。
若提示冲突，换一个 `--output-dir` 后重试。输入和输出文件
互不冲突时，仍可在原目录导出，已有的同一份 `batch_summary.json` 保持不变。

恢复批次或重试后，`scripts/analyze.py` 会在生成报告前核对 `batch_summary.json`
和 `batch_results.json`。如果任务总数、出现错误的任务数、至少一次通过或所有试次均通过的
任务数不一致，命令会指出冲突字段并以状态码 1 退出。请等批次完成，或恢复同一次运行中
相互匹配的文件后重试。历史批次仍可缺少汇总文件或部分计数。

如果归档中没有 `batch_summary.json`，而目标目录中已有该文件，请改用新的
`--output-dir`。分析命令会在写入任何报告前停止，避免把其他批次的统计数据
和本次结果放在一起。

`scripts/analyze.py` 遇到无法加载所选任务 YAML 的损坏任务元数据
（无效 YAML、重复键或无效 UTF-8）时，会输出单条诊断信息并以状态码 1
退出，不再抛出 traceback。`scripts/prompt_task.py` 对上述解析错误以及
根节点不是映射、缺少或空白 `task_id` 也采用同样的清晰报错方式，并发生在
写入任何试验报告或发起网关请求之前。

仍可将报告导出到原批次目录。已有的 `summary.txt`、`summary.csv` 和
`report.json` 必须是没有其他硬链接的普通文件。如果其中任何一个路径是
符号链接或目录，分析命令也会在写入报告前停止。请改用新的
`--output-dir`，以保留原有链接和文件内容。

分析脚本会先写完这三份汇总报告和需要复制的 `batch_summary.json`，
再逐个替换原文件。请为新文件和可能需要恢复的旧报告备份预留空间。
写入或备份失败时，原汇总文件保持不变。替换失败时，脚本会恢复先前
替换的文件，并删除本次新建的汇总文件。如果恢复失败，请在重试前检查
报错中列出的文件和备份目录。清理警告会指出需要检查的临时目录，
导出状态保持不变。

发布过程中按 Ctrl+C 时，脚本会先撤回未完成的替换，再传递中断。
若最后一个文件已替换成功，则保留整组新报告。若在恢复过程中再次中断，
请先检查标准错误中提示的备份目录，再重试。
每个文件单独进行原子替换。如果进程意外退出，
请重新导出整组报告。

当汇总中的 `trials_per_task` 为 N 时，脚本会根据已有试验结果，核对 `pass_at_N`、
`pass_hat_N` 和 `mean_pass_at_1` 是否在可能的范围内。通过标记缺失或为 `null`
时，该次试验的结果仍未知。例如，两次试验中一次通过、一次未知，该任务就计入
`pass_at_2`。一次失败、一次未知则不能计入 `pass_hat_2`。出错的试验即使保留了
通过标记，也只计入尝试总数，不计入通过次数。各项计数还必须与同一批任务相符。
例如，一个任务一次通过、一次失败，`pass_at_2` 就至少比 `pass_hat_2` 多一。
即使只提供其中一项计数，也会据此缩小平均通过率的可能范围。

非空批次中每个任务都有 N 次试验时，分析脚本会在试验记录和汇总计数允许的范围内，
用最接近的整数通过次数核对 `mean_pass_at_1`。上下界都允许浮点舍入误差。
例如，整个批次只有两次试验，一次失败、一次未知，
即使汇总省略了其他通过计数，通过率也只能是 `0` 或 `0.5`。

汇总含有 `trials_per_task` 时，已填写的求和标记（`trial_score_sum` 或
`task_mean_sum`）必须为 `"fsum"`。即使汇总省略了 `avg_score`，其他值也会导致导出停止。

如果汇总含有 `trials_per_task` 和运行器的求和标记（`trial_score_sum` 或
`task_mean_sum`），即使缺少通过标记或 `mean_pass_at_1`，脚本也会核对
`avg_score`。每个任务都保留试验记录且所有未报错试验都有分数时，脚本会
对各任务的有效试验均分求平均。没有求和标记的归档仍需提供 `mean_pass_at_1`
且通过次数已知。
新汇总会记录 `"trial_score_sum": "fsum"`。运行器和分析脚本在每个任务内
使用 `math.fsum` 累加有效试验的分数，避免试验顺序改变均分保留四位小数后
的通过判定。对于没有该字段的旧汇总，分析脚本沿用内置的 `sum`。

汇总标有 `"trial_score_sum": "fsum"` 时，分析脚本还会根据每个任务自身的
有效试验核对已记录的 `avg_score` 和 `avg_passed`。分析脚本和集成测试第二阶段都将
缺失或为 `null` 的 `task_score` 视为未知。即使同一任务有其他试验缺分，未报错试验
填写的分数也必须是有限的 JSON 数字。例如，零分应写为 `0.0`，字符串 `"0.0"` 会导致检查失败。

如果任务有试验记录且所有试验都报错，
运行器会将 `avg_score` 记为 `0.0`，将 `avg_passed` 记为 `false`。
其中任一值不符时，分析脚本会在导出前报错。

在这类运行器归档中，某次试验超时后重试成功，整批的 `errored` 仍会计入该任务。
任务自身的 `error` 只有在每次试验都报错时才应有值。只要一次试验的 `error`
明确为 `null` 或空字符串，即使其他试验缺少该字段，分析脚本也会在替换报告前
拒绝与之矛盾的任务错误。只有每次试验都明确报错时，分析脚本才会拒绝任务中
表示无错误的 `error` 值。

只要归档保留了任务自身的报错信息，即使省略了试验明细或其中的 `error` 字段，
也能确定每次试验都报错。整批的 `errored` 计入该任务一次。该任务的通过次数为零，
尝试次数仍计入通过率的分母，其分数不参与整批均分计算。如果缺少 `error` 字段的
试验标记为通过，请在导出前核对并解决它与任务错误的矛盾。仅凭整批报错任务数
无法断定某个任务的所有试验均报错。

运行器先将有效试验的均分舍入到小数点后四位，再按 0.75 的阈值判定是否通过。
即使归档中缺少试验记录或单次分数，只要保留了 `avg_score` 和 `avg_passed`，
分析脚本仍会核对两者是否一致。例如，均分为 `0.7499` 时应为 `false`，
均分为 `0.75` 时应为 `true`。缺失的字段仍按未知处理。

同一类汇总中，任务有 N 条试验记录、通过 C 次时，`pass_at_1` 为 C/N，
`pass_hat_k` 为 C/N 的 N 次方。即使部分试验缺少判定，两项估计也必须
对应同一个整数通过次数。例如，试验两次通过一次，这两项分别为 0.5 和
0.25。执行出错的试验计入总次数且不能算通过。分析脚本会用仍然可能
的通过次数核对整批统计。只保留估计值时，N 取自 `trials_per_task`。
如果估计值和试验明细都缺失，任务的通过次数初始范围为 0 到 N。
汇总中每个出错任务仍须有至少一次未通过的试验。

如果有任务缺少试验明细，分析脚本仍会核对通过指标，但会跳过 `avg_score` 的重算。
任务均分经过舍入，无法还原计算整批分数时用的精确均值。

新汇总还会记录 `"task_mean_sum": "fsum"`。运行器和分析脚本使用 `math.fsum`
累加未经舍入的任务均分，避免评分完成顺序影响整批分数。两者都跳过没有有效试验的任务，
最后将总平均分保留四位小数。对于缺少该字段的旧汇总，请保留 `batch_results.json`
中的原始任务顺序。即使有 `trial_score_sum`，旧版仍按文件顺序逐项累加任务均分。

如果 `batch_results.json` 是空数组，运行器汇总中含有 `trials_per_task`，
并且 `trial_score_sum` 或 `task_mean_sum` 为 `"fsum"`，则该批次没有可计算的通过率。
汇总中如有 `mean_pass_at_1`，其值必须为 `null`，如有 `avg_score`，其值必须为零。
已记录的 `total_wall_time_s` 也必须为零。
分析工具会在导出报告前拒绝不符合这些条件的汇总。

对于非空批次，如果汇总包含 `trials_per_task`，且有 `mean_pass_at_1` 或任一
`"fsum"` 标记，分析工具会在导出前核对已记录的 `total_wall_time_s`。
脚本按文件顺序累加已知耗时，包括出错的试验，最后将总和保留两位小数。
如果某个任务缺少试验记录或部分耗时未知，该总和就是总耗时的下限。
如果耗时齐全，总耗时必须与该总和相等，核对通过后写入 `report.json` 的
`summary.total_time_s`。

在 `batch_results.json` 中，任务的 `avg_passed` 和试次的 `passed` 应使用 JSON 布尔值。
字段缺失或为 `null` 时，结果仍为未知。遇到 `"false"`、`1` 等其他值时，两个汇总工具
都会在写入报告前退出。请修正报错指出的字段，再重新运行命令。

两个工具在替换报告前都会检查试次用量。`input_tokens` 和 `output_tokens` 须为
非负整数（也接受 `8.0`），`wall_time_s` 须为有限的非负秒数。未知值可省略或
填写 `null`，表格中显示为 `N/A`。实际测得的零值仍显示为零。
两个工具都按 `batch_results.json` 中记录的原始数字检查 token 数。例如，
`8.0000000000000001` 含有小数部分，会停止导出；`9007199254740993.0`
则按整数 `9007199254740993` 计入用量。

两个汇总工具在写入输出前都会拒绝批次结果中重复的 JSON 字段。分析工具也会
检查批次摘要。每个字段只保留一个值，避免后一个通过标记覆盖失败记录。

两个工具生成表格和 CSV 时，如果四舍五入会把其他数值显示为 `0`、`0.75` 或 `1`，
Task Score、Avg Score、Pass@1 和 PassHatK 列会保留更多有效数字。例如，未达标的
均分 `0.7499` 仍显示为 `0.7499`。耗时列沿用原有格式。

任务和试次的通过率通常保留一位小数。如果舍入会掩盖通过或失败记录，
两个汇总工具的表格和 `report.json` 会保留更多小数位。例如，2,001 次试验中
有 2,000 次通过时，表格显示 `99.95%`，`trial_pass_rate` 记为 `99.95`。

试次明细或 `passed` 字段缺失时，如果批次汇总包含 `trials_per_task` 和
`"trial_score_sum": "fsum"`，且批次计数或平均通过率能唯一确定通过次数，
`scripts/analyze.py` 会在 `summary.txt` 和 `report.json` 中使用整批试次的统计结果。
例如，两个任务各试验两次，`pass_at_2=1` 和 `pass_hat_2=1` 表示四次中有两次通过。
无法确定整批通过次数时，仍按任务错误或估计值能确定的次数统计，其余任务只计入
保留的试次和明确记录的通过次数。单次试验的未知判定保持不变。
`scripts/summarize_results.py` 仍只统计保留的试次和明确记录的通过次数。

如果任务出错，即使保留了成功的试次，`scripts/summarize_results.py` 和
`scripts/analyze.py` 也会在 Overall 列显示 `ERROR`，该任务不计入通过数。
在 `report.json` 中，该任务的 `overall_passed` 为 `null`。
分数和各次试验结果保持不变。

两个命令在文本汇总中都会将多行任务名和失败原因按列对齐。续行中的空白单元格
仍属于同一次试验。制表符从每个单元格的起点算起，按每 8 个显示列一个制表位展开。
CSV 保留原始单元格内容。

失败的试验可能在 `batch_results.json` 中将 `trace` 显式记录为 `null`，而不省略该键。
两个汇总工具会将其视为缺失轨迹，在表格、CSV 和 `report.json` 中保留该试次、
空的 Trial ID、判定结果及失败原因。其他非字符串的 `trace` 值仍然无效。
两个命令都会在生成报告或替换旧文件前报错，指出任务和试次的下标（从 0 开始）。

在 Windows 上汇总 POSIX 归档时，`trace` 字段可以保留
`//work/T001_abc123.jsonl` 这类路径。两个工具都会按文件名
`T001_abc123.jsonl` 查找保存的报告，保留 Trial ID `abc123` 及匹配的失败分类。

重新评分后，请使用与 `batch_results.json` 同一次运行生成的报告。即使两次评分都未通过，
只要任务总分或双方都有记录的任一维度分数不同，两个汇总工具都会略去旧报告的失败原因，
并保留当前的分数和判定结果。旧报告缺少的分数不参与比较。

重试后若 `passed` 为 `true`，仅匹配 `status` 为 `"succ"` 的报告。
先前的缺失评分提示和没有状态的失败分类不会出现在已通过的试次旁，也不会计入失败分布。
尚无判定结果的试次仍可使用这些归档诊断。

若多个归档报告指向同一轨迹，两个汇总工具都会跳过内容冲突的副本。即使在嵌套字段中，
JSON 布尔值与数字（如 `true` 和 `1`）也视为冲突。改变对象的键顺序或把 `1` 写作
`1.0` 不影响诊断。

`scripts/analyze.py` 或 `scripts/summarize_results.py` 读取逐次试验报告时，如果某个报告
在加载时抛出 `OSError`、`ValueError` 或 `RecursionError`，会跳过该文件并在 stderr 输出
`Skipping <path>: <error>` 警告。这包括无效 UTF-8、重复字段以及深层嵌套的 JSON 元数据
（`RecursionError`）。格式错误的 JSON 会被直接跳过而不输出警告。同目录下其他可读报告
仍会正常加载并纳入汇总。

如果无法列出报告目录，两条命令都会在替换汇总前退出。请检查目录权限后重试。
若可选的 `--report-dir` 目录不存在，仍会提示警告并根据批次结果生成汇总。

在表格和 CSV 汇总中，如果同一任务的每次试验都有唯一的正整数编号，Trial 列会沿用这些编号。
例如，使用 `--retry-failed` 时，如果第 1 次试验仍在等待重试，首行可能显示为 #2。
已完成批次的汇总含有 `trials_per_task` 和 `"trial_score_sum": "fsum"` 时，
`analyze.py` 会在覆盖导出文件前检查带编号的任务。每个任务从 1 到 `trials_per_task`
的编号都必须恰好出现一次，顺序不限。校验失败时，请恢复同一批次的结果和汇总。
完全没有编号的任务和旧版归档仍可按文件顺序从 #1 开始编号。
`summarize_results.py` 遇到无效编号时也仍按文件顺序编号。
在 `report.json` 中，每次试验的整数字段 `trial` 沿用相同的编号。
`trial_id` 仍记录轨迹文件名中的后缀，可以为空。

两条汇总命令和集成检查都会核对未报错试验的轨迹路径（`trace` 或 `trace_file`）。
即使试验编号不同，也不能重复使用同一路径。请恢复原始试验记录后再导出。
检查无需访问轨迹文件，不同目录可以有同名文件，旧版试验也仍可省略路径。
如果已保存报告中的轨迹文件名和任务 ID 对应多次试验，两条汇总命令都会保留评分，
但不展示这份诊断，也不将其计入失败分类。报告缺少任务 ID 时，文件名须在所有任务中唯一。
如需查看各次运行的诊断，请分别导出。

如需校验批次并丢弃汇总内容，可为 `--output` 指定系统空设备的原名，在 POSIX 上用
`/dev/null`，在 Windows 上用 `nul`。其他设备以及指向空设备的链接仍会被拒绝。

使用 `summarize_results.py --output` 时，请为汇总结果单独指定文件。命令会拒绝覆盖所选批次、
用于定位批次的配置文件和已加载的逐试次报告，也会拒绝指向这些输入的链接。已有汇总文件仍可覆盖。
在 Python 使用 ASCII 文件系统编码的 POSIX 系统上，脚本按 UTF-8 编码查找配置中
`trace_dir` 指定的目录，并在写入成功后正确显示 UTF-8 输出文件名。

| 问题 | 修复 |
|---|---|
| setup 后 `uv` 命令找不到 | `python -m pip install --upgrade uv`(重跑 setup) |
| `command not found: ce-runner` | 使用 `uv run ce-runner ...` 而非裸 `ce-runner` |
| Gateway 服务被禁用 / 未安装 | 重跑 `python scripts/setup_env.py`(自动安装并启动) |
| Gateway 运行中但不可达 | `openclaw gateway restart` |
| Docker permission denied | `sudo usermod -aG docker $USER && newgrp docker` |
| Sandbox 镜像构建慢 / 在 TUNA 上失败 | 已处理 —— setup 会把 Dockerfile 修补到官方 PyPI;需要时通过 `Dockerfile.agent.bak` 恢复 |
| 环境被污染 | `uv run python scripts/check_openclaw_env.py --fix` |
| Mock 服务端口冲突(9100–9116) | `ss -tlnp \| grep 91` 定位后 kill |
