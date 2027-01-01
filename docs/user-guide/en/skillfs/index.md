# SkillFS

SkillFS is a FUSE-based virtual filesystem for agent skills. It maps a physical
skill source tree into a stable runtime view, compiles `SKILL.md` on read, and
keeps ordinary files backed by the source tree.

SkillFS does not make business-level security decisions. External components
such as agent-sec-core or Skill Ledger scan skills and write activation state.
SkillFS consumes that state and exposes each skill as live, fallback snapshot,
or hidden.

## When to Use It

Use SkillFS when you need:

- a stable mount path for agents;
- separation between the source workspace and the agent-visible view;
- default-view filtering plus `skill-discover` for secondary skills;
- in-place policy and audit coverage for production access;
- Skill Ledger integration for fallback and hidden runtime views;
- `.skill-meta` protection from ordinary agent processes.

Do not in-place mount an existing hub workspace directly when that workspace
also contains registry metadata such as `.hub` directories or external
manifests. Keep the hub workspace and the clean SkillFS source root separate.

## Requirements

| Requirement | Details |
| --- | --- |
| OS | Linux for FUSE mounts |
| FUSE | FUSE3 (`libfuse3-dev`, `fuse3`, or equivalent) |
| Device | `/dev/fuse` must be available |
| Rust | 1.86+ for source builds |

macOS can run non-FUSE commands such as `validate`, `list`, and `classify`, but
it cannot mount SkillFS.

## Installation

```bash
# Recommended package install
sudo anolisa --install-mode system install skillfs

# Alternative: complete RPM installation from a configured repository
sudo yum install skillfs
```

| RPM | Contents |
|---|---|
| `skillfs` | Compatibility aggregate: exact version/release dependencies on core and skills |
| `skillfs-core` | CLI, FUSE runtime dependencies, license, and documentation |
| `skillfs-skills` | Bundled mount skill; requires matching core |

For the CLI and filesystem alone, select `sudo yum install skillfs-core`.
No plugin RPM is emitted. Installation does not mount a filesystem; start a
mount explicitly as described below. Install or upgrade a local RPM set in
one transaction, using matching version/release artifacts.

### Source build (developers)

From the repository root on Linux:

```bash
make -C src/skillfs build
```

The executable is `src/skillfs/target/release/skillfs`. To install it
system-wide after building:

```bash
sudo make -C src/skillfs install
```

## Source Layout

SkillFS expects a source directory with one skill per child directory:

```text
/path/to/skills/
  demo-weather/
    SKILL.md
    scripts/
      run.sh
  demo-search/
    SKILL.md
    config.json
```

The directory name is the canonical runtime skill id. The `name` field inside
`SKILL.md` is display metadata and does not override the directory key.

Do not treat `.skill-meta` as ordinary agent data. It stores SkillFS and ledger
metadata and is hidden from ordinary callers.

## Quick Start

```bash
# Validate skills in a source directory
skillfs validate /path/to/skills

# List all skills
skillfs list /path/to/skills

# Generate skillfs-views.toml
skillfs classify /path/to/skills

# Mount the virtual filesystem
skillfs mount /path/to/skills /mnt/skillfs --foreground
```

After a normal mount, agents read:

```text
/mnt/skillfs/skills/<skill-name>/SKILL.md
```

Unmount a foreground test mount with `Ctrl+C` or:

```bash
fusermount3 -u /mnt/skillfs
```

## Mount Layouts

### Normal Mount

Use separate directories for the source and the mountpoint.
SkillFS rejects a source below the mountpoint because the mount would
hide the source. This check also applies to symbolic links.

```bash
skillfs mount /path/to/skills /mnt/skillfs --foreground
```

Agents access skills under `<MOUNTPOINT>/skills`. Direct writes to the source
directory bypass SkillFS policy and audit, while writes through the mount pass
through to the source tree.

Use normal mount for local development, compatibility checks, and environments
where the source workspace is managed by another process.

### In-place Mount

In-place mount uses the same directory for source and mountpoint:

```bash
skillfs mount /path/to/skills /path/to/skills \
  --foreground \
  --security-mode \
  --audit-log /var/log/skillfs/audit.jsonl
```

SkillFS over-mounts the source directory, so normal userspace access goes
through FUSE policy and audit. In-place mounts do not add a `/skills` layer:

```text
/path/to/skills/<skill-name>/SKILL.md
```

Use in-place mount for production security integration. Tools that replace or
rename the mountpoint directory itself, such as workspace checkpoint or rollback
tools, must run before mounting or after unmounting.

### Managed Mount

`--managed` starts a detached supervisor that keeps the mount desired state as
mounted and remounts after unexpected worker exits:

```bash
skillfs mount /path/to/skills /mnt/skillfs --managed
skillfs stop /mnt/skillfs
```

`skillfs stop <MOUNTPOINT>` clears desired state, terminates the supervisor and
worker, and unmounts. It is idempotent and safe to run when the mount is already
stopped. Mount and stop require exclusive access to the managed instance.
Mount rejects an occupied endpoint and accepts an active instance only when the
requested mount options match. Stop leaves foreign mounts in place. If the
mount is busy, release the files or working directories holding it and run
`stop` again. The worker keeps its control socket and monitoring active until
FUSE unmounts. If the worker exits during backing cleanup, `stop` can release
the recorded bind mount and empty directory in the original mount namespace.
If startup was interrupted before SkillFS recorded their identities, inspect
the reported backing path, restore its previous mount and directory, and retry
`stop`.
Successful cleanup removes runtime state and any frozen mount
configuration. Manage an endpoint with one user, mount namespace and runtime
directory. Positional security TOML is frozen at startup. Reusing the instance
accepts the same TOML values. Reissue commands using a security file or external
decision command from the original working directory so relative paths retain
their meaning. To apply changes, stop and start the instance.

Stop older managed instances with their original binary before upgrading. The
new client refuses to unmount an unnamed FUSE endpoint. If one remains after
an upgrade, identify the old supervisor, worker and mount in their original
mount namespace. Stop the supervisor first to prevent a remount, retire the
verified worker and mount, then run `skillfs stop` to clear the stale state.

Managed mode also detects stale or dead FUSE endpoints after unexpected worker
termination, clears them, and remounts with bounded recovery retries. Default
foreground mounts are unchanged: they still exit and unmount on `SIGTERM` or
`Ctrl+C`.

### Mount Configuration

Aggregate explicit source directories with a TOML file, for example
`/path/to/skillfs-mount.toml`:

```toml
mountpoint = "/mnt/skillfs"
sources = [
  "/path/to/workspace/skills",
  "/path/to/managed/skills",
  "/path/to/bundled/skills",
]
```

```bash
skillfs mount --config /path/to/skillfs-mount.toml
```

Sources are ordered from highest to lowest precedence. The first source containing
a skill directory name wins as a whole, including scripts and resources; files
from shadowed skills are not merged. Duplicate names are logged with both paths.
The view is exposed at `/mnt/skillfs/skills`, and discovery advertises mounted
paths. The existing directory-name identity is retained; this does not implement
OpenClaw's frontmatter-name precedence rules.

Use regular files for `--config` and `skillfs-views.toml`. A symbolic link to
a regular file also works. SkillFS rejects a named pipe without waiting for a writer.
If you pipe configuration to `--config /dev/stdin` or use shell process
substitution (`<(…)`), save the configuration to a regular file first.

Supply `mountpoint` and at least one source or package. Use absolute paths
(no `~` or environment expansion). Sources must exist and be
readable; canonical duplicate roots are removed, preserving order. Sources and
the mountpoint must not contain one another. Invalid skills or a combined skill
count above the existing limit fail startup.

Multiple distinct sources automatically enable read-only mounting. A single
source remains writable unless `--read-only` is supplied. This configuration
always uses the flat output layout, retaining the existing flat and categorized
source scanning depth. Only the first source's `skillfs-views.toml` is used;
mounts do not update that file. Skills absent from every
view are included in the effective default view in memory; explicitly assigned
secondary skills keep their grouping. No source config merge,
automatic source discovery, or hot reload is performed. Remount after changing
the config, views, or skill membership; reads are not an immutable content
snapshot.

Mount configuration cannot be mixed with positional paths or security,
activation, installation, or layout options. The supported optional flags are
`--foreground`, `--managed`, `--allow-other`, `--read-only`, `--verbose`, and
`--log-file`. Existing positional `mount SOURCE MOUNTPOINT --config security.toml`
usage is unchanged for files without `sources`, `packages` or `mountpoint`.

