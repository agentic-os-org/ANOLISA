# cosh-ng raw release SemVer validation

`cosh-ng/packaging/raw/verify-release.py` validates the workspace package
version before checking the lockfile and contract identity, and validates
the raw contract's `component.contract.min_anolisa_version` before checking
conflicts, platform support, and the packaged layout.

## Accepted version form

Both values must be valid SemVer 2.0.0 strings:

- ASCII `MAJOR.MINOR.PATCH` numeric components without leading zeroes,
  except `0`.
- An optional prerelease suffix introduced by `-`, made of dot-separated
  non-empty `[0-9A-Za-z-]` identifiers. Numeric prerelease identifiers must not
  have leading zeroes (`1.2.3-01` is rejected).
- An optional build metadata suffix introduced by `+`, made of dot-separated
  non-empty `[0-9A-Za-z-]` identifiers. Numeric build identifiers may have
  leading zeroes.

Examples accepted: `0.7.1`, `0.9.0-rc.1`, `1.2.3+build.5`, `1.2.3-0A`.

Examples rejected: `01.2.3`, `1.2.3-..`, `1.2.3-01`, `1.2.3-alpha.01`,
`1.2.3+..`, `1.2.3-`, `1.2.3+`, and non-string TOML values.

Invalid workspace versions fail with `has no valid workspace version` before
the lockfile and contract checks run. Invalid minimum versions fail with
`no valid component.contract.min_anolisa_version`.
