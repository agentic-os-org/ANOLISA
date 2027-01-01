# SQLite store discovery contract

`trace_extraction.openclaw_sqlite.find_agent_stores()` lists only real
OpenClaw SQLite transcript databases under one profile. A token report or any
other file that happens to occupy an agent store slot must not be counted as a
second store on the next scan.

## Slot layout

An OpenClaw profile stores each agent database at:

```
<profile>/agents/<agent_id>/agent/openclaw-agent.sqlite
```

The discovery walk lists every entry under `<profile>/agents` and checks the
store path of each agent. Missing slots are ignored. Scan failures such as a
permission error while listing or inspecting an entry still propagate to the
profile diagnostic instead of silently dropping a possible store.

## Candidate validation

A slot counts as a store only when all of these hold:

- The slot itself exists, or is a symlink whose target exists.
- The resolved entry is a regular file, not a directory, FIFO, or other
  special file.
- The first 16 bytes are the SQLite file header `SQLite format 3\0`.

Everything else in the slot is ignored: JSON token reports, reports below the
slot path that turn it into a directory, symlinks or hard links to reports,
directories or missing targets, empty files, whitespace-only files, and files
with a truncated or shifted SQLite header.

Symlinks and hard links that resolve to a real SQLite database remain valid
stores, so the existing identity check still detects one database reachable
under two profiles. Calling `read_store_usage()` directly on a non-SQLite file
keeps raising `SqliteUsageError` because the low-level reader still validates
the requested store.

## Compatibility

The public function signatures, report schema, and store layout are unchanged.
Profiles with one valid SQLite store keep producing the same usage totals.
Report writers should still choose paths outside the profile tree when
possible; discovery validation prevents a misplaced report from breaking the
next scan rather than encouraging reports inside profiles.
