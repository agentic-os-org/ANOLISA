# ANOLISA Review Response Guide (Author Side)

> Author-side workflow for triaging and replying to PR review findings, routed
> from [`AGENTS.md`](../AGENTS.md) §14.
> For reviewer-side methodology (deeper self-review checklists beyond CI gates),
> see [`independent-review-guide.md`](independent-review-guide.md).

## 1. Triage Before Acting

AI reviewers (`qoderai`, `qoder`) generate findings automatically. Before fixing:

1. **Verify the claim**: Read the actual code at the cited line. AI reviewers hallucinate — they may reference wrong line numbers, misread logic, or flag non-issues.
2. **Assess severity**: Only P0 (security) and P1 (correctness) warrant immediate code changes. P2 (style/docs) can be batched. P3+ can be deferred.
3. **Check if pre-existing**: If the issue existed before this PR, it needs `Fixes:` attribution to the original commit. If it is a design limitation (not a bug), reply with rationale rather than patching.

## 2. Response Format

When replying to review findings:

- **Fixed**: State what was done and which commit it landed in.
- **Deferred**: Explain why it is out of scope for this PR and what the plan is.
- **Not a real issue**: Explain why the finding is incorrect or not applicable. Cite specific code/design rationale.

Never blindly accept and fix every AI finding. Some are false positives, and some are architectural suggestions that require design discussion.

## 3. Inline Reply Discipline

- Every inline review comment MUST receive exactly one thread reply via `in_reply_to`.
- Reply at the same time as the code fix push — never push silently.
- For stale comments resolved by a newer revision: reply `"Resolved in latest revision"` (one sentence).
- Never duplicate replies on already-answered threads.
- Before replying, query the API to identify which comments lack a response — avoid both omissions and repetition.

## 4. Common False Positive Patterns

- `"X is not tested"` when X has a default impl that returns `Err` (intentional no-op).
- `"Missing error handling"` when the `?` operator already propagates.
- `"Config field unused"` when it is reserved for a future phase.
- `"Version mismatch"` referencing stale file contents from a previous push.

## 5. When You Cannot Continue

Review findings do not create an obligation to finish the PR. If you are
unwilling or unable to continue:

- A short comment saying the work is paused may restart the response window
  at most twice without a new commit while review findings remain unresolved;
  no explanation or new date is needed. Further status-only replies neither
  restart the window nor end an ongoing takeover. Substantive review replies
  are not subject to this limit; counting and reset rules are in the linked
  lifecycle specification.
- Return to Draft for revisions. Formal review pauses until Ready.
  [Draft inactivity](issue-claim-and-pr-lifecycle.md#draft-inactivity) and
  the separate response clock continue across state changes.
- Closing the PR yourself is an acceptable answer at any time; maintainers do
  not treat it as a rejection of your work.

If no activity restarts the window, maintainers may continue by pushing fix
commits to your branch when **Allow edits from maintainers** is enabled, and
you can withdraw that permission at any time. When the branch cannot accept
maintainer edits, the remaining work may continue in a relay PR that keeps
your commits and credits you. If you say you cannot continue and agree to hand
over, the relay starts without waiting for the window. The full takeover rules
are in
[`issue-claim-and-pr-lifecycle.md` §6](issue-claim-and-pr-lifecycle.md#6-unaddressed-review-feedback-on-a-ready-pr).
