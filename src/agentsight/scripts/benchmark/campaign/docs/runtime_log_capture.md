# Runtime log capture boundaries

`campaign_runtime.capture_runtime_log()` snapshots the AgentSight runtime log for
one measured interval and classifies it with `RUNTIME_ERROR_PATTERNS`. The tracer
process is still running while the snapshot is read, so the log can grow between
the start cursor and the end of the read.

## Draining appends

The snapshot first verifies that the interval is still the same log (recorded
size/tail marker and inode). Only after that check succeeds does it drain bytes
that arrived during the read:

1. Remember the end offset returned by the read and `fstat` the descriptor.
2. If the file is larger than that offset, read the appended tail into the
   payload and re-stat, bounded to four passes.
3. The interval stays clean (`complete`) only when the file size equals the
   reader position afterwards.

If the log keeps growing beyond the bounded drain, the interval is reported as
incomplete (`None`; or failure evidence when the drained bytes matched a pattern),
never as clean. Previously the end check was
`after.st_size >= max(boundary, handle.tell())`, so bytes appended during the read
were silently dropped: a `panicked at` or storage-failure line written at
shutdown was neither stored in the captured log artifact nor classified.

## Rotation and truncation

A changed inode, a truncated prefix, or a missing recorded tail marker still
marks the interval incomplete exactly as before. Only a `LogPosition` start has
the tail anchor needed to tell an append from a replaced file; with a legacy
integer offset, growth observed after the read marks the interval incomplete
instead of being drained.
