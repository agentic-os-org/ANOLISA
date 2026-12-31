# Package Management

[中文版](../../../zh/cosh-ng/cli/package-management.md)

`cosh-cli pkg` provides structured package operations. It routes to dnf, apt, zypper, or Homebrew according to the detected platform and returns the common JSON envelope.

## Commands

| Command | Purpose |
|---|---|
| `cosh-cli pkg install <package>` | Install a package |
| `cosh-cli pkg remove <package>` | Remove a package |
| `cosh-cli pkg search <query>` | Search for packages |
| `cosh-cli pkg list --installed` | List installed packages |

## Install or remove

Preview a change before executing it:

```bash
cosh-cli pkg install nginx --dry-run
cosh-cli pkg remove nginx --dry-run
```

Run without `--dry-run` to apply the change. Package operations normally need root privileges. An install that finds the package already present still returns success and marks `already_installed` in the response.

On apt, if a package is in the cache but is not installed, `cosh-cli pkg remove --dry-run` returns `ok: false` with `PkgNotFound`.

`--dry-run` previews the operation without installing or removing anything, downloading packages, or writing to the package database. What it verifies depends on the backend. On dnf, apt, and zypper it confirms that dependency resolution succeeds against the current metadata; it does not cover failures that only surface during the real transaction, such as download or signature errors, file conflicts, failing scriptlets, or state changed by a concurrent package operation. Those backends read repository metadata to resolve, and fetch it from the network when the local copy is missing or expired. Homebrew has no simulation mode, so its `--dry-run` only confirms that the formula exists (install) or is installed (remove) — it does not resolve dependencies or conflicts at all.

## Search

On apt and dnf, a plain term such as `bash` must equal the whole package name,
and a glob pattern is matched against the whole name.
`pkg search nginx` returns `nginx` and omits `nginx-mod-http`, `pcp-pmda-nginx`
and packages that only mention the term in their summary.
To find `bash-completion` from `bash-compl`, search for `'bash-compl*'` instead.

Use `'bash*'` for a prefix and `'*bash*'` for a substring.
Quote the glob so the shell passes it as one argument without expanding it.
The query accepts package-name characters and the glob characters `*`, `?`, `[` and `]`.

```bash
cosh-cli pkg search 'bash*'
cosh-cli pkg search '*bash*'
cosh-cli pkg search 'python3-?'
cosh-cli pkg search 'lib[0-9]*'
```

Backend-specific regular expressions, shell metacharacters, an empty query, and a query beginning with `-` are rejected.

## List and errors

`pkg list` returns the names and versions of installed packages only. `--installed` is accepted as the explicit form of this default and does not change the result. Packages that are available in the repositories but not installed are never listed; use `pkg search` to find them. Search results also report whether each package is installed; a search result may omit its version, and a package listing may omit architecture or repository when the backend does not provide them.

For Zypper, repository initialization messages and table headings are excluded
from both list and search results, including when the headings are localized.
Only package records contribute to the returned total.

If the package manager's list command exits with an error status, `cosh-cli`
returns `ok: false` with `PkgBackendError` and exits with code `1`. The error includes the backend exit
status and any diagnostic; partial output is not returned as a successful
inventory. Successful empty queries, including Zypper's no-match status `104`,
still return `ok: true` and an empty list with exit code `0`.

Zypper status `106` reports skipped repository metadata. The installed-package
query still uses local `@System` data, so its list is returned successfully,
including when that list is empty. `pkg search` and `pkg install` treat the two
codes the same way: a search without a match returns an empty list, and with a
skipped repository both return the result from the remaining repositories.
An install that finds no package still returns `PkgNotFound`.

Common failures are `PkgNotFound`, `PkgBackendError`, `UnsupportedDistro`, and `PermissionDenied`. Use `error.hint` in the response for the suggested next step. See [Supported platforms](../supported-distros.md) for routing details and [Output format](../output-format.md) for the response envelope.
