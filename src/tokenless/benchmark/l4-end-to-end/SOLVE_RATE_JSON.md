# Solve-rate JSON document safety

`analyze_solve_rate.py` reads `selection.json`, `run_metadata.json`,
`preds.json`, and evaluation reports. Documents that are unreadable, malformed,
deeply nested (`RecursionError`), contain oversized integer literals
(`ValueError`), or have an unusable shape are handled like invalid JSON:

- `selected_tasks()` prints a warning naming the document on stderr and
  continues to the next candidate file, so a damaged `selection.json` falls
  back to `run/run_metadata.json`.
- `submitted_task_ids()` prints a warning naming `preds.json` on stderr and
  returns `None`. Valid entries in a mixed prediction list are still counted.
- `load_reports()` warns and skips an unreadable or non-object report
  when inspecting unverified legacy data. If the run ID and prediction
  digest match the completion marker, the analyzer stops and names the
  damaged report so it cannot replace an existing score.
- `unscored_cells()` rejects an invalid `preds.json` with
  `invalid predictions document: <path>` and exits non-zero.

See the evidence contract in [README.md](README.md).
