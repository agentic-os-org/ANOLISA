# anolisa CLI

The `anolisa` CLI is the unified lifecycle entry point for ANOLISA components.
It resolves component sources, keeps scoped installation records, delegates RPM
transactions to the native package manager, and diagnoses or repairs drift.

---

## Installation

### Option A: Install script (recommended)

```bash
curl -fsSL https://get.agentic-os.sh | bash
```

### Option B: YUM (Alinux)

```bash
sudo yum install anolisa
```

Verify installation:

```bash
anolisa --version
```

---

## Scope And Visibility

`--install-mode user` writes under the current user's roots, while
`--install-mode system` writes system state and normally requires root. When
the option is omitted, root defaults to system mode and a regular user defaults
to user mode.

Read-only commands use a user-plus-system view. A regular user can therefore
see and diagnose a system installation, and adapter discovery can use its
published contract. Mutating commands still write only the explicitly selected
scope. In particular, a user installation may coexist with a system
installation of the same component.

---

## Commands

### install

Install one component through the configured raw or RPM backend, or plan every
component in the index:

```bash
anolisa --install-mode user install <component>
sudo anolisa --install-mode system install <component>
anolisa install --all
```

An installation in the other scope does not make the selected scope
"already installed." Reinstalling or changing an existing record is handled
by lifecycle planning rather than silently overwriting it.

For raw installs, `--version <version>` requires an exact published version.
An unavailable pin fails with `INVALID_ARGUMENT` (exit 2), listing installable
versions for the requested target when available. The list is highest-first:
SemVer order when all matching versions are valid SemVer, otherwise
lexicographic order for the whole list. `--json` retains the standard error
envelope.

RPM installs support Yum 3 and DNF 4. ANOLISA prefers yum and uses dnf when
yum is absent. Use `sudo` to check dependencies and conflicts before installing:

```bash
sudo anolisa --install-mode system --dry-run install cosh-ng --backend rpm
```

This check does not install or change packages. Resolve any reported conflicts
before retrying; a successful check does not guarantee the later installation
will succeed. If a requested version conflicts with system restrictions such
as a version lock, the command fails without substituting another version.

If ANOLISA cannot identify the system's package manager, follow the reported
instructions to install missing dependencies manually, then retry.

For raw installations where you manage dependencies yourself, use `--no-deps`:

```bash
anolisa install tokenless --backend raw --no-deps
anolisa install --all --backend raw --no-deps
anolisa --dry-run install tokenless --backend raw --no-deps
```

This skips ANOLISA's runtime dependency resolution, checks (including declared
platform requirements), automatic installation, and rechecks in both user and
system mode. It applies only to this install invocation. Artifact verification,
installation contract and conflict checks, hooks, and service setup still run;
ensure the required dependencies are available before using the component.
Without the flag, dependency handling is unchanged. RPM rejects `--no-deps`,
including when RPM is selected by configuration or an existing installation.

After an actual successful installation, stderr reports:

> Runtime dependency checks and installation were skipped (--no-deps). Ensure required dependencies are available before use.

`--quiet` hides this reminder, and `--json` keeps stdout as JSON. A batch prints
the reminder once if at least one component was installed, including partial
success. Failed installs, already-installed results, and dry-runs do not print
it. The reminder does not change the exit code. Dry-run plans omit the runtime
dependency provisioning step when `--no-deps` is set.

### uninstall

Remove one installation from the selected scope:

```bash
anolisa uninstall <component>
anolisa uninstall <component> --purge
sudo anolisa --install-mode system uninstall <component> --remove-system-package
```

ANOLISA-owned files and managed RPM packages are removed by their owning
backend. Adopted or observed system RPMs are left installed by default; use
`--remove-system-package` only when native package removal is intended.

### update

Update one component, every recorded component, the CLI binary, or run the
read-only RPM update report:

```bash
anolisa update <component>
anolisa update all
anolisa update self
anolisa update --check
```

For a short login message on an RPM system, run
`anolisa --install-mode system update --check --motd`. The message appears
when a package has an update or ANOLISA must reconcile its RPM records.
Missing default components alone produce no message. Run
`anolisa --install-mode system update --check` to see missing components
and check errors. Use the same `--target` and `--prefix` values as the
login check if it specifies them.