To keep this mount running across launcher restarts, use the same TOML file
with `--managed`:

```bash
skillfs mount --config /path/to/skillfs-mount.toml --managed
```

At startup, managed mount-configuration mode freezes the resolved source paths
and their order, the mountpoint, the effective read-only setting (including the
multi-source requirement), and `--allow-other`. Worker recovery uses this saved
configuration, so editing or deleting the original TOML file does not redirect
or prevent recovery. Source contents are not frozen: each new worker reads the
current contents of those sources and the first source's `skillfs-views.toml`.

To apply mount-configuration changes, explicitly stop the existing instance
before starting it with the updated file. Use the old mountpoint for `stop` if
the file now names a different mountpoint:

```bash
skillfs stop /mnt/skillfs &&
  skillfs mount --config /path/to/skillfs-mount.toml --managed
```

An active managed instance created from a mount configuration is not updated
in place. A later request for the same mountpoint must match its source paths
and order, input mode (mount configuration or positional paths), and the
worker's effective settings. Both modes compare read-only access, `--allow-other`,
`--verbose`, and the `--log-file` path, including its `{pid}` template.
Spelling out a default such as `--skill-layout auto` in positional mode reuses
the instance. Stop the existing instance before changing its settings.

For OpenClaw, point the intended skill loader at the mounted `skills` directory
and verify actual loaded paths. Adding it as an extra directory alone does not
replace higher-priority original sources. Direct source access remains outside
this mount's coverage. To roll back, stop a managed mount with
`skillfs stop /mnt/skillfs`, or unmount a foreground mount with
`fusermount3 -u /mnt/skillfs`, then return to the existing single-source command.

### Mount Agent Plugins packages (Experimental)

Use a build with `[[packages]]` support to give a client a complete
Agent Plugins 1.0.0 directory. Released builds through v0.6.1 lack this
mount option. Save the following as `mount.toml`, replacing the paths with
your mountpoint and the directory containing `plugin.json`.

```toml
mountpoint = "/mnt/skillfs"

[[packages]]
root = "/srv/plugins/reports"
id = "reports"
```

```bash
skillfs validate --package /srv/plugins/reports
skillfs mount --config mount.toml --managed
ls /mnt/skillfs/plugins/reports
skillfs stop /mnt/skillfs
```

The read-only directory contains the original manifest, valid Skills and
their resources. SkillFS applies the usual read transforms to `SKILL.md`.
Top-level dot entries and extension directories are hidden. The mount
keeps the original bytes of a valid `mcp.json`, including any skipped
server entries. Review diagnostics before enabling a server in your client.
SkillFS starts no servers. Restart the mount to refresh discovery and JSON.
Reopen a file to read edits within the same Skill directory. Open handles
keep the transformed text they received at open. If you replace a Skill
directory or change its link target, SkillFS hides that Skill in both the
package and its flat projection. Remount to load the new directory.
Offline `skillfs explain --config` releases Skill directory handles as it
scans the package. The mount keeps one handle per accepted Skill. If startup reports
`Too many open files`, raise the open file limit or mount fewer packages.

A Skill directory link must resolve inside the package. SkillFS skips a
link to the `skills` directory itself or any of its ancestors, including
the package root. Other Skills remain available. Remove the skipped name
from `project` or correct the link before mounting.

Repeat `[[packages]]` for more plugins. Each `id` defaults to the manifest
name and must be a unique path segment. Package roots must be separate
from each other, sources and the mountpoint. Avoid hard links and bind aliases.
To mix legacy Skills with packages, add `sources` before the first package.
Only legacy sources supply views and an installation inbox. Package-only mounts
are read-only. This mode does not support in-place mounts or Skill activation.

For an agent that reads only the flat Skill tree, add this line under
`[[packages]]` in the example above if the package contains `skills/summarize`.

```toml
project = ["summarize"]
```

Run `skillfs explain --config mount.toml --skill summarize` to check the
package ID, version (when declared) and root. After mounting, read
`/mnt/skillfs/skills/summarize/SKILL.md` for the same transformed document as
in the package. Use the package view for links outside the Skill directory.
Omit `project` to keep all Skills in the package view only.

Use exact Skill directory names. Unknown or repeated names, conflicts with
legacy Skills or other projections, and the reserved name `skill-discover`
stop startup. Remove the conflicting selection and remount. Projections
follow the existing view configuration, stay read-only and reserve their
names until remount, including in the installation inbox.

## CLI Utilities

### explain

