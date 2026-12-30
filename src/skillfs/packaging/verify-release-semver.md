# SkillFS raw release SemVer validation

`skillfs/packaging/raw/verify-release.py` validates the workspace package
version before matching it against the raw and RPM component contracts.

## Accepted version form

The version must be a valid SemVer 2.0.0 string:

- `MAJOR.MINOR.PATCH` numeric components without leading zeroes, except `0`.
- An optional prerelease suffix introduced by `-`, made of dot-separated
  non-empty `[0-9A-Za-z-]` identifiers. Numeric prerelease identifiers must not
  have leading zeroes (`1.2.3-01` is rejected).
- An optional build metadata suffix introduced by `+`, made of dot-separated
  non-empty `[0-9A-Za-z-]` identifiers. Numeric build identifiers may have
  leading zeroes.

Examples accepted: `0.7.1`, `0.9.0-rc.1`, `1.2.3+build.5`, `1.2.3-0A`.

Examples rejected: `01.2.3`, `1.2.3-..`, `1.2.3-01`, `1.2.3+..`, `1.2.3-`,
`1.2.3+`, and non-string TOML values.

Invalid versions fail with `invalid workspace version` before contract
identity checks run.
