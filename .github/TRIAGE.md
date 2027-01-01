# Issue triage and community claiming

ANOLISA separates routing, triage, implementation ownership, and code review.

## Roles

- **Component label** answers where the issue belongs.
- **Triager** gives the first maintainer response and decides the next status.
- **Claimant** is the person actively working on an accepted community task.
- **Code owner** reviews the resulting pull request.

A new issue passes through the ANOLISA Issue Router before a parameterized
GitHub Actions workflow applies the validated result. Assignees represent people
actively implementing the work, not notification targets.

## Status labels

| Label | Meaning |
|---|---|
| `status:needs-triage` | Awaiting the first maintainer decision |
| `status:needs-info` | The reporter needs to add focused information |
| `status:accepted` | In scope and ready for implementation |
| `status:in-progress` | Someone has claimed the work |
| `status:blocked` | Waiting on another decision or dependency |
| `status:duplicate` | Tracked by another issue |
| `status:declined` | Not planned or outside the current scope |

Only one `status:*` label should describe the current workflow state.

## New issue flow

1. The Issue Form may supply a component hint. It is authoritative only for a
   structured report whose author passes the private fast-path policy.
2. The external dispatcher discovers the issue, uses the structured fast path
   when eligible, or requests a component classification with a public summary
   and evidence.
3. The dispatcher invokes `Issue Router` through `workflow_dispatch`.
4. The workflow validates the component against `.github/components.json` and
   preserves any conflicting component label already applied by a maintainer.
5. Decisions below the configured confidence threshold remain non-mutating.
6. An accepted decision adds `component:*`, mentions the component owners,
   posts the public summary, and sends the configured notification.

The workflow does not infer a component from the Issue Form or title, and it
does not rewrite issue titles. It assigns component owners only when the issue
author is authorized by the externally managed `ISSUE_TRIAGE_POLICY` secret;
all other issues remain unassigned until someone claims the work. The secret is
a JSON object whose optional `auto_assign_authors` field is an array of GitHub
logins. An absent secret safely disables automatic assignment.

Only a first-line decision marker authored by `github-actions[bot]` is trusted
for idempotency. Router summary and evidence text is HTML-escaped before
publication so it cannot create workflow markers. Owner notification has a
separate marker on the trusted triage comment: a failed notification remains
pending and is retried by rerunning the workflow. If delivery succeeds but
recording the marker fails, a rerun may deliver a duplicate rather than lose the
notification. HTTP success alone is not treated as delivery: the DingTalk
response must also contain `errcode: 0` before the notification is recorded.
The notification uses a fixed Issue link and displays the GitHub-provided title
separately with Markdown metacharacters escaped.

## Claiming community work

An issue can be claimed when it has at least one of:

- `status:accepted`
- `status:ready` (legacy compatibility)
- `good first issue`
- `help wanted`
- `action:helpwanted` (legacy compatibility)

A fresh claim is rejected when any `status:*` label other than
`status:accepted` or the legacy `status:ready` is present, even if a claimable
label remains on the issue. A maintainer must first move the issue back to a
ready state. Claiming removes the ready-state label before adding
`status:in-progress`.

Commands must be the first and only text on the comment line:

```text
/claim
/unclaim
```

`/assign` and `/unassign` are accepted aliases.

The workflow records ownership in a bot marker and `status:in-progress`, then
tries to make the claimant the formal assignee. GitHub only permits some users
to become formal assignees, so the bot marker remains authoritative when an
external contributor cannot be assigned through the API.

Claim and release markers are accepted only as the first line of a comment from
`github-actions[bot]`. The workflow writes the authoritative marker before
changing labels or assignees. Rerunning an interrupted command reconciles the
remaining mutable state without creating another marker. During reconciliation,
an existing `status:in-progress` is allowed only for the marker owner.

A claimant should release the issue with `/unclaim` when they can no longer
work on it. The claim workflow does not automatically expire claims on a
schedule; maintainers apply a manual inactivity cadence:

- **7 days without visible progress** (no issue update and no ready-for-review
  PR; an unchanged Draft PR does not count as a formal submission): a
  maintainer may post a polite check-in asking whether the claimant is still
  working on the issue.
