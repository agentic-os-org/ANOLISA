# Changelog

[中文版](CHANGELOG_zh.md)

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.0.1] - 2026-12-10

**Status: Released**

This release updates only the components listed below.

### Component Versions

| Component | Version |
|-----------|---------|
| cosh-ng | 0.31.0 |
| agent-sec-core | 1.4.1 |
| agentsight | 0.18.1 |
| tokenless | 0.9.9 |
| anolisa | 0.5.1 |
| agent-memory | 0.2.17 |
| skillfs | 0.6.1 |
| ws-ckpt | 0.7.6 |
| os-skills | 0.9.0 |
| aw | 0.2.4 |

### Highlights

- **cosh-ng**: Updated to v0.31.0. Scripts can run one AI task with `cosh --headless`, stream its progress, and stop it at a configured deadline without opening an interactive terminal (#10664, #11329, #11725).
- **agent-sec-core**: Updated to v1.4.1. Operators can see which backends accepted a policy and which failed without one failure blocking the others (#11025).
- **agentsight**: Updated to v0.18.1. Users can find a session by activity time and jump between matching rounds instead of scrolling through the entire trajectory (#11125).
- **tokenless**: Updated to v0.9.9. Build logs, more Git diff formats, and Playwright search results can use less context while retaining compiler errors and page element references (#10710, #11422, #10553).
- **anolisa**: Updated to v0.5.1. Operators can see RPMs whose version or architecture no longer matches the saved record and diagnose RPMs installed outside ANOLISA without being told to reinstall them (#11952, #11923).
- **agent-memory**: Updated to v0.2.17. OpenClaw recall can find names containing less common Han characters such as `𠮷`, and search explicitly reports when no memories match (#10515, #10464).
- **skillfs**: Updated to v0.6.1. On Linux, users can inspect a running managed, read-only multi-source mount to see which copy of a Skill was selected and whether the default view shows it (#10659).
- **ws-ckpt**: Updated to v0.7.6. Rollback previews include files overwritten by copy-on-write copies, and guarded rollback requires a fresh preview if such a write changes the diff (#11838).
- **os-skills**: Updated to v0.9.0. Three default Skills cover container diagnostics, MySQL slow queries, and Redis memory usage, with inspection before changes that require confirmation (#7657, #7981, #7987).
- **aw**: Updated to v0.2.4. Supported Agents can start natively and connect to AW while running. Operators can approve or deny an individual tool call without broadening its standing permissions (#10728, #10729, #11158, #11184).

### Updated

- **cosh-ng**: Updated to v0.31.0. Headless tasks return text or JSON, or stream progress with `--output jsonl`. Callers can select installed Skills and MCP servers and limit execution time and tool calls. Eligible ECS instances can use instance identity for model access; non-ECS users can opt into Alibaba Cloud browser sign-in. In interactive sessions, reading common credential files or running commands that may write files no longer qualifies for read-only auto-approval (#11310, #11344, #11308, #10637, #4972, #6769).
- **agent-sec-core**: Updated to v1.4.1. The opt-in task drift check warns when a proposed action diverges from the confirmed task; it does not replace Cedar authorization. `scan-code` accepts `--code-file FILE` or `--stdin` for larger inputs. On supported Linux hosts, Landlock can preview which Cedar file restrictions it can enforce (#11791, #11908, #11262, #11375, #11760).
- **agentsight**: Updated to v0.18.1. Child Agents are grouped with their parent session when it is known, and sessions without a known parent remain visible. Usage accounting no longer counts reads of stored conversations as new inference. Restarts preserve the original process identity and working directory when they can be recovered safely (#11601).
- **tokenless**: Updated to v0.9.9. Compacts recognized verbose CMake, Ninja and GNU Make logs, along with eligible failed shell output when the host supplies an exit code and supports replacement. Playwright `browser_find` results can be compacted and recovered on supported hosts. Standalone compression keeps the full output if it cannot save the original for recovery; `tokenless stats prune` and `tokenless stats compact` let users apply retention and reclaim space (#10710, #10711, #10775, #10553, #11317, #10780).
- **anolisa**: Updated to v0.5.1. Refreshes the built-in component catalog while keeping legacy installation records readable. `anolisa telemetry upload` skips and counts malformed log entries, continues uploading later records, and retries unread rotated logs (#11667, #10677, #10992).
- **agent-memory**: Updated to v0.2.17. Capture and consolidation consent changes take effect on the next check. An existing empty, unreadable, or invalid consent file blocks automatic writes, and a full index rebuild keeps existing entries for temporarily unreadable files (#9557, #9409).
- **skillfs**: Updated to v0.6.1. `skillfs explain --mountpoint MOUNT --skill NAME` reports the selected source and default-view visibility. SkillFS verifies ownership and worker settings before reusing a managed mount. Skills with parse errors are reported under `other`, and activation changes made during a reload are picked up on the next check (#10659, #11619).
- **ws-ckpt**: Updated to v0.7.6. Unexpected preview replies report failure, and interrupted recovery leaves the workspace link intact for retry. Copies of sparse snapshot storage no longer fill empty regions, and the daemon refuses to start if it cannot resize the storage. OpenClaw clears stale snapshot state when switching workspaces and skips automatic snapshots while the new workspace is unready. OpenClaw and Hermes schedule updates preserve user-created snapshot jobs (#10915, #10748, #11071, #10840, #11888, #11323).
- **os-skills**: Updated to v0.9.0. The default bundle adds `docker-admin` for single-host Docker and Podman, `mysql-admin` for MySQL and MariaDB, and `redis-admin` for Redis and Valkey. `install-openclaw` rejects invalid existing configuration without overwriting it (#7657, #7981, #7987, #11622, #7774).
- **aw**: Updated to v0.2.4. Supported DeepSeek Harness and application-owned Codex Gateway workers can attach by PID and update policy when idle. Python and TypeScript MCP clients can rewrite tool inputs and redact text results without duplicating native adapter checks. Supported SDK tools can attribute concurrent work to the right session (#10728, #10729, #11158, #10593, #10597, #11210, #11294).

### Compatibility

- **cosh-ng**: Headless file tools are off unless explicitly enabled. `--exec=host` runs commands with the caller's OS permissions outside the Cosh sandbox and workspace restrictions. Headless mode ends a task that needs human approval; use interactive mode if the task requires it (#10664).
- **agent-sec-core**:
  - Back up the Policy database with the old daemon stopped. On startup, the new daemon migrates saved Cedar policies and their deployment snapshots to `seccore.system` revision 3; old exports and scripts that name an older schema revision still need manual changes before reimport. Scope is read-only: manage deployments through the source Policy. On downgrade, restore the pre-upgrade database. See the [policy upgrade guide](docs/user-guide/en/agent-sec-core/policy-cli.md) (#10814, #11295).
  - The built-in selector now matches `cosh`, the RPM interactive entry point. If you rely on automatic policy deployment for Linux raw interactive sessions or headless tasks, set the `cosh` entry's `processName` to `cosh-shell` or `cosh-core`, respectively, in `/etc/agent-sec/agent-types.json` before upgrading the daemon. After restarting it, use `binding list` and `binding get` to verify the expected root PID and `READY` status. See the [Cosh-NG upgrade instructions](https://github.com/agentic-os-org/ANOLISA/blob/sec-core/v1.4.1/docs/user-guide/en/agent-sec-core/policy-cli.md#L750-L769) (#11040).
  - Upgrade clients that strictly decode the old `BindingView` format alongside the daemon. Such clients reject a `binding get` response containing deployment details, and a single record with those details makes the entire `binding list` page fail to decode (#11025).
- **agentsight**: Restarts no longer fall back to the server's root identity. If the Agent's credentials cannot be verified, the restart is rejected. The configuration format is unchanged (#11601).
- **tokenless**: Local statistics now expire after 30 days and saved before/after text after 7 days. To keep both indefinitely, set `stats_retention_days` and `stats_text_retention_days` to `0` before upgrading. For a full standalone adapter bundle from source, select Tokenless without AW (#10780, #9736).
- **anolisa**: Update scripts that call `anolisa osbase` or `anolisa system`. Upgrading does not remove the helper on Linux hosts previously configured with `anolisa system setup`; follow the [helper retirement guide](docs/user-guide/en/getting-started/installation.md#retiring-anolisa-system-helper) (#10677).
- **skillfs**: Before replacing 0.5.9, stop each managed mount with the old `skillfs stop MOUNT`. File-based activation requires a real `.skill-meta` directory and a regular `activation.json`, not symlinks.
- **ws-ckpt**: Installing the plugin requires OpenClaw 2026.4.24 or later. Recovery rejects symlinked parent paths. Clean up old scheduled jobs whose workspace paths contain unescaped `%`. A missing guarded rollback receipt does not prove the rollback never ran: superseded successful receipts can be reclaimed (#11982, #11599, #11837, #11839).

## [2.0] - 2026-11-30

### Component Versions

| Component | Version |
|-----------|--------|
| cosh-ng | 0.30.4 |
| agent-sec-core | 1.3.1 |
| agentsight | 0.17.1 |
| tokenless | 0.9.7 |
| anolisa | 0.4.3 |
| agent-memory | 0.2.16 |
| skillfs | 0.5.9 |
| ws-ckpt | 0.7.4 |
| os-skills | 0.8.1 |
| aw | 0.2.2 |

### Highlights

- **aw**: Updated to v0.2.2. One configuration can apply sec-core security checks and Tokenless output compression across supported Agents. Operators can observe a rule on selected Agents before enforcing it (#9736, #10520).
- **cosh-ng**: Updated to v0.30.4. On eligible ECS instances, users can finish OS Console authorization and continue their original question. Approval cards show the full command and flag output that may expose sensitive data (#10532, #10718).
- **agent-sec-core**: Updated to v1.3.1. Cedar rules can protect a directory tree as new files appear, and sandboxed commands can write to a workspace while selected subdirectories stay read-only (#10523, #10306).
- **agentsight**: Updated to v0.17.1. Operators can investigate low prompt-cache hit rates, compare workspace snapshots from an Agent trajectory, and query imported AW execution records (#10197, #9795, #10402).
- **tokenless**: Updated to v0.9.7. Build and test logs use less context without losing failure diagnostics. Compressed Playwright snapshots retain the element references an Agent needs for its next action (#10342, #10383, #10439).
- **anolisa**: Updated to v0.4.3. Status output shows where to check AW Provider health and recent executions, and the bundled RPM repository now uses HTTPS (#10377, #10312).
- **skillfs**: Updated to v0.5.9. Users can see which copy of a Skill will appear before mounting and learn immediately if the background mount fails (#10100, #9913).
- **ws-ckpt**: Updated to v0.7.4. Scripts can compare files, preview a guarded rollback, confirm it, and look up the outcome instead of parsing terminal output (#9368, #10233).
- **os-skills**: Updated to v0.8.1. Source installs and packages now deliver the same released Skills, and MCP setup preserves configuration files it cannot safely merge (#10023, #9769, #10668).

### Updated

- **aw**: Updated to v0.2.2. Applications can use Python or TypeScript SDKs; Codex and DeepSeek Harness gain native integrations. Supported integrations can replace checked tool inputs or text results, and the sec-core Provider can mask just the sensitive spans. Audit records show instance exits and gaps in observation. A Codex Shell result with no exit status is not recorded as a success (#10211, #10533, #10402, #10610).
- **cosh-ng**: Updated to v0.30.4. `cosh guide` returns to the previous settings page and asks before discarding unsaved AI settings. In an approval card, press `d` to page through the command before approving it; live terminal output is not redacted. Incomplete health checks are marked as such, and ordinary commands incur less overhead under memory pressure (#10719, #10718, #10518, #9998, #10786).
- **agent-sec-core**: Updated to v1.3.1. Startup authorization uses the current Cedar policies and denies access if they cannot be read or compiled. Optional sandbox controls include Landlock write restrictions and a Docker backend that rejects permissions it cannot enforce. With its runtime installed separately, Skill Score can plan and score an assessment of a selected Skill (#9902, #10391, #9906, #9430).
- **agentsight**: Updated to v0.17.1. `agentsight cache` and the Dashboard compare hit rates against a baseline and show how many calls reported cache usage. Trajectory steps link to snapshot diffs. On Linux, the AW state owner can configure audit import and query the records with `agentsight aw-audit` (#10197, #9795, #10402).
- **tokenless**: Updated to v0.9.7. Recognized Maven, Gradle, CTest, Ninja and CMake logs retain build errors and test results. On hosts that support replacement and recovery, `tokenless retrieve <hash>` restores the exact Playwright snapshot. Optional compression of embedded JSON, CSV and TSV leaves the surrounding text unchanged (#9975, #10249, #10342, #10383, #10439, #9370).
- **anolisa**: Updated to v0.4.3. For AW-managed sec-core and Tokenless integrations, `anolisa adapter status` points to `aw inspect` for Provider status and recent executions. Repository validation explains why a URL was rejected without echoing credentials, and Linux x86_64 users can install `sec-core-skill-score` separately (#10377, #10587, #9430).
- **skillfs**: Updated to v0.5.9. `skillfs explain --config PATH` reports the selected source and default-view visibility, with `--format json` for scripts. Duplicate names no longer consume extra Skill slots, and background mounts report success only once FUSE is ready (#10100, #10560, #9913).
- **ws-ckpt**: Updated to v0.7.4. `ws-ckpt diff --format json` reports file changes; `ws-ckpt rollback --guarded --json` reports the reason for identity rejections. If the daemon cannot save a migrated snapshot index, it stops and leaves the old index intact (#9368, #10563, #10643).
- **os-skills**: Updated to v0.8.1. A release catalog selects the Skills installed from source, shipped in packages and advertised by Cosh. `setup-mcp` preserves files it cannot decode as UTF-8 and valid JSON whose root is not an object; malformed but decodable JSON still follows the existing backup procedure (#10023, #9769, #10668).

### Compatibility

- **aw**: Upgrade AW, Providers and SDKs together and remove overlapping native Hooks before enabling AW. For connections, replace `aw agent connect` with `aw connect`. If a script used `--pid PID --remove` to detach Hooks, use `aw disconnect --config FILE --agent TARGET --pid PID` without `--remove`. Replace `aw instance update` with `aw update` and `aw status` with `aw service status`. Validate the configuration and restart affected instances (#10279, #9736).
- **cosh-ng**: Remove calls to `cosh-switch`. To manage a login shell on supported systems, use `cosh login status`, `cosh login set` or `cosh login restore`. Each user must run `/mcp trust <server>` for each existing stdio MCP server to resume automatic startup (#9968, #10359).
- **agent-sec-core**:
  - Before restarting, remove `--authorization-config` and its file argument from launch commands and systemd drop-ins. The daemon rejects the flag even when the Gateway is disabled. The old file is not converted: migrate any required environment constraints to PAP-managed Cedar policies and upgrade authorization clients alongside the daemon (#10053).
  - Policy files now default to Cedar; pass `--language json` for JSON policies. The credential Gateway is off by default. If you use it, upgrade the Gateway with the daemon, update credential policies, re-register credentials and start the daemon with `--enable-gateway` (#9858, #9836, #10258, #10220).
  - For Cosh Hook sandbox permissions on RPM installs, migrate `AGENT_SEC_COSH_SANDBOX_PERMISSIONS` to `/etc/agent-sec/sandbox/permissions.json.template` (#9954).
- **agentsight**: Upgrade the client and enforcer together, even if packaged separately. The activation record layout and profile markers changed in 0.17.0; allow incompatible pinned engines to be reinstalled. Keep `.secret_salt` with the encrypted configuration when upgrading or rolling back. Snapshot access requires Dashboard authentication and a compatible local ws-ckpt CLI and daemon. Restore is off by default and still requires confirmation when enabled (#9795).
- **tokenless**: Playwright snapshot compression is on by default. Clients that strictly validate responses must upgrade Core and the Python SDK together or set `TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` until both are upgraded (#10439).
- **anolisa**: If `/etc/anolisa/repo.toml` still points to the old HTTP RPM mirror after upgrading, update it to the HTTPS mirror at `mirrors-ssl.aliyuncs.com` (#10312).
- **os-skills**: Installing Skills from source now requires Python 3.6 or newer. If `setup-mcp` rejects an existing file because of its encoding or JSON root type, repair the file before retrying (#10023, #9769, #10668).

## [1.7] - 2026-11-16

### Component Versions

| Component | Version |
|-----------|--------|
| cosh-ng | 0.29.1 |
| agent-sec-core | 1.2.1 |
| agentsight | 0.16.2 |
| tokenless | 0.9.5 |
| anolisa | 0.4.1 |
| agent-memory | 0.2.16 |
| skillfs | 0.5.7 |
| ws-ckpt | 0.7.2 |
| os-skills | 0.7.0 |
| aw | 0.1.1 |


### Highlights

- **cosh-ng**: Updated to v0.29.1, automatically connects eligible ECS instances to OS Console models and improves Skill discovery, users can start without manual authentication while keeping existing provider choices (#9449, #9460, #9885)
- **agent-sec-core**: Updated to v1.2.1, adds Cedar file-access rules, explicit Sandbox execution, and optional credential protection, users can restrict Agent file operations and reduce direct exposure of real credentials (#9794, #9895, #9793, #9896)
- **agentsight**: Updated to v0.16.2, restores tracing for newer Claude Code builds and tightens Dashboard authentication while expanding Agent coverage, operators get more complete call and Token records without exposing local data to unrelated web pages
- **tokenless**: Updated to v0.9.5, bundles RTK and enables recoverable Git diff compression with additional HTML and pnpm output handling, agents use less context while retaining search matches, data types, and access to original compressed content (#9324, #9633, #9757, #9791)
- **anolisa**: Updated to v0.4.1, improves component and extension lifecycle management and telemetry service configuration, administrators can manage integrations without losing discovery metadata or user-edited files (#9661, #9951, #9952)
- **agent-memory**: Updated to v0.2.16, preserves pre-restore data independently, backs up overwrite imports, and retries failed index writes, users get safer recovery and explicit feedback when search data is incomplete (#10007, #9929, #9928)
- **skillfs**: Updated to v0.5.7, makes promoted Skills immediately visible and guards managed-process cleanup, agents get consistent discovery without cleanup terminating unrelated processes (#9820, #9825)
- **ws-ckpt**: Updated to v0.7.2, releases old directory watches before rollback and improves concurrent-write detection and snapshot management, users can repeatedly recover workspaces without accumulating watcher resources or mistaking active writes for idle periods (#9988, #9986, #9756, #9465)
- **os-skills**: Updated to v0.7.0, retires eight general-purpose bundled Skills and protects unowned directories during source installation, users get an OS-focused Skill set without silently replacing existing local Skills
- **aw**: First release v0.1.1 in Agentic OS, composes security checks, output processing, and custom rules across supported Agents, users can manage native instances and update policies at supported idle boundaries without replacing their Agent's model, UI, or permissions (#9881, #9959, #9837)

### New Components

- **aw**: First release v0.1.1 in Agentic OS, supports AgentScope, Claude SDK, Hermes, OpenClaw, Pi, Qoder CLI, Qoder SDK, and QwenPaw through one configuration; combines sec-core checks, Tokenless output handling, and custom rules; exposes instance state, audit, and completed-work records; and improves shared-service responsiveness, QwenPaw startup, backend readiness waits, and native denial and timeout handling, users can inspect and govern multiple Agents while preserving native authorization and each integration's supported update boundary (#9881, #9959, #9837)

### Updated

- **cosh-ng**: Updated to v0.29.1, allows identity switching, disabling automatic ECS access, and cancelling activation waits without overwriting configured providers; discovers additional and custom-prefix Skill directories without treating reference documents as separate Skills; reports stopped or incomplete workspace watching; shows completion only for turns without assistant text; and prevents automatic-model settings or departed-project choices from leaking into user configuration, users get more predictable startup, discovery, and runtime feedback (#9449, #9460, #7592, #9118, #9885, #9871)
- **agent-sec-core**: Updated to v1.2.1, accepts supported Cedar file read, write, and delete restrictions and reviewable policy suggestions; rejects unsupported policy or enforcement environments; adds standalone Sandbox execution with explicit OS permissions and resource-specific Cosh approval; substitutes credentials for authorized GitHub requests through the gateway; rejects retired credentials and isolates connection faults; and improves CJK-adjacent sensitive-data and script scanning while rejecting blank prompt input, administrators get enforceable boundaries and actionable failures rather than silently ignored restrictions (#9794, #9895, #9868, #9793, #9894, #9896, #9867, #9786)
- **agentsight**: Updated to v0.16.2, adds Qoder CLI call observation and Cline trajectory parsing, including Node/V8 launch variants and delayed usage records; restores newer Claude Code TLS capture and includes new processes and late-loaded libraries; protects explicitly configured secret files from selected Agent process trees in block mode; restricts the local Dashboard authentication bypass to same-origin pages and local CLI tools; preserves Codex, Gemini, and inline tool-result attribution, completion times, and Token usage; and improves savings sorting, exports, concurrent writes, timeouts, and resource analysis, operators can inspect more complete records while keeping cross-site callers authenticated
- **tokenless**: Updated to v0.9.5, runs embedded RTK through `tokenless rtk` and fixes its leading `--` delimiter; retains all added and removed Git diff lines with original-output recovery; converts supported HTML strings inside JSON into recoverable Markdown views without changing surrounding data; compacts recognized pnpm installation logs; preserves search matches, requested line windows, JSON types, and malformed Qoder result envelopes; revokes old OpenClaw recovery grants after compaction; and retries concurrent Stash initialization while reducing Linux Hook process overhead, agents get smaller supported outputs with safe passthrough when a transformation cannot preserve the required information (#9324, #9866, #9633, #9757, #9791, #9615, #9226, #9893, #9789)
- **anolisa**: Updated to v0.4.1, preserves component discovery and integration records during upgrades, repairs, and removal; uses Cosh extension management while retaining system extensions and user changes; resolves Agent Memory adapter paths from the installation layout; refreshes the embedded component catalog and command-help guidance; escapes executable paths in telemetry service units; and exposes action warnings in structured JSON, administrators can diagnose lifecycle and service problems without relying on stale paths or stderr parsing (#9661, #9951, #9952)
- **agent-memory**: Updated to v0.2.16, preserves a separate pre-restore tree for every successful snapshot restoration and stops before moving live files if staging cannot be reserved; validates archives and reclaims incomplete or aged snapshots; coordinates concurrent index upgrades and retries failed startup or incremental writes; reports incomplete indexes instead of successful empty or partial search results; validates overwrite-import paths and creates private backups before clearing existing Markdown; rejects ambiguous edits and incomplete exports; and fixes long Chinese lines, date-like path terms, and OpenClaw cleanup, users can recover previous data and diagnose partial imports or unavailable indexes without losing access to file-search tools (#10007, #9898, #9911, #9928, #9929, #9904)
- **skillfs**: Updated to v0.5.7, immediately exposes promoted Skill directories, distinguishes owned tasks from same-name or reused processes during cleanup, accepts valid closing hashes in contract sections, preserves pip installs and wrapped or multiline Shell commands, and improves usage counts for unusual text, duplicate names, or missing workspaces, agents and operators get consistent Skill contents, safer cleanup, and more accurate usage records (#9820, #9825, #9826, #9821, #9824, #9823, #9822, #9530)
- **ws-ckpt**: Updated to v0.7.2, waits for a fresh quiet interval after concurrent writes, detaches retired-tree watches before rollback and attempts to restore watching afterward with explicit error reporting, improves snapshot-list pagination and Skill-driven per-turn or scheduled retention workflows, rejects malformed preview and rollback-depth inputs, scopes post-rollback snapshot suppression to the originating workspace and session, resolves OpenClaw cron binaries from the installed path, and tolerates malformed Hermes configuration, users get bounded rollback failures and more reliable snapshot scheduling and workspace activity detection (#9756, #8494, #9988, #9986, #8881, #9465, #9796, #9792, #9860, #9892, #9770)
- **os-skills**: Updated to v0.7.0, removes `github`, `humanizer`, `image-gen`, `pdf-reader`, `xlsx`, `regex-mastery`, `shell-scripting`, and `upgrade-alinux-kernel` from the default bundle and OpenClaw/Hermes inventories; records source-installed Skill ownership so installation refuses unowned same-name directories and uninstall removes only recorded directories; keeps OpenClaw configuration, backups, and device-authentication files private across repeated installs; and corrects MCP validation and ECS, kernel-development, and checkpoint guidance, users get a maintained OS-focused bundle with safer installation and credential handling

### Compatibility

- Upgrade component cores, integration plugins, and Skill packages together; related RPM versions must match. Back up configuration and important data before upgrading.
- **agent-sec-core**: For legacy source installations, `/etc/systemd/system/agent-sec-core.service` overrides the new unit under `PREFIX/lib/systemd/system`; reloading and restarting alone do not switch to the new executable or configuration. Inspect and back up the active unit, configuration, and administrator drop-ins before retiring only the confirmed obsolete override. Follow the [legacy service migration guide](docs/user-guide/en/agent-sec-core/index.md#migrate-a-legacy-source-installed-service) and verify the active unit and execution paths after restarting.
- **tokenless**: Replace direct `rtk` calls with `tokenless rtk`. Recoverable Git diff compression is enabled by default; set `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` to disable it (#9324, #9633). Since v0.9.4, source installation, framework registration, and removal default to `AWPRJ=anolisa`; existing independent layouts are not migrated automatically. To retain or remove an existing independent installation, explicitly pass `AWPRJ=` with the original `INSTALL_PROFILE` and path overrides. See the [source-install migration notes](src/tokenless/CHANGELOG.md#094---2026-11-06). RPM/raw layouts and runtime configuration paths are unchanged (#9462).
- **cosh-ng**: Remove `--pin` from `cosh-cli checkpoint create` calls. Newly created snapshots are unpinned and may be removed by automatic count or age cleanup (#9897).
- **ws-ckpt**: btrfs-loop images must be at least 5 GiB. Changing the storage location does not migrate old snapshots. Recursive watching no longer follows directory symlinks inside a workspace; register the target directory separately. Skill-driven snapshots are model-orchestrated and are not guaranteed to run after every turn (#9400, #8943, #9988, #9465).
- **agentsight**: Upgrades preserve existing configuration; add the required Qoder CLI process and network rules to enable observation. Cross-site Dashboard API calls require a valid token. Default `dnf` installation includes integration plugins requiring Node.js 22 or later; use `--setopt=install_weak_deps=False` to skip them.
- **os-skills**: Adjust workflows that depend on the eight removed default Skills. For legacy source installations without an ownership inventory, back up existing Skills before running `REPLACE_UNOWNED=1 make install`; RPM upgrades do not require this step.
- **anolisa**: Telemetry commands using `--json` expose warnings in the `warnings` array; update scripts that previously read them from stderr. Existing telemetry units are not rewritten automatically; regenerate them during image preparation or when intentionally enabling collection (#9951, #9952).
- **aw**: Install and enable the corresponding Providers, backends, and rules. OpenClaw does not support checked input replacement before tool execution; post-tool output processing cannot undo tool side effects. Native permission denials retain precedence, and policy-update support depends on the Agent and launch mode.
- **agent-memory**: Restart all services sharing a memory directory after upgrading, and do not delete the restore lock while they run. Pause other writers during overwrite imports and retain the backup because later failures can still leave a partial import. Retained pre-restore data requires manual cleanup; preserve it when downgrading (#9898, #9929, #10007).

## [1.6.1] - 2026-11-04

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 1.1.1 |
| agentsight | 0.15.3 |
| tokenless | 0.9.0 |
| agent-memory | 0.2.12 |
| os-skills | 0.6.3 |
| anolisa | 0.3.20 |
| skillfs | 0.5.4 |
| ws-ckpt | 0.6.0 |
| cosh-ng | 0.28.0 |

> **Release composition:** These versions are pinned to the Agentic OS 1.6.1 component release
> and may differ from rolling or Nightly component manifests on `main`.

> **Note:** copilot-shell and os-skills are unchanged since v1.6; they are listed to show the
> complete stack composition. This release updates component RPMs only and does not publish a
> new Agentic OS system image.

### Highlights

- **cosh-ng**: Updated to v0.28.0, prevents project configuration and changed commands or hooks from weakening approval boundaries while bounding session and diagnostic storage, users get safer long-running shell sessions with predictable disk use (#7244, #6787, #6788, #7157, #7158, #7159)
- **agent-sec-core**: Updated to v1.1.1, makes policy reconciliation and policy storage more resilient, scans command strings passed to Python process APIs, and standardizes the SkillSec CLI, administrators get more consistent enforcement and actionable recovery paths (#6944, #8782, #9128, #8907)
- **agentsight**: Updated to v0.15.3, activates structured file protection and expands local trajectory, token, cost, export, HTTP, and resource analysis, operators get more complete and accurate Agent observability across supported runtimes
- **tokenless**: Updated to v0.9.0, preserves complete JSON shape and numeric literals while validating RTK output before further compression, agents avoid silent tool-result changes and can use TOON spec v4.4 when compatible (#8814, #7784, #7752, #8901)
- **anolisa**: Updated to v0.3.20, recognizes container deployments, preserves user-added or edited Skill files when disabling OpenClaw and Hermes installations with per-file Skill ownership records, and provides actionable adapter-path recovery guidance, administrators can identify container deployments and recover failed adapter lifecycle operations (#8206, #6221, #9220)
- **agent-memory**: Updated to v0.2.12, rechecks capture consent, isolates new observations by Agent, publishes overwrite operations atomically, and validates snapshot restoration, users get more reliable memory writes, recovery, and retrieval (#8865, #7776, #8982, #7631)
- **skillfs**: Updated to v0.5.4, recovers managed mounts, hides installation staging state, and refreshes discovery immediately after Skill moves, agents see a consistent Skill view during installation and runtime changes (#8883, #7767, #9124)
- **ws-ckpt**: Updated to v0.6.0, resumes interrupted rollbacks, rejects checkpoints under unsafe btrfs pressure, and paginates large snapshot sets, users can recover workspaces without compounding storage or index damage (#8570, #7888, #3451)

### Updated

- **cosh-ng**: Updated to v0.28.0, ignores project-level `approval_mode`, `allowed_tools`, and configuration hooks that would lower system or user security; binds command approval and project-hook consent to exact content; enforces 100 MiB/7-day session and 20 MiB/3-day diagnostic-log budgets; redacts access keys and PEM material; and fixes routing restoration, timeout prompts, approval cards, special-filename diffs, and low-space checkpoint handling, users retain secure and stable sessions without unbounded local state (#7244, #6787, #6788, #7158, #7157, #7159, #7396, #7350, #7489, #7333, #8042)
- **agent-sec-core**: Updated to v1.1.1, rejects stale policy results, supersedes exhausted Apply retries with newer Delete intents, recovers SQLite state deterministically, and falls back to `/var/lib/agent-sec/policy/policy-state.db` when the default location is unsafe; Python `os.system`, `os.popen`, and `subprocess` command strings now use the existing Shell rules; `skillsec` is the primary command group with `skill-ledger` retained as an alias; YAML-sensitive Skill names remain valid; and the unsupported `scope create --cgroup-id` option is removed, administrators get a more predictable system security service and clearer migration behavior (#6944, #8782, #9128, #8907, #8948, #9134)
- **agentsight**: Updated to v0.15.3, lowers structured file policies into enforceable kernel rules for deletion, rename or exchange, truncation, and ordinary writes; discovers Gemini CLI, Hermes, and Claude SDK sessions; removes collected trajectories when source histories are cleared; retains partial, usage-only, and bare JSON SSE token records; scopes accuracy analysis to the latest answered request; preserves developer instructions, tool completion times, and local identities in ATIF; decodes stacked HTTP content encodings; validates resource evidence before reporting thresholds; and reduces missed TLS traffic and capture-query memory, operators receive file-protection status and analysis that reflect the evidence actually collected
- **tokenless**: Updated to v0.9.0, retains empty fields, `null` values, and array positions in complete JSON candidates; falls back to exact JSON when TOON cannot preserve a number's value or type; upgrades TOON encoding to spec v4.4; resumes post-tool compression only when the executed RTK command and byte-identity evidence match; and emits `compress-response` and `compress-schema` payloads without an added newline, agents can compress supported responses without changing their structure, numeric meaning, or emitted bytes (#8814, #7784, #7752, #8901, #7789, #7796)
- **anolisa**: Updated to v0.3.20, reports container deployments as `container` instead of inheriting the host cloud product, preserves user-added or edited OpenClaw and Hermes Skill files on disable when their installation records track per-file Skill ownership, refuses cleanup through redirected or dangling ancestor directories while retaining installation records, explains how to recover adapter operations rejected by path boundaries, and returns standard JSON envelopes for telemetry lifecycle commands, administrators can identify container installations and recover lifecycle failures (#8206, #6221, #9220, #8706)
- **agent-memory**: Updated to v0.2.12, rechecks persisted OpenClaw capture consent on every automatic observation, immediately attributes new observations to `MCP_CLIENT_NAME`, prepares replacement files before `mem_edit` or `mem_write` publication, limits `mem_revert` to the requested file, verifies gzip snapshots before restoration, starts watching before indexing, treats dotted filenames and Boolean-looking terms as literal search text, reports corrupted index rows, and publishes all 38 runtime tools in the packaged catalog, agents receive current, isolated, and recoverable memory results across write, revert, startup, and search paths (#8865, #7776, #8982, #9082, #7631, #8880, #9127, #9089, #8012, #8854, #9148)
- **skillfs**: Updated to v0.5.4, lets `skillfs mount --config mount.toml --managed` recover a failed worker from the startup configuration while reading current sources, starts reliably on dot-prefixed mountpoints and slow hosts, keeps Flat and Hermes staging directories hidden, removes stale discovery entries after moving a Skill, leaves ambiguous npm commands unchanged when Yarn is selected, and treats `--logs-dir` literally, agents and operators see consistent mounts, installation state, discovery, and statistics (#8883, #8080, #7767, #7742, #9124, #9003, #9180)
- **ws-ckpt**: Updated to v0.6.0, finishes interrupted rollbacks after daemon restart and restores the correct rollback head, rejects new checkpoints when btrfs data or metadata reaches safety thresholds, paginates snapshot listings, verifies cron-lock ownership and rejects line breaks in scheduled values, isolates temporary diff snapshots and rejects malformed lists, validates metadata and parent chains before snapshot creation, refuses plugin updates from inside a workspace, surfaces initialization failures, and re-arms file watching after rollback, users can operate large or stressed workspaces with bounded failure and recovery behavior (#8570, #7888, #3451, #8273, #3755, #6774, #6198, #3558, #5695, #6956, #8467, #6216, #6217, #5054)

### Compatibility

- **agent-sec-core**: `scope create --cgroup-id` has been removed; use `--pid`, `--process-name`, or `--executable`, and confirm that the system-level daemon is running after upgrade (#9134).
- **agentsight**: The Enforcer protocol moves from v4 to v5 and is not backward compatible; upgrade AgentSight and Enforcer together. The default CPU throttle target is 25% of one logical CPU and the default connection capacity is 128.
- **tokenless**: Complete JSON compression no longer removes empty fields or values. External TOON consumers must support spec v4.4 (#8814, #7752).
- **anolisa**: Consumers of `product_type` must accept the new `container` value; refresh or remove stale `PRODUCT_TYPE` declarations from container images. Skill-file preservation requires per-file Skill ownership records; legacy OpenClaw and Hermes installation records without them still use whole-directory cleanup after path validation. Back up user-added or edited Skill files before disabling these legacy installations (#8206, #6221).
- **agent-memory**: Upgrade the server and adapters together to v0.2.12 because older servers reject the new `memory_capture` hook. Validate time-decay settings before upgrade (#8865, #8701, #8699).
- **ws-ckpt**: Refusing checkpoint creation under storage pressure is expected protection. Plugin updates cannot run from inside the workspace, and cosh-ng v0.28.0 or later is required for the updated protocol.

## [1.6] - 2026-10-16

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 1.0.1 |
| agentsight | 0.14.2 |
| tokenless | 0.8.7 |
| agent-memory | 0.2.10 |
| os-skills | 0.6.3 |
| anolisa | 0.3.18 |
| skillfs | 0.5.2 |
| ws-ckpt | 0.5.0 |
| cosh-ng | 0.27.0 |

> **Release composition:** These versions are pinned to the Agentic OS 1.6 stable release
> and may differ from rolling or Nightly component manifests on `main`.

> **Note:** copilot-shell, os-skills, and ws-ckpt are unchanged since v1.5;
> they are listed to show the complete stack composition.

### Highlights

- **cosh-ng**: Updated to v0.27.0, adds managed-installation update notices and IMDSv2-aware regional telemetry while making login fallback safe, users can discover upgrades at an idle prompt and retain shell access when Enhanced startup fails (#3465, #3406, #3395)
- **agent-sec-core**: Updated to v1.0.1, ships the root-owned V2 daemon as the default runtime in the Agentic OS 1.6 RPM and Raw packages for policy, scanning, observability, and Skill Ledger operations and hardens daemon, storage, and SkillFS integration, administrators get one system-wide security control plane with explicit migration boundaries (#3257, #6551, #7563, #3295, #6826, #6931, #7122, #7629)
- **agentsight**: Updated to v0.14.2, unifies SQLite storage under a hot-reloadable total budget and improves provider parsing, token accounting, trajectory analysis, dashboards, and enforcement reliability, operators get more complete and accurate Agent observability across supported runtimes (#7478, #7329, #7193, #7398, #6562)
- **tokenless**: Updated to v0.8.7, adds QwenWorkCN local-mode integration and same-turn OpenClaw compression, enables complete HTML rendering by default, and preserves numeric, schema, and archived-conversation fidelity, agents can reduce more live context without silently changing tool results (#7257, #7124, #3473, #7069, #7048, #7042)
- **anolisa**: Updated to v0.3.18, adds Intel Mac delivery, the sec-core Raw backend, and QwenWorkCN Tokenless management while hardening installation, updates, logs, telemetry, and rollback records, administrators can deploy the 1.6 stack on more platforms with safer recovery (#3448, #6551, #7368, #7635, #6450, #7197)
- **agent-memory**: Updated to v0.2.10, adds verified Linux x86_64 and ARM64 Raw packages, discoverable deferred tools, and clean MCP child shutdown, users can install without a source build and reload the OpenClaw plugin without leftover memory processes (#7648, #7649, #7645, #7482, #7661)
- **skillfs**: Updated to v0.5.2, connects authenticated notifications and live-source resolution to the Rust sec-core daemon and hardens hidden-Skill writes, watchers, mount recovery, parsing, and large notification handling, operators get safer and more consistent Skill views under mutation and shutdown (#3295, #5382, #4530, #6202, #7297, #7189)

### Updated

- **cosh-ng**: Updated to v0.27.0, shows an available-update command only for managed installations at a safe idle prompt, discovers regional SLS endpoints on IMDSv2-only instances while preserving older metadata compatibility, and starts the native login shell only when Enhanced startup fails before side effects, users receive actionable upgrade guidance without duplicate login sessions or unmanaged-install noise (#3465, #3406, #3395)
- **agent-sec-core**: Updated to v1.0.1, in the Agentic OS 1.6 RPM and Raw packages, moves PII, prompt and code scanning, Security Events, observability queries, Policy/Scope/Binding reconciliation, and Skill Ledger trust into a root-owned V2 daemon; adds owner-scoped queries, local-model scanning, system-wide signing and default Skill directories, reproducible V2 RPM builds and V2 Raw packages, root-daemon verification, connection limits, retention, SQLite path checks, and bounded SkillFS notification responses; removes legacy local execution from the V2 CLI, selected V1 commands, and SkillSec key rotation, administrators can operate a hardened shared security service while preserving clear ownership and revocation rules (#3257, #6551, #7563, #3286, #3384, #6596, #6679, #6745, #6826, #3295, #6931, #7099, #7419, #7188, #7122, #7103, #7295, #7296, #7629)
- **agentsight**: Updated to v0.14.2, applies a configurable 2200 MB default budget across SQLite stores and trims the largest stores first; records body-less calls when an agent exits; strengthens Anthropic, Gemini, Codex, Responses, legacy completion, HTTP/2, SSE, tool-call, finish-reason, tokenizer, and token-usage handling; accepts `--db` in query commands and improves agent discovery, trajectory filters, batch analysis, reuse labels, semantic search, dashboard pagination and metrics, interruption aggregation, storage maintenance, audit validation, enforcement, OOM detection, and legacy-kernel compatibility, users can query and analyze longer-running Agent workloads with fewer missing or misattributed events (#7478, #7329, #7193, #7398, #6562, #7385, #7451, #7032, #7403, #7413, #6781, #7326, #7467)
- **tokenless**: Updated to v0.8.7, reclaims expired Stash rows during writes, enables full-page HTML extraction by default, adds a packaged QwenWorkCN local-mode adapter, and moves supported OpenClaw tool-result compression before the same-turn model request; preserves quiet `sed` reads and inline code, passes malformed tool arguments back to AgentScope/QwenPaw hosts, deduplicates Selective-Claw recall, protects JSON numeric precision and OpenCode runtime validators, previews Qwen Code/OpenCode uninstall under `ANOLISA_DRY_RUN=1`, and keeps compression available when statistics storage is unavailable, agents gain broader lossless compression with safer framework integration (#3565, #3473, #7257, #7124, #4963, #6393, #5288, #5299, #4859, #7040, #7069, #7048, #7348, #7395)
- **anolisa**: Updated to v0.3.18, ships Intel macOS x86_64 CLI artifacts and recognizes compatible cosh-ng releases, adds the sec-core Raw backend and an OpenClaw capability-consent opt-out, and manages the Tokenless QwenWorkCN local-mode plugin; validates RPM backends, repositories, kernel requirements, archive paths, Raw conflicts, registration schemas, adapter state, and post-uninstall hooks, repairs npm launchers, redacts repository errors, improves RFC3339 log queries and telemetry retry/shutdown behavior, and recognizes Linux ARM64 SkillFS/ws-ckpt packages, users get safer multi-platform lifecycle management and more recoverable failed operations (#3448, #3554, #6551, #7368, #7635, #6450, #7197, #7294)
- **agent-memory**: Updated to v0.2.10, requires an executable OpenClaw adapter binary, publishes verified Linux x86_64 and ARM64 archives containing the memory server and bundled adapter, guides agents to discover deferred memory tools through Tool Search or direct calls, and waits for the MCP child process during plugin disposal, users receive earlier configuration errors, simpler installation, reliable tool invocation, and clean shutdown or reload behavior (#4855, #7648, #7649, #7645, #7482, #7661)
- **skillfs**: Updated to v0.5.2, interoperates with the Rust sec-core SkillSec daemon for authenticated scanning and activation, blocks hidden-Skill mutation through open handles and nested filesystem operations, preserves listings and inode identity across flat and Hermes changes, bounds watcher and activation waits, preserves existing views and reports skipped or colliding Skills, hardens managed mount reuse and shutdown, accepts varied Skill text formats, and falls back to whole-Skill rescans for notifications near the 64 KiB frame limit, agents see stable Skill content while operators retain source data and actionable mount state (#3295, #5382, #4530, #6202, #7297, #7189)

### Compatibility

- **agent-sec-core V2 RPM/Raw migration**: When upgrading through the Agentic OS 1.6 V2 RPM or Raw packages, security operations require the root-owned `agent-sec-core.service` and default `/run/agent-sec-core/daemon.sock`. Move `AGENT_SEC_DATA_DIR` and model-service settings into the daemon environment, move PII rules to `/etc/agent-sec/pii-checker/rules.yaml`, update scripts that use `harden`, `verify`, or `log-sandbox`, and preserve V1 Security Events and Observability data because it is not imported automatically. Source installations using `make build-all` and `make install` still provide the V1 Python CLI and user service (#3257, #6551, #7563, #3217, #7283, #3286, #6605).
- **agent-sec-core Skill Ledger trust**: V2 uses one system signing key and does not import V1 keys or trust history. Rescan Skills after upgrading. Version 1.0.1 rejects `rotate-keys` and `init --force-keys`. To revoke a certified Skill, ensure its path is no longer covered by an enabled default directory, another exact or wildcard `managedSkillDirs` entry, or an authenticated SkillFS mount; remove or disable every applicable authorization source, restart the daemon, and use `check` or `show` to verify that the Skill is no longer trusted (#3295, #7629).
- **Tokenless OpenClaw requirement**: The OpenClaw adapter requires OpenClaw 2026.6.6 or newer and compresses supported live tool results before the same-turn model request. Hosts that truncate text before middleware runs cannot be repaired by Tokenless; use a host build containing upstream fix `2f620b970a04` when applicable (#7124).
- **Tokenless HTML default**: Complete HTML page extraction is enabled by default in the CLI, Runtime, and Python SDK. Set `TOKENLESS_HTML_EXTRACTION_ENABLED=0` or SDK `html_extraction_enabled=False` to retain the previous opt-in behavior; Git diff cropping remains opt-in (#3473).
- **QwenWorkCN local mode**: Tokenless and ANOLISA support the macOS local desktop mode, not security-workspace or Linux VM execution. Existing script-based installations must be uninstalled before ANOLISA adopts the plugin; restart QwenWorkCN and verify activation in the application because CLI status cannot confirm runtime loading (#7257, #7368).
- **SkillFS and sec-core pairing**: Upgrade SkillFS and agent-sec-core together to use authenticated Rust-daemon scanning and activation. Notifications are best-effort rather than exactly once; oversized path lists are converted to whole-Skill rescans within the daemon frame limit (#3295, #7188, #7189).

## [1.5] - 2026-09-24

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.13.2 |
| agentsight | 0.13.1 |
| tokenless | 0.8.4 |
| agent-memory | 0.2.8 |
| os-skills | 0.6.3 |
| anolisa | 0.3.15 |
| skillfs | 0.5.0 |
| ws-ckpt | 0.5.0 |
| cosh-ng | 0.26.0 |

> **Note:** copilot-shell and os-skills are unchanged since v1.4; they are
> listed to show the complete stack composition.

### Highlights

- **cosh-ng**: Updated to v0.26.0, adds persistent managed Tasks with progress inspection after reconnecting and snapshot preview, diff, and switching, users can continue long-running work and launch new Tasks against the restored workspace without restarting the Gateway (#2911, #3438)
- **agent-sec-core**: Updated to v0.13.2, adds V2 Policy, Scope, and Binding management and brings code scanning, security events, telemetry, and AgentSight policy delivery into one runtime flow, administrators can manage and audit security policies through a unified workflow (#3062, #3097, #3103, #3203, #3246, #3300)
- **agentsight**: Updated to v0.13.1, adds user preference analysis, classified trajectory-step search, and human labeling and review while strengthening file-delete protection, users can discover reusable experience in historical Agent sessions
- **tokenless**: Updated to v0.8.4, adds Git diff and HTML reduction plus shared paths in search results, agents can reduce context while retaining key structure, diagnostics, and access to the original content (#3299, #3306, #3173)
- **anolisa**: Updated to v0.3.15, adds OpenCode integration and cosh-ng diagnostic bundles, unifies Yum 3/DNF 4 behavior, and strengthens RPM verification and diagnostic redaction, administrators get more trustworthy installation and troubleshooting results (#3346, #3317, #3318, #3417, #3431)
- **agent-memory**: Updated to v0.2.8, adds unprivileged session-directory fallback, corrects BM25 ranking, and separates plugin tool names from OpenClaw's built-in memory tools, agents can recall more relevant memories and use both memory systems without naming conflicts (#3266, #3296, #3347)
- **skillfs**: Updated to v0.5.0, merges multiple Skill sources into a unified read-only view and adds Kubernetes delivery through Skill Ledger scanning and activation with automatic FUSE recovery, operators can distribute Skills more flexibly while controlling agent-visible access (#3200, #3182, #2701)
- **ws-ckpt**: Updated to v0.5.0, unifies workspace path identity, recovers interrupted initialization and unregistration, and provides guarded rollback for cosh-ng managed Tasks, users can recover workspace state safely across interrupted operations (#2911)

### Updated

- **cosh-ng**: Updated to v0.26.0, adds `/task` submission for persistent Core/Codex Tasks with checkpoint policies and protected snapshot preview, diff, and switching; adds prefix search and Tab completion in `/agent`, automatic Provider naming and bounded, cancellable ECS RAM Role detection, native Bash 4+ login identity, and Intel macOS 11.0+ installation; hides the ownership status line by default, fixes readonly approval, system-directory traversal, `/dev/null` classification, and Hook request identification, and defaults diagnostic logging to `info`, users can reconnect to ongoing work and use restored workspaces with more reliable setup and shell interaction (#2911, #3438, #3224, #3298, #3358, #3448, #3449, #3345, #3208, #3436, #2708, #2710, #3248, #3331)
- **agent-sec-core**: Updated to v0.13.2, adds root-authorized V2 Policy/Scope/Binding APIs and CLI commands, AgentSight policy delivery with bounded concurrent reconciliation, daemon-backed Bash/Python regex scanning and capability queries, and compatible JSONL/SQLite scan-event records with trace-context correlation; unifies Skill Ledger inputs, skips unmanaged read-only Raw user Skills, bundles the `pii-checker` Skill with optional redaction, and delivers a hardened systemd service plus OpenClaw 2.0 capability consent and SQLite session evidence, administrators can manage policies and audit security outcomes without one failed binding blocking other processing (#3062, #3097, #3103, #3194, #3203, #3243, #3246, #3300, #3253, #3183, #3241, #3217, #3440)
- **agentsight**: Updated to v0.13.1, analyzes language, collaboration, testing, correction, and tool preferences with supporting user turns; adds contextual ATIF step queries by message, reasoning, and tool categories, reusable-trajectory labels with human review and search, and Linux 5.10/6.6 file-delete protection with domain isolation, violation events, and startup cleanup; fixes namespace PID resolution, enforcement event consumption, `conversation_id` initialization, silent macOS trajectory errors, and log filtering, and adds a Token Plan Provider preset, users can investigate and reuse historical runs with clearer evidence and more reliable observability (#3041, #3378, #3186)
- **tokenless**: Updated to v0.8.4, adds opt-in Git diff cropping that retains changed lines and file metadata, recoverable HTML-to-Markdown extraction with removed-element counts while preserving file reads, and shared search paths that retain matches, line numbers, and line endings; preserves output after `</html>`, handles SVG-heavy pages correctly, and provides `rtk recall` for retained truncated output; adds a standalone installer and `install-tokenless` Skill with failed-install recovery, ownership-aware uninstall that preserves runtime data by default, OpenCode support, and improved Claude Code activation, QwenPaw preflight, and repeated uninstall, agents can reduce more output and recover originals with safer installation management (#3299, #3306, #3173, #3386, #3396, #3273, #2322, #3324, #3346, #2193, #3289, #3412)
- **anolisa**: Updated to v0.3.15, adds OpenCode adapter enable/status/disable with custom config directories, conflict protection, and interrupted-operation retries, plus local cosh-ng diagnostic bundles with health findings in Markdown/JSON reports and no automatic upload; supports Yum 3/DNF 4 with exact versions, direct RPM metadata validation honoring system proxy/private CA settings, and local package queries or Raw installation without remote repositories; checks combined RPM install conflicts in root upgrade previews, distinguishes failed probes from missing components, verifies declared subpackage payloads, and redacts repository credentials, paths, and query strings while retaining origins, administrators get reliable lifecycle checks and actionable diagnostics (#3346, #3317, #3318, #3353, #3294, #3230, #3240, #3280, #3285, #3292, #3417, #3431)
- **agent-memory**: Updated to v0.2.8, falls back to private per-user runtime or temporary session directories with ownership, permission, and symlink checks, corrects BM25 ranking for search, hybrid retrieval, and automatic recall, and renames OpenClaw tools to `anolisa_memory_search` and `anolisa_memory_get`; declares all four tools in the `coding` profile, rejects the unsupported `expert` profile with guidance, strengthens `sessionId`/`sessionDir` validation and old-client shutdown ordering, and restores source-archive configuration, examples, and adapter assets, users can run without privileged session-directory setup and retain stable access to both memory systems (#3266, #3296, #3347, #3238, #3213, #3231)
- **skillfs**: Updated to v0.5.0, adds ordered multi-source mounts where earlier sources supply whole same-name Skill directories, copies read-only packages into a private writable source for Ledger scanning and activation, and prevents writes through the agent-visible mount; detects failures through real FUSE reads and attempts bounded remounts within the sidecar, while existing transformed `SKILL.md` handles retain consistent content and new handles see source updates with bounded caches and handle budgets, agents get stable Skill reads and operators can recover mounts with less impact on workload containers (#3200, #3182, #2701, #3202)
- **ws-ckpt**: Updated to v0.5.0, identifies workspaces by canonical path, rejects conflicting aliases, serializes concurrent initialization, and recovers interrupted init/unregister operations after daemon restart; adds guarded rollback V2 for managed Tasks, snapshots empty workspaces, fails fast with recovery guidance when directories are externally replaced, reports partial `recover --all` failures, and protects recovery data during failed recovery or removal while improving low-space handling; manages OpenClaw tool allowlists through its config CLI, preserves administrator-edited RPM configuration, and fixes Raw adapter discovery, users can trust snapshot outcomes and recover workspaces with fewer state conflicts (#2911, #3059, #3069, #3053, #3221, #3070)

### Compatibility

- **agent-memory OpenClaw tool names**: Replace `memory_search` and `memory_get` in prompts and tool allowlists with `anolisa_memory_search` and `anolisa_memory_get`, restart the OpenClaw Gateway, and start a new conversation. Internal MCP names and stored memories are unchanged (#3347).
- **ws-ckpt and cosh-ng version pairing**: Managed Task guarded rollback requires ws-ckpt daemon 0.5.0 or newer. The ws-ckpt OpenClaw adapter requires OpenClaw 2026.2.13 or newer. Upgrade cosh-ng and ws-ckpt together and check the OpenClaw version before enabling the adapter (#2911, #3221).
- **Tokenless installation requirements**: npm requires Node.js 16.7 or newer. Linux source installation provides only the Tokenless CLI; RTK and framework adapters are supplied by npm. Prefer npm for full Agent integration and check resource ownership before switching installation methods (#2322).
- **cosh-ng login shell behavior**: Enhanced Bash uses native login shell identity by default on Bash 4+ and loads `/etc/profile` and `~/.bash_profile`. Set `shell.login_identity = false` to retain the previous behavior (#3358).

## [1.4] - 2026-09-10

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.12.0 |
| agentsight | 0.12.1 |
| tokenless | 0.8.1 |
| agent-memory | 0.2.7 |
| os-skills | 0.6.3 |
| anolisa | 0.3.11 |
| skillfs | 0.4.2 |
| ws-ckpt | 0.4.5 |
| cosh-ng | 0.24.1 |

> **Note:** copilot-shell, os-skills, skillfs, and ws-ckpt are unchanged
> since v1.3; they are listed to show the complete stack composition.

### Highlights

- **cosh-ng**: Updated to v0.24.1, routes natural-language and path-like input to the Agent in Enhanced Assisted Zsh while preserving ordinary Shell behavior and the user's terminal customizations, users get a more natural Zsh experience without rebuilding their existing setup (#3004, #3156)
- **agent-sec-core**: Updated to v0.12.0, applies configured policy checks consistently to legacy cosh and cosh-ng Skill calls while reducing false positives, users get consistent Skill enforcement and fewer incorrect security findings across both shells (#2871, #2928)
- **agentsight**: Updated to v0.12.1, adds collection without eBPF, native DashScope support, Kubernetes packaging, and more resilient long-running capture, operators can retain accurate observability in restricted and production environments (#2954, #2976, #3135, #3147)
- **tokenless**: Updated to v0.8.1, adds QwenPaw support and reversible compression for large JSON payloads, build logs, and CSV/TSV data, agents can reduce more kinds of context and retrieve omitted content precisely when needed (#3047, #3052, #3067, #3075, #3089)
- **anolisa**: Updated to v0.3.11, adds QwenPaw adapter management and ktuner discovery when the configured repository provides it while improving install, recovery, and audit behavior, administrators get more trustworthy lifecycle status and component-index previews without requiring root (#2084, #3075, #3127, #3141, #3142, #3158)
- **agent-memory**: Updated to v0.2.7, improves OpenClaw installation, corpus retrieval, configuration validation, and source-build setup, agents can share persistent memory with more reliable setup and recall (#2560, #3149, #3155, #3177, #3187)

### Updated

- **cosh-ng**: Updated to v0.24.1, improves prompt routing, terminal redraws, history recall, custom Tab behavior, login-profile PATH loading, credential redaction, and Hook trust visibility while removing the system OpenSSL requirement, users can keep their existing shell configuration and receive reliable Agent assistance without losing commands, output, or sensitive-history protection (#2967, #2983, #2996, #2999, #3004, #3030, #3050, #3058, #3156)
- **agent-sec-core**: Updated to v0.12.0, applies the same Skill policies across legacy cosh and cosh-ng, reduces scanner false positives, reports every integrity outcome through `skill-ledger` and `check`, and speeds up container health checks, users get consistent enforcement, clearer verification results, and faster readiness checks (#2707, #2871, #2879, #2928)
- **agentsight**: Updated to v0.12.1, adds collection without eBPF, native DashScope and Kubernetes deployment support, Agent resource monitoring, and cosh-ng traffic capture while improving attribution accuracy, tool-result retention, enforcement synchronization, Token accounting, stream completion, duplicate suppression, startup recovery, and automatic capture recovery, operators can trust timelines and usage totals while keeping monitoring and protection running through long-lived workloads and transient failures (#2916, #2954, #2976, #2979, #3005, #3011, #3016, #3081, #3087, #3135, #3147, #3191)
- **tokenless**: Updated to v0.8.1, adds QwenPaw integration, reversible reduction for large JSON collections, build logs, and CSV/TSV output, omitted-content retrieval through existing Shell tools, and trace correlation while fixing installation and compatibility issues across supported hosts, agents can use less context across more tool results and recover the exact omitted data when needed (#2249, #3009, #3047, #3052, #3067, #3068, #3075, #3085, #3089, #3094)
- **anolisa**: Updated to v0.3.11, adds QwenPaw adapter lifecycle management and ktuner discovery from configured repositories, permits declared config edits without false corruption reports, records hook-modified files correctly, avoids false pending operations after package conflicts, enables component-index previews without root, and improves cleanup, logs, dry-run, and audit guidance, administrators can inspect and recover installations with state that better reflects the actual system (#2084, #2618, #2922, #2926, #2994, #3075, #3118, #3127, #3141, #3142, #3158)
- **agent-memory**: Updated to v0.2.7, negotiates OpenClaw installation capabilities, distinguishes permission and configuration failures, returns readable and accurately windowed corpus results, validates configuration before binary discovery, and prepares Node.js and npm dependencies for source builds, agents and operators get more reliable installation, diagnosis, and memory recall (#2560, #3149, #3155, #3177, #3187)

### Compatibility

- **Tokenless Protocol v2**: `tokenless compress` now accepts only `before_model`, `pre_tool`, `post_tool`, and `retrieve` lifecycle requests; Protocol v1 and `tokenless mcp serve` have been removed. Upgrade Tokenless Core, CLI, SDKs, and adapters together and declare recovery capability explicitly to avoid protocol or retrieval mismatches (#2978, #3068).
- **Tokenless Rust APIs**: Replace `TokenlessRuntime::compress` with the Runtime lifecycle methods. Direct response-compression callers must migrate from the removed `tokenless-pipeline` crate and `tokenless_schema::ResponseCompressor` to the Runtime or `tokenless-compressors` APIs (#2974, #2978).
- **Tokenless Python and AgentScope APIs**: Replace the removed `ModelRequest`, `ToolCall`, `ToolResult`, and `ToolResponseCompressor` types with typed `before_model`, `pre_tool`, `post_tool`, and `retrieve` lifecycle requests. AgentScope integrations must add `ToolContract` metadata for custom tools and expose one static retrieval tool (#2986, #3029).
- **Tokenless retrieval configuration**: Custom `retrieve_tool_name` values must satisfy the tool-name rules. Lifecycle schema compression now requires an authorized static retrieval tool and an available Stash; without both, hooks preserve the original schemas. Recovering omitted content also requires a reachable CLI or static tool and a host that can replace the current tool result, including Claude Code 2.1.121 or newer. Existing `<<tokenless:HASH>>` markers remain readable (#2978, #2995, #3029, #3052, #3068).
- **Tokenless adapter configuration**: OpenClaw now uses `post_tool_enabled` for PostTool optimization; its former response, TOON, skip-tool, and shell-tool policy settings have been removed and no longer control compression. Remove those obsolete settings and configure `post_tool_enabled` when upgrading. DeepSeek Harness users must also remove adapter-specific thresholds and tool lists and use the shared compression policy. OpenClaw remains limited to lossless transcript updates without same-turn replacement or retrieval (#3009, #3036).
- **Tokenless statistics fields**: Dashboards and integrations must replace `seam` and `compressor_chain` with `content_origin`, `applied_operations`, and `recoverability`. The legacy SQLite columns remain for compatibility, but new records no longer populate them, so queries that keep using the old fields can return empty or incorrect reports after upgrading (#2978).
- **AgentSight timestamps**: Kernel event timestamps are now calibrated to host wall-clock time instead of container uptime. If NTP or an administrator steps the host wall clock while kernel events are queued, affected historical wall-clock timestamps cannot be reconstructed; persisted records are unaffected. Mark each wall-clock adjustment when analyzing timelines across it (#3128).
- **agent-sec-core Python dependency**: Python deployments and source builds now require `cryptography` 50.0.1 or newer. Refresh the environment from the exported requirements before upgrading custom installations (#3015).
- **agent-memory source builds**: Building the OpenClaw adapter from source now requires Node.js 20 or newer and npm. The unified user-mode build provisions them automatically; system-mode builds report missing tools during preflight (#3187).
- **anolisa RPM previews**: On DNF 4 systems, RPM install `--dry-run` requires `sudo` and may refresh repository metadata while checking solver conflicts. The check now runs before recovery journals are created (#3158).
- **anolisa editable configs and state format**: Allowing content edits to raw-installed `type = "config"` files does not change update or uninstall semantics, so back up customized configs before either operation. The new `kind = "config"` state records are unreadable by older CLI versions; before downgrading, also back up state and convert affected owned-file entries to `kind = "file"` to restore content-digest validation (#3142).

## [1.3] - 2026-08-31

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.11.1 |
| agentsight | 0.11.2 |
| tokenless | 0.7.14 |
| agent-memory | 0.2.6 |
| os-skills | 0.6.3 |
| anolisa | 0.3.8 |
| skillfs | 0.4.2 |
| ws-ckpt | 0.4.5 |
| cosh-ng | 0.22.2 |

> **Note:** copilot-shell and agent-memory are unchanged since v1.1; they are
> listed to show the complete stack composition.
>
> **Note:** agent-sec-core follows a release-branch flow, so `main` still
> shows 0.11.0; the shipped 1.3 stack uses the `sec-core/v0.11.1` tag, and
> the entries below describe behavior on that tag rather than on `main`.

### Highlights

- **cosh-ng**: Updated to v0.22.2, added native shell integration with `Shift+Tab` Shell-only switching and card prefixes that mark output ownership, users can run a hook-free shell while still seeing which subsystem produced each line (#2759, #2832)
- **agent-sec-core**: Updated to v0.11.1, rebuilt the prompt scanner in Rust with updatable rule packs and an optional deep-analysis backend, and narrowed the invisible-character rule, users get faster prompt scanning with far fewer legitimate emoji and multilingual prompts flagged as critical injections (#2409, #2531, #2699, #2900)
- **agentsight**: Updated to v0.11.2, restores model-traffic capture on its own when it goes stale and now recognizes Bun-built Claude Code, users keep continuous observability without restarting the collector (#2782, #2792)
- **tokenless**: Updated to v0.7.14, added the unified `tokenless compress` entry point plus net-savings and Retrieve attribution in `stats summary`, adapters make at most one subprocess call and users can read estimated net token savings (#2844, #2885)
- **ws-ckpt**: Updated to v0.4.5, added k8s sidecar deployment (#2034, #2965) and a guarded checkpoint protocol with identity-fenced snapshots, users can checkpoint containerized workspaces and verify checkpoint state after a crash
- **skillfs**: Updated to v0.4.2, added Kubernetes sidecar deployment and optional mutual HMAC-SHA256 authentication for control and notify sockets, non-privileged workloads can consume a FUSE skill view across container namespaces (#2057, #2449)

### Updated

- **cosh-ng**: Updated to v0.22.2, added a local gateway control plane exposed through `cosh agent task|doctor|run`, bounded transcript memory and a 32 MB `run_command` output cap, sub-millisecond interactive echo, automatic discovery of system extensions outside the package-managed root, and `/hooks enable|disable` layer disambiguation, and fixed terminal display and input routing (stray marker lines appearing after approved commands and slash commands, batch-pasted slash input, Han prompts containing paths, slash history recall, terminal left in raw mode after interrupts), security and audit gaps (hook-blocked commands running anyway in trust mode, approval batch races, malformed hook output silently passing tool calls through, fabricated exit codes for interrupted `precmd` markers), and packaging issues (RPM uninstall leaving a dangling login shell, gateway startup on systemd 255, `dnf --dry-run` false failures, missed awk `system()` calls in code scanning), users get a native shell with visible output ownership, bounded memory, and an auditable approval path (#2125, #2400, #2402, #2405, #2529, #2599, #2603, #2605, #2622, #2655, #2667, #2682, #2709, #2843, #2880, #2909, #2914, #2917, #2918, #2938, #2943, #2949, #2955, #2968)
- **agent-sec-core**: Updated to v0.11.1, added SkillFS HMAC peer authentication, an `agent-sec-cli capabilities` subcommand, and explicit `CHECKED`/`PASSED`/`FAILED` counters for `verify`, and stopped read-only system Skills from failing batch scans, placeholder `set-policy`/`rotate-keys` from reporting success, the daemon health check from over-reporting readiness, and non-loopback model service URLs from being accepted, users can audit Skills in cross-container deployments and trust CLI verification results (#2356, #2493, #2875, #2876, #2892, #2893, #2906)
- **agentsight**: Updated to v0.11.2, added historical agent activity views, semantic session search, a bilingual dashboard, LLM latency metrics, and store size limits, and fixed model-traffic capture that did not recover on its own, missing restart after the collector was killed for memory use, unbounded memory during event bursts, and interruption breakdowns that did not sum to the total, users keep long-running observability with bounded storage and self-healing capture (#2578, #2612, #2644, #2733, #2792, #2796, #2817, #2925)
- **tokenless**: Updated to v0.7.14, added the `anolisa-tokenless` Python wheel with framework-neutral lifecycles, AgentScope and DeepSeek Harness integrations, Gemini `functionDeclarations` schema compression, and a configurable array tail window, and fixed Codex double compression and inconsistent small-payload TOON handling, agents on more frameworks save tokens and can restore truncated payloads through the runnable command embedded in the marker (#2433, #2507, #2581, #2627, #2663, #2866, #2869, #2885)
- **anolisa**: Updated to v0.3.8, added verified prebuilt CLI archives for Linux x64/arm64 and macOS arm64, a native DSH adapter driver, container-runtime telemetry, and schema v2 target-based availability, and fixed raw installs expanding `${VAR}` in rendered content, `--quiet` adapter output, `--dry-run` forget and restart previews, and systemd template instances left running after uninstall, users can install a standalone CLI per platform and preview operations without side effects (#2533, #2580, #2603, #2642, #2752, #2762, #2774, #2883, #2903)
- **os-skills**: Updated to v0.6.3, added the `anolisa-component(os-skills)` RPM capability, users can run `anolisa upgrade` for OS Skills even when the repository component index is unavailable (#2576)
- **ws-ckpt**: Updated to v0.4.5, added k8s sidecar deployment with a bilingual guide (#2034, #2965) and a guarded checkpoint protocol, and fixed a memory leak that eventually exhausted the daemon (#2554), loop-device checkpoint latency under concurrent IO (up to 5x lower) (#2523), orphaned images and loop devices after a failed bootstrap plus silent startup exits (#1956), `config --global` writes the daemon never loaded (#2813), and intermittent bootstrap failure when all loop devices are in use (#2965), users can checkpoint in containers with lower latency and actionable startup diagnostics
- **skillfs**: Updated to v0.4.2, added Kubernetes sidecar deployment, mutual HMAC-SHA256 socket authentication, an optional Alibaba Cloud Linux 4 sidecar image, and bounded backoff for startup reconciliation against a late notify daemon, and fixed categorized Skills not being found on flat normal-mode mounts, non-privileged workloads can consume an authenticated Skill view that converges automatically after a daemon restart (#2057, #2449, #2777, #2787, #2790, #2901)

## [1.2] - 2026-08-14

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.10.1 |
| agentsight | 0.10.1 |
| tokenless | 0.7.6 |
| agent-memory | 0.2.6 |
| os-skills | 0.6.2 |
| anolisa | 0.2.19 |
| skillfs | 0.4.0 |
| ws-ckpt | 0.4.2 |
| cosh-ng | 0.16.1 |

> **Note:** copilot-shell, agent-memory, skillfs, and ws-ckpt are unchanged
> since v1.1; they are listed to show the complete stack composition.

### Highlights

- **cosh-ng**: Updated to v0.16.1, consolidated one-shot agent requests into `/agent` and converged the cosh-core and cosh-shell runtime paths with explicit protocol negotiation, users get one command for single agent requests and identical behavior from either runtime entry point (#2403, #2441)
- **agent-sec-core**: Updated to v0.10.1, unified hook policy controls so code scanning, prompt scanning, and observability are independently environment-gated across agent integrations, users can enable each protection per deployment without editing hook scripts (#2141, #2199, #2239)
- **agentsight**: Updated to v0.10.1, corrected turn boundaries and session continuity across cosh restarts, reclassified pause events as normal completions rather than interruptions (#2320), and added Codex trajectory conversion plus a dashboard that follows the browser locale, users get accurate cross-runtime trajectories in their own language
- **tokenless**: Updated to v0.7.6, added the OpenCode adapter and moved the Qoder adapter to native plugin and hook conventions, agents on both runtimes get command rewriting plus schema and response compression applied in place of the original tool output
- **anolisa**: Updated to v0.2.19, added package-family backend mapping for raw installs, adapter change notices after updates, and 2 GiB integrity degradation, administrators can install on minimal RPM/DEB hosts without large components being reported as damaged (#2018, #2271, #2314)

### Updated

- **cosh-ng**: Updated to v0.16.1, added a raw packaging interface with cross-target build validation and portable macOS launchers, and fixed clock-skew input stalls, lenient streaming response decoding, sensitive file writes, raw-mode leaks on exit, predictable temporary paths, first-match-only slash hints, and CJK line wrapping, users get reproducible archives and a shell that wraps East Asian text correctly and leaves no terminal state behind (#2176, #2209, #2211, #2357, #2361, #2410, #2411, #2446)
- **agent-sec-core**: Updated to v0.10.1, added OpenClaw code-scanner block mode, wider prompt-scan inbound field coverage, read-only Skill analysis, raw Skill directories in ledger checks, manifest authentication before Skill package loading, and session/run filters for events queries, users can block risky code, inspect unpackaged Skills, and query security events by session (#2044, #2132, #2185, #2201, #2242, #2277)
- **agentsight**: Updated to v0.10.1, added Codex trajectory conversion to ATIF, process attribution on captured model traffic with ids resolved in the observer namespace (#2360), and dashboard localization, and fixed turns closing early when a tool call ended, pause events misclassified as interruptions (#2320), truncated streaming responses, QwenCode trace accuracy, sessions lost across cosh restarts, and unmapped cosh session temporary file writes (#2080), users get accurate cross-runtime trajectories in their browser locale
- **tokenless**: Updated to v0.7.6, allowed `TOKENLESS_DATA_DIR` to point outside the user home, hard-disabled Tool Ready pre-call checks and blocking, and fixed duplicate JSON Schema stashing, dry-run settings overridden by environment variables, and `retrieve` appending a trailing newline, agents recover stashed content in one retrieval and are no longer blocked by incorrect readiness results (#2380, #2386, #2396, #2399, #2425, #2434, #2487)
- **anolisa**: Updated to v0.2.19, added adapter change notices after `anolisa update`, Qoder native plugin lifecycle support, Codex hook trust persistence, `OPENCLAW_STATE_DIR` handling, and the standard JSON envelope for legacy commands, and migrated telemetry to `SLS_PROJECT_PREFIX`, users can manage adapters across frameworks and parse every JSON surface the same way (#2018, #2221, #2260, #2281, #2319, #2337)
- **os-skills**: Updated to v0.6.2, added the `ktuner` skill for deterministic kernel diagnosis, tuning, and rollback, removed legacy OpenClaw and Hermes adapter scripts, and documented authenticated Skill Ledger recovery, users get rule-based tuning advice they can apply and roll back in one step (#1172, #1278, #2185)

## [1.1] - 2026-08-08

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.8.0 |
| agent-sec-core | 0.9.0 |
| agentsight | 0.9.1 |
| tokenless | 0.7.3 |
| agent-memory | 0.2.6 |
| os-skills | 0.6.1 |
| anolisa | 0.2.15 |
| skillfs | 0.4.0 |
| ws-ckpt | 0.4.2 |
| cosh-ng | 0.14.0 |

> **Note:** os-skills remains at v0.6.1; it did not change in this release and
> is listed to show the complete stack composition.

### Highlights

- **cosh-ng**: Updated to v0.14.0, added resumable workspace sessions, MCP management, runtime introspection, and DashScope prompt caching, agents can recover long-running work and extend capabilities while reducing repeated prompt cost (#1546, #1592, #1778, #1949, #2046)
- **agentsight**: Updated to v0.9.1, added optimization and trajectory analysis together with case containment, system audit, and ActPlane risk enforcement, users can diagnose agent quality and cost while investigating and containing risky behavior (#1728, #1789, #2051)
- **agent-sec-core**: Updated to v0.9.0, expanded prompt, PII, code, and observability hooks across Qoder CLI, Qwen Code, and Codex, users can apply consistent security policies across supported agent runtimes (#1473, #1480, #1495, #1501, #1529, #1535)
- **tokenless**: Updated to v0.7.3, added reversible compression with MCP retrieval plus Cosh-NG response and command compression, agents can reduce model context while recovering truncated payloads on demand (#1285, #1376, #1669)
- **anolisa**: Updated to v0.2.15, added exact-version RPM and raw installs, file-metadata repair, and interactive progress, administrators can select published versions and recover installation drift with visible operation phases (#1700, #1740, #1987, #2036)

### Updated

- **copilot-shell**: Updated to v2.8.0, added the consent-gated `/ktuner` command, exported `COSH_SESSION_ID`, and reused compatible cosh-ng authentication during switching, users can tune hosts, correlate subprocess activity, and move between shells with less setup (#1279, #1491, #1951)
- **agent-sec-core**: Updated to v0.9.0, added Qoder CLI and Qwen Code hook coverage, Codex PII and observability hooks, custom PII rules, and Chinese prompt-injection detection, users receive broader protection across prompts, tool calls, skills, and agent output (#1473, #1495, #1501, #1522, #1554)
- **agentsight**: Updated to v0.9.1, added ATIF v1.7 trajectory analysis, accuracy/performance/cost workspaces, case containment, system audit, and risk dashboards, users can trace multi-agent behavior and act on optimization or security findings (#1728, #1789, #1828, #2051)
- **tokenless**: Updated to v0.7.3, added stash-backed reversible compression, an MCP retrieval server, Cosh-NG compression, and macOS/Qwencode adapter support, agents can save tokens across more runtimes without permanently losing compressed content (#1285, #1376, #1669, #1894, #1964)
- **agent-memory**: Updated to v0.2.6, added synchronous indexing plus focused-query and OR-ranked recall fallbacks, agents can retrieve newly captured memories from verbose or stopword-heavy prompts (#1520, #1574, #2047)
- **anolisa**: Updated to v0.2.15, added exact-version RPM and raw installs, telemetry controls, macOS arm64 npm delivery, file-metadata repair, and phase-based progress, users can select published versions across Linux and macOS, control reporting, and repair Linux installation drift (#1619, #1700, #1740, #1962, #1987, #2036)
- **skillfs**: Updated to v0.4.0, added Hermes nested-skill compatibility, configurable read-time transforms, authenticated live-source resolution, and hardened permission boundaries, agents can consume adapted skill views while source mutations remain safely controlled (#1146, #1484, #1517)
- **ws-ckpt**: Updated to v0.4.2, added telemetry gating and automatic recovery of orphaned pre-init backups, users can recover workspaces after interrupted initialization without stale backup state (#1509, #1601)
- **cosh-ng**: Updated to v0.14.0, added session recovery, MCP tools, slash-command introspection, and prompt-cache observability, agents can resume complex work, extend capabilities, and diagnose cache savings (#1530, #1546, #1592, #1778, #1949, #2046, #2075)

## [1.0] - 2026-07-06

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.6.1 |
| agent-sec-core | 0.7.0 |
| agentsight | 0.7.1 |
| tokenless | 0.6.1 |
| agent-memory | 0.2.1 |
| os-skills | 0.6.1 |
| anolisa | 0.1.20 |
| skillfs | 0.3.2 |
| ws-ckpt | 0.4.1 |
| cosh-ng | 0.11.0 |

### Highlights

- **anolisa**: Updated to v0.1.20, delivered unified CLI gateway with full component lifecycle and adapter orchestration, users can install/update/diagnose all components with a single command
- **cosh-ng**: Updated to v0.11.0, completed Core/Shell separation and AI-augmented terminal, Agent can execute structured OS operations deterministically across distros
- **agent-memory**: Updated to v0.2.1, added user data sovereignty and 4-type memory classification, users can query/forget/control auto-captured memories
- **tokenless**: Updated to v0.6.1, added compression toggle with A/B testing and QwenCode adapter, users can quantify Token savings per strategy without affecting task execution

### New Components

- **anolisa**: First release v0.1.16, built unified CLI gateway managing component install/update/uninstall with dual-backend (RPM + Raw), users can deploy the entire ANOLISA stack with `anolisa install --all`
- **cosh-ng**: First release v0.11.0, implemented deterministic Agent-OS interface with 5-crate workspace, Agent can execute cross-distro structured system operations via stable API
- **skillfs**: First release v0.3.2, built FUSE virtual filesystem for agent skills with view-based SKILL.md exposure, Agent can discover and load skills from a mounted directory

### Updated

- **agent-memory**: Updated to v0.2.1, added sovereignty tools (about/forget/consent), AMA export/import, 4-type classification, and incremental consolidation resilient to SIGKILL, users can control memory retention and migrate memories across agents
- **tokenless**: Updated to v0.6.1, added compression on/off toggle with dry-run mode, SLS JSONL telemetry default-on, and QwenCode adapter, developers can A/B test compression strategies and monitor Token savings in SLS dashboard
- **agentsight**: Updated to v0.7.1, added Token saving visualization (strategy pie chart + line-level diff), security dashboard, and container/K8s full support, users can visually assess which optimization saves the most Tokens
- **copilot-shell**: Updated to v2.6.1, added `/model` dialog for multi-provider switching and SLS session telemetry (32-field JSONL), users can freely switch LLM providers without losing configuration
- **agent-sec-core**: Updated to v0.7.0, added Skill Ledger integrity chain with GPG signing workflow and Prompt Scanner, users can audit skill security status and get confirmation prompts before risky operations
- **os-skills**: Updated to v0.6.1, added ANOLISA Guide knowledge skill (13 official docs) and OpenClaw pre-check with bootstrap, Agent can reference accurate product documentation in responses
- **ws-ckpt**: Updated to v0.4.1, added auto-cleanup scheduling and TOML config hot-reload, users can set retention policies that take effect without restarting the daemon

### Changed

- Documentation governance established via `specs/documentation-standard.md`
- Bilingual naming convention unified to `_zh.md` (migrated from legacy `_CN.md`)

## [0.6] - 2026-06-12

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.4.1 |
| agent-sec-core | 0.5.0 |
| agentsight | 0.5.0 |
| tokenless | 0.4.1 |
| agent-memory | 0.1.0 |
| os-skills | 0.5.0 |
| cosh-ng | 0.1.0 (MVP) |

### Highlights

- **agent-memory**: First release v0.1.0, delivered sandboxed filesystem MCP memory server, Agent can persistently store and retrieve context across sessions via BM25 search
- **tokenless**: Updated to v0.4.1, added Hermes Agent plugin and Tool Ready 4-stage pre-check, Agent environments are automatically validated before tool execution to avoid wasted retries
- **agentsight**: Updated to v0.5.0, added Skill-level Token metrics and Hermes support, users can pinpoint which Skills consume the most Tokens

### New Components

- **agent-memory**: First release v0.1.0, built 19-tool MCP server with namespace isolation and BM25 background index, Agent can read/write/search persistent memory in a sandboxed filesystem
- **cosh-ng**: First release (MVP), completed production-ready functionality for deterministic OS operations, Agent can execute structured commands with predictable output format

### Updated

- **tokenless**: Updated to v0.4.1, added Hermes adapter runner and Tool Ready mechanism (4-stage env pre-check as cosh extension), Agent tool calls are pre-validated reducing Token waste from environment failures
- **agentsight**: Updated to v0.5.0, added Skill-dimension Token/call metrics and Hermes matcher with SSL support, users can see per-Skill Token breakdown in the dashboard
- **agent-sec-core**: Updated to v0.5.0, added PIIChecker (output PII detection + desensitization) and Skill Scanner (text/code scan + lifecycle trigger), Agent output containing sensitive information is automatically intercepted
- **copilot-shell**: Updated to v2.4.1, added cross-session auto memory extraction and hook reason visibility in UI, users can see exactly why a security hook blocked an operation

## [0.5] - 2026-05-28

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.4.0 |
| agent-sec-core | 0.4.0 |
| agentsight | 0.4.0 |
| tokenless | 0.4.0 |
| os-skills | 0.4.0 |

### Highlights

- **tokenless**: Updated to v0.4.0, added Hermes plugin and Tool Ready environment mechanism, Agent tool execution failures due to missing dependencies are prevented before Token consumption
- **agent-sec-core**: Updated to v0.4.0, delivered PIIChecker and Skill Scanner first version, Agent output is scanned for sensitive information leakage

### Updated

- **tokenless**: Updated to v0.4.0, developed Hermes Agent plugin with Tool Ready 4-stage env pre-check and history compression, Agent runtime dependencies are auto-verified before execution
- **agent-sec-core**: Updated to v0.4.0, added PIIChecker for output PII detection and Skill Scanner baseline capabilities, users are protected from unintentional sensitive data exposure
- **agentsight**: Updated to v0.4.0, added Skill-level metrics display, users can view Token consumption grouped by Skill
- **os-skills**: Updated to v0.4.0, added Nightly automated test coverage, skill quality is continuously validated

## [0.4] - 2026-05-13

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.3.0 |
| agent-sec-core | 0.4.1 |
| agentsight | 0.4.0 |
| tokenless | 0.3.0 |
| os-skills | 0.3.0 |
| ws-ckpt | 0.2.0 |

### Highlights

- **agent-sec-core**: Updated to v0.4.1, established Skill security full lifecycle with Prompt Scanner ask policy, users receive confirmation prompts before Agent executes risky instructions
- **tokenless**: Updated to v0.3.0, built 4-suite Benchmark comparison baselines, developers can quantify Token savings across different Skill/OS environments
- **ws-ckpt**: Updated to v0.2.0, expanded snapshot management commands, users can auto-clean historical snapshots by count or age policy

### Updated

- **agent-sec-core**: Updated to v0.4.1, integrated Prompt Scanner into cosh hook and OpenClaw plugin with ask strategy, users get interactive confirmation before dangerous operations
- **tokenless**: Updated to v0.3.0, built batch-concurrent Benchmark platform with comparison reports, developers can one-click benchmark and compare Token savings across configurations
- **agentsight**: Updated to v0.4.0, optimized resident process memory footprint, 2C2G small-spec instances can run observability stably
- **copilot-shell**: Updated to v2.3.0, adapted SWEBench evaluation framework, developers can execute code-fix tasks and verify pass rates via cosh
- **ws-ckpt**: Updated to v0.2.0, enriched snapshot CRUD capabilities, users can manage workspace checkpoints with flexible retention policies

## [0.3] - 2026-04-30

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.2.1 |
| agent-sec-core | 0.3.0 |
| agentsight | 0.3.1 |
| tokenless | 0.2.0 |
| os-skills | 0.3.0 |
| ws-ckpt | 0.1.0 |

### Highlights

- **tokenless**: Updated to v0.2.0, delivered command rewriting and TOON context compression, CLI output Token consumption reduced by 60–90%
- **agentsight**: Updated to v0.3.1, added Token saving Dashboard and Agent anomaly diagnostics, users can visualize savings and detect Agent interruptions
- **agent-sec-core**: Updated to v0.3.0, added Skill Ledger integrity tracking and Prompt Scanner, every Skill's signature chain is auditable end-to-end

### New Components

- **ws-ckpt**: First release v0.1.0, built btrfs-based workspace checkpoint daemon, Agent can create sub-millisecond snapshots and instantly rollback filesystem state

### Updated

- **tokenless**: Updated to v0.2.0, added command rewriting via RTK and TOON context compression, Agent CLI interactions consume 60–90% fewer Tokens
- **agentsight**: Updated to v0.3.1, added Token saving Dashboard (session/time-range stats) and Agent interrupt detection with drain mechanism, users can monitor savings trends and get alerted on Agent failures
- **agent-sec-core**: Updated to v0.3.0, added Skill Ledger full lifecycle (check/certify/bypass/status/audit) and Prompt Scanner with jailbreak detection, users can track and enforce Skill integrity policies
- **copilot-shell**: Updated to v2.2.1, added extension architecture (command extension + system Hook + instant activation), Skill marketplace integration, and session export (Markdown/HTML/JSON), users can extend cosh capabilities via plugins and export conversation history
- **os-skills**: Updated to v0.3.0, added Skill marketplace listing, Hermes install skill, and utility skills (xlsx/pdf-reader/image-gen/humanizer), users can discover and install skills from a marketplace

## [0.2] - 2026-04-15

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.0.4 |
| agent-sec-core | 0.2.0 |
| agentsight | 0.2.2 |
| os-skills | 0.2.2 |
| tokenless | 0.1.0 |

### Updated

- **agentsight**: Updated to v0.2.2, added Token consumption observability with precise Tokenizer counting, users can view per-message Token breakdown in real time
- **copilot-shell**: Updated to v2.0.4, added independent auth (STS/ECS RAM Role) and Skill marketplace browsing, users can authenticate without AK/SK and discover available skills
- **os-skills**: Updated to v0.2.2, added SysAdmin skills (Linux IO/network/load diagnostics), Agent can independently diagnose common OS performance issues
- **tokenless**: First release v0.1.0, built Skills-level benchmark test cases, developers can compare Token consumption across different Skills quantitatively

## [0.1] - 2026-03-30

### Component Versions

| Component | Version |
|-----------|--------|
| copilot-shell | 2.0.1 |
| agent-sec-core | 0.1 |
| agentsight | 0.1 |
| os-skills | 0.1 |

### New Components

- **copilot-shell**: First release v2.0.1, built AI-powered terminal assistant with Tab completion, /bash mode, sudo support, and hook security, users get an AI-native CLI experience on first login
- **agent-sec-core**: First release v0.1, delivered Skill signature verification, security sandbox, and system hardening, Agent operations run in a controlled least-privilege environment
- **agentsight**: First release v0.1, built eBPF-based zero-intrusion observability probe, users can monitor LLM API calls and Token consumption without modifying Agent code
- **os-skills**: First release v0.1, curated system administration, SysOM, DevOps, and cloud skills, Agent can autonomously perform common OS operations

### Security

- Skill full-link encryption with digital signatures
- Hardware-level security sandbox for risk isolation
- Identity authentication and integrity verification for Skill calls

---

For detailed changelogs of individual components, see:

**User Entrypoint**
- [copilot-shell](deprecated/copilot-shell/CHANGELOG.md)
- [cosh-ng](src/cosh-ng/CHANGELOG.md)
- [anolisa](distribution/anolisa/CHANGELOG.md)
- [os-skills](src/os-skills/CHANGELOG.md)

**Token Saving**
- [tokenless](src/tokenless/CHANGELOG.md)

**Runtime**
- [agent-memory](src/agent-memory/CHANGELOG.md)
- [skillfs](src/skillfs/CHANGELOG.md)
- [ws-ckpt](src/ws-ckpt/CHANGELOG.md)

**Agent Observability**
- [agentsight](src/agentsight/CHANGELOG.md)

**Agent Security**
- [agent-sec-core](src/agent-sec-core/CHANGELOG.md)
