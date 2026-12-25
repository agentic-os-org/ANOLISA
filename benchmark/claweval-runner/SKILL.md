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
