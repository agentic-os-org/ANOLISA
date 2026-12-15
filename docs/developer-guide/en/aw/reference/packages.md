# Package installation and recovery

[中文版](../../../zh/aw/reference/packages.md)

Use this reference to automate local Provider extension installs, inspect package databases, and recover interrupted transactions or modified files.
For interactive first-time setup, see the [installation guide](../../../../user-guide/en/aw/installation.md).

## Install local packages

`aw install` accepts only unpacked local Provider bundles containing `package.json` (declaring `provider.protocol: aw-provider/v1alpha2`) and `payload/`. It rejects `manifest.json`, AW core, and backend bundles.

Prerequisites:
- Linux filesystem supporting `O_TMPFILE`, hard links, atomic rename, and durable directory sync.
- Absolute `--bundle` and `--prefix` paths (`<= 1 GiB` per file; `<= 4 GiB` and `32,767` owned files per prefix).

1. Preview, install, verify, and uninstall in user scope (for root-managed installs, pass `sudo` and explicit `--scope system`, keeping one consistent scope per prefix):

```bash
aw install --bundle /absolute/unpacked-bundle --prefix "$AW_PREFIX" --scope user --dry-run
aw install --bundle /absolute/unpacked-bundle --prefix "$AW_PREFIX" --scope user
aw list --installed --prefix "$AW_PREFIX" --json
aw doctor --prefix "$AW_PREFIX" --json
aw uninstall --prefix "$AW_PREFIX" --scope user --yes
```

2. Check exit status and output:
   - Blocked plans exit `1` (human mode prints blockers to stderr with empty stdout; `--json` keeps the full plan inside the failure envelope).
   - Upgrade Providers into a new prefix; in-place replacement is rejected.
   - Providers installed by RPM or Makefiles need no AW package record; point `transport.argv` to their absolute path. See [Build instructions](../../../../../contribute/en/aw/building.md).

## Database and ownership

| Scope | Package database |
| --- | --- |
| `user` (default) | `$XDG_STATE_HOME/aw/packages` (default: `$HOME/.local/state/aw/packages`) |
| `system` | `/var/lib/aw/packages` |

- `sudo` alone never switches to `system` scope.
- `installed.json` records packages and file ownership; `transactions/` holds active operations; `<prefix>/.local-packages/installation.json` locates the database; `<prefix>/.local-install.lock` guards prefix mutations.
- Package databases are separate from AW runtime `state_dir` and never import RPM ownership or legacy receipts.

## Recover failures

| Condition | Action |
| --- | --- |
| `needs_recovery` (interrupted transaction) | Pause package writers and run `aw recover --json` (or `sudo aw recover --scope system --json` for system scope). |
| Modified or missing payload files | Inspect `aw doctor --prefix "$AW_PREFIX" --json` (`result.report.issues`), preview with `--keep-changed --dry-run`, then run `--keep-changed --yes`. |
| `package_in_use` or `plan_blocked` | Stop AW processes holding files or resolve reverse dependencies, then retry. |

### Interrupted transaction recovery (`aw recover`)

```bash
aw recover --json
sudo aw recover --scope system --json
```

If the database already committed, `aw recover` finishes cleanup; otherwise it restores prior files and records. Keep reported conflict/backup files until resolved.

### Payload drift recovery (`--keep-changed`)

1. Preview retained paths with `aw uninstall --prefix "$AW_PREFIX" --scope user --keep-changed --dry-run`, then replace `--dry-run` with `--yes` to execute.
2. Check preserved paths: human output prints `KEEP PATH` (preview) and `KEPT PATH` (after removal); `--json` lists `result.plan.preserved` / `result.preserved`.
3. Retained files become user-owned and never enter deletion or rollback. Move conflicting files aside or install into a new prefix before reinstalling.

Empty registration, locator, and lock files stay after the last package is removed (and are recreated if the prefix was deleted). See [Operations](../../../../user-guide/en/aw/operations.md#upgrade-and-uninstall), [CLI automation](cli.md), and [Package design](../../../../../src/aw/docs/design/en/packaging/package-management.md).
