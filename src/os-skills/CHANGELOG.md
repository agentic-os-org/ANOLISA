# Changelog

[中文版](CHANGELOG_zh.md)

All notable changes to OS Skills are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.9.0] - 2026-12-06

### Added

- The default bundle includes `docker-admin` for single-host Docker/Podman
  diagnostics, bounded log reading, cleanup with confirmation and named-volume
  protection, and compose lifecycle operations; Kubernetes and daemon
  configuration are out of scope (#7657)
- The default bundle includes `mysql-admin` for MySQL/MariaDB instance
  diagnostics, lock and slow-query analysis, index audits, backup/restore
  governance, and replication and tablespace checks, with read-only inspection
  before confirmed changes (#7981)
- The default bundle includes `redis-admin` for Redis/Valkey diagnostics, memory
  and eviction analysis, persistence and fork health, and read-only replication
  observation, with bounded key scans and confirmation before changes (#7987)

### Fixed

- `install-openclaw` rejects an existing configuration whose JSON root is not
  an object, leaving the file untouched without creating a backup; valid
  object-root merges are unchanged (#11622)
- `install-openclaw` rejects malformed `plugins` or `plugins.allow` settings
  before writing or backing up the configuration; valid plugin lists keep their
  order and deduplication behavior (#7774)
- OpenClaw installation resolves commands found outside the initial `PATH`
  consistently, so Node.js, npm, and OpenClaw child commands can run after the
  prerequisite checks succeed (#11544)
- The OpenClaw shell wrapper accepts `--apikey=value` and `--provider=value`,
  rejects empty values, stops translation at `--`, and handles an invocation
  without arguments on older Bash versions (#11526)
- OpenClaw gateway, doctor, plugin, and smoke-check commands use the configuration
  selected by `--config` instead of an unrelated default or inherited path (#7885)
- OpenClaw gateway cleanup reports the listener PID, port, and `--gateway-port`
  guidance when another user's listener cannot be stopped, instead of exiting
  with a traceback (#11162)
- Claude Code installation continues when API-key configuration is declined or
  standard input is closed; supplying a key still writes and backs up settings
  normally (#7927)
- Claude Code's fallback configuration and rotated token backups are created
  with owner-only permissions; the existing live settings file keeps its chosen
  permissions (#7841)
- Claude Code's nvm fallback supports wget when curl is absent, recovers an
  incomplete nvm installation, and stops on download or Node.js setup failures
  instead of proceeding with an unusable runtime (#11534)
- QwenPaw setup preserves special characters in credentials and model names,
  supports home paths containing spaces or quotes, and writes its JSON
  configurations atomically with owner-only permissions (#11406)
- `setup-mcp` reports a clear error for non-object input or checked configuration
  roots, without creating or changing a merge target; valid object inputs still
  work (#5787)
- `setup-mcp` warns and resets an existing non-object `mcp` field, reports
  unreadable configurations cleanly, and stages merged settings in a unique
  private file while preserving the existing target permissions (#11377)
- `setup-mcp` reports Unicode configuration names correctly on non-UTF-8
  terminals while retaining the terminal's configured error policy (#9217)
- Hermes updates clean up the installer's saved stash after restoring it,
  without dropping unrelated stashes or aborting a successful update (#5512)
- Hermes installation preserves an executable or command link that already
  points to the intended file, avoiding self-links and symlink loops (#5517)
- Hermes installation checks that a controlling terminal can actually be opened
  before prompts and setup, avoiding failed terminal redirections in detached
  automation while retaining interaction through an available terminal (#5569)
- `anolisa-guide` keeps cached pages on HTTP errors or empty extraction, reports
  refresh failures, and allows the checker to fall back to static references
  instead of publishing empty error pages (#11542)
- Crawled guide pages retain heading text, fenced code blocks, inline code, and
  non-link bracket expressions, so shell examples remain usable (#11412, #11624)
- Crawled guide links and images retain their source-page URL context when read
  from the local cache (#4802)
- `anolisa-guide` finds its bundled static references beside the running skill
  after user or custom-path installation, rather than assuming `/usr/share`
  (#10737)
- `anolisa-guide` accepts a refresh only when the resulting cache is complete and
  fresh, falling back to static references otherwise; the refresh timeout is
  extended to 420 seconds for slow networks (#9544)
- `anolisa-guide` no longer trusts future-dated cache timestamps when selecting
  documentation, triggering refresh or fallback instead (#5739)
- `kernel-dev` captures a clean upstream kernel version, selects the requested
  installation version correctly, and reports build failures instead of hiding
  them behind log capture (#11410)
- `kernel-dev` environment setup stops with an actionable error when gcc is
  missing instead of reporting a usable build environment (#8508)
- `kernel-dev` passes module parameters containing spaces or wildcard characters
  intact to the loader; ordinary parameters behave as before (#8209)
- `kernel-dev` distinguishes the requested module from longer names sharing its
  prefix during load and unload checks (#6641)
- `kernel-dev` environment checks preserve user Makefiles and source files when
  a temporary compilation workspace is unavailable (#5737)
- `aliyun-ecs` guidance uses valid CLI output options and the detected instance
  region, avoiding rejected format flags and queries against a hardcoded region
  (#8512, #10698)
- `sysom-diagnosis` uses a five-second installer connection timeout instead of
  stalling for up to 1,000 seconds on an unreachable endpoint; reachable
  downloads are unchanged (#9546)
- Raw packages preserve UTF-8 contract text and filenames even under the C
  locale, with matching archive and SBOM inventories; invalid UTF-8 Git paths
  are rejected with a clear error (#10747, #10804)

## [0.8.1] - 2026-11-26

### Fixed

- The `setup-mcp` skill refuses to merge into an existing configuration whose
  JSON root is an array, string, number, boolean, or `null`, reporting an error
  and preserving the original file and its permissions instead of silently
  replacing its contents. Normal object-root merges and backup recovery for
  malformed JSON are unchanged; repair the existing configuration before
  retrying (#10668)

## [0.8.0] - 2026-11-22

### Added

- A release catalog in `packaging/released-skills.txt` now decides which Skill
  directories are installed from source, packed into the raw archives and the
  RPM source package, and advertised by the COSH extensions, so a Skill can be
  added to the source tree for trial without being delivered to installed
  agents before a maintainer approves it (#10023)
- The checked-in COSH root and per-category `cosh-extension.json` Skill lists are
  generated from that catalog by `packaging/cosh_manifests.py --write`, and CI
  fails when they drift from it (#10023)

### Changed

- `make -C src/os-skills install` installs the released Skill set only and now
  requires Python 3.6 or newer, checking the interpreter before writing any
  file; set `PYTHON3=/path/to/python3` to choose it (#10023)
- Packaged OpenClaw and Hermes adapter registrations are filtered against the
  catalog instead of being copied verbatim (#10023)

### Fixed

- The `setup-mcp` skill refuses to merge into a configuration file it cannot
  decode as UTF-8 instead of rewriting it from an empty one, which had dropped
  every setting outside `mcpServers`; a malformed but decodable file is backed
  up to `<path>.bak` first, and the existing file mode and symlink target are
  preserved (#9769)
- The `install-openclaw` skill reports an undecodable configuration as invalid
  JSON and ignores an unreadable cached pairing or device-auth file — moving the
  device auth aside — instead of failing with a traceback (#9769)

## [0.7.0] - 2026-11-12

### Removed

- Retired eight general-purpose skills from the default bundle to focus on OS
  operations, ending routine maintenance of the bundled copies. Users who need
  these capabilities can use the upstream skills, tools, or official docs:
  - `github` — general GitHub CLI workflows; see the GitHub CLI skill
  - `humanizer` — writing guidance; load the upstream Humanizer skill
  - `image-gen` — general image generation; product-specific Bailian integration
    moves to the product that uses it
  - `pdf-reader` — general PDF reading; host tools / PyMuPDF integrations
  - `xlsx` — general spreadsheets; covered by the MiniMax XLSX skill
  - `regex-mastery` — general regex guide; load the upstream guide
  - `shell-scripting` — general shell scripting; upstream project guidance
  - `upgrade-alinux-kernel` — ALinux-specific kernel upgrade; handed to
    distribution maintainers
- Removed the companion regression tests for `pdf-reader` and `xlsx`, and the
  now-unused PyMuPDF test dependency.
- Dropped the retired `shell-scripting` entry from `alinux-admin`'s dependency
  list; its self-contained shell reference is unchanged.

## [0.6.6] - 2026-11-12

### Changed

- Source installs record the skill directories they own in an install manifest, and
  `make uninstall` removes only those directories, so skills added by hand or by
  another installer are no longer deleted; `make install` also refuses to overwrite
  an unrecorded directory of the same name unless `REPLACE_UNOWNED=1` is passed. A
  collection installed before this release has no manifest, so its first upgrade
  needs `REPLACE_UNOWNED=1 make install`; otherwise both commands stop with an
  explanation (#9886)
- `make install INSTALL_PROFILE=user` refuses to run when `HOME` is unset, empty,
  `/` or relative while the install paths still derive from it, instead of silently
  writing into `/.copilot-shell/skills`; passing `PREFIX`, `DATADIR` and `SKILLS_DIR`
  explicitly still installs without a home directory (#9886)

### Fixed

- The `install-openclaw` skill writes `openclaw.json` (which holds the API key in
  cleartext), its backup, `identity/device-auth.json` and `devices/paired.json` with
  mode `0600`, so operator tokens are no longer readable by every local user and a
  re-run no longer downgrades a hardened configuration back to `0644` (#7846)
- The `aliyun-ecs` skill documents `DeleteKeyPairs --KeyPairNames` with the array
  form the API requires, so the example is no longer rejected by the parameter
  check (#9547)
- `check-env.sh` in the `kernel-dev` skill no longer adds the `kernel-build-dir`
  pseudo-package to its `yum install` hint, which made the whole transaction fail
  on dnf hosts; missing packages and the absent kernel build directory are now
  reported on separate lines (#7922)

## [0.6.5] - 2026-11-09

### Changed

- Installing the skills from source picks the profile from the effective user ID:
  root installs under `/usr/local/share/anolisa/skills`, other users install into
  the existing `~/.copilot-shell/skills` directory, so `build-all` and upgrades
  keep managing the same collection; `make uninstall` uses the same layout and
  `make install AWPRJ=` selects the native cosh resource directories (#9460)
- The `install-tokenless` skill explains that tokenless releases after 0.9.2 link
  RTK into the binary: the npm package installs no separate `rtk`, RTK runs as
  `tokenless rtk`, and a source build also needs `git` and `patch` (#9461)

### Fixed

- `validate_mcp` in the `setup-mcp` skill rejects a server that sets more than one
  transport field and no longer accepts a configuration whose root is not an
  `mcpServers` object (#4588)
- The `xlsx` skill reads sheet names containing escaped apostrophes, so a formula
  in a quoted sheet is checked against the intended sheet instead of being
  reported as broken (#4210)
- The `install-openclaw` skill stops writing the retired `ownerDisplay` key into
  the generated OpenClaw configuration (#8798)

## [0.6.4] - 2026-11-03

### Fixed

- Correct the ws-ckpt skill and adapter script paths in the local fallback documentation.

## [0.6.3] - 2026-08-21

### Fixed

- The RPM now provides `anolisa-component(os-skills)`, allowing
  `anolisa upgrade` to resolve the OS Skills package from RPM metadata for an
  existing component when the repository-side component index is unavailable
  ([#2576](https://github.com/alibaba/anolisa/pull/2576)).

## [0.6.2] - 2026-08-07

- Added the `ktuner` skill for deterministic kernel diagnosis, tuning, and rollback. (#1278)
- Removed legacy OpenClaw and Hermes adapter scripts from source and RPM installs. (#1172)
- Updated `anolisa-guide` with authenticated Skill Ledger recovery and tamper detection. (#2185)

## [0.6.1] - 2026-07-03

- Rewrote `sysom-diagnosis` skill and removed legacy CLI. (#1241)
- Fixed OpenClaw gateway write scope verification in `install-openclaw` skill. (#1205)

## [0.6.0] - 2026-06-29

- Added anolisa component contract (component.toml, Makefile, RPM spec). (#1159)
- Added OpenClaw bootstrap guidance to `install-openclaw` skill. (#1051)
- Added model endpoint preflight before gateway startup in `install-openclaw` skill. (#1031)
- Added static knowledge base update script for `anolisa-guide` skill. (#1010)
- Added `anolisa-guide` skill. (#849)
- Fixed Aliyun mirror fallback for uv and qwenpaw install. (#968)
- Fixed dashscope proxy URL to new Anthropic endpoint in `install-claude-code` skill. (#858)
- Renamed `copaw` to `qwenpaw` across os-skills. (#968)

## [0.5.0] - 2026-06-11

- Added `anolisa-register` skill. (#829)

## [0.4.0] - 2026-06-08

- Added auto-install tokenless plugin support for agent install skills. (#731)
- Added OpenClaw dependency precheck. (#719)
- Improved OpenClaw non-interactive setup. (#687)
- Added Hermes adapter runner. (#617)
- Added standalone ANOLISA adapter entry. (#549)
- Fixed OpenClaw state dir handling normalization. (#641)
- Improved Makefile install paths and contract. (#541)

## [0.3.0] - 2026-04-26

- Added `hermes-agent-install` skill. (#353)
- Added `clawhub-skill-mng` skill with npm install support and YAML description matching. (#315)
- Fixed AgentSight custom db path issue, using default paths instead. (#366)
- Fixed AgentSight token savings query support. (#355)
- Fixed AgentSight interruption CLI and aligned `conversation_id` naming. (#334)

## [0.2.2] - 2026-04-15

- Support enable AgentSight dashboard in `agentsight` skill. (#222)

## [0.2.1] - 2026-04-14

- Upgraded `xlsx` skill with MiniMax open-source implementation. (#218)
- Updated skill descriptions from "suitable for alinux4" to "rpm-base linux". (#182)

## [0.2] - 2026-04-12

- Added `humanizer`, `image-gen`, `pdf-reader`, and `xlsx` skills. (#178)
- Added `cosh-guide` skill. (#23)
- Support net/io/load diagnostic capabilities to `sysom-diagnosis` skill. (#163)
