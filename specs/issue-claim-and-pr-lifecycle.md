# ANOLISA Issue Claim and Pull Request Lifecycle Standard

[中文版（评审参考）](issue-claim-and-pr-lifecycle_zh.md) · [Governance history](governance-history.md)

> Canonical specification for issue claiming (`/claim`), Draft Pull Requests
> (`isDraft=true`), ready-for-review Pull Requests (`isDraft=false`), competing
> PRs, and issue closure across human contributors, maintainers, and AI agents.
> Both human contributors and AI agents MUST follow this specification.
> This English text is authoritative. The Chinese companion is for reference.

## Document Boundaries

- [`.github/TRIAGE.md`](../.github/TRIAGE.md) documents the repository's GitHub
  Actions mechanics (`Issue Router`, `Issue Claim`, status labels, trusted bot
  markers, and `COMMUNITY_AUTOMATION_MODE`).
- [`specs/issue-claim-and-pr-lifecycle.md`](issue-claim-and-pr-lifecycle.md)
  (this file) is the single normative source of truth for ownership-signal
  precedence, Draft PR semantics, claim inactivity policy, competing PR
  resolution, and agent coordination rules.
- [`CONTRIBUTING.md`](../CONTRIBUTING.md),
  [`CONTRIBUTING_zh.md`](../CONTRIBUTING_zh.md),
  [`contribute/en/workflow.md`](../contribute/en/workflow.md),
  [`contribute/zh/workflow.md`](../contribute/zh/workflow.md),
  [`GOVERNANCE.md`](../GOVERNANCE.md), and
  [`GOVERNANCE_zh.md`](../GOVERNANCE_zh.md) summarize the contributor and
  governance workflow and redirect here.
- [`AGENTS.md`](../AGENTS.md) §15 mandates this specification for AI agents.

This specification distinguishes **implemented repository automation** from
**community, maintainer, and agent policy**. Workflow behaviors described below
reflect `.github/workflows/issue-claim.yml`, `.github/scripts/issue-claim.js`,
`.github/workflows/prelint.yml`, `.github/workflows/pr-opened.yml`, and
`.github/workflows/qoder-review.yml`, plus the [Draft PR workflow](../.github/workflows/pr-ready.yml).

---

## 1. Authoritative Ownership Signals

External contributors often cannot be added to GitHub's native `assignees`
field by the API, whereas maintainers and allowlisted reporters may be assigned
directly. Human contributors, maintainers, and AI agents MUST interpret issue
ownership using the following consistent precedence so no one duplicates active
work or treats unsubmitted drafts as permanent locks:

1. **Authoritative `/claim` bot marker** (highest precedence for community
   claims):
   - Created by `.github/workflows/issue-claim.yml` (`.github/scripts/issue-claim.js`)
     as the **first line** of a comment authored by `github-actions[bot]`:
     `<!-- anolisa-claim owner=<login> state=claimed -->`, accompanied by the
     `status:in-progress` label.
   - Remains authoritative even when GitHub formal `assignees` is empty.
   - A later first-line `github-actions[bot]` marker with `state=released`
     clears the claim.
2. **Direct non-bot GitHub `assignee`**:
   - When no active claim marker exists, a non-bot GitHub `assignee` on the
     issue indicates an active implementer (per `.github/TRIAGE.md`, assignees
     represent active implementers, not notification targets).
3. **Ready-for-review open PR (`isDraft=false`)**:
   - An open non-draft PR that links the issue via a closing keyword
     (`closes #<n>`, `fixes #<n>`, or `resolves #<n>`) represents active
     in-flight delivery for that issue.
4. **Non-locking signals**:
   - Free-text comments (for example, "I'll take a look") without an accepted
     `/claim` command do **not** create an exclusive lock.
   - A **Draft PR (`isDraft=true`)** without an active `/claim` lock does
     **not** reserve or lock the linked issue.

---

## 2. Draft PR Semantics (`isDraft=true` vs. `isDraft=false`)