`update all` does not update the CLI binary. Delegated members are merged into
one native transaction where possible; each component keeps its own recovery
journal and record. If you are upgrading a Linux host that previously ran
`anolisa system setup`, follow the
[upgrade guide](installation.md#retiring-anolisa-system-helper) to retire
`anolisa-system-helper.service`.

### list and status

Inspect the effective user-plus-system view:

```bash
anolisa list
anolisa list --installed
anolisa status
anolisa status <component>
```

RPM components marked `drifted` remain in `anolisa list --installed`: the
package is still installed, but its version or architecture differs from
ANOLISA's saved record, for example after an update with `dnf`. They keep the
`drifted` label; components marked `missing` are excluded.

In a user view with records in both scopes, the user record is active and the
system record remains visible as shadowed state. A system-mode view reads only
the system root; it does not enumerate other users' state.

If the selected scope's installed state cannot be read, the command reports an
error. An unreadable visible system state in a user view produces a warning;
the visible results may be incomplete. A missing state file is treated as empty.

Untracked RPM observations use the same package resolver as installation.
An index mapping takes precedence over historical package aliases and
capabilities: an old cosh-ng RPM providing `anolisa-component(cosh)` is shown
under cosh-ng. `action=install`
identifies a lifecycle action; it is not a native dependency check. Use the
RPM install dry-run to check whether the packages can coexist.

### env

`anolisa env` reports detected host facts. On Linux and macOS, each external
`uname` and Linux `ldd` probe has a three-second timeout and a 64 KiB limit
per output stream.
If a probe times out or exceeds the limit, the kernel is reported as unknown
or the existing Linux libc fallback is used. Commands may perform more than
one detection, so their total duration can exceed one probe timeout.

### doctor

Run read-only health, dependency, service, state, and recovery-journal checks:

```bash
anolisa doctor
anolisa doctor <component>
anolisa --dry-run doctor <component>
```

`doctor` scans every root in the current visibility view: user mode includes
the user root and a readable system root, while system mode includes only the
system root. It qualifies system repair suggestions with
`sudo anolisa --install-mode system` when the current invocation cannot mutate
that root. `--fix` is reserved in this release; follow the reported `fix_plan`
explicitly.

In system mode, `doctor <component>` reports an RPM installed outside ANOLISA
as `observed`, from the same rpmdb fact and package resolver `status` uses.
If the check finds no problems, `doctor` suggests `adopt` to record the package.

If a legacy record is quarantined, `doctor <component>` reports
`component_quarantined` even when the system has no matching RPM.
Use `repair` to rebuild a component record from the installed package or
its recorded files. If recovery fails, review the diagnostic before using
`forget` to drop the record. If quarantined records share a name, `doctor`
suggests `repair` first when one of them is a component. For legacy types
that `repair` cannot rebuild, `doctor` suggests only `forget`.

For raw installations, `status` and `doctor` allow content edits to files
declared as `type = "config"`. Missing files, unsafe paths, unexpected symlinks,
and permission or capability drift still fail checks; ordinary data and
executable files still undergo SHA-256 verification. Older installation records
recover unambiguous config declarations from their saved component manifest in
memory. If overlapping directory declarations mix config and immutable kinds,
legacy files retain digest checking because their source mapping is unknown.
Back up edited configs and reinstall the component to record accurate kinds.
Diagnostics do not rewrite state.

### restart

Restart services recorded for an installation in the selected scope:

```bash
anolisa --dry-run --install-mode user restart <component>
anolisa --install-mode user restart <component>
anolisa --dry-run --install-mode system restart <component>
sudo anolisa --install-mode system restart <component>
```

`--dry-run` lists the units that would restart and does not run
`systemctl daemon-reload` or `systemctl restart`. System-mode preview
reads recorded state without taking the exclusive install lock, so it
does not need write access to the state root.

### upgrade

Plan or apply the system/RPM image upgrade. Raw-managed components are reported
as skipped rather than migrated to another backend:

```bash
anolisa --install-mode system --dry-run upgrade
sudo anolisa --install-mode system upgrade
sudo anolisa --install-mode system upgrade --target <profile>
```

### adopt, repair, and forget

Manage state without confusing package ownership:

```bash
sudo anolisa --install-mode system adopt <component>
sudo anolisa --install-mode system repair <component>
anolisa --install-mode user forget <component>
sudo anolisa --install-mode system forget <component>
```

`adopt` records an existing system RPM as delegated-adopted without claiming
native removal authority. `repair` reconciles a scoped record with rpmdb or an
interrupted journal. `repair` and `forget` match exact record names before
package aliases. `forget` removes all records with the selected name in the
selected scope. It leaves installed packages and files in place. A user-scoped
`forget` cannot delete a visible system record. If you select a custom system
root with `--prefix`, the retry command in the permission error retains it.

If an operation is pending, `forget` directs you to `repair`, even when an
install failed before creating an installation record. Repair reconciles the
journal with rpmdb; forgetting must not discard evidence of a transaction
that may already have changed the system.

### adapter

Manage component adapters:

```bash
anolisa adapter scan
anolisa adapter enable <component> [framework]
anolisa adapter disable <component> [framework]
anolisa adapter status [component]
```

`anolisa status <component>` shows the installation and its associated adapters.
`anolisa adapter status` checks each existing adapter and displays its recorded
enable time when available. For sec-core or Tokenless running through AW, both
commands point to `aw inspect --config /path/to/aw.yaml --json`, including when
the component index is unavailable. Use the absolute path to the launch
configuration. Run the query as the user who started the AW service, with the
same `XDG_RUNTIME_DIR` setting, to check Provider status and recent executions.
See the [AW command reference](../aw/cli-reference.md#aw-inspect).

For OpenClaw plugins, `adapter enable` accepts the plugin's declared capabilities
by default. ANOLISA adds `--accept-capabilities` to installation and activation
only when the corresponding command's help advertises it. To withhold these
automatic grants, use:

```bash
anolisa adapter enable tokenless openclaw --no-accept-capabilities
anolisa --dry-run adapter enable tokenless openclaw --no-accept-capabilities
```

The dry-run plan shows both commands without the consent flag. This option is
only valid for an OpenClaw plugin adapter; other frameworks and skill-only
adapters reject it. It does not revoke capabilities already authorized in
OpenClaw, and hosts without the consent flag continue to apply their own policy.
Environment settings such as `ANOLISA_ACCEPT_CAPABILITIES` or
`AGENT_MEMORY_ACCEPT_CAPABILITIES` do not configure `adapter enable`; use the
CLI option for this entry point.

If OpenClaw requires a new grant, its refusal remains an execution failure
(`EXECUTION_FAILED`, exit code 1) and the adapter receipt is kept for cleanup
with `anolisa adapter disable tokenless openclaw`. Review the reported
capabilities before authorizing them separately. Capability consent does not
authorize `--allow-unsafe-plugin-install`; a consent rejection is reported
separately from a plugin-safety rejection.

For OpenCode, manage an installed Tokenless plugin with:

```bash
anolisa adapter enable tokenless opencode
anolisa adapter status tokenless
anolisa adapter disable tokenless opencode
```

The driver finds `opencode` on PATH, or uses `OPENCODE_BIN`. It registers the
manifest's `.js` or `.ts` entry as `plugins/<plugin_id>.<extension>` under
`OPENCODE_CONFIG_DIR`, otherwise `XDG_CONFIG_HOME/opencode`, otherwise
`~/.config/opencode`. Custom directory values must be absolute. Keep the same
directory configuration for later status and disable commands; if it changes,
restore the original environment before retrying cleanup. Project-local plugin
installation and npm plugin management are outside this driver's scope.

Enable adopts an existing symlink to the same plugin source, including one
created by Tokenless's standalone installer. Relative links must resolve lexically to the
recorded source path; directory aliases are rejected so cleanup remains possible after
package removal. After adoption, disable removes
that link. A conflicting file, directory, or different symlink is preserved;
failed cleanup keeps the receipt so it can be retried after resolving the conflict.
Same-path upgrades replace the entry atomically. If enable or disable is interrupted,
retry the command with the same configuration to recover pending changes. If an error
reports a preserved entry, keep its recovery directory, resolve the conflicting public
path, and retry; recovery also restores displaced directories. Complete ANOLISA disable and
recovery before switching back to a standalone installer, which does not process these journals.
The configuration directory's filesystem must support atomic exchange and non-overwriting
rename for replacement and cleanup. If it does not, the operation fails; resolving a pathname
conflict alone will not add the missing filesystem support.
If the old installer used `TOKENLESS_OPENCODE_CONFIG_DIR`, set
`OPENCODE_CONFIG_DIR` to that same directory before enabling through ANOLISA.

Restart OpenCode after enabling or disabling. Status verifies the link and
package source and preserves `cleanup_failed` when enable was interrupted or cleanup still
needs a retry, even if the active link matches. Retry enable or complete disable to resolve it. Runtime loading is reported as `unknown`; an existing link
does not prove a running OpenCode process loaded it. `--dry-run` previews the
operation without modifying plugin files or receipts.

#### Cosh

```bash
anolisa adapter enable sec-core cosh
anolisa adapter status sec-core
anolisa adapter disable sec-core cosh
```

Enable selects and enables ANOLISA's delivered user extension through the native
cosh registry, including when an RPM also supplies the system copy. Cosh must
support conditional adapter source cleanup; older versions fail before files
are changed and report that cosh-ng needs updating. `COSH_CORE_PATH` can select
the native executable; `COSH_HOME` selects its extension and state root.

Status checks the selected identity, enabled catalog state, and receipt files.
Conflicts or disabled extensions report `degraded`; resident-session loading
remains `unknown`. Restart existing cosh sessions after enable or disable.
Disable removes only the ANOLISA-owned user copy and clears its matching user
selection; package-owned system files and later source choices are preserved.
When a component upgrade changes its extension identity, re-enable removes the
previous managed copy and releases its matching selection before replacing the
receipt. Failed cleanup retains the prior receipt; failed activation retains
the replacement receipt so disable or re-enable can retry. Resolve changed
managed files before re-enabling or disabling an extension.

#### QwenWorkCN (macOS)

```bash
anolisa --dry-run adapter enable tokenless qwenwork
anolisa adapter enable tokenless qwenwork
anolisa adapter status tokenless
anolisa adapter disable tokenless qwenwork
```

The driver sideloads receipt-owned files and never changes desktop activation.
Restart QwenWorkCN after enable/disable and open a new session. Status reports
loading and activation as `unknown`; file presence alone is not proof of activation.
Keep the same `TOKENLESS_QWENWORK_HOME` for subsequent operations;
`TOKENLESS_QWENWORK_APP` overrides the detected application bundle. Existing
script installations must be removed with their original uninstaller before CLI
enable. Modified and unrelated files are preserved. See [QwenWork integration](../tokenless/framework-integration.md#qwenwork-macos)
for dependencies, migration, and the 1.2.5 native Bash / 1.3.2 workspace Shell baselines.

### telemetry

Manage telemetry collection and reporting:

```bash
sudo anolisa telemetry enable
sudo anolisa telemetry disable
anolisa telemetry status [--json]
sudo anolisa telemetry link
sudo anolisa telemetry unlink
```

`enable` requires root: it removes any opt-out marker, prepares the ops
channel, rewrites the `anolisa-telemetry.service` unit, enables it, and
restarts the service (starting it if stopped) so an upgrade takes effect
immediately. `disable` writes the opt-out marker, then stops and disables the
unit. `status` reports the collection state and the named-reporting link id.
`link` and `unlink` attach or remove the named-reporting link and its cached
identity. When the systemd manager is unavailable, `enable` falls back to
starting the uploader directly and reports it as a warning.

When ANOLISA prepares the ops channel on Linux, it sets mode `0666` on
each managed JSONL file in `/var/log/anolisa/sls/ops/`. This restores
write access for components that run without root privileges and preserves
existing records. Each log must be a regular file with one hard link.
ANOLISA rejects symbolic links.

#### Resident worker

Installations ship a resident worker, `bin/anolisa-telemetry`, next to the
CLI. The service unit prefers it when present; installations without the
worker run the same unit through the CLI instead, so both layouts behave
identically from the user side.

### logs and bug reports

Inspect component logs or generate a diagnostic bundle:

```bash
anolisa logs <component>
anolisa logs <component> --limit 50
anolisa logs <component> --severity warn
anolisa logs <component> --since '2026-10-01T00:30:00Z'
anolisa bug
```

`--level` is an alias for `--severity`.

A missing central log produces an empty result. `anolisa logs` reports log-access
errors; `--limit 0` returns no records without reading the file. `anolisa bug`
reports an error when its own scope's log cannot be read. For a component in
another scope, it marks the recent logs unavailable and continues the report.
Log reads preserve the source file and its permissions.

`--since` accepts an inclusive RFC3339 lower bound. Time-zone offsets and
fractional seconds are compared as instants: `2026-10-01T08:30:00+08:00` and
`2026-10-01T00:30:00Z` select the same time window. `--limit` keeps the most recent
matching entries in append order.

An invalid `--since` value returns `INVALID_ARGUMENT`. Records whose `started_at`
cannot be parsed as RFC3339 do not match a time filter; omit `--since` to inspect
them. Malformed JSON remains a query error. These queries do not modify the log.

`anolisa bug --limit N` selects the most recent warn/error records by RFC3339
timestamp and lists the selected window oldest first. Fractional seconds and
time-zone offsets compare as instants; equal instants keep their file order.
Records with invalid timestamps remain available but sort before valid ones,
so they do not displace dated records from a small report. The source log is
unchanged.

With `--component cosh-ng`, `anolisa bug` also asks the installed
`cosh-shell` binary to export its sanitized diagnostic bundle to a fresh
private path (`0600`, never overwritten) and summarizes the bundle's health
finding IDs and manifest in the report. The binary is resolved from the
cosh-ng installation's private libexec locations (the raw contract's
directory and the RPM's `/usr/libexec` path), with `COSH_SHELL_BIN` as an
override and PATH as a development fallback; the printed manual and
reproduction commands use the resolved absolute path so they stay runnable.
The bundle is written below the calling user's own state root —
even when diagnosing a system-scope installation — and is never uploaded;
review it locally before attaching it to an issue. If no bundle can be
produced, the report says so explicitly and prints the manual
`cosh-shell diagnostics export` command instead.

---

## Recovery Behavior

The first write of legacy installed state (schema 4 or earlier) preserves its
original bytes in an `installed.toml.v4.bak` sibling before migration. ANOLISA
finishes and syncs this backup before publishing its name. A failed backup
write leaves the legacy state available for retry. ANOLISA keeps an existing
regular backup file, including one created by an earlier version. If a
directory, symbolic link or other non-regular entry occupies the backup path,
migration stops without changing the legacy state. Move the conflicting entry
aside and retry.

Install, uninstall, update, adopt, and repair write recovery intent in the
selected state root before their lifecycle side effects. Native package
operations are forward-only: if dnf may have committed but the ANOLISA record
did not, the journal remains pending and `anolisa repair <component>`
re-observes rpmdb. Owned-file operations keep verified backups and compensate
in reverse order on failure. `forget` is an atomic record-only state update; it
does not perform package/file side effects or create a recovery journal.

`upgrade` remains a compatibility orchestrator rather than a planner/journal
consumer. It refuses existing pending recovery and re-observes rpmdb after a
transaction failure, but it does not create a per-component recovery journal.
After an interrupted `upgrade`, run `anolisa doctor` and reconcile any reported
component drift before starting another lifecycle mutation.

Do not delete a pending journal merely to unblock a command. Run `doctor` to
identify its scope and subject, then run the qualified `repair` command. A
malformed or ambiguous journal is intentionally left pending for manual
inspection.

---

## Global Options

| Option | Description |
|--------|-------------|
| `--install-mode user\|system` | Select the mutation scope |
| `--prefix <PATH>` | Override the selected scope's install prefix |
| `--dry-run` | Print the plan without executing it |
| `--json` | Emit machine-readable JSON |
| `-v, --verbose` | Increase verbosity |
| `-q, --quiet` | Suppress non-error output |
| `--no-color` | Disable colored output |
| `--version` | Show the CLI version |
| `--help` | Show command help |

For `anolisa env`, `anolisa telemetry status`, and `anolisa register status`,
`--quiet` suppresses human-readable output. If you also specify `--json`,
each command still prints its JSON response.

---

## Example Workflow

With your Agent already installed, scan for its adapter and use the reported
name in place of `<framework>`:

```bash
curl -fsSL https://get.agentic-os.sh | bash
anolisa env
anolisa install tokenless
anolisa adapter scan
anolisa adapter enable tokenless <framework>
anolisa doctor
anolisa status
```

---

## Configuration

Backend selection and endpoints are read from `/etc/anolisa/repo.toml` in
system mode or `~/.config/anolisa/repo.toml` in user mode:

```toml
schema_version = 1
default_backend = "raw"

[backends.raw]
base_url = "https://repo.example.com/anolisa/v1/"
```

If that file and the installed templates are missing, the release CLI
downloads the published `repo.toml` when a command such as `anolisa list`
first needs it and tries to save it at the path above. It does not look
for `repo.toml` in the build machine's source tree. If access is denied,
check its permissions before retrying.

If loading `repo.toml` fails with `invalid base_url`, use the backend name
and the reason given to locate and correct the entry. The CLI shows the
rejected URL as `<redacted>` for both configuration and `--repo` overrides.

The raw backend re-fetches the distribution index on every run: there is no
index cache and no stale-index fallback, so an unreachable repository fails the
command instead of resolving against older data. `cache_ttl_secs` and
`offline_fallback` were never wired up; configs that still set them keep
parsing, but the values are ignored.

For RPM repositories that require a proxy or a private CA, set `proxy`,
`proxy_username`, `proxy_password`, or `sslcacert` directly in `[main]` of
`/etc/yum.conf` (or `/etc/dnf/dnf.conf` when the former is absent).
Without explicit settings, ANOLISA uses environment proxies (`http_proxy`,
`https_proxy`, `all_proxy`, `no_proxy`) and the system's trusted certificates.

CLI flags override the operation being run; there is no `[install] mode`
setting.

---

## See Also

- [Installation Guide](installation.md)
- [Troubleshooting](troubleshooting.md)
