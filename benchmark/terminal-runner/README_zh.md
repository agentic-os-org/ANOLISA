# terminal-runner

[English](README.md)

本文介绍如何通过 [harbor](https://github.com/harbor-framework/harbor) 平台测试 terminal-bench 任务，重点对比两种实现方式 — **Installed mode** 和 **External mode** — 的差异、各自优缺点及使用方法。

---

## 两种模式，两条支撑路径

[harbor](https://github.com/harbor-framework/harbor) 在 Docker 容器内运行 agent 评测。它支持两种提供 agent 的方式：

### Installed mode — harbor 原生支持

内建于 harbor。agent 实现 `install()` 方法 — harbor 在 `setup()` 阶段自动调用，在容器内动态安装 agent 运行时（如通过 nvm 安装 Node.js + openclaw）。Docker 镜像保持干净，安装过程每次 trial 都会执行。

```bash
harbor run --agent openclaw ...
```

- **谁来支撑：** Harbor 通过 `--agent <name>` 原生支持。
- **代价：** 每次 trial 重新安装 agent（增加启动耗时）。

### External mode — harbor 的可扩展接口

Harbor 提供 `BaseAgent` + `--agent`，这是一个允许你接入任意运行在容器外部的 agent 的接口 — 宿主机 CLI、HTTP 服务背后的远端 agent，任何形式。外部 agent 通过 `environment.exec()` 与容器通信。

```bash
harbor run --agent-import-path external_agent.openclaw_external_agent:OpenClawExternalAgent ...
```

- **谁来支撑：** Harbor 的 `BaseAgent` API。任何人都可以实现外部 agent。
- **优势：** agent 在宿主机安装一次，跳过每次 trial 的安装开销。容器内无需运行 agent。

### 本仓库

External mode 的一个**可运行示例**，以 OpenClaw 作为宿主机端 agent：

```
OpenClaw (宿主机 LLM) <-> OpenClawExternalAgent (路由器) <-> Harbor Docker 容器
```

同样的模式适用于 Claude Code、Codex 或任何 agent CLI。

---

## 在宿主机安装 OpenClaw

External mode 在宿主机运行 agent CLI。对于本仓库的 `openclaw_external_agent` 来说，需要 `openclaw` CLI 在宿主机 PATH 中可用。如果你自己实现 `xxx_external_agent.py`，则安装对应的 agent CLI 即可。

```bash
# 需要 Node.js >= 22.19（推荐 Node 24）
npm install -g openclaw
openclaw --version
```

API key 和模型配置请参考 [OpenClaw 文档](https://github.com/openclaw/openclaw)。

---

## 仓库内容

```
terminal-runner/
├── external_agent/
│   ├── __init__.py                  # 包标记文件（无导入，懒加载）
│   └── openclaw_external_agent.py   # 外部 agent 适配器（继承 harbor BaseAgent）
├── scripts/
│   └── setup.sh                     # 克隆 harbor 上游 + 数据集，安装 harbor
├── .gitignore
├── LICENSE
├── README.md
└── README_zh.md
```

### 不在仓库内（由 `setup.sh` 克隆）

- `harbor/` — harbor 上游框架
- `dataset/` — terminal-bench 任务数据集

---

## 快速开始

### 前置条件

- Python ≥ 3.12
- Docker ≥ 24，需 **compose v2 插件**（`docker compose version` 必须可用）
- Node.js ≥ 22.19 + `openclaw` CLI 在宿主机 PATH 中（仅 external mode 需要）
- `git`、`git-lfs`

### 安装

```bash
git clone https://github.com/agentic-os-org/ANOLISA.git anolisa
cd anolisa/benchmark/terminal-runner
./scripts/setup.sh -h
./scripts/setup.sh
```

`-h`/`--help` 会打印支持的参数和环境变量，不会触碰文件系统。
未知参数（包括 `--help --bogus` 这类混合形式）会以状态码 2 退出。

`setup.sh` 做了什么：
1. 检查 Python 版本 — 若 < 3.12，自动检测并初始化 conda（优先使用已加载的 `conda` shell 函数、`PATH` 中的 `conda` 或 `CONDA_EXE`，通过 `conda info --base` / `conda shell.bash hook` 加载，回退探测 Miniconda/Anaconda/Miniforge/Mambaforge 及 `/opt/conda` 等常见安装目录），按需创建 3.12 环境（环境名可通过 `CONDA_ENV_NAME` 配置，默认 `terminal-runner-py312`；按字符串精确匹配，`01` 与 `1` 视为不同环境）
2. 创建 Python 虚拟环境 `.venv/`
3. 按需克隆 harbor 上游 → `harbor/`，并选择 `HARBOR_REF`（默认 `v0.15.0`）
4. 按需通过 Git LFS 从 HuggingFace 克隆数据集 → `dataset/`，并选择 `DATASET_REF`（默认 `main`）
5. 两个 checkout 均成功后，通过 `.venv/bin/python -m pip install -e` 安装 Harbor

setup 在操作两个仓库前检查 `.venv/pyvenv.cfg`、`.venv/bin/activate`、虚拟环境中的
pip 和 Python 版本。如果 `.venv` 中的 Python 低于 3.12，请用 Python 3.12 或更高版本
重建环境。若缺少 pip，可运行 `.venv/bin/python -m ensurepip --upgrade` 后重试。
脚本只使用虚拟环境中的 pip。执行第三方 conda 与 `.venv` 激活钩子时会临时放宽
`nounset` 并在激活后立即恢复，激活返回非零状态仍会中止 setup。

重新执行 setup 也会为已有仓库选择这两个 ref。已有 clone 会在 origin 可访问时
fetch tags；fetch 失败时仍可使用本地缓存的 ref。ref 不存在或本地修改阻止 checkout
时，setup 会在 pip 安装前停止并显示 checkout 错误。处理本地修改或选择可用的 ref
后重新执行；checkout 不会强制丢弃你的修改。

> **注意：** Harbor 锁定到特定 release（`v0.15.0`）以保证稳定性。如有需要可通过 `HARBOR_REF` 覆盖。

覆盖源地址：

```bash
HARBOR_URL=git@github.com:your-fork/harbor.git \
HARBOR_REF=v0.15.0 \
DATASET_URL=https://huggingface.co/datasets/<org>/<dataset> \
DATASET_REF=main \
  ./scripts/setup.sh
```

---

## 使用方法

### External mode（本仓库）

```bash
source .venv/bin/activate
export PYTHONPATH=$(pwd)

harbor run \
  --agent-import-path external_agent.openclaw_external_agent:OpenClawExternalAgent \
  -p dataset/nginx-request-logging \
  -m openai/qwen3.6-plus \
  --agent-env OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --agent-env OPENAI_API_KEY=sk-xxxxx
```

External agent 将 `-m` 指定的模型写入本次试验的配置。宿主机的
`agents.defaults.model` 可以是模型名称，也可以是带有 `primary` 和
`fallbacks` 的对象。对于对象形式，试验会替换 `primary`，并保留原有的备用模型。
如果选中的 agent 单独配置了模型，试验也会覆盖该模型；其他 agent 和宿主机配置不变。

如果 OpenClaw（如 2026.4.14）在第一轮开始前拒绝 `--model` 参数，运行器会去掉
该参数重试，使用本次试验配置中选定的模型。其他错误不会触发这次兼容性重试。

Provider 覆盖会从 `--agent-env`（或宿主机环境）读取 `<PROVIDER>_BASE_URL`
与 `<PROVIDER>_API_KEY`。仅提供 `<PROVIDER>_API_KEY` 而未设置
`<PROVIDER>_BASE_URL` 时，如果宿主机 `openclaw.json` 已为该 provider 定义了非空
`baseUrl`，运行器会保留或恢复该条目、写入试验密钥并补齐目标模型声明；若宿主机
`openclaw.json` 未定义该内置 provider，则不会合成缺少 `baseUrl` 的配置，直接由
试验环境变量传入密钥。复制宿主机 `models.json` 时，运行器会将被覆盖的 provider
与试验 `openclaw.json` 保持同步，或移除不再对应的陈旧缓存条目，防止宿主机旧配置
覆盖本次试验设置。

如果宿主机上的 provider 没有密钥，试验同时提供了 URL 和密钥，已声明的模型
仍会继承该 provider 的 `api`（例如 `anthropic-messages`）。模型单独指定的
`api` 优先。此时运行器不会将宿主机上该 provider 的 URL 和请求头复制到试验配置中。

External agent 使用 OpenClaw 最近返回的非空 `meta.agentMeta.sessionId` 设置
下一次调用的 `--session-id`，并按该会话统计每轮 token 用量。如果后续回复更换
了 ID，只统计新会话的用量。回复缺少 ID 时沿用上次的选择。Harbor 中的
`openclaw.session_id` 仍反映最后一条回复本身提供的 ID。已知会话 ID 时，
只有对应的会话 JSONL 存在才会在试验元数据中写入 `session_tokens`。
如果所有轮次都未返回 ID，运行器读取本次试验配置目录中最新的会话 JSONL
普通文件，跳过稍后写入的 `*.trajectory.jsonl` 轨迹文件。
如果多个会话的最新修改时间相同，运行器会省略用量。如果选中的
会话没有可用轮次，运行器会省略用量，不会借用旧会话的统计。

OpenClaw 缩短工具输出时，可能用新 ID 重新写入后续消息。对于含 `parentId`
的会话，运行器只统计从根到最后一条记录的路径。工具结果和元数据也可以连接
相邻轮次。若关联记录的 ID 缺失或重复、父记录未先出现，或未关联的轮次混入
带关联的会话，运行器会省略 `session_tokens`。没有关联字段的日志仍按文件
顺序统计。

运行器统计助手消息的 token 用量，同时兼容缺少 `message.role` 字段的旧记录。
损坏的记录和其他角色的消息不影响总量和输入增量。如果同一 JSON 对象中
用于识别轮次或统计 token 的字段重复出现，运行器会跳过该条记录。
后续具有相同事件 ID 的有效记录仍可计入统计。对于没有关联字段的日志，
重复的非空白事件 ID 只计一次。
如果 ID 缺失、为空或仅含空白字符，运行器会把每条有效记录单独计为一轮。
每轮的
`totalTokens` 须为正整数，`input` 和 `output` 须为非负整数，缺省按零计算。
总量为所有有效轮次的输入和输出之和，输入增量按相邻有效轮次计算。
没有有效轮次时，试验元数据中不写入 `session_tokens`。

### Installed mode（harbor 内置）

Installed 模式下，harbor 内置的 `openclaw` agent 在**容器内**运行 OpenClaw（通过 nvm + npm 自动安装）。内置 agent 仅支持固定的一组 provider（`openai`、`anthropic`、`nvidia`）；对于任何 OpenAI 兼容端点（如 DashScope），请使用 `openai` provider 配合 `OPENAI_BASE_URL` / `OPENAI_API_KEY`。Qwen 模型不支持 thinking 模式，需传 `--agent-kwarg thinking=off`。

```bash
source .venv/bin/activate

harbor run \
  --agent openclaw \
  -p dataset/nginx-request-logging \
  -m openai/qwen3.6-plus \
  --agent-env OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --agent-env OPENAI_API_KEY=sk-xxxxx \
  --agent-kwarg thinking=off
```

### 工作原理（单次迭代）

1. 在宿主机启动 `openclaw --profile <trial-profile> agent --local --json --message ...`
2. 流式读取 stdout/stderr，附带心跳 + 三重安全防护（总超时、无输出超时、stdout 上限）
3. 从 OpenClaw 响应中提取 bash 命令（toolCall 或 `bash` 代码块）
4. 通过 `environment.exec()` 在 harbor 容器中执行每条命令
5. 将结果反馈给 OpenClaw 进入下一轮迭代
6. 当 OpenClaw 输出 `TASK_COMPLETE` 或达到 `OPENCLAW_MAX_ITERATIONS` 时停止

如果 shell 代码块的起始标记前有一到三个空格，运行器会从每行开头移除至多同样数量的空格。
这样，here-document 的结束标记可以顶格，正文中额外的缩进也会保留。

当一段 shell 命令分散在多个回复块中时，运行器会保留命令内的空行和仅含空白字符的行。
例如，使用 here-document 生成邮件时，邮件头与正文之间的空行会保留。

对于 shell 代码块和 `exec` 调用，运行器会跳过全空白命令，保留传给 Harbor 的命令首尾空白。
例如，文件名末尾经过转义的空格仍属于最后一个 shell 参数。

对于 Markdown 行内链接，运行器会根据可见的链接文字判断任务是否完成。
例如，`[report](logs/TASK_COMPLETE.md)` 会让试验继续。链接目标或标题中的
`TASK_COMPLETE` 仅作为引用。
单行引用定义（例如 `[log]: logs/TASK_COMPLETE.md`）也不会结束任务。

如果用双波浪线划掉完成标记（`~~TASK_COMPLETE~~`），试验会继续。
后续未划掉的 `TASK_COMPLETE` 仍可结束试验。

Agent 用下划线强调否定值时，试验也会继续，例如 `TASK_COMPLETE: _false_` 和 `TASK_COMPLETE: __no__`。
状态字段为 `TASK_COMPLETE: 0`、`TASK_COMPLETE: null` 或 `TASK_COMPLETE = no` 时，试验会继续。
在 JSON 中，即使 `{"TASK_COMPLETE": false}` 的冒号前后有空行，试验也会继续。
零值后跟英文句号时，试验也会继续，例如 `TASK_COMPLETE: 0. Still testing.`。
执行过命令后，如果 Agent 在同一行先解释此前无法确认完成，再明确给出完成标记，试验会结束。
例如 `I could not report TASK_COMPLETE earlier. Tests passed. TASK_COMPLETE`。

对于 `I cannot report TASK_COMPLETE yet` 这样的否定表述，在同一段内
的 `report` 前后换行不会让试验提前结束。后续段落仍可明确确认完成。

外部 Agent 会忽略 HTML 注释中的 `TASK_COMPLETE` 和 shell 示例代码块。
注释可以紧跟在同一行的正文后面，直到遇到 `-->` 或回复结束。
在 shell 代码块内，`<!--` 和 `-->` 会作为命令内容保留，包括 here-document 中的标记。

如果 CLI 正常退出，但标准输出和标准错误都没有返回 JSON 回复，试验会报错并停止。
若日志对象或数组含有尾随逗号，或整数位数、嵌套深度超出 JSON 解码器限制，运行器会跳过整条记录。
即使日志跨越多行，其中的历史回复也不会提前结束当前轮次。
触发无输出超时时，只有两个输出流均未收到代理回复才允许重试一次。
如果超时前收到了多条元数据记录，重试会采用第一个可用的 `meta.agentMeta.sessionId`。
启动日志中的空 ID 不会遮蔽后续记录中的会话 ID。
若标准错误流已收到回复后再超时，试验会失败并保留回复供排查。
运行器不会重新提交该轮提示，也不会执行其中的命令。
正常退出时收到不含命令的有效回复，运行器仍可继续下一轮。

只有空白文本或空内容列表的消息不算有效回复。例如，标准输出中的空白文本不会掩盖标准错误中的中止信号。即使正文为空，只要消息、`meta.toolCalls` 或 `meta.tool_calls` 中的工具调用提供了非空白的 `name` 或 `function.name`，仍算有效回复。只有调用 ID 或参数的记录不算回复。

解析 shell 代码块和完成标记时，运行器先读取 `meta.finalAssistantVisibleText`，
再读取消息中的可见文本或文本块。只有两者均为空或缺失时才使用
`meta.finalAssistantRawText`，避免原始草稿覆盖可见回复和 Harbor 记录的最终消息。

当 OpenClaw 输出多个 JSON 对象时，运行器先检查标准输出，再检查标准错误，采用遇到的第一个明确失败信号或可用回复。如果某个响应只包含标记为 `isError: true` 的消息，即使元数据重复了诊断内容，也不会掩盖后续的中止信号或可用回复。如果本轮只收到带文本的 `isError: true` 消息，无输出超时机制仍将其视为已收到回复，不会重发同一个提示。

如果同一条消息中多次出现 `isError`，只要有一次为 `true`，运行器就将这条消息视为诊断信息。同一响应中的其他消息仍可提供命令或确认任务完成。

即使 CLI 退出码为 0，当前轮次也可能失败。如果响应中的 `meta.aborted` 为 `true`、`meta.stopReason` 为 `error`、`aborted` 或 `length`，或 `meta.error.kind` 为非空字符串，外部 Agent 会将试验标为失败。`length` 表示模型已达到输出上限，即使 JSON 结构完整，回答也可能被截断。试验元数据会保留该轮响应和此前的命令结果。Agent 不会执行该轮响应中的命令，也不会接受其中的 `TASK_COMPLETE`。

同一条 JSON 回复重复给出状态字段时，只要其中有明确的失败信号，试验就会停止。
例如，第二个 `stopReason` 的值为 `stop` 时，先前的 `length` 仍然有效。
Harbor 会记录导致失败的停止原因，并保留 CLI 原始输出以供排查。

OpenClaw 直接子进程退出后，runner 会继续收集输出，直到 stdout 和 stderr 均到达 EOF，并始终检查原有超时和 stdout 大小守卫。因此，后代进程保持管道打开时，等待仍受限制；限制允许范围内的尾部输出会被保留。总超时守卫为 `max(OPENCLAW_TIMEOUT, 600)` 秒；无输出守卫仅在从未收到 stdout 时生效。

守卫触发时，运行器会记录原因、停止收集输出并关闭管道读端。运行器会终止仍在运行的 OpenClaw 进程，在 POSIX 系统上还会尝试终止它的独立进程组。达到总超时或超过输出上限时，即使直接子进程已成功退出，本轮也会失败。运行器会保留已收集的输出供排查，跳过本轮命令，并保留原有的非零退出码。

如果 Harbor 在 OpenClaw 首次调用或重试期间取消试验，外部代理会终止本次调用，等工作线程完成清理后再向调用方返回取消状态。仍在排队等待工作线程的调用会被跳过。

在 `setup()` 阶段，宿主机上的 `docker ps` 和 `docker inspect` 调用受 `DOCKER_INSPECT_TIMEOUT`（默认 30 秒）限制。若 Docker CLI 调用超时或 `setup()` 被取消，运行器会先终止并回收子进程（及其 POSIX 进程组），再报告超时或传播取消状态；`docker inspect` 镜像名与工作目录输出中的非 UTF-8 字节会使用替换字符解码，避免初始化崩溃。

### 命令反馈长度限制

运行器用一个 `--message` 参数发送命令结果，最多 131,071 个 UTF-8 字节。如果 OpenClaw
在 `meta.finalPromptText` 中回传提示词，运行器会计算 JSON 转义后的长度，并根据回复
所在的输出流使用 `OPENCLAW_MAX_STDOUT_BYTES` 或 `OPENCLAW_MAX_STDERR_BYTES`
作为限额。运行器先扣除上一轮回复中提示词以外的字节数，再将剩余空间的至多八分之七
用于反馈，为下一轮回复增长留出余量。回复增长过多时仍可能触发输出上限。
如果另一条输出流的诊断日志也包含相同的提示词，运行器会按实际回复所在流的字节上限
和回复使用的 JSON 转义方式计算下一轮消息的长度。如果日志和回复在同一条流中
都回传提示词，运行器会将可用空间分给各个副本。只要其中一份使用 Unicode 转义，
就会按转义后的长度预留空间。

下一轮每条命令最多收到 2,000 个字符的标准输出和 500 个字符的标准错误，包含省略标记。
运行器直接从原始输出截取首尾。即使最后的诊断超出 `harbor_executions` 保存的前缀，
代理仍有机会看到它。

对于 `find . -print0` 等使用 NUL 分隔记录的输出，下一轮提示词会把每个 NUL
显示为 `␀`（U+2400），以区分相邻文件名。`harbor_executions` 保存的标准输出和
标准错误前缀会保留原始 NUL 字符。

运行器会保留缩短字段的首尾，用 `[truncated]` 标记省略部分。若命令数量过多，连标签都
难以容纳，则保留整批结果的首尾。`harbor_executions` 中的执行记录沿用原有限制。

### 每次试验隔离

每次试验都使用新建的 `~/.openclaw-<profile>` 目录。如果根据 Harbor 会话 ID 生成的路径已被占用，运行器会保留原路径，为本次试验分配独立的配置目录。运行结束后，可在试验元数据的 `openclaw_profile_dir` 字段中查看实际路径。

运行器为每次代理调用设置 `OPENCLAW_STATE_DIR` 和 `OPENCLAW_CONFIG_PATH`，覆盖宿主机和 Harbor 传入的同名路径，并在调用环境未显式指定时清除继承的 `OPENCLAW_HOME` 和 `OPENCLAW_CONFIG`，确保重试使用同一份试验文件。

生成试验用 `openclaw.json` 时，运行器不仅会将 `agents.defaults.sandbox` 设为 `{"mode": "off"}`，还会将选中 `agents.list` 条目上的 `sandbox` 覆盖为 `{"mode": "off"}`（按 `OPENCLAW_AGENT_ID` 不区分大小写匹配；使用默认 `"main"` 且列表中无 `"main"` 条目时回退匹配 `"default": true`），同时保持其他条目和宿主机 `~/.openclaw/openclaw.json` 不变。

### 自动 skill 提示

Skill 提示按优先级从高到低加载：

1. **`dataset/<task>/skill.md`** — 手动覆盖文件。若存在，内容原样注入（截断至 3000 字符）。始终生效。
2. **`dataset/<task>/solution/solve.sh`** — 自动解析为分步提示。**默认禁用**，设置 `SKILL_FROM_SOLUTION=1` 启用。

数据集目录通过 `DATASET_DIR` 环境变量解析（默认 `dataset`，相对于 `harbor run` 的工作目录）。

通过 Harbor `--agent-env` 设置的 `DATASET_DIR` 和 `SKILL_FROM_SOLUTION` 仅在当前试验中优先于宿主机设置。即使宿主机已启用参考解法提示，也可以用 `--agent-env SKILL_FROM_SOLUTION=0` 关闭。手动提示仍然优先。如果运行器已找到手动 `skill.md`，但文件内容为空白或读取失败，本次试验将不带提示继续运行，即使已启用参考解法提示。

设置 `SKILL_FROM_SOLUTION=1` 时，自动解析会移除未加引号的行尾 shell 注释，并保留引号内或转义命令文本中的 `#`。
对于 `size=$((1 << bits))` 和 `(( size = 1 << bits ))` 这样的单行 Bash 算术表达式，
提示会保留左移运算，并将后续命令列为单独的步骤。表达式之后仍可使用 heredoc。
仅当整行与结束标记完全匹配时，heredoc 才会结束。使用 `<<-` 时，解析器会移除正文和结束标记行开头的制表符，保留空格。
简单覆盖写入（`cat > file` 或 `tee file`）时，生成的 Approach 步骤可以用简短的写入提示。
追加写入（`cat >> file`、`tee -a file`）或转换内容（`sort -u > file`）时，步骤会保留接收输入的命令，说明如何处理 heredoc 正文。

---

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `OPENCLAW_VERSION` | `2026.4.14` | `version()` 返回的版本号。 |
| `OPENCLAW_AGENT_ID` | `main` | 传给 `--agent` 的 OpenClaw agent-id。 |
| `OPENCLAW_TIMEOUT` | `600` | 单次调用超时（秒），传给 OpenClaw 的 `--timeout`。同时也是子进程总超时守卫的下限。 |
| `OPENCLAW_NO_OUTPUT_TIMEOUT` | `500` | OpenClaw 子进程在无 stdout 输出超过该秒数后被杀死（API 挂起守卫）。 |
| `OPENCLAW_THINKING` | `off` | OpenClaw 思考模式（`off` / `low` / `high`）。 |
| `OPENCLAW_MAX_ITERATIONS` | `0` | 最大 agent 循环迭代次数（0 = 不限）。 |
| `OPENCLAW_MAX_STDOUT_BYTES` | `102400` | stdout 超过该字节数时杀死 OpenClaw 子进程（无限生成守卫）。 |
| `DOCKER_EXEC_TIMEOUT` | `600` | 单条命令 `environment.exec()` 超时（秒）。 |
| `DOCKER_INSPECT_TIMEOUT` | `30` | `setup()` 阶段宿主机 `docker ps` 与 `docker inspect` 子进程单次调用超时（秒）。 |
| `DATASET_DIR` | `dataset` | 任务数据集目录路径（用于定位 `skill.md` / `solution/solve.sh`）。 |
| `SKILL_FROM_SOLUTION` | `0` | 设为 `1` 启用从 `solution/solve.sh` 自动生成 skill 提示。 |

Harbor 的 `--agent-env` 可覆盖宿主机的 `OPENCLAW_AGENT_ID` 和 `OPENCLAW_THINKING`。代理 ID 不区分大小写，以字母或数字开头，最多包含 64 个 ASCII 字母、数字、下划线或连字符。

数值限制优先使用 Harbor 通过 `--agent-env` 传入的有效值，仅影响当前试验。无效值会回退到宿主机设置。

---

## 许可证

Apache License 2.0，与 harbor 许可证一致。

---

## 致谢

- [harbor](https://github.com/harbor-framework/harbor) — agent 评测框架
- [terminal-bench](https://github.com/laude-institute/terminal-bench) — 任务数据集格式
- [OpenClaw](https://github.com/openclaw/openclaw) — 宿主机端 agent CLI
