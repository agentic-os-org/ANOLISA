# collect_metrics.py output targets

`collect_metrics.py` validates its output options before it starts sampling or
waits for the agent-load barrier.

## Rules

| Option | Accepted | Rejected |
| --- | --- | --- |
| `--output` | Path to a file whose parent directory already exists | An existing directory, or a path whose parent directory does not exist (the collector never creates it) |
| `--safety-output` | Path to a file; missing parent directories are still created later by `write_json` | An existing directory |

## Ordering

Both checks run after the numeric option checks and before the `/proc/<pid>`
probe, so a rejected target exits with a readable message and no samples are
taken. The three rejections are:

- `--output must be a file path, not a directory: <path>`
- `--safety-output must be a file path, not a directory: <path>`
- `--output parent directory does not exist: <parent>` (the parent path, not the
  full target)

## Regression tests

The cases live in `src/agentsight/scripts/benchmark/tests/test_collector_arguments.py`,
next to the existing `--interval` / `--duration` rejections: they assert those
messages, confirm that a `--safety-output` path with a missing parent is still
accepted, and the `--output` directory case stubs `sample` so a validation
skip would fail the test.