- **14 days without visible progress** (or **7 days after a maintainer
  check-in**, whichever is later): a maintainer may release the abandoned claim
  by posting `/unclaim` with a brief courtesy note.

A release restores `status:accepted` only when no other workflow status remains;
otherwise it preserves that status and reports that the issue is unavailable.
`/unclaim` only releases marker-backed claims; for a directly assigned issue
with no bot claim marker, a maintainer must remove the native GitHub assignee
and update `status:*` labels directly.

## Draft PRs, competing PRs, and issue closure

Drafts are open to everyone. Apply component labels on opening. Send the
DingTalk announcement only on opening as Ready or first promotion of an
original draft. Formal review waits for Ready. Independent CI still runs.
GitHub enforces the applicable combined open PR limit. Follow the
[draft inactivity policy](../specs/issue-claim-and-pr-lifecycle.md#draft-inactivity).

### Rollout

The [Draft PR workflow](workflows/pr-ready.yml) runs only on upstream
`main` every four hours. Manual **Run workflow** always previews and leaves
the scheduled snapshot unchanged. Keep `PR_READY_MODE` at its independent
default `shadow` while reviewing the logs. After approval and a public
rollout notice, set it to `apply` to enable reminders and closures on
scheduled runs. The scan performs at most 25 writes per run. A closure
normally takes two writes, one explanation and one state change. If posting
the explanation fails, the draft stays open. Retries reuse the explanation
for that reminder. GitHub may delay scheduled runs.

Use the shadow log's eligible count as a point-in-time estimate. Scheduled
shadow runs persist simulated reminder times per inactivity period. The same
draft may appear in several estimates. Manual previews never save state.
Live closure always requires a matching reminder posted by the bot.

### Transition for existing drafts

Start untracked drafts at first observation. Every draft must receive its
own reminder after seven idle days. Check again before closing at 14 days
of inactivity and at least seven days after the reminder. Both deadlines
apply, even after a missed run. A progress change invalidates the reminder.
If a draft would close, check the first post-reminder change request from
a different human with write, maintain or admin access. Keep the draft
open through seven days from submission. Save the first qualifying review
time for that notice so repeated reviews cannot extend it. A failed review
or permission lookup leaves the draft open and flags the run.

The scan records the head SHA, normalized patch digest, progress timestamps
and consumed author updates in a `draft-progress` artifact. It restores only
snapshots from this upstream workflow's scheduled runs on `main`. Keep
records when the PR leaves Draft or closes. When there is no retained
snapshot, the first scan gives the draft a fresh observation period.
Only metadata and digests are stored. No PR code runs in this workflow.

### Find drafts missed by automation

Check failed PR numbers and fix API or permission errors before retrying.
Missing or incomplete file lists, including the API's 3,000-file boundary,
require manual review. Inspect the PR diff and discussion for progress
outside the patch. A different maintainer can post a new comment beginning
with `/draft-progress` and a reason or evidence link. The scan recognizes
human OWNER, MEMBER and COLLABORATOR comments, applying the same association
check as claim handling. Review disputed or trivial activity manually.

If a Ready transition races a closure, verify the timeline and reopen the
PR. To pause, switch to `shadow` and cancel active and queued runs. Time
continues during observation. Check pending decisions in a manual preview
before resuming. Disable **Automation / Draft PRs** to stop scheduled scans.

### Issue closure

Draft closure never changes assignments or claims. Close superseded Ready PRs
with thanks and a link to the merged PR or decision. A draft never blocks issue
closure.

For the full ownership-signal precedence, lifecycle matrix, standalone PR
handling, and AI agent rules, see
[`specs/issue-claim-and-pr-lifecycle.md`](../specs/issue-claim-and-pr-lifecycle.md).

## Automation mode

The repository variable `COMMUNITY_AUTOMATION_MODE` controls triage and claim workflows independently of `PR_READY_MODE`.

- `apply` permits validated triage labels, comments, notifications, allowlisted
  reporter assignments and claimant assignments.
- `shadow` writes only Action logs and summaries.

Any other value is rejected without changing the issue. This fail-closed
behavior prevents a misspelled incident-response setting from enabling writes.

`Issue Router` also accepts an `apply` input. Set it to `false` for a single
dry run even when the repository mode is `apply`. The default repository mode
is `apply`; set it to `shadow` for incident response or a non-mutating trial.
