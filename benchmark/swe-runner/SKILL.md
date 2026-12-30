# SWE-bench Runner Metadata Collectors

Metadata collectors run once per result and receive a read-only copy of the
agent metadata mapping. Register a collector through `AgentDescriptor` or the
legacy `register_metadata_collector()` API; registering the same collector
through both paths runs it once.

Collectors must return `CollectedMetadata`. A collector that mutates its input
or returns another type raises `TypeError` before result summaries or run
metadata are written.

`run_metadata.json` keeps all 13 `RUN_METADATA_CORE_KEYS` (`started_at_ns`,
`ended_at_ns`, `started_at`, `ended_at`, `agent_name`, `agent_names`,
`workers`, `instance_ids`, `instance_count`, `attempt_count`, `succeeded`,
`failed`, `run_count`) authoritative: collector `run_metadata_mappings`
entries using a reserved core key are ignored with a
`RUN_METADATA_RESERVED_KEY_IGNORED` warning, and blank or non-string mapping
entries are omitted.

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

# SWE-bench Runner Result Metadata at Report Time

When extending `swe-runner run`, return nonblank string keys and values in
both `CollectedMetadata` mappings. The runner skips invalid entries before
merging each contribution. A blank override therefore leaves an earlier
session ID intact. Valid values retain their original whitespace.

See the [agent lifecycle contract](references/agent-lifecycle-contract.md)
for merge order, retry behavior and examples of the two output formats.

# SWE-bench Runner Log Destinations

`setup_logging()` resolves the log path, rejects symbolic links and
non-regular destinations, and only then creates the output directory and
opens the handler. A FIFO or socket path raises `ValueError` instead of
blocking or replacing the destination, and a symlink target is never
truncated.

Handler replacement installs the new `_RunFileHandler` before removing root
handlers and closes only runner-owned handlers; a failed setup keeps the
previous handlers intact. Use `log_filename(suffix)` for preflight paths.

See the [log destination contract](references/logging-destinations.md) for
the full matrix of accepted and rejected destinations.
