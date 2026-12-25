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

`analyze.py` summary output built from `batch_results.json`
(`report.json`, `summary.txt`, `summary.csv`) is outside this change and
still passes `task_name`/`difficulty` through unchanged.

List metadata keeps its existing rules: `scoring_components` is preserved when
it is a list, and `primary_dimensions` keeps only non-blank string entries.

# ClawEval per-turn token audit

`scripts/compare_session_trace_tokens.py --per-turn` compares each assistant
turn's input/output counts between the active OpenClaw session branch and its
converted trace. Dated dialogue follows the converter's timestamp order;
undated dialogue keeps file order. The console and CSV (`per_turn_*` columns)
report the number of differing turns, the first differing position, and both
sets of counts without exposing message content. Missing or incomplete usage
evidence is reported as `insufficient_evidence`, not as a measured difference;
the default totals report and exit codes are unchanged.
