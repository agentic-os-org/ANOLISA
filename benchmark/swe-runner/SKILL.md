# SWE-bench Runner Metadata Collectors

Metadata collectors run once per result and receive a read-only copy of the
agent metadata mapping. Register a collector through `AgentDescriptor` or the
legacy `register_metadata_collector()` API; registering the same collector
through both paths runs it once.

Collectors must return `CollectedMetadata`. A collector that mutates its input
or returns another type raises `TypeError` before result summaries or run
metadata are written.

# SWE-bench Runner Batch Progress

Batch progress renders each instance ID literally: Rich markup and emoji
shortcodes are not interpreted, and backslashes and control characters are
escaped as `\\`, `\xNN`, `\uNNNN`, or `\UXXXXXXXX` in the progress line and
`BATCH_PROGRESS` log entries. Other per-instance log lines (such as
`BATCH_WORKER_PICK` and `BATCH_SUBMIT`) still log the raw ID.

# SWE-bench Runner Cosh Launch Errors

`CoshAdapter.run()` classifies launch failures from `run_command()`:

- A missing or non-directory working directory raises `FileNotFoundError`
  with the working directory path, including `NotADirectoryError` from
  `subprocess` for `ENOTDIR` or `ERROR_DIRECTORY`.
- A missing or unusable `cosh` executable raises `AgentNotFoundError`.
- Diagnosis uses `os.path.isfile()` / `os.path.isdir()` and treats probe
  errors as absent, so `PermissionError` cannot replace the launch failure.
# SWE-bench Runner Logging Reconfiguration

`setup_logging()` detaches every root handler and closes only runner-owned
`_RunFileHandler` instances. Closing a previous runner handler suppresses
`OSError` and `ValueError` from a broken or already-closed stream so
reconfiguration still installs the new log handler and sets the requested
level. External host handlers remain detached without being closed.
