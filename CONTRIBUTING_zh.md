# ANOLISA 贡献指南

[English](CONTRIBUTING.md)

本文档说明仓库级贡献流程，覆盖各组件的开发入口和最低本地检查要求。架构说明及组件专属规则继续放在组件自己的 `AGENTS.md`、`README.md` 或 `CONTRIBUTING.md` 中。

> **完成修改后？** 可以请 AI assistant 阅读 `AGENTS.md`，并协助起草 commit
> message 和 PR 描述。

修改文档前请先阅读
[`specs/documentation-standard.md`](specs/documentation-standard.md)。该文件是文件位置、双语命名和文档同步要求的唯一规范来源。

## 推荐的贡献方向

如果希望寻找适合自身背景与本地环境的切入点，建议先阅读[贡献方向与类目](contribute/zh/tracks.md)，或浏览 [Community Roadmap](https://github.com/agentic-os-org/ANOLISA/discussions/categories/community-roadmap) 中的组件专题。
关于社区角色梯队、分级决策与组件生命周期，请参阅[社区治理](GOVERNANCE_zh.md)。
也欢迎提交 bug 报告、bug 修复，以及其他 Issue 和 PR。

Roadmap 中的专题为候选方向，实际排期与认领以对应 Issue 为准。完整的标签含义与 `/claim` 说明见 [Roadmap、Issue 与认领流程](contribute/zh/workflow.md)，推进步骤如下：

1. 检索是否已有覆盖该方向的 Issue。如果没有，创建 Issue，链接原 Discussion 并说明拟实现的范围。
2. 开始实现前，与组件 owner 确认当前版本、范围和验收标准。
3. Issue 达到可认领状态后，按现有的
   [社区认领流程](.github/TRIAGE.md#claiming-community-work)，在 Issue 中评论 `/claim`。
4. 实现约定范围并提交关联 Issue 的 PR。PR 完成该 Issue 时，使用 `closes #<issue-number>`。

## 仓库概览

ANOLISA 是一个 monorepo。下表列出组件支持的开发平台与入口。构建名称供
`build-all.sh` 使用，scope 用于 commit subject 和 PR title。

| 组件 | 路径 | 平台 | 构建名称 | Scope | 开发入口和最低本地门禁 |
| --- | --- | --- | --- | --- | --- |
| cosh-ng | `src/cosh-ng/` | Linux 完整功能；macOS 功能受限 | `cosh-ng` | `cosh-ng` | `cd src/cosh-ng`; `cargo build --workspace`、`cargo fmt --all -- --check`，随后按 `src/cosh-ng/CONTRIBUTING_zh.md` 选择最接近改动的测试 |
| agent-sec-core | `src/agent-sec-core/` | 仅 Linux | `agent-sec-core`（`sec-core`） | `sec-core` | V2 Rust CLI/daemon 与沙箱：`make build`、`make test-rust-v2`（无需 `uv` 或固定 Python 运行时）；Python 专属测试使用 Python 3.11.6 和 `uv` |
| agentsight | `src/agentsight/` | Linux 完整 eBPF；macOS 仅 `trace`/`serve` | `agentsight`（`sight`） | `sight` | Linux 使用 `make build-all`；macOS 使用 `make build-mac`；Linux 运行 `make lint`、`make test` |
| tokenless | `src/tokenless/` | 完整开发在 Linux；发布的 CLI 二进制和 npm adapter 支持 macOS x64/arm64 | `tokenless` | `tokenless` | `make build`、`make lint`、`make test` |
| agent-memory | `src/agent-memory/` | 仅 Linux | `agent-memory`（`memory`） | `memory` | `make build`、`make fmt-check`、`make lint`、`make test`；MCP 改动追加 `make smoke` |
| os-skills | `src/os-skills/` | 资源跨平台；单个脚本自行声明限制 | `os-skills`（`skills`） | `skill` | 源码安装需要 Python 3.6+；无需编译；使用 Python 3.11 运行[组件回归测试](#skill-回归测试与路径归属) |
| anolisa | `distribution/anolisa/` | Linux 和 macOS arm64 | 不适用 | `anolisa` | `cargo fmt --all --check`、`cargo clippy --all-targets --locked -- -D warnings`、`cargo test --locked` |
| SkillFS | `src/skillfs/` | 仅 Linux | `skillfs` | `skillfs` | `cargo fmt --all --check`、`cargo clippy --workspace --all-targets -- -D warnings`、`cargo test --workspace`；修改 FUSE 时运行 `scripts/test.sh` |
| ws-ckpt | `src/ws-ckpt/` | 仅 Linux | `ws-ckpt` | `ckpt` | `make build`、`make test` |
| ktuner | `src/ktuner/` | 仅 Linux | 不适用 | `ktuner` | `cargo fmt --all --check`、`cargo clippy --all-targets -- -D warnings`、`cargo test` |
| aw | `src/aw/` | 仅 Linux | `aw` | `aw` | 在仓库根目录执行 `python3 src/aw/scripts/check.py`（工具链由 `src/aw/rust-toolchain.toml` 固定） |

具体的 AW Provider 实现位于 [`providers/`](providers/README_zh.md)（各自拥有独立工作区与契约测试，也支持通过 `--component aw-provider-<name>` 单独构建）。跨组件评测运行器位于 [`benchmark/`](benchmark/README_zh.md)（scope 为 `benchmark`）。

`tokenless` 可以发布 macOS 产物，但其二进制需要从 Linux 交叉编译。不要把 macOS checkout 当作 tokenless 的构建环境。标为 Linux 的组件都必须在 Linux 上构建和测试。`cosh-ng` 和 `agentsight` 的 macOS 受限路径见上表。

### 工具链前置条件

- TypeScript 插件、adapter 和网站需要 Node.js 与 npm，版本要求以各包的 `package.json` 和构建说明为准。
- Rust 组件需要 stable Rust 工具链。若组件固定了工具链版本或增加了原生库，请遵循对应的 `AGENTS.md`。
- `agent-sec-core` 的 Python 专属测试与工具链使用 Python **3.11.6** 和 [uv](https://docs.astral.sh/uv/)（其 V2 Rust 构建与 `make test-rust-v2` 不需要 `uv` 或固定 Python 运行时）。`os-skills` 的源码安装和发布清单工具需要 Python **3.6+** 及标准库，源码安装可通过 `PYTHON3=/path/to/python3` 选择解释器。组件回归测试在独立虚拟环境中使用 Python **3.11**。
- 修改 `agentsight` eBPF probe 时需要 `clang` 和 `libbpf` 头文件。

## Fork 并创建分支

先在 GitHub 上 fork 本仓库，再克隆自己的 fork。开始修改前，从官方仓库更新
本地 `main`，然后创建一个工作分支。

```bash
git clone https://github.com/<your-account>/anolisa.git
cd anolisa
git remote add upstream https://github.com/agentic-os-org/ANOLISA.git
git fetch upstream
git switch main
git merge --ff-only upstream/main
git switch -c feature/<scope>/<short-desc>
```

`upstream` 只需添加一次。后续修改时，换一个新的分支名并重复最后四条命令。
每个分支只包含一项逻辑变更。

内部贡献建议使用以下分支名。

```text
feature/<scope>/<short-desc>
fix/<scope>/<short-desc>
hotfix/<scope>/<short-desc>
release/<scope>/vX.Y
```

Fork 贡献者可以使用其他分支名，分支检查只会给出非阻塞警告。

## Issue 和贡献范围

实现非简单功能、行为变更或缺陷修复前，请先创建或找到对应 Issue。安全漏洞应按照 [`SECURITY.md`](SECURITY.md) 的流程处理，不要公开创建 Issue。纯拼写修正等确实简单的改动，可以在 PR 描述中写 `no-issue: <brief reason>`。

每个 PR 聚焦一项逻辑变更。若修改跨越多个组件，请在 PR 中说明契约变化和测试影响。

## 构建和测试入口

### 统一构建

`scripts/build-all.sh` 是原生 Linux 构建与文件安装入口（需要 Bash 4.4+）。默认组件栈（`--all` 或不传 `--component`）构建 `cosh-ng`、`skillfs`、`ws-ckpt`、`tokenless`、`agentsight`、`agent-sec-core`（V2）和 `aw`，并自动附带匹配的 `providers/<component>/`（`aw-provider-*`）包。额外可选组件包括 `agent-memory` 与 `os-skills`，支持别名 `sec-core`、`sight`、`memory`、`skills`（也支持显式指定 `--component aw-provider-<name>`）。

脚本不会构建 `anolisa` 或 `ktuner`，这些组件请使用上方矩阵中的组件门禁。

`build-all.sh` 默认采用**系统安装**配置（`PREFIX=/usr/local`），安装系统依赖或执行直接系统安装时可能使用 `sudo`。使用 `--user` 可安装到 `$HOME/.local` 下且默认不执行提权命令（配合 `--supported-only` 自动跳过仅支持系统模式的组件；仅当显式传入 `--install-system-deps` 时才允许在用户模式下安装系统构建包）。使用 `--prefix /usr --destdir "$PWD/target/pkgroot"` 可在不需 `sudo` 的前提下暂存打包目录。开发时建议显式指定组件并加上 `--no-install`。

```bash
./scripts/build-all.sh --help
./scripts/build-all.sh --all --check-deps
./scripts/build-all.sh --no-install --component cosh-ng
./scripts/build-all.sh --no-install --component agent-sec-core --component tokenless
./scripts/build-all.sh --all --user --supported-only
```

主要选项如下。

| 选项 | 作用 |
| --- | --- |
| `--all` | 选择默认组件栈及匹配的 AW Provider。 |
| `--component <name>` | 构建一个受支持的组件（或 `aw-provider-<name>`），可以重复指定。 |
| `--no-install` | 准备依赖并构建，但不安装文件。 |
| `--install` | 准备依赖、构建并安装文件（默认）。 |
| `--system`、`--user` | 选择系统安装（`/usr/local`，默认）或用户安装（`$HOME/.local`）配置。 |
| `--supported-only` | 配合 `--user` 仅构建/安装支持用户模式的组件，并报告跳过的目标。 |
| `--install-mode <mode>` | 显式指定 `system` 或 `user` 模式。 |
| `--prefix <path>`、`--destdir <path>` | 指定安装前缀，或在无需 `sudo` 的情况下暂存到绝对打包根目录。 |
| `--deps-only`、`--check-deps` | 仅准备构建依赖而不编译，或只读检查依赖而不修改主机。 |
| `--ignore-deps` | 跳过依赖准备和运行时校验；仅用于已配好依赖的主机。 |
| `--install-system-deps` | 在 `--user` 模式下显式允许安装原生系统构建包。 |
| `--jobs <N>` | 限制每个组件的最大 Cargo 并行编译任务数。 |
| `--dry-run` | 仅打印执行计划，不下载也不修改文件系统。 |
| `--interactive`、`--non-interactive` | 打开引导流程，或明确选择自动化模式（默认）。 |

旧版 `--uninstall` 选项会被 `build-all.sh` 直接拒绝；如需卸载已安装的文件与服务，请按对应组件的移除步骤操作。开发时请明确选择组件，完整脚本接口见 `./scripts/build-all.sh --help`。

`sight` 选项使用 Linux eBPF 构建。macOS 应在组件目录运行 `make build-mac`。

更完整的依赖和打包说明请阅读[从源码构建](docs/user-guide/zh/getting-started/building.md)
（[English](docs/user-guide/en/getting-started/building.md)）。

### 便捷测试脚本

`tests/run-all-tests.sh` 提供部分便捷测试套件。使用以下过滤器之一，明确选择受影响的维护中组件。

```bash
./tests/run-all-tests.sh --filter sec
./tests/run-all-tests.sh --filter sight
./tests/run-all-tests.sh --filter tokenless
./tests/run-all-tests.sh --filter memory
```

当缺少 `uv`、`cargo`、Linux 环境或已安装的 `linux-sandbox` 二进制时，脚本可能跳过组件，并仍然打印成功汇总。因此脚本成功并不能证明整个仓库，甚至不能证明每个选中的测试套件都通过。PR 验收请使用上方矩阵中的受影响组件门禁。

## 各组件本地门禁

PR 涉及的每个组件都要运行适用的格式检查、lint、测试以及组件专属 smoke test。
根指南只保留简短矩阵，修改组件架构、安全行为、FUSE 代码或协议契约前请阅读
对应范围的 `AGENTS.md`。

Rust 代码变更的通用基线如下。

```bash
cargo fmt --all -- --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace
```

修改 Rust 公共 API 或 rustdoc 时，再运行 `cargo doc --workspace --no-deps`。纯文档
变更使用仓库文档检查，组件指南没有额外要求时无需运行 Cargo 验证。

请按仓库矩阵执行组件专属命令。`agent-sec-core` 的 Python 测试使用 `uv` 和 Python 3.11.6，版本命令必须报告 3.11.6。修改 `agentsight` 前端或 eBPF 时，补充对应的构建或 smoke 检查。`agent-memory` 的 MCP 改动需要 `make smoke`；`SkillFS` 的文件系统层改动在 FUSE 可用时需要 `scripts/test.sh`。

CI 会根据变更路径追加 coverage、打包、前端、adapter 和集成任务。修改生成包或框架
adapter 时请查看 [`.github/workflows/ci.yaml`](.github/workflows/ci.yaml)。

### Skill 回归测试与路径归属

修改 Skill 脚本的贡献者应将组件回归测试放在 `src/os-skills/tests/`。
SkillFS 的测试放在 `src/skillfs/tests/`，包括其内置 `skillfs-mount` 脚本的测试。
原来的 `tests/os-skills/` 已收敛到这两个组件目录。仓库级 `tests/` 用于共享测试
入口和跨组件测试。

在仓库根目录使用 Python 3.11 和虚拟环境执行：

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r src/os-skills/tests/requirements.txt
.venv/bin/python -m unittest discover -s src/os-skills/tests -v
.venv/bin/python -m unittest discover -s src/skillfs/tests -p 'test_skill_usage*.py' -v
```

OS Skills 套件覆盖 Skill 脚本及安装、打包布局。测试依赖文件中没有必装的
Python 包。爬虫的 CommonMark 测试需要 `markdownify`、`requests`、
`beautifulsoup4` 和 `markdown-it-py`，缺少任意一项时会跳过该测试。

上面的 SkillFS 命令只检查 Python 日志使用统计脚本，不能替代
Linux 上的 Rust 或 FUSE 检查。两个套件均接入各自组件的 prebuilt CI 工作流。

维护组件归属时，`.github/components.json` 的 `path_prefixes` 登记源码根目录，
`supporting_paths` 登记这些目录之外的组件专属文件。以斜杠结尾表示目录，其他
附属路径精确匹配文件。例如，OS Skills 专属的 prebuilt action 和工作流归属
OS Skills，共用构建 action 和发布工作流仍按共享范围维护。同步更新
`.github/CODEOWNERS` 中对应的组件条目，CI 会检查两处声明一致。

## Commit 规范

Commit 规则正文见 [`specs/commit-message-standard.md`](specs/commit-message-standard.md)：
subject 格式、body 要求、`Assisted-by` 与 `Signed-off-by` trailer、scope 清单与
按路径推断、原子性、修复指涉（`Fixes:` / `Supplements:` / `--fixup`）以及版本升级
收尾规则。提交前请读该文件，本节只保留人类需要的返工流程。

每个 commit 都必须使用贡献者自己的 Git identity 添加 `Signed-off-by` trailer。

```bash
git commit -s -m 'docs(docs): refresh contribution guide'
```

如果 **Commit Message Lint** 拒绝最新的 commit，请修改 message，并安全推送改写
后的分支。

```bash
git commit --amend
git push --force-with-lease
```

如果需要修改更早的 commit，请在交互式 rebase 中选择 `reword`。

```bash
git rebase -i HEAD~N
git push --force-with-lease
```

不要使用普通的 `git push --force`。lease 会防止覆盖本地 checkout 中不存在的
远端改动。

修复同一 PR 内较早 commit 引入的缺陷、`Fixes:` 与 `Supplements:` 的用法，以及版本
升级收尾规则，见规范 §6–§7。

## Pull Request 和 CI

请以 [`.github/pull_request_template.md`](.github/pull_request_template.md) 为 PR 描述起点，并保留其中的章节。描述需要说明变更原因、具体内容、关联 Issue 或 `no-issue` 原因、用户或 Agent 影响、风险与兼容性、验证命令和环境，以及文档或回滚说明。

有关联 Issue 时使用 `closes #<number>`、`fixes #<number>` 或 `resolves #<number>`。
PR title 使用 `type(scope): description`。prelint workflow 会把标题、分支、Issue
链接和表外 scope 作为警告。空 scope、不符合 Conventional Commits 语法或超过
120 个字符等 commitlint 错误会阻止 prelint job。

发起 review 前确认以下事项。

- 受影响组件在支持的平台上通过了组件门禁。
- 新行为或变更行为有测试，或者 PR 解释了无法测试的原因。
- PR 模板记录了风险、兼容性和回滚考虑。
- 需要同步的文档和双语对应文件都已更新。

### Draft PR 与认领规则

在早期探索或未完成自检时可使用 **Draft PR**（`isDraft=true`），完成准备后再点击 **Ready for review**（`isDraft=false`）进入正式评审与合入门禁：

- 仅创建 Draft PR **不会**自动认领或锁定对应 Issue。如需在开发期间占锁，请先在可认领 Issue 中评论 `/claim`（见 [`.github/TRIAGE.md`](.github/TRIAGE.md#claiming-community-work)）。
- 除非作者在评论中明确请求早期反馈，否则 Draft PR 不会进入正式代码评审。
- 认领 Issue 后如需更多时间，请在 Issue 中简短回复进展；无法继续时请及时评论 `/unclaim`。连续 7 天无可见进展时维护者可能礼貌跟进，满 14 天无进展（仅静置 Draft PR 不计为正式提交）时维护者可评论 `/unclaim` 释放认领。
- 当关联 Issue 已由其他正式 PR 合入解决或关闭时，未合入的正式撞车 PR 会由维护者致谢、说明结论并关闭；尚未转为 Ready for review 的 Draft PR 不阻塞原 Issue 结案。

### 评审意见无人处理

作者未处理评审意见时，PR 不会被当作放弃，按以下节奏推进：

- **提醒**：满 7 个自然日，维护者或协作 Agent 可发一条提醒，列出未完成项，说明纯口头保活上限，并预告仍无使窗口重新起算的作者活动时，分支可写时从第 14 个自然日起可接管，分支不可写时从第 28 个自然日起可转入接力 PR。
- **接管**：满 14 个自然日且分支可写时，维护者可在你的分支上追加一个修复 commit，不在你的分支上改写、squash 或 force-push 已有 commit，不改变实现方案；接管后由维护者保证 CI。
- **你的选择**：你的评论、新提交或 Draft 切换按下述生命周期规则使窗口重新起算并解除接管。评审意见仍未解决且没有新提交时，纯口头保活最多 2 次重置窗口并解除接管，第 3 次起两者均不触发；实质回应评审意见不受该次数限制。已推送的修复 commit 保留在分支上；随时可以自己关闭 PR，不需要解释。分支不接受维护者编辑时（组织拥有的 fork 无法开启该选项），请自行推送修复；自沉默基准起满 28 个自然日仍无使窗口重新起算的作者活动时，剩余工作可能在接力 PR 中继续，优先保留你的 commit，确需在接力分支上重写时以 `Co-authored-by` 注明署名；明确表示无法继续并同意交接时，接力直接开始，无需等待。

完整规则（何时算沉默、接管边界、生命周期矩阵与自动化规则）见 [`specs/issue-claim-and-pr-lifecycle.md`](specs/issue-claim-and-pr-lifecycle.md#6-unaddressed-review-feedback-on-a-ready-pr)。

### 维护者协助处理

有些问题与 PR 的实现无关，却会阻塞合入。为避免作者为此返工，维护者可能直接处理
以下问题，不改变 PR 的实现。

- 因已知不稳定用例或临时故障失败的 CI，在同一 PR 版本中每个失败的 workflow
  重跑一次。
- PR 标题格式错误或模板章节缺失，修正格式或补回章节标题与占位；验证结果、风险判断
  和关联 Issue 仍由作者填写。
- 无需在行为、顺序或优先级之间做选择即可保留双方意图的合并冲突（如内容相同、
  仅格式不同，或在同一位置各自新增互不依赖的内容），rebase PR 分支解决。

修改 PR 分支需要该分支的写权限；个人 fork 的作者可勾选
**Allow edits from maintainers** 授予。如果 fork 中包含 GitHub Actions
workflows，GitHub 会把该选项显示为 **Allow edits and access to secrets by
maintainers**，因为维护者随后可修改 fork 的 workflows。如果不希望他人修改
分支，可以不勾选，或随时在 PR 页面取消。
rebase 会改变提交 hash，原有的加密签名也会失效，但不改变提交作者、提交说明和
`Signed-off-by`。若要求加密签名，改写后的提交须重新签名。维护者会在 PR 中记录
更新前后的分支 head。继续修改前，请先切换到本地 PR 分支，另行保存未提交的工作
（包括未跟踪文件），再备份本地分支；备份分支只保留已有提交。以下命令作用于当前
检出的分支。切换并备份后，请确认旧 head 是本地 `HEAD` 的祖先。若检查失败，说明
本地历史已分叉：命令链会在 rebase 前停止，请保留备份，并参考
[Git 的上游 rebase 恢复说明](https://git-scm.com/docs/git-rebase#_recovering_from_upstream_rebase)
先确认要重放哪些提交。检查通过后，将旧 head 之后的本地提交（如有）重放到
新 head：

```bash
git checkout <PR 分支> &&
git fetch origin &&
git branch <备份分支名> &&
git merge-base --is-ancestor <旧 head> HEAD &&
git -c rebase.updateRefs=false rebase --onto <新 head> <旧 head>
```

`rebase.updateRefs=false` 保证备份分支仍指向原提交。

维护者会在 PR 中说明处理内容。CI 重跑后仍失败、冲突涉及实现选择，或无法修改 PR
分支时，由作者处理。作者长期不响应时适用另一条授权：维护者可推送针对未处理意见的
修复 commit；窗口、边界与作者的退出方式见上文「评审意见无人处理」。

## 文档同步

按[文档规范 §5 的 PR 文档更新规则](specs/documentation-standard.md#5-pr-documentation-update-rules)
确定同一 PR 中需要更新的页面。保持中英文页面语义等价，两种语言的命令示例完全相同。

发布版本升级 PR 将用户可感知的变更汇总到 `CHANGELOG*.md`。

## 许可证

参与贡献即表示你同意贡献内容采用 Apache License 2.0 许可。
