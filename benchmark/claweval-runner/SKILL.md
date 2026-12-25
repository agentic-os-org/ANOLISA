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
