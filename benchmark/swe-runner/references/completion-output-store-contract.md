# Instance completion output store contract

`complete_instance_run()` accepts an optional `output_store`. Store precedence
is resolved before finalization so validation cannot block cleanup or result
publication when the caller already owns persistence.

## Injected store

When `output_store` is not `None`, it is used as-is:

- `output_dir` is never resolved, expanded, or validated, even when blank,
  containing control characters, using an unavailable home directory, or
  pointing at a file or non-directory ancestor.
- The default `RunOutputStore` is not constructed and
  `resolve_directory_path()` is not called for `output_dir`.
- Finalization runs and cleans up prepared resources before the result is
  passed to `output_store.save_instance_result()`.

The injected object must provide a callable `save_instance_result` method. A
missing or non-callable method raises `TypeError` after finalization.

## Default store fallback

When `output_store` is omitted, `output_dir` is validated before finalization.
Invalid values raise `ValueError` without running cleanup callbacks or
constructing a store. A valid directory is passed to `RunOutputStore` and
receives the finalized result. Finalization failures become failed results that
are still persisted; if persistence raises, cleanup has already run and the
store exception propagates.
