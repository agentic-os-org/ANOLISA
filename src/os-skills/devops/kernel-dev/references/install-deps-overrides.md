# Selecting paths for kernel dependency checks

Use these settings when the running kernel's headers are mounted outside
the usual module tree or the host identity file lives in another location.
An empty or unset variable selects its default.

| Variable | Default | Purpose |
| --- | --- | --- |
| `KERNEL_BUILD_DIR` | `/lib/modules/$(uname -r)/build` | Kbuild tree to check after installation |
| `OS_RELEASE_FILE` | `/etc/os-release` | Distribution identity for the DNF or YUM warning |

`KERNEL_BUILD_DIR` follows the shared rules in
[build-dir-override.md](build-dir-override.md).

## Use the same paths for installation and verification

From the `kernel-dev` directory on Linux, choose trusted, absolute paths.
Pass them explicitly through `sudo` if your policy permits variable assignments.
The installer runs as root and installs packages on the current host.

```bash
tree="/mnt/headers/$(uname -r)"
release="/mnt/host/etc/os-release"
sudo KERNEL_BUILD_DIR="$tree" OS_RELEASE_FILE="$release" ./scripts/install-deps.sh
KERNEL_BUILD_DIR="$tree" OS_RELEASE_FILE="$release" ./scripts/check-env.sh
```

Run the second command after the installer succeeds. Omit the assignments
to return to the defaults. Relative paths use the caller's working directory.

## What the overrides change

- The package manager still targets the running kernel. The installer checks
  the selected tree after package installation and requires a readable,
  searchable directory with a readable regular `Makefile`. Working symlinks
  are allowed. A failed check exits 1 even if the default tree is usable.
- DNF and YUM warn and continue if the selected release file is missing,
  unreadable or lacks an Alinux identity. APT skips this warning.
- `OS_RELEASE_FILE` is validated before any package operation. Newlines, other
  C0 controls, DEL, C1 controls and malformed UTF-8 cause exit 1.
- `install-deps.sh` accepts only `x86_64` and `aarch64` from `uname -m`;
  other architectures exit 1 before the package manager runs.
