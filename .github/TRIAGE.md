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

All upstream PRs must be ready for review. The [Ready PR workflow](workflows/pr-ready.yml)
runs only in `agentic-os-org/ANOLISA`. It uses the policy script from upstream
`main` and never runs contributor code. On receiving an `opened`, `reopened`
or `converted_to_draft` event, it explains and closes open drafts. Formal
reviewers skip drafts. The PR Opened workflow labels and announces Ready submissions to `main`,
including drafts promoted during migration. Independent CI can still run.

### Transition for existing drafts

Maintainers with Actions write access use **Actions → Automation / Ready PRs →
Run workflow** on `main`. Merging the policy does not sweep the backlog.

1. Run `preview` (default). Save the open draft numbers and run URL. Record
   the total number of open PRs, including Ready PRs, for comparison.
2. Run `notify` with one reviewed batch of up to 25 comma-separated numbers.
   Each open draft receives one transition notice. Authors can mark completed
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

When an upstream workflow uses `GITHUB_TOKEN` to convert a PR to Draft,
[GitHub suppresses the follow-up workflow](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow).
Run `preview` after migration, after an automated draft conversion and when
resuming enforcement after an outage or shadow mode. Check each remaining
draft against the saved batches, its timeline and the workflow logs.

- For a draft dating from before adoption or an uncertain transition date, use `notify` for
  missing notices. Wait at least 72 hours from each notice before running
  `close`. Reuse a valid notice if a batch was canceled or skipped.
- For a confirmed post-adoption draft missed by the event workflow, check
  that enforcement is in `apply` mode. Explain the policy, link the
  [contribution guide](../CONTRIBUTING.md#draft-prs-and-claiming) and recheck
  that the PR is open and still a draft immediately before closing it manually.
- Run `preview` again. Record actual closures, promotions to Ready and the
  new total of all open PRs separately. A promotion leaves the PR open.

### Issue closure

Draft closure never changes assignments or claims. Close superseded Ready PRs
with thanks and a link to the merged PR or decision. A draft never blocks issue
closure.

For the full ownership-signal precedence, lifecycle matrix, standalone PR
handling, and AI agent rules, see
[`specs/issue-claim-and-pr-lifecycle.md`](../specs/issue-claim-and-pr-lifecycle.md).

## Automation mode

The repository variable `COMMUNITY_AUTOMATION_MODE` controls the triage, claim
and Ready PR workflows:

- `apply` permits validated triage labels, comments, notifications, allowlisted
  reporter assignments, claimant assignments and draft PR enforcement.
- `shadow` writes only Action logs and summaries.

Any other value is rejected without changing the issue. This fail-closed
behavior prevents a misspelled incident-response setting from enabling writes.

`Issue Router` also accepts an `apply` input. Set it to `false` for a single
dry run even when the repository mode is `apply`. The default repository mode
is `apply`; set it to `shadow` for incident response or a non-mutating trial.
