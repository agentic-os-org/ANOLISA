# Changelog

[中文版](CHANGELOG_zh.md)

All notable changes to SkillFS are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.1] - 2026-12-23

### Upgrading from 0.7.0

1. Correct unknown keys in `skillfs-views.toml`. Invalid or unreadable views
   now stop the mount. Without a views file, all Skills stay in the default view.
2. Use regular files for mount configuration, logs and PID files. SkillFS
   rejects named pipes at startup. Set `--audit-queue-capacity` to at most
   65536 events. Use `0` for the default of 1024.
3. For file-based activation, use `.skill-meta/versions/<version>.snapshot`
   as the snapshot target. Extra slashes or dot segments hide the Skill.
4. Give the session report exporter write access to the output directory
   so it can replace a completed report safely.

### Fixed

- If a foreground mount still runs five seconds after a shutdown signal,
  it reports a failure. A new mount can recover a disconnected foreground mount.
- Flat mounts reject Skill names that start with a dot on creation and
  rename. In the Hermes layout, ordinary callers cannot look up the root
  `.skill-meta` directory.
- Notification counters update after SkillFS finishes processing reloads
  and schedules any retries.
- The sidecar passes all lines of `SKILLFS_EXTRA_ARGS` to the mount.
  The mount probe recognizes paths with spaces and rejects missing values.
- On managed package mounts, `skillfs explain --mountpoint DIR --skill NAME`
  shows which package supplied the Skill at startup. Readers can finish
  an open package document if its source becomes an external link.
  New opens still fail.
- Package validation reports recursive links and missing `SKILL.md` files
  in empty Skill directories. `skillfs mount` and `skillfs explain` show why
  SkillFS rejected a package even when a warning comes first.
- `skillfs tools-stdio` resolves a relative `--data-dir` from the caller's
  working directory before the server changes directories.
- Command rewriting keeps npm for `npm run` and `npm test` with options or
  `--`. Rewritten Python environment commands reuse existing environments
  unless the caller specifies `--clear`.
- Session exports reject output paths that point to input logs or
  configuration files. A failed write preserves the previous report for
  regular files with one link. Chat reports count fully read sessions,
  list skipped files and exit with status 1 on read errors.

## [0.7.0] - 2026-12-18

### Upgrading from 0.6.1

1. Update mount commands and configs to pass `--security` whenever using
   `--decision-command`, keep source directories outside the mountpoint, and
   use a separate mountpoint (not `--in-place`) for categorized sources with
   decision commands.
2. Check custom OS adapter rule files for conflicting mappings in either
   direction; use one-way rules for non-canonical alternatives.
3. If `RUST_LOG` is set in your environment, the CLI now applies it directly
   (default remains `info`; `--verbose` selects `debug`).

### Added

- **Agent Plugins 1.0 support (experimental)**: validate plugin packages
  offline (`skillfs validate --package`), mount read-only packages under
  `/plugins/<id>` via `[[packages]]`, and project selected package Skills into
  `/skills` with source attribution in `skillfs explain`.
- **Shell access to plugin MCP tools (experimental)**: expose a trusted
  package's stdio MCP server to shell agents with
  `skillfs tools PACKAGE SERVER MOUNTPOINT --data-dir DIR` (requires optional
  `mcpfs-fusefs`).
- **Improved Skill usage reports**: count native OpenClaw `read` calls on
  `skills/<name>/SKILL.md` in session reports, and break chat-report ties
  deterministically by name.

### Changed

- **Stronger FUSE mount isolation**: enforce `nosuid`/`nodev` and owner-only
  permission changes on mounts, preventing privilege escalation and cross-user
  file tampering.
- **Cleaner Hermes views**: hide secondary-only Skills and `.skill-meta` from
  Hermes root listings while keeping direct access to known secondary paths
  and reserving `skill-discover`.
- **Stricter startup validation and logging**: require `--security` for
  decision commands, reject mounts placed above their source directory,
  validate OS adapter rules in both directions, and honor `RUST_LOG`.

### Fixed

- Serve approved activation snapshots accurately for categorized flat mounts
  and `skill-discover`, and release managed mount locks promptly after client
  exit.
