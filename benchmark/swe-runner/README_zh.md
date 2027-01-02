# SWE-bench Runner

[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)

[English](README.md)

SWE-bench Runner 是一个本地 SWE-bench 批量运行工具。它负责加载 SWE-bench
数据集，准备每个实例的工作区，调用外部 agent 生成 patch，写出
`preds.json`，并封装 SWE-bench 官方 evaluation 流程。它还可以从 OpenClaw
local session JSONL 中补录 trace，并导出 CSV 指标。

当前内置两个 agent adapter：

- `cosh`：通过本机 `cosh` CLI 在 Docker 工作区中运行。
- `openclaw`：通过 OpenClaw local 模式为每个实例创建独立 profile 和 sandbox。

## 功能范围

- 运行 SWE-bench Lite、Verified、Full、Multilingual，或自定义 HuggingFace 数据集。
- 按实例 ID、正则和切片过滤任务。
- 串行或并发执行多个实例。
- 自动跳过已尝试实例，支持 `--redo` 强制重跑。
- 生成 SWE-bench evaluation 兼容的 `preds.json`。
- 为每个实例记录 result、run metadata 和 input manifest。
- 调用 SWE-bench 官方 evaluator 评估 patch。
- 从 OpenClaw local session JSONL 补录 trace，并导出 CSV。
- 支持用户提供 skill 目录和 per-case prompt 目录。

## 前置要求

基础依赖：