Inspect an existing [mount configuration](#mount-configuration), including a
single-source configuration, before mounting or when investigating precedence:

```bash
skillfs explain --config /path/to/skillfs-mount.toml
skillfs explain --config /path/to/skillfs-mount.toml --skill demo
skillfs explain --config /path/to/skillfs-mount.toml --skill demo --format json
```

These commands require a build containing `explain`; check availability with
`skillfs explain --help` when using an installed release. The configuration's
source and mountpoint paths follow the absolute-path rules above. `--skill`
matches the skill **directory name exactly**, not its frontmatter name; omit it
to report all discovered skills. Text is the default; `--format json` emits one
JSON object on stdout. Logs use stderr unless an explicit `--log-file` redirects
them to a file.

The `--config` target reads current files. A running worker may have loaded
different sources or views. Concurrent edits are not an atomic snapshot.
Diagnosis does not create a mountpoint, change configuration/source/managed
state, emit SLS operation records, or start a supervisor, watcher or FUSE session.
An explicitly requested log file still follows the existing create/append rules.
No stop or rollback operation is needed after diagnosis.

Processing order is fixed: parse configuration, validate and normalize **all**
sources, load skills in source order, apply package projections, then read
the first normalized source's
`skillfs-views.toml`. A blocker stops later phases. For example, an invalid later
source leaves no skill-loading evidence from earlier sources. Filtering is
applied after diagnosis and cannot hide an unrelated blocker. Earlier sources
win whole skills; shadowed broken copies keep the existing nonblocking behavior,
scan depth and load limits are unchanged, and canonical source aliases are
deduplicated. Complete reports sort skills by name and shadowed copies by source
precedence and path; incomplete reports retain only confirmed evidence.

| Exit code | Meaning |
| --- | --- |
| `0` | Complete diagnosis, including a completed scan with no exact-name match |
| `1` | Incomplete diagnosis, or an output error |
| `2` | Command-line usage error, such as combining both targets |

The configuration report uses the following JSON schema version 1 fields. Diagnostic failures after
argument parsing still emit the report, provided stdout can be written.

| Field | Meaning |
| --- | --- |
| `schema_version`, `target`, `status` | `1`, `"configuration"`, and `"complete"` or `"incomplete"` |
| `config_path`, `mountpoint`, `sources` | Input config path, normalized mountpoint (or `null`), and confirmed canonical source order |
| `phase`, `blocker` | Present on incomplete reports: `config`, `source_validation`, `source_loading`, `package_loading` or `views_loading`, with a contextual error |
| `requested_skill`, `selection_status` | Requested exact name (or `null`); `all`, `discovered`, `not_discovered` or `unknown` |
| `views` | First source's views `path`, `status`, and effective default view name (or `null`) |
| `skills` | Confirmed winners, filtered only after all diagnostic work |
| `skills[].selected`, `skills[].shadowed` | Copies with canonical `source`, `SKILL.md` `path`, `parse_status`, `parse_message` and `enabled` metadata |
| `skills[].effective_default`, `default_reason` | Boolean membership or `"unknown"`, plus the reason below |
| `skills[].configured_views`, `secondary_views` | All configured/secondary view names in configuration order, or `null` while unknown |

If validation rejects a package, `blocker` includes the first `reject-plugin`
message. Run `skillfs validate --package DIR --format json` to see all diagnostics.

For a projection, `selected.source` is the canonical package root. Both
configuration and supported runtime reports include `selected.package_id`
and the declared `selected.version` when present. Skills available only in
the package view have no flat selection.

Selected copies have `ok` or `degraded` parse status. Shadowed copies can also be
`error` or `unloadable`; an unloadable copy has `enabled: null`. Parse messages
are strings or `null`. `enabled: false` is metadata, not another visibility gate.
A known rejected identity can be `discovered` without a confirmed winner row.
`not_discovered` means the skill scan finished without a match, even if views
subsequently fail; an interrupted scan without a known match yields `unknown`.
It does not infer whether an undiscovered name was missing or ignored.

Views status is `unknown` until that phase runs, then `absent`, `loaded`, or
`invalid_or_unreadable`. Only genuine absence selects the existing no-views
behavior. Malformed files, permission failures and dangling views symlinks make
membership unknown. The report retains the source evidence and the command
exits with status 1. The same errors prevent a new mount.
Only the first source's file contributes; later files are never fallback views.

| `default_reason` | Effective default membership |
| --- | --- |
| `explicit` | Listed in the first view marked `default = true` |
| `unassigned` | Listed in no configured view; included automatically, even without a default view |
| `assigned_secondary` | Assigned only outside the effective default; excluded from its directory listing |
| `no_views_configuration` | Views file absent; all discovered skills are included |
| `unknown` | Diagnosis stopped before membership could be established |

Membership is not exclusive: a skill may belong to the effective default and
multiple secondary views simultaneously. Later views marked `default = true`
remain secondary. With no default view, explicitly assigned secondary skills
stay secondary and unassigned skills remain in the effective default.

#### Check which source wins for a duplicate skill

To verify source precedence on disk without creating a mountpoint or starting a
FUSE session, create a temporary Linux directory with two sources that each
provide `demo/SKILL.md`, write a mount configuration using absolute paths, and
compare the JSON output before and after reversing `sources`:

```bash
tmp=$(mktemp -d)
mkdir -p "$tmp/source-a/demo" "$tmp/source-b/demo"

cat > "$tmp/source-a/demo/SKILL.md" <<'EOF'
---
name: demo
description: Demo skill from source A
---
Body from source A.
EOF

cat > "$tmp/source-b/demo/SKILL.md" <<'EOF'
---
name: demo
description: Demo skill from source B
---
Body from source B.
EOF

cat > "$tmp/mount.toml" <<EOF
mountpoint = "$tmp/mnt"
sources = ["$tmp/source-a", "$tmp/source-b"]
EOF

skillfs explain --config "$tmp/mount.toml" --skill demo --format json

cat > "$tmp/mount.toml" <<EOF
mountpoint = "$tmp/mnt"
sources = ["$tmp/source-b", "$tmp/source-a"]
EOF

skillfs explain --config "$tmp/mount.toml" --skill demo --format json
rm -rf "$tmp"
```

Both commands exit `0` with `status: "complete"` and
`selection_status: "discovered"`. In the first report,
`skills[0].selected.source` is the canonical path to `"$tmp/source-a"` and
`skills[0].shadowed[0].source` is the canonical path to `"$tmp/source-b"` (with
their corresponding `SKILL.md` paths in `path`). After reversing `sources`,
`skills[0].selected.source` and `skills[0].shadowed[0].source` exchange places:
`"$tmp/source-b"` wins and `"$tmp/source-a"` moves into `shadowed[0]`.

#### Inspect the running mount

Use a Linux `--managed` mount with at least two distinct sources or at least
one `[[packages]]` entry. For package mounts with fewer than two sources,
start the mount and run the query with a build whose `skillfs explain --help`
mentions package support.
Query one exact skill name as the mounting user, in the same mount namespace
and with the same runtime directory.

```bash
skillfs explain --mountpoint /mnt/skillfs --skill demo
skillfs explain --mountpoint /mnt/skillfs --skill demo --format json
```

Pass the mount root or a symlink to it. The command can read the worker's
saved selection even when the worker is unresponsive. Looking up a path
inside the mount can still wait for the worker.

If A and B both provide `demo`, changing the TOML order to put B first can
make `--config` select B while the existing mount continues to serve A.
The report shows the worker's source selections and default `/skills` listing
at FUSE startup. Later changes to the source do not update the report.
A secondary skill can still be read by its known path.
If the winning `SKILL.md` is moved after startup, the report can still show
`selected` and the directory can still list the skill while opening its
manifest returns `ENOENT`. Read the file through the mount to check its contents.

The JSON report has `schema_version: 1`, `target: "runtime"`, `mountpoint`,
`instance_id`, and `requested_skill`. An `available` report (exit 0) includes
`worker.pid`, Linux process `worker.start_ticks`, kernel `worker.mount_id`,
and `effective_default`. For `selection_status: "selected"`, `selected` and
each `shadowed` entry identify a source root and manifest path in precedence
order. The generated `skill-discover` has status `virtual`. An absent name
has status `not_discovered`. Both have a null `selected` field.

The instance ID is stable at a given path. The worker generation can change
when the supervisor recovers or the mount is recreated. A stopped mount, an
older worker without runtime observations, or an unverifiable generation
returns `status: "unavailable"`, a reason and exit 1. Retry after a worker
transition. Restart an older mount with a binary whose `explain --help`
lists this option to enable runtime diagnosis. The kernel can reuse a mount ID.
Compare `pid`, `start_ticks`, and `mount_id` together to distinguish generations.
Renaming the mountpoint's parent can leave the mount serving files while a
query at its new path returns `unavailable`.

#### Compare configuration with the running mount

The bundled `skillfs-mount` skill includes a read-only standard-library helper
that runs both `explain` queries for one exact skill name, uses the mountpoint
reported by the configuration query, and compares the version 1 JSON reports.
It never mounts, stops, restarts, or modifies files.

```bash
python3 <skill_dir>/scripts/compare_skill_sources.py \
  --config /path/to/skillfs-mount.toml --skill demo
python3 <skill_dir>/scripts/compare_skill_sources.py \
  --config /path/to/skillfs-mount.toml --skill demo --format json
```

Pass `--skillfs /path/to/skillfs` when the binary is not on `PATH`. `--skill`
must match the skill directory name exactly. The output shows each side's
selected copy (source, package ID and version when present, and `SKILL.md`
path), whether it is listed in the default `/skills` directory, and next steps.

The text report escapes control characters and doubles each backslash.
Parse the output of `--format json` to get the original values.

| Verdict | Meaning and next check |
| --- | --- |
| `match` | Both sides agree on selection and default listing. If neither side discovered the skill, check its exact directory name and the configured sources. If both selected a copy, read the mounted `SKILL.md` to verify content. Matching selections do not establish that the agent loaded the skill. |
| `visibility_only` | Selected copy matches; only default listing visibility differs. Check the first source's `skillfs-views.toml` and default view. Views are read at mount startup, so a changed views file requires stopping and mounting again. |
| `selection_changed` | Configured and worker selections differ, including a source order, package ID, or package version change. Check current `mount.toml` settings; if the current configuration is intended, stop the managed mount and mount again. |
| `unknown` | The configuration report is incomplete or failed, the runtime report is `unavailable`, the entry is generated (`virtual`, such as `skill-discover`), or a report is incompatible or unreadable. No match or mismatch verdict is given. |

Exit codes: `0` for `match`, `visibility_only`, or `selection_changed`; `1` for
`unknown` (including failed or unverifiable queries); `2` for command-line
usage errors. A stopped mount returns `unavailable` and is `unknown`, not an
empty selection. Two successful reports both reporting `not_discovered` mean
that neither side selected a copy. The helper is read-only and does not
automatically restart the mount.

### validate

```bash
skillfs validate /path/to/skills
skillfs validate /path/to/skills --format json
```

`validate` reports successful, degraded, and failed skill parses. Parse
failures are included in the status summary and produce a non-zero exit code;
degraded-only skills are reported but keep exit code 0.

An existing source directory that contains no skills is not an error: the
command exits 0 and reports `total: 0`. A missing path, or a path to a regular
file, exits 1 before any JSON report is written. A CI job that checks only the
exit status therefore cannot tell an empty source from a healthy one. Assert on
the report instead:

```bash
skillfs validate /path/to/skills --format json \
  | jq -e '.total > 0 and .failed == 0 and .degraded == 0'
```

The filter accepts a healthy non-empty source. It rejects an empty source, a
warning-only source whose skills are degraded, and a source with a failed
skill.

Load failures and parse failures are both counted in `failed` and both are
listed under `errors` in JSON output, with a `status` field that distinguishes
them:

| `status` | Meaning |
| --- | --- |
| `load_error` | The file could not be loaded, for example an unreadable file, content that is not valid UTF-8, or a file over the size limit. The entry carries no `name` because the skill was never registered. |
| `error` | The skill loaded but its `SKILL.md` failed to parse, for example malformed YAML frontmatter. The entry carries the skill `name` (falling back to the directory name when the frontmatter has none). |

Degraded skills appear under `warnings` with `status: "degraded"` and are not
counted in `failed`.

In `SKILL.md`, `## Parameters` and `## Returns` headings accept an optional
closing sequence of `#` characters, such as `## Parameters ##` or
`## Returns #`. Separate that sequence from the title with a space or Tab;
only spaces or Tabs may follow it. Contract entries under these headings
are parsed normally, and malformed bullets produce a warning and a
`degraded` status.

In JSON output, error and warning entries include a `path` field so consumers
can locate the exact offending skill file.

#### Validate an Agent Plugins package (Experimental)

`--package` requires a `skillfs` build newer than `v0.5.9` (`skillfs/v0.5.9`
and earlier support only the `skillfs validate <SOURCE>` mode), and you can
check your build with `skillfs validate --help`.

Use the package root that contains `plugin.json`.

```bash
skillfs validate --package /path/to/package
skillfs validate --package /path/to/package --format json
```

The command validates Agent Plugins 1.0 manifests, discovers valid skills and
MCP server configurations, and reports diagnostics. It runs offline and leaves
the package files untouched. MCP validation checks configuration without
starting servers or connecting to endpoints.

SkillFS reports `skip-skill` for a link under `skills/` that resolves to
`skills/` or one of its ancestors. It also reports a missing `SKILL.md` in
an empty direct child directory with a UTF-8 name. A nonempty directory
without `SKILL.md` can hold shared resources, so SkillFS ignores it.
Valid sibling skills remain available.

For stdio servers, each `env` key must be nonempty and must exclude `=` and NUL.
SkillFS reserves `PLUGIN_ROOT` and `PLUGIN_DATA`. If a key violates these rules,
SkillFS skips that server and reports the key in `diagnostics`.

The validator caps each `plugin.json`, `mcp.json`, and `SKILL.md` file at 1 MiB.
It checks `${PLUGIN_DATA}` paths against a virtual data root, and the MCP
consumer must enforce containment in the actual data directory at runtime.
For skill frontmatter, this experimental validator uses `serde_yaml` and
treats explicit YAML scalar tags such as `!!int 42` as literal strings.

Exit code 0 means the package root and manifest were accepted. The report may
still contain warnings, disabled components, or skipped skills and servers.
Exit code 1 means the package was rejected. With `--format json`, both cases
produce a report with `accepted` and `diagnostics`.

### Run plugin tools from a shell (experimental)

A shell agent can run tools from a trusted local stdio server as commands.
This Linux workflow requires FUSE 3, Bash, a build with `skillfs tools` and
a separately installed [mcpfs-fusefs](https://github.com/openai/mcpfs/tree/48b359f59fb58b7d679594d42dadaa205fd2e62c)
on `PATH`. Use only packages and servers you trust. Selecting a server runs
its code with your account and inherited environment, independently of Skill
activation. Review its `mcp.json` entry and dependencies first.

Use an existing empty mountpoint for each server and a persistent data
directory per installed package. Keep both outside the package and separate
from each other. SkillFS creates the data directory if needed, sets
`PLUGIN_DATA` to that directory and uses the resolved package path for
`PLUGIN_ROOT` and the default working directory. A failed server leaves
other tool mounts running.

#### Find a local plugin with Agentlas-OS

Use the [Agentlas-OS](https://github.com/agentlas-ai/Agentlas-OS/tree/914bc10a24909cef8ccf5097e4860855c218dddd)
package to read a Skill and search for installed plugins. This example
uses a [SkillFS development build](https://github.com/agentic-os-org/ANOLISA/tree/ef1983d49fa28f1fb185efd5ed8c7283819383b7/src/skillfs).
You need Python 3.9 or later, curl, tar, sha256sum and two Bash terminals.
Both mounts must permit execution.

In the first terminal, download the archive (about 145 MiB). Check its
SHA-256 digest before you extract it.

```bash
work=$(mktemp -d "$HOME/agentlas.XXXXXXXX") && cd "$work"
rev=914bc10a24909cef8ccf5097e4860855c218dddd
digest=3a0fed0d8b743d19b34de49a1852b4acbe5af65255c8846f342cddcf177b3547
mkdir source view mcp
curl -fsSL "https://codeload.github.com/agentlas-ai/Agentlas-OS/tar.gz/$rev" -o plugin.tar.gz &&
  printf '%s  plugin.tar.gz\n' "$digest" | sha256sum -c - &&
  tar -xzf plugin.tar.gz --strip-components=1 -C source
skillfs validate --package source
```

Check that the report lists `agentlas` and `hephaestus-network`. Mount
the package with the `agentlas` Skill in the flat view.

```bash
cat > mount.toml <<TOML
mountpoint = "$PWD/view"
[[packages]]
root = "$PWD/source"
project = ["agentlas"]
TOML
skillfs mount --config mount.toml --managed
head view/skills/agentlas/SKILL.md
cat view/plugins/hephaestus/mcp.json
```

The Skill starts with `name: agentlas` in its header. Check that
`hephaestus-network` runs `./bin/hephaestus mcp serve`. Start the
server in the foreground. Keep this terminal open.

```bash
printf 'cd %q\n' "$PWD"
skillfs tools "$PWD/view/plugins/hephaestus" hephaestus-network "$PWD/mcp" \
  --data-dir "$PWD/data"
```

In the second terminal, run the `cd` command that the first terminal
printed. When `mcp/tools` appears, list the tools and search for
`hephaestus` locally.

```bash
ls mcp/tools
mcp/tools/agentlas_resolve_plugins --help
printf '%s\n' '{"need":"hephaestus","use_hub":false}' | mcp/tools/agentlas_resolve_plugins
```

With only this plugin installed, the JSON result shows `local.count` of
`1` and `hub.status` of `skipped`. Unmount the tools before you stop
the package mount.

```bash
fusermount3 -u -- "$PWD/mcp"
skillfs stop "$PWD/view"
```

Help reads the tool description without calling it. The tool writes the
result to stdout and returns a nonzero status on error. The backend may
also expose its own `resources/` and `skills/` beside `tools/`. Those files
remain outside SkillFS discovery and activation. Unmounting ends the
foreground session. Restart it to refresh the catalog.

### list and classify

```bash
skillfs list /path/to/skills
skillfs list /path/to/skills --enabled-only
skillfs classify /path/to/skills --primary-count 6
skillfs classify /path/to/skills --dry-run
skillfs classify /path/to/skills --diff /path/to/candidate.toml
```

`list` reports discovered skills and metadata. `classify` generates or previews
`skillfs-views.toml`; the first N skills go to the default view and the rest go
to a secondary view.

Use `--diff` for a read-only configuration preview. SkillFS compares the
existing `skillfs-views.toml` and the candidate over the same source scan.
The preview shows how these files would change visibility in the default and
named secondary views. If the scan reports a load error, `--diff` exits
with status 1 and prints no preview. Correct the reported problem and
run the command again. Ordinary `classify` and `--dry-run` still warn
and continue with the skills that loaded.

To choose which skills to keep in the default view, use the `skillfs-mount`
skill's `skill_usage_from_session_logs.py` report on OpenClaw logs. The script
in this source tree counts both shell references such as
`cat skills/triage/SKILL.md` and native `read` requests for
`skills/<name>/SKILL.md`. It uses `path`, or `file_path` if `path` is absent.
Reading `docs/soft-skills/communication/SKILL.md` adds no calls. Counts
estimate usage from requests, even if a read later fails. The script shipped
with v0.6.1 only checks shell commands.

The report lists JSON `by_session` entries by agent ID, then by session
filename, both in ascending, case-sensitive order. The workspace summary
uses the agent's workspace from `openclaw.json` when configured. Otherwise
it shows the first known `cwd` in filename order. Each session keeps its
own `cwd` when present.

For JSON export with the script in this source tree, set `--output` to a
separate report file. The script replaces an existing report but rejects
`openclaw.json`, session logs and links to those inputs, including a hard
link to a log rotated during the scan. If the script reports a conflict,
choose a different output file and run it again.

For copilot-shell chat logs, `skill_usage_from_chat_logs.py` ranks skills by
decreasing call count, then by ascending name before applying `--top N`
(default: 50). The optional `--all-tools` list uses the same rule separately.
If a discovered chat log cannot be opened or read completely, the script
names it on stderr, reports totals for fully read sessions and exits with
status 1. If no session can be read, it omits the totals.

## Views and Discovery

`skillfs-views.toml` in the source directory controls visibility:

```toml
[[view]]
name = "major"
default = true
description = "Core skills shown directly in /skills"
skills = ["github", "notion", "slack"]

[[view]]
name = "other"
default = false
description = "Additional skills accessible through skill-discover"
skills = ["apple-notes", "blogwatcher"]
```

Use only `view` at the top level. Each `[[view]]` accepts `name`, `default`,
`description` and `skills`. If a key is unknown, `skillfs mount` fails.
Correct or remove the key before you mount the source.

The default view appears directly in the mounted skill view. Secondary views
are listed by the virtual `skill-discover` skill, whose `SKILL.md` includes the
skill names and source paths. When security activation is enabled,
`skill-discover/SKILL.md` lists skills with a readable activation and takes
each description from the approved version. Secondary-view `source_path`
values point to the readable SkillFS view by default.

In the Hermes layout, use the Skill directory name in each view. For
`apple/notes/SKILL.md`, use `notes`. The category stays visible when
a secondary view hides the Skill from directory listings. The virtual
`skill-discover` keeps the category in the path under `--skill-discover-root`.
Hermes reserves the top-level name `skill-discover` for the generated
`SKILL.md`. If a physical category has this name, its contents are hidden
from discovery and direct reads through the mount. Rename the category
in the source and remount to expose its Skills.
The reserved `.skill-meta` directory stays hidden from ordinary callers.
A direct `stat` on this directory returns `ENOENT`, including at the skills root.

Skills not assigned to any view are included in the effective default view
in memory. Mounting does not rewrite `skillfs-views.toml`; edit it explicitly
to persist assignments and remount to apply changed view configuration.

## Read and Write Semantics

| Operation | Behavior |
| --- | --- |
| `readdir` | Controlled by views and runtime activation state |
| Read `SKILL.md` | Serves compiled content by default and raw content when no transform is enabled. The daemon reads regular manifests below the selected source or snapshot, including when refreshing discovery after writes or renames. |
| Read ordinary files | Passes through to the physical source tree |
| Write `SKILL.md` | Writes through and reparses the store |
| Write ordinary files | Writes through without changing skill metadata |
| Rename skill directory | Uses the directory name as the authoritative key |
| Read or create a symlink | The target must be relative. Leading `..` steps may ascend within the skill. A `..` after a named component is rejected because that component can itself be a symlink. This applies to pre-existing links too. |
| Create a hardlink | Restricted to ordinary files within the same skill |
| `user.*` xattr | Conservative passthrough on ordinary paths |

In the flat layout, use a skill directory name that does not start with a dot.
SkillFS rejects a leading dot on creation or rename because discovery skips
these directories. Configured installer staging roots are an exception.
Ordinary file and directory names inside a skill can still start with a dot.

Installer staging and pending-install roots must be directories. When reading mounted files or listing a staging directory, the daemon follows no directory links beneath the configured source. Discovery also requires `_category.yaml` to be a regular file and uses the directory name if the metadata is unavailable.

In-place authoring supports newly created skill directories. A fresh directory
does not expose a phantom `SKILL.md` before the manifest exists; once
`SKILL.md` is written, SkillFS reparses it and exposes the compiled view.
Pending or direct-final installs can preserve ordinary top-level skill
directory metadata such as mode, timestamps, and ownership. `.skill-meta/**`
remains restricted to trusted metadata paths.

Without security integration, skills read from the live source tree. When
security activation is enabled, visibility is constrained by the active
mapping:

- current: read from the live source tree, for example through the legacy
  decision-command resolve path;
- fallback: read from a trusted snapshot under `.skill-meta`;
- hidden: hide the skill from ordinary callers.

In activation file mode, activation JSON expresses fallback and hidden states.
It does not write current/live state. If a skill has no activation JSON or
activation xattr in this mode, SkillFS treats it as hidden by fail-safe default.

### Permission Sources

Visibility decides **which** content is read; permissions decide **whether** it
can be read or written. Since 0.4.0 the two are resolved from different sources:

| Operation | Permission source |
| --- | --- |
| Agent-visible read | The activated target's own permissions — for fallback, the snapshot's |
| Write | The live source's permissions |

A skill can therefore be readable through its snapshot while its live source is
not writable. If you relied on reads following live-source permissions before
0.4.0, review the permission bits on your snapshots.

## Read-Time Transforms

After the activation target is resolved, `SKILL.md` bytes pass through an
ordered transform pipeline before an agent sees them:

1. The **directive** stage runs the conditional compiler (`@if` / `@else` /
   `@endif` plus heuristic command normalization). It is enabled by default;
   when present it always runs first, so output is unchanged from earlier
   releases. Disable it with `[transforms.directive] enabled = false`.
2. The optional **OS adapter** stage runs second and only on `SKILL.md`. It
   rewrites distribution-specific literals between Ubuntu/Debian and
   Alinux/Anolis conventions.

When uv is available, heuristic normalization preserves `pip install --user`
and `pip3 install --user`: uv does not support pip's user-site installation mode.
The flag may precede or follow package names and descriptor redirections such
as `2>&1`. Ordinary pip installs can still be rewritten to `uv pip install`,
including neighboring shell commands, inline code in lists or prose, and commands
followed by parenthetical notes. Each inline code span is inspected separately.
Interpreter-specific `python -m pip` calls remain unchanged. Unfinished arguments,
line continuations, and command substitutions also keep the original pip invocation.
For example, SkillFS preserves both `echo $(pip install requests)` and
`pip install $(cat reqs)`.

Pip is also preserved when `PIP_USER` is present in the mount-startup environment
snapshot or referenced before the invocation on the same line, including
`PIP_USER=1 pip install requests` and `export PIP_USER=1; pip install requests`.
This check is conservative: it preserves pip even for empty or false values and
after overrides or `unset`, without evaluating shell state. Remount after
changing the mount process's environment. Assignments on earlier document lines
are outside this check.

Known pip-only options `--root`, `--report`, `--platform`, `--implementation`,
`--abi`, and `--upgrade-strategy` also preserve pip, with both `--option value`
and `--option=value` spellings. For example, `pip install --root=/tmp/rootz requests`
stays unchanged. pip options that `uv pip install` rejects also preserve pip:
`-I`/`--ignore-installed`, `--no-warn-script-location`, `--no-warn-conflicts`,
`--root-user-action`, `--prefer-binary`, `--progress-bar`, `--timeout`,
`--retries`, `--resume-retries`, `--proxy`, `--client-cert`, `--exists-action`,
`--no-input`, `--src`, `--no-clean`, `--log`, `--global-option`, `--use-pep517`,
`--check-build-dependencies`, `--require-virtualenv`,
`--no-python-version-warning`, `--use-feature`, `--use-deprecated` and `--debug`.
These options are checked within each invocation's arguments;
ordinary installs in neighboring commands can still use uv.

Python can create several environments in one invocation. SkillFS keeps
`python3 -m venv build test` unchanged because `uv venv` accepts one target
directory. Each invocation is checked separately. For example,
`python -m venv --prompt 'CI job' .venv` has one directory and can still use uv.
Rewritten `python -m venv` and `virtualenv` calls use `uv venv --allow-existing`,
so running a setup step again keeps the existing environment as Python does;
plain `uv venv` replaces it or fails, depending on the uv version. Calls that
carry `--clear` keep plain `uv venv --clear`, because uv before 0.8.0 ignores
`--clear` when `--allow-existing` is present.

When heuristic normalization selects Yarn, only a bare `npm install` is rewritten
to `yarn install`. Install commands with package names, flags, or redirections
remain unchanged: Yarn uses `add` for new dependencies and does not share all npm
options. For example, `npm install lodash` stays as written; use an explicit
Yarn command in the skill when that is required.

SkillFS keeps `npm run` and `npm test` when the command uses `--` to forward
arguments. For example, `npm run build -- --mode local` passes `--mode local`
to the script. Replacing npm with pnpm or modern Yarn can pass an extra `--`
to the script and cause its option parser to ignore the requested mode.
SkillFS also keeps npm when an option follows the script name, such as
`npm run lint --if-present`: npm reads it as its own setting, while pnpm and
Yarn pass it to the script.
Other commands on the same line are checked separately.

Both stages are optional: you can run both, directive-only (the default),
adapter-only (directive disabled), or neither — an empty pipeline serves the
selected raw bytes unchanged. Initialization diagnostics report the actual
enabled stage list.

| Directive | OS adapter | Agent-visible `SKILL.md` |
| --- | --- | --- |
| enabled (default) | disabled (default) | Legacy compiler output |
| enabled | enabled | Compiler output, then OS adaptation |
| disabled | enabled | OS adaptation of raw selected bytes |
| disabled | disabled | Raw selected bytes |

The pipeline only affects the bytes an agent reads. Source files, trusted
snapshots, activation metadata, and the rule artifact are never modified.
Hidden skills stay hidden and never enter the pipeline; a fallback read is
transformed from the trusted snapshot and never falls back to the live source.
The same pipeline and activation ordering applies to flat `<skill>/SKILL.md`
and Hermes `<category>/<skill>/SKILL.md` layouts. A snapshot read resolves,
reads, and transforms only the selected snapshot; if snapshot target parsing or
resolution fails, or its `SKILL.md` cannot be read, the operation returns an
error (`ENOENT` at the virtual read boundary) and never retries the live source.
`getattr` size, partial reads, and full reads always agree on the transformed
bytes. Only `SKILL.md` is adapted — other Markdown, shell, Python, and config
files pass through untouched.

Command availability for the directive stage is captured at mount startup. On
Linux it checks executable files on `PATH` directly, without requiring `which`
or executing the detected commands. Executable symlinks and relative/empty
`PATH` entries follow normal lookup locations; directories, broken links and
files that the effective user cannot execute do not count. If `PATH` is unset,
the platform default search path is used. The existing fixed
command allowlist is unchanged. Remount after changing `PATH` or installing a
command; this does not add per-read environment probing.

### Disabling the Directive Stage

The directive/compiler stage stays enabled unless explicitly turned off:

```toml
[transforms.directive]
enabled = false
```

An absent `[transforms.directive]` section keeps directive compilation enabled,
so existing configurations are unaffected. Disabling it only affects the
compiler stage; the OS adapter remains independently opt-in.

### Enabling the OS Adapter

The OS adapter is disabled by default and configured through the existing
`--config <PATH>` TOML file (no extra CLI flags). When enabled without a
`rules_path`, it uses the built-in catalog:

```toml
# /etc/skillfs/skillfs-security.toml
[transforms.directive]
enabled = true

[transforms.os_adapter]
enabled = true
target_os = "alinux" # auto | ubuntu | alinux
# rules_path = "/etc/skillfs/ubuntu-alinux.custom.yaml"
```

```bash
skillfs mount /path/to/skills /mnt/skillfs \
  --config /etc/skillfs/skillfs-security.toml
```

SkillFS ships a **built-in 311-rule Ubuntu/Alinux catalog** embedded in the
binary from the repository asset, so the adapter works in source builds, RPMs,
and containers without a separate file. It stays opt-in. The catalog contains
257 `auto_apply: always` rules and 54 `auto_apply: never` protection rules,
producing 223 active substitutions toward Alinux and 192 toward Ubuntu.
High-confidence rules are applied; medium- and low-confidence rules remain
protection-only.

- `target_os = "auto"` reads the exact `/etc/os-release` `ID` once at mount
  startup — `ubuntu`/`debian` map to Ubuntu, `alinux`/`anolis` map to Alinux.
  Detection is fail-closed: `ID_LIKE` is not consulted, so RHEL-family
  derivatives (Rocky, AlmaLinux, CentOS, …) are not silently treated as Alinux,
  and unrecognized hosts reject the mount. Set `ubuntu` or `alinux` explicitly
  on other distributions.
- `rules_path` is an optional external override. Omit it to use the built-in
  catalog; set a non-empty path to load an external read-only artifact instead.
  A present-but-blank path is rejected, not treated as the default. SkillFS
  loads and validates the chosen artifact once at startup; the per-read path
  performs only in-memory substitution and never parses YAML, reads
  `/etc/os-release`, spawns processes, or makes network/LLM calls.
- TOML controls which stages run, the target OS, and the rule artifact. The YAML
  artifact controls individual mappings and eligibility. There is no per-rule
  TOML switch.

### Enabling Protected Rules and Adding Custom Rules

The rule artifact — built-in or external — is a top-level YAML sequence. Each
rule declares the literal for each OS side, a `direction`, and a required
`auto_apply` flag:

```yaml
- ubuntu: "apt-get install -y "
  alinux: "dnf install -y "
  direction: bidirectional          # bidirectional | ubuntu_to_alinux_only | alinux_to_ubuntu_only
  match: literal                    # literal | token — optional, defaults to literal
  auto_apply: always                # always | never — REQUIRED
```

`rules_path` is a **complete replacement**, not an overlay. To retain all
built-in mappings and customize only selected entries, copy the repository asset
from a source checkout:

```bash
cp src/skillfs/crates/skillfs-core/assets/ubuntu-alinux.yaml \
  /etc/skillfs/ubuntu-alinux.custom.yaml
```

Then set `rules_path = "/etc/skillfs/ubuntu-alinux.custom.yaml"` in the TOML
configuration. An absolute path avoids dependence on the mount process working
directory.

To opt a protected medium- or low-confidence rule into local policy, change its
`auto_apply` value in the copied artifact. For example:

```yaml
- ubuntu: "ufw"
  alinux: "firewalld"
  direction: ubuntu_to_alinux_only
  auto_apply: always
  confidence: low
  notes: "enabled by local policy"
```

Append complete entries to define local mappings:

```yaml
- ubuntu: "acme-agent-dev"
  alinux: "acme-agent-devel"
  direction: bidirectional
  auto_apply: always
  confidence: high
  notes: "local package mapping"
```

`ubuntu`, `alinux`, `direction`, and `auto_apply` are required.
`match` is optional; `confidence` and `notes` are optional inert annotations.
The external file must also retain any built-in rules you still want: SkillFS
does not merge it with the embedded catalog. Rules are loaded once when the
mount starts; remount after editing the file. There is currently no catalog
overlay, hot reload, per-rule identifier, or export command.

- `auto_apply` is required on every rule, including external override artifacts;
  only `auto_apply: always` rules are applied, and only in a direction the
  resolved target allows. An artifact that omits `auto_apply` is rejected with an
  error naming the rule index.
- `confidence` and `notes` are accepted as annotations with no behavior —
  eligibility is governed solely by `auto_apply`.
- `match` defaults to `literal`, preserving substring matching for existing
  artifacts. `match: token` requires ASCII-alphanumeric boundaries at
  alphanumeric source edges in both directions: `cron` matches at EOF or before
  whitespace/newlines/punctuation, but not inside `micron`, `crontab`,
  `cronutils`, or `cron2`.
- Substitution is a single non-cascading pass; at each position the longest
  matching pattern wins, so overlapping patterns never chain and file order does
  not affect the result.
- Ineligible patterns (`auto_apply: never`, identity, or direction-disallowed)
  still match and are emitted unchanged, protecting their whole span so a shorter
  eligible rule cannot rewrite inside them. Protection is deduplicated by
  `(source, match)`: a substitution removes protection only for the same source
  and mode. Different modes coexist; substitution wins only when its own mode
  matches the input, otherwise matching protection still preserves the span.
- A many-to-one forward mapping must resolve reverse ambiguity explicitly: mark
  one pair `bidirectional` (canonical reverse) and the alternates
  `ubuntu_to_alinux_only`. SkillFS checks active mappings in
  both directions at startup, regardless of `target_os`. Each source can
  have at most one active mapping per direction.

When enabled, a missing/unreadable external `rules_path`, a blank `rules_path`,
malformed YAML, a missing or invalid `direction`/`auto_apply` value, an invalid
`match` value, duplicate or ambiguous patterns, or an unrecognized
`target_os = "auto"` host reject the mount before it starts with an actionable
error.

## Security Integration

### Activation File Mode

Use activation file mode when an external daemon receives SkillFS mutation
events, scans the source tree, and writes activation metadata:

```bash
skillfs mount /path/to/skills /mnt/skillfs \
  --foreground \
  --security \
  --activation-mode file \
  --notify-socket "$XDG_RUNTIME_DIR/agent-sec-core/daemon.sock" \
  --activation-events-log /var/log/skillfs/activation-events.jsonl \
  --activation-reload-mode poll
```

Flow:

```text
Agent or installer writes through SkillFS
  -> SkillFS sends a notify event
  -> Skill Ledger scans and writes activation state
  -> SkillFS reloads activation state
  -> the skill becomes live, fallback, or hidden
```

In `.skill-meta/activation.json`, set a snapshot `target` to
`.skill-meta/versions/<version>.snapshot`. SkillFS hides the skill if the
path contains a `.` or `..` component, a repeated slash, or a trailing slash.

`--activation-reload-mode poll` requires `--notify-socket` or
`--activation-events-log`, because SkillFS needs a trigger source for polling.

In poll mode, the watcher hides the skill when it detects removal of
`.skill-meta/activation.json` unless a valid activation xattr supplies the
target. The hide event is `activation_invalid_hidden`. Restore a valid snapshot
target to make the skill visible again without remounting. Open file handles
keep their original snapshot.

`--notify-socket` points at a socket the **external daemon** listens on, not one
SkillFS creates. In a joint deployment with Skill Ledger this is the
agent-sec-core daemon endpoint, which defaults to
`$XDG_RUNTIME_DIR/agent-sec-core/daemon.sock` and can be overridden with
`AGENT_SEC_DAEMON_SOCKET`. Note that a failed notify delivery is only a warning
and never stops the FUSE service, so pointing at the wrong path shows up as
skills staying hidden rather than as an obvious error.

For in-place activation and notify mounts, set `--ledger-backing-root` to a
daemon-visible backing source path and enable the authenticated resolver.
Notify v2 carries canonical identity only, so startup rejects an in-place
notify configuration that omits authenticated control-peer configuration. The same resolver
requirement applies to an out-of-place notify mount whenever it explicitly
configures `--ledger-backing-root`:

```bash
skillfs mount /path/to/skills /path/to/skills \
  --security-mode \
  --security \
  --activation-mode file \
  --notify-socket "$XDG_RUNTIME_DIR/agent-sec-core/daemon.sock" \
  --trusted-peer-exe /usr/bin/python3.11 \
  --ledger-backing-root /run/user/$UID/skillfs-ledger/source
```

Avoid `/tmp` and `/var/tmp` for daemon integration paths when the daemon runs
with `PrivateTmp=true`; those paths are invisible to the daemon and rejected by
startup validation.

### Control Socket

The trusted control socket is the preferred production path for activation
writes and for the read-only resolver query:

```bash
skillfs mount /path/to/skills /mnt/skillfs \
  --security \
  --activation-mode file \
  --control-socket /run/skillfs/control.sock \
  --trusted-peer-exe /usr/bin/python3.11
```

The socket requires `--security --activation-mode file`, is mutually exclusive
with `--decision-command`, and requires exactly one peer authentication mode.
The host mode uses Linux peer credentials and executable identity checks.

The packaged AgentSecCore daemon starts the Skill Ledger worker with
`sys.executable`, which resolves to `/usr/bin/python3.11`; the worker is not a
`/usr/bin/skill-ledger` executable. For a custom virtual environment, run the
following with the exact interpreter that starts the daemon and configure the
real path it prints:

```bash
/path/to/ledger/python -c 'import os, sys; print(os.path.realpath(sys.executable))'
```

This M1 executable gate trusts that Python interpreter, not a particular
module. Keep SkillFS and the Ledger worker in the same UID/security domain and
account for the fact that another process under that UID using the same
interpreter also satisfies the executable identity check.

#### Endpoint and priority

The control plane is opt-in and authenticated. The endpoint is resolved by
priority:

1. CLI `--control-socket <PATH>`
2. `[control_socket].path` in the config file
3. the default per-user endpoint `/run/user/<uid>/skillfs/control.sock`

Use a dedicated directory for the control socket. Before binding, SkillFS
creates missing directories with mode `0700`. If the parent already exists,
SkillFS checks its owner and sets its mode to `0700`. This change persists
after unmount. Startup fails if another user owns the parent or SkillFS
cannot secure it. The socket has mode `0600`.

An executable peer with no explicit path uses the default endpoint; HMAC mode
requires an explicit path. An explicit path with no peer mode is a
configuration error; neither leaves the control plane off. The default endpoint
never falls back to `/tmp` or `/var/tmp` — if
`/run/user/<uid>` is unavailable, startup fails with an actionable error and
you must pass `--control-socket` explicitly. A second instance never unlinks an
active endpoint; only a confirmed-stale socket that SkillFS owns is reclaimed.

No `register`, `mountId`, or `generation` handshake is required — the endpoint
is stable per UID and the resolver is queried directly.

#### Container HMAC profile

The SkillFS side can use the HMAC profile when a trusted peer runs in a
separate PID or mount namespace. Both processes must read the same secret from
private files mounted only into the trusted containers:

```bash
skillfs mount /var/lib/skillfs/source /var/lib/skillfs/shared/mount \
  --foreground --allow-other \
  --security --activation-mode file \
  --notify-socket /run/anolisa/peer/notify.sock \
  --notify-auth-key-file /run/anolisa/auth/skillfs.key \
  --control-socket /run/anolisa/skillfs/control.sock \
  --trusted-peer-key-file /run/anolisa/auth/skillfs.key
```

The secret file must be an absolute, nonblocking, no-follow regular file owned
by the effective user, grant no group or other permissions, and contain
32–4096 raw bytes. FIFO and other non-regular candidates fail startup without
blocking. HMAC mode does not fall back to executable or plain authentication.
After mutual authentication, session-bound tags protect both raw business
requests and responses before either side interprets them.
For authenticated notify, the daemon socket must be owned by SkillFS's
effective UID, grant no group or other permissions, and live directly under an
owner-matched directory that also grants no group or other permissions; `0700`
is the recommended directory mode. The compatible agent-sec-core listener
creates that endpoint with mode `0600`; SkillFS checks these properties before
every connection. This initial profile therefore requires SkillFS and
agent-sec-core to run with the same effective UID. Mount the runtime socket
volume read-write only into the trusted containers. A negative-test workload
may receive it read-only, but never with permission to replace socket entries.
SkillFS and a resolver peer must see the physical source at the same absolute
path because the resolver continues to return `transport: shared_path`. Do not
mount the source or Secret into the workload container.

This repository change implements only the SkillFS server/client surfaces. It
does not configure or implement agent-sec-core. The peer-side behavior is the
proposed contract in
[Container Peer Authentication](../../../../src/skillfs/docs/design/container-peer-authentication.md)
and remains subject to sec-core maintainer confirmation. Until that follow-up
lands, use the independent probe and
[unilateral validation plan](../../../../src/skillfs/docs/testing/container-peer-authentication-unilateral-validation.md)
instead of treating sec-core integration as available.

Supported JSONL request examples:

```json
{"schemaVersion":"1","method":"ping"}
{"schemaVersion":"1","method":"status"}
{"schemaVersion":"1","method":"meta.writeActivation","skillName":"demo-weather","activation":{"schemaVersion":1,"target":null}}
{"schemaVersion":"1","method":"meta.setActivationXattr","skillName":"demo-weather","activation":{"schemaVersion":1,"target":null}}
{"schemaVersion":"1","method":"skill.resolveLiveSource","canonicalSkillDir":"/path/to/skills/apple/apple-notes"}
```

#### `skill.resolveLiveSource`

A read-only query that maps a canonical Skill directory to its physical
live/backing source. The only business parameter is `canonicalSkillDir`. It has
three distinct outcomes:

- **`managed=true`** — the path is inside the managed canonical root and
  resolves to a valid live Skill directory. The response includes the derived
  `skillId`, `relativeSkillDir`, the physical `liveSkillDir`, the live
  directory's `identity` (`device`, `inode`), and `transport` (`shared_path`).
  The query is read-only: it triggers no scan, manifest build, policy decision,
  or activation write.
- **`managed=false`** — the request is well-formed and `canonicalSkillDir` is a
  valid absolute path outside the managed root (`reason: not_managed`). This is
  a normal success; the caller may manage that directory directly.
- **structured error** — a non-absolute or non-normalized path (including
  repeated or trailing `/`), an illegal `..` segment, a symlink/path escape, a
  management/reserved directory, a missing Skill directory, an invalid layout /
  missing `SKILL.md`, an unreadable live source, or peer-authentication failure.
  These are never disguised as `managed=false`.

The skill id is derived from the canonical relative path, so both flat
(`my-skill`) and Hermes nested (`apple/apple-notes`) layouts resolve to full
ids. S1 implements a single source runtime; the endpoint is shared across
future multiple canonical roots.

> Note: `skill.resolveLiveSource` (SkillFS S1) is a read-only resolver. notify
> v2 and deletion-state semantics are not part of S1.

#### Notify v2

`skill_ledger.skillfs_notify_change` uses schema version 2. Its business
payload contains only `canonicalSkillDir`, the complete `skillId`, `eventKind`,
and relative `paths`. Flat ids stay intact (`weather`), and Hermes ids retain
both components (`category/weather`). SkillFS sorts and deduplicates paths; an
empty array requests a whole-Skill rescan, including when the path limit is
exceeded.

The canonical directory is derived from the absolute, lexically normalized
source identity without following a source-root symlink. The physical
live/backing root remains private to activation and the S1 resolver, so backing
paths never appear in notifications. The daemon must accept v2 directly and
return `schemaVersion=2` with `accepted=true`; there is no v1 fallback or
negotiation.

### Trusted Mount-path Writer

`--trusted-writer-exe <PATH>` is a compatibility gate for trusted writers that
write through the mount path. Prefer the control socket for new production
integrations.

`--trusted-writer <NAME>` is deprecated and only matches the Linux process
`comm` name. Use executable identity when compatibility allows it.

### Decision-command Mode

`--security --decision-command <COMMAND>` is the legacy compatibility path.
SkillFS invokes the external command for scan and resolve decisions.
Pass `--security` when you use `--decision-command` or set `command` in
the `[decision]` section of the security configuration. Otherwise, the
mount fails at startup.

Decision-command mode is mutually exclusive with activation file mode,
`--notify-socket`, `--activation-events-log`, `--ledger-backing-root`, and
`--control-socket`.

SkillFS rejects `--decision-command` at startup for an in-place mount of
categorized sources (`SOURCE` and `MOUNTPOINT` refer to the same directory).
After the over-mount, refresh subprocesses see the flat FUSE view,
which hides `<source>/<category>/<skill>`. Use a separate mountpoint or use
`--activation-mode file --ledger-backing-root` for an in-place mount.

## Install Protocols

SkillFS supports installer-friendly lifecycle paths:

- staging roots can be hidden from ordinary listing while exact staging paths
  remain writable;
- direct-to-final installs can remain hidden until activation appears;
- `/.skillfs-inbox/<skill>/...` is an install or repair entry point for hidden
  or new skills; writes land in the source tree and can trigger the external
  security flow;
- quiet-timeout notification can aggregate install mutations after a configured
  quiet window;
- post-publish grace can allow bounded installer metadata writes after publish;
- post-publish grace paths for fallback skills are routed to the live source so
  installers can finish metadata updates after publish.

These behaviors are configured through the SkillFS TOML config and require a
notify source such as `--notify-socket` or `--activation-events-log`.

## Observability

### Audit and Activation Logs

`--audit-log <PATH>` writes filesystem audit events as JSONL.
`--activation-events-log <PATH>` writes activation protocol events as JSONL for
daemon-driven activation flows. Give these options the path to the actual log
file. If the final name is a symbolic link, the writer refuses to open it and
mount startup fails. The global `--log-file` option applies the same filename
rule to process logs.

If a log file has multiple hard links, mount startup fails for `--audit-log`,
`--activation-events-log`, and `--events-log`. For `--log-file`, SkillFS reports
the error and writes process logs to stderr. Use a new file for each log.

Use regular files for `--audit-log`, `--activation-events-log`, `--events-log`,
`--log-file`, and `--pid-file`. A named pipe causes `skillfs mount` to exit
with status 1, even when a reader is connected. For other errors opening
the process log, the CLI reports the error and continues logging to stderr.
SkillFS rejects `--audit-log /dev/null`. To disable audit logging, omit
`--audit-log` and remove `audit.log_path` from the security configuration.

The log writers keep their files open. After rename-based rotation, restart
the logging process or remount so it opens the replacement file. For process
logs, you can also omit `--log-file` and collect stderr.

When the OS adapter is enabled, a successful read-only Open of a virtual flat
or Hermes `SKILL.md` includes content-free adapter context in `detail`:
`transform=os_adapter target_os=<target> rule_digest=<sha256>`. It records only
the enabled stage, resolved target OS, and rule-artifact digest — never source
content, transformed content, a diff, or rule literals. Successful per-syscall
Read events remain suppressed to avoid high-volume audit flooding.

### SLS Ops and Runtime Metrics

SkillFS writes best-effort SLS records to:

```text
/var/log/anolisa/sls/ops/skillfs.jsonl
```

The file is owned and pre-created by the deployment/SLS component. SkillFS only
appends when the file exists; it never creates the file or parent directory, and
write failures do not change CLI or FUSE behavior. Use a direct filename for
the ops log, including when setting `SKILLFS_SLS_OPS_PATH`. A symlink at that
name receives no records. For rotation, rename the old file and create a new
regular file at the configured path. The next ops or runtime metric record
opens that path again.

The following CLI commands append ops records: `mount`, `list`, `validate`, and
`classify`. While a mount is alive, runtime metric records use
`record_type = "runtime_metric"` and include mount lifecycle, view pruning,
skill hits, and security policy outcomes. The legacy mount-session summary
shares the same file for compatibility.

## Common Options

| Option | Purpose |
| --- | --- |
| `--foreground` | Run in the foreground |
| `--managed` | Start a detached supervised mount |
| `--security-mode` | Require source and mountpoint to be the same path |
| `--skill-layout <MODE>` | `auto` (default, detect Hermes from source-root markers), `flat`, or `hermes`; `hermes` is incompatible with `--decision-command` |
| `--security` | Enable security integration |
| `--activation-mode file` | Consume activation JSON/xattr state |
| `--activation-reload-mode poll` | Poll activation after notify triggers |
| `--notify-socket <PATH>` | Send mutation events to an external daemon |
| `--notify-auth-key-file <PATH>` | Mutually authenticate notify connections with an owner-only shared key file |
| `--activation-events-log <PATH>` | Write activation protocol events as JSONL |
| `--audit-log <PATH>` | Write filesystem audit events as JSONL |
| `--audit-queue-capacity <N>` | Set the audit queue size to 1–65536 events. Use `0` for the default of 1024. Only `--audit-log` uses this queue. |
| `--events-log <PATH>` | Write legacy security decision events as JSONL; only applies with `--security --decision-command` |
| `--control-socket <PATH>` | Override the control socket endpoint (default for executable mode: `/run/user/<uid>/skillfs/control.sock`) |
| `--trusted-peer-exe <PATH>` | Pin the trusted control socket peer (enables the control plane on the default endpoint if no path is given) |
| `--trusted-peer-key-file <PATH>` | Enable mutually authenticated container peer mode; requires an explicit control socket and is mutually exclusive with `--trusted-peer-exe` |
| `--trusted-peer-uid <UID>` | Additionally constrain the control socket peer's UID (from `SO_PEERCRED`) |
| `--trusted-peer-gid <GID>` | Additionally constrain the control socket peer's GID (from `SO_PEERCRED`) |
| `--trusted-writer-exe <PATH>` | Pin a trusted mount-path writer |
| `--ledger-backing-root <PATH>` | Provide a daemon-visible source view |
| `--decision-command <CMD>` | Use legacy external decision mode. Requires `--security`. |
| `--pid-file <PATH>` | Write the process ID to a regular file. Mount startup fails if the final path component is a symbolic link. |
| `--allow-other` | Allow other users to access the FUSE mount |
| `--read-only` | Reject mutations through the FUSE mount with `EROFS`; the separate physical source remains writable by its owner |
| `--config <PATH>` | Load SkillFS TOML configuration |
| `-v`, `--verbose` | Enable debug logging |
| `--log-file <PATH>` | Write logs to a file |

## Troubleshooting

**A newly installed skill is not visible.**
With security activation enabled, new skills can remain hidden until the ledger
writes activation state. Check notify delivery and activation reload events.

**Fallback reads an older version.**
Fallback intentionally reads a trusted snapshot under `.skill-meta`, not the
live source tree.

**`.skill-meta` is not listed.**
This is expected for ordinary callers. Trusted peers can access metadata through
the configured trusted path.

**Notify socket failures appear in logs.**
Notify failures are warnings and do not stop FUSE service, but the external
daemon may miss mutation events until the socket is fixed.

**In-place activation fails at startup.**
Check that `--ledger-backing-root` is set and visible to the daemon. Avoid
`/tmp` and `/var/tmp` with services that use `PrivateTmp=true`.

**A managed mount survived the launcher restart.**
That is expected. Stop it with `skillfs stop <MOUNTPOINT>`.

## More References

- [SkillFS README](../../../../src/skillfs/README.md)
- [External decision protocol](../../../../src/skillfs/docs/security/external-decision-protocol.md)
- [Runtime activation plan](../../../../src/skillfs/docs/security/runtime-activation-implementation-plan.md)
- [FUSE crate layout](../../../../src/skillfs/docs/architecture/fuse-crate-layout.md)