- Preserve `pip` inside shell command substitutions and multi-directory
  `python -m venv` calls when `uv` is installed.
- Handle large package scans in `skillfs explain --config` without exhausting
  open-file limits, and keep existing empty directories if `ledger-init.py`
  seeding fails.
- Count Cosh `name`-keyed skill invocations separately from `list` actions in
  chat usage reports (previously missed named invocations), use the configured
  agent workspace when session headers omit `cwd`, and skip undecodable JSONL
  lines instead of aborting.

## [0.6.1] - 2026-12-08

### Fixed

- Update file attributes and create, rename, remove or link entries whose
  backing parent paths exceed the system path-length limit.
- Enforce access controls for Skill metadata and activation attributes
  consistently across mount layouts. Verify trusted writers against
  their running executables.
- Pick up activation updates made during a reload on the next watcher
  pass. Reject snapshot targets with noncanonical path spelling.
- Keep Skills with parse errors out of the default view generated by
  `skillfs classify`. Assign them to `other` and report a warning.
- Preserve valid OpenClaw workspace mappings in session usage reports
  when the agent list contains invalid records.

## [0.6.0] - 2026-12-04

### Upgrading from 0.5.9

1. Before replacing the binary, run `skillfs stop MOUNT` with 0.5.9 for
   each managed mount. Version 0.6.0 refuses to unmount instances whose
   ownership it cannot verify. If already upgraded, follow the
   [managed mount cleanup steps](../../docs/user-guide/en/skillfs/index.md#managed-mount).
2. If you use file-based activation, preserve the current record in a regular
   `.skill-meta/activation.json` file under a real `.skill-meta` directory.
   Update the writer to keep both paths free of symlinks. A linked record
   can hide the Skill on reload. After remounting, read each affected Skill
   through the mount and verify the expected snapshot.

### Added

- On Linux, run `skillfs explain --mountpoint MOUNT --skill NAME` to see
  which source the running worker selected and whether the default view
  lists the Skill. This supports managed, read-only multi-source mounts.
  Use `--format json` for scripts.

### Changed

- Speed up uncached OS command adaptation by scanning only candidate rules.
- Verify worker options and mount ownership before reusing a managed mount.
  If a mount is busy, close open files, leave the mounted directory and
  retry `skillfs stop`.

### Fixed

- Resolve mountpoint links before checking for source overlap. Keep mounted
  links within their subtree and reject linked activation targets. Resolve
  activated snapshots relative to the daemon root.
- Refuse symlinks for audit and activation logs. Process logs fall back to
  stderr and operations logging skips linked destinations.
- Honor open write handles when truncating files after a mode change. Support
  `chmod` on long backing paths and omit invalid UTF-8 names and unreachable
  Hermes entries from listings.
- Report unreadable directories in `validate`, enforce the size limit during
  reads and preserve retry delays when new staging events arrive.
- Keep Markdown examples out of parameter and return fields. Resume command
  adaptation after fenced examples, preserve Python-specific venv options
  and handle bare inline installs in Yarn environments.
- Recognize escaped distribution IDs and non-UTF-8 environment values.
  Reject conflicting OS rules even when one leaves the command unchanged.
- Exclude paths such as `soft-skills/` from Skill usage counts and reject boolean timestamps
  in session logs.

## [0.5.9] - 2026-11-26

### Added

- Use `skillfs explain --config PATH` before mounting to see which source copy
  wins and whether a Skill appears in the default view. Add `--skill NAME` to
  inspect one Skill and `--format json` for a structured report
  ([#10100](https://github.com/agentic-os-org/ANOLISA/pull/10100)).

### Fixed

- Count unique Skills toward `max_skills`. Report duplicate names across
  categories without letting them consume slots needed by other Skills
  ([#10560](https://github.com/agentic-os-org/ANOLISA/pull/10560)).
- Stop fallback descriptions at the next ATX heading and end parameter
  and return sections before later top-level content
  ([#10497](https://github.com/agentic-os-org/ANOLISA/pull/10497),
  [#10651](https://github.com/agentic-os-org/ANOLISA/pull/10651)).
- Read parameter and return sections that follow a fenced example at the end
  of a Markdown list item
  ([#10709](https://github.com/agentic-os-org/ANOLISA/pull/10709)).
- Preserve the original `SKILL.md` when a conditional block repeats `@else`.
  Command normalization ignores inline directive references and malformed
  directive markers
  ([#10475](https://github.com/agentic-os-org/ANOLISA/pull/10475),
  [#10552](https://github.com/agentic-os-org/ANOLISA/pull/10552)).
- Skip directories and other non-regular session log entries. Read the
  usage script's JSON configuration and write its JSON reports in UTF-8
  ([#10572](https://github.com/agentic-os-org/ANOLISA/pull/10572),
  [#10620](https://github.com/agentic-os-org/ANOLISA/pull/10620)).

## [0.5.8] - 2026-11-20

### Fixed

- Wait for FUSE readiness and return startup errors for background mounts.
  Handle the `MountPending` timeout variant in exhaustive `FuseError` matches
  ([#9913](https://github.com/agentic-os-org/ANOLISA/pull/9913)).
- Skip `.jsonl` directories when reading chat logs
  ([#10228](https://github.com/agentic-os-org/ANOLISA/pull/10228)).
- Group numeric session timestamps by UTC date, including zero, and preserve ISO dates
  ([#10357](https://github.com/agentic-os-org/ANOLISA/pull/10357)).

## [0.5.7] - 2026-11-11

### Fixed

- Managed stop and orphan cleanup preserve unrelated processes sharing the
  `skillfs` executable name
  ([#9825](https://github.com/agentic-os-org/ANOLISA/pull/9825)).
- Promoted Skill directories become readable and discoverable immediately
  ([#9820](https://github.com/agentic-os-org/ANOLISA/pull/9820)).
- Contract sections with valid closing hashes are parsed and validated correctly
  ([#9826](https://github.com/agentic-os-org/ANOLISA/pull/9826)).
- Command adaptation preserves pip-only installs, wrapped commands and multiline
  shell data ([#9821](https://github.com/agentic-os-org/ANOLISA/pull/9821),
  [#9824](https://github.com/agentic-os-org/ANOLISA/pull/9824),
  [#9823](https://github.com/agentic-os-org/ANOLISA/pull/9823)).
- Usage scripts skip non-UTF-8 records and count bare Skill directory references
  when a recorded workspace is unavailable
  ([#9822](https://github.com/agentic-os-org/ANOLISA/pull/9822),
  [#9530](https://github.com/agentic-os-org/ANOLISA/pull/9530)).

## [0.5.6] - 2026-11-06

### Changed

- RPM delivery splits into `skillfs-core` and `skillfs-skills`, selected by
  `skillfs`. The CLI moves to `/usr/bin/skillfs` and the bundled skill to
  `/usr/share/anolisa/skills/skillfs-mount/`
  ([#9222](https://github.com/agentic-os-org/ANOLISA/pull/9222)).
- ANOLISA owns component discovery contracts. Upgrade installed SkillFS RPM
  roles together; hosts with ANOLISA and raw installs require ANOLISA 0.3.21
  or later ([#9351](https://github.com/agentic-os-org/ANOLISA/pull/9351)).
- `make install` defaults to the shared ANOLISA skill namespace; use `AWPRJ=`
  for an independent layout
  ([#9462](https://github.com/agentic-os-org/ANOLISA/pull/9462)).

### Fixed

- Managed stop and orphan cleanup preserve unrelated processes after PID reuse;
  malformed mount-table escapes no longer produce false target matches
  ([#9242](https://github.com/agentic-os-org/ANOLISA/pull/9242)).
- Renaming files, symlinks or special files onto virtual directory slots is
  rejected, while supported directory moves remain available
  ([#5375](https://github.com/agentic-os-org/ANOLISA/pull/5375)).
- pip user installs retain their original commands, and command detection works
  without `which` ([#9300](https://github.com/agentic-os-org/ANOLISA/pull/9300),
  [#9276](https://github.com/agentic-os-org/ANOLISA/pull/9276)).
- Skill parsing recognizes indented and tab-separated section headings;
  enabled-only lists report empty results without empty source headings.
- Session-log usage distinguishes skills with shared name prefixes and counts
  paths next to shell operators
  ([#8694](https://github.com/agentic-os-org/ANOLISA/pull/8694)).

## [0.5.5] - Unreleased

### Changed

- Install the runtime and bundled skill through separate RPMs.
- Place the bundled skill in the shared ANOLISA skills directory.

## [0.5.4] - 2026-10-28

### Fixed

- Moving a skill into another skill directory removes its stale top-level
  entries from `/skills` and `skill-discover`, keeping live discovery consistent
  with a fresh scan ([#9124](https://github.com/agentic-os-org/ANOLISA/pull/9124)).
- When Yarn is selected, npm install commands with packages, options or ambiguous
  shell syntax retain their original form instead of becoming invalid commands
  ([#9003](https://github.com/agentic-os-org/ANOLISA/pull/9003)).
- Chat usage statistics treat `--logs-dir` as a literal path, including brackets,
  and avoid counting logs from similarly named sibling directories
  ([#9180](https://github.com/agentic-os-org/ANOLISA/pull/9180)).

## [0.5.3] - 2026-10-23

### Added

- `skillfs mount --config mount.toml --managed` supports automatic recovery,
  preserving startup configuration while reading current source contents.
  Configuration changes take effect after a successful stop/start
  ([#8883](https://github.com/agentic-os-org/ANOLISA/pull/8883)).

### Fixed

- Managed mounts start reliably on dot-prefixed mountpoints and slow hosts,
  and report worker startup failures promptly
  ([#8080](https://github.com/agentic-os-org/ANOLISA/pull/8080)).
- Flat and Hermes installs keep staging directories hidden and maintain
  consistent metadata reads and directory listings after publication
  ([#7767](https://github.com/agentic-os-org/ANOLISA/pull/7767)).
- Creates, renames and nested manifest edits keep skill-name ownership and
  discovery consistent; installation and renames honor configured size limits
  ([#7742](https://github.com/agentic-os-org/ANOLISA/pull/7742)).
- Skill parsing and CLI output handle whitespace-only frontmatter,
  character-based name-length diagnostics and control-character escaping.

## [0.5.2] - 2026-10-15

### Fixed

- Managed stop, supervisor shutdown and orphan replacement now retain the
  live Ledger backing alias and its directory when the FUSE mount remains busy.
  If the mount becomes idle within the shared 10-second shutdown deadline,
  cleanup releases both mounts and removes the SkillFS-created backing directory
  while preserving source contents
  ([#7297](https://github.com/agentic-os-org/ANOLISA/pull/7297)).
- Large authenticated change notifications now request a whole-skill rescan
  instead of exceeding the daemon's 64 KiB frame limit. Requests at the limit
  retain their path hints, and the original event log remains unchanged
  ([#7189](https://github.com/agentic-os-org/ANOLISA/pull/7189)).

## [0.5.1] - 2026-10-10

This patch release consolidates filesystem boundary fixes and usability
improvements merged since 0.5.0.

### Changed

- Authenticated notifications and live-source resolution now work with the
  Rust sec-core SkillSec daemon. With a compatible daemon, startup and skill
  mutations drive scanning and activation updates; notifications remain
  best-effort, not an exactly-once delivery guarantee
  ([#3295](https://github.com/agentic-os-org/ANOLISA/pull/3295)).

### Fixed

- Hidden skills now reject writes through already-open handles as well as
  nested file creation, links, metadata and xattr changes. Snapshot reads of
  symlink targets and xattrs follow the active view, while source metadata
  changes no longer follow symlinks
  ([#5382](https://github.com/agentic-os-org/ANOLISA/pull/5382)).
- Flat and Hermes directory operations now keep skill listings and inode
  identities consistent after moves, replacement and unlink. Reserved paths,
  staging directories and hidden dot-directories stay out of ordinary listings;
  Hermes top-level files remain readable.
- Watchers now retain mutation events when reads happen nearby and track
  categorized manifests, directory moves and removals. Pending-install checks
  and activation decision waits are bounded
  ([#4530](https://github.com/agentic-os-org/ANOLISA/pull/4530)).
- Mounting preserves existing views, including unparseable configuration;
  generated views and managed state use distinct staging files. Views and
  discovery no longer duplicate skills, and classification/listing report
  skipped skills, name collisions and load failures
  ([#6202](https://github.com/agentic-os-org/ANOLISA/pull/6202)).
- Managed mounts reject source changes during reuse, retain backing roots when
  unmount fails, and handle escaped or non-UTF-8 paths correctly. Control socket
  parent directories and activation log paths are checked before use;
  reconciliation retries temporarily unavailable daemon endpoints.
- Skill parsing now handles UTF-8 BOMs, CRLF, fenced sections, empty frontmatter,
  duplicate sections and parameter names without losing content. Oversized
  skill and category metadata reads are bounded, and unbalanced directives
  preserve their original text.
- OS command adaptation targets invoked commands without rewriting incidental
  text or Python pip module calls, including commands behind `timeout`, `nice`
  and run labels. CLI status names match their documented values, control
  characters are escaped in listings, and raw filesystem paths are preserved.

## [0.5.0] - 2026-09-20

### Added

- `skillfs mount --config mount.toml` now combines ordered skill sources in
  one mount. Earlier sources win whole skill directories; multi-source mounts
  are read-only and require remounting after configuration changes or adding
  or removing skills
  ([#3200](https://github.com/agentic-os-org/ANOLISA/pull/3200)).
- An optional Kubernetes deployment seeds read-only skill packages into a
  private writable source for Ledger scanning and activation. The new
  `--read-only` option prevents writes through the agent-visible mount;
  missing or invalid activation keeps skills hidden
  ([#3182](https://github.com/agentic-os-org/ANOLISA/pull/3182)).

### Changed

- Both Debian and Alibaba Cloud Linux 4 sidecar images now supervise real
  FUSE reads and attempt remounts after repeated failures, with bounded
  retries. Workloads must reopen failed handles after recovery
  ([#2701](https://github.com/agentic-os-org/ANOLISA/pull/2701)).
- Read-only transformed `SKILL.md` handles now retain their captured content
  across source edits, while new opens read the updated content. A bounded
  cache reuses transformation results across attribute queries and opens.
  Separately, new captured handles that would exceed the mount-wide 64 MiB or
  1,024-handle budget fail to open with `ENOMEM`; closing captured handles frees
  capacity
  ([#3202](https://github.com/agentic-os-org/ANOLISA/pull/3202)).

## [0.4.2] - 2026-08-27

### Added

- An optional Alibaba Cloud Linux 4 sidecar image now provides a reproducible
  alternative to the existing Debian image, with bilingual guidance for
  building and operating both variants
  ([#2777](https://github.com/alibaba/anolisa/pull/2777),
  [#2787](https://github.com/alibaba/anolisa/pull/2787)).

### Fixed

- Startup reconciliation now retries transient notify-daemon endpoint failures
  with bounded backoff, allowing hidden skills to converge automatically when
  the daemon starts late or restarts
  ([#2790](https://github.com/alibaba/anolisa/pull/2790)).
- Flat normal-mode mounts now resolve categorized skills through their stored
  physical directories, so writes, truncation, renames, and synchronization no
  longer fail with `ENOENT`
  ([#2901](https://github.com/alibaba/anolisa/pull/2901)).

## [0.4.1] - 2026-08-21

### Added

- A Kubernetes sidecar deployment now lets a privileged SkillFS container
  expose its FUSE view to a non-privileged workload, including readable paths
  advertised by `skill-discover`
  ([#2057](https://github.com/alibaba/anolisa/pull/2057)).
- Optional mutual HMAC-SHA256 authentication now protects control and notify
  sockets across container namespaces through `--trusted-peer-key-file` and
  `--notify-auth-key-file`, while existing host authentication remains
  unchanged ([#2449](https://github.com/alibaba/anolisa/pull/2449)).

### Changed

- The reference Kubernetes deployment now marks the Pod unready after one
  failed FUSE read and restarts only the SkillFS sidecar after two liveness
  failures, allowing workloads to recover without restarting
  ([#2705](https://github.com/alibaba/anolisa/pull/2705)).

### Fixed

- Nested Hermes skills can now update activation state through the control
  socket with layout-relative identifiers such as `category/skill`
  ([#2407](https://github.com/alibaba/anolisa/pull/2407)).
- Activation metadata permissions, in-place backing aliases, and control
  listener startup now fail closed instead of exposing metadata, accepting an
  unsafe source, or leaving an unusable endpoint
  ([#2407](https://github.com/alibaba/anolisa/pull/2407)).
- The bundled `skillfs-mount` skill now names the shipped analysis scripts and
  accurately describes managed mounts and writable source behavior
  ([#1798](https://github.com/alibaba/anolisa/pull/1798)).

## [0.4.0] - 2026-07-24

### Added
- Configurable read-time transforms now keep directive compilation enabled by
  default and add an opt-in OS adapter with bundled Ubuntu/Alinux rules and
  external catalog overrides
  ([#1484](https://github.com/alibaba/anolisa/pull/1484)).
- An authenticated live-source resolver and notify v2 protocol now give Skill
  Ledger canonical flat or Hermes skill identities, event kinds, and changed
  paths without exposing backing-root details
  ([#1517](https://github.com/alibaba/anolisa/pull/1517)).

### Changed
- Agent-visible access checks now follow activated snapshot permissions while
  live-source permissions continue to govern writes
  ([#1517](https://github.com/alibaba/anolisa/pull/1517)).

### Fixed
- SLS telemetry writers now honor `/etc/anolisa/.telemetry_disabled`
  dynamically and fail closed when the gate cannot be inspected
  ([#1584](https://github.com/alibaba/anolisa/pull/1584)).
- Hermes symlink boundaries, resolver paths, socket ownership, and peer
  authentication now fail closed across discovery, reads, and mutations
  ([#1517](https://github.com/alibaba/anolisa/pull/1517)).
- Control-socket prerequisite diagnostics now consistently include the public
  `--control-socket` flag name
  ([#1739](https://github.com/alibaba/anolisa/pull/1739)).

## [0.3.4] - 2026-07-16

### Fixed
- SLS ops logging now preserves exactly one command record when CLI output
  pipes close early and panic unwinds.

## [0.3.3] - 2026-07-10

### Added
- Hermes workspace layout compatibility. SkillFS now recognizes Hermes hub
  markers, preserves management paths, and exposes nested
  `category/skill/SKILL.md` skills alongside top-level skills.
- Nested Hermes skills now support activation state, installer lifecycle
  writes, notifications, audit attribution, fallback snapshots, and hidden
  visibility.

### Fixed
- `skillfs validate --json` now includes source paths for warning and error
  entries so automation can locate invalid skills.
- FUSE teardown now bounds failed unmount cleanup and prevents leaked test
  mounts from affecting later sessions.

## [0.3.2] - 2026-07-03

### Fixed
- CLI SLS ops logging now records SkillFS mount and runtime operations.
- Runtime metrics now emit real-time deltas for SLS consumers.

## [0.3.1] - 2026-07-03

### Added
- Managed mount supervision can recover stale FUSE mounts and bound recovery
  retries during repeated starts.

### Changed
- English and Chinese README guidance now covers managed mounts, in-place
  operation, security boundaries, and troubleshooting.

### Fixed
- Post-publish grace reads fallback skill files from source paths after
  installers finish.
- `skillfs validate` now reports parse failures in the status summary.
- In-place authoring supports new skills and pending-install ownership changes.
- Managed stop and runtime-dir handling avoid stale ownership and unbounded
  recovery retries.
- Daemon-facing backing roots under PrivateTmp are rejected before mount
  startup.
- FUSE smoke cleanup handles leftover mounts and temporary paths more reliably.

## [0.3.0] - 2026-06-26

### Added
- Runtime security integration for agent skill directories. SkillFS can now
  consume activation decisions from `.skill-meta/activation.json` or the
  `user.agent_sec.skill_ledger.activation` xattr, then expose each skill as
  current, hidden, or a trusted fallback snapshot.
- File-change notification for external security daemons. With
  `--activation-mode file`, `--notify-socket`, `--activation-events-log`, and
  `--activation-reload-mode poll`, SkillFS reports skill mutations, reloads
  activation decisions, and keeps already-opened file handles pinned to their
  original target.
- Trusted control socket for activation writes. A daemon verified with
  `SO_PEERCRED`, executable identity, and start-time checks can update
  activation JSON or activation xattr through a bounded request API instead of
  writing `.skill-meta` through the agent-visible mount path.
- Installer compatibility for common skill installation flows. Staging
  directories, direct writes, quiet-timeout completion, and post-publish grace
  windows allow installers to finish writing a skill before SkillFS asks the
  security provider to scan and activate it.
- In-place mount support for security daemons. Ledger backing roots are bind
  mounted privately and validated at startup so scanners read the real source
  tree rather than the agent-facing FUSE view.
- Canonical skill identity based on the directory basename. Frontmatter
  `name:` remains display metadata and no longer changes the SkillFS store key
  or daemon-facing skill id.

### Changed
- `.skill-meta/**` is hidden from ordinary agents and remains accessible only
  through trusted metadata paths or the control socket.
- Skill mutation notify uses ordinary filesystem event kinds, including
  `create`, `write`, `rename`, `unlink`, `rmdir`, and truncate events, instead
  of a separate install-complete protocol event.
- POSIX passthrough behavior was expanded for symlink, hardlink, FIFO, path
  length fallback, open-after-unlink, xattr, and inode consistency cases.

### Fixed
- Prevented stale activation views by combining notify-triggered reload,
  polling, and activation watcher convergence.
- Hardened trusted-writer and trusted-peer checks against process reuse and
  executable replacement with start-time and file-identity validation.
- Avoided installer and daemon visibility bugs around hidden skills, fallback
  snapshots, staging paths, and backing-root propagation.

## [0.2.0] - 2026-05-09

### Added
- FUSE write passthrough for `write`, `create`, `mkdir`, `rename`, `unlink`,
  `rmdir`, and `setattr(size)` operations on skill directories.
- Background sync worker that reparses `SKILL.md` on write and `upsert`s the
  entry back into `SharedSkillStore`.
- Immediate visibility for newly created skill directories: `mkdir` inserts a
  `ParseStatus::Degraded` placeholder, then the sync worker overwrites it with
  the real entry once `SKILL.md` is written.
- in-place mount mode that accesses the underlying source via
  `/proc/self/fd/{n}` to avoid the over-mount self-loop.
- Integration suite `crates/skillfs-fuse/tests/write_guard_tests.rs` covering
  both normal and in-place write paths.

### Changed
- Directory name is now the authoritative store key. After `rename`, stale
  frontmatter `name:` no longer revives the old key.
- Read of `SKILL.md` still returns the compiled result; raw file is only used
  for writes and parsing.
- Architecture docs refactored into `docs/specs/skillfs-spec.md`,
  `docs/specs/core-spec.md`, `docs/specs/fuse-spec.md`.

### Removed
- Workspace-related code paths and the unused workspace config support from
  `skillfs-core` (commit 6d604c7).
- Legacy ad-hoc test scripts (kept only `scripts/build.sh` and
  `scripts/test.sh`).

### Fixed
- CLI tracing timestamps now use the local timezone instead of UTC.

## [0.1.2] - 2026-04-29

### Added
- Read-only mount write protection: `mknod`, `symlink`, `link`, and write
  callbacks all return `EROFS`.

### Fixed
- Parser summary truncation now respects multi-byte character boundaries.

## [0.1.1] - 2026-04-29

### Added
- `skillfs-mount` agent skill under `docs/skills/` to help users set up,
  mount, and unmount a SkillFS instance.

## [0.1.0] - 2026-04-25

### Added
- Initial release of the SkillFS workspace.
- `skillfs-core`: `SKILL.md` parser (with `Ok` / `Degraded` / `Error` status),
  in-memory `SkillStore` with flat and categorized directory layouts,
  `skillfs-views.toml` configuration, conditional `compiler::compile`, and
  environment probing (OS, commands, env vars).
- `skillfs-fuse`: read-only FUSE filesystem that exposes the configured
  default view at `/skills`, always-on virtual `skill-discover`, and
  compile-on-read for `SKILL.md`. Other files in a skill directory are
  passed through to the physical source.
- `skillfs` CLI: `mount`, `classify`, `validate`, `list` subcommands.
