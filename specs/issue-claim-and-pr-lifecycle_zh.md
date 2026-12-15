# ANOLISA Issue 认领与 PR 生命周期规范：中文评审参考

[English](issue-claim-and-pr-lifecycle.md) · [治理变更记录](governance-history_zh.md)

> 本文仅供中文阅读和评审参考，不是完整译文。实际规则以英文原文为准。

## 核心结论

所有贡献者、维护者和自动化工具都只能向 ANOLISA 上游各分支提交 **Ready for review** 的 PR。方案在 Issue 或 Discussions 讨论，在个人 Fork 开发、自审、测试和试写 PR。提交时列出验证结果及依赖上游环境的缺口，评审修改继续在原 Ready PR 进行。

上游工作流收到新建、重开或转回 Draft 的事件后，会说明原因并关闭草稿。GitHub 未触发工作流时，维护者按[查漏步骤](../.github/TRIAGE.md#find-drafts-missed-by-automation)补处理。GitHub 先创建 PR，其他 CI 可能已经启动。

规则生效时已有的草稿由维护者逐单通知，满 72 小时后另行清理仍为 Draft 的 PR。期间可将已完成的工作标为 Ready。重开为 Draft 或再次转回 Draft 的 PR 立即适用新规则。

关闭草稿不改动分支、Issue、认领或指派，也不表示已交付、放弃或同意接管。完成后先核对归属，再提交新的 Ready PR 并链接原讨论。操作步骤见[分拣指南](../.github/TRIAGE.md#draft-prs-competing-prs-and-issue-closure)。

## 1. 认领与所有权信号的唯一判据

判断一个 Issue 是否已被占用时，人类与 AI Agent 统一按以下优先级识别：

1. **权威 `/claim` 机器人标记**（最高优先级）：`github-actions[bot]` 在评论首行写入的 `<!-- anolisa-claim owner=<login> state=claimed -->`（配合 `status:in-progress` 标签）。外部贡献者无法被 GitHub API 设为正式 `assignee` 时，仍以该标记为准；出现后续 `state=released` 标记则视为已释放。
2. **非 Bot 的直接 `assignee`**：无有效 claim 标记时，Issue 上直接指派的非 Bot `assignee` 表示正在实现该任务的人。
3. **正式 Open PR（`isDraft=false`）**：已声明 `closes/fixes/resolves #<n>` 的非草稿 PR，表示已有在途交付。
4. **不构成排他锁的信号**：未执行 `/claim` 的纯自由文本评论，以及**没有 `/claim` 锁的独立 Draft PR（`isDraft=true`）**，均不占坑。

## 2. `/claim` × `Draft PR` × 正式 PR 统一生命周期表

| 社区信号组合 | 是否持有排他开发锁（不重复开发）？ | 是否进入正式 Review？ | 原 Issue 由其他 PR 解决或无交付关闭后如何处理？ |
| --- | :---: | :---: | --- |
| **1a. 有 bot marker 的 `/claim` 锁**且在活跃窗口内，尚未提 PR | **是**（等待或先在 Issue 沟通） | 否（尚无 PR） | 超期无进展时先礼貌提醒，再由维护者评论 `/unclaim` 释放后接手 |
| **1b. 无 bot marker 的直接非 Bot `assignee`**，尚未提 PR | **是**（等待或先在 Issue 沟通） | 否（尚无 PR） | `/unclaim` 不会清除无 marker 的直接指派；须由维护者直接取消 GitHub 原生 `assignee` 并清理 `status:in-progress` / 恢复 `status:accepted` |
| **2. 仅有 Draft，无独立认领或指派** | 否 | 否 | 按上文关闭草稿，不阻塞 Issue 结案 |
| **3. 已认领或指派，另有 Draft** | 是，仅源于独立的锁 | 否 | 按上文关闭草稿，认领或指派仍按下节处理 |
| **4. 正式 Open PR（`isDraft=false`）且关联 `closes/fixes/resolves #<n>`** | **是**（已有在途交付，应在 PR 上协作而非重复实现） | **是**（进入正式评审与合入门禁） | **撞车正式 PR 必须显式收尾**：主 PR 合入或 Issue 关闭后，维护者/组件负责人必须致谢、指明已合入 PR 或结论并关闭该 PR |

## 3. `/claim` 超时节奏与释放规则

`.github/workflows/issue-claim.yml` **目前没有自动定时释放**。释放方式区分两类归属：

- **有 bot marker 的 `/claim` 认领**：由认领者或维护者评论 `/unclaim`（或 `/unassign`），工作流写入 `state=released` 标记、移除 `status:in-progress` 并在无其他阻塞状态时恢复 `status:accepted`。
- **无 bot marker 的直接 `assignee`**：`/unclaim` 在 `issue-claim.js` 中会直接返回 `No active claim to release.`，**不会**取消指派或清理标签；维护者须直接取消 GitHub 原生 `assignee` 并手动清理 `status:in-progress` / 恢复 `status:accepted`。

两类归属沿用相同的社区跟进节奏：

- **7 天无可见进展（礼貌提醒）**：连续 7 个自然日既无 Issue 进展回复、也无正式 PR，维护者或协作 Agent 可在 Issue 中礼貌询问是否仍在推进。
- **14 天无可见进展（释放归属）**：距认领/指派或上次进展更新满 **14 个自然日**（或距维护者提醒满 **7 个自然日**，取较晚者）仍无回复或进展时，维护者说明情况后按上述对应方式释放（有 marker 用 `/unclaim`，直接指派则原生取消指派并清理状态标签）。
- 认领者只需简短回复进展即可保活；无法继续时应主动评论 `/unclaim`（或取消指派）。

## 4. 正式 PR 评审意见超期

正式 PR（`isDraft=false`）的评审意见长期未处理时，**不视为放弃**。本节定义沉默基准、提醒节奏与接管方式。本节约束维护者与协作 Agent 接管他人 PR。下列窗口决定维护者何时可以接管，不是作者的期限；作者可随时继续、修改或关闭 PR。

- **沉默基准**：取「针对当前 revision 提出修改要求或具体待办项的评审 `submittedAt`」与「作者最后一次 commit」中较晚者。PR 的 `updatedAt` **不作为**基准：标签、机器人与维护者评论都会改变它。窗口只被下述作者活动重置，从该活动的时间重新起算。
- **作者使窗口重新起算的活动**：作者发布的 PR 评论或评审回复（纯口头保活受下述次数限制）或作者推送的任何新提交。切换 Draft 状态不会暂停或重置窗口。PR 转为 Draft 或关闭时，停止在该 PR 上接管，草稿按上文处理。作者明确表示无法继续并同意交接的回复除外，该回复直接进入接力。
- **纯口头保活上限**：评审意见仍未解决且作者没有新提交时，仅说明仍在计划中或暂停、未实质回应评审意见的回复，最多 **2 次**使窗口重新起算；第 3 次起不再重置窗口，也不解除已开始的接管。按 PR 历史累计计数；作者推送新提交或全部未决意见解决后，计数重置。维护者或 Bot 活动、Draft/Ready 切换不重置次数。解释为何不同意某条意见、提出具体澄清问题等实质回应，不属于纯口头保活。
- **7 个自然日（提醒）**：可发一条提醒，列出未完成项，询问作者是否继续推进，说明纯口头保活上限，并预告仍无使窗口重新起算的作者活动时，分支可写时从第 14 个自然日起可接管，分支不可写时从第 28 个自然日起可转入接力 PR；分支不可写时，同时在提醒中请作者开启 **Allow edits from maintainers**（组织拥有的 fork 无法开启）或自行推送修复。
- **14 个自然日（接管）**：分支可写时，可按下列方式接手剩余工作。窗口按自然日计算（含周末），是**最早可介入时间**而非期限，更晚介入同样允许。
- **28 个自然日（接力 PR）**：分支不可写时，14 天窗口不关闭 PR，也不另起实现；自基准起满 28 个自然日仍无使窗口重新起算的作者活动，或作者已明确同意交接时，可转入接力 PR。
- **接管解除**：作者恢复使窗口重新起算的活动即解除接管；明确同意交接、超过上限的纯口头保活回复不解除接管。接管解除后，维护者停止向该分支推送；已推送的修复 commit 保留在分支上，由作者在此基础上继续或关闭 PR；未合入的替代实现（方案被否定时）作废，已合入的替代实现仅作为后续增量。

接管取决于方案是否成立，以及分支是否接受维护者写入：

1. **方案成立且分支接受维护者写入**（同仓分支，或 fork 已勾选 **Allow edits from maintainers**）：在作者分支上修复剩余意见。
   - 以被评审的 head 为基线，把评审意见的修复作为单独的 commit 追加。**不得**在作者分支上改写、squash 或 force-push 作者已有 commit，**不得**改变实现方案。
   - 普通推送。推送前记录旧 head，推送后记录新 head。
   - 推送维护者 commit 后，CI 由维护者负责。
   - 推送被拒（作者已推新 commit）时，接管按「接管解除」结束，分支交还作者；**不得**用 force-push 覆盖作者 commit。
2. **方案成立但分支不接受写入**：不向分支推送；按提醒中的请求，等待作者开启 **Allow edits from maintainers** 或自行推送修复。
   - 转入接力 PR 时，优先原样保留作者 commit；确需重写提交时，仅在接力分支上重写，并在新 commit 中以 `Co-authored-by` 注明作者；接力 PR 合入后致谢、链接并关闭原 PR。
   - 作者活动在接力 PR 合入前使窗口重新起算时，以作者 PR 为准，接力 PR 关闭。
3. **方案被否定**：须由人类 Maintainer 或获授权的人类 Reviewer 在 PR 中显式确认，再按 §5 视为撞车 PR。另行实现该 Issue；替代实现合入或 Issue 以 not planned 关闭后，致谢、链接替代实现并关闭原 PR。
4. **仅 CI 或冲突阻塞**：适用[维护者协助](../CONTRIBUTING.md#maintainer-assistance)中的机械动作，无需等待接管窗口；涉及行为的修复仍按第 1-3 项。

## 5. 独立单 PR（无关联 Issue）

- 在 GitHub 仍处于 Open 状态期间（无论是否 Draft），不得在跟踪系统中提前标记为已完成或已取消。
- 长期静置的独立 Ready PR 可在维护者留言沟通并等待合理期限（默认 14 个自然日）后关闭。

## 6. AI Agent 必须遵守的核对项

- **开工前**：必须同时核查 `github-actions[bot]` claim marker、`status:in-progress`、直接非 Bot `assignees` 和非草稿 Open PR；不要撞车，也不要把无 `/claim` 的 Draft PR 误当成锁。
- **评审时**：先查 `isDraft`，不向上游提交草稿，不对草稿发起正式评审。需要早期反馈时在 Issue 或 Discussions 讨论。
- **结案与审计时**：必须区分 `isDraft=false` 与 `isDraft=true`；正式撞车 PR 必须礼貌关单，未转正的 Draft PR 不阻塞已解决 Issue 的结案。
- **评审意见超期时**：不得把沉默当作放弃，也不得提前另起实现；判断窗口是否重置或接管是否解除时，按上文纯口头保活上限执行；仅在分支可写、评审结论明确认可方案且剩余意见为局部确定性修改时，才能按评审意见在作者分支追加修复 commit；不得在作者分支上改写、squash 或 force-push 作者已有 commit，接力分支上的提交重写按上文接力规则处理；不在公开评论中评价个人；判定方案不可接受必须由人类 Maintainer 或获授权的人类 Reviewer 在 PR 中显式确认，Agent 不得自行 supersede。

完整规范条款、工作流边界说明与细节见[英文原文](issue-claim-and-pr-lifecycle.md)。
