# Changelog

[中文版](CHANGELOG_zh.md)

All notable changes to Tokenless will be documented in this file.

Releases from 0.7.2 onward follow
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed

- L4 solve-rate analysis treats unreadable, deeply nested or oversized-integer JSON documents in selection, metadata, predictions and evaluation reports like invalid JSON: it warns on stderr and falls back or skips, and keeps the clean `invalid predictions document` diagnostic, instead of crashing with tracebacks ([#18626](https://github.com/agentic-os-org/ANOLISA/pull/18626)).

## [0.9.12] - 2026-12-28

### Fixed

- With RTK suggestions enabled, DeepSeek Harness can again compress output losslessly when the same agent retries the exact suggested command and all RTK receipts confirm unchanged output ([#16964](https://github.com/agentic-os-org/ANOLISA/pull/16964)).
- AgentScope 2.x can use the built-in `Write` and `Edit` tools without a manual `ToolContract`. AgentScope 1.x also recognizes its built-in shell, Python and file tools ([#15763](https://github.com/agentic-os-org/ANOLISA/pull/15763)).
- Codex, Copilot Shell, Cosh-NG and the generic adapter recognize `isError` in serialized tool results containing `llmContent` or `returnDisplay`. Tokenless keeps diagnostic lines visible in nested or double-encoded JSON errors ([#12362](https://github.com/agentic-os-org/ANOLISA/pull/12362), [#12704](https://github.com/agentic-os-org/ANOLISA/pull/12704)).
- Opt-in mixed-content compression leaves recognized source code intact, including Python lists that resemble JSON arrays ([#12746](https://github.com/agentic-os-org/ANOLISA/pull/12746)).
- Playwright snapshots and `browser_find` results stay intact when an element has multiple references. Blank lines around a `browser_find` summary no longer prevent compression ([#12686](https://github.com/agentic-os-org/ANOLISA/pull/12686), [#12706](https://github.com/agentic-os-org/ANOLISA/pull/12706)).
- HTML compression preserves indentation and blank lines after the closing tag. JSON strings beginning with lookalike declarations such as `<!doctype html5>` remain literal text ([#12700](https://github.com/agentic-os-org/ANOLISA/pull/12700), [#12756](https://github.com/agentic-os-org/ANOLISA/pull/12756)).
- Selective Claw keeps emoji and combining characters intact when shortening fallback previews ([#12701](https://github.com/agentic-os-org/ANOLISA/pull/12701)).
- The L2 benchmark honors the last `--categories` and `--n` settings. L4 solve-rate analysis flags overlapping shards, and reports reject scores that credit tasks missing from the submitted predictions ([#12149](https://github.com/agentic-os-org/ANOLISA/pull/12149), [#12462](https://github.com/agentic-os-org/ANOLISA/pull/12462), [#12624](https://github.com/agentic-os-org/ANOLISA/pull/12624)).

### Changed

- L4 analysis and paired reports skip redundant calculations while keeping the same comparison criteria ([#13692](https://github.com/agentic-os-org/ANOLISA/pull/13692), [#13659](https://github.com/agentic-os-org/ANOLISA/pull/13659)).

## [0.9.11] - 2026-12-23

### Upgrade note

- **QwenPaw** now backs up the previous plugin directory on managed upgrades. If `make setup` stops with `ownership is unverified` when upgrading from 0.9.10 or earlier, inspect the directory first. If you used the bundled script, run `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1 make qwenpaw-install` once from `src/tokenless` with your original install settings. Local files stay in the printed backup directory. Restart QwenPaw to load the plugin. Users of `anolisa adapter enable tokenless qwenpaw` should continue using that command ([#11364](https://github.com/agentic-os-org/ANOLISA/pull/11364)).

### Fixed

- Verbose pytest logs keep skipped tests and their reasons visible. With shell recovery enabled, passing rows with count progress such as `[ 1/30]` compress again ([#14473](https://github.com/agentic-os-org/ANOLISA/pull/14473), [#15046](https://github.com/agentic-os-org/ANOLISA/pull/15046)).
- With Stash enabled, `tokenless compress-schema` keeps normalized function descriptions up to 256 characters and parameter descriptions up to 160 characters without truncation or extra Stash writes ([#14926](https://github.com/agentic-os-org/ANOLISA/pull/14926)).
- Hermes recognizes failed terminal commands from their exit codes, preserves valid JSON tool results and keeps all todo entries ([#14493](https://github.com/agentic-os-org/ANOLISA/pull/14493)).
- Claude Code, Qoder CLI and QwenWork preserve multimodal MCP results and the structure of compressed text blocks. Write and edit confirmations stay intact. Qoder CLI keeps Bash diagnostics visible, and QwenWork retains long macOS Bash previews with references to saved output ([#14485](https://github.com/agentic-os-org/ANOLISA/pull/14485), [#12232](https://github.com/agentic-os-org/ANOLISA/pull/12232)).
- npm stops before updating the launcher or shared adapters if it cannot verify the exact native package version. Reinstall with optional dependencies enabled to obtain the matching binary ([#15003](https://github.com/agentic-os-org/ANOLISA/pull/15003)).
- Long marketplace listings no longer cause duplicate Claude Code registration or prevent Codex from detecting a registered marketplace. RPM removal preserves local QwenPaw files even if the uninstall helper is missing ([#12820](https://github.com/agentic-os-org/ANOLISA/pull/12820), [#12479](https://github.com/agentic-os-org/ANOLISA/pull/12479)).
- L4 solve-rate analysis leaves submitted patches with grading errors or missing verdicts unscored. Invalid completion times alone cannot turn pending runs into failures, and reports omit negative durations. The tool-result extractor reports invalid `--since` values as usage errors ([#11366](https://github.com/agentic-os-org/ANOLISA/pull/11366), [#12817](https://github.com/agentic-os-org/ANOLISA/pull/12817), [#14369](https://github.com/agentic-os-org/ANOLISA/pull/14369), [#14899](https://github.com/agentic-os-org/ANOLISA/pull/14899)).

## [0.9.10] - 2026-12-19

### Added

- PostTool compacts standard English `git status` output losslessly and shortens `git log` and `git show --stat` by default. Large logs can fold commit prose when recovery is available. Set `TOKENLESS_VCS_STATUS_ENABLED=0` or `TOKENLESS_VCS_LOG_ENABLED=0` to turn off the corresponding format ([#12050](https://github.com/agentic-os-org/ANOLISA/pull/12050), [#12246](https://github.com/agentic-os-org/ANOLISA/pull/12246)).
- Git diff compression recognizes `--no-prefix` patches. With Stash and a supported recovery path, agents can retrieve folded lockfiles, generated files, binary patches and large deletions one file at a time ([#12083](https://github.com/agentic-os-org/ANOLISA/pull/12083), [#12053](https://github.com/agentic-os-org/ANOLISA/pull/12053), [#12516](https://github.com/agentic-os-org/ANOLISA/pull/12516)).
- Vitest logs can fold runs of passing or skipped tests while keeping failure details and summaries visible. Search compression recognizes Windows drive paths and leaves compiler diagnostics to the build log compressor ([#11574](https://github.com/agentic-os-org/ANOLISA/pull/11574), [#13570](https://github.com/agentic-os-org/ANOLISA/pull/13570)).

### Changed

- The Tokenless plugin now loads in DSH 0.3 profiles starting with `0.3.0-rc.3`. DSH, Cosh-NG and Claude Code handle the host's shell output framing more precisely. Claude Code can compress a Playwright snapshot inside a single MCP text block while retaining the block structure ([#13771](https://github.com/agentic-os-org/ANOLISA/pull/13771), [#13470](https://github.com/agentic-os-org/ANOLISA/pull/13470), [#11095](https://github.com/agentic-os-org/ANOLISA/pull/11095)).
- Protocol v2 retrieval can read an existing read-only Stash without creating a missing database. Opening a large Stash avoids a full scan of cached payloads. On Unix, RTK restricts access to its statistics and command receipt databases to the owner ([#13832](https://github.com/agentic-os-org/ANOLISA/pull/13832), [#9921](https://github.com/agentic-os-org/ANOLISA/pull/9921), [#13387](https://github.com/agentic-os-org/ANOLISA/pull/13387), [#13879](https://github.com/agentic-os-org/ANOLISA/pull/13879)).
- L1 reports measure individual compression domains and L2 reports show quality gate coverage. L3 separates scenario groups. L4 excludes evaluation backups and disputed usage from comparisons ([#10236](https://github.com/agentic-os-org/ANOLISA/pull/10236), [#12129](https://github.com/agentic-os-org/ANOLISA/pull/12129), [#12144](https://github.com/agentic-os-org/ANOLISA/pull/12144), [#12453](https://github.com/agentic-os-org/ANOLISA/pull/12453), [#11821](https://github.com/agentic-os-org/ANOLISA/pull/11821)).

### Fixed

- JSON compression preserves inputs with duplicate object keys. TOON skips integers outside the supported 64-bit range. Schema compression preserves the original input when parsing would round numeric constraints ([#12180](https://github.com/agentic-os-org/ANOLISA/pull/12180), [#13617](https://github.com/agentic-os-org/ANOLISA/pull/13617), [#12535](https://github.com/agentic-os-org/ANOLISA/pull/12535)).
- `tokenless stats enable` and `tokenless stats disable` change only `stats_enabled`, preserve symbolic links and leave invalid configuration files intact. `tokenless stats diff` reports unreadable records instead of comparing incomplete sessions. SLS distinguishes estimated dry-run savings ([#12502](https://github.com/agentic-os-org/ANOLISA/pull/12502), [#13490](https://github.com/agentic-os-org/ANOLISA/pull/13490), [#12542](https://github.com/agentic-os-org/ANOLISA/pull/12542), [#12291](https://github.com/agentic-os-org/ANOLISA/pull/12291)).
- Shared hooks honor explicit host errors. Qwen Code recognizes errors in serialized tool responses, QwenPaw reads shell failure headers, and QwenWork can process shell results that carry additional metadata ([#10152](https://github.com/agentic-os-org/ANOLISA/pull/10152), [#11782](https://github.com/agentic-os-org/ANOLISA/pull/11782), [#13012](https://github.com/agentic-os-org/ANOLISA/pull/13012), [#13093](https://github.com/agentic-os-org/ANOLISA/pull/13093)).
- Codex checks marketplace conflicts before installation and preserves local files during cleanup. Qwen Code protects existing settings if saving fails and preserves unrelated extensions during manual removal ([#12885](https://github.com/agentic-os-org/ANOLISA/pull/12885), [#11353](https://github.com/agentic-os-org/ANOLISA/pull/11353), [#12839](https://github.com/agentic-os-org/ANOLISA/pull/12839)).
- Hermes and OpenClaw cleanup now preserves local plugin files when removal cannot be verified. The QwenPaw uninstall script checks the installed bundle before removing it and leaves unrelated plugins in place ([#12168](https://github.com/agentic-os-org/ANOLISA/pull/12168), [#12883](https://github.com/agentic-os-org/ANOLISA/pull/12883), [#10931](https://github.com/agentic-os-org/ANOLISA/pull/10931)).
- Selective Claw keeps published recall windows stable after cache loss, aligns archived turns with the conversation and retries provisional summaries ([#9277](https://github.com/agentic-os-org/ANOLISA/pull/9277), [#11820](https://github.com/agentic-os-org/ANOLISA/pull/11820), [#11833](https://github.com/agentic-os-org/ANOLISA/pull/11833)).

## [0.9.9] - 2026-12-06

### Added

- PostTool recognizes colored Git diffs, `git show`, `git log -p`, inline `git format-patch`, combined merge and submodule diffs, binary summaries, and bare unified diffs from `diff -u` or `diff -ru`. Unambiguous color framing can be stripped without Stash. Context cropping and recoverable color cleanup require Stash and a supported recovery path; ambiguous framing and unsupported sections retain their original content ([#11422](https://github.com/agentic-os-org/ANOLISA/pull/11422)).
- Playwright MCP `browser_find` results can be compacted into retrievable tables retaining element refs, shared URL legends, and match-block indices. The existing browser snapshot compression switch applies ([#10553](https://github.com/agentic-os-org/ANOLISA/pull/10553)).
- Generate offline product and comparison reports from selected L1–L4 benchmark artifacts without model calls. L3 adds Tokenless-only production-path and explicit recovery-evidence modes; the standalone L3 Rust runner still has a known build failure ([#10239](https://github.com/agentic-os-org/ANOLISA/pull/10239), [#10238](https://github.com/agentic-os-org/ANOLISA/pull/10238)).

### Changed

- QwenPaw now sends previously unlisted MCP tools, skills, custom plugins, and other tool results to Core as API responses, enabling structured-output compression with `tokenless_retrieve` recovery. Explicit file, media, and recall tools still pass through, while the shell tool keeps its command-specific behavior ([#11154](https://github.com/agentic-os-org/ANOLISA/pull/11154)).
- Statistics summaries in the CLI and Python SDK expose `summary_scope` and omit retrieval costs and net savings when only a partial record window is selected. Full-history summaries retain their existing attribution fields ([#8869](https://github.com/agentic-os-org/ANOLISA/pull/8869)).

### Fixed

- Standalone `tokenless compress-response` and `tokenless compress-schema` preserve the complete payload when an expected Stash cannot open or store a record, including a SQLite insert that affects zero rows. The backend diagnostic remains visible and successfully stored originals remain retrievable ([#11317](https://github.com/agentic-os-org/ANOLISA/pull/11317)).
- Statistics record the actual compressor for newly emitted Stash artifacts, including repeated schema recovery references. Historical records are retained ([#10941](https://github.com/agentic-os-org/ANOLISA/pull/10941), [#8870](https://github.com/agentic-os-org/ANOLISA/pull/8870)).
- Shared PreTool hooks for Qoder, OpenCode, QwenWork, Claude Code, and Cosh-NG allow RTK routing for build and test commands when Stash recovery is unavailable. Hermes infers exit status from its native integer shell exit code without treating non-shell JSON fields as failures ([#11043](https://github.com/agentic-os-org/ANOLISA/pull/11043)).
- Markdown documents containing tables alongside prose, headings, or code blocks can reach mixed-content compression while standalone GFM tables retain their tabular handling ([#10550](https://github.com/agentic-os-org/ANOLISA/pull/10550)).
- Selective Claw fits assembled summaries within the local token estimate while preserving recent complete turns, rejects oversized protected tails, speeds up legacy turn migration, and allows a busy archive with the known legacy FTS trigger to open and retry its optional upgrade later ([#9394](https://github.com/agentic-os-org/ANOLISA/pull/9394), [#10438](https://github.com/agentic-os-org/ANOLISA/pull/10438), [#10875](https://github.com/agentic-os-org/ANOLISA/pull/10875)).
- Adapter detection handles unset HOME and preserves explicitly configured OpenClaw and Hermes state-directory paths, including the root directory and names ending in newlines. Codex detection ignores relative HOME values ([#8692](https://github.com/agentic-os-org/ANOLISA/pull/8692), [#8941](https://github.com/agentic-os-org/ANOLISA/pull/8941)).
- Qoder installation verifies user-scoped registration independently of other scopes. Qwen Code uninstall reports surviving registrations and keeps resources for retry. npm installation preserves native CLI availability when auxiliary adapter cleanup fails, and incomplete npm uninstall retains the PATH entry when its recorded executable survives ([#10927](https://github.com/agentic-os-org/ANOLISA/pull/10927), [#10921](https://github.com/agentic-os-org/ANOLISA/pull/10921), [#10924](https://github.com/agentic-os-org/ANOLISA/pull/10924), [#10940](https://github.com/agentic-os-org/ANOLISA/pull/10940)).
- L4 benchmark analysis handles literal run and evaluation paths containing glob characters, SQLite evidence paths with special characters, bare output filenames, and overlapping sweep arms. Invalid repeat selections leave existing reports intact, and proxy log extraction with `--since` excludes rows with missing or invalid timestamps ([#10619](https://github.com/agentic-os-org/ANOLISA/pull/10619), [#10896](https://github.com/agentic-os-org/ANOLISA/pull/10896), [#10579](https://github.com/agentic-os-org/ANOLISA/pull/10579), [#10622](https://github.com/agentic-os-org/ANOLISA/pull/10622), [#11332](https://github.com/agentic-os-org/ANOLISA/pull/11332), [#11471](https://github.com/agentic-os-org/ANOLISA/pull/11471), [#11459](https://github.com/agentic-os-org/ANOLISA/pull/11459)).

## [0.9.8] - 2026-11-27

### Added

- PostTool compacts repeated flags and paths in recognized verbose CMake, Ninja, and GNU Make C/C++ build logs without writing to Stash. Compiler diagnostics and build failures remain visible ([#10710](https://github.com/agentic-os-org/ANOLISA/pull/10710)).
- On hosts that support output replacement and supply the exit code, PostTool can compress eligible failed shell output while preserving failure diagnostics. Omitting log records requires Stash and a supported recovery path. Protocol v2 callers that send the new optional fields must upgrade Core first or at the same time ([#10711](https://github.com/agentic-os-org/ANOLISA/pull/10711), [#10775](https://github.com/agentic-os-org/ANOLISA/pull/10775)).
- Configure per-domain RTK routing with `rtk_rollout` and exempt command prefixes from both PreTool rewriting and PostTool compression with `exclude_commands`. The CLI and Python SDK honor the settings in `~/.tokenless/config.json` and their environment overrides ([#10848](https://github.com/agentic-os-org/ANOLISA/pull/10848)).
- Use `tokenless stats prune` to apply retention manually and `tokenless stats compact` to reclaim database space. `tokenless stats status` reports the effective retention windows and their sources ([#10780](https://github.com/agentic-os-org/ANOLISA/pull/10780)).

### Changed

- Local statistics now expire after 30 days by default, with saved before/after text cleared after 7 days. To keep existing history indefinitely, set `stats_retention_days` and `stats_text_retention_days` to `0` before upgrading. The corresponding `TOKENLESS_STATS_RETENTION_DAYS` and `TOKENLESS_STATS_TEXT_RETENTION_DAYS` overrides also accept `0`. Compaction can truncate the statistics WAL, and large Stash expiry purges can checkpoint the Stash WAL while preserving read-only retrieval ([#10780](https://github.com/agentic-os-org/ANOLISA/pull/10780)).
- Hermes and DeepSeek Harness disable PreTool RTK block-and-suggest by default. To opt in, set `TOKENLESS_HERMES_PRETOOL_RTK=1` for Hermes or `rtkEnabled: true` for DeepSeek Harness. PostTool no longer emits the separate `[tokenless:env]` attribution hint ([#10775](https://github.com/agentic-os-org/ANOLISA/pull/10775)).
- **Breaking for unified source installations:** Builds that select AW install Tokenless Core and its AW provider. Select `cosh-ng` alongside them to receive the native Cosh extension. To install the full standalone adapter bundle, select Tokenless without AW ([#9736](https://github.com/agentic-os-org/ANOLISA/pull/9736)).

### Fixed

- `tokenless stats clear` requires terminal input and output for interactive confirmation. Automation can use `--yes` ([#10104](https://github.com/agentic-os-org/ANOLISA/pull/10104)).
- The Python SDK leaves PreTool arguments unchanged if Core returns an unexpected operation or protocol version ([#10217](https://github.com/agentic-os-org/ANOLISA/pull/10217)).
- On macOS, `TOKENLESS_SLS_PATH` accepts supported paths under `/tmp`, `/private/tmp`, and `/private/var/log`, and the environment check can report file-read access without Linux's `/proc` ([#10530](https://github.com/agentic-os-org/ANOLISA/pull/10530)).
- Selective Claw rolls back failed SQLite startup migrations so they can be retried, and avoids reindexing unchanged message text when saving summaries ([#10418](https://github.com/agentic-os-org/ANOLISA/pull/10418), [#10263](https://github.com/agentic-os-org/ANOLISA/pull/10263)).
- The prebuilt wheel check now requires a single importable native SDK extension for the target platform ([#10847](https://github.com/agentic-os-org/ANOLISA/pull/10847)).

## [0.9.7] - 2026-11-22

### Added

- PostTool compacts repeated records in recognized serial and parallel CTest output without requiring Stash. The output preserves test order, numbers, names, statuses, durations, failure diagnostics, and summaries. ([#10342](https://github.com/agentic-os-org/ANOLISA/pull/10342))
- PostTool compacts repeated build steps in recognized Ninja and non-verbose CMake Unix Makefiles output without requiring Stash. The output preserves step counters, target paths, compiler diagnostics, and build failures. ([#10383](https://github.com/agentic-os-org/ANOLISA/pull/10383))
- PostTool can compact Playwright MCP accessibility snapshots into tables that retain element refs for browser actions. Compression requires host support for text replacement and Stash recovery, and `tokenless retrieve <hash>` returns the exact original. Chrome DevTools MCP snapshots pass through unchanged. The feature is enabled by default and adds the `browser_snapshot` content type and `browser_snapshot_reduction` operation to Protocol v2. Upgrade Core and the Python SDK together if a client strictly validates response values. Set `TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` or the Python SDK's `browser_snapshot_enabled=False` to disable the feature and keep snapshot responses compatible with older parsers. ([#10439](https://github.com/agentic-os-org/ANOLISA/pull/10439))

### Fixed

- The L4 reproducibility report reads the requested run directory when its path contains glob characters such as brackets. ([#10270](https://github.com/agentic-os-org/ANOLISA/pull/10270))

### Changed

- Plain path lists eligible for search path sharing now also render a directory-grouped view that shares each directory among consecutive entries. Core emits the smaller of the common-prefix and grouped candidates, and only when it restores the input byte for byte and reduces both bytes and estimated tokens; lists without directory locality keep the previous view or pass through. Eligibility, routing, the `search_path_sharing` switch, statistics, and recoverability are unchanged ([#9764](https://github.com/agentic-os-org/ANOLISA/pull/9764)).

## [0.9.6] - 2026-11-19

### Added

- PostTool compacts repeated records in recognized Maven and Gradle logs without requiring Stash. The compact output preserves record order, download or task details, and build diagnostics. Logs anchored by a command and exit status can still use retrievable progress reduction when no layout edits apply and the host supports recovery. ([#9975](https://github.com/agentic-os-org/ANOLISA/pull/9975), [#10249](https://github.com/agentic-os-org/ANOLISA/pull/10249))
- Set `TOKENLESS_MIXED_CONTENT_ENABLED=1` to compress fenced JSON, CSV, and TSV blocks and bracket-balanced bare JSON documents embedded in otherwise unhandled PostTool output. Surrounding text stays byte-for-byte. The feature is off by default, and Python callers can override the environment setting with `mixed_content_enabled`. ([#9370](https://github.com/agentic-os-org/ANOLISA/pull/9370))

### Changed

- Eligible HTML strings inside JSON can combine Markdown with retained markup such as inline SVG, JSON data scripts, semantic attributes, and subtrees with unclassified inline styles. Styles that can affect visibility or other elements still keep the original string. Recovery returns the exact original HTML. ([#10068](https://github.com/agentic-os-org/ANOLISA/pull/10068), [#10183](https://github.com/agentic-os-org/ANOLISA/pull/10183))
- On macOS, QwenWork runs ordinary shell commands with their original arguments. PreTool handles standalone `tokenless retrieve <hash>` and routes it to the bundled CLI and the same Stash when available. Workspace Shell and plugin-private runtimes use lossless compression when that recovery route is unavailable. ([#10289](https://github.com/agentic-os-org/ANOLISA/pull/10289))

### Fixed

- QwenWork replaces eligible single-stream Bash output with plain text when the delivered result decreases both characters and estimated tokens. Failed, multi-stream, and multimodal results retain their original output. ([#10042](https://github.com/agentic-os-org/ANOLISA/pull/10042))
- `tokenless retrieve <hash>` opens the existing Stash read-only and reports the database path if it is missing. Updated Stash writers retain SQLite sidecar files so later reads can succeed in a read-only directory. If an older writer left the Stash without sidecars, first run a compression that writes to the same Stash with the updated plugin or CLI, then retry sandboxed retrieval. ([#10289](https://github.com/agentic-os-org/ANOLISA/pull/10289))
- Packaging validators report the path and decoding error for malformed UTF-8 in manifests, install contracts, and generated requirements files. ([#9769](https://github.com/agentic-os-org/ANOLISA/pull/9769))

## [0.9.5] - 2026-11-12

### Added

- JSON tool results can render supported HTML string values as compact Markdown views while preserving the surrounding fields, types, numbers, and record order. Each replacement requires a profitable view and successful Stash storage, and its recovery instruction retrieves the exact original string. Unsupported or potentially hidden content stays unchanged; file-read output is excluded. The existing `TOKENLESS_HTML_EXTRACTION_ENABLED` switch controls this behavior ([#9757](https://github.com/agentic-os-org/ANOLISA/pull/9757)).
- Recognized raw `pnpm install` output can compact update notices, dependency lists, and decorative bars in PostTool without recovery, retaining their facts but not their original layout. Long progress sequences can additionally be reduced when recovery is available; unknown output protects the remaining log. PreTool command rewriting is unchanged ([#9791](https://github.com/agentic-os-org/ANOLISA/pull/9791)).
- OpenClaw registers conversation-scoped recovery for compressed originals and revokes old recovery grants after compaction. DeepSeek Harness can request audited RTK retries without changing the tool arguments already approved by its host; availability still depends on the host's output-replacement and recovery capabilities ([#9633](https://github.com/agentic-os-org/ANOLISA/pull/9633)).

### Changed

- Recoverable Git diff compression is enabled by default; set `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` to disable it. Python SDK defaults now honor the global compression, search path sharing, HTML extraction, and diff compression environment switches; explicit configuration values take precedence ([#9633](https://github.com/agentic-os-org/ANOLISA/pull/9633)).
- POSIX Python PreTool Hooks start one fewer Tokenless process per rewrite while retaining deadlines, response validation, and passthrough on failure. Matching adapter and Core versions remain required; Windows keeps its existing process ownership ([#9789](https://github.com/agentic-os-org/ANOLISA/pull/9789)).

### Fixed

- Short shell logs now reach their domain compressors, and Cosh-NG receives the string replacement its host protocol expects. Missing adapters and unsupported schema hooks pass through without using another host's protocol ([#9633](https://github.com/agentic-os-org/ANOLISA/pull/9633)).
- Qoder Bash results with missing or non-string `stdout` remain unchanged instead of exposing a replacement that loses `stderr` or metadata; valid string replacements continue to preserve the result envelope ([#9893](https://github.com/agentic-os-org/ANOLISA/pull/9893)).
- HTML page rendering preserves browser-visible line breaks in code, spaces at link edges, and table header/footer placement. Ordered lists honor `start`, item `value`, empty items, and `reversed`; content between items does not consume a number, and `center` starts a block. Lettered and Roman list markers still render as numbers, while HTML inside JSON keeps stricter checks and leaves unrepresentable lists unchanged ([#9757](https://github.com/agentic-os-org/ANOLISA/pull/9757), [#9799](https://github.com/agentic-os-org/ANOLISA/pull/9799)).
- Concurrent sessions opening a new Stash database wait and retry its WAL initialization within the busy timeout instead of immediately losing recoverable compression on a database-lock error ([#9757](https://github.com/agentic-os-org/ANOLISA/pull/9757)).
- `tokenless rtk -- <command>`, including `-- --version` and `-- --help`, consumes the leading end-of-options delimiter instead of attempting to execute `--`. A bare `tokenless rtk --` reports the missing-command usage error; delimiters after the command name retain their meaning ([#9866](https://github.com/agentic-os-org/ANOLISA/pull/9866)).
- The optional Selective-Claw plugin rolls back failed bootstrap and reconciliation message-import batches when SQLite rollback remains available, so a partially imported prefix does not cause retries to skip the remaining history. Existing partial histories are not repaired, and cleanup failures are reported alongside the original error ([#9835](https://github.com/agentic-os-org/ANOLISA/pull/9835)).
- Codex adapter installation handles an unset `HOME` without an unbound-variable abort or an unintended root-level marketplace path. It requires an explicit binary prefix or usable home and reports skipped marketplace registration when no usable root exists; dry-run previews retain their no-write behavior ([#8795](https://github.com/agentic-os-org/ANOLISA/pull/8795)).

## [0.9.4] - 2026-11-06

### Changed

- **Breaking for source installations:** `make install`, framework registration, and removal now default to `AWPRJ=anolisa`, placing adapters and extensions in the shared ANOLISA namespace. To keep or remove an existing independent installation, pass `AWPRJ=` explicitly with the same profile and path overrides used for installation. Installation rejects resources owned by another installation; removal preserves them and warns. RPM/raw layouts and runtime configuration paths are unchanged ([#9462](https://github.com/agentic-os-org/ANOLISA/pull/9462)).

### Fixed

- JSON depth limits now preserve numeric, Boolean, and null leaves with their original types instead of replacing them with string markers. These leaves no longer create Stash entries or count as truncations; objects, arrays, and strings keep their existing depth-limit behavior ([#7743](https://github.com/agentic-os-org/ANOLISA/pull/7743)).
- Recognized native `grep` and `rg` calls, including supported wrappers and compound commands containing them, now bypass RTK rewriting and use only lossless search compression in PostTool. Every received match is retained; disabled search compression, unsupported formats, and no savings preserve the original output even with `force_json`. Mixed command output also stays unchanged when search boundaries cannot be identified, which can increase result size ([#9615](https://github.com/agentic-os-org/ANOLISA/pull/9615)).
- Qoder native Bash compression now replaces only string `stdout`, including short or empty values, preserving `stderr`, exit status, and every other result field ([#9615](https://github.com/agentic-os-org/ANOLISA/pull/9615)).
- QwenWork on macOS can retrieve stashed output through its private plugin executable even when the model shell has no global `tokenless` command. Standalone `tokenless retrieve <HASH>` calls use the Hook's data directory and session identifiers, and recovered output bypasses further compression. Recovery requires the private executable, valid state directory, and registered rewrite Hook; Windows and other hosts retain their existing behavior ([#9622](https://github.com/agentic-os-org/ANOLISA/pull/9622)).
- AgentScope 1.x and 2.x retain complete tool results when optional PostTool compression fails, including protocol errors and incompatible SDK wheel signatures. The adapter logs the failure without exposing partial replacement text or recovery hints; cancellation still propagates ([#8928](https://github.com/agentic-os-org/ANOLISA/pull/8928)).

## [0.9.3] - 2026-11-05

### Added

- `tokenless rtk` runs RTK v0.49.0 with the Tokenless patches from inside the `tokenless` executable; `tokenless rtk --version` reports the bundled version ([#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)).

### Changed

- **Breaking:** The npm, RPM (`tokenless-core`), ANOLISA raw, Windows ZIP, and Python wheel packages ship only `tokenless` and no longer install a separate `rtk`. PreTool rewrites commands to `tokenless rtk <command>`, naming the running `tokenless` by absolute path, so a rewrite and its execution use the same RTK build; it no longer looks for `rtk` on `PATH`. Scripts that call `rtk` directly must call `tokenless rtk` instead. Upgrades remove the `rtk` helper and link that earlier Tokenless releases installed and keep an RTK installed separately ([#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)).
- **Breaking for Rust callers:** `TokenlessRuntime::pre_tool` has been removed. Short-lived processes keep `dispatch_with_store`; long-running hosts run `tokenless compress` instead, because RTK expects one process per command ([#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)).
- The Python SDK's `pre_tool()` runs the bundled `tokenless compress` instead of `rtk rewrite`. A timeout or child failure now logs one warning and returns the original arguments as passthrough instead of raising `TokenlessError`, so the tool call still runs ([#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)).
- A PreTool rewrite still has 5 seconds. On timeout, the processes RTK started, such as a stalled `git`, now end with it ([#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)).
- Every framework integration runs RTK through the single `tokenless` executable. Claude Code, Qwen Code, Qoder CLI, QwenWork, OpenCode, Cosh-NG, OpenClaw, and Hermes already rewrote through `tokenless compress` and now receive `tokenless rtk` commands. The Codex PreToolUse hook, which ran `rtk rewrite` directly, now rewrites through `tokenless compress` as well, and QwenPaw and AgentScope do so through the Python SDK. Claude Code and Qwen Code detection and QwenWork installation no longer require `rtk`. Hermes treats `tokenless rtk` wrappers as RTK-owned output and no longer recognizes bare `rtk` wrappers. DeepSeek Harness only compresses tool results and is unaffected ([#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)).
- Building from source, including the curl installer's source-build path, needs Rust 1.91 or later plus `git` and `patch` to fetch and patch the pinned RTK source. An existing `third_party/rtk` checkout made from other patches is rejected; run `just clean-rtk` once to recreate it ([#9279](https://github.com/agentic-os-org/ANOLISA/pull/9279), [#9281](https://github.com/agentic-os-org/ANOLISA/pull/9281), [#9324](https://github.com/agentic-os-org/ANOLISA/pull/9324)).
- ANOLISA raw packages require ANOLISA 0.3.21 or later, which provides the Tokenless discovery registry ([#9351](https://github.com/agentic-os-org/ANOLISA/pull/9351)).

### Fixed

- HTML rendering handles long backtick runs in code blocks without rescanning them for each possible fence length, which could exhaust the PostTool time budget. Rendered content and recovery are unchanged ([#9396](https://github.com/agentic-os-org/ANOLISA/pull/9396)).
- PreTool and PostTool recognize QwenWork's qualified workspace Shell name `mcp__qw-builtin__mcp__workspace__bash`, so its plain-text results reach the existing compression path, including TOON for JSON bodies ([#9459](https://github.com/agentic-os-org/ANOLISA/pull/9459)).

## [0.9.2] - 2026-11-05

### Changed

- Choose the CLI and framework integrations separately using the core and plugins RPMs.
- Use the selected installation paths for adapter registration and removal.

## [0.9.1] - 2026-10-29

### Fixed

- Qoder retains the native Bash result envelope when compressing stdout, preserving exit status and telemetry fields without serializing them into the model's text. Other result shapes keep their existing replacement behavior ([#9226](https://github.com/agentic-os-org/ANOLISA/pull/9226)).
- Recognized `head` and `tail` commands, including supported wrappers and compound commands containing them, now execute natively so the requested line window is preserved. Explicit RTK calls and custom RTK wrapper prefixes retain their existing behavior ([#9226](https://github.com/agentic-os-org/ANOLISA/pull/9226)).
- QwenWork workspace hooks now use the system user's `~/.tokenless` directory by default and honor an absolute `TOKENLESS_DATA_DIR`, keeping state in one location across working-directory changes. Existing workspace history is not migrated automatically. Install and detect commands report the resolved directory and explain that Shell sandbox permissions can prevent RTK statistics and execution receipts from being saved ([#9215](https://github.com/agentic-os-org/ANOLISA/pull/9215)).
- Verbose unittest and Django test logs now compress repeated successful test records while preserving summaries, nonpassing outcomes, tracebacks, and database setup output. The original remains retrievable; multiline descriptions and unknown output are retained ([#9083](https://github.com/agentic-os-org/ANOLISA/pull/9083)).
- HTML tables with `rowspan="0"` now keep cells under the correct column headers through the end of each row group. Original-page retrieval remains byte-exact ([#9012](https://github.com/agentic-os-org/ANOLISA/pull/9012)).
- Windows builds now stage the current Tokenless and RTK executables from Cargo's resolved target directories, avoiding missing or stale artifacts when environment or configuration settings redirect build output ([#9018](https://github.com/agentic-os-org/ANOLISA/pull/9018)).

## [0.9.0] - 2026-10-25

### Added

- Windows x64 support includes a native CLI, bundled RTK, npm launchers, a Python ABI3 wheel, and the QwenWork adapter for local sessions. Release builds produce Windows ZIP and wheel assets; npm installation awaits separate registry publication. Windows ARM and QwenWork VM sessions remain unsupported ([#8853](https://github.com/agentic-os-org/ANOLISA/pull/8853), [#9011](https://github.com/agentic-os-org/ANOLISA/pull/9011), [#9015](https://github.com/agentic-os-org/ANOLISA/pull/9015)).
- Intel Mac (macOS x86_64) is now a release build target for raw archives, npm binaries, and Python wheels. npm installation awaits separate registry publication ([#8770](https://github.com/agentic-os-org/ANOLISA/pull/8770)).

### Changed

- **Breaking for Rust callers:** Remove `drop_nulls` and `drop_empty_fields` from `JsonCompressionConfig` initializers and `preserve_top_level_shape` from `JsonCompressionContext` initializers. Complete JSON candidates now retain every field and empty value, including array positions; some inputs save fewer tokens or pass through. Explicit truncation and record reduction retain their recovery policies, and CLI arguments are unchanged ([#8814](https://github.com/agentic-os-org/ANOLISA/pull/8814)).
- TOON encoding uses spec v4.4 to compact nested record arrays and objects keyed by ID. Upgrade decoders from `toon-format` 0.5.0 to 0.7.0 before consuming the new nested and keyed headers. Previously saved malformed empty-object-array documents still require their original JSON; the codec update does not repair them ([#7752](https://github.com/agentic-os-org/ANOLISA/pull/7752)).

### Fixed

- JSON compression and Stash recovery retain source numeric literals without precision loss. TOON candidates must preserve the retained values and numeric types; otherwise compression keeps exact JSON, and direct `compress-toon` returns the original input byte for byte ([#7784](https://github.com/agentic-os-org/ANOLISA/pull/7784), [#7752](https://github.com/agentic-os-org/ANOLISA/pull/7752)).
- PostTool compression can resume when all tracked RTK invocations report byte-identical output and the executed command matches. Changed output or missing, stale, or mismatched evidence retains the RTK bypass; adapters without recovery remain limited to lossless candidates ([#8901](https://github.com/agentic-os-org/ANOLISA/pull/8901)).
- `compress-response` and `compress-schema` now emit payloads byte for byte without appending a newline. Active-mode statistics match those emitted bytes; dry-run still emits the original input while recording predicted savings ([#7789](https://github.com/agentic-os-org/ANOLISA/pull/7789)).
- Advisory messages no longer turn successful compression, passthrough, or statistics operations into panics when stderr is unwritable ([#7796](https://github.com/agentic-os-org/ANOLISA/pull/7796), [#7752](https://github.com/agentic-os-org/ANOLISA/pull/7752)).
- Codex adapter install and uninstall commands now preview the actual lifecycle branches under `ANOLISA_DRY_RUN=1` without modifying files or registrations. Missing binaries and source trees fail before previewing steps the real installation cannot reach ([#7723](https://github.com/agentic-os-org/ANOLISA/pull/7723)).

## [0.8.8] - 2026-10-21

### Added

- An opt-in, Bearer-authenticated statistics service now exposes read-only records with session and tool filters, pagination, and optional content for integrations such as AgentSight. Remote listeners need a private network or TLS proxy ([#7303](https://github.com/agentic-os-org/ANOLISA/pull/7303)).
- Native `find` path lists can share repeated directory prefixes in a reversible view while preserving every path and line ending. Ambiguous or unprofitable output passes through unchanged ([#7953](https://github.com/agentic-os-org/ANOLISA/pull/7953)).
- QwenWorkCN 1.3.2 workspace Shell calls can use Tokenless after the macOS plugin is loaded in a new conversation. Native Bash remains supported; Linux VM execution is unsupported ([#8725](https://github.com/agentic-os-org/ANOLISA/pull/8725)).

### Changed

- CSV and TSV compression now preserves every row and cell instead of sampling rows, and no longer writes Stash entries for tables. Some outputs save fewer tokens; previously stored reduced views remain retrievable ([#8584](https://github.com/agentic-os-org/ANOLISA/pull/8584)).

### Fixed

- CLI commands no longer panic when stdout or stderr cannot be written. A closed output pipe exits successfully after completed work, other output failures report failure, and an undelivered statistics-clear prompt cannot confirm deletion ([#7777](https://github.com/agentic-os-org/ANOLISA/pull/7777), [#7773](https://github.com/agentic-os-org/ANOLISA/pull/7773)).
- Qoder, Claude Code, and QwenWork installers and uninstallers now preview their actions under `ANOLISA_DRY_RUN=1` without changing registrations or files. OpenCode's preview also names conditional plugin-directory creation ([#7715](https://github.com/agentic-os-org/ANOLISA/pull/7715), [#7731](https://github.com/agentic-os-org/ANOLISA/pull/7731), [#7747](https://github.com/agentic-os-org/ANOLISA/pull/7747), [#7750](https://github.com/agentic-os-org/ANOLISA/pull/7750)).
- Qoder unwraps shorter shell results before compression. QwenPaw preserves the entire response if any PostTool block fails and honors an absolute `TOKENLESS_DATA_DIR` ([#8290](https://github.com/agentic-os-org/ANOLISA/pull/8290)).
- QwenPaw rejects a runtime wheel whose SDK constructors lack required keyword arguments before the plugin reaches a tool call ([#7744](https://github.com/agentic-os-org/ANOLISA/pull/7744)).
- Hosts that replace tool responses directly now pass all raw response fields to Core instead of losing fields during Cosh wrapper extraction ([#7633](https://github.com/agentic-os-org/ANOLISA/pull/7633)).
- The Codex adapter now recognizes its qualified plugin identity and passes through PreToolUse events whose decoded `tool_input` is not an object ([#7565](https://github.com/agentic-os-org/ANOLISA/pull/7565), [#6984](https://github.com/agentic-os-org/ANOLISA/pull/6984)).
- Pipeline workers now return an error for invalid request variants and continue serving later requests ([#7569](https://github.com/agentic-os-org/ANOLISA/pull/7569)).
- Git diff and HTML compression retain the original tool result and report Stash write failures consistently instead of failing the whole PostTool call as a pipeline error ([#6619](https://github.com/agentic-os-org/ANOLISA/pull/6619)).
- `stats show` distinguishes empty or unstored after-content from a result that was not compressed ([#7809](https://github.com/agentic-os-org/ANOLISA/pull/7809)).
- QwenPaw prerelease wheel URLs now use installable PEP 440 filenames while keeping the release tag's original spelling ([#7662](https://github.com/agentic-os-org/ANOLISA/pull/7662)).

## [0.8.7] - 2026-10-15

### Fixed

- JSON responses containing numbers that cannot retain their exact value during parsing now pass through unchanged. TOON conversion is used only when decoding preserves the same values and types, preventing silent numeric precision loss ([#7069](https://github.com/agentic-os-org/ANOLISA/pull/7069)).
- OpenCode schema compression now preserves executable parameter validators and modifies only the model-facing JSON schema. Older hosts exposing only a runtime codec skip schema compression ([#7048](https://github.com/agentic-os-org/ANOLISA/pull/7048)).
- Qwen Code and OpenCode uninstall scripts now honor `ANOLISA_DRY_RUN=1`, previewing removals without deleting plugin registrations or changing enablement settings ([#7348](https://github.com/agentic-os-org/ANOLISA/pull/7348)).
- Compression and retrieval now warn when the statistics database cannot be opened while continuing to return their normal output. Missed statistics are not retried or replayed ([#7395](https://github.com/agentic-os-org/ANOLISA/pull/7395)).
- Selective-Claw now aligns archived summaries with the current conversation window's recall IDs. Partial or rewritten turns no longer overwrite unrelated archived summaries ([#7042](https://github.com/agentic-os-org/ANOLISA/pull/7042)).
- Release validation now accepts normalized Python prerelease wheel filenames while checking the original release-tag spelling separately, and rejects filenames that pip cannot install ([#5271](https://github.com/agentic-os-org/ANOLISA/pull/5271)).

## [0.8.6] - 2026-10-14

### Added

- Add a QwenWorkCN local-mode adapter with command rewriting, response compression, and explicit desktop plugin sideloading. The adapter ships in raw, npm, and RPM packages; security-workspace/VM sessions are not supported ([#7257](https://github.com/agentic-os-org/ANOLISA/pull/7257)).

### Changed

- **Breaking:** The OpenClaw adapter now requires OpenClaw 2026.6.6 or newer and applies lossless compression to supported live tool results before the same-turn model request. Results are no longer compressed a second time during persistence. Legacy hosts such as 2026.8.2 may truncate text before middleware runs; Tokenless cannot restore that missing content, and builds containing upstream fix `2f620b970a04` are recommended ([#7124](https://github.com/agentic-os-org/ANOLISA/pull/7124)).

### Fixed

- Quiet, print-only `sed` commands using long options, combined flags, or multiple expressions now preserve HTML source correctly. Commands that modify content or read scripts from files no longer qualify as plain file reads ([#4963](https://github.com/agentic-os-org/ANOLISA/pull/4963)).
- HTML inline code containing consecutive backticks now receives a long enough Markdown delimiter to preserve the code span ([#6393](https://github.com/agentic-os-org/ANOLISA/pull/6393)).
- On macOS, RTK command rewriting no longer rejects an otherwise successful result when cleanup encounters a process group containing only its exited leader ([#7257](https://github.com/agentic-os-org/ANOLISA/pull/7257)).
- Shared and Codex stdin hooks now ignore JSON payloads that are not objects, and Codex response diagnostics ignore invalid payload shapes, avoiding tracebacks on unsupported input ([#6691](https://github.com/agentic-os-org/ANOLISA/pull/6691), [#6663](https://github.com/agentic-os-org/ANOLISA/pull/6663)).
- AgentScope 2.x and QwenPaw now pass malformed tool arguments through to the host instead of aborting the whole Agent reply; response processing remains lossless for those calls ([#5288](https://github.com/agentic-os-org/ANOLISA/pull/5288), [#5299](https://github.com/agentic-os-org/ANOLISA/pull/5299)).
- Stats and Stash library warnings no longer interrupt successful compression, statistics reads, or retrieval when stderr is unwritable ([#6911](https://github.com/agentic-os-org/ANOLISA/pull/6911)).
- Selective-Claw returns each requested turn only once and preserves first-request order, avoiding duplicated recall output and token usage ([#4859](https://github.com/agentic-os-org/ANOLISA/pull/4859)).
- Selective-Claw history reconciliation now distinguishes tool results by call ID, tool identity, and error state, retaining distinct results even when their text is identical ([#7040](https://github.com/agentic-os-org/ANOLISA/pull/7040)).

## [0.8.5] - 2026-10-11

### Added

- Expired SQLite Stash payloads are now reclaimed during successful writes, so compression-only workloads no longer require retrieval to clean up old payloads. This does not immediately shrink the database file or securely erase deleted data ([#3565](https://github.com/agentic-os-org/ANOLISA/pull/3565)).

### Changed

- Complete HTML page rendering is now enabled by default in the CLI, Runtime, and Python SDK. Disable it with `TOKENLESS_HTML_EXTRACTION_ENABLED=0` or SDK `html_extraction_enabled=False`; an empty environment value keeps the default. Git diff cropping remains opt-in ([#3473](https://github.com/agentic-os-org/ANOLISA/pull/3473)).

### Fixed

- Plain shell file reads such as `cat page.html` now keep HTML source verbatim across adapters that supply the command, including OpenClaw, DSH, QwenPaw, and AgentScope. JSON, tables, and other supported file data can still compress ([#3481](https://github.com/agentic-os-org/ANOLISA/pull/3481)).
- A single leading byte-order mark no longer prevents HTML, JSON, tables, or stack traces from reaching their matching content handlers; recoverable transformations retain the original bytes ([#3486](https://github.com/agentic-os-org/ANOLISA/pull/3486), [#4888](https://github.com/agentic-os-org/ANOLISA/pull/4888)).
- Bracketed tool output that is not one valid JSON document, including concatenated documents and NDJSON, now passes through unchanged instead of failing the PostTool call ([#4159](https://github.com/agentic-os-org/ANOLISA/pull/4159)).
- Build/test commands wrapped in `env -i` or `env -u`, or using a Cargo `+toolchain`, retain their native output for build-log compression instead of being handed to RTK ([#4270](https://github.com/agentic-os-org/ANOLISA/pull/4270)).
- RTK rewriting now enforces its deadline even when descendants keep stdout open after the parent exits, and cleans up the owned process group ([#3552](https://github.com/agentic-os-org/ANOLISA/pull/3552)).
- Concurrent hooks can initialize or migrate the stats database without racing to add the same columns; failed migrations roll back together ([#3607](https://github.com/agentic-os-org/ANOLISA/pull/3607)).
- Stats history and session-diff reports now order records by their actual timestamp, including mixed UTC offsets and sub-millisecond differences, so newest-record limits and compression chains remain correct ([#3848](https://github.com/agentic-os-org/ANOLISA/pull/3848)).
- Failed stats and retrieval-event writes now emit a `[tokenless-stats]` warning while compression and retrieval continue, including when stderr itself is unwritable ([#3587](https://github.com/agentic-os-org/ANOLISA/pull/3587)).
- Clean AgentScope 1.x installations now include the `greenlet` dependency required by newer SQLAlchemy versions. Positional application postprocessors are also chained correctly before Tokenless processing ([#3496](https://github.com/agentic-os-org/ANOLISA/pull/3496), [#3706](https://github.com/agentic-os-org/ANOLISA/pull/3706)).
- Hermes preserves the full error envelope for failed or stopped shell calls, retaining diagnostics that may exist outside the output field ([#3815](https://github.com/agentic-os-org/ANOLISA/pull/3815)).
- OpenCode forwards nonzero Bash exit codes for diagnosis, cleans up timed-out hooks and their descendants, and enforces the 1 MiB hook-output limit in UTF-8 bytes. Oversized hook responses leave the original tool output intact ([#4398](https://github.com/agentic-os-org/ANOLISA/pull/4398), [#3818](https://github.com/agentic-os-org/ANOLISA/pull/3818), [#4757](https://github.com/agentic-os-org/ANOLISA/pull/4757)).
- OpenCode host edits to a returned tool schema no longer affect the cached schema used by later calls ([#4731](https://github.com/agentic-os-org/ANOLISA/pull/4731)).
- Qwen Code adapter installation with `--dry-run` no longer invokes the host CLI, stamps manifests, or changes the active extension link ([#4397](https://github.com/agentic-os-org/ANOLISA/pull/4397)).
- `npm rebuild` can now replace dangling `tokenless` and `rtk` launcher symlinks and complete repeated runs ([#4711](https://github.com/agentic-os-org/ANOLISA/pull/4711)).
- OpenClaw binary discovery now skips same-named directories in `PATH`, allowing a later executable or executable symlink to be found ([#4855](https://github.com/agentic-os-org/ANOLISA/pull/4855)).
- Selective-Claw turn recall now combines live and archived turns in request order and stays bound to the host session, preventing interleaved conversations from redirecting `expand_turn` ([#4670](https://github.com/agentic-os-org/ANOLISA/pull/4670), [#4782](https://github.com/agentic-os-org/ANOLISA/pull/4782)).
- Selective-Claw keeps leading system or implicit turns distinct from later user turns and migrates older archives to matching ordinal turn IDs ([#4673](https://github.com/agentic-os-org/ANOLISA/pull/4673), [#4693](https://github.com/agentic-os-org/ANOLISA/pull/4693)).
- Selective-Claw makes existing archive messages searchable when first creating its full-text index ([#4689](https://github.com/agentic-os-org/ANOLISA/pull/4689)).
- Repeated Selective-Claw lifecycle calls no longer duplicate replacement conversation history, including after an engine restart ([#4700](https://github.com/agentic-os-org/ANOLISA/pull/4700)).
- Selective-Claw restores structured host messages from the archive, preserving tool identities, content blocks, role aliases, and metadata when assembling stored context ([#4699](https://github.com/agentic-os-org/ANOLISA/pull/4699)).
- Selective-Claw persists summaries for turns without a user message and includes summaries and fallback previews in context token estimates ([#4698](https://github.com/agentic-os-org/ANOLISA/pull/4698), [#4662](https://github.com/agentic-os-org/ANOLISA/pull/4662)).
- Selective-Claw now honors OpenClaw `pluginConfig` options and expands `~/` archive paths, including the disabled registration setting ([#4822](https://github.com/agentic-os-org/ANOLISA/pull/4822)).

## [0.8.4] - 2026-09-22

### Added

- Add a standalone installer and an `install-tokenless` OS Skill entry point alongside npm installation. The installer chooses npm or a Linux-only source build before installation starts, records owned paths for uninstall, and restores the previous installation if replacement fails. Source builds install only the CLI; npm also provides RTK and adapters ([#2322](https://github.com/alibaba/anolisa/pull/2322)).

### Changed

- npm installation now requires Node.js 16.7 or newer and preserves shared adapter resources owned by another installation. Users can explicitly replace them with `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1`; otherwise, the installer reports the bundled adapter location ([#2322](https://github.com/alibaba/anolisa/pull/2322)).
- Standalone uninstall removes only resources still owned by its install receipt, preserves runtime data unless `--purge` is requested, and retains adapter resources when framework deregistration cannot be verified. Codex plugins listed as `not installed` are recognized as successfully removed, so repeated uninstall can complete ([#2322](https://github.com/alibaba/anolisa/pull/2322), [#3412](https://github.com/alibaba/anolisa/pull/3412)).

### Fixed

- HTML extraction now keeps command output after the page's `</html>` end tag, such as build logs and HTTP status codes, after the rendered page instead of losing it. Text that imitates the page wrapper is escaped, and original recovery remains available ([#3386](https://github.com/alibaba/anolisa/pull/3386)).
- HTML extraction no longer rejects shallow pages containing many self-closing SVG elements as excessively nested. Depth limits now follow the parsed page, and malformed markup or wide tables no longer trigger repeated scans that can delay tool results ([#3396](https://github.com/alibaba/anolisa/pull/3396)).

## [0.8.3] - 2026-09-20

### Added

- Git diff context cropping can now retain all changed lines and file metadata while reducing surrounding context, with the received original available through recovery. Enable it with `TOKENLESS_DIFF_COMPRESSION_ENABLED=1` or SDK `diff_compression_enabled=True`; it is disabled by default and requires text replacement and recovery support ([#3299](https://github.com/alibaba/anolisa/pull/3299)).
- Complete HTML pages from command or API results can now be rendered as Markdown with original recovery and counts of removed page elements. Enable it with `TOKENLESS_HTML_EXTRACTION_ENABLED=1` or SDK `html_extraction_enabled=True`; it is disabled by default, requires text replacement and recovery support, and preserves file reads, including HTML printed by shell file-reading commands ([#3306](https://github.com/alibaba/anolisa/pull/3306)).

### Changed

- npm installation now automatically enables the Claude Code adapter when the Claude CLI is available, and prints retry instructions when registration cannot finish ([#2193](https://github.com/alibaba/anolisa/pull/2193)).
- QwenPaw installation now checks the matching SDK wheel before handing over the plugin bundle and reports a confirmed missing asset with its version and URL. Offline or mirrored installations can skip the probe with `ANOLISA_SKIP_WHEEL_PREFLIGHT=1` ([#3289](https://github.com/alibaba/anolisa/pull/3289)).

### Fixed

- Claude Code detection now retries a staged plugin within a bounded settling window with backoff, reducing false “not installed” results while the host registry catches up ([#3272](https://github.com/alibaba/anolisa/pull/3272)).
- Raw packages now declare and include the OpenCode adapter and adapter manifest, enabling ANOLISA to discover and manage the bundled plugin. Restart OpenCode after enabling or disabling it ([#3324](https://github.com/alibaba/anolisa/pull/3324), [#3346](https://github.com/alibaba/anolisa/pull/3346)).

## [0.8.2] - 2026-09-15

### Added

- Supported search listings, including Claude Code native `Grep` results without context lines, now share consecutive file paths while retaining every received match, line number, and line ending. This lossless optimization is enabled by default and requires a text replacement slot; disable it with `TOKENLESS_SEARCH_PATH_SHARING_ENABLED=0` or SDK `search_path_sharing_enabled=False` ([#3173](https://github.com/alibaba/anolisa/pull/3173)).

### Changed

- Bundled RTK is upgraded to 0.49.0, with conservative pipeline rewriting and unchanged `sudo` commands. Direct `rtk grep` users must use `--max-len` and `--max` for RTK display limits: `-l` and `-m` now retain native grep meanings, and file-type filtering moves to `rtk rg -t` ([#3273](https://github.com/alibaba/anolisa/pull/3273)).
- Supported RTK filters now provide `rtk recall HASH` hints for retained failure or truncated output. Recovery storage is scoped to the host OS user, with limits and expiry; sessions sharing that user can access the same store. RTK recall and Tokenless Stash retrieval remain separate ([#3273](https://github.com/alibaba/anolisa/pull/3273)).

### Fixed

- Cosh-NG and copilot-shell now correctly attribute failures carried inside JSON-encoded shell results under Protocol v2, preserving the original failed output and sending error details for diagnosis ([#2238](https://github.com/alibaba/anolisa/pull/2238)).
- Bundled RTK preserves pytest startup and fallback diagnostics, including when recovery storage is disabled, and keeps the no-tests summary alongside stderr ([#3273](https://github.com/alibaba/anolisa/pull/3273)).

## [0.8.1] - 2026-09-09

### Added

- CSV/TSV tool output can now preserve all cells through quoting and line-ending compaction, or reduce larger tables to boundary rows, diagnostic rows, and a representative sample when recovery is available. Reduced views identify omitted rows and provide byte-exact original retrieval; complete enumeration or calculations require the original table. File reads and hosts without a text replacement slot pass through unchanged ([#3089](https://github.com/alibaba/anolisa/pull/3089)).
- SLS records can now carry `tokenless.trace_id` and `tokenless.span_id` from `TOKENLESS_TRACEPARENT` or `TRACEPARENT`, so observability backends can correlate token savings with a host trace. The launching host or adapter must inject the context; without a usable value, records remain uncorrelated, and local `stats.db` data is unchanged ([#3094](https://github.com/alibaba/anolisa/pull/3094)).

### Fixed

- Claude Code detection now briefly re-lists a staged plugin missing from the first successful registry scan, avoiding false “not installed” results immediately after installation ([#3085](https://github.com/alibaba/anolisa/pull/3085)).
- Hermes now skips trusted shared hook modules whose APIs or call signatures are incompatible with the adapter, tries later compatible candidates, and reports rejected candidates when none work. This prevents stale installations or cached modules from breaking lifecycle hooks ([#2249](https://github.com/alibaba/anolisa/pull/2249)).
- OpenClaw installation now accepts declared capabilities when the host supports that option and sends the unsafe-install flag only when the host advertises it as effective. Hosts marking it as a no-op receive no bypass flag, and rejected installs point operators to `security.installPolicy` ([#3126](https://github.com/alibaba/anolisa/pull/3126), [#3152](https://github.com/alibaba/anolisa/pull/3152)).

## [0.8.0] - 2026-09-06

### Added

- Large JSON record arrays can now retain representative records, errors, unusual shapes, and numeric outliers under a 32-record base budget, with the complete collection available through Stash. Compact JSON and TOON candidates that save at least 15% take priority over record reduction ([#3047](https://github.com/alibaba/anolisa/pull/3047)).
- Recognized Cargo, pytest, npm/Jest, Go, Make/C, and generic build/test logs can now drop repeated routine progress while preserving diagnostics, summaries, phases, and stack traces. Supported build/test commands keep their native output for this compression, and omitted intervals remain retrievable when recovery is available ([#3067](https://github.com/alibaba/anolisa/pull/3067)).
- Cosh-NG, Claude Code, Qoder CLI, OpenCode, Hermes, and DeepSeek Harness can now recover omitted content through their existing shell tools. Successful standalone `tokenless retrieve HASH` results bypass further compression; recovery requires a reachable CLI and a host that can replace the current tool result, including Claude Code 2.1.121 or newer ([#3052](https://github.com/alibaba/anolisa/pull/3052)).
- A QwenPaw plugin now provides in-process schema compression, RTK command rewriting, response/TOON compression, and a static `tokenless_retrieve` tool. Installation selects the matching SDK wheel, and tools outside the supported built-in table pass through unchanged ([#3075](https://github.com/alibaba/anolisa/pull/3075)).

### Changed

- **Breaking:** `tokenless compress` now accepts only Protocol v2 `before_model`, `pre_tool`, `post_tool`, and `retrieve` requests; Protocol v1 and `tokenless mcp serve` have been removed. Core, adapters, and custom callers must upgrade together, including the required explicit recovery capability ([#2978](https://github.com/alibaba/anolisa/pull/2978), [#3068](https://github.com/alibaba/anolisa/pull/3068)).
- **Breaking:** Rust callers now use the Runtime lifecycle methods in place of `TokenlessRuntime::compress`. Direct response-compression callers must migrate from the removed `tokenless-pipeline` crate and `tokenless_schema::ResponseCompressor` to the Runtime or `tokenless-compressors` APIs ([#2974](https://github.com/alibaba/anolisa/pull/2974), [#2978](https://github.com/alibaba/anolisa/pull/2978)).
- **Breaking:** The Python SDK now uses typed lifecycle requests with `before_model`, `pre_tool`, `post_tool`, and `retrieve`; the old `ModelRequest`, `ToolCall`, `ToolResult`, and `ToolResponseCompressor` APIs have been removed. AgentScope integrations require `ToolContract` metadata for custom tools and expose one static retrieval tool ([#2986](https://github.com/alibaba/anolisa/pull/2986), [#3029](https://github.com/alibaba/anolisa/pull/3029)).
- Recovery instructions now name the available shell command or configured static tool and use a bare hash, so agents can choose the correct recovery action. Historical `<<tokenless:HASH>>` markers remain readable; custom `retrieve_tool_name` settings must satisfy the tool-name rules ([#3068](https://github.com/alibaba/anolisa/pull/3068)).
- Lifecycle schema compression now requires an authorized static recovery tool and an available Stash. Common BeforeModel hooks without that capability preserve the original schemas ([#2978](https://github.com/alibaba/anolisa/pull/2978), [#2995](https://github.com/alibaba/anolisa/pull/2995), [#3029](https://github.com/alibaba/anolisa/pull/3029)).
- Lifecycle compression now preserves declared file contents and results already optimized by RTK. Common hooks carry per-call optimization state, and hooks without a stable tool-call ID leave command arguments unchanged ([#2974](https://github.com/alibaba/anolisa/pull/2974), [#2978](https://github.com/alibaba/anolisa/pull/2978), [#2995](https://github.com/alibaba/anolisa/pull/2995)).
- **Breaking:** OpenClaw now uses `post_tool_enabled` for PostTool optimization; its former response, TOON, skip-tool, and shell-tool policy settings have been removed. DeepSeek Harness also uses the shared compression policy instead of adapter-specific thresholds and tool lists. OpenClaw remains limited to lossless transcript updates without same-turn replacement or retrieval ([#3009](https://github.com/alibaba/anolisa/pull/3009), [#3036](https://github.com/alibaba/anolisa/pull/3036)).
- Hermes now delegates PreTool rewriting and PostTool result handling to Core, using the shared response and TOON policy instead of adapter-local decisions; older Hermes releases retain block-and-suggest command rewriting ([#3018](https://github.com/alibaba/anolisa/pull/3018)).
- Compression statistics now expose `content_origin`, `applied_operations`, and `recoverability` in place of `seam` and `compressor_chain`; authorized retrieval events also carry agent, session, and tool-call attribution ([#2978](https://github.com/alibaba/anolisa/pull/2978)).

### Fixed

- OpenClaw now reads plugin-local configuration, so explicit enable and disable settings take effect even when global configuration contains conflicting values ([#3009](https://github.com/alibaba/anolisa/pull/3009)).
- npm packages now include executable shared hook dispatchers as regular files, so installed plugins can invoke Tokenless even though `npm pack` omits source symlinks ([#3068](https://github.com/alibaba/anolisa/pull/3068)).

## [0.7.14] - 2026-08-26

### Added

- The protocol-v1 `tokenless compress` command and `TokenlessRuntime::compress` now provide one entry point for schema, response, and TOON compression, so adapters make at most one subprocess call, apply one final size decision, and record only the winning operation ([#2844](https://github.com/alibaba/anolisa/pull/2844)).
- `tokenless stats summary` now excludes dry-run rows from active totals while reporting their count, and adds gross savings, retrieved tokens, net savings, Retrieve hit/miss/error counts, and unrecoverable truncation attribution; JSON output uses schema version 1.1, and the Python `TokenlessStats` API exposes the same typed fields ([#2885](https://github.com/alibaba/anolisa/pull/2885)).

### Changed

- Truncation markers now include a directly runnable `tokenless retrieve` command, retrievals through the CLI, MCP, and embedded Runtime contribute to attribution, and MCP retrieval accepts uppercase hashes like the CLI ([#2885](https://github.com/alibaba/anolisa/pull/2885)).

### Fixed

- The Codex integration no longer appends a second compressed copy after Tool use; it keeps environment diagnostics and RTK source reduction without increasing the Model-visible Prompt ([#2866](https://github.com/alibaba/anolisa/pull/2866)).
- `tokenless compress-toon` and the Runtime/Python SDK now consistently leave valid payloads shorter than 500 characters unchanged, while `--min-toon-chars 0` can force encoding; malformed JSON still fails, and CLI output preserves the input's exact trailing-newline form ([#2869](https://github.com/alibaba/anolisa/pull/2869)).

## [0.7.13] - 2026-08-25

### Added

- Rust callers can now use the `tokenless-protocol` and `tokenless-pipeline` crates for versioned compression requests and responses, bounded content detection, registry routing, staged execution, and fail-open arbitration ([#2783](https://github.com/alibaba/anolisa/pull/2783), [#2788](https://github.com/alibaba/anolisa/pull/2788), [#2799](https://github.com/alibaba/anolisa/pull/2799)).

### Changed

- The CLI `compress-response` command, `TokenlessRuntime::compress_response`, and the Python binding now route record-shaped JSON through the shared pipeline; scalar JSON roots pass through unchanged, while timeouts and rejected candidates return the original content and roll back their Stash writes ([#2816](https://github.com/alibaba/anolisa/pull/2816)).
- Runtime and Python `disposition` values now use the protocol's snake_case forms such as `dry_run` and `no_savings`, and may report `passthrough`, `timeout`, or `error`; cleanup-only savings can now apply under `require_reversible` without a Stash when no truncation occurred ([#2816](https://github.com/alibaba/anolisa/pull/2816)).

## [0.7.12] - 2026-08-22

### Changed

- Response compression now keeps a configurable tail window after the retained array head (8 items by default, controlled by `--array-tail-preserve` and the Runtime API), so final statuses and error details remain inline while Stash stores only the omitted middle segment ([#2433](https://github.com/alibaba/anolisa/pull/2433)).
- The `BeforeModel` schema hook now warns once per session when a payload is malformed or carries no tool declarations, making a skipped hook distinguishable from a successful run that produced no savings; explicitly empty tool arrays still pass through silently ([#2606](https://github.com/alibaba/anolisa/pull/2606)).
- L2 benchmark JSON, Markdown, and semantic-gate findings now identify the missing ground-truth items behind retention failures instead of reporting counts alone ([#2433](https://github.com/alibaba/anolisa/pull/2433)).

### Fixed

- `tokenless stats enable` and `stats disable` now persist only the Stats toggle from the on-disk configuration, so temporary compression and SLS environment overrides are not copied into `config.json` ([#2592](https://github.com/alibaba/anolisa/pull/2592)).
- `tokenless stats summary --compare` now fails when either Session has no records, and `--limit 0` is rejected, preventing typos or empty samples from appearing as successful 0% comparisons ([#2674](https://github.com/alibaba/anolisa/pull/2674)).
- Schema compression now handles complete request objects with a top-level `tools` array, compressing Function Calling entries while preserving non-function tools and fields outside the array ([#2758](https://github.com/alibaba/anolisa/pull/2758)).
- Lossy array truncation markers now survive TOON round trips intact, and extremely large tail-preservation values keep the full array instead of overflowing ([#2433](https://github.com/alibaba/anolisa/pull/2433)).

## [0.7.11] - 2026-08-20

### Fixed

- `tokenless compress-toon` now scores TOON savings with the same CJK-aware character estimator as `stats summary` and the Python/SDK path, so dry-run stderr predicted counts match recorded `before_tokens`/`after_tokens`. JSON parse, oversized input, and TOON encode failures still exit 2 ([#2681](https://github.com/alibaba/anolisa/pull/2681)).

## [0.7.10] - 2026-08-19

### Added

- Gemini-native `functionDeclarations` tool schemas are now compressed in `BeforeModel` integrations such as copilot-shell, including declarations that use `parametersJsonSchema`, while preserving unrelated Gemini Tool fields ([#2663](https://github.com/alibaba/anolisa/pull/2663)).
- The `anolisa-tokenless` Python SDK now exposes typed, read-only status, summary, list, show, diff, and comparison queries through `TokenlessStats`, using the same Runtime data directory and returning stored tool content only for explicit show and diff calls ([#2666](https://github.com/alibaba/anolisa/pull/2666)).

### Changed

- Raw, RPM, npm, and source installations no longer build or ship the unused standalone `toon` executable; TOON encoding remains available through `tokenless compress-toon` and `tokenless decompress-toon`, and upgrades remove only Tokenless-owned legacy artifacts ([#2657](https://github.com/alibaba/anolisa/pull/2657)).

### Fixed

- The AgentScope integration wheel now declares `tqdm`, so clean installations using the supported AgentScope 1.x range continue to import with OpenAI 3.3.0 and later without a manual dependency workaround ([#2665](https://github.com/alibaba/anolisa/pull/2665)).

## [0.7.9] - 2026-08-18

### Added

- The `anolisa-tokenless` Python wheel now exposes framework-neutral `before_model`, `before_tool_call`, `after_tool_call`, and `retrieve` lifecycles, with bundled RTK plus native schema and response compression, TOON, marker-authorized retrieval, and per-call attribution ([#2627](https://github.com/alibaba/anolisa/pull/2627)).

### Changed

- AgentScope 1.0.11 through 1.x and AgentScope 2.0.x integrations now attach the same complete SDK contract, adding schema compression, command rewriting, TOON, environment-error guidance, and per-call attribution to the existing response compression and retrieval support ([#2627](https://github.com/alibaba/anolisa/pull/2627)).

### Fixed

- The Cosh-NG extension's RTK rewrite hook now matches the lowercase `shell` tool name directly, so shell commands are rewritten without depending on host-side tool-name aliases ([#2611](https://github.com/alibaba/anolisa/pull/2611)).

## [0.7.8] - 2026-08-18

### Changed

- TOON encoding is now skipped for payloads under 500 characters; below that threshold the token savings are near-zero while the per-event encode cost stays the same ([#2613](https://github.com/alibaba/anolisa/pull/2613)).

### Fixed

- npm platform packages (`@anolisa/tokenless-*`) no longer declare `tokenless`/`rtk`/`toon` bin entries. The name collision with the root package made npm remove every conflicting `.bin` link during install, leaving installs without a usable `tokenless` executable ([#2613](https://github.com/alibaba/anolisa/pull/2613)).

## [0.7.7] - 2026-08-17

### Added

- A source-built `anolisa-tokenless` ABI3 wheel now provides stateful in-process JSON response compression and marker-based Stash retrieval for CPython 3.11+ without spawning the CLI ([#2501](https://github.com/alibaba/anolisa/pull/2501)).
- AgentScope 1.0.11 through 1.x and AgentScope 2.0.x applications can install a separate same-version integration wheel to compress successful final Tool Responses and expose retrieval only for markers visible to the current Agent ([#2507](https://github.com/alibaba/anolisa/pull/2507), [#2528](https://github.com/alibaba/anolisa/pull/2528), [#2553](https://github.com/alibaba/anolisa/pull/2553)).
- DeepSeek Harness profiles can enable a bundled native Plugin that compresses successful single-block JSON Tool Results while preserving environment-error attribution and fail-open behavior ([#2581](https://github.com/alibaba/anolisa/pull/2581)).

### Changed

- Claude Code Adapter detection now retries transient first-run binary and Plugin-registry initialization failures, reducing false not-ready results immediately after provisioning ([#2519](https://github.com/alibaba/anolisa/pull/2519)).
- The Tokenless RPM now provides the virtual `anolisa-component(tokenless)` capability, allowing ANOLISA to resolve the Package when the repository component index is unavailable ([#2576](https://github.com/alibaba/anolisa/pull/2576)).

### Fixed

- Cosh-NG extension execution now treats the hard-disabled Tool Ready Hook's empty result as a successful no-op instead of failing closed ([#2506](https://github.com/alibaba/anolisa/pull/2506)).
- No-savings response compression now removes only Stash rows created by the discarded candidate, avoiding orphaned rows without deleting entries refreshed by another process ([#2480](https://github.com/alibaba/anolisa/pull/2480)).

## [0.7.6] - 2026-08-13

### Changed

- `TOKENLESS_DATA_DIR` now accepts absolute non-root directories outside the real user home, while invalid explicit directories disable SQLite state instead of silently falling back to home ([#2434](https://github.com/alibaba/anolisa/pull/2434)).
- Tool Ready pre-call checks, repairs, and blocking are now hard-disabled across adapters so incorrect readiness results cannot block valid work; post-tool failure attribution and other Tokenless features remain active ([#2487](https://github.com/alibaba/anolisa/pull/2487)).

### Fixed

- Direct JSON Schema descriptions are now stashed once, so one retrieval returns the original content without a nested marker ([#2399](https://github.com/alibaba/anolisa/pull/2399)).
- Dry-run compression settings from `config.json` now remain effective when statistics and SLS toggles are set through environment variables ([#2380](https://github.com/alibaba/anolisa/pull/2380)).
- `tokenless retrieve` now writes stored payloads byte-for-byte without appending a trailing newline ([#2396](https://github.com/alibaba/anolisa/pull/2396)).
- Stash retrieval now scans past malformed markers to find a later valid key and stays linear on adversarial input ([#2386](https://github.com/alibaba/anolisa/pull/2386)).
- RPM installations now include the shared Codex lifecycle helper required by the adapter install script ([#2425](https://github.com/alibaba/anolisa/pull/2425)).

## [0.7.5] - 2026-08-10

### Added

- OpenCode users can now enable Tokenless through a collision-safe local plugin that shares the existing readiness, rewrite, schema, and response-compression hooks ([1233cfcf](https://github.com/alibaba/anolisa/commit/1233cfcfd863de4bca7819b0a98615c569da2c9a)).

### Changed

- The Qoder adapter now uses native plugin and hook conventions, replacing compressed tool output in place while preserving fail-open behavior ([13817938](https://github.com/alibaba/anolisa/commit/13817938f0a8cf2b8df78d3e59f97302e4fb1947)).

### Fixed

- Rewritten shell commands now use the resolved absolute `rtk` path, so they continue to work in agent environments with a restricted `PATH` ([ae83f7d3](https://github.com/alibaba/anolisa/commit/ae83f7d3ef9c85d5f42e7b1c0fd6884a0ffc4869)).
- Qoder and OpenClaw hooks now preserve agent, session, and tool attribution across rewrite and proxy boundaries ([#2158](https://github.com/alibaba/anolisa/issues/2158), [2f330656](https://github.com/alibaba/anolisa/commit/2f330656fe94fc5936e1ebcaf586d7ebcd7df0d5)).
- Adapter installation now recognizes legacy `/usr/local` layouts, recommends RPM upgrade mode, and removes stale packaged user-manual files during upgrades ([f7ce3878](https://github.com/alibaba/anolisa/commit/f7ce38786cfba318614849a73a7f9acb693ea803), [ec25d516](https://github.com/alibaba/anolisa/commit/ec25d516b8c05ebd8e88a703f57708749c8032ab), [917f151e](https://github.com/alibaba/anolisa/commit/917f151ea4157850b51162668b3e1a441fb04262)).

## [0.7.4] - 2026-07-31

### Added

- Tokenless can now be installed from npm on Linux and macOS x64/arm64, including the `tokenless`, `rtk`, and `toon` binaries plus framework adapters ([#1929](https://github.com/alibaba/anolisa/pull/1929)).
- `tokenless stats diff` now explains estimated savings for records, sessions, and tool uses with text or JSON reports and bounded unified diffs ([#1991](https://github.com/alibaba/anolisa/pull/1991)).
- `TOKENLESS_DATA_DIR` now sets one trusted directory for both statistics and reversible-compression databases while preserving per-database overrides ([#2038](https://github.com/alibaba/anolisa/pull/2038)).

### Fixed

- The Qwencode adapter now declares its delivered `compress-toon` capability, keeping adapter discovery consistent with its compression behavior ([#1945](https://github.com/alibaba/anolisa/pull/1945)).
- Hermes copy installations now resolve shared hook resources from trusted system, XDG, and user data paths with actionable diagnostics when no safe candidate exists ([#2058](https://github.com/alibaba/anolisa/pull/2058)).

## [0.7.3] - 2026-07-28

### Added

- ANOLISA can now install Tokenless on macOS and enable Qwencode as an independent adapter ([#1964](https://github.com/alibaba/anolisa/pull/1964)).

### Changed

- Adapter hooks now discover `tokenless`, `rtk`, and `toon` across user, `/usr/local`, RPM, and legacy installation layouts ([#1957](https://github.com/alibaba/anolisa/pull/1957)).
- Hook launchers now prefer resources from the active installation, preventing mixed versions when multiple Tokenless installations coexist ([#1964](https://github.com/alibaba/anolisa/pull/1964)).

### Fixed

- Tool schema compression now reads the canonical Cosh and Cosh-NG request field, so schemas are compressed instead of silently passing through unchanged ([#1894](https://github.com/alibaba/anolisa/pull/1894)).
- Cosh-NG compression statistics are now attributed to `cosh-ng` when hook environment variables are present ([#1894](https://github.com/alibaba/anolisa/pull/1894)).
- Qoder plugin installation now expands cached hook paths, preventing invalid `/rewrite_hook.py` commands from blocking tool calls; the user manual includes recovery steps for affected upgrades ([#1924](https://github.com/alibaba/anolisa/pull/1924)).
- ANOLISA packages now include the shared hook resources required by Tokenless adapters ([#1964](https://github.com/alibaba/anolisa/pull/1964)).

## [0.7.2] - 2026-07-27

### Added

- Tokenless now compresses Cosh-NG tool responses by replacing the original model-visible content ([#1669](https://github.com/alibaba/anolisa/pull/1669)).
- Tokenless now rewrites supported Cosh-NG shell commands for more compact output ([#1669](https://github.com/alibaba/anolisa/pull/1669)).

### Changed

- Shell environment checks now report only recommended tools referenced by the current command ([#1598](https://github.com/alibaba/anolisa/pull/1598)).
- `tokenless env-check --fix` now installs required dependencies only, leaving optional recommendations untouched ([#1598](https://github.com/alibaba/anolisa/pull/1598)).
- Automatic dependency fixes now fail quickly with actionable authentication, network, or permission messages instead of prompting for sudo ([#1598](https://github.com/alibaba/anolisa/pull/1598)).
- Cosh-NG compression statistics are now recorded under the `cosh-ng` agent ([#1669](https://github.com/alibaba/anolisa/pull/1669)).
- Cosh-NG compression now excludes display-only content from model context ([#1669](https://github.com/alibaba/anolisa/pull/1669)).
- Cosh-NG runs with undetectable versions now keep original tool responses unchanged ([#1669](https://github.com/alibaba/anolisa/pull/1669)).
- Compression now leaves tool results unchanged when the compressed output is not smaller ([#1674](https://github.com/alibaba/anolisa/pull/1674)).
- Tokenless user manuals now live in the central ANOLISA guide instead of the RPM package ([#1586](https://github.com/alibaba/anolisa/pull/1586)).

### Fixed

- Claude Code 2.1.121+ now replaces original tool results with compressed versions, preventing duplicate context ([#1674](https://github.com/alibaba/anolisa/pull/1674), [#1686](https://github.com/alibaba/anolisa/pull/1686)).
- Older or undetectable Claude Code versions now pass tool results through unchanged instead of duplicating compressed context ([#1674](https://github.com/alibaba/anolisa/pull/1674), [#1686](https://github.com/alibaba/anolisa/pull/1686)).
- Claude Code replacements now preserve built-in tool result formats, including empty fields ([#1674](https://github.com/alibaba/anolisa/pull/1674), [#1686](https://github.com/alibaba/anolisa/pull/1686)).
- ANOLISA now recognizes the packaged Tokenless version correctly ([#1587](https://github.com/alibaba/anolisa/pull/1587)).

## 0.7.1

- fix RPM tarball to exclude generated `.anolisa/component.toml`, ensuring rpmbuild always regenerates the adapter contract from the authoritative `.toml.in` template — previously stale checked-in copies shipped outdated contracts missing claude-code, codex, and cosh adapter declarations (closes #1470)
- synchronize adapter contracts: declare every shipped driver (qoder, claude-code, codex, cosh, qwencode) in `component.toml.in` and add CI check (`check-component-contract`) to keep them in sync
- raise test coverage from 75% to 90%: ~170 new unit tests across all four crates covering compression edge cases, stash round-trip, schema migration, SLS writer, and CLI dispatch
- harden test isolation: replace unsafe env-var mutations with RAII `TempDbGuard` / `EnvGuard` to prevent tests from touching real `~/.tokenless` state; enforce `--test-threads=1` in Makefile (Rust 2024 `set_var` is unsafe)


## 0.7.0

- add MCP `tokenless_retrieve` stdio server (`tokenless mcp serve`) so MCP-connected agents can recover truncated payloads on demand — the MCP analogue of the `tokenless retrieve` CLI, closing the stash MCP gap vs Headroom CCR's `headroom_retrieve`
- complete reversible-compression (stash / CCR) coverage across the remaining lossy paths: `ResponseCompressor` string truncation, `ResponseCompressor` depth truncation, and `SchemaCompressor` description truncation are now stash-backed with `<<tokenless:KEY>>` markers; fit-check before stash prevents orphan entries; shared `stash_suffix()` helpers keep marker budget consistent
- add `--no-stash` / `--stash-db` flags to `compress-schema` (mirroring `compress-response`); dry-run (`compression_on=false`) skips the stash so markers never reach the LLM without a retrievable entry
- add lazy TTL purge to `SqliteStore`: expired rows are physically deleted before retrieve lookups so the stash db does not grow unbounded
- add actual-savings-rate display: `StatsSummary::actual_savings_percent(session_total_tokens)`; `format_summary()` / `format_summary_json()` accept optional session total and emit an "Overall Savings vs Total Consumption" section plus new JSON fields (`session_total_tokens`, `actual_savings_tokens`, `actual_savings_percent`) — backward-compatible when absent
- add stash write/size counters to compression stats (`record_compression_stats` extended); retrieve-side hits/misses deferred pending a stats use case
- add qoder framework driver (qodercli install + settings.json merge/prune, `AdapterOps::read_file`, symlink-safe atomic `write_file`); gate qoder to `adapter_type=plugin`; fail closed on forged receipts and require all managed hooks
- raise test coverage from 59% to 75%: 100+ new unit tests plus 18 CLI integration tests across all four crates, test code moved to `src/tests/` via `include!()` for cleaner separation
- add reversible-compression user manual (`docs/stash-reversible-compression.md`) plus README updates: architecture tree entry for `tokenless-ccr`, retrieve subsection documenting hash/marker input and `--no-stash`/`--stash-db`, scenario-mapping rewrite of the "Applicable Scenarios & Expected Effects" chapter
- rename tokenless docs `*_CN.md` to `*_zh.md`, add bidirectional bilingual links, create `README.md` + `README_zh.md`
- address adapter review findings: trust packaged datadir roots for Codex symlink targets, scope Claude Code marketplaces per component and fail closed, reject framework/adapter type mismatches before enable
- silence clippy warnings surfaced by rustc 1.94 stable in existing tests (`field_reassign_with_default` in tokenless-cli, `bool_assert_comparison` and `default_constructed_unit_structs` in tokenless-stats)

## 0.6.1

- bundle tool_categories.json into dist for npm installs
- use node: prefix, eliminate shell subprocess in openclaw plugin

## 0.6.0

- add absolute saved values + schema version to JSON output
- use import.meta.dirname instead of __dirname in openclaw plugin
- add qwencode adapter for Qwen Code extension
- fix rtk pytest 'No tests collected' regression
- add trusted FHS fallback paths for hook_utils import in codex scripts
- add SLS JSONL data collection with config toggle
- add tokenless RPM component contract (publishing metadata)
- add compression toggle with dry-run compare mode (`TOKENLESS_COMPRESSION_ENABLED`, `stats summary --compare`)
- enable SLS recording by default and document usage
- align compression mode serde/db form and dedup config load
- expand RPM component contract (bundle.entry + hermes)
- make SLS writer append-only and skip when log file absent
- prefer tool_call_id over internal tool_use_id for qwencode hooks
- bump vendored rtk to v0.43.0; rework pytest stderr-surfacing patch for the refactored runner; drop grep-fallback-fix (root cause fixed upstream) and preflight-skip-python (reversed upstream)
- sync toon-format to 0.5.0 in Makefile and spec (was stale at 0.4.6)

## 0.5.1

- add --json output to stats summary
- implement unified tool categorization and 3-layer compression strategy
- add rtk grep fallback pattern fix patch
- add rtk pytest error report patch

## 0.5.0

- add Hermes adapter runner
- drop TOON wrapper prefix and slim diagnostic tags
- unify rtk rewrite exit code 3 handling across adapters
- secure shell variable interpolation in env-fix and hooks
- add subprocess returncode checks and extract shared hook utilities
- secure resolveBinaryPath and improve binary cache invalidation
- use mktemp in tests and safe home expansion
- bound SchemaCompressor recursion to prevent stack overflow
- propagate env-fix subprocess failures instead of returning stdout
- anchor home lookup on getpwuid_r and trust-check candidate binaries
- harden env-fix install paths with uid trust check and divert stderr to log
- recover from poisoned mutex in stats recorder instead of failing
- add input size limit and validate db path
- reserve truncation marker length in response compressor
- rename openclaw plugin Name to Tokenless and ID to tokenless
- add qoder CLI adapter
- compress-schema on array input
- warn when compression is skipped
- stats command syntax
- add Claude Code adapter plugin
- error on TTY stdin instead of hang
- add codex adapter plugin
- fix compression pipeline output inflation, truncation and hook timeouts
- harden env-fix, version extraction, file trust, schema, permissions
- address review findings — trailing newline, chmod guard, rate-limited log, comment
- make env attribution reachable for skip-tools entries
- add selective-claw context engine plugin
- address review findings for selective-claw plugin
- remove invalid "2" dependency from selective-claw
- restore indentation in compress_response_hook.py
- harden hook exit-code handling + trust model consistency
- only warn on truly unexpected rtk exit codes
- dedup rewrite_hook, import from hook_utils

## 0.4.1

- fix version_ge 3-segment truncation in env_check.rs (compare all segments)
- add qoder, claude-code, codex adapter plugins and documentation
- sync manifest.json with template to include all six agents
- update README and user manuals for new agent integrations
- add __pycache__ to root .gitignore
- update response-compression.md with all agent integration paths
- derive Makefile version from Cargo.toml, fix spec changelog weekday
- normalize adapter version numbers to 0.4.0
- derive adapter plugin versions from Cargo.toml instead of hardcoding

## 0.4.0

- correct 5 bugs in stats, naming, SQL, paths and permissions
- align FHS paths, restructure adapter dir, remove install.sh
- address code review findings across schema, env-check, hooks, and plugin
- add hermes agent plugin
- security hardening & critical algorithm correctness
- behavioral correctness & logic fixes
- dedup, dead code removal & cosmetic cleanup
- support staged installs
- support Debian/Ubuntu FHS paths and harden binary resolution
- build OpenClaw plugin to dist/index.js

## 0.3.2

- replace spoofable home-dir uid derivation with libc::getuid() syscall for trust chain integrity
- replace subprocess toon -e calls with in-process toon_format::encode_default() library call
- replace rtk/toon git submodules with crates.io deps and inline toon-format source
- hard-fail on rtk stats patch failure in justfile setup-rtk recipe
- unify compress-toon/compress-schema/compress-response error exit codes (all exit 2)
- remove 2>/dev/null || true from Makefile toon install (hard fail on missing binary)
- remove redundant #[source] attribute on thiserror variants that already have #[from]
- deduplicate Python hook FHS path constants into shared hook_utils module
- add libc to workspace dependencies for uid syscall
- add detailed rust >= 1.89 comment in spec.in explaining CI pin rationale

## 0.3.0

- add tool-ready 4-phase environment pre-check with cosh extension integration
- skip compression and stats when no token savings
- pass caller context to rtk stats via .rewrite-context file
- remove redundant cosh extension install/uninstall from install.sh
- convert cosh hooks to extension format per cosh dev guide
- skip zero compression and stats recording
- use isExecutable() and resolved paths in openclaw plugin
- resolve rtk/toon binary paths for RPM-installed plugins
- correct RPM install paths to align with install.sh expectations
- preserve tool result message structure in TOON encoding
- align install paths with FHS
- auto-record stats with real tool_use_id from hook payload
- restructure RPM dirs and remove auto plugin/hook installation

## 0.2.0

- add compression stats with auto-record from real data
- add TOON context compression support
- skip compression for skill and content-retrieval tools

## 0.1.0

- introduce tokenless into ANOLISA (#199)

[0.7.6]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.5...tokenless/v0.7.6
[0.7.5]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.4...tokenless/v0.7.5
[0.7.4]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.3...tokenless/v0.7.4
[0.7.3]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.2...tokenless/v0.7.3
[0.7.2]: https://github.com/alibaba/anolisa/compare/tokenless/v0.7.1...tokenless/v0.7.2
