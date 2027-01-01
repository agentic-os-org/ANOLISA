# ClawEval trace events

`ce_runner.session_trace_converter` writes one trial's session as UTF-8 JSONL
(`<trace_dir>/<stem>.jsonl`). Grading opens the trace twice:

1. `pipeline._grading_source()` binds the file identity (`st_dev`, `st_ino`) and
   the `trace_id` declared by the first record, through
   `ce_runner.trace_json.read_trace_header()`.
2. `pipeline._read_grading_scores()` replays the event stream and keeps the last
   usable `grading_result`. It decodes the JSONL itself so the function can be
   AST-extracted and run on its own, and it strips the same per-line BOM.

Both readers therefore accept the same BOM-prefixed records.

## Record contract

| Record | Required fields | Why it matters |
| --- | --- | --- |
| `trace_start` | `trace_id` | Must be the first parseable record; it anchors every later `trace_id` check. |
| `trace_end` | `trace_id`, `input_tokens`, `output_tokens` | Terminal usage counts; must be non-negative integers. |
| `grading_result` | `trace_id`, `grading_attempt_id`, `passed`, `task_score`, `scores` | `passed` may be a bool or a legacy `0`/`1` flag; a non-finite `task_score` invalidates the whole result. |

## Input tolerance

- A UTF-8 BOM (`EF BB BF`) in front of a JSON record is ignored, on the first
  line or any later one. PowerShell 5 `Set-Content -Encoding UTF8` and some
  editors add one when a trace is edited or re-saved by hand. A BOM-only line
  is not blank, so a leading BOM-only line gives `read_trace_header()` no trace
  identity (`_read_grading_scores()` skips it).
- Blank lines are skipped.
- Non-standard JSON constants (`NaN`, `Infinity`, `-Infinity`) are not valid
  JSON and are rejected by `parse_trace_event()`, `decode_event()` and
  `decode_session_event()`: a trace line that uses one is treated as malformed
  (no trace identity for a header, skipped or rejected as invalid history for a
  later record) instead of yielding a non-finite number.
- `_read_grading_scores()` skips a line that is not valid UTF-8, is not valid
  JSON, or decodes to something other than a JSON object, so later `trace_end`
  and `grading_result` records remain reachable.
- `read_trace_header()` requires the first non-blank line to be a valid UTF-8
  `trace_start` JSON object; an invalid UTF-8 or otherwise malformed first
  non-blank line yields no trace identity.
- A header that is missing, malformed, or not `trace_start` leaves the trial
  unanchored: `_grading_source()` reports no `trace_id`, so
  `_read_grading_scores()` is called without an expected trace id and skips
  trace-id filtering. When `expected_trace_id` is set (an identity was
  established) and the first parseable record is not `trace_start`,
  `_read_grading_scores()` returns zero scores with
  `grading_result_seen=False`.

## Failure modes surfaced to the caller

| Situation | Result |
| --- | --- |
| `trace_id` mismatch or `grading_attempt_id` mismatch | All-zero scores, `grading_result_seen=False`; `phase_grade()` reports `grader_result_unavailable` (grader exit 0) or `grader_rc_<rc>`. |
| Grader exited with a conflict code (`EX_TEMPFAIL`, 75) | All-zero scores with `error: grader_rc_75`. |
| Grader failed (`rc != 0`) and the trace file identity is unchanged | A leftover grade in that same file is ignored; only a rewritten file (new `st_dev`/`st_ino`) can supply a grade. |
| Grader timed out (`subprocess.TimeoutExpired`) | Keeps `grader_<stem>.err.log` with a timeout diagnostic line; returns all-zero scores with `passed: False` and `error: grader_timeout_after_<N>s`, preserving `trace_end` token counts only when the original trace file identity is unchanged (ignoring any pre-grade `grading_result`). |
| Trace replaced mid-grade (`st_dev`/`st_ino` changed) | The new file is read against the expected trace id and grading attempt id. |

## Batch score validation

`_read_grading_scores()` accepts any finite `task_score` so trace replay can
inspect raw events. Batch resume rejects recorded `task_score` values outside
0..1 before pending trials, and `batch_resume.aggregate_trials()` rejects valid
trial scores outside that range before reports are published. Single-trial
dimension scores use the same 0..1 range on resume.
