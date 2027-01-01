# Direct pair priority examples

## Rule

A complete same-stem session/trace pair that is explicitly mapped to a trial
owns that `(task_id, trial)` claim. A worker retry mapped to the same trial
stays unmatched instead of producing a second certified row.

## Examples

- Direct `sessions/T001_native.session.jsonl` + `T001_native.jsonl` mapped to
  `T001` trial 1, plus worker `sessions/T001_t1_saved.session.jsonl` +
  `T001_converted.jsonl` mapped to the same trial: the direct pair is `ok` and
  the worker files remain `missing_session` / `missing_trace`.
- Direct pair mapped to trial 1 and worker pair mapped to trial 2: both pairs
  are audited independently.
- Worker pair with no direct map entry for its trial: the worker recovery still
  joins the session and trace.
- Direct map entry with an invalid or missing trial: it does not claim a trial
  and does not block a valid worker mapping.

## Boundary

Direct priority applies only when both references identify the same complete
pair. A mapping that combines files from two different complete pairs does not
claim either trial and keeps the existing unmatched diagnostics.

Malformed or conflicting mappings stay visible as unmatched files rather than
being silently certified. See `tests/test_audit_direct_pair_priority.py` for
priority regressions.
