# Changelog

[中文版](CHANGELOG_zh.md)

## 0.8.1

### Added
- Added `reverse: true` to Hermes `ws-ckpt-list` to show newest snapshots first. Keep the same direction when paging; the default order is unchanged (#13841)

### Changed
- **Changes to user access permissions:** Non-root users can perform write operations, view diffs, preview rollbacks, and read guarded receipts and workspace policies only for workspaces they own. Reloading daemon configuration requires root; `list`, `status`, and global configuration reads are unaffected (#11692)
- Daemon startup normalizes legacy workspace paths when it can verify them. It leaves unexpected workspace paths untouched and explains how to repair them (#13130)
- The daemon rejects symlinks and non-regular files as lockfiles or operations logs. Shutdown no longer removes a successor daemon's lockfile, and guarded V2 rollbacks are recorded in the operations audit log (#13130, #13725, #14612)
- Daemon shutdown waits for cleanup and metadata writes, so slow storage can delay exit. An unregister already in progress can finish after the client times out, and cleanup sees committed policy changes even if the client times out before receiving a reply. Local connections have concurrency limits and I/O timeouts (#12803, #13235)

### Fixed
- `init` now takes directory paths, leaves healthy registrations intact on retry, and preserves recovery guidance for detached registrations. Hermes takes a session-start snapshot only for a confirmed live registration (#13477)
- The CLI treats directory names such as `ws-project` as paths, not workspace IDs. Both plugins resolve these relative paths when syncing scheduled checkpoints. Guarded checkpoint and rollback `--check` resolve relative paths correctly (#14724, #14802)
- Both plugins require an absolute path or a registered workspace ID when changing the default workspace (#14923)
- Manual `cleanup` exits non-zero and reports the actual deletion count if saving the index or manifest fails. `reload` applies valid settings and reports failures with a non-zero exit; workspace config views warn when showing a retained policy (#14786, #14533)
- Btrfs diffs and rollback previews show real file paths, including moves into new directories, and omit temporary paths from overwrite renames (#14503)
- `status` no longer panics when the output pipe closes early. `daemon --log-level` rejects unsupported values before startup (#14386, #14873)
- OpenClaw discovers ws-ckpt tools on hosts that require tool declarations. CLI warnings no longer corrupt JSON configuration reads during plugin installation or uninstallation (#14378, #14722)
- OpenClaw passes option values starting with `-` correctly, enforces workspace working-directory checks through nested symlinks, and reports invalid tool argument types (#13129)
- OpenClaw trims retention settings before validation, accepts padded `unset`, and reports that no workspace is configured instead of saying the daemon is unreachable (#13794, #14833)
- OpenClaw snapshot lists keep newest-first order across overlapping queries, show missing and pinned states, and ask for a retry if a deletion overlaps the query (#13900, #12378, #12382)
- Hermes handles UTF-8 CLI output in ASCII locales and option values starting with `-`. It reports invalid tool argument types and rejects non-decimal retention counts (#13586, #14384, #14924, #14985)
- Hermes rejects control characters in workspace settings and selectors. It reports the missing snapshot ID even if it contains `timeout` (#13522, #14758)
- Both plugins deduplicate schedules, remove all copies of a deleted schedule, and warn on invalid settings, including newline-padded expressions. Concurrent Hermes edits keep additions and do not reinstate removed jobs on session startup (#14368, #12363, #13561)
- Hermes syncs cron entries for UTF-8 workspace paths in ASCII locales without altering unrelated non-UTF-8 records or records containing carriage returns. Both plugins report cron lock obstructions accurately and quote paths in recovery commands (#14136, #14755)

## 0.8.0

### Added
- Added ordinary `checkpoint --json` to return the actual snapshot ID and distinguish created, skipped and unknown results; no guarded flag or stdin operation is required (#13657)
- Added `checkpoint --guarded --json` to check a workspace before creation, create for the checked generation and query a receipt after a lost response; each workspace can retain up to 1000 guarded checkpoint receipts (#10326)
- Added `list --reverse` to show the newest snapshots first; repeat the option when paging. The default order is unchanged (#10326)
- Added Skill controls to inspect and change AW workspace bindings and automatic snapshots, with previews and readback. Ordinary sessions retain model-driven snapshots, not guaranteed per-turn execution (#10326)

### Changed
- Documentation: Added an OpenClaw workspace compatibility warning for 2026.8.1 through 2026.9.3, which can reject turns after takeover, with guidance on separate directories and handling intended moves after upgrading (#12658)
- Documentation: Explained ordinary empty-workspace skips, guarded empty snapshots and how to confirm creation; corrected installation activation, configuration verification and recovery precautions (#13401, #12233)

### Fixed
- Included permission, ownership, extended-attribute and special-file changes in diff and rollback previews; files with content changes are no longer labeled metadata-only. Timestamp-only changes remain excluded (#12157)
- Showed deleted directories by their original paths, and stopped reporting unchanged file capabilities as modifications (#13467, #12157)
- Rejected workspace initialization that would affect an existing child registration, traverse a symlinked parent or encounter a changed parent path; stopped when the required atomic operation is unavailable (#11605, #13420)
- Preserved recovery evidence on state-write or recovery failures; checked and saved reconciled snapshot indexes before re-adopting workspaces (#12741)
- Retried failed watcher delivery-barrier startup so quiet checks can recover, while still requiring a full quiet interval (#9777)
- Resolved relative workspace paths against the CLI caller's directory and rejected selectors that cannot be resolved exactly instead of guessing a path (#13255)
- Distinguished known-no-effect and unknown rollback JSON results more accurately; path-resolution failures still return JSON, and receipts that do not match the request are rejected (#13255, #13106)
- Corrected rollback depth descriptions: 1 means the latest snapshot and 2 its parent. Cyclic parent chains now report an error; direct OpenClaw rollback calls also reject simultaneous target and depth arguments (#13108, #11999, #13465)
- Added a random suffix to automatic snapshot IDs to reduce concurrent collisions, with at most three attempts; explicit duplicate IDs are not retried (#13384)
- Reported invalid backend types instead of silently falling back to auto-detection (#12901)
- Accepted dash-prefixed snapshot messages in both plugins; OpenClaw automatic snapshots use the matching run's description instead of another run's message (#13022, #11824)
- Cleared stale OpenClaw bindings and caches after workspace setup failures; failed workspace ID lookups no longer initialize same-named local directories (#12638)
- Validated Hermes workspace configuration more strictly; configuration switches no longer redirect an in-progress automatic checkpoint, and the config view names the active workspace (#12090, #12635, #13013, #13127)
- Detected the OpenClaw CLI without external `which`, displayed large snapshot lists without hitting the argument limit, and returned clear command and cron failure diagnostics (#12642, #13038, #12837, #12146)
- Rejected invalid cron schedule types and normalized surrounding spaces and tabs so padded schedules remain removable and deduplicate; duration-based retention settings require a unit (#12915, #13018, #12270)
- Coordinated cron updates between both plugins and reported lock failures; anchored relative workspace paths when schedules are set so cron cannot select a different directory (#12632, #13170)
- Backed up existing Hermes plugin paths before replacement and attempted restoration after link failures, retaining backups if restoration fails; detected broken and incomplete plugins (#12645)
- Limited Hermes uninstall to supported ws-ckpt configuration entries, preserving unrelated configuration, ownership, permissions and extended attributes; stopped local removal with a manual-cleanup hint when cleanup or metadata preservation cannot be completed safely (#12640)
- Escaped control characters in unregister and recover confirmation paths to prevent forged terminal lines; operation targets are unchanged (#13433)
- Reported the correct OpenClaw cleanup removal count instead of always returning zero (#13605)
- Fixed Hermes cron module loading in RPM and installation-layout tests; plugin runtime behavior is unchanged (#13637)

## 0.7.6

### Changed
- Required OpenClaw >= 2026.4.24 for plugin installation; granted conversation hook access and verified the running gateway before restart (#11982)
- Rejected workspace recovery through symlinked parents or when parent paths or staging directories change during recovery (#11599)
- Reclaimed superseded successful guarded rollback receipts at capacity, protecting pending, unknown and current-generation receipts. Missing evidence does not prove a rollback never ran (#11839)

### Fixed
- Applied the daemon's seccomp restrictions to all existing daemon threads (#11280)
- Resolved standalone `-w .` and `-w ..` relative to the CLI caller's physical working directory (#11316)
- Included files overwritten by reflink copies in diff and rollback previews; guarded rollback rejects a changed diff when such a write occurs after preview (#11838)
- Rejected OpenClaw default checkpoint, rollback, preview and deletion requests while the configured workspace is unready, and skipped automatic checkpoints. Workspace setup supports registered IDs; concurrent configuration updates report retryable errors instead of using a stale workspace (#10840)
- Cleared the previous OpenClaw workspace binding and snapshot cache during a switch; list, diff and status report an unready default workspace when setup fails or is still running (#11888)
- Preserved the active OpenClaw snapshot cache when deleting a snapshot in another workspace; a later cache lookup failure no longer turns a successful deletion into an error (#12033)
- Preserved custom checkpoint cron jobs for the same workspace when synchronizing or removing OpenClaw and Hermes schedules (#11323)
- Applied OpenClaw cron updates in request order so a workspace move cannot overwrite newer schedules or recreate disabled jobs (#11805)
- Escaped `%` in scheduled workspace paths. Paths containing a backslash immediately before `%` reject new schedules but still allow removal; schedules containing line breaks or `%` are rejected. Previously installed unescaped `%` jobs remain for manual cleanup (#11837)
- Preserved the existing OpenClaw configuration file on permission and I/O read errors (#11753)
- Honored quoted Hermes `autoCheckpoint` opt-outs such as `"false"` (#11431)
- Scoped Hermes turn-end checkpoint messages to their originating session; missing or consumed messages use the existing default turn note (#11778)

## 0.7.5

### Fixed
- Auto cleanup no longer runs early when `auto_cleanup_interval_secs` is too large to schedule
- `ws-ckpt init` and rollback now see processes running in a bind-mounted subdirectory of the workspace
- `ws-ckpt rollback --preview` reports failure instead of success on an unexpected daemon reply (#10915)
- `ws-ckpt recover` reports failure when it cannot record the unregister step (#10928)
- The daemon refuses to start when a loop image resize fails, instead of writing snapshots to an unmounted directory
- Copying a sparse disk image no longer fills the disk and fails with ENOSPC (#11071)
- `ws-ckpt diff` no longer hangs when btrfs prints many diagnostics (#10547)
- An interrupted `ws-ckpt recover` leaves the workspace link intact, so recovery can simply be retried (#10748)
- A failed `ws-ckpt config` write no longer wipes the existing configuration file (#10837)
- A failed checkpoint no longer leaves the workspace pointing at an unrecorded snapshot
- Recovery guidance after an unmount cycle names the mount that is actually in use (#11186)
- The daemon exits with the socket path in its error instead of staying alive without a working socket (#10911)
- `ws-ckpt list --orphans` no longer lists a new snapshot that reuses a pruned ID
- `ws-ckpt config -g` fails when the daemon does not confirm the new settings (#11319)

## 0.7.4

### Changed
- RPM builds now require Rust >= 1.91 (#10379)

### Fixed
- `ws-ckpt rollback --guarded --json` reports the daemon's rejection code and message for identity rejections instead of `PreflightFailed` (#10563)
- Daemon startup stops if legacy index migration encounters an I/O error or fails to persist the new state; legacy `index.json` is removed only after the new state is saved (#10643)
- Atomic writes no longer follow or overwrite stale `.tmp` symlinks (#10642)
- Hermes and OpenClaw cron matching now handles workspace paths containing apostrophes, avoiding duplicate or orphaned crontab entries (#10469)

## 0.7.3

### Added
- Added `ws-ckpt rollback --json` for machine-readable rollback and preview results, and `ws-ckpt rollback --guarded --json` for the guarded protocol: compatibility checks, exact preview, confirmed execution and durable result lookup; guarded result lookup also accepts valid legacy snapshot IDs (#10233)
- Added `ws-ckpt diff --format json` returning file-level changes and elapsed seconds; omit `--to` to compare against the current workspace (#9368)

### Fixed
- Escaped control characters and backslashes in `ws-ckpt list` table fields, `ws-ckpt status` workspace rows and command receipts so each entry stays on one line; JSON output keeps the original values (#9987)
- Rejected snapshot IDs containing control characters at `ws-ckpt checkpoint` creation before any workspace mutation; historical IDs remain usable through diff, rollback preview, rollback and delete (#9987)

## 0.7.2

### Changed
- Recursive watching no longer follows directory symlinks inside a workspace; writes under a symlink target are detected only by a workspace registered on that target directory (#9988)

### Fixed
- Fixed rollback leaking one inotify watch per watched directory; rollback now releases the retired tree's watches before swapping and fails before the swap if they cannot be detached (#9988, #9986)

## 0.7.1

### Changed
- Documentation: Documented that switching `btrfs-base.btrfs_mount` back to a previous root does not recover pruned snapshot records; subvolumes still on that root are re-adopted as pinned recovered orphans to review with `list --orphans` and delete explicitly (#9856, #9784)
- Documentation: Updated the RPM packaging guide for split-package ownership and `/usr/bin` executables, distinguishing RPM installation from the default `/usr/local/bin` source-install layout (#9863)

### Fixed
- Fixed OpenClaw cron snapshots to use the installed `ws-ckpt` executable discovered from the plugin's PATH, including RPM's `/usr/bin/ws-ckpt`, instead of hardcoded `/usr/local/bin/ws-ckpt`; launcher symlinks remain stable across upgrades (#9892)
- Fixed Hermes plugin initialization with non-mapping `plugins.ws-ckpt` sections; invalid sections now fall back to defaults and environment overrides (#9770)
- Scoped Hermes rollback auto-checkpoint suppression to the originating session; hosts without session identity no longer arm suppression (#9860)
- Rejected blank or null Hermes rollback `preview` values and non-boolean OpenClaw `preview` values before executing rollback (#9796)
- Rejected fractional, boolean and string rollback depths in both plugins; positive integer-valued JSON numbers remain accepted (#9792)
- Removed Hermes `tests/` and `.coverage` from `make install` and `make install-plugins` outputs (#9838)
- Fixed overlapping writers being reported as quiet when one file closes; required a fresh 200 ms quiet interval after observed activity or watcher re-arming (#9756)
- Rejected quiet-window observations affected by recursive watcher registration instead of treating delayed file events as silence (#8494)
- Preserved Hermes checkpoint message truncation markers within the existing 80-character limit (#9595)

## 0.7.0

### Added
- Added `limit` and `cursor` pagination to Hermes `ws-ckpt-list` (#8874)
- Added cached health advisory sampling; `health-check-interval=0` disables periodic diagnostics but retains advisory sampling; warnings are omitted when samples are incomplete or stale (#8774)
- Added skill-only per-turn snapshots, cron schedules and retention management without host plugins; orchestration is model-driven, not a guaranteed lifecycle hook (#9465)

### Changed
- **BREAKING** Changed `make install` to install prebuilt files without building or activation; added selective `install-core`, `install-plugins` and `install-skills` targets (#9222)
- **BREAKING** Defaulted `make install` to `AWPRJ=anolisa`; use `AWPRJ=` for the independent layout (#9462)
- Moved RPM executables from `/usr/local/bin` to `/usr/bin` (#9222)
- Removed ANOLISA discovery contracts from standalone packages; new raw packages require ANOLISA ≥ 0.3.21 (#9222, #9351)
- Improved cursor paging performance on long snapshot histories (#8881)

### Fixed
- Shared one inotify instance across workspaces; exposed missing watcher coverage and queue overflows in ws-ckpt and cosh checkpoint status (#7592)
- Preserved service enablement and activity when rolling back to the legacy unsplit RPM (#9472)
- Rejected unsafe snapshot IDs at the legacy IPC boundary (#7593)
- Detached idle loop associations before remount, with bounded retries for transient device holders (#9385, #9471)
- Enforced a 5 GiB minimum for btrfs-loop `img_size`; invalid configuration now fails startup instead of falling back to defaults; repair legacy values with `ws-ckpt config -g --img-size <GiB>` (#9400)
- Fixed out-of-range `auto_cleanup_keep` ages stopping periodic cleanup; such retentions now keep all snapshots (#9399)
- Honored `btrfs-base.btrfs_mount` and reused persisted native storage roots across restarts; mount changes require restart without data migration (#8943)
- Correctly parsed stringified Hermes rollback `preview`, preventing unintended rollback (#9527)
- Scoped rollback auto-checkpoint suppression to the target workspace and session (#8866)
- Bounded Hermes plugin activation and deactivation commands; failures or timeouts no longer block local installation or cleanup (#8998)
- Persisted Hermes workspace and cron configuration before activation (#3618)
- Resolved symlinked workspace paths in OpenClaw cwd checks (#4768)
- Corrected the skill's rollback parent-chain guidance: `-n 1` selects HEAD and `-n 2` its parent; undoing a completed turn selects that turn snapshot's parent (#9465)
- Corrected ws-ckpt IPC enum indices, payload fields and client-mirror compatibility in the cosh-ng reference; wire encoding is unchanged (#9466)

## [0.6.1] - Unreleased

### Changed

- Install the runtime, host integrations and skill through separate RPMs.
- Place the skill and host plugins in the shared ANOLISA resource directories.

## 0.6.0

### Added
- CI prebuilt packages for ws-ckpt (#7106)
- Pagination for snapshot listings (#3451)
- Reconciliation of interrupted cleanup operations (#3450)

### Changed
- Updated the English ws-ckpt README with restored sections (#6157)
- Improved test coverage of the ops-log record writer (#3738)

### Fixed
- Fixed startup rollback recovery: restore rollback head, finish interrupted rollbacks, and limit repeated daemon restarts (#8570)
- Fixed non-termination when the parent chain contains a cycle (#8467)
- Cleaned up stranded config temp files (#3764)
- Raised the openclaw CLI capture limit past 1 MiB (#4040)
- Fixed btrfs creates under storage pressure (#7888)
- Hardened cron locking: require the lock before writes and keep removal with its owner (#8273, #3755)
- Logged failed recovery index saves (#3605)
- Reused generated checkpoint identifiers (#4780)
- Translated confirm prompts to English (#3930)
- Isolated returned schedule arrays (#4674)
- Refused line breaks in cron-interpolated values (#6774)
- Parsed metadata before snapshotting (#6956)
- Refused cwd-inside workspace updates in both plugins and surfaced init failures (#6216, #6217)
- Hardened diff snapshot handling: isolate temp snapshots, preserve escaped paths, and reject malformed snapshot lists (#6198, #3558, #5695)
- Re-armed the write watcher after rollback (#5054)
- Preserved workspace metadata (#6930)
- Bounded cleanup counts to the u32 range (#3808)

## 0.5.0

### Added
- Unified workspace path identity, conflicting alias registrations are rejected at init
- Workspaces whose init or unregister was interrupted are recovered on daemon restart
- Added guarded rollback V2 protocol and evidence wire variants used by cosh-ng governed tasks, cosh-ng requires ws-ckpt daemon 0.5.0 or newer

### Changed
- OpenClaw tool allowlists are now managed through the OpenClaw config CLI, requiring OpenClaw 2026.2.13 or newer (#3221)
- `/etc/ws-ckpt/config.toml` is now RPM `%config(noreplace)`: upgrades keep admin edits and land new defaults as `.rpmnew`; erase keeps a modified config as `.rpmsave`, restore it manually after reinstall (#3070)

### Fixed
- Fixed empty workspaces being skipped instead of snapshotted
- Fixed checkpoint/rollback silently succeeding on a detached workspace directory, now failing fast with a recovery hint (#3059)
- Fixed `recover --all` exiting 0 when individual workspaces failed (#3069)
- Fixed `rpm -e` wiping the last remaining snapshot copies when recover failed (#3069)
- Fixed checkpoint failures under disk-space pressure by reclaiming deleted subvolumes (#3053)
- Fixed a race when two clients initialize the same workspace concurrently
- Fixed adapter discovery for raw installation layouts
- Fixed OpenClaw plugin install to probe the installed CLI before accepting capabilities (#3116)

## 0.4.5

### Added
- Added bilingual (English/Chinese) sidecar deployment guide (#2965)

### Fixed
- Fixed intermittent bootstrap failure when all loop devices are in use (#2965)
- Scoped sidecar preStop loop cleanup to ws-ckpt-owned devices only (#2965)

## 0.4.4

### Added
- Added guarded checkpoint protocol with identity-fenced snapshot creation, checkpoint state stays verifiable across crashes

### Fixed
- Fixed interrupted rollback state lost on daemon restart, ambiguous candidates are now preserved instead of deleted
- Fixed `config --global` to verify the daemon actually loaded the written config file (#2813)
- Fixed sidecar deployment guide missing the `/etc/ws-ckpt` shared volume required for global config (#2813)
- Fixed error hints to cover containerized deployments and the daemon's mount namespace (#2807, #2814)

## 0.4.3

### Added
- Added k8s sidecar containerized deployment support (#2034)

### Fixed
- Fixed daemon memory leak that caused unbounded growth under sustained checkpoint workloads, eventually leading to OOM (#2554)
- Fixed loop-device backend checkpoint performance under concurrent IO, reducing latency by up to 5x (#2523)
- Fixed bootstrap failure leaving orphan images and loop devices behind, and now reports clear startup errors instead of exiting silently (#1956)
- Fixed init failing with a cryptic EBUSY error when workspace path is already a mount point; now rejected with a clear message (#1798)
- Added RPM component identity declaration for anolisa-cli adapter discovery (#2568)

## 0.4.2

### Added
- Added an telemetry gate to ops log writes (#1509)

### Fixed
- Fixed auto-recover orphan `.pre-init-bak` from interrupted init (#1601)

## 0.4.1

### Added
- Added skip auto-checkpoint after rollback (#1263)

### Fixed
- Fixed workspace sync after config update (#1263)
- Fixed absolute path handling for ws-ckpt in crontab entries (#1263)
- Changed rollback -n offset, pass numAncestors as-is (#1263)

## 0.4.0

### Changed
- **BREAKING** checkpoint `-i`/`--id` flag replaced by `-s`/`--snapshot` as primary; `-i` remains as hidden alias but may be removed in a future release (#1064)

### Added
- Added plugin install/uninstall subcommand (#1005)
- Added component.toml for anolisa-cli adapter discovery (#1005)
- Added rollback preview support with --preview parameter (#1103)
- Added elapsed time display after each CLI operation (#1075)
- Added auto-generated snapshot ID when --snapshot is omitted (#1064)
- Added SLS ops log output for dashboard metrics (#1059)
- Added optional -t flag for diff to compare snapshot against current workspace (#848)
- Added rollback-by-ancestor-count and snapshot DAG tracking (#877)
- Added cron-based scheduled checkpoint snapshots (#819)

### Fixed
- Fixed --snapshot/-s as primary flag and aligned plugin flag handling (#1103, #1064)
- Fixed SKILL.md to sync with actual CLI/plugin implementation (#847)
- Fixed init and recover to guard against replaced workspace symlink (#860)
- Fixed init rsync by dropping --copy-unsafe-links (#873)

## 0.3.3

### Added
- Added per-workspace policy override with hermes/openclaw plugin support (#721)
- Added `/proc` cwd occupant guard for init and rollback (#684)
- Added Hermes adapter runner script (#617)

### Fixed
- Fixed write lock contention and cwd guard deadlock in rollback (#721, #684)
- Fixed input validation for non-UTF-8 paths and path-traversal snapshot IDs (#695, #678)
- Fixed seccomp arch selection, workspace registry concurrency, and RPM packaging (#695, #684)

## 0.3.2

- Fixed openclaw uninstall to remove tool whitelist from config
- Fixed parent path refusal to apply as workspace-level rules for skill and openclaw plugin

## 0.3.1

- Fixed plugin workspace config registration and auto-loading
- Reject workspace paths that are hermes cwd itself or parent
- Fixed plugin tool to prefer explicit workspace parameter over config
- Fixed skill delete requiring --force flag
- Fixed daemon workspace path validation and fswatch fd leak
- Removed unused btrfs_ops.rs module

## 0.3.0

- Added openclaw plugin scaffolding for ws-ckpt
- Added hermes plugin scaffolding for ws-ckpt
- Made ws-ckpt skill agent-agnostic and prompted for workspace at invocation
- Followed `make install` contract for build-all integration
- Fixed bugs in list and diff sub-commands
- Made daemon stateful

## 0.2.0

- Added auto_cleanup feature and switch
- Unified config modification entry through the TOML file
- Added global CLI warning when any workspace>1000 snapshots or filesystem usage>90%
- Fixed backend detection and daemon state recovery logic
- Fixed image size configuration not taking effect after daemon restart
- Removed obsolete fs_warn_threshold_percent parameter
- Fixed config.toml to ship as a sample file

## 0.1.0

- Daemon with Unix Socket IPC and Bincode binary protocol.
- `init` / `checkpoint` / `rollback` / `delete` / `list` / `diff` / `cleanup` / `status` / `config` commands.
- Background scheduler: auto-cleanup, health check, orphan recovery.
- Multi-backend: btrfs-base / btrfs-loop / overlayfs with auto-detection.
- TOML config persistence with runtime hot-reload.
- systemd service with RPM packaging for Alinux 4.