Contributors and maintainers may open, convert and reopen Draft PRs for
collaboration, design feedback or early validation. Drafts and Ready PRs
share the applicable GitHub open PR limit. An active draft may stay open
throughout development. For larger projects, link the design RFC, tracking
issue and any related fork or incubation repository.

- **Draft.** Apply component labels and allow discussion. Pause formal
  review, its response target and maintainer takeover. Independent CI
  checks still run. Drafts neither create nor extend a claim (§4).
- **Ready.** Complete the change, self-review and report check results
  and gaps before requesting review. Announce a new PR on its first Ready
  entry, including when a draft first becomes Ready. Resume on the same
  thread after later conversions. The separate silence rules in §6 apply.

<a id="draft-revision-window"></a>

### Draft inactivity

Keep one progress record per PR. The clock follows the latest progress
across state changes. Only open drafts are eligible for inactivity action.

| Time since progress | Action |
| --- | --- |
| Under 7 days | Keep the draft open. |
| At least 7 days (168 hours) | Post one reminder for this period of inactivity. |
| At least 14 days (336 hours) **and** at least 7 days after that reminder | Check the review response window below, explain the decision and close only a still-idle draft. Authors can reopen it. |

- Start with creation. On first observation or after lost history, grant
  time from the scan to avoid backdating inactivity. A changed contribution
  restarts the clock at detection. Compare file paths, status, changed lines,
  hunk section names and surrounding context. Ignore hunk line numbers so
  a pure offset shift keeps the clock. Moving an edit to another function
  with distinct context restarts it. Use the blob identifier for files
  without a text patch.
- The first two nonempty, human PR-author comments or inline replies since
  a changed patch or confirmed milestone can each restart the clock once.
  Count original posting times. For further substantive replies, design
  changes, validation results or work in another repository, ask a different
  maintainer to confirm the evidence with `/draft-progress <reason or link>`
  at the start of a new comment. Confirmation starts a new period with
  two available updates. The reminder reports remaining author updates
  and explains how to record progress after both are used.
- Ready/Draft toggles, closing and reopening, metadata edits, labels,
  automation and CI reruns never refresh progress. Time continues while
  Ready or closed, but the workflow takes no action in either state.
  For example, a day 7 reminder followed by Ready on day 12 and Draft on
  day 13 still allows closure on day 14. New work invalidates the reminder.
- **Review response window.** After this period's reminder, the first
  `CHANGES_REQUESTED` review from a human other than the author with
  repository write access gives the author at least seven days from
  review submission. The latest of the three deadlines controls closure.
  A request on day 25 protects a PR returned to Draft on day 26 until
  day 32. Later reviews do not extend this window. Progress time, used
  updates and the separate §6 takeover rules stay unchanged.
- Before closing, link the reminder and state the last recorded progress,
  reopening steps and how to request reconsideration. When reopening,
  push a changed patch, use a remaining author update, or ask a different
  maintainer to confirm progress. Reopening alone keeps the old deadlines.
  Closure preserves the branch, discussion, claims and assignments.

### Transition and activation

