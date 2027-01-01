# Task inventory UTF-8 preflight contract

`scripts/list_tasks.py` validates every selected task directory name as strict
UTF-8 before writing `--format names` or `--format json` output.

## Preflight rules

- Each selected task contributes its directory entry name, not only its YAML
  `task_id`. Lone surrogate code points from undecodable filesystem bytes are
  not representable.
- Validation covers the whole selection before the first line or JSON document
  is emitted.
- An unrepresentable name exits with status 2 through `parser.error()`, leaves
  standard output empty, and writes a diagnostic naming the directory with
  `repr()`, the UTF-8 reason, and a rename or filter action using `--prefix`,
  `--difficulty`, or `--tag`.

## Selector rules

`--format names` also rejects surrounding whitespace, control characters,
backslashes, Windows drive prefixes, and a leading BOM on the first line with
status 2. UTF-8 preflight runs before these selector checks. `--format json`
keeps metadata, ordering, and valid non-ASCII names without those restrictions.

## Filtering and grouped output

Filters run while scanning, so an unrepresentable directory excluded by
`--prefix`, `--difficulty`, or `--tag` does not block machine output. Selecting
it with a filter still triggers preflight failure. `--format grouped` keeps its
existing backslash-replacement fallback for surrogate-escaped task IDs and does
not run machine output preflight.

## Compatibility

Valid inventories keep their formats: empty `names` prints nothing and empty
`json` prints `[]`. Blank or invalid `--tasks-dir` values, unreadable manifests,
and tag dependency errors keep their existing behavior.