- Python 3.12+
- Docker，并确保当前用户可以访问 Docker daemon
- [uv](https://github.com/astral-sh/uv)
- 可访问 HuggingFace 数据集
- 可访问 SWE-bench evaluation 所需 Docker 镜像，或允许本地构建镜像

按 agent 额外准备：

- `cosh`：`cosh` 可执行文件在 `PATH` 中。
- `openclaw`：`openclaw` 可执行文件在 `PATH` 中。

运行前可以先检查：

```bash
docker info
which cosh
which openclaw
```

## 安装

克隆仓库后同步运行依赖：

```bash
git clone <repository-url>
cd swebench-runner
uv sync
uv run swe-runner --help
```

开发环境需要同步 dev 依赖：

```bash
uv sync --group dev
uv run --group dev pytest
```

构建 wheel：

```bash
uv build --wheel
```

## 快速开始

运行一个 SWE-bench Lite 实例：

```bash
swe-runner run \
  --agent cosh \
  --subset lite \
  --split test \
  --instance-id django__django-11999
```

运行 Lite 的前 10 个实例：

```bash
swe-runner run \
  --agent cosh \
  --subset lite \
  --slice 0:10
```

并发运行：

```bash
swe-runner run \
  --agent cosh \
  --subset lite \
  --workers 4
```

评估本次 run 生成的 patch：

```bash
swe-runner evaluate \
  --predictions ./output/run/preds.json \
  --subset lite
```

根据 run metadata 从 OpenClaw profiles 补录并分析 trace：

```bash
swe-runner analyze-traces \
  --run-metadata ./output/run/run_metadata.json
```

## 命令概览

```text
swe-runner
├── sample-cases    跨仓库抽取少量用例
├── run             运行实例并生成 patch
├── evaluate        调用 SWE-bench 官方 evaluator
├── analyze-traces  补录 trace 并导出 CSV
└── matched-usage   按共同用例比较模型用量
```

## `swe-runner sample-cases`

在用例预算有限时，可先生成一份尽量覆盖多个仓库的清单，再交给 agent 执行。
两条命令应使用同一版本的数据集和同一划分。

```bash
swe-runner sample-cases --subset lite --split test --count 6 --seed 42 --output smoke.txt
swe-runner run --agent cosh --subset lite --split test --instances-file smoke.txt
```

每轮从仍有剩余用例的仓库各取一条，达到 `--count` 后停止。种子（默认 `0`）
决定仓库和用例的顺序。种子和划分内容相同时，重新排列数据行不会改变清单，
增加数量会在原清单末尾追加用例。分组使用 `repo` 字段的原值。
这种抽样优先覆盖不同项目，样本通过率未必能代表完整划分。

该命令读取数据划分，无需启动 agent。数量必须是正整数，且不能超过用例总数。
仓库名不能为空，实例 ID 必须唯一且能通过 `--instances-file` 原样读回。
请在已有目录中指定一个新文件。UTF-8 清单按抽样顺序排列，
`run` 仍按数据集顺序选取其中的实例。

## `swe-runner run`

`run` 是主流程命令。它会：

1. 先校验 `--agent` 名称与 CLI 参数，通过后再初始化日志和环境检查。
2. 检查 Docker、磁盘空间和目标 agent 可执行文件。
3. 加载数据集并应用过滤条件。
4. 为每个实例准备工作区。
5. 调用对应 agent adapter。
6. 从工作区提取 Git 差异作为 `model_patch`。若工作区内有未跟踪且尚无提交的嵌套 Git 仓库，提取时会跳过该仓库，保留父项目的修改。
7. 写入 per-instance result、`preds.json`、input manifest 和 run metadata。

### 补丁提取范围

提取 `model_patch` 时，仓库根目录与嵌套路径使用同一套排除策略：每条锚定
仓库根目录的排除规则都有对应的 `**/` 形式。因此 `pkg/foo.patch`、
`pkg/build/lib/x.py`、`pkg/pyproject.toml` 和 `pkg/docs/guide.md` 等嵌套
路径会像根目录下的同名路径一样被丢弃，而 `pkg/src/app.py` 等生产源码会保留。
该策略会有意同时从提交的 `model_patch` 中丢弃嵌套的项目/构建配置
（`pyproject.toml`、`setup.py`、`Makefile`、`Dockerfile`、`package.json`、
lockfiles）和文档（`docs/**`、`doc/**`、`*.md`、`*.rst`），与根目录策略
一致。根目录行为、二进制与 gitlink 剥离以及 `REPO_EXCLUDE_RULES` 均保持
不变。

从 Git 钩子启动运行器时，运行器读取所选仓库的版本和状态，并在任务工作区
暂存改动。这些 Git 命令会忽略从调用方继承的仓库、工作树、索引和对象库路径，
调用方的环境变量保持不变。

提取 `model_patch` 时，运行器使用 Git 默认的文件顺序。如果个人配置中的
`diff.orderFile` 指向实例工作区里不存在的文件，仍可正常提取补丁。
此设置只在提取时被忽略，原有 Git 配置保持不变。

即使 shell 设置了 `GIT_LITERAL_PATHSPECS`、`GIT_GLOB_PATHSPECS`、
`GIT_NOGLOB_PATHSPECS`、`GIT_ICASE_PATHSPECS` 或 `GIT_DIFF_OPTS`，
运行器仍会应用相同的文件排除规则，并要求 Git 提供三行差异上下文。
例如，设置 `GIT_LITERAL_PATHSPECS=1` 后，补丁仍会排除对
`tests/check.py` 的修改。只有暂存改动和提取补丁时调用的 Git 命令会
忽略这些设置。

### 子进程组隔离与超时清理

在 POSIX 系统上，`swe-runner` 调用的外部命令（如 `cosh`、`openclaw`、`docker`、
`git` 与环境检查）会在独立进程组（`start_new_session=True`）中运行。当命令超时
或被中断（如 `KeyboardInterrupt`）时，运行器会先向该隔离进程组发送 `SIGTERM` 并
等待短暂宽限期，再升级为 `SIGKILL` 以回收残留子孙进程（包括忽略 `SIGTERM` 的孙
进程），在有界时间内收集部分输出、关闭管道描述符并回收子进程后再向上抛出超时或中断
异常。

### 数据集

`--subset` 支持四个内置别名：

| 别名 | HuggingFace 数据集 |
|---|---|
| `lite` | `SWE-bench/SWE-bench_Lite` |
| `verified` | `SWE-bench/SWE-bench_Verified` |
| `full` | `SWE-bench/SWE-bench` |
| `multilingual` | `SWE-bench/SWE-bench_Multilingual` |

如果当前目录存在与别名展开后同名的目录，`run` 会在打开运行日志前停止。
请换个目录启动以使用 Hub 数据，或用 `--subset ./SWE-bench/SWE-bench_Lite`
等显式路径选择本地副本。

也可以传入自定义 HuggingFace dataset path：

```bash
swe-runner run \
  --agent cosh \
  --subset your-org/your-swe-dataset \
  --split test
```

如需读取单个本地文件，可以直接指定路径，例如 `--subset ./cases.jsonl`。
该文件中的数据对应指定的 split。支持 JSON 数组（`.json`）、每行一个对象的
JSONL（`.jsonl`）以及 Parquet 表（`.parquet`）。仍然可以按 ID、正则表达式
和切片过滤用例。
对于本地 JSON 和 JSONL 文件，`run` 会在过滤前逐行检查重复键。与 `evaluate`
一样，每个对象中的字段只能出现一次，嵌套的元数据也遵循这一规则。
替换 JSON 或 JSONL 文件时，即使保留了原来的修改时间，`run` 也会根据新内容
筛选用例并核对已保存的结果。

如果 `tasks.jsonl` 等符号链接指向无扩展名的缓存文件，`run` 和 `evaluate`
都会按链接名选择文件格式。链接指向的内容变化后，请使用新的评估运行 ID。

指定本地目录时，`run --subset ./cases --split dev` 会先查找 `cases/dev.parquet`，
再查找用 Datasets 的 `save_to_disk` 保存在 `cases/dev/` 下的分片，顺序与
SWE-bench 评测时一致。两者都不存在时，仍由 Datasets 自动查找分片。
生成补丁和评测时请使用相同的目录和分片名。

如果本地 `--subset` 路径不存在，`run` 和 `evaluate` 会在打开日志或检查代理环境
之前停止，并报告 `Error: Local dataset path not found: ...`。当 HuggingFace
`datasets` 在加载本地数据集时抛出 `OSError`，两条命令都会打印 `Error: ...` 并以
状态码 1 退出，而不是输出 traceback。
即使上级目录名含有 `cases[1]` 这样的字面方括号，文件缺失时也会保留原有输出。
如果数据集链接失效，两条命令都会在打开日志前停止。请恢复链接目标或改用已有文件。

自定义数据集需要提供 SWE-bench 兼容字段：`instance_id`、`repo`、
`version`、`base_commit`、`problem_statement`、`patch`、`test_patch`。
`image_name` 和 `docker_image` 为可选字段。

### 过滤顺序

过滤按以下顺序执行：

1. `--instance-id` 或 `--instances-file`
2. `--filter`
3. `--slice`

对于常规文本列，运行器只扫描实例 ID 来选取行，再按数据集顺序分批读取选中的任务。
只指定切片时无需扫描 ID。必填列缺失、含空值或类型为非文本时，仍先校验所有行再过滤。

命令行会在检查智能体环境或加载数据集之前，验证 `--filter` 中的 Python 正则表达式语法。

示例：

```bash
swe-runner run --agent cosh --instance-id django__django-11999
swe-runner run --agent cosh --filter "django__.*"
swe-runner run --agent cosh --slice 10:20
```

`--instance-id` 支持逗号分隔的多个 ID（重复 ID 只保留第一次，拒绝空 ID、Unicode `Cc` 控制字符以及 Unicode 行/段分隔符）：

```bash
swe-runner run \
  --agent cosh \
  --instance-id django__django-11999,matplotlib__matplotlib-18869
```

需要复用筛选集合时，可将实例 ID 按一行一个保存为 UTF-8 文件：

```text
# reviewed subset
django__django-11999
matplotlib__matplotlib-18869
```

```bash
swe-runner run --agent cosh --instances-file selected-instances.txt
```

文件允许空行、以 `#` 开头的整行注释、LF/CRLF 换行及 UTF-8 BOM；重复 ID 只保留第一次。
文件仅按 LF/CRLF 拆分记录，并在裁剪空白前拒绝 Unicode `Cc` 控制字符（含孤立 CR、制表符、
`U+000B`、`U+0085`）和 Unicode 行/段分隔符（`U+2028`/`U+2029`），避免隐藏字符把单条记录
静默拆分为多个 ID。`--instances-file` 与 `--instance-id` 互斥，空文件或无法读取的文件会在执行前
报错。文件只读取一次，解析出的 ID 保存到 run settings。匹配实例保持数据集
顺序，再应用 `--filter` 和 `--slice`；所选数据集中不存在的 ID 不匹配任何实例。

过滤后保留的 Git diff 必须是有效的 UTF-8 文本。如果含有无法解码的字节，
该实例会报告后处理错误，不会提交字节被改写或仅包含部分修改的 prediction。

### 续跑与重跑

每个选中的实例都需要独立的结果路径。例如，`team/case` 和 `team//case`
都会写入 `results/team/case.json`。这个文件也不能同时作为
`team/case.json/part` 的父目录。即使使用 `--redo`，也请先改用不同的实例 ID。

默认情况下，runner 会检查 `<output>/run/results/*.json`，跳过已经有
result 文件的实例。需要重新运行时使用：

```bash
swe-runner run --agent cosh --subset lite --redo
```

重新运行未能生成 prediction 时，会从 `run/preds.json` 中移除该实例之前的
条目，使评估反映最新保存的运行结果。其他实例的 prediction 会保留。

直接调用 `RunOutputStore.save_instance_result` 时，实例和预测的 `instance_id`
必须完全一致，包括大小写和命名空间。若不一致，该方法会在写入预测或续跑所用的
结果文件前抛出 `ValueError`。失败的尝试仍可不提供预测。

检查能否续跑时，runner 会逐条读取 `preds.json` 中按 ID 索引的对象或数组。
每条记录经过校验后，只保留实例 ID 和代理名称。内存仍需容纳最大的单条记录。

批量更新时，runner 会分段读取和写入 JSON。内存仍需容纳解码后的所有
prediction 和最大的单条记录。补丁中非 ASCII 字符较多时，转义后的文件
可能比这些数据大得多。

如果批次在保存部分结果后中止，运行器仍会报错。退出前，它会尝试把已完成的
尝试写入 `run/run_metadata.json`，以免续跑跳过这些实例时丢失追踪关联。
排队但未开始的实例不计入尝试次数。如果进程被强制终止或元数据文件不可写，
记录仍可能不完整。如果该元数据写入失败，运行器会记录日志，但不会替换
原始批次错误。

单实例结果文件必须严格落在 `<output>/run/results/` 目录内。写入结果或更新
`run/preds.json` 之前，runner 会以 `ValueError` 校验 `instance_id`——拒绝空白、
首尾含空格、Unicode 控制字符、反斜杠、绝对路径或 Windows 盘符路径、空或纯空白
斜杠路径段、`.` / `..` 越界段、以点结尾的路径段以及 Windows 保留设备名，并拒绝 `results/`、嵌套父目录或目标 JSON
文件上的符号链接与目录联接。标准 SWE-bench ID（如 `django__django-11099`、
`foo.bar-1_2`）以及相对斜杠命名空间 ID（如 `team/project/case-1`）继续受支持；
续跑扫描嵌套目录时，也会忽略保存的 `instance_id` 无法精确对应到该相对路径的文件。
同一输出目录先后保存 `team/case` 与 `team/case.json/part` 时，无论顺序如何，
一个实例的结果文件都会占用另一个实例需要的目录。runner 会在准备 agent 前
报告冲突，使用 `--redo` 时也会检查。请为冲突的实例另选 `--output`。

### Docker registry

如果需要从指定 registry 拉取 SWE-bench 镜像，可以使用
`--docker-pull-registry`。runner 会在创建日志、环境检查或拉取镜像之前校验该值：
它必须是显式 registry 主机（可选 `:port`，例如 `registry.example.com`、
`localhost:5000`、`127.0.0.1:5000` 或 `[::1]:5000`）及可选的小写仓库路径段，
不允许 URL 协议头、tag、digest、空白字符或空值/纯斜杠；单个末尾 `/` 会被规范化去掉。
校验通过后，runner 会先从该 registry 拉取镜像，再 tag 回原始镜像名供后续流程使用。

```bash
swe-runner run \
  --agent cosh \
  --subset lite \
  --docker-pull-registry registry.example.com
```

### Docker 镜像名称

工作区接口会在启动 Docker 或重置 checkout 前校验镜像名称。全为空白的
名称会抛出 `ValueError("Docker image name must not be empty")`。非空名称只要
包含 Unicode 控制字符（类别 `Cc`）就会抛出 `ValueError`，包括名称开头或
结尾的控制字符。例如 `"org/image:v1\n"` 会失败，而 `"  org/image:v1  "`
会拉取规范化后的 `org/image:v1`。

该校验覆盖 `pull_docker_image()`、`prepare_workspace_from_image()` 和
`DockerManager`。如果调用方在构造对象后修改镜像名称，manager 会在
`start()` 时再次校验。registry 和镜像代理规则仍记录在
[`DOCKER_REFS.md`](DOCKER_REFS.md) 中。

### Docker 工作区超时

工作区初始化阶段的 Docker 命令均带有显式超时限制，避免 Docker daemon 卡死或
大仓库 `/testbed` 复制挂起导致 worker 线程永久阻塞：

- `docker pull`：默认 `1200` 秒（`DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS`，可通过
  `pull_timeout` 覆盖）。
- `docker create` / `docker run -d`：默认 `120` 秒（`DEFAULT_DOCKER_START_TIMEOUT_SECONDS`，
  可通过 `prepare_workspace_from_image()` 的 `create_timeout` 或 `DockerManager` 的
  `start_timeout` 覆盖）。
- `docker cp`（复制 `/testbed/.`）：默认 `300` 秒（`DEFAULT_DOCKER_COPY_TIMEOUT_SECONDS`，
  可通过 `prepare_workspace_from_image()` 或 `DockerManager` 的 `copy_timeout` 覆盖）。

所有超时参数必须是正的有限非布尔数值，非法值会在调用 Docker 或修改 `work_dir`
之前抛出 `ValueError`（`DockerManager` 在 `start()` 时也会再次校验）。当
`docker create`、`docker run -d` 或 `docker cp` 触发 `subprocess.TimeoutExpired`
时，清理逻辑会先强制移除容器并删除不完整的 `work_dir`，再向上抛出超时异常。

### Prompt 资源目录

`--use-skill` 和 `--per-case-prompt` 互斥。两者都通过用户指定目录匹配资源。

Run settings 会展开 `output.output_dir`、`dataset.subset`、`agent.skills_dir`、
`agent.prompts_dir` 和 `agent.base_config` 中的 `~/` 等用户主目录前缀。各命令的路径参数
（`run` 的 `--subset`、`--output`、`--skills-dir`、`--prompts-dir`、`--base-config`、
`--instances-file`，`evaluate` 的 `--predictions`、`--subset`、`--output`，`analyze-traces`
的 `--output`、`--trace-root`、`--openclaw-profiles-dir`、`--run-metadata`，以及
`token-report` 的 `--profiles-dir`、`--output`）均接受加引号的主目录路径，profile、
日志、结果与报告会使用相同的展开路径。相对路径仍以工作目录为基准，HuggingFace
数据集 ID 与名称内部的 tilde 字符保持字面含义。Run settings、数据集解析与磁盘空间预检
在展开 `~` 前缀时要求可用且为绝对路径的非空主目录（主目录为空、为相对路径或不可用时会在写日志或环境检查前直接
报错），拒绝空白和含 NUL 字节的路径，保持 `./~/...` 以工作目录为基准而不展开 `~` 并保留字面空格。
`run`、`evaluate`、`analyze-traces` 和 `token-report` 的终端摘要与报错信息均按字面量渲染动态路径、
实例 ID 与错误文本，不执行 Rich 标记解析、表情替换或路径内硬折行（例如 `./out[/v1]`、
`[eval]/run` 等名称会原样输出）。

#### Skill

使用 `--use-skill` 时，runner 会查找：

```text
<skills-dir>/swe-bench-patch-generation/SKILL.md
```

示例：

```bash
swe-runner run \
  --agent openclaw \
  --subset lite \
  --use-skill \
  --skills-dir ./resources/skills
```

行为说明：

- `openclaw` 会把 skill 文本合并到每个实例工作区的 `AGENTS.md`。
- `cosh` 会在 prompt 中加入使用该 skill 的指令。
- 如果文件不存在，runner 会跳过 skill 注入并继续运行。
- prompt/skill 加载接口与 `CoshAdapter` 会在启动 Docker 容器前校验 `skills_dir`、
  `prompts_dir`、`cosh_path` 与 `instance_id`：拒绝空白或含控制字符（含 Unicode `Cc`）
  的值、非目录资源根/祖先路径、主目录不可用的 `~` 路径及逃逸出目录的符号链接；
  `./~/...` 保持锚定到当前工作目录，合法路径中的字面空格原样保留。

#### Per-case prompt

使用 `--per-case-prompt` 时，runner 会按实例 ID 查找：

```text
<prompts-dir>/<instance_id>
```

示例：

```bash
swe-runner run \
  --agent openclaw \
  --subset lite \
  --per-case-prompt \
  --prompts-dir ./resources/prompts
```

行为说明：

- `openclaw` 会把匹配到的文本追加到该实例 user prompt 的
  `<task_guidance>` 中。
- `cosh` 会把匹配到的文本放入 prompt 的 `<custom_instructions>` 中。
- 如果文件不存在或为空，runner 会跳过该实例的 per-case prompt 并继续运行。

### Tokenless

`--tokenless` 只适用于声明支持该选项的 agent。当前内置 adapter 中只有
`openclaw` 支持它。

```bash
swe-runner run \
  --agent openclaw \
  --subset lite \
  --tokenless
```

开启后，runner 会：

- 在每个 OpenClaw per-case profile 中启用 `plugins.entries.tokenless.enabled`。
- 将 host 上的 tokenless OpenClaw extension 暴露到该 profile。
- 查找并复制 `tokenless` 二进制到实例 workspace 的
  `.runner/tokenless/bin/`。RTK 以 `tokenless rtk` 运行，不再需要 `rtk` 二进制。
- 将 sandbox 内的 `/workspace/.runner/tokenless/bin` 放到 `PATH` 前部。
- 在运行结果中写出 tokenless evidence，用于确认配置和运行期 hook 状态。

收集 tokenless 会话证据时，runner 优先读取 `<session_id>.jsonl`
（`session.source: "jsonl"`）；缺少可读会话 JSONL 时（例如 OpenClaw
2026.8.2），会以只读方式回退到 `agents/<agent_id>/agent/openclaw-agent.sqlite`
（`session.source: "sqlite"`）。SQLite 回退仅匹配文本完全一致的 `session_id`，
对普通列与生成列均校验可选的 `agent_id` 与 `instance_id`，优先读取非 NULL 的
`event_json`，并在带有标准库模块 `compression.zstd` 的 Python 3.14+ 上解码压缩的
`event_zstd` 行（核对 `event_utf8_bytes`，压缩帧与解压后内容均限制在 4 MiB 以内）。
遇到损坏、超限或无法解码的压缩行（包括 Python <3.14 缺少 `compression.zstd` 时），
会将 `observation_status` 降级标记为 `"partial"`，同时继续统计同库中其他有效的
`exec` 与 RTK 调用。

RTK 证据按 shell 简单命令段统计：段内调用 `rtk` 或 `tokenless rtk` 即计入，包括位于保留字
（`if`/`then`/`elif`/`else`/`while`/`until`/`do`/`!`/`{`）、`time` 选项（`-p`、`--`）、
`env` 包装与赋值、`case` 分支以及 `name()` 或 `function name { ...; }` 函数体之后的调用。

Tokenless 和 Headroom 根据会话头（`type: session` 中的 `id`）跳过其他会话的记录，
直到再次读到目标会话头。单条事件的会话、代理或实例 ID 与本次运行不符时，只跳过该事件。
若有记录被排除，JSONL 证据标记为 `partial`，保留匹配的调用，不叠加 SQLite 计数。
没有 ID 的旧记录仍按会话文件名归属。

对于 JSONL 和 SQLite 会话证据，只有助手消息中的工具调用才计入调用次数。
引用 RTK 命令或 Headroom 检索的 `custom` 事件仍计入行数，但不能证明钩子生效。
工具结果中引用的调用不会重复计数。缺少事件类型或角色的旧版消息仍可使用。

Host 二进制必须是可执行的普通文件（包括指向可执行文件的 symlink）。
不可执行的候选会被跳过，以继续查找后续安装位置。两个 helper 都解析成功后
才会写入注入文件，复制时保留源文件权限。

### Run 参数速查

| 参数 | 默认值 | 说明 |
|---|---:|---|
| `--agent, -a` | 必填 | 已注册的 agent 名称：`cosh` 或 `openclaw`；未知名称会在创建日志和环境检查前报错 |
| `--subset, -s` | `lite` | 非空数据集别名、HuggingFace 数据集 ID 或本地数据集路径（展开 `~/`） |
| `--split` | `test` | 非空数据集 split |
| `--output, -o` | `./output` | 输出根目录，run 结果写入其 `run/` 子目录 |
| `--timeout` | `1200` | 单实例 agent 超时时间，单位秒，必须为正数 |
| `--step-limit` | `0` | 非负的最大步骤数；`0` 表示不限制。当前 `cosh` 会映射为 CLI turn limit |
| `--slice` | 无 | 实例切片，如 `0:10`、`10:`、`:5` |
| `--filter` | 无 | 实例 ID 正则过滤 |
| `--instance-id, -i` | 无 | 指定实例 ID，多个用逗号分隔 |
| `--instances-file` | 无 | UTF-8 ID 文件，一行一个，与 `--instance-id` 互斥 |
| `--workers, -w` | `1` | 并发 worker 数 |
| `--docker-pull-registry` | 无 | Docker pull 使用的显式 registry `host[:port]`（可选小写仓库路径前缀） |
| `--use-skill` | `false` | 从 `--skills-dir` 读取 skill 资源 |
| `--skills-dir` | 无 | skill 资源根目录 |
| `--per-case-prompt` | `false` | 从 `--prompts-dir` 读取 per-instance prompt |
| `--prompts-dir` | 无 | per-instance prompt 资源根目录 |
| `--tokenless` | `false` | 启用 tokenless/rtk 注入，当前仅 `openclaw` 支持 |
| `--headroom` | `false` | 启用 Headroom 上下文引擎，与 `--tokenless` 互斥，当前仅 `openclaw` 支持 |
| `--base-config` | 无 | 复制到每个实例 profile 的基础配置文件，当前仅 `openclaw` 支持 |
| `--temperature` | 无 | 采样温度覆盖值（`0.0` 到 `2.0`），当前仅 `openclaw` 支持 |
| `--seed` | 无 | 采样随机种子覆盖值（需温度大于 `0` 才生效），当前仅 `openclaw` 支持 |
| `--redo` | `false` | 重新运行已经有 result 文件的实例 |
| `--retry-failed` | `false` | 重试已有的失败运行并运行新实例，保留已有的成功运行 |
| `--verbose, -v` | `false` | 写入 DEBUG 级别日志 |

agent 专属参数（`--tokenless`、`--headroom`、`--base-config`、`--temperature`、
`--seed`）会在创建日志和执行环境检查前按所选 agent 的声明能力进行校验；传入
不支持的参数会直接报错，避免被静默忽略。

所选批次的 `instance_id` 必须唯一。由于工作区和输出路径按 ID 组织，重复
ID 会在 agent 准备前报告。此约束同样适用于自定义数据集和直接调用
`run_batch` 的方式。

为每个 agent 指定单独的 `--output` 目录。单实例失败结果（`run/results/*.json`）
在准备、清单写入、agent 执行、无补丁及后处理失败时也会记录 `agent_name`。
如果已有结果、预测、运行元数据或输入清单记录了其他 agent，运行器会在批次启动前
停止——即使上次运行在写入 `run_metadata.json` 之前就已中止。由于未选中实例的预测
仍会保留，`--redo` 和 `--retry-failed` 也会执行这项检查。缺少 agent 信息的旧版
输出仍按实例 ID 续跑。

如果 `run/preds.json` 是预测记录数组，续跑时同样会检查智能体名称。
下次更新会按 `instance_id` 写成映射，保留其他记录。数组中每条记录的 ID
必须非空且唯一。映射中若记录了 ID，它必须与键一致。请先处理冲突或另选
`--output` 目录。

如果 `run/preds.json` 中实例 ID 重复，或某条预测内有重名字段，运行器会在
替换日志和预测文件前停止。如果 `run/run_metadata.json` 含有重复键，例如同一
会话映射中出现两次相同的实例 ID，运行器也会停止，以保留已有运行历史。
请恢复键名唯一的副本，或换一个 `--output` 目录。`--redo` 和 `--retry-failed`
也会执行这项检查。

若 `run_metadata.json` 中的整数位数或嵌套深度超过 JSON 解码器限制，续跑会停止并保留历史记录。请恢复可读的元数据或另选输出目录。

如果 `run/preds.json` 中的整数位数或嵌套深度超出 JSON 解码器的限制，
运行器会保留原文件并停止。请检查文件或换用新目录后重试。
非有限数值（包括读取时溢出的 `1e400` 等）也会中止续跑，以免追加预测时将原文件改写为无效的 JSON。
如果重写会改变已有的小数值，运行器也会停止。例如，追加新预测时，旧记录中的
`1e-400` 可能变为零，`9007199254740993.0` 可能变为 `9007199254740992.0`。
`0.1` 或 `1.2300` 等能保留数值的小数仍可使用。请用字符串或 JSON 整数保存需要精确匹配的标识符。

默认续跑会跳过已有可读结果的实例。每份新结果都同时保存数据行哈希
（`row_sha256`）。如果 `--redo` 在更新输入清单后中断，磁盘上可能仍是上次的
结果。跳过所选实例前，运行器会分别核对结果和当前输入清单中已有的数据行哈希。
只要任一哈希不符（例如基准提交已变更），批次就会在准备 agent 前停止。
要保留两个版本，请使用新的 `--output` 目录。要重新运行所选实例，请使用
`--redo`。

新版清单要求对应的结果包含数据行哈希。如果升级后重跑时写入了新版清单，
但在替换旧版结果前中断，续跑会拒绝复用这份旧结果。请再次使用 `--redo`
完成重跑。对于尚未重跑的旧版输出，续跑会核对清单中已有的行哈希，缺少
行哈希时仍按实例 ID 判断。
复用结果前，运行器会检查所选实例路径下的清单是否属于该实例。数据集记录
格式错误、哈希要求标记类型错误或行哈希显式写成 null 或空字符串时，
续跑都会拒绝复用。备份目录中的清单不参与数据行核对。

如果已有的 `input_manifest.json` 无法解析为键名唯一的 JSON 对象，运行器就
无法核对 agent 或数据行。请恢复报错中指明的清单，或换用新的 `--output`
目录。`--redo` 和 `--retry-failed` 也会执行这项检查。

生成输入清单时，如果运行器无法列出 OpenClaw 配置目录或其子目录中的内容，
或无法读取某个目录项的属性，就会保留原有清单，在调用 agent 前结束该实例。
请恢复读取权限，或等目录内容稳定后再重试失败的实例。

`--retry-failed` 仅跳过 `success: true` 的结果，因此准备失败、agent 失败或缺少
成功标记的实例都会重试。运行成功表示 agent 完成并生成补丁，并不表示评估器已通过该补丁。
`--retry-failed` 与 `--redo` 互斥。

如果顶层旧结果文件与有效的 `results/<instance_id>.json` 指向同一实例，
续跑时使用后者判断运行结果并核对数据集行。该规则也适用于 `team/project/case`
这类实例 ID。执行 `--redo` 失败后，旧的成功记录不会再让 `--retry-failed`
跳过该实例。运行器仍会核对两份文件中的 agent 身份，并保留旧文件。

如果 `results/<instance_id>.json` 已存在，但文件无法读取、解析失败或缺少
有效的实例 ID，普通续跑和 `--retry-failed` 都会重试该实例。如果嵌套文件
`results/team/task.json` 中记录的是其他实例的 ID，运行器也会重试 `team/task`。
顶层副本中的旧成功记录不会阻止重试。当前文件不存在时，仍可使用有效的旧版结果续跑。

如果无法列出结果目录或其子目录的内容，续跑会在准备 agent 之前停止。
请恢复目录访问权限后重试，避免重复执行已成功的实例。首次运行时允许结果目录
尚不存在。单个无法读取或格式错误的结果文件仍按原规则跳过。
含重复字段的已保存结果同样属于格式错误：它们会像其他无法读取的结果文件一样
被跳过并给出相同警告，因此续跑和 `--retry-failed` 的决定不取决于哪个值排在最后。

## Agent adapter

### `cosh`

`cosh` adapter 会为每个实例启动 SWE-bench Docker 工作区，并构造包含问题描述、
工作区路径、容器名和操作约束的 prompt。运行命令形态为：

```text
cosh --yolo <prompt>
```

如果设置 `--step-limit N`，会额外传入：

```text
--max-session-turns N
```

agent 结束后，runner 从工作区提取 git diff 并写入 `preds.json`。

### `openclaw`

`openclaw` adapter 使用 OpenClaw local 模式。每个实例都会创建独立的
OpenClaw profile、session 和 sandbox agent。

主要行为：

- 将 SWE-bench repo 准备到临时工作区。
- 将 repo 挂载到 OpenClaw sandbox 的 `/testbed`。
- 将 OpenClaw workspace 放在单独的 `/workspace`。
- 为每个实例生成独立 profile，写入 `<output>/run/openclaw-profiles/<profile_dir>/`。
- 复制基础 OpenClaw 配置后，只修改该实例 profile 的配置。
- 通过 `openclaw --profile <profile> agent --local --json ...` 执行。
- 运行结束后清理 profile symlink、临时 workspace 和对应 sandbox 容器。

多个实例 ID 映射到同一目录名时，runner 会为各实例分配独立的 profile。
如果路径已被文件、符号链接或归属不符或不明的目录占用，runner 会给目录名加上后缀。
只有原始实例 ID 完全匹配时，`--redo` 才会替换原有 profile。
可在 `run_metadata.json` 的 `openclaw_profile_dirs` 中查看实际路径。
适配器在拉取 Docker 镜像或准备工作区前会校验 `instance_id`，无效时抛出 `ValueError`：
拒绝首尾含空白字符的未裁剪 ID，要求至少含一个字母或数字，且不能含控制字符或以正斜杠、
反斜杠分隔的独立 `.` 或 `..` 路径段。`org/repo__1` 和 `.v1-test` 等 ID 仍然有效。

`OpenClawAdapter` 在初始化时也会校验 `cli_path`，无效时直接抛出 `ValueError`：
拒绝空白值、控制字符（含 Unicode `Cc`）、单独的 `~`、带末尾分隔符或 `.`/`..` 的目录路径，
以及显式指向已有目录的路径（例如当前工作目录下存在同名目录时的 `./openclaw`）。
以 `~/` 开头的路径会按非空绝对主目录展开，`./~/...` 保持锚定到当前工作目录而不展开 `~`，
而 `openclaw` 这类裸命令名即使当前目录存在同名文件夹，仍按 `PATH` 解析。

OpenClaw 退出码为零时，当前轮次仍可能失败。若标准输出是单个 JSON 回复，
且其中的 `meta.aborted` 为 `true`、`meta.stopReason` 为 `aborted` 或 `error`，
或 `meta.error.kind` 为非空白字符串，运行器会保留 `openclaw_returncode: "0"`，
将实例标记为失败，且不把该实例的补丁写入 `preds.json`。使用 `--retry-failed` 可重试。
普通文本和标准错误流中的诊断信息不影响零退出码的判定。

遇到上述轮次失败、非零退出或 watchdog 超时（`AgentTimeoutError`）时，适配器都会在
`<output>/run/openclaw-errors/` 下写入带 `instance_id=` 和 `session_id=` 头部的单实例
诊断日志。不同实例 ID 规范化后的文件名冲突或超长时，会使用长度受限的 SHA-256 后缀文件
分别保存而不会互相覆盖；同一 `instance_id` 重跑时会原地更新其已有日志。Watchdog 超时会
将 `openclaw_returncode` 记录为 `"timeout"`（区别于数字退出码和准备阶段失败），并继续
把本次启用的 `--tokenless` 部分输出标记或 `--headroom` 代理计数增量写入
`openclaw-tokenless-evidence/` 和 `openclaw-headroom-evidence/`（同样防文件名冲突）。
排查时请以 `run/results/*.json` 中的 `openclaw_error_log`、
`metadata.openclaw_tokenless_evidence_path` 和
`metadata.openclaw_headroom_evidence_path` 为准定位具体产物。

在基线和单插件实验中，如果基础配置包含本次未指定的 `tokenless` 或 `headroom`，
运行器会在实例配置中禁用该插件，从 `plugins.allow` 中移除其 ID，并从
`plugins.load.paths` 中移除对应路径。为防止自动加载，运行器还会将该插件加入
`plugins.deny`，并从中移除本次指定的插件。

Tokenless 和 Headroom 读取 SQLite 事件时，和读取 JSONL 一样，会检查会话、
代理和实例 ID 的两种写法。例如，即使 `agent_id` 匹配，只要 `agentId` 不匹配，
两个读取器都会跳过该事件，并保留同一数据库中其他匹配的调用。
缺失或留空的 ID 仍可省略。

Headroom 回退到 SQLite 读取会话证据时，仅统计会话 ID 文本完全一致的记录。
代理、实例与时间戳使用生成列时，也按普通列的规则校验。SQLite 回退优先读取
非 NULL 的 `event_json`，并在带有标准库模块 `compression.zstd` 的 Python
3.14+ 上解码压缩的 `event_zstd` 行（核对 `event_utf8_bytes`，压缩帧与解压后
内容均限制在 4 MiB 以内），并对解压后的事件应用相同的会话/身份与时间窗口
过滤。SQLite `TEXT` 列中的非 UTF-8 字节不会中断查询：无法解码的 `event_json`
行以及损坏、超限或无法解码的压缩行（包括 Python <3.14 缺少 `compression.zstd`
时）会将 SQLite 观测标记为 `partial` 并继续统计其余有效行，非 UTF-8 的身份或
时间戳单元格仅按行排除或跳过，不会清空整段会话证据。

基础 OpenClaw 配置路径解析顺序：

1. adapter 显式传入的配置路径
2. `OPENCLAW_CONFIG_PATH`
3. `$OPENCLAW_STATE_DIR/openclaw.json`、`$OPENCLAW_HOME/openclaw.json` 或 `~/.openclaw/openclaw.json`

OpenClaw 在拉取镜像或清空上一次的工作区前检查基础配置。显式指定的配置缺失、
符号链接失效或路径指向非常规文件时，准备过程会停止。仅在默认配置缺失时，
仍以 `{}` 初始化配置。

上述宿主机环境变量仅用于定位基础配置模板与宿主机插件目录；每个实例启动的
`openclaw` CLI 子进程（`sandbox recreate`、`sandbox explain` 与 `agent --local`）
都会使用隔离的子进程环境，移除继承的 `OPENCLAW_CONFIG_PATH`、`OPENCLAW_STATE_DIR`、
`OPENCLAW_HOME` 和 `OPENCLAW_CONFIG`，并将 `OPENCLAW_CONFIG_PATH` 与
`OPENCLAW_STATE_DIR` 固定到该实例生成的独立 profile 配置文件和目录，同时不修改父进程环境。

以 `~` 开头的路径以及默认的 `~/.openclaw` 和主目录 profile 链接根路径要求可用且非空的主目录（在准备工作区前直接报错，不会静默回退到 `/`），拒绝 Unicode 控制字符，并保持相对路径 `./~/...` 以当前工作目录为基准而不展开 `~`。宿主机扩展和 Tokenless 可执行文件发现会动态解析主目录，不再在模块导入时冻结 `Path.home()`。

直接调用 OpenClaw 辅助接口与 `RunReport` 时，也会在磁盘写入、子进程启动或结果汇总前
校验路径与标识符：`write_evidence_json`、`write_headroom_evidence` 和
`write_tokenless_evidence` 要求合法的 `output_dir` 路径（在执行磁盘探针前即拒绝空白、
控制字符和主目录不可用的 `~` 路径）及单层安全的 `subdir` 名称（不允许 `.`、`..`、
路径分隔符或 `:`）；
`resolve_proxy_url` 与 `RunReport` / `RunReport.from_results` 会拒绝空白、控制字符、
主目录不可用的 `~` 路径、目录路径、非目录祖先路径以及末尾带分隔符的文件路径；
`OpenClawClient` 会拒绝 `profile`、`agent_id`、`session_id` 与 `cli_path` 中的空白和
Unicode `Cc` 控制字符，并校验路径形式的 `cli_path`（同时保留裸命令名用于 `PATH` 查找）；
`build_openclaw_prompt` 即使在 `use_per_case_prompt=False` 时也会前置校验
`instance_id` 与 `prompts_dir`。类似地，`check_disk_space`、`check_agent_binary`、
`OpenClawCaseProfileManager`、`OpenClawSandboxManager`、
`validate_staged_openclaw_profile` 和 `install_repo_exclude_rules` 也会在磁盘或
子进程副作用之前拒绝空白值、Unicode `Cc` 控制字符、主目录不可用的 `~` 路径、悬空
符号链接、非目录祖先路径以及文件/目录类型不匹配。共享路径校验辅助函数
（`resolve_file_path`、`resolve_directory_path`、`resolve_filesystem_path` 与
`expand_home_path`）、OpenClaw 宿主机状态目录与配置解析（`OPENCLAW_STATE_DIR`、
`OPENCLAW_HOME`、`OPENCLAW_CONFIG_PATH` 与 `load_openclaw_config`）以及
Headroom `proxyUrl` 校验同样会拒绝悬空符号链接、目录语法文件路径（如 `.` / `..` /
尾随分隔符）、非目录祖先路径、主目录环境变量或 `proxyUrl` 中的控制字符（含首尾 C0/C1
`Cc` 字符）以及 Windows 下的 `~user` 前缀。同样地，`CoshAdapter` 会在初始化时
前置拒绝控制字符及目录语法的 `cosh_path`（`.`、`..`、`~`、`*/.`、`*/..` 与尾随
分隔符），同时保留裸命令名用于 `PATH` 查找和启动期错误分类；提示词与技能资源解析
（`resolve_builtin_skill_path`、`resolve_custom_prompt_path` 与
`validate_prompt_resources`）会拒绝非目录技能子目录、目录形态的目标文件以及目录内
悬空符号链接；`write_input_manifest` 会在执行 git 元数据采集前拒绝
`input-manifests` 下的文件/目录路径冲突，并拒绝输出目录、`input-manifests`、
实例目录或清单文件上的符号链接与目录联接（junction）；`load_dataset` 也会在调用 HuggingFace
`datasets` 前校验本地悬空符号链接及 `*/.`、`*/..` 形态的子集路径，并拒绝缺失的本地
`.json`、`.jsonl` 或 `.parquet` 路径；`openclaw_sqlite`
用量读取接口（`read_store_usage`、`find_agent_stores`、`read_profiles_usage` 与
`build_usage_report`）及 `openclaw_source` 追踪源解析也会在扫描或连接 SQLite 前以
`SqliteUsageError` / `ExtractionError` 校验存储文件与 profile 目录路径；
`AgentConfig.base_config` 及配置文本字段则会拒绝目录语法文件路径（`.`、`..`、`~`、
`*/.`、`*/..` 与尾随分隔符）并在空值检查前优先报告 Unicode `Cc` 控制字符。相对路径
`./~/...` 仍锚定到当前工作目录，合法路径中的字面空格会原样保留。

如果基础配置文件不存在，runner 会为该实例 profile 写入空配置对象，然后继续
按当前实例补充 sandbox 配置。

在 sandbox 配置校验阶段，`openclaw sandbox explain --json` 会剥离可选 UTF-8
BOM 并忽略前置或尾随的非 JSON 日志行（例如 `--tokenless` 启用详细标记时输出的
`[tokenless]` 注册日志），同时拒绝空输出、格式错误、非对象或多对象输出，以及显式
禁用的 `sandbox.mode`（`off`、`none`、`false`）或非 `docker` 的 `sandbox.backend`。
`sandbox recreate` 与 `sandbox explain` 的子进程超时及系统执行错误都会包装为包含
有界部分输出的结构化 `RuntimeError`，且 `recreate` 失败时仍会清理残留 Docker 容器。
`OpenClawSandboxManager.configure()` 还会原地去重 `agents.list` 中重复的
`agent_id` 条目，前置拒绝 POSIX 下含冒号 `:` 的 `testbed_dir`（保留 Windows 盘符
冒号）以及已存在的非目录 `workspace_root`，复制注入 `tokenless` 二进制时清除
setuid/setgid/sticky 位并归一化为至少 `0o755`，在复用工作区切换至非
`--tokenless` 对照组时不跟随符号链接地清理残留 `.runner/tokenless` 产物，并在
`plugins.load.paths` 隔离检查中支持插件入口文件、直接 `openclaw.plugin.json` 路径
及 JSON5 清单。

## `swe-runner evaluate`

`evaluate` 封装 SWE-bench 官方 evaluation 流程。它读取 `preds.json` 中
非空的 `model_patch`，并只评估这些实例。

如果 SWE-bench 返回的报告把所有已提交补丁的实例 ID 都列在 `error_ids`
中，且没有给出任何评测结论，`evaluate` 会打印报告路径并以状态码 1 退出。
请先检查评测日志再重试。只要有一个实例得到了评测结论，即使所有已评估的补丁
都未解决问题，或其他实例出现错误，命令仍以状态码 0 退出。

SWE-bench 生成容器名时会将实例 ID 转为小写，因此并行评估会拒绝仅大小写不同的
实例 ID。使用 `--workers 1` 串行评估这类实例时，运行器会先检查日志文件系统。
如果文件系统不区分大小写，第二个实例会复用第一个实例的 `report.json`，导致
自己的补丁未被评测。请使用不同的运行 ID 分开评估，或在区分大小写的卷上串行评估。

每次评估只使用一个 `model_name_or_path`。SWE-bench 按第一个模型命名汇总报告。
为避免把其他模型的结果算在它名下，如果待评估补丁的模型名缺失、为空白、不是
字符串或彼此不同，运行器会拒绝评估。请按模型拆分预测文件并分别评估。
跳过的空补丁不参与此检查。

每条参与评估的预测中，实例 ID、模型名和补丁都必须能编码为 UTF-8。
如果这些字段含有未配对的 JSON 代理码，评估会在写入预测文件前停止。

如果 `evaluate/swe-runner.evaluate.log` 指向 `--predictions` 或本地 `--subset`
文件，请更换 `--output`。运行器会在打开日志前检查冲突，包括两个路径是同一文件的
硬链接的情况。即使已有日志指向的不是本次输入，只要它是其他文件的硬链接，运行器也会拒绝使用。

`run` 在读取已有运行记录前，会检查 `--instances-file`、`--base-config` 和本地
`--subset` 文件是否与运行日志、`run/preds.json` 或 `run/run_metadata.json`
指向同一文件，包括符号链接和硬链接。其他目录中的独立同名文件仍可使用。
指定本地目录时，`run` 和 `evaluate` 会在打开日志前检查选中的 `<split>.parquet`。
如果选用的是已保存的分片，则检查其元数据及 `state.json` 列出的数据文件。
自动查找数据划分时，两条命令也会检查 Datasets 列出的本地源文件。
即使从 Arrow 缓存读取数据，源文件也不能与日志、预测文件或最终报告共用。
使用 OpenClaw 时，即使省略 `--base-config`，运行器也会检查实际选用的配置文件。
若 `OPENCLAW_CONFIG_PATH` 指定了非空白路径，就检查该文件，否则检查当前状态目录下的
`openclaw.json`。路径冲突时，请另选 `--output` 目录。

`run` 读取 `run/results/` 及其子目录中的每个 JSON 文件前，也会检查它是否与上述输入
指向同一文件，避免把输入误判为已完成的实例，或用结果覆盖输入。

`analyze-traces` 会检查日志与 `--run-metadata` 的冲突，使用 `--dry-run` 时不会打开日志。

SWE-bench 在评估目录中写入 `<模型名>.<运行 ID>.json`，其中模型名里的
`/` 会替换为 `__`。如果报告会覆盖预测文件或本地数据集，请更换
`--run-id` 或 `--output`。运行器保留 `predictions.normalized.json` 这一文件名，
不区分大小写。已有报告可以更新，但必须是独立的普通文件，不能是符号链接；即使其他名称不是本次输入，硬链接形式的报告也会被拒绝。返回的报告还必须对应当前提交的批次：`submitted_ids` 必须与实际派发的非空预测一致，`resolved_ids` / `unresolved_ids` 不能包含其他 ID。
同一个补丁在 `resolved_ids`、`unresolved_ids` 和 `error_ids` 中只能出现一次。
四份列表齐全时，每个已提交补丁都要有结果。实例计数和对应列表同时存在时，
两者必须一致。一个批次可同时包含已判定的补丁和执行出错的其他补丁。

评估前，运行器会在评估目录的 `.report-owners/` 中记录原始模型名和运行 ID，
请将该目录与报告一起保留。例如，模型 `agent.v2` 配运行 ID `test` 和模型
`agent` 配运行 ID `v2.test` 都会生成 `agent.v2.test.json`。即使评估中断，
也只有原组合能继续使用已登记的文件名。旧版报告没有归属记录，首次重跑前
请核对来源，或改用新的输出目录。

重新评测时，工具会用本次规范化预测的 SHA-256 校验已有快照。如果快照内容已变化，
`evaluate` 会在评分前停止，保留原快照和上次发布的 `predictions.normalized.json`。
可以用 `--output` 指向新目录继续评测，再核查旧快照。

本地评分数据集与 `evaluate/predictions.normalized.json` 必须是不同的文件。
如果两个路径直接或通过符号链接、硬链接指向同一文件，请改用其他 `--output` 目录。
评测会在绑定数据集和写入预测文件前停止。如果指定目录，所选分区的 Parquet
文件、已保存的分区元数据和底层 Arrow 文件也不能与最新预测或最终报告共用
同一文件。此检查只针对选中的分区。

复用 `--run-id` 时，请保持数据集和分区不变。如果 SWE-bench 已保存 `run.json`，
工具会在发布预测前核对解析后的数据集和分区。评测来源变化、`run.json` 无法读取
或含有重复字段时，请换用新的运行 ID。没有 `run.json` 的旧运行仍按实例检查。

使用本地 `.json`、`.jsonl` 或 `.parquet` 文件评测时，请为每个选中的实例 ID
保留且仅保留一行数据。同一 ID 的两行数据会共用一份评测结果。若选中的 ID 缺失或重复，
`evaluate` 会在发布预测或记录数据集摘要前停止。如果这是一次新评测，修正输入后
可以用同一个运行 ID 重试。未选中的 ID 重复不影响本次评测。

SWE-bench 会先收集所有实例 ID，再筛选要评测的行。即使某行未被选中，
如果它的 `instance_id` 是数组或对象，`evaluate` 也会指出行号并保留上次的预测文件。
若本次是新评测，将该 ID 改为字符串后即可用原来的 `--run-id` 重试。

本地 JSON 和 JSONL 数据集的每个对象内，字段名须唯一。重复的 `test_patch`
可能覆盖原有测试。运行器会在记录数据集摘要前指出重复字段和数据文件。

本地 JSON 数组和 JSONL 数据集请使用不带字节顺序标记（BOM）的 UTF-8 编码。
SWE-bench 将 JSONL 的每一行视为一条记录。请去掉空行，并将字符串中的
分行符写成转义形式（如 `\u2028`）。文件末尾可以保留一个换行符。
流式读取会忽略空块，遇到确定的语法错误时立即停止而不读完剩余文件，
JSONL 错误会给出原始行号和字符位置，并拒绝非对象的行或顶层标量。

使用本地 `.json`、`.jsonl` 或 `.parquet` 文件启动新评测时，工具会将文件的
SHA-256 写入运行日志目录的 `local-dataset.sha256`。即使路径不变，修改文件后
也要换用新的 `--run-id`。指定的本地目录含有 `<split>.parquet` 时，工具会校验
所选分片的实例 ID 和文件摘要。例如，使用 `--subset ./dataset --split dev` 时，
修改 `dev.parquet` 需要新的运行 ID，修改 `test.parquet` 则不影响续跑。
评测过程中请勿修改所选文件。

评测前，工具在一次读取中核对 JSON 数组和 JSONL 的实例 ID 并计算文件摘要。
未选中的记录也会检查。单条大记录仍需能放入内存。SWE-bench 本身加载数据集的方式不变。

若没有 `<split>.parquet`，SWE-bench 可读取 Hugging Face Datasets 在
`<split>/` 下保存的数据。工具会跨分片检查选中的实例 ID，并按加载顺序
为保存状态、数据集信息和实际使用的 Arrow 文件计算组合摘要。修改这些文件
需要新的运行 ID。无关缓存和其他数据划分不影响校验。

对于 `data/test-00000-of-00002.parquet` 等其他本地目录布局，Datasets 在评测前
自动查找数据划分。工具会跨分片校验选中的实例 ID，并按加载顺序计算对应 Arrow
文件的摘要。如果重建缓存后文件内容发生变化，请更换 `--run-id`。
Hub 数据集和未记录摘要的旧运行仍不会补写摘要。

使用单个 Parquet 文件进行评测需要 SWE-bench 5.0.0 或更高版本。
使用 SWE-bench 4.x 时，请为 `evaluate` 提供本地 JSON 数组或 JSONL 文件。
`swe-runner run` 读取 Parquet 文件不受此版本要求限制。

请用引号包住单个 Parquet 文件的路径，例如 `--subset './cases[1].parquet'`，
避免 Shell 展开通配符。评测工具会选择指定的文件，并在向 SWE-bench 传递
路径时转义模式字符。指定本地目录和分片时也适用，例如
`--subset './cases[1]' --split test`。如果 `test.parquet` 的路径含有模式字符，
评测工具会直接记录该文件，并在续跑时校验它。
如果旧运行的路径中含有 `[`、`?` 或 `*`，请换用新的
`--run-id`，避免复用其他文件的评测结果。

续跑时，SWE-bench 会重新读取 `run.json` 和本次提交的实例已有的 `report.json`。
请用不带字节顺序标记（BOM）的 UTF-8 保存这些文件。BOM 可能导致评测中断，
也可能让已完成的实例被计为错误。若任一文件以 BOM 开头，`evaluate` 会在替换
上次预测前停止。可换用新的 `--run-id` 重新评测，保留原运行记录。

已保存的 `report.json` 若含重复字段，无法确认唯一判分结果。请更换运行 ID 重新评分。

若保存的判定为 `resolved: true`，已有的补丁标记必须表明补丁存在且已成功应用。
`tests_status` 中若有 `FAIL_TO_PASS` 或 `PASS_TO_PASS` 分组，各组的 `failure`
列表都必须为空。检查未通过时，`evaluate` 会在替换上次预测前停止。
请使用新的 `--run-id` 重新评测。仅含 `resolved` 的旧报告仍可复用。

同一输出目录下，每个运行 ID 同时只能由一个 `evaluate` 进程使用。
后启动的同 ID 评测会在读取已有判定或发布预测前停止。请等待前一次评测结束，
或在不同进程中选择其他 `--run-id` 并行评测。进程退出时，操作系统会释放锁。
SWE-bench 会临时更改进程的工作目录，因此同一 Python 进程内只能同时执行一次评测。
命令行和 Python API 都会在解析相对路径、打开评测日志或发布预测前拒绝重叠调用。
`evaluate/.evaluation-locks/` 中的文件会保留，评测期间请勿删除。

复用 `--run-id` 时，已完成实例的补丁必须保持不变。SWE-bench 会跳过已有
`report.json` 的实例，因此工具在发布新预测之前，会逐字节比对这些实例的
`patch.diff` 和本次补丁。如果内容不符或无法核验，请使用新的 `--run-id`
评测，以免覆盖原有结果。没有报告的实例仍可继续评测。SWE-bench 会原地写入
这些实例的 `patch.diff`、实例日志、`eval.sh` 和测试输出。重试前，已有的
这些文件及 `run.json` 都必须是独立的普通文件。如果用硬链接复制了评测目录，
请改用新的运行 ID 或先复制成独立文件。已完成且补丁匹配的实例仍可复用原判定。

默认评估：

```bash
swe-runner evaluate
```

使用 UTF-8 编码（可带 BOM），每个 `instance_id` 只提供一个非空补丁。评估会跳过空白的映射键，
也会跳过数组或 JSONL 中缺少 ID、ID 为空白或 ID 不是字符串的记录。使用 JSON 对象时，键必须与有效预测记录中的
实例 ID 一致。使用 JSON 数组或 JSONL 时，空补丁不会覆盖非空补丁。若 JSON
键重复、实例 ID 不一致，或同一任务有多个非空补丁，评估会在生成快照或替换
`predictions.normalized.json` 前停止。评估器逐条读取 JSON 数组和按任务编号组织的对象，逐行读取 JSONL。
它保留可用的预测，并记录顶层对象的所有键（包括跳过的条目）以检查重复。单条记录过大时仍可能占用较多内存。
两个非空补丁冲突时，错误信息会标出两条记录在数组中的位置或在 JSONL 文件中的原始行号。
位置和行号均从 1 开始，空行也计入行号。

指定预测文件和输出目录：

```bash
swe-runner evaluate \
  --predictions ./output/run/preds.json \
  --output ./output \
  --subset lite \
  --workers 4
```

`evaluate` 的 `--subset` 接受 `lite`、`verified`、`full`、`multilingual`
四个内置别名，也接受 Hugging Face 数据集 ID 或本地数据集路径（相对路径与 `~/`
主目录路径都会按调用目录展开并锚定，不受 `--output` 位置影响）。使用 Hub
数据集时，给 `run` 和 `evaluate` 传入相同的 `--subset` 值，例如
`--subset your-org/your-swe-dataset`。
如果存在 `<output>/evaluate/your-org/your-swe-dataset/`，评测框架可能会读到本地数据。
此时评测会在发布预测前停止。要使用 Hub 数据集，请更换 `--output`。
要使用本地数据，请用 `--subset` 明确指定目录。此检查也适用于展开后的别名，
例如 `lite` 对应的 `SWE-bench/SWE-bench_Lite`。评测框架还会忽略大小写展开
简写，检查范围也包括这些目录。例如 `SWEbench-Lite` 会查找上述同一目录，
`swe_bench` 则会查找 `SWE-bench/SWE-bench`。

`evaluate` 会跳过空白或为 `null` 的 `model_patch`。
如果没有可评估的补丁，命令会在调用 SWE-bench 前报告输入错误。

保留的预测及其嵌套元数据中的数值必须有限。若数值溢出，评估会在替换规范化预测前停止。

`evaluate` 也会在创建评估日志和预测快照之前校验参数：`--workers`（`>= 1`）、
`--timeout`（`> 0`）、`--cache-level`（`none`/`base`/`env`/`instance`）、
非空 `--subset`/`--split`、单层路径形式的 `--run-id`（不含路径分隔符、
`..`、末尾的点、Windows 保留设备名或首尾空白），以及 `--namespace`（`none` 表示本地构建，或包含可选
registry `host[:port]` 与全小写 repository 路径段的合法 Docker 镜像命名空间）。

评测时，命名空间中取值为 1 到 65535 的十进制端口会保留原写法，包括前导零
（如 `registry:05000/team`）。拉取镜像的镜像源端口仍不允许前导零。

如果要本地构建 evaluation 镜像，使用：

```bash
swe-runner evaluate --namespace none
```

### Evaluate 参数速查

| 参数 | 默认值 | 说明 |
|---|---:|---|
| `--predictions, -p` | `./output/run/preds.json` | 预测文件 |
| `--subset, -s` | `lite` | 内置别名、自定义数据集 ID 或数据集路径 |
| `--split` | `test` | 数据集 split |
| `--output, -o` | `./output` | 输出根目录，评估结果写入其 `evaluate/` 子目录 |
| `--workers, -w` | `4` | SWE-bench evaluation 并发数（正整数，`>= 1`） |
| `--timeout` | `1800` | 单实例评估超时，单位秒（正整数，`> 0`） |
| `--run-id` | 自动生成 | 单层路径形式的 SWE-bench evaluation run id |
| `--cache-level` | `env` | Docker 缓存级别：`none` / `base` / `env` / `instance` |
| `--namespace` | `swebench` | 合法 Docker 镜像命名空间（可选 registry `host[:port]` 与全小写 repository 路径段）；`none` 表示本地构建 |
| `--verbose, -v` | `false` | 写入 DEBUG 级别日志 |

## `swe-runner matched-usage`

估算每个任务执行一次的平均用量时，可以在同一个轨迹目录中选择两个或更多模型。
命令读取 `<用例>/trace*.json`，向标准输出写入 JSON，保留原始轨迹与现有 CSV。

```bash
swe-runner matched-usage --trace-root ./traces --model A --model B
```

按 `trace_model_summary.csv` 中显示的完整模型名选择，组合名称也需完整填写。
名称须非空且互不重复。找不到指定模型或没有共同用例时，命令向标准错误输出原因，退出码为 1。

命令先对每个模型在同一用例上的多次执行求平均，再让各共同用例等权参与平均。
例如 A 在小用例上每次用 110 个 token，在大用例上每次用 1,100 个，
即使小用例跑了 9 次，等权均值仍为 605。若 B 在这两个用例上分别用 100 和 1,000 个，
其均值为 550。现有 CSV 仍按执行次数统计。

- `coverage` 给出各模型在匹配前的用例数和执行次数。
- `common_cases` 给出所有所选模型都覆盖的用例数。
- `metrics` 包含 `input_tokens`、`output_tokens`、`total_tokens` 和 `steps`。
  各指标分别列出参与统计的用例数 `cases` 和各模型的均值 `means`。
  仅在最后舍入，结果为保留两位小数的字符串。没有符合条件的用例时，均值为 `null`。

同一用例中，每个所选模型都要有该指标的有效样本，这个用例才会计入该项统计。
总 token 数要求输入和输出来自同一次执行。计数规则沿用 `analyze-traces`，
缺失或空白的计数按零处理。评估补丁是否通过仍需查看判分结果。

## `swe-runner analyze-traces`

`analyze-traces` 会读取 trace JSON，导出 per-trace 明细、per-case 汇总和
详细指标 CSV。它也可以根据 `run_metadata.json` 和 OpenClaw profiles 自动
从 session JSONL 补录 trace。补录前会逐个检查选中的 profile。任何 profile
只有 SQLite transcript 而没有 session JSONL 时，补录会报错并提示使用 SQLite
reader，避免其他 profile 的 JSONL 让不完整的导出看起来正常。
`<id>.trajectory.jsonl` 是轨迹附属文件，不是会话记录。它不计入用量，也不能
替代仅使用 SQLite 的 profile 中缺少的会话 JSONL。

未使用的 profile 可以没有 sessions 目录。如果无法检查或列出已有的 profile、
agents 或 sessions 目录，补录会报告出错路径并停止，不会覆盖原有 trace 和 CSV。

如果多个路径指向同一个 OpenClaw profile 目录，每次执行补录时只读取该目录一次。
补录会使用目录的设备号和 inode 识别大小写或 Unicode 写法不同的别名。
若无法获取 inode，则比较解析后的路径。轨迹保留首次选中的路径。
不同 profile 目录中的会话即使 ID 相同，也会分别计入统计。

对于带有父子关系的 OpenClaw JSONL 会话，`analyze-traces` 从最后一条记录沿
`parentId` 回溯。OpenClaw 替换工具结果后，只有这条路径上的轮次会进入轨迹和
CSV 统计。没有父子关系的会话仍按文件顺序读取。对于带有父子关系的日志，读取器
先索引记录 ID，再读取一遍文件。如果父子关系不明确或文件在分析期间发生变化，
请用完整且不再写入的副本重试。

读取器只从 `message` 记录和没有 `type` 字段的旧版记录中提取提示词、工具活动和用量。
`custom` 记录可以通过父子关系选定当前分支，但其中引用的消息不会额外计入对话轮次，
也不会改变实例 ID。

请将每个 OpenClaw 会话保存在单独的 JSONL 文件中。如果选中的文件中出现另一个
会话 ID，且后面还有消息或用量记录，补录会报告文件路径，并在写入 trace 和 CSV
之前停止。请按会话头拆分文件后重试。同一 ID 的会话头可以重复出现。
文件末尾只有会话头、没有后续对话时，仍按原会话处理。带父子链接的记录也遵循此规则。

从 OpenClaw JSONL 还原会话时，若 token 计数为负数，读取器会继续查找该计数的
其他支持字段。没有可用值时按零计算。显式记录的零仍然优先。

JSONL 读取器支持 `message.content` 和顶层 `content` 数组中的内容块。
按时间窗口采集时，读取器会从提示词中提取 `Issue ID`，并将工具调用和返回结果计入轨迹指标。
即使提供方没有为某条助手消息记录用量，其中的工具调用仍计入会话总数。
只有带用量记录的轮次才生成步骤，因此会话中的调用总数可能高于各步骤调用次数之和。
整段会话都没有用量记录时，仍不生成轨迹。
如果用户消息的内容为空白，读取器会先检查同一条消息的其他字段，再读取下一轮。
例如，当 `message.content` 只含空格时，仍可用 `message.text` 中的 `Issue ID`
识别实例。读取器以首条非空白提示词为准。

统计时也会识别直接执行的命令路径。例如，`.venv/bin/pytest -q`
计入测试次数，`/usr/bin/git -C src diff` 计入差异检查次数。
`cat .venv/bin/pytest` 只读取文件，不计入测试次数。
直接执行工具时，参数中的工具名不会被重复计为命令。例如，`rg pytest tests`
只计入搜索，`pytest -k rg` 只计入测试，`git diff -- pytest` 只计入差异检查。
对于能识别的包装命令，统计规则相同。例如，`env -u pytest /usr/bin/grep pytest README.md`
中的两个 `pytest` 分别是变量名和搜索词，因此只计入一次搜索。
管道另一端或 `$(...)` 中的独立命令仍会计入统计。

差异检查计数支持 `-C`、`-c` 和 `--no-pager` 等 Git 全局选项。
例如，`git -C src diff` 计入一次检查，`git -C diff status` 中的
`diff` 是目录名，不计入检查。

统计 pytest、git diff 和搜索命令时，读取器会忽略完整且带引号的 `cat` heredoc
中的 README 示例。这一规则也适用于 `bash -c` 和 `docker exec ... bash -lc`
中的脚本。结束符之后的命令仍会计数，即使两段正文使用相同的结束符，夹在其间的
命令也会计入统计。通过 `sh <<'DOC'` 或 `cat <<'DOC' | sh` 直接传给 shell 执行的
命令也会计数。不完整或会展开变量的 heredoc 沿用原有启发式行为。

对于 OpenClaw 的 `exec` 和 `process` 结果，如果 `details.exitSignal` 记录了信号名
或正整数信号编号，即使进程没有返回退出码，也会计为失败。同一条结果在会话和
对应步骤中各最多计一次失败。读取器会忽略 `exitCode` 中的布尔值。

新采集的 OpenClaw 轨迹按首次出现的顺序记录模型名，每个名称只保留一次。
例如，依次使用 `b`、`a`、`b` 的会话计入 `trace_model_summary.csv` 的 `b;a` 行，
先使用 `a` 再使用 `b` 的会话则计入 `a;b` 行。旧轨迹中的模型列表若已按名称排序，
需要重新采集原始 JSONL 才能恢复顺序。

当 `models` 和 `model` 都没有可用名称时，导出器按首次出现的顺序提取
`steps` 数组中的非空白模型名并去重。如果 `steps` 缺失或类型不是数组，
模型列留空，其他指标继续统计。

如果 OpenClaw JSONL 记录在同一对象中含有重复字段，
或超出 Python 的整数转换或 JSON 嵌套深度限制，
读取器会记录文件名和记录序号，跳过该条记录并继续读取。被跳过的轮次不计入
报告，比较 token 总量前请先检查这些警告。

多个 recorder 并发记录同一实例时，各自将完整的会话发布为独立编号的 `traceN.json`。
分析可以与记录同时运行，读到的编号文件都已写完并关闭。文件系统不支持硬链接时，
并发写入同一目录的 recorder 应使用相同版本，以便按同一规则预留文件编号。

读取 OpenClaw JSONL 时，模型名为空或只含空白字符就继续查找。依次检查
`model`、`modelId`、`runtimeModel`、消息中的模型名和所选用量记录中的模型名。

不同的 OpenClaw 实例 ID 可能对应同一个轨迹目录。分析 JSONL 来源的轨迹时，如果
记录的 `issue_id` 能映射回当前目录，就按原始 ID 分组。缺少这项信息的旧轨迹，
以及移入其他名称目录的轨迹，仍按目录名分组。
清理后的目录名超过 255 字节时，记录器会缩短目录名并附加稳定的摘要后缀。
分析结果和 CSV 行仍保留完整的实例 ID。

`trace_model_summary.csv` 按记录的模型汇总执行，包含不同用例数、执行次数、输入与输出
Token 总数，以及每次执行的平均 Token 数和步骤数。用例数显示各模型的覆盖范围，
平均值对每次执行赋予相同权重。使用多个模型的 session 保留在记录的模型组合组中，
只计数一次。未记录模型的 trace 归入模型字段为空的组。

模型汇总的“模型”列使用未转义的分号分隔模型组合。模型名中的字面分号会写成
`\;`，字面反斜杠会写成 `\\`。单个模型字段、模型列表字段和步骤回退字段都遵循
相同的转义规则，因此字面模型名不会与模型组合合并。该修复对应已验证的提交
[`0857bd8`](https://github.com/gracelei1001-beep/ANOLISA/commit/0857bd8b5f63a2ec2ba355c41f92758e89f56ec6)。

CSV 的均值和截尾均值按准确计数计算，保留两位小数。正好在两个值中间时，
取百分位为偶数的值。例如，40 次执行共输入 107 个 token，均值显示为 `2.68`。

如果 trace JSON 或 `run_metadata.json` 中的同一对象出现重复字段，分析会停止并报告
文件路径和字段名。正常运行和 `--dry-run` 都会在收集会话前检查元数据。同一用例
可以同时出现在 `session_ids` 和 `openclaw_profile_dirs` 中，但在每个对象中只能出现一次。

同一用例中，多个文件名指向同一份轨迹时，分析只计一次。如果目录链接指向同一份轨迹且
恢复出的实例 ID 相同，扫描目录或显式选择文件时也只计一次。符号链接以及文件系统
提供文件标识时的硬链接都按此规则处理。内容相同的独立文件仍分别计为一次执行。
显式选择文件时，会解析用例目录末尾的 `..`。在不区分大小写的文件系统上，
同一目录的不同拼写统一使用排序后的第一个名称。

用例和模型汇总都会计入每次执行。如果 trace JSON 中的计数为负数或无法解析，
明细 CSV 会保留原值以便排查，汇总时从受影响的统计项中排除该值。例如，输入
Token 数为负数时，有效的输出 Token 数仍参与输出均值计算。计算 Token 总量和
平均总量时，只使用同一次执行中均有效的输入和输出计数。缺失或空白的计数仍默认为零。

每个实例在 `trace_details/` 下各有一份 CSV。多个实例 ID 映射到同一文件名时，
优先保留无需替换字符的 ID，其余重名文件加上原始 ID 的短哈希后缀。可用第一列的原始
实例 ID 匹配对应的汇总行。

分析已有 trace 时，如果无法列出根目录内容或检查某个实例目录，命令会停止，
并保留上一次的 CSV。恢复对报错路径的访问后再重试。空目录仍然有效。

`trace_details/` 和 `trace_metrics/` 须为普通目录。为避免覆盖其他报告的 CSV，
导出程序会拒绝这两个位置的符号链接和目录联接。若要迁移报告，可链接整个分析目录。

请将 `swe-runner.analyze-traces.log` 与已有 trace JSON 和 OpenClaw 会话文件分开存放。
打开已有日志前，命令会检查硬链接和符号链接是否指向即将读取的文件，包括为筛选时间窗口
而需要检查的会话。遇到冲突时请改用其他 `--output` 目录。

请勿将 `--run-metadata` 指向汇总 CSV、指标 CSV 或 `trace_details/*.csv`。
导出时还会移除本次未选中实例的旧明细，因此实际采集前会检查元数据的真实路径。
如果新生成的文件名在输出所在的磁盘上与其他文件重名，导出会停止并恢复原报告。

导出程序先写完所有 CSV，再替换上一次的报告。重新导出前，请关闭占用报告文件的程序。
替换失败时，导出程序会尝试恢复原来的 CSV。若有文件未能恢复，可在分析输出目录下的
`.trace-csv-backup-*` 中找回。请勿同时向同一目录导出多份报告。

采集会话时，命令会先锁定报告目录并检查已有报告路径，再打开日志、记录轨迹。
如果其他进程持有锁或已有文件占用报告路径，请解决冲突后重试。
导出过程中发生的 I/O 错误仍可能留下已编号的轨迹，再次采集前请检查轨迹目录。

采集器支持两种 `exec` 参数格式，分别是对象和包含单个 JSON 对象的字符串。
优先读取 `command`，字段缺失、为空白或不是字符串时改读 `cmd`。
如果字符串格式错误或有重复键，轨迹仍保留工具调用和原始参数，但不计入命令次数。
要更新已有统计，请从归档会话重新采集轨迹。

统计每次 `exec` 调用的测试、差异对比和搜索命令时，分析器会检查直接或经透明包装器
调用的 shell `-c` 脚本，例如 `bash -lc 'pytest -q'`、
`docker exec -w /repo container bash -c 'pytest -q'`、
`timeout 120 bash -lc '...'`、`env FOO=1 sh -c '...'` 或
`conda run -n testbed bash -c '...'`（会剥离前置环境变量赋值以及 `docker exec`、
`timeout`、`env`、`conda run`、`sudo`、`command`、`nohup`、`nice`、`stdbuf`
等透明包装器，同时忽略 `$0` 及后续参数和 `command -v` 等探测命令）。
`grep "run pytest here" notes.md` 中的引号内容是搜索词，因此这条命令只计入搜索。
在 `pwd # pytest -q` 中，`pytest` 位于 Shell 注释中，不计入测试次数。下一行的命令仍会计入。
引号外未被转义的反斜杠紧接换行符时，两行会直接拼接，不会额外插入空格。
例如，在 `git diff` 的空格后使用反斜杠续行，仍会计入一次差异检查。
重定向符可以紧跟命令。例如，`pytest>log`、`git diff>patch` 和 `rg<log FAIL`
分别计入一次测试、差异检查和搜索。`echo>log pytest` 和 `cat > pytest`
都不会计入测试次数。
这些统计依据命令文本，无法证明测试通过。

工具输出的近似 token 指标使用 `cl100k_base`，将 `<|endoftext|>` 等字面
tokenizer 标记按普通文本计数。只有选中会话的工具输出需要分词。离线运行前，
用同一用户在运行器环境中执行
`python -c 'import tiktoken; tiktoken.get_encoding("cl100k_base")'`
即可预先缓存词表。

Trace 文件必须是 UTF-8 编码的 JSON 对象。不可读取的文件、符号链接环或路径解析失败、
无效 JSON、嵌套层数过深的 trace JSON 及非对象根节点会作为分析错误报告，并包含对应路径。
嵌套层数过深的运行元数据也会以相同方式报告，并包含元数据路径。数值型用量或指标字段中的
布尔值不会按 `0`/`1` 计入整数汇总。

命令行可用 `now` 指定时间范围。读取 OpenClaw 会话和 Headroom 的 SQLite 证据时，
已保存的 `now` 视为无效时间，工具会继续查找其他时间字段。
会话记录中的无效时间戳仍会触发警告。
即使记录没有有效时间戳，消息和 token 用量仍会保留；显式分析时间范围仍会校验。
按时间范围筛选时，优先使用第一条带有效时间戳的助手步骤。如果所有步骤都没有
有效时间戳，则使用与该会话 ID 匹配的会话头中的首个有效时间戳。时间范围包含
两个端点。两者都没有有效时间戳的会话仍会保留，显式指定会话 ID 时仍跳过时间筛选。

分析已有 trace：

```bash
swe-runner analyze-traces \
  --trace-root ./traces \
  --output ./output
```

从 run metadata 推导时间窗口和 OpenClaw profiles：

```bash
swe-runner analyze-traces \
  --run-metadata ./output/run/run_metadata.json \
  --output ./output
```

有运行元数据时，默认的 `--end now` 会在已记录的结束时间上加十秒（如有）。
`now` 的大小写和首尾空格不影响这一行为。可指定时间戳来覆盖记录的结束时间。

显式指定 OpenClaw profiles：

```bash
swe-runner analyze-traces \
  --run-metadata ./output/run/run_metadata.json \
  --openclaw-profiles-dir ./output/run/openclaw-profiles
```

与 `--run-metadata` 同时指定 `--openclaw-profiles-dir` 时，trace 采集会直接扫描该目录，
覆盖 `run_metadata.json` 中记录的 `openclaw_profile_dirs` 路径，同时保留记录的
`session_ids` 与实例绑定关系。

如果重跑后只记录了新的会话 ID，其他实例仍保留配置目录路径，
`analyze-traces` 会按实例标记在本次运行的配置目录中查找对应会话。
例如，`org/repo` 和 `org-repo` 会生成相同的目录名，运行器会为其中一个加上后缀。
采集时仍能找到带后缀的目录。已有明确路径的实例继续使用记录的路径。

使用 `--run-metadata` 时，每个已绑定的会话 ID 在选中的配置目录中应只对应一份会话记录。
如果两个文件匹配同一绑定，采集会列出两个路径并停止，保留原有的编号轨迹和 CSV。
请将备份移出扫描范围后重试。仅按时间窗口采集时，仍会分别统计不同配置目录中的记录。

采集器会再次读取选中的会话记录来生成轨迹。按时间窗口采集和使用 `--run-metadata`
时，如果会话 ID 发生变化，或记录已不符合筛选条件，采集器会在发布任何新编号轨迹
或替换 CSV 前停止。请等待配置目录更新完成后重试。这次读取失败不会留下前面
会话的额外副本，避免日后分析整个轨迹目录（省略 `--start` 和 `--run-metadata`）
时重复计数。

`--openclaw-profiles-dir` 与 `--end` 均须配合 `--start` 或 `--run-metadata` 使用。
正常运行和 `--dry-run` 都会在创建输出目录、写入日志或分析已有 trace 之前拒绝无效的采集参数。

`analyze-traces` 也会在初始化日志、采集会话或导出 CSV 之前（包括 `--dry-run`）校验
`--output`、`--trace-root`、`--openclaw-profiles-dir`、`--run-metadata` 以及元数据中的
`openclaw_profile_dirs`：路径必须非空且不含控制字符，目录目标及其已有祖先路径不能是
非目录，以 `~` 开头的路径要求可用的主目录，且 `./~/...` 相对路径与路径中的字面空格会原样保留。

### Analyze 参数速查

| 参数 | 默认值 | 说明 |
|---|---:|---|
| `--trace-root` | `<output>/analyze-traces/traces` | trace JSON 根目录 |
| `--output, -o` | `./output` | 输出根目录 |
| `--trim-ratio` | `0.1` | 有限数值截尾平均比例，范围 `[0, 0.5)`（拒绝布尔值、非数值、非有限浮点数及包括超大整数在内的越界整数，统一报分析错误而非 `OverflowError`/`ValueError`）。正常运行和预演都会在写入日志或采集 trace 前拒绝无效值。 |
| `--openclaw-profiles-dir` | 根据 `--run-metadata` 推导 | OpenClaw local profiles 目录（须配合 `--start` 或 `--run-metadata`） |
| `--start` | 无 | 补录窗口开始时间，ISO-8601 或 epoch |
| `--end` | `now` | 补录窗口结束时间（须配合 `--start` 或 `--run-metadata`） |
| `--run-metadata` | 无 | `run` 命令生成的 `run_metadata.json` |
| `--dry-run` | 关闭 | 以 JSON 预览采集计划、trace 根目录和四个报告位置，包括 `planned_report_paths.model_summary_csv`。预览不会写入文件。 |

## `swe-runner token-report`

报告按原始实例 ID 统计，每个实例只计入当前 profile 的 SQLite 库。
`--redo` 后，若带归属标记的 profile 与旧目录归一化后同名，报告会跳过
未标记的旧目录，除非 `run_metadata.json` 明确将其归给另一实例。
其他旧 profile 仍按目录名统计。两个带标记的原始 ID 即使归一化后同名，也会分别统计。

如果两个实例 ID 指向同一个需要保留的旧 profile，或元数据为同一实例指定了两个已安装的
profile，`token-report` 会在替换报告前停止。请检查 `run_metadata.json` 中的
`openclaw_profile_dirs`，为每个实例仅保留一个核实过的目录。

如果无法列出当前 profile 的 agent 或检查候选 SQLite 库，命令会停止，不会创建或覆盖报告。
请检查目录权限和符号链接后重试。没有 SQLite 库的 agent 仍不计入用量。

请用 `--output report.json` 等单独的路径保存报告。命令会拒绝覆盖本次运行的
`run_metadata.json`，也会拒绝写入 profile 的 `.swe-runner-instance-id`，
即使旧 profile 原本没有这个标记。SQLite 会在数据库文件名后附加 `-wal`、
`-shm` 或 `-journal`。即使这些文件暂时不存在，也不能将这些路径用作报告
文件或其父目录。请将报告保存在 profile 根目录之外或直接放在
根目录下。在根目录新建非隐藏子目录会让下次统计多出一个空 profile。

如果 OpenClaw 将压缩记录写入 `event_zstd` 且 `event_json` 为 NULL，请用带有
标准库模块 `compression.zstd` 的 Python 3.14 或更高版本运行 `token-report`。
读取器会核对记录的 UTF-8 字节数，压缩帧与解压后的事件均不得超过 4 MiB。
缺少解码器或压缩帧校验失败时，命令会停止并保留原报告。请换用支持的解释器或
恢复原始数据库后重试。普通 JSON 记录仍可使用 Python 3.12 或更高版本读取。

读取 SQLite 会话记录时，`token-report` 只统计 `message` 事件和缺少 `type`
字段的旧记录中的助手用量。标为 `custom` 的事件引用助手回复不会增加请求次数。两次请求
即使用量完全相同，也会分别计数。

如果 SQLite 事件中用于识别计量消息或读取用量的字段重复，`token-report` 会停止并
指出数据库路径和字段名。会话汇总也遵循这一规则。无关工具数据中的重复字段不影响计量。

运行事件表包含 `session_id` 列时，命令只用计量会话自身的汇总核对逐轮用量。
会话 ID 必须是完全相同的文本，包括大小写和末尾空格。即使该列使用 SQLite 的
`NOCASE` 排序规则，`Run-A` 的汇总也不能用于核对 `run-a` 的用量。
如果只有其他会话提供汇总，该实例会列入 `instances_without_aggregate`。
同一会话内的用量不一致时，命令仍生成报告并以非零状态退出。
缺少该列的旧库仍按整个数据库核对。没有计量轮次时也会核对全库，避免漏掉非零用量。
多个会话都包含计量记录时，命令仍会报错。

`token-report` 会在扫描 SQLite 库或写入 `report.json` 之前校验 `--arm`（非空且不含
控制字符）、`--profiles-dir`（非空、不含控制字符，且不能指向普通文件、悬空符号链接、
符号链接环或非目录父路径）以及 `--output`（非空、不含控制字符、目录语法、符号链接环、
包括解析后符号链接目标在内的非目录父路径，也不能指向目录等已有非常规文件）。以 `~`
开头的路径要求可用的主目录，主目录为空或不可用时会直接拒绝；`./~/...` 等相对路径保持在
当前工作目录下，路径中的字面空格也会原样保留。

## 输出目录

默认输出根目录是 `./output`。每个命令会写入自己的子目录：

```text
output/
├── run/
│   ├── preds.json
│   ├── run_metadata.json
│   ├── swe-runner.run.log
│   ├── results/
│   │   └── <instance_id>.json
│   ├── input-manifests/
│   │   └── instance-<prefix>--<id-sha256>/input_manifest.json
│   ├── openclaw-profiles/
│   │   └── <instance_id>/
│   ├── openclaw-errors/
│   │   └── <instance_id>.log
│   ├── openclaw-tokenless-evidence/
│   │   └── <instance_id>.json
│   └── openclaw-headroom-evidence/
│       └── <instance_id>.json
├── evaluate/
│   ├── swe-runner.evaluate.log
│   ├── <model>.<run_id>.json
│   └── logs/run_evaluation/<run_id>/<model>/<instance_id>/
└── analyze-traces/
    ├── swe-runner.analyze-traces.log
    ├── traces/
    │   └── <instance_id>/trace*.json
    ├── trace_details/
    │   └── <instance_id>.csv
    ├── trace_metrics/
    │   └── trace_metrics.csv
    ├── trace_summary.csv
    └── trace_model_summary.csv
```

重要文件：

| 文件 | 说明 |
|---|---|
| `run/preds.json` | SWE-bench evaluation 可读取的预测文件 |
| `run/results/*.json` | 单实例运行摘要，成功失败都会写入 |
| `run/run_metadata.json` | 本次 run 的时间、agent、worker、实例和 collector metadata mapping（见下文） |
| `run/input-manifests/*/input_manifest.json` | 单实例输入快照，包含数据集行、settings、prompt hash、资源文件记录和 runner 信息 |

manifest 目录包含有界的可读前缀和原始实例 ID 的完整 SHA-256。不同 ID 即使规范化显示名
相同或仅大小写不同，也保持不同路径；payload 仍保留精确 ID。应使用记录的
`input_manifest_path` / `manifest_path` 定位文件。新写入采用此规则，旧记录路径仍有效，
不会自动删除既有目录。

manifest 脱敏与记录模块（`swe_runner.run.io.manifest_records`）会同时脱敏扩展凭据键
（`jwt`/`jwts`、`session_key`、`master_key`、`app_key`、`consumer_key`、`tls_key`、
`ssl_key`、`hmac_key`、`aws_access_key_id`、`secret_access_key`）、URL 内嵌凭据
（`scheme://user:pass@host` 脱敏为 `scheme://<redacted>@host`）、字符串中的敏感
`KEY=VALUE` 项以及 HTTP `Bearer`/`Basic` 鉴权头，同时保留 `max_tokens`、`auth_mode`
与不含凭据的 URL 等安全配置。文件哈希与 JSON 脱敏读取均通过 `O_NOFOLLOW | O_NONBLOCK`
打开普通文件并校验已打开 FD 的 `(st_dev, st_ino)`，对脱敏 JSON 输入施加 16 MiB 体积上限
（超限或校验失败时记录 `INPUT_MANIFEST_JSON_REDACTION_FAILED` 并返回 `None`），在规范
JSON 序列化中禁止非有限浮点数，确定性处理孤立 UTF-8 代理项，按规范 POSIX 相对路径排序目录树，
并跳过符号链接与 Windows NTFS 目录联接（junction）。
| `run/openclaw-profiles/` | OpenClaw local 每实例 profile 和 session 产物 |
| `run/openclaw-errors/*.log` | OpenClaw 轮次失败或本地进程非零退出时的 stdout/stderr，以及 watchdog 超时的诊断日志（含已捕获的部分输出）；文件名冲突或超长时追加受限 SHA-256 后缀（精确路径见 `run/results/*.json` 中的 `openclaw_error_log`） |
| `run/openclaw-tokenless-evidence/*.json` | `--tokenless` 运行的配置和运行期证据摘要，包含 watchdog 超时时从部分输出提取的 hook 标记（防冲突命名，精确路径见 `metadata.openclaw_tokenless_evidence_path`） |
| `run/openclaw-headroom-evidence/*.json` | `--headroom` 运行的配置和代理计数增量证据摘要，包含 watchdog 超时时的代理流量/压缩增量（防冲突命名，精确路径见 `metadata.openclaw_headroom_evidence_path`） |
| `evaluate/*.json` | SWE-bench evaluation 汇总报告 |
| `analyze-traces/trace_details/*.csv` | 每条 trace 的基础指标 |
| `analyze-traces/trace_summary.csv` | 每个实例的汇总指标 |
| `analyze-traces/trace_model_summary.csv` | 按模型汇总的 Token 预算与用例覆盖范围 |
| `analyze-traces/trace_metrics/trace_metrics.csv` | 更细的 trace、工具调用和 token 指标 |

`run/run_metadata.json` 始终保留 13 个 `RUN_METADATA_CORE_KEYS`（`started_at_ns`、
`ended_at_ns`、`started_at`、`ended_at`、`agent_name`、`agent_names`、
`workers`、`instance_ids`、`instance_count`、`attempt_count`、`succeeded`、
`failed`、`run_count`）作为权威字段。如果 metadata collector 输出了与上述保留键
冲突的顶层键，`swe-runner` 会忽略该 collector mapping，并在 `run/swe-runner.run.log`
中记录 `RUN_METADATA_RESERVED_KEY_IGNORED` 告警（如
`RUN_METADATA_RESERVED_KEY_IGNORED key=<name>`）。空白或非字符串的顶层映射键、
空白或非字符串的映射条目以及空映射在首次写入与合并运行时都会被忽略。

## 项目结构

```text
src/swe_runner/
├── cli.py                  # Typer CLI 入口
├── cli_commands.py         # CLI 命令处理和 settings 组装
├── agents/                 # Agent adapter 抽象、注册表和内置 adapter
│   ├── cosh/
│   └── openclaw/
├── common/                 # Pydantic 模型、日志和数据集别名
├── run/                    # run 流程
│   ├── dataset.py          # 数据集加载和过滤
│   ├── session.py          # run 会话入口
│   ├── execution/          # 并发调度和单实例生命周期
│   ├── io/                 # result、metadata、manifest 和 report 输出
│   ├── prompting/          # prompt 和外部资源加载
│   └── workspace/          # Docker、git、patch 和工作区规则
├── evaluation/             # SWE-bench evaluation 封装
└── trace_extraction/       # OpenClaw trace 补录、重建、分析和导出
```

## 开发

运行测试：

```bash
uv run --group dev pytest
uv run --group dev pytest tests/unit/cli/test_cli.py
```

静态检查：

```bash
uv run --group dev ruff check src tests
uv run --group dev mypy src/swe_runner
```

格式化：

```bash
uv run --group dev ruff format src tests
```

## 故障排查

### Docker 不可用

```bash
docker info
```

确认 Docker daemon 正在运行，并且当前用户有权限访问。

运行 `evaluate` 时若未指定 `DOCKER_HOST`，可用 `docker context show` 核对上下文。
runner 优先读取 `DOCKER_CONTEXT`，再查当前客户端配置
（`$DOCKER_CONFIG/config.json`，默认 `~/.docker/config.json`）。若上下文为
`rootless` 且 `/run/user/<uid>/docker.sock` 已存在，runner 仅在本次评测中使用
该套接字。切换到输出目录前会先确定 `DOCKER_CONFIG` 的绝对路径。指定目录没有
配置文件且没有设置上下文时使用默认上下文。自定义端点请显式设置 `DOCKER_HOST`。

在 `evaluate` 执行期间，runner 会临时替换 SWE-bench 的容器复制辅助函数，将
tar 归档成员的属主规范化为 `root:root`（`uid=0`、`gid=0`）以兼容 rootless
Docker，并在评测正常结束或抛出异常时自动恢复 SWE-bench 的原始函数。容器目标路径
按绝对 POSIX 路径校验（拒绝空值、相对路径、根目录 `/`、末尾 `/`、`.`/`..` 路径段
以及控制字符），缺失或非法的本地源路径会在调用 Docker 前失败；父目录通过参数列表
`mkdir -p -- <parent>` 创建（保留空格与前导 `-` 且不做 shell 拆分），若
`exec_run` 返回非零退出码或 `put_archive` 返回 `False`，会抛出包含诊断信息的
`RuntimeError`。

### 磁盘空间不足

SWE-bench 镜像、容器和工作区会占用较多空间。检查空间：

```bash
df -h
```

清理 Docker 缓存：

```bash
docker system prune -a
```

### Agent 可执行文件找不到

```bash
which cosh
which openclaw
```

确认对应 CLI 已安装，并且当前 shell 的 `PATH` 能找到它。

### HuggingFace 或 Docker 拉取慢

可以配置 HuggingFace 缓存、Docker registry mirror，或使用
`--docker-pull-registry` 指定镜像拉取来源。

### OpenClaw local 失败

优先检查：

- `which openclaw`
- `OPENCLAW_CONFIG_PATH`
- `~/.openclaw/openclaw.json`
- `output/run/openclaw-profiles/<profile_dir>/openclaw.json`（可通过
  `output/run/run_metadata.json` 中的 `openclaw_profile_dirs` 查到精确的 `<profile_dir>`）
- `output/run/results/*.json`（核对 `error`、`openclaw_returncode`、`openclaw_error_log`
  以及 `metadata.openclaw_tokenless_evidence_path` /
  `metadata.openclaw_headroom_evidence_path`）
- `output/run/openclaw-errors/`（按 `openclaw_error_log` 记录的精确文件打开；规范化名冲突
  或超长的实例 ID 会使用受限 SHA-256 后缀而非覆盖 `<stem>.log`；符号链接形式的
  `output_dir` 或 `openclaw-errors/` 目录会被拒绝写入）
- `output/run/openclaw-tokenless-evidence/` 与 `output/run/openclaw-headroom-evidence/`
  （启用 `--tokenless` 或 `--headroom` 时按 `output/run/results/*.json` 的 `metadata`
  路径查找）

如何区分失败类型：

- **Watchdog 超时 vs. 非零退出**：Watchdog 超时会在 `output/run/results/*.json` 中将
  `openclaw_returncode` 记为 `"timeout"`，将超时信息及已捕获的部分输出写入
  `openclaw_error_log`，并继续生成本次请求的 `--tokenless` / `--headroom` 证据文件与
  元数据（若证据采集本身失败，`metadata` 中会记录 `openclaw_tokenless_evidence_error` 或
  `openclaw_headroom_evidence_error`）。普通 CLI 非零退出则记录数字形式的
  `openclaw_returncode` 并关联 `openclaw_error_log`。
- **CLI 路径或实例 ID 快速失败校验（`ValueError`）**：非法的 `cli_path`（空白字符串、
  控制字符、单独的 `~`、`.`/`..`、带末尾分隔符的路径，或 `./openclaw` 等显式指向已有目录
  的路径）会在构造 `OpenClawAdapter` 时立即抛出 `ValueError`，区别于 `PATH` 中找不到可执行
  文件（`openclaw` 等裸命令名仍通过 `PATH` 查找）。首尾带空白的未裁剪 `instance_id` 及不安全
  ID 会在 `prepare()` 拉取 Docker 镜像前直接抛出 `ValueError`，批量运行结果会在
  `output/run/results/*.json` 中记为 `Prepare error:`，且不产生 `openclaw_returncode` 或
  `openclaw-errors/` 日志。

OpenClaw adapter 不会改写基础配置文件；它只复制基础配置并修改每个实例自己的
profile 配置。

## 许可证

本项目使用 Apache License 2.0，详见 `LICENSE`。

## 致谢

- [SWE-bench](https://www.swebench.com/)
- [SWE-bench 官方 evaluation harness](https://github.com/SWE-bench/SWE-bench)
