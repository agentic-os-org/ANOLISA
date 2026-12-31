# ce-runner MCP server names

`ce_runner.mcp_names` derives the per-task MCP server keys shared by tool
injection and offline trace replay.

- Task IDs made only of `[A-Za-z0-9_-]` keep the readable
  `ce-mock-<task_id>` / `ce-sb-<task_id>` form when the key fits in 30
  characters.
- Task IDs whose `ce-mock-<task_id>` / `ce-sb-<task_id>` key would exceed
  30 characters, or that contain any character outside `[A-Za-z0-9_-]`, use
  the MD5 hash fallback. openclaw's `sanitizeServerName` rewrites other
  characters to `-` and truncates keys past 30 characters, so a raw key
  would not match the gateway's tool names and `tools.deny` wildcards would
  miss other tasks' tools.
- `_native_mcp_status` still accepts the legacy full `ce-mock-<task_id>` /
  `ce-sb-<task_id>` names recorded in older traces.

# ClawEval session transcript selection

The runner matches a session ID to a transcript created or updated during
the request. OpenClaw can store that transcript under a custom `sessionFile`
or topic filename, so a changed transcript is also matched by its session
header ID, not only by `<sessionId>.jsonl`.

- A changed `<sessionId>.jsonl` is preferred when its header is absent or
  matches the ID.
- When `sessions.json` is readable, a direct filename whose header names
  another session is rejected.
- If `sessions.json` gains or updates an entry during the request for a
  session whose transcript is missing or has a contradicting header, the
  trial reports `session_file_missing` instead of falling back to the newest
  changed file. An unchanged pre-request index entry is stale evidence and
  does not hide a single new valid custom transcript. A single changed
  headerless legacy transcript is still used when the indexed transcript is
  missing or unchanged.
- Without a usable fresh `sessions.json` entry, a single changed transcript
  is used (matching header, legacy headerless, or gateway-generated ID).
  Conflicting changed transcripts are not graded; the trial reports
  `session_file_missing` and can be retried.

# ClawEval CLI task metadata errors

`scripts/analyze.py` reports malformed task metadata that prevents loading a
selected task YAML (invalid YAML syntax, duplicate keys, or invalid UTF-8) as
a single diagnostic and exits with status 1 instead of an uncaught traceback.
`scripts/prompt_task.py` handles those parse errors plus a non-mapping root or
a missing/blank `task_id` the same way. Validation happens before any trial
report is written or any gateway request is made.

# ClawEval report evidence

Standalone report commands (`scripts/analyze.py` and
`scripts/generate_trial_reports.py`) project task metadata through
`scripts/report_evidence.py`.

Per-trial reports project `task_name` and `judge_rubric` as strings; the
shared `project_task()` projection also normalizes `category` and
`difficulty` for callers that emit them. A `task.yaml` value that is null, a
number, a boolean, a list, or a mapping is treated as absent text (`""`)
instead of leaking into per-trial reports or crashing `analyze.py` when it
slices `judge_rubric`.

New and resumed batches write `task_name` and `difficulty` as strings in
`batch_results.json`. Missing or non-string values, including YAML dates,
become `""`. The `analyze.py` summaries (`report.json`, `summary.txt`,
`summary.csv`) pass through the values already stored in that file. In CSV
exports, text cells that begin with `=`, `+`, `-`, `@`, tab or carriage return
(including after leading whitespace) get a leading apostrophe so spreadsheet
apps do not run task or trace text as formulas; numeric cells stay numeric.

When cleanup stops a sandbox container, `runner.stop_container()` returns
`False` if Docker fails to stop it. `scripts/prompt_task.py`, sandbox teardown,
and `ToolInjector.cleanup_parallel()` treat an explicit `False` as a failed
stop: `prompt_task.py` logs `[warn] stop_container: failed to stop container`
instead of `Container: stopped`, and the teardown and parallel cleanup paths
log warnings and continue the remaining cleanup steps. `True` and `None` keep
their existing behavior. See `references/container-cleanup-stop-result.md`.

List metadata keeps its existing rules: `scoring_components` is preserved when
it is a list, and `primary_dimensions` keeps only non-blank string entries.

# ClawEval model credentials

Keep API keys, base URLs and model IDs on one line. A copied Unicode line
separator (U+2028) or paragraph separator (U+2029) can look like padding.
The shared validator rejects either character even at the ends of a field.
For example, a separator alone in `JUDGE_BASE_URL` stops the vision check
before it can send a request to the default endpoint.

See the [credential validation contract](references/credential-validation-contract.md)
for blank values, diagnostics and recovery steps.

# ClawEval MCPorter raw receipts

MCPorter `--output raw` and JSON receipts are decoded after trimming Node
edge diagnostics. `mcporter_output.py` accepts backtick template literals
when a text block contains both quote characters, including escaped
backticks and dollar signs plus CR/CRLF continuations, while unescaped
`${` interpolation stays ambiguous. Edge warnings include generic
`(node:N) Warning:` lines and `--trace-<kind>` hint lines, so failed web
calls, missing records and raw 4xx/5xx bridge receipts keep their bridge
status instead of HTTP 200.

# ClawEval batch score and wall-time validation

Resumed `task_score` values and aggregated valid-trial scores must be finite
numbers between 0 and 1; single-trial dimension scores use the same range.
Resume stops before pending work on an out-of-range recorded score, and batch
aggregation rejects an out-of-range fresh score before publishing reports.
Retained wall-time totals and final summary totals must stay finite: an
overflowing retained total stops resume, and summary publication rejects a
non-finite total instead of writing `Infinity`.
