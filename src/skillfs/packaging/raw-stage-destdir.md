# SkillFS raw stage DESTDIR contract

`skillfs/packaging/raw/package.sh stage` writes the raw payload into the
caller-supplied `DESTDIR` before invoking the Makefile install targets.

## Validation rules

Before verifying binaries or creating `.anolisa` and copying
`component.toml`, the stage root must:

- be non-empty, absolute, and not the filesystem root (`/`);
- not contain `.` or `..` path segments;
- not be a symlink, and have no symlink ancestor;
- either not exist yet, or already be a directory, with existing
  ancestors that are directories.

The link and ancestor checks run before the emptiness check because `find`
does not descend into a symlink supplied as its starting path. Without this
validation, `install -d "$DESTDIR/.anolisa"` follows a link and writes into
the link target outside the requested staging root before the final payload
symlink check fails.

SkillFS raw packages target Linux only (`linux/x86_64` and
`linux/aarch64`), so the validation uses POSIX path and symlink semantics.

The `package` command continues to stage into its own `mktemp -d` directory
and does not validate the caller's `DESTDIR`.

Rejected destinations exit with the normal `ERROR:` diagnostic and leave the
link target untouched. Valid empty or missing directories continue to stage
the raw payload as before.
