# SkillFS binary verifier metadata contract

`packaging/raw/verify-binaries.py` validates the ELF header/architecture of the
`skillfs` binary before checking its `--metadata` TOML file.

## Metadata requirements

- Read as UTF-8 from a binary stream. I/O, decode and TOML parse failures are
  reported as `ValueError("cannot read build metadata: ...")` (and as
  `ERROR: ...` with no traceback from the CLI).
- Require string `version`, `target_os = "linux"`, and `target_arch` matching
  the `--arch`/`--component-version` arguments. Missing or non-string values
  fail with a validation `ValueError`, not `KeyError`.
- Require a `[binaries]` table containing exactly the expected binary names
  (`skillfs` for the CLI), each with a string SHA-256 digest.
- Compare the `skillfs` digest case-insensitively with the SHA-256 of the
  verified ELF bytes; a mismatch fails with a validation `ValueError`.

Valid ELF headers, architecture checks and hash matching are unchanged.
