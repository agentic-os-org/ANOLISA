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

The [Ready PR workflow](workflows/pr-ready.yml) runs only in
`agentic-os-org/ANOLISA` using the policy script from upstream `main`. It never
runs code from the PR. The [lifecycle specification](../specs/issue-claim-and-pr-lifecycle.md#draft-revision-window)
defines the cumulative revision allowance. New and reopened drafts are
handled immediately in apply mode. The scheduled scan handles revisions.
Drafts skip formal review. Promotion to Ready runs labeling on `main`
without repeating the new PR announcement. Other CI can still run.

### Rollout

1. Leave the independent repository variable `PR_READY_MODE` at its default
   `shadow`. Without a start time the workflow only previews the backlog.
   To simulate enforcement, set `PR_READY_SINCE` to a UTC timestamp in
   `YYYY-MM-DDTHH:mm:ssZ` format and run `scan` in shadow mode. Inspect the
   per-PR classifications in the logs.
2. After approval, announce an activation time, set `PR_READY_SINCE` to
   that time and set `PR_READY_MODE=apply`. No writes occur before that
   time. Missing or invalid dates block enforcement. Keep the activation
   timestamp fixed across pauses and retries. Never backdate it to a
   shadow trial.
3. To pause writes, set `PR_READY_MODE=shadow` and cancel any queued or
   active runs. Time in revision drafts still accrues. Inspect a shadow
   scan before resuming. Disabling this workflow leaves triage and claims
   unchanged.

### Transition for existing drafts

Maintainers with Actions write access use **Actions → Automation / Ready PRs →
Run workflow** on `main`. Merging the policy does not sweep the backlog.

1. Run `preview` (default). Save the open draft numbers and run URL. Record
   the total number of open PRs, including Ready PRs, for comparison.
2. Run `notify` with one reviewed batch of up to 25 comma-separated numbers.
   Each eligible legacy draft receives one notice. Authors can mark completed
   work Ready. Record each batch and run URL for follow-up. Manual batches
   run serially with [up to 100 pending runs](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).
   Check each run for completion before starting the cleanup phase.
3. After 72 hours, run `close` with the same batch. Each PR must still be an
   open draft with a first-line `<!-- anolisa-ready-pr:transition -->` notice
   from `github-actions[bot]` at least 72 hours old. Missing or recent notices
   are skipped. Review the log and repeat for remaining batches.
4. On failure, fix the cause and rerun the batch. Already closed PRs are
   skipped. The final state check and GitHub close call are separate. If a
   Ready PR was closed during that interval, verify its state and reopen it
   as Ready. Disable **Automation / Ready PRs** to stop new runs and cancel
   in-flight runs. Disabling the workflow does not reopen closed PRs.

### Find drafts missed by automation

GitHub can [suppress follow-up events](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
from `GITHUB_TOKEN`. Every four hours the workflow scans open drafts updated
since activation. It reads the GitHub timeline, including all conversion,
Ready, close and reopen events. It sends one reminder at 120 cumulative
hours and explains and closes remaining revision drafts at 168 hours.
A scan also detects missed new and reopened drafts. A failed PR lookup is
reported at the end of the scan so later PRs can still be processed.

Use `preview` after a migration or outage to list every open draft. Compare
the numbers with saved batches. Run `scan` in shadow mode to inspect current
policy decisions. In apply mode `scan` can write across all eligible PRs.
Only `notify` and `close` act on pre-activation drafts, and both ignore PRs
that have since returned to Ready and started a revision window. Check the
timeline for failed or inconsistent records before retrying. Repeat
`preview` and compare actual closures, promotions and total open PRs.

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
