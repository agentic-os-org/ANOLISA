# Raw adapter layout contract

`raw/package.py` rewrites the two `[[adapters]]` tables in `component.toml`
before appending `layout.toml`. Each parent table must keep its own framework
identity regardless of declaration order.

## Rewrite rules

- `release_manifest` filters `[[adapters.<framework>.skills]]` entries first.
  A parent table survives even when all of its Skill entries are filtered.
- The raw contract requires exactly one parent table for `openclaw` and one
  for `hermes`. Missing, duplicate or unknown frameworks are rejected before
  `git ls-files` runs.
- Each parent must still declare `trust = "first-party"` and
  `dest = "{datadir}/skills"`. The rewrite inserts `source = ".anolisa"` on
  the line before `dest` and replaces the destination with
  `{datadir}/adapters/os-skills/<framework>`.
- Parent order, field order, comments and indentation are preserved. The
  parsed adapter array order matches the declaration order in the archive's
  `.anolisa/component.toml`.
- After appending `layout.toml`, every adapter is verified to have
  `source = ".anolisa"` and the framework-specific destination.

## Failure behavior

Validation errors exit `1` with one `ERROR: ...` line on stderr and leave the
output directory untouched. The archive, SBOM and checksum files are
deterministic for a fixed epoch and target architecture.
