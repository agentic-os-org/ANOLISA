# cosh-ng raw stage DESTDIR contract

`src/cosh-ng/packaging/raw/package.sh stage` validates the caller-supplied
`DESTDIR` before verifying binaries or writing any staging file.

## Validation rules

`validate-stage.py` runs before the packaging input checks and rejects:

- an empty `DESTDIR` with `DESTDIR is required by stage`;
- `.` or `..` path segments with `DESTDIR contains dot segments: <value>`;
- a relative path without dot segments with
  `DESTDIR must be an absolute path: <value>`;
- the filesystem root with `DESTDIR must not be the filesystem root`;
- a symlink or Windows junction as `DESTDIR` with
  `DESTDIR must not be a symlink or junction`;
- a symlink or junction ancestor with
  `DESTDIR ancestor must not be a symlink or junction: <path>`;
- a non-directory ancestor with
  `DESTDIR ancestor is not a directory: <path>`;
- an existing non-directory `DESTDIR` with
  `DESTDIR must be a directory: <path>`.

The link and ancestor checks run before the `stage_payload` emptiness check
because `find "$stage" -mindepth 1` does not descend into a symlink supplied
as its starting path. Without this validation, `install -d
"$stage/.anolisa"` follows the link and writes into the link target outside
the requested staging root before the final payload symlink check can fail.

A missing or existing empty directory remains valid and is staged exactly as
before; `stage_payload` still rejects a non-empty `DESTDIR` with
`DESTDIR must be empty: <path>`. The `package` command stages into its own
`mktemp -d` directory and does not validate a caller-supplied `DESTDIR`.

Rejected destinations exit with the normal `ERROR:` diagnostic and leave the
link target untouched. The validator treats its argument literally: a
`DESTDIR` beginning with `-` is a relative path and is rejected with the
absolute-path diagnostic rather than parsed as an option.

## Diagnostics

`normalize_stage_root`, `check_ancestors`, and `validate_stage_root` raise
`ValueError` for invalid destinations; `main()` prints
`ERROR: <message>` to stderr and exits 1.

The regression suite lives in
`src/cosh-ng/tests/test_verify_stage_root.py` and runs as part of
`make -s test-packaging` through `src/cosh-ng/Makefile`.
