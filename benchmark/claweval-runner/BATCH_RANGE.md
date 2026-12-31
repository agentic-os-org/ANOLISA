# Batch range selectors

`scripts/run_task_compare.py --batch --range` selects tasks by their numeric
IDs in the ClawEval task directory.

## Accepted syntax

- `L-R` — inclusive numeric range, for example `1-10`.
- `L-R:STEP` — the same range with a step, for example `1-10:2`.

Both bounds must be positive integers (`L >= 1`), and the lower bound must not
exceed the upper bound.

## Validation

`_validate_range_selector()` in `run_task_compare.py` checks the syntax and is
called from `_validate_batch_selectors()` before any comparison subprocess is
spawned. Malformed values such as `0:abc`, `abc`, `5-3`, `0-10`, `1-10:0` or
`1-10:` are rejected with a `--range` `ValueError` instead of being forwarded
to `claw-eval batch`.

## Regression coverage

`tests/test_run_task_compare_range_validation.py` covers the documented forms,
the malformed inputs above, and the batch-selector entry point.