The same checks apply to new and existing drafts. The first observation
starts a fresh record for previously untracked work. Every closure requires
an actual reminder for that period. The default `shadow` mode simulates
reminders and counts eligible drafts without posting or closing. When
switching to `apply`, only a real bot reminder starts the seven-day wait.
See the
[operator procedure](../.github/TRIAGE.md#draft-prs-competing-prs-and-issue-closure).

---

## 3. Unified Lifecycle Matrix (`/claim` × `Draft PR` × `Ready PR`)

All human contributors, maintainers, and AI agents MUST apply the same rules
across every combination of claim lock and PR state:

| Community signal state | Holds exclusive issue lock? | Enters formal review? | Handling when linked issue is resolved by another PR or closed as not planned |
| --- | :---: | :---: | --- |
| **1a. Marker-backed `/claim` lock** (trusted `github-actions[bot]` claim marker) within the activity window, no PR yet | **Yes** — do not start duplicate implementation; coordinate in the issue | No (no PR yet) | If inactive past the release window (§4), check in and release with `/unclaim` before reassigning or implementing |
| **1b. Direct non-bot GitHub `assignee`** (no bot claim marker), no PR yet | **Yes** — do not start duplicate implementation; coordinate in the issue | No (no PR yet) | `/unclaim` does not clear marker-free assignments (§4); a maintainer clears the lock by removing the native GitHub assignee and updating `status:*` labels (removing `status:in-progress` and restoring `status:accepted` when ready) |
| **2. Draft without independent ownership** | No | No | Apply the inactivity checks in §2. Issue closure can proceed independently. |
| **3. Draft with an active claim or assignment** | Yes, through the independent lock only | No | Apply §2. The lock still follows §4. |
| **4. Ready-for-review open PR (`isDraft=false`) linking `closes/fixes/resolves #<n>`** | **Yes** — active delivery in flight; coordinate on the PR instead of opening duplicate work | **Yes** — enters formal review and merge gates | **Competing formal PR MUST be explicitly resolved**: after the winning PR merges (or the issue closes as not planned), a maintainer or component owner MUST thank the author, link the merged PR or decision, and close the superseded PR |

---

## 4. Claim Inactivity Window and Release Policy

`.github/workflows/issue-claim.yml` does **not** automatically expire claims on
a schedule. How an ownership lock is released depends on how it was created:

- **Marker-backed `/claim` lock**: released via `/unclaim` (or its alias
  `/unassign`) by the claimant or by a repository maintainer (`OWNER`, `MEMBER`,
  or `COLLABORATOR`). The workflow writes the `state=released` marker, removes
  `status:in-progress`, restores `status:accepted` when no other workflow
  status label remains, and attempts to remove the formal assignee.
- **Direct non-bot GitHub assignment (no bot claim marker)**: `/unclaim` is a
  no-op (`No active claim to release.` in `.github/scripts/issue-claim.js`) and
  removes neither the assignee nor `status:in-progress`. To hand off or clear
  such an issue, a maintainer MUST remove the native GitHub `assignee` and
  update labels directly (removing `status:in-progress` and restoring
  `status:accepted` when no other blocking `status:*` label remains).

Both follow the same community inactivity cadence:

- **7 days of inactivity (status check)**: If an active claim or assignment has
  no visible progress for 7 calendar days (no status update in the issue thread
  and no ready-for-review PR; an unchanged Draft PR does not count as a formal
  submission), a maintainer or coordination agent may post a polite check-in
  asking whether the owner is still working on the issue.
- **14 days of inactivity (release)**: If there is no response or visible
  progress after **14 calendar days** from the claim/assignment or last
  progress update (or **7 calendar days after a maintainer status check**,
  whichever is later), a maintainer may post a brief courtesy explanation and
  release the lock using the applicable path above (`/unclaim` for a
  marker-backed claim, or native unassignment plus status label cleanup for a
  marker-free direct assignment).
- **Keeping a claim active**: Owners who need more time only need to post a
  short progress update in the issue thread. Claimants who can no longer work
  on an issue should post `/unclaim` (or unassign themselves / ask a maintainer
  to unassign) promptly so others can pick it up.

---

## 5. Competing PRs and Issue Closure Hygiene

When a linked issue is resolved by a merged PR (`completed`) or closed without
code changes (`not_planned` / `status:declined` / `status:duplicate`):

1. **Superseded ready-for-review PRs (`isDraft=false`)**:
   - MUST be explicitly closed by a maintainer or component owner (or by the
     author).
   - Leave a clear, polite closing comment thanking the contributor and linking
     the merged PR or closure decision.
   - An open superseded **non-draft** PR linking a closed issue represents
     incomplete closure hygiene and MUST NOT be left dangling silently.
2. **Draft PRs** follow §2 independently. They never block issue closure or
   count as completed deliveries.

---

## 6. Unaddressed Review Feedback on a Ready PR

A ready-for-review PR (`isDraft=false`) whose review findings remain
unaddressed is **not** abandoned. This section defines the silence baseline,
the check-in cadence, and the takeover procedure.

It governs maintainers and coordination agents taking over another
contributor's pull request. The windows below set when takeover becomes
available; they are not a deadline for the author, who may resume, change, or
close the pull request at any time.

- **Silence baseline**: the later of the `submittedAt` of the review that
  requested changes or described concrete, actionable work for the current
  revision, and the author's last commit on the pull request branch. The pull
  request `updatedAt` is **not** a baseline: labels, bots, and maintainer
  comments change it. A qualifying author activity below restarts the window
  from that activity's timestamp.
- **Activity by the author that restarts the window**: pull request comments
  or review replies posted by the author, subject to the status-only reply
  limit below, and any new commit pushed by the author. Changing draft
  status neither pauses nor restarts this silence clock. Suspend reviews
  and takeover while the PR is a draft. Resume on Ready under §2 and
  stop on closure. A reply that explicitly
  states the author cannot continue and agrees to hand over is the exception:
  it moves the PR directly to the relay.
- **Status-only reply limit**: while review findings remain outstanding and
  the author has pushed no new commits, replies that only say the work is
  still planned or paused, without substantively addressing a finding, may
  restart the window at most **twice**. The third and subsequent such replies
  neither restart the window nor end a takeover already in progress. Count
  these replies from the PR history; a new author commit or resolution of all
  outstanding findings resets the count. Maintainer or bot activity and
  toggling Draft/Ready do not reset the count. Replies that substantively
  address a finding, such as explaining a disagreement or asking a concrete
  clarification, are not status-only replies.
- **7 calendar days (status check)**: a maintainer or coordination agent may
  post one status check that lists the outstanding findings, asks whether the
  author still plans to continue, explains the status-only reply limit, and
  states that, without author activity that restarts the window, the remaining
  work may be taken over from the 14th calendar day when the branch accepts
  maintainer writes, or continued in a relay pull request from the 28th calendar
  day when it does not. When the branch rejects writes, the same comment asks
  the author to enable **Allow edits from maintainers** (not available on
  organization-owned forks) or push the fixes themselves.
- **14 calendar days (takeover)**: from the same baseline, and when the branch
  accepts maintainer writes, a maintainer or coordination agent may take over
  the remaining work under the procedure below. All windows count calendar
  days, weekends included, and are **minimums** rather than deadlines: waiting
  longer is permitted.
- **28 calendar days (relay PR)**: when the branch rejects writes, the 14-day
  window neither closes the PR nor starts a replacement. After 28 calendar days
  from the baseline with no author activity that restarts the window, or once
  the author has explicitly agreed to hand over, the work may move to a relay
  pull request.
- **End of takeover**: author activity that restarts the window ends the
  takeover. Explicit agreement to hand over and status-only replies beyond
  the limit do not. Maintainers stop pushing to the branch; commits already
  pushed stay on it, and the author resumes from them or closes the PR. An
  unmerged replacement for a rejected approach is disposed of, and a merged one
  continues only as a follow-up increment.

A PR with no outstanding findings is out of scope and is approved and merged
rather than waited on.

Takeover depends on whether the approach is acceptable and whether the branch
accepts maintainer writes:

1. **Approach acceptable and the branch accepts maintainer writes** (a
   same-repository branch, or a fork with **Allow edits from maintainers**):
   the remaining findings are fixed on the author's branch.
   - Start from the reviewed head and add the review fixes as a separate
     commit. Existing commits on the author's branch MUST NOT be rewritten,
     squashed, or force-pushed, and the implementation approach MUST NOT change.
   - Push normally. Record the old head before pushing and the new head after.
   - CI remains the maintainer's responsibility once maintainer commits are
     pushed.
   - If the push is rejected because the author pushed new commits, the
     takeover ends under **End of takeover** and the branch returns to the
     author. Never force-push over the author's commits.
2. **Approach acceptable and the branch rejects writes**: no commits are
   pushed to the branch; the author is asked in the status check to enable
   **Allow edits from maintainers** (not available on organization-owned
   forks) or push the fixes themselves.
   - When the work moves to a relay pull request, the author's commits are kept
     as they are where possible; when they must be rewritten in the relay
     branch, the new commits credit the author with `Co-authored-by`. The
     original PR is closed with thanks and a link once the relay merges.
   - If author activity restarts the window before the relay merges, the
     author's PR takes precedence and the relay is closed.
3. **Approach rejected**: a human maintainer or an authorized human reviewer
   explicitly confirms the rejection in the PR. The PR is superseded under §5.
   The issue is implemented separately, and once the replacement merges or the
   issue closes as not planned, the original PR is closed with thanks and a
   link to the replacement.
4. **CI or conflicts only**: the mechanical actions in
   [maintainer assistance](../CONTRIBUTING.md#maintainer-assistance) apply
   without the takeover window. Behavior fixes follow items 1-3.

---

## 7. Standalone PRs (No Linked Issue)

When a PR does not link a tracking issue (for example, a proactive fix,
refactor, or `no-issue` documentation update):

- Drafts follow §2 even without a linked issue.
- As long as the PR remains **open** on GitHub (whether `isDraft=true` or
  `isDraft=false`), tracking systems and agents MUST NOT mark it as completed
  or cancelled. Resolution requires either merging or explicitly closing the PR
  on GitHub.
- Maintainers may close clearly abandoned standalone Ready PRs after pinging the
  author in the PR thread and allowing a reasonable response window (default:
  14 calendar days).

---

## 8. Mandatory Rules for AI Agents and Automation

AI agents operating on ANOLISA issues or PRs MUST enforce the rules above
consistently:

1. **Before claiming or implementing an issue**:
   - Check **all** authoritative lock signals in §1: the latest trusted
     `github-actions[bot]` claim marker (`<!-- anolisa-claim ... -->`),
     `status:in-progress`, direct non-bot `assignees`, and any open
     **non-draft** PR (`isDraft=false`) referencing the issue.
   - Do NOT start duplicate implementation when an active lock exists, unless
     the lock has been explicitly released (via `/unclaim` for a marker-backed
     claim, or native unassignment and status cleanup for a marker-free direct
     assignment) or a maintainer explicitly instructs otherwise.
   - Do NOT treat an unclaimed `Draft PR` (`isDraft=true`) as an exclusive lock
     blocking issue pickup.
2. **During code review**:
   - Check `isDraft` / `draft` before starting automated or agent-assisted
     reviews.
   - Allow draft collaboration and defer formal review until Ready. Apply
     §2 before recommending closure for inactivity.
3. **During issue closure and auditing**:
   - Preserve and inspect `isDraft` on every open PR linked to a closed issue.
   - Require explicit closure with a polite explanation for superseded
     **non-draft** PRs (`isDraft=false`).
   - Do NOT block issue closure or delivery verification solely because an
     unconverted `Draft PR` (`isDraft=true`) remains open.
4. **When review findings are unaddressed**:
   - Do NOT treat silence as abandonment, and do NOT start a replacement
     implementation before §6 permits it. Apply §6's status-only reply limit
     when deciding whether the window restarts or a takeover ends.
   - Push fix commits to another contributor's branch only within §6, and only
     when the branch accepts maintainer writes.
   - Never rewrite, squash, or force-push the author's existing commits on
     their branch. Rewriting commits in a relay branch follows §6. Never
     evaluate the person in public comments.
   - Take over unaddressed findings only when the review explicitly accepted
     the approach and the remaining findings are local, deterministic changes.
   - Declaring the approach rejected requires explicit confirmation by a human
     maintainer or an authorized human reviewer in the PR; an agent MUST NOT
     supersede a pull request on its own.
