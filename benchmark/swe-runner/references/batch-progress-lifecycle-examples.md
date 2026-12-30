# Batch progress lifecycle examples

These examples summarize expected behavior for common reporter sequences.

## Normal batch

```python
with RichBatchProgress(2) as reporter:
    reporter.record_completion(first_result, workers=2)
    reporter.record_completion(second_result, workers=2)
```

The description shows `[1/2]` then `[2/2]`, advances the task twice, and logs
one completion record per result. After the context exits, another completion
attempt raises a runtime error.

## Invalid total values

- `RichBatchProgress(-1)` raises a value error.
- `RichBatchProgress(True)` raises a type error.
- `RichBatchProgress("2")` raises a type error.
- `RichBatchProgress(0)` is valid when no completion is recorded.

## Invalid durations

- A result with NaN, infinity, or a negative duration displays `(0.0s)`.
- A normal duration such as `2.34` displays `(2.3s)`.
- Log output uses two decimal places for the normalized duration.

## Reusing a reporter

After one context exits, the same reporter may be entered again. The second
context adds a new progress task. Entering the same reporter twice while the
first context is still active raises a runtime error instead of creating an
orphaned task.

If the underlying progress exit raises, the reporter still clears its active
task ID before propagating the error, so a later completion call fails with the
not-started error rather than updating a stopped progress object.
