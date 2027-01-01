# Kernel build directory override

`setup.sh`, `check-env.sh`, `install-deps.sh` and `verify-env.sh` verify the
same Kbuild directory: `/lib/modules/$(uname -r)/build` by default, or the
`KERNEL_BUILD_DIR` environment variable when it is set to a non-empty value.

## Rules

- An empty `KERNEL_BUILD_DIR` (`KERNEL_BUILD_DIR=`) keeps the default path.
- A non-empty value replaces the whole directory path; relative paths are
  resolved from the working directory like the other path arguments.
- A path containing a newline or another control character is rejected through the
  shared `contains_control_char` helper before the directory is inspected.
  `setup.sh`, `check-env.sh` and `install-deps.sh` report
  `Kernel build directory path must not contain newlines or control characters`;
  `verify-env.sh` reports
  `Build directory path must not contain newlines or control characters`.
- `install-deps.sh` validates the override before it updates the package index
  or installs packages, so a control-character `KERNEL_BUILD_DIR` exits with
  `Installation Incomplete` without invoking the package manager.
- All four scripts reject the same failure cases — missing directory, broken
  symlink, regular file, unreadable Makefile, and a directory without a Kbuild
  `Makefile` — though their wording and extra checks differ slightly (for example
  `verify-env.sh` also checks `Module.symvers`).

## Example

```bash
mkdir -p /opt/kbuild && : > /opt/kbuild/Makefile
KERNEL_BUILD_DIR=/opt/kbuild ./scripts/check-env.sh
sudo KERNEL_BUILD_DIR=/opt/kbuild ./scripts/install-deps.sh
```

The four scripts then report the same directory status. `install-deps.sh`
previously ignored the override and always checked
`/lib/modules/$(uname -r)/build`.
