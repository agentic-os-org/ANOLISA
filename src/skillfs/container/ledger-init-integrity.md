# Ledger seed source integrity contract

`ledger-init.py` publishes a flat skill bundle into the private source tree
once and refuses to overwrite an existing Ledger source. On later starts the
marker `.skillfs-seed.json` records the bundle inventory, and the existing
source tree is checked against both the marker and the package before the
daemon scans it.

## Existing source checks

- The marker must be a regular file whose JSON inventory matches the current
  package inventory.
- The source directory must be owned by the current UID with mode `0700`.
- Every seeded directory must still be a directory, and every seeded file must
  still be a regular file with the recorded SHA-256 digest and executable bit.
- Missing seeded entries and unexpected files outside Ledger-owned
  `.skill-meta` state cause the existing `seed differs or is unrecognized; use
  a new source volume and rescan` error.
- Ledger-owned `.skill-meta` directories and the `.skillfs-seed.json` marker
  are ignored when comparing the source tree, so activation state may persist
  across restarts.

Rejecting a modified existing source prevents a changed or corrupted skill
tree from being silently activated under the original seed marker.
