# Log destination validation

`setup_logging(output_dir, verbose=False, suffix=None)` writes the run log to
`swe-runner.log` or `swe-runner.<suffix>.log` inside `output_dir`. The path is
resolved before the directory is created or any handler is opened.

## Accepted destinations

- The log directory may be missing; it is created after validation.
- An existing log file must be a regular file. It is truncated when the new
  handler opens it.
- Relative output directories and suffixes without path separators are
  resolved the same way as other runner paths. Control characters in the
  suffix are rejected by `log_filename()`.

## Rejected destinations

`setup_logging` raises `ValueError` when the log path is:

- a symbolic link, including a dangling link or a link to a regular file;
- a directory, FIFO, socket, or device node;
- a path that changes to a link or non-regular file between validation and
  open.

Rejection happens before the destination is truncated or opened for writing.
Opening a FIFO does not block, and a symlink target keeps its contents.

## Handler replacement

The runner tags its handler with `_RunFileHandler`. A successful setup opens
the new handler first, then removes the root logger's existing handlers and
closes only the runner-owned ones. A failed setup leaves the previous root
handlers installed, so callers can report the configuration error.

## Preflight

Use `log_filename(suffix)` when checking or reporting the log path so
preflight diagnostics and `setup_logging()` agree on the filename.
