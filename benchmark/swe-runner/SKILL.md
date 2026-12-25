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
