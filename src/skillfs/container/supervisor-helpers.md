# SkillFS supervisor helper contract

`container/supervisor.sh` validates `SKILLFS_SUPERVISOR_PROBE_BIN` and
`SKILLFS_SUPERVISOR_PREFLIGHT_BIN` before starting any preflight or mount
worker:

- both values must be absolute paths to regular executable files (directories,
  FIFOs, and missing/non-executable paths exit 64);
- probe and preflight helpers keep their existing startup, health, cleanup,
  and retry-backoff behavior.

Signal handling:

- `SIGTERM`/`SIGINT` stop the mount worker and sleep interruption cleanly;
- after a failing preflight/mount/monitor cycle, the supervisor checks the
  termination flag before incrementing the failed-attempt counter, so a
  received termination signal follows the graceful `shutdown()` path and
  exits 0 instead of reporting max-attempt exhaustion.
