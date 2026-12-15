# ANOLISA 治理变更记录

[English](governance-history.md)

现行规则以 `main` 上的[社区治理](../GOVERNANCE_zh.md)和 [PR 生命周期规范](issue-claim-and-pr-lifecycle_zh.md)为准。治理版本独立于软件发布，按顺序编号。分支上的提案不生效。

## G30 · 上游仅接受已准备好评审的 PR

本次 PR 生命周期调整在[跟踪单 #12975](https://github.com/agentic-os-org/ANOLISA/issues/12975) 关联的实施 PR 合入 `main` 时生效。治理章程和决策流程保持不变。

本次引入治理版本记录，替换 G25 和 G29 中有关草稿的条款。所有作者完成工作后再提交。启用执行后，新建和重开的草稿会关闭。Ready PR 可转回 Draft [限时调整](issue-claim-and-pr-lifecycle_zh.md#限时调整)，保留原讨论。认领和指派仍独立处理。工作流[默认只记录](../.github/TRIAGE.md#rollout)，启用前的存量草稿另行通知和清理。

## 更新记录

调整参与方式、评审或自动执行的规则时，在实施 PR 的中英文记录中顺延版本号，链接决策或跟踪单，写明影响对象、生效节点和过渡安排。撤销时新增版本，文字勘误可沿用原编号。

## 历史节点

G01–G29 按 `main` 的第一父提交顺序追溯补编。日期采用 Git 提交时间（UTC），仅用于定位原始版本，无法据此推断表决或部署时间。历史节点选取全仓协作、评审和自动化规则的主要变化，省略个别人员调整与 CI 日常维护。

| 版本 | 日期（UTC） | 变化 | 提交 |
| --- | --- | --- | --- |
| G29 | 2026-12-11 | 生命周期规范明确评审意见未处理时第 7、14、28 天的跟进、接管和接力条件。 | [`d7bb9efb0`](https://github.com/agentic-os-org/ANOLISA/commit/d7bb9efb0e9b5eebfda20420121a0f0184c24dd8) |
| G28 | 2026-12-10 | Issue 源码分析从分拣后自动运行改为手动触发。 | [`b2362e928`](https://github.com/agentic-os-org/ANOLISA/commit/b2362e928b9c0664af884ec3eb34fd6484a5a0a6) |
| G27 | 2026-11-26 | 贡献指南明确维护者协助范围、权限检查和署名要求。 | [`06ecc78c4`](https://github.com/agentic-os-org/ANOLISA/commit/06ecc78c4948393d84f52be136b3e5de0dc2c9f1) |
| G26 | 2026-11-23 | AI 辅助署名简化为工具名，仍须人工签署。 | [`a9b17a108`](https://github.com/agentic-os-org/ANOLISA/commit/a9b17a108b1f2019b46ba6b4ef0e166ede9fee6a) |
| G25 | 2026-11-23 | 生命周期规范允许上游草稿，区分认领和交付，并明确撞车 PR 的处理方式。 | [`6b1840338`](https://github.com/agentic-os-org/ANOLISA/commit/6b1840338f1161e03cc2e44631daa289cd2c3c24) |
| G24 | 2026-11-23 | 治理文档确立社区角色、分级决策和组件生命周期。 | [`f0e641773`](https://github.com/agentic-os-org/ANOLISA/commit/f0e641773b4212a7ade42265a14c6d8c6e692f8c) |
| G23 | 2026-11-22 | 合并队列开始检查合并组中的组合变更。 | [`24a8144e1`](https://github.com/agentic-os-org/ANOLISA/commit/24a8144e1c809e572f1b7405437da120e8320ecb) |
| G22 | 2026-10-29 | 共享分析引擎将源码分析扩展到各公开组件。 | [`c604e76f8`](https://github.com/agentic-os-org/ANOLISA/commit/c604e76f872da2ffe26731fb488738ece226cd91) |
| G21 | 2026-10-27 | SecCore Issue 分拣后可自动启动源码分析。 | [`616ba7137`](https://github.com/agentic-os-org/ANOLISA/commit/616ba71371d33f52a16ed2e3c25cd534be331e1a) |
| G20 | 2026-10-22 | 提交格式与提交纪律统一到一份规范。 | [`a34cd29ca`](https://github.com/agentic-os-org/ANOLISA/commit/a34cd29caada5ba193f17984809ba4aa9115e76e) |
| G19 | 2026-10-13 | Roadmap 提案接入 Issue 和认领流程，继续接受其他贡献。 | [`b17499448`](https://github.com/agentic-os-org/ANOLISA/commit/b174994485a68ee3b9214bbc254167532ccbff51) |
| G18 | 2026-10-10 | PR 检查开始拒绝提交列表不完整或超过 250 个提交的 PR。 | [`d7c19018a`](https://github.com/agentic-os-org/ANOLISA/commit/d7c19018a11119bbf57b9770ef90134d1d952a71) |
| G17 | 2026-08-09 | 贡献指南区分组件本地检查和汇总测试脚本的覆盖范围。 | [`a4e2b1433`](https://github.com/agentic-os-org/ANOLISA/commit/a4e2b143342cb06a9830a25bac67a91bca7d05b2) |
| G16 | 2026-08-09 | Issue Router 增加结构化分拣和报告人校验。 | [`3c3735d52`](https://github.com/agentic-os-org/ANOLISA/commit/3c3735d521d6038e91b81179efb7610102b2d4d5) |
| G15 | 2026-08-08 | 贡献者可通过命令认领和释放已接受的任务。 | [`1a1ef984b`](https://github.com/agentic-os-org/ANOLISA/commit/1a1ef984b80ac37bb9325f35be7f206c2b6a0d73) |
| G14 | 2026-08-08 | 维护者可通过经过校验的分类输入手动发起 Issue 分拣。 | [`fc9d4af75`](https://github.com/agentic-os-org/ANOLISA/commit/fc9d4af7508056815d7eaf3324e01d9a03244fd9) |
| G13 | 2026-08-08 | CI 开始校验统一的组件、标签、归属和路由信息。 | [`bc111658f`](https://github.com/agentic-os-org/ANOLISA/commit/bc111658ff6ea03945a6fdeb11bc2367037f613b) |
| G12 | 2026-08-04 | 独立评审指南加入自审清单。 | [`b0a57a265`](https://github.com/agentic-os-org/ANOLISA/commit/b0a57a265d4800ddfa8670704994465b4cbd491f) |
| G11 | 2026-08-01 | 简化 Issue 和 PR 模板，诊断信息和实现建议改为选填。 | [`2a59fdd8d`](https://github.com/agentic-os-org/ANOLISA/commit/2a59fdd8d608447f4c2cc5d86eaa51b0a4ff63a4) |
| G10 | 2026-07-24 | 明确 Agent 的修复归因和评审意见核实流程。 | [`3c6f83243`](https://github.com/agentic-os-org/ANOLISA/commit/3c6f832432c2639650d6c2dca093952cb3f3df5f) |
| G09 | 2026-07-14 | Qoder 支持按需评审并参考历史评审和讨论。 | [`9a466cb2d`](https://github.com/agentic-os-org/ANOLISA/commit/9a466cb2d1006e21749cf712f54bd5e217d020fa) |
| G08 | 2026-07-06 | 组件接入规范列出前置条件、交付物和集成检查。 | [`671919a16`](https://github.com/agentic-os-org/ANOLISA/commit/671919a16e619fbc04f5a7b4be99ddfa5cd7dcf9) |
| G07 | 2026-06-29 | Agent 指南明确 AI 辅助署名和人工签署格式。 | [`b51a79d7c`](https://github.com/agentic-os-org/ANOLISA/commit/b51a79d7c8d9e7bc3da5c9cf25547a816486fb2e) |
| G06 | 2026-04-07 | 贡献指南说明如何关联 Issue 或解释未关联的原因。 | [`64ab84816`](https://github.com/agentic-os-org/ANOLISA/commit/64ab848160c12d46302fde5d1103536d485b7af1) |
| G05 | 2026-04-07 | PR 元数据检查改为警告，提交信息检查仍阻塞合入。 | [`3ce8aebb3`](https://github.com/agentic-os-org/ANOLISA/commit/3ce8aebb3e42f670fea9bbbe010f5830bd34b2bc) |
| G04 | 2026-04-04 | 加入 CODEOWNERS、维护者信息和自动分拣工作流。 | [`e8ad51fc8`](https://github.com/agentic-os-org/ANOLISA/commit/e8ad51fc8dc4485574f8296c25933a5096096dd1) |
| G03 | 2026-04-04 | CI 增加 PR 格式检查。 | [`0258d381d`](https://github.com/agentic-os-org/ANOLISA/commit/0258d381d082ad3b9eda51b507ef9d8b0b428aa3) |
| G02 | 2026-04-01 | 引入 Issue 和 PR 模板，统一提交格式。 | [`e2cc8bf73`](https://github.com/agentic-os-org/ANOLISA/commit/e2cc8bf73afcebbb9c16b9998ba0d2f43da4ecb7) |
| G01 | 2026-03-30 | 首版贡献指南要求先讨论 Issue，在 Fork 开发、检查后提交关联 PR。 | [`2b46bfc75`](https://github.com/agentic-os-org/ANOLISA/commit/2b46bfc7534459068c6a3df1aa530ec779399f2e) |
