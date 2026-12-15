# ANOLISA governance history

[中文版](governance-history_zh.md)

Use the [charter](../GOVERNANCE.md) and [PR lifecycle](issue-claim-and-pr-lifecycle.md)
on `main` for current rules. Governance revisions have their own sequence,
independent of software releases. A proposal on a branch has no effect.

## G30 · Upstream PRs must be ready for review

This PR lifecycle change takes effect when the implementing PR linked from
[issue #12975](https://github.com/agentic-os-org/ANOLISA/issues/12975)
merges into `main`. The charter and decision process remain unchanged.

This revision introduces the governance record and replaces the draft rules
in G25 and G29. All authors submit completed work. New and reopened
drafts close in apply mode. A Ready PR may return to Draft for
[time-limited revisions](issue-claim-and-pr-lifecycle.md#draft-revision-window)
without losing its discussion. Claims and assignments remain independent.
[Rollout](../.github/TRIAGE.md#rollout) starts in shadow mode with separate
notice and cleanup for pre-activation drafts.

## Maintaining the record

For changes to participation, review or automated enforcement, add the next
revision in both languages in the implementing PR. Link the decision or
tracking issue and record the affected contributors, effective point and
transition. Record reversals as new revisions. Editorial corrections can
use the existing revision.

## Historical milestones

G01–G29 were assigned retrospectively in first-parent order on `main`. Dates
are UTC commit dates. They establish the source revision without implying a
vote or a deployment date. This selection covers project-wide collaboration,
review and automation changes. Individual roster edits and CI maintenance are
outside its scope.

| Revision | Date (UTC) | Change | Commit |
| --- | --- | --- | --- |
| G29 | 2026-12-11 | The lifecycle standard set 7, 14 and 28 day thresholds for check-ins, takeover and relay after unresolved reviews. | [`d7bb9efb0`](https://github.com/agentic-os-org/ANOLISA/commit/d7bb9efb0e9b5eebfda20420121a0f0184c24dd8) |
| G28 | 2026-12-10 | Issue analysis switched from automatic routing to manual invocation. | [`b2362e928`](https://github.com/agentic-os-org/ANOLISA/commit/b2362e928b9c0664af884ec3eb34fd6484a5a0a6) |
| G27 | 2026-11-26 | The contribution guide documented maintainer assistance, permission checks and attribution. | [`06ecc78c4`](https://github.com/agentic-os-org/ANOLISA/commit/06ecc78c4948393d84f52be136b3e5de0dc2c9f1) |
| G26 | 2026-11-23 | AI attribution switched to the tool name alone. Human sign-off stayed mandatory. | [`a9b17a108`](https://github.com/agentic-os-org/ANOLISA/commit/a9b17a108b1f2019b46ba6b4ef0e166ede9fee6a) |
| G25 | 2026-11-23 | The lifecycle standard allowed upstream drafts, distinguished claims from delivery and defined competing PR closure. | [`6b1840338`](https://github.com/agentic-os-org/ANOLISA/commit/6b1840338f1161e03cc2e44631daa289cd2c3c24) |
| G24 | 2026-11-23 | The charter recorded community roles, decision tiers and component lifecycle rules. | [`f0e641773`](https://github.com/agentic-os-org/ANOLISA/commit/f0e641773b4212a7ade42265a14c6d8c6e692f8c) |
| G23 | 2026-11-22 | Merge queue checks began validating the combined changes in merge groups. | [`24a8144e1`](https://github.com/agentic-os-org/ANOLISA/commit/24a8144e1c809e572f1b7405437da120e8320ecb) |
| G22 | 2026-10-29 | Source analysis expanded to public components through a shared engine. | [`c604e76f8`](https://github.com/agentic-os-org/ANOLISA/commit/c604e76f872da2ffe26731fb488738ece226cd91) |
| G21 | 2026-10-27 | Routing a SecCore issue could start automated source analysis. | [`616ba7137`](https://github.com/agentic-os-org/ANOLISA/commit/616ba71371d33f52a16ed2e3c25cd534be331e1a) |
| G20 | 2026-10-22 | A single spec consolidated commit format and discipline. | [`a34cd29ca`](https://github.com/agentic-os-org/ANOLISA/commit/a34cd29caada5ba193f17984809ba4aa9115e76e) |
| G19 | 2026-10-13 | Roadmap proposals joined the issue and claim process, with other contributions still welcome. | [`b17499448`](https://github.com/agentic-os-org/ANOLISA/commit/b174994485a68ee3b9214bbc254167532ccbff51) |
| G18 | 2026-10-10 | PR lint began rejecting incomplete commit lists and PRs over 250 commits. | [`d7c19018a`](https://github.com/agentic-os-org/ANOLISA/commit/d7c19018a11119bbf57b9770ef90134d1d952a71) |
| G17 | 2026-08-09 | The contribution guide distinguished component checks from the aggregate test script. | [`a4e2b1433`](https://github.com/agentic-os-org/ANOLISA/commit/a4e2b143342cb06a9830a25bac67a91bca7d05b2) |
| G16 | 2026-08-09 | Issue Router added structured routing and reporter validation. | [`3c3735d52`](https://github.com/agentic-os-org/ANOLISA/commit/3c3735d521d6038e91b81179efb7610102b2d4d5) |
| G15 | 2026-08-08 | Contributors gained claim and release commands for accepted work. | [`1a1ef984b`](https://github.com/agentic-os-org/ANOLISA/commit/1a1ef984b80ac37bb9325f35be7f206c2b6a0d73) |
| G14 | 2026-08-08 | Maintainers could dispatch issue triage with validated classification inputs. | [`fc9d4af75`](https://github.com/agentic-os-org/ANOLISA/commit/fc9d4af7508056815d7eaf3324e01d9a03244fd9) |
| G13 | 2026-08-08 | CI began checking shared component, label, ownership and routing metadata. | [`bc111658f`](https://github.com/agentic-os-org/ANOLISA/commit/bc111658ff6ea03945a6fdeb11bc2367037f613b) |
| G12 | 2026-08-04 | The independent review guide added a self-review checklist. | [`b0a57a265`](https://github.com/agentic-os-org/ANOLISA/commit/b0a57a265d4800ddfa8670704994465b4cbd491f) |
| G11 | 2026-08-01 | Shorter issue and PR templates made diagnostics and implementation suggestions optional. | [`2a59fdd8d`](https://github.com/agentic-os-org/ANOLISA/commit/2a59fdd8d608447f4c2cc5d86eaa51b0a4ff63a4) |
| G10 | 2026-07-24 | Agents gained rules for attributing fixes and verifying review findings before acting. | [`3c6f83243`](https://github.com/agentic-os-org/ANOLISA/commit/3c6f832432c2639650d6c2dca093952cb3f3df5f) |
| G09 | 2026-07-14 | Qoder gained contextual, on-demand review with prior review history. | [`9a466cb2d`](https://github.com/agentic-os-org/ANOLISA/commit/9a466cb2d1006e21749cf712f54bd5e217d020fa) |
| G08 | 2026-07-06 | The component onboarding spec set prerequisites and required integration checks. | [`671919a16`](https://github.com/agentic-os-org/ANOLISA/commit/671919a16e619fbc04f5a7b4be99ddfa5cd7dcf9) |
| G07 | 2026-06-29 | Agent instructions specified AI attribution and human sign-off trailers. | [`b51a79d7c`](https://github.com/agentic-os-org/ANOLISA/commit/b51a79d7c8d9e7bc3da5c9cf25547a816486fb2e) |
| G06 | 2026-04-07 | Contributors gained guidance on linking an issue or explaining its absence. | [`64ab84816`](https://github.com/agentic-os-org/ANOLISA/commit/64ab848160c12d46302fde5d1103536d485b7af1) |
| G05 | 2026-04-07 | PR metadata checks became advisory while commit lint remained blocking. | [`3ce8aebb3`](https://github.com/agentic-os-org/ANOLISA/commit/3ce8aebb3e42f670fea9bbbe010f5830bd34b2bc) |
| G04 | 2026-04-04 | CODEOWNERS and maintainer metadata identified reviewers and supported automated triage. | [`e8ad51fc8`](https://github.com/agentic-os-org/ANOLISA/commit/e8ad51fc8dc4485574f8296c25933a5096096dd1) |
| G03 | 2026-04-04 | PR lint became part of CI. | [`0258d381d`](https://github.com/agentic-os-org/ANOLISA/commit/0258d381d082ad3b9eda51b507ef9d8b0b428aa3) |
| G02 | 2026-04-01 | Issue and PR templates standardized intake. | [`e2cc8bf73`](https://github.com/agentic-os-org/ANOLISA/commit/e2cc8bf73afcebbb9c16b9998ba0d2f43da4ecb7) |
| G01 | 2026-03-30 | The first contribution guide asked authors to discuss an issue, work in a fork, run checks and link the PR. | [`2b46bfc75`](https://github.com/agentic-os-org/ANOLISA/commit/2b46bfc7534459068c6a3df1aa530ec779399f2e) |
