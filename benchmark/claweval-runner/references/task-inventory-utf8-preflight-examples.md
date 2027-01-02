# Task inventory UTF-8 preflight examples

Use a scratch task root with two directories. `T001` is normal UTF-8; the
second directory's bytes decode to lone surrogates, so it cannot be emitted.

## Rejected machine selection

Running names output without a filter fails before printing anything:

```text
python scripts/list_tasks.py --tasks-dir ROOT --format names
status: 2 (stdout empty)
stderr: ... cannot represent task directory 'T002_\udcd6\udcd0' as UTF-8
        (surrogates not allowed); rename the directory or exclude it with
        --prefix, --difficulty, or --tag
```

Running JSON output for the same selection also fails with status 2, empty
standard output, and the same directory diagnostic. The earlier `T001` entry is
not emitted as a partial JSON array.
## Excluding the unrepresentable directory

A filter that does not select the bad directory still works:

```text
python scripts/list_tasks.py --tasks-dir ROOT --prefix T --format names
status: 0
stdout: T001
```

The same applies to `--difficulty` and `--tag` when they exclude the bad task.
If a filter selects it, preflight fails with empty output regardless of order.

## Selector diagnostics and grouped fallback

A valid UTF-8 name that batch cannot read, such as ` T002` or `T001\tpart`,
still exits with status 2 and a `--tasks-file` diagnostic. When a selected list
contains both an unrepresentable name and a batch-invalid name, the UTF-8
preflight diagnostic is reported first.

Grouped output remains available for a surrogate-escaped directory name with no
explicit `task_id`; it is printed with backslash replacement instead of aborting.
