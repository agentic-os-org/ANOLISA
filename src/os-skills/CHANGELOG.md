# Changelog

[中文版](CHANGELOG_zh.md)

All notable changes to OS Skills are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Source `make install` and `make uninstall` reject symlinked install
  receipts, process a final receipt entry without a trailing newline, fail
  instead of dropping earlier records when merging a receipt, and reject root
  path aliases such as `DESTDIR=//` or `SKILLS_DIR=/` (#13950, #15541, #15631)

## [0.9.2] - 2026-12-24

### Fixed

- OpenClaw device-auth recovery tolerates non-object JSON, lone surrogates,
  oversized integers, and deep nesting, and reports write failures instead of
  crashing (#14123, #14198, #14269, #14300)
- OpenClaw configuration reads and writes, gateway smoke checks, and subprocess
  output decoding handle I/O errors and malformed UTF-8 without aborting the
  install, and provider API responses are validated (#14160, #14161, #14245,
  #14263, #14294, #14323, #14682, #15115)
- OpenClaw provider and model handling strips provider prefixes from extra
  models, rejects empty or malformed IDs and blank API keys, and keeps the
  wrapper provider aliases in sync with the Python script regardless of locale
  (#14126, #14208, #14222, #14968, #15186, #15467)
- OpenClaw base URLs are stripped and validated, forbidden host characters,
  IPv6 zones, and bad IPv4 forms are rejected, and credentials no longer leak
  into logs or error reports (#14256, #14752, #15147, #15210)
- OpenClaw numeric options reject lossy floats and enforce model token and
  concurrency bounds (#14212, #14257, #14595)
- OpenClaw `--config` paths and gateway options are validated before use
  (#14305, #14318)
- OpenClaw extra skill directories survive empty flags and merges, and
  malformed list entries no longer drop valid directories (#14236, #14658)
- OpenClaw gateway startup fails clearly on readiness timeouts, restores the
  log fallback, pins copied checks to the selected port, and detects listeners
  occupying the port via lsof (#14118, #14159, #14332, #14777, #14811, #15152)
- OpenClaw preflight refuses HTTP redirects, and sudo commands preserve the
  proxy environment variables (#14176, #14520)
- OpenClaw tokenless plugin install and probe handle I/O errors and quote the
  printed hints (#14179, #14274)
- OpenClaw command lookup skips unsearchable PATH entries, and failed Node
  version probes are rejected (#14290, #14623)
- DingTalk policy options and credentials are trimmed and validated before
  being written (#15162, #15386)
- Malformed OpenClaw skill sections are preserved instead of dropped (#15569)
- Script directory resolution ignores CDPATH in install-openclaw and
  install-qwenpaw (#14622)
- MCP merges validate stdio arguments, prevent lossy number rewrites, stage the
  config before backing up malformed files, and preserve unreadable settings
  (#14138, #14162, #14209, #14950)
- MCP config paths reject trailing directory separators, unfollowable targets,
  NUL bytes, blank values, and FIFOs, the latter also in install-openclaw
  (#14241, #14278, #14291, #15512)
- Deeply nested MCP JSON, oversized integers, and UTF-8 BOM input on Python 3.6
  are handled without crashes (#14180, #14248, #15466)
- Remote MCP addresses and URLs reject invalid hosts, bad IPv4 forms, forbidden
  characters, and IPv6 zones (#14316, #14764, #15099, #15294)
- MCP env and header entries must be objects with valid values (#14602, #14624,
  #14639)
- Unusable MCP stdio cwd values are rejected, diagnostics are emitted as UTF-8,
  and server names reject blank or control characters (#14362, #14524, #15458)
- Claude Code setup fails cleanly when python3 is absent: `--config` writes are
  not skipped silently and non-regular settings.json files are rejected
  (#14127, #14266)
- Claude Code installation no longer runs when `--help` or unknown arguments
  are passed (#15575)
- Claude settings reject lone surrogates and lossy numbers, keep non-object env
  values, and refuse blocking settings paths and a non-directory ~/.claude
  (#14182, #14280, #14603, #15138)
- Claude Code version checks guard numeric comparisons, npm prefix changes are
  isolated from the nvm fallback, and held Debian packages no longer trigger
  reinstalls (#14149, #14228, #14723)
- install-claude-code and install-hermes parse /etc/os-release safely without
  sourcing it (#14396, #14345)
- Claude Code PATH export stays on its own .bashrc line and updates are no
  longer skipped on lookalike or inline-comment entries, and the tokenless
  adapter lookup ignores CDPATH (#14632, #14654, #15116)
- install-claude-code and install-openclaw support apt/dpkg on Debian and
  Ubuntu (#14589)
- Hermes venv handling preserves occupied paths and rejects symlinked venvs on
  reuse (#13673, #15484)
- Hermes updates keep staged edits and report the autostash ref on failure
  (#13710, #14868)
- Hermes install probes verify git, node, python, uv, rg, and ffmpeg versions,
  degrade cleanly when managed node probes fail, and locate hermes outside PATH
  under --no-venv (#14276, #14283, #14285, #14286, #14304, #14329, #14339)
- Hermes downloads enforce pipefail and HTTPS-only redirects, pip self-upgrades
  use the Aliyun mirror, and Playwright browser install failures are reported
  accurately (#14237, #14275, #14348, #15163)
- Hermes setup verifies Node, build tools, and gateway startup, parses gateway
  env flags, and makes the WhatsApp Bridge timeout portable (#13788, #15135,
  #15236)
- Hermes path options reject missing or empty values, --hermes-home propagates
  to checkout and children, $HERMES_CMD invocations are quoted, and the command
  link uses ln -n (#14142, #14177, #14193, #15159)
- Hermes sudo probes /dev/tty usability first, and read-only or lookalike shell
  config entries no longer skip PATH updates or abort setup (#14143, #14747,
  #15085)
- QwenPaw reruns track the installer PID with tightened argv parsing and reject
  a directory qwenpaw.log before starting the service (#14190, #14725, #15105)
- QwenPaw setup passes --system to uv pip install outside a venv and probes uv
  usability with a fallback (#14221, #14402)
- QwenPaw setup rejects lone Unicode surrogates and non-finite numbers and
  handles I/O errors (#14270, #14657)
- QwenPaw install rejects symlinked targets, and config publishing fails early
  when the reference Markdown is missing or a target is a directory (#14753,
  #14969, #15142)
- QwenPaw .bashrc updates match literal .qwenpaw/bin entries, preserve the
  final newline, and survive a read-only ~/.bashrc (#14630, #15238)
- kernel-dev environment checks fail on dependency install errors, unusable or
  unreadable build directories, missing inputs, and probe failures, check
  COMMON_PACKAGES, and tolerate a missing nproc (#14150, #14354, #15125,
  #15145, #15345, #15489, #15544)
- kernel-dev detects Alinux only from os-release identity fields and handles a
  missing PRETTY_NAME and EOF safely (#14152, #14189, #15182, #15520)
- kernel-dev build logs move out of /tmp with symlink rejection, module logs
  survive example Makefile filtering and dmesg tailing, the SRPM status log is
  read from LOG_FILE, and build status avoids SIGPIPE (#14130, #14168, #14191,
  #14905, #15161)
- kernel-dev example Makefiles order parallel reload and test targets, keep .ko
  lookups under -f invocation, preserve jobserver and custom MAKE overrides,
  and no longer report false results when lsmod fails (#14196, #14789, #15123,
  #15140, #15522)
- kernel-dev module name validation rejects invalid and leading-dash names and
  ignores CDPATH (#14139, #14628)
- kernel-dev install and SRPM flows fail on unknown methods, missing artifacts,
  unsafe versions, incomplete source caches, unknown CONFIG_TYPE, and non-file
  RPM matches, stage kernel sources before reuse, pass job limits to rpmbuild,
  and discard incomplete release lookups (#13734, #14229, #14785, #14913,
  #15237, #15310, #15312, #15394)
- kernel-dev example modules use atomic counters, prevent char-device
  out-of-bounds access and read/write races, bound printk loops, and fail tests
  on read errors (#14230, #14694, #14831, #15107, #15344)
- kernel-dev supports apt/dpkg with fail-fast behavior, recognizes held kernel
  headers, and works when dnf is installed without yum (#14580, #14663, #15089)
- anolisa-guide venv and cache updates are serialized, broken venvs are cleared
  before recreation, pip and warning policies are isolated from cwd and the
  environment, and rollback and lock handling are hardened (#13655, #14125,
  #14227, #14247, #14338, #14951, #15207)
- anolisa-guide setup_env sizes the ensure_venv timeout above the setup budget,
  guards stat checks against I/O errors, rejects mutually exclusive
  --check/--force, and surfaces failure diagnostics in check_docs (#14147,
  #14207, #14250, #14302, #15461)
- crawl_docs resolves the output directory before changing cwd, validates
  --output-dir values, parses CLI arguments, lets --help run without
  dependencies, rejects symlinked static dirs, keeps the crawl lock descriptor
  out of stdio, and handles summary save failures (#14211, #14232, #14243,
  #14259, #14261, #14651, #15460)
- anolisa-guide cache and freshness checks guard STATIC_DIR stats, count
  physical lines for crawl time, preserve cached line breaks, reject unreadable
  or non-UTF-8 cached docs, and anchor HOME instead of reading an unlistable
  cache as empty (#14527, #14748, #14909, #15176, #15459)
- Guide tables keep images, image-only cell paragraph breaks, explicit cell
  breaks, and row spans, escape pipes inside cells, and normalize spans
  (#14117, #14154, #14360, #14731, #15129, #15340)
- Guide inline code spans survive multiline text and escaped backticks, and
  keep spacing in headings and inline commands (#14265, #14292, #15336, #15504)
- Guide links and labels preserve escaped brackets and angle-wrapped URLs, and
  crawled HTML targets are stripped of whitespace (#14124, #14153, #14253,
  #14738)
- The guide crawler keeps authored h1 titles, code fence languages, and code
  inside nested fences (#14994, #15304, #15506)
- anolisa-register restores its JSON envelope (#13751)
- storage-resize restores the installed command link (#15165)

## [0.9.1] - 2026-12-20

### Fixed

- `install-openclaw` reads configuration and cache files that carry a UTF-8
  BOM, so Windows-edited files merge cleanly instead of being rejected as
  invalid (#12571, #13004)
- OpenClaw configuration updates are staged before the backup, are rejected
  when they would lose existing data, and resolve config paths to their
  intended locations (#13890, #14065, #13486, #13225)
- OpenClaw health checks, diagnostics, and dry runs leave the existing
  configuration, extra skill directories, and install probes untouched
  (#13499, #13507, #13509, #13894, #12905)
- OpenClaw credentials are staged in a private file before being written
  (#11967)
- OpenClaw port handling reports listener parsing, selected-port conflicts,
  gateway timeouts, and stale ports clearly instead of failing ambiguously
  (#12198, #13248, #13431, #13960)
- OpenClaw preflight and CLI checks precheck a reused CLI, keep queries after
  the path, report a missing OpenClaw in the status log, and separate stderr
  from stdout output (#11973, #12855, #14040, #13970, #13964)
- OpenClaw sudo commands forward the NO_PROXY environment, and the shell
  wrapper consumes the `--` separator so arguments after it reach the CLI
  untouched (#14003, #11964)
- `install-openclaw` honors an absolute HOME on Windows (#11988)
- OpenClaw diagnostics warn when model references would be dropped (#12852)
- `setup-mcp` reads configuration files with a UTF-8 BOM and reports
  configuration directory errors clearly (#12584, #13016, #12628)
- `setup-mcp` rejects invalid transport values, wrong stdio argument types,
  NUL bytes, lone UTF-16 surrogates, non-finite numbers, duplicate JSON keys,
  and extra CLI arguments with clear errors before any write (#4034, #12960,
  #12481, #14057, #13610, #13542, #12600, #13502)
- `setup-mcp` stages config backups privately, serializes concurrent merges,
  and preserves the existing backup when a malformed merge is rejected
  (#11976, #13283, #13284)
- Claude Code settings are read with a UTF-8 BOM, same-second backups no
  longer overwrite each other, and staged settings stay private (#12992,
  #12923, #11971)
- Claude Code installation rejects invalid JSON and duplicate keys in the
  existing settings file instead of writing on top of them (#13919, #13987)
- Claude Code installation validates the detected CLI and tolerates a failing
  npm prefix lookup (#13367, #13933, #14019)
- QwenPaw setup decodes JSON templates with a UTF-8 BOM, resolves the
  user-installed uv, and reuses a previously downloaded binary on reruns
  (#13006, #13504, #13516)
- QwenPaw setup rejects unexpected extra arguments and stages its
  configurations together (#13526, #13662)
- QwenPaw setup refuses symlinked directories, logs, and markdown templates
  (#13474, #13577)
- Hermes writes its `.env` file privately and safely (#11977, #12011)
- Hermes handles Node.js extraction errors, occupied Node paths, npm and apt
  failures, dependency refreshes, and `--full` reruns without abandoning a
  usable installation (#12835, #12967, #13989, #14007, #13611, #13210)
- Hermes anchors relative install paths, preserves clone destinations and the
  selected data path, matches PATH entries literally, keeps itself in the
  Bash login PATH, and resolves the setup Python with the active interpreter
  (#12323, #12944, #12971, #13972, #13943, #13513, #13581, #13469)
- Hermes updates restore only their own stash and detect linked Git worktrees
  (#13239, #13936)
- The Hermes npm mirror applies only during setup, and optional package names
  are joined readably (#12964, #12005)
- `anolisa-guide` crawling retains inline code in headings, nested and
  properly indented fences, numbered continuations, heading URLs, cell
  paragraph breaks, and table column labels (#11764, #12418, #12445, #12455,
  #13573, #12825, #14021, #12761)
- `anolisa-guide` encodes spaces in URLs, preserves parentheses, and resolves
  links from the final redirected URL (#12401, #14037, #14053)
- `anolisa-guide` keeps crawling on GBK and non-UTF-8 pages, rejects partial
  responses, continues after save failures, isolates conversion failures,
  and refuses empty offline fallbacks (#12320, #14045, #13910, #12771,
  #13606, #12259)
- `anolisa-guide` compares cache timestamps timezone-aware, saves crawl times
  with their offset, and handles extreme timestamps instead of misjudging
  freshness (#4033, #13908, #12764)
- `anolisa-guide` hardens venv setup and timeouts, avoids duplicate crawls,
  and picks a creatable user cache directory (#12525, #12020, #11979)
- `anolisa-guide` rejects symlinked environment, cache, and parent paths
  (#13450, #13576, #13593)
- `anolisa-guide` verifies its imports after installation (#13551)
- `kernel-dev` fails install-deps without a build directory, verifies the
  build directory and its Makefile, stops on dependency failures, and warns
  when optional tool probes fail (#12617, #13599, #13583, #12092, #13594)
- `kernel-dev` stops setup when the gcc probe fails (#13592)
- `kernel-dev` rejects broken build-directory symlinks (#12647, #13488)
- `kernel-dev` hardens source fetch and SRPM handling, builds only the
  selected SRPM, and validates the install version and RPM architecture
  (#12860, #13540, #13475)
- `kernel-dev` matches hyphenated and exact module names in status and load
  checks (#11793, #13560)
- `kernel-dev` validates tool versions, runs post-unload status checks, fails
  fast on rmmod errors, and cleans parallel rebuilds (#13368, #13224, #13582,
  #13494)
- `storage-resize` fixes partition naming and repairs dead cross-references
  (#13946, #12659)
- `ktuner` documentation matches the actual CLI contract (#13966)
- `sysom-diagnosis` uses the installed agentsight CLI path (#13962)
- `docker-admin` reads the top-level Docker RestartCount field (#13958)
- `redis-admin` uses correct slowlog thresholds (#13955)
- `mysql-admin` restores MariaDB read-only checks (#13953)
- Installers refuse to write configuration through unsafe symlinks (#12185)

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
