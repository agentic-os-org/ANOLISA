# Changelog

[中文版](CHANGELOG_zh.md)

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.19] - 2026-12-24

### Fixed

- BM25 search applies the recency adjustment before selecting the top matches. Hybrid search breaks ties by path, and very large result limits no longer cause Rust callers to lose matches (#15383, #14690, #14912).
- The index recognizes supported text extensions regardless of case. When a directory replaces a file, rescanning removes the stale file entry and keeps the directory's indexed contents (#13815, #14660).
- `mem_edit` rejects edits that exceed `max_write_bytes`. `mem_diff` rejects directories and files larger than `max_read_bytes`. OpenClaw uses the default byte limit for malformed strings such as `16MiB`. Specify the byte count as an integer (#13727, #14404, #14508).
- Directory creation, file removal and `MEMORY.md` updates check paths against the memory root to prevent symlinks from redirecting these operations outside the store (#13701, #14931).
- `mem_dream` excludes superseded facts and observations from the user profile. When a category is missing, `memory_summary` infers it only from directories under `facts/`. AMA imports preserve empty and list-like observation hints as text (#14914, #14720, #13602).
- `memory_task_list` reports an error for an unknown status. Use `in-progress`, `blocked`, `done` or `cancelled`, or omit the filter to list active tasks. `memory_sessions` preserves commas and count annotations inside quoted tool names (#15199, #14759).
- Consolidation marks a failed operation as recovered only when it can match a successful retry to the same operation and target. The `mem_diff` audit `path` field now stores both paths as a JSON-encoded pair. Tied facts have a repeatable order at the selection limit (#14941, #14607).
- OpenClaw detection honors `OPENCLAW_BIN`. The adapter scripts work without `HOME` when the state directory is configured. If capturing installer output fails after a successful installation, the script still configures conversation hooks and reports the capture error (#14408).
- `make install` prints the MCP descriptor path and launch settings. Configure the MCP client to start the server over stdio. The optional systemd user unit uses `userland`, resolves the user's state directory and leaves restarts to the client (#15346, #14662, #11470).
- Source installs include the full license and system installs also include the tmpfiles rule. Installation and adapter staging reject unsafe destinations. An interrupted adapter copy preserves the previous file. Release checks validate manifest versions and templates, and raw packaging reads text inputs as UTF-8 even in an ASCII locale (#14578, #14774, #15245, #15244, #15353).

### Performance

- Vector and hybrid searches, `memory_sessions` and `memory_auto_created` use less temporary memory when returning short lists from large stores. Consolidating long sessions also uses less memory when selecting episodes, lessons and promoted facts (#14547, #13716, #14512, #14599, #14687).

## [0.2.18] - 2026-12-20

### Fixed

- OpenClaw reports failed memory tool calls as errors and keeps empty searches successful. A repeated event can retry a failed automatic capture (#13203, #4746).
- OpenClaw can restart the MCP worker after a broken input pipe or an interrupted response. Late messages from the old worker no longer interrupt its replacement. Shutdown reports termination failures, and long diagnostics retain the most recent text (#13052, #10965, #4877, #4725, #10800).
- OpenClaw automatic recall keeps useful keywords when a prompt contains an oversized token. It extracts Chinese, Japanese and Korean terms without joining text across spaces, punctuation or other languages (#11216, #5502).
- OpenClaw reads the intended file from mixed search results even when its path starts with a literal `agent-memory/` or contains backslashes or dot segments. Byte limits between zero and one now use their defaults (#12390, #10888, #11027).
- A full rescan refreshes search text and invalidates stale vectors for restored files even when size and modification time are unchanged. Incomplete scans preserve existing results, and a complete scan of a replaced directory removes entries for missing files (#10768, #10974, #4635).
- Failed writes during Git restore or merge import preserve the previous file. Opening a memory store reclaims stale temporary files left by interrupted writes (#11769, #12102).
- New exports and overwrite-import backups preserve Markdown prose between leading horizontal rules. Recovering text omitted from older archives requires an intact copy. Category filters use explicit metadata or directories under `facts/`, so unrelated notes in similarly named folders stay out of filtered exports (#10857, #13037).
- Task lists show the most recently updated tasks first. Task files converted to CRLF line endings remain readable and editable. Sessions, recent memories and automatically created memories sort by creation time across time zones and timestamp formats (#13036, #12907, #12235, #11803).
- `memory_sessions` reads the integer part of decimal call counts and removes count annotations from Chinese tool lists. Consolidation marks an edit cycle as partial when a step fails, even if the final read succeeds (#10825, #10967, #11038).
- If an explicit `--config` file is missing, startup fails. Correct the path or omit `--config` to use the optional default file. Automatic mount selection can fall back to `userland` when the host denies ID mapping. Explicit `userns` requests still fail on denial (#12040, #11350).
- BM25 index compaction reports errors and rolls back failed updates. When journald is enabled, audit events can still reach it if writing or syncing the local audit file fails (#13426, #13287).

### Performance

- `memory_timeline` uses less memory when reading long session logs. `memory_summary` reduces memory use for large stores by keeping only the requested number of recent entries during selection (#10732, #11777, #12958).

## [0.2.17] - 2026-11-26

### Fixed

- OpenClaw discovery and plugin reloads keep memory tools, automatic recall, and automatic capture working while the host can still call the active plugin instance (#9439).
- OpenClaw automatic recall can match names containing supplementary Han characters such as 𠮷野家. The `anolisa_memory_search` tool also reports an empty search as “no matching memories found” (#10515, #10464).
- Changes to automatic capture and consolidation consent take effect on the next check. An existing consent file that is empty, unreadable, or invalid blocks automatic writes. Updating one scope in an empty or invalid file keeps the other scope denied (#9557).
- `memory_sessions` reads tool-call counts from the call-count wording in session summaries, so a duration such as 15 minutes no longer appears as 15 calls (#3720).
- Task tools use the task filename as the ID, so listed tasks can be resumed, updated, or closed even when the stored ID is inconsistent. Files with invalid task filenames are skipped. Task progress values above 100 are capped at 100% when saved or read (#9558, #9411).
- Full index rescans retain existing search entries for temporarily unreadable files and still remove entries for deleted files (#9409).
- `mem_snapshot` reports gzip finalization failures before publishing a snapshot and attempts to remove the incomplete archive (#6929).

## [0.2.16] - 2026-11-13

### Fixed

- `mem_snapshot_restore` preserves a separate pre-restore tree for every successful restore, including repeated restores of the same snapshot within one second. Existing recovery directories are never overwritten, and legacy rollback leftovers no longer block new restores. Failed trash creation or moves retain old data in that attempt's rollback directory and report its path; failure to reserve a rollback directory stops restoration before moving live files. Snapshot archives, MCP arguments and successful responses are unchanged. Retained trash and rollback data require manual cleanup; keep these directories intact when downgrading (#10007).

## [0.2.15] - 2026-11-12

### Fixed

- `mem_import` validates memory and task paths before an overwrite clears existing Markdown files, and saves a private, synced AMA backup whose path is returned as `Backup:`. Unsafe paths skip the whole-store clear, while valid entries still import and may replace matching paths; backup failures stop the operation before clearing. Dry runs validate without writing or creating backups. Pause other writers during overwrite and retain space for backups, which require manual removal; later write failures can still leave a partial import (#9929).
- `mem_snapshot_restore` and mount-open snapshot reclamation now share a per-mount lock across processes, preventing competing restores or cleanup from changing an active restore's staging files. A busy lock makes restore fail with a retryable error and makes reclamation skip that sweep. Restart all `serve` processes sharing a mount after upgrading; do not delete `.anolisa/.restore.lock` while any process uses the mount. Other file writers are not coordinated by this lock (#9898).
- Snapshot reclamation validates aged archives even when their sidecars parse, discards invalid archives, and retains backups with opening or filesystem read errors for a later retry. Valid metadata and archive-named directories remain intact; `mem_snapshot_list` hides missing or non-regular archives without scanning their contents. Mount opening now reads every eligible paired archive in full, increasing startup I/O. Disable `[memory.snapshot_reclaim].enabled` to stop future cleanup; rollback cannot recover already discarded archives (#9911).
- Failed startup and incremental index writes now retry automatically with delays increasing from 1 to 64 seconds, without another file change or a server restart. While recovery is pending, `memory_search` reports an incomplete index instead of successful empty or partial results; file tools, including `mem_grep`, remain available (#9928).
- `mem_grep` continues searching after invalid UTF-8 lines and preserves the original line numbers of later matches, instead of silently dropping the remainder of the file (#9904).
- `mem_list` warns only when an additional matching entry is omitted, so a complete listing of exactly 5000 entries no longer reports truncation; the 5000-entry cap remains (#9905).

## [0.2.14] - 2026-11-08

### Changed

- **Breaking for source installations:** `make install` now defaults to `AWPRJ=anolisa`, placing the adapter in the shared ANOLISA namespace while preserving unrelated files in that adapter tree. To keep managing an existing independent installation, pass `AWPRJ=` explicitly; to migrate, first run `make uninstall AWPRJ=` with the original profile and path overrides. This source-install change leaves runtime configuration paths and RPM/raw payload layouts unchanged (#9462).
- Raw archives no longer claim ANOLISA's distribution-owned discovery contract, avoiding installation collisions with its pre-staged registry. Raw installation requires ANOLISA 0.3.21 or later (#9351).

### Added

- Reclaim abandoned snapshot files and restore staging directories when opening a memory mount, with a default age threshold of 24 hours. Corrupt snapshot sidecars are repaired only after validating the archive; invalid archives are discarded and healthy pairs are retained. Configure `[memory.snapshot_reclaim]` to disable cleanup or change `min_artifact_age_secs`; values below 60 seconds fail startup in TOML and are ignored with a warning through the environment override. Across processes, protection of active operations relies on this age threshold, so keep it longer than snapshot creation or restoration can take (#9219).

### Fixed

- Concurrent memory clients now serialize index schema upgrades, preventing duplicate migrations from disabling an otherwise usable search index. This does not repair an already damaged index (#9302).
- Failed `mem_snapshot` calls clean up incomplete archives and archives created by that call without a completed sidecar, preventing repeated failures from silently consuming disk. Cleanup failures are logged (#9145).
- Consolidation preserves quoted paths and date words beside path separators instead of rewriting filenames containing terms such as `today` or `昨天`; ordinary date phrases in prose still normalize (#7935).
- `mem_grep` clips oversized lines at a complete UTF-8 character boundary, preventing long Chinese text and other multibyte input from crashing the worker. The existing line-length limit remains (#9408).
- Starting the index watcher no longer duplicates the mount's root descriptor, avoiding the panic previously caused by that duplication under file-descriptor exhaustion (#3523).
- OpenClaw plugin removal delegates configuration and managed-file changes to OpenClaw, preserving included and custom configuration files. A missing host CLI or leftover plugin paths now produces an error; an already-unregistered plugin succeeds only when both known plugin paths are absent (#9271).

## [0.2.13] - Unreleased

### Changed

- Choose the memory runtime and OpenClaw integration separately using the core and plugins RPMs.
- Raw installations render the MCP command for the selected binary directory.

### Fixed

- Honor configured embedding provider environment fields when the provider is selected in TOML; changing embedding models can require rebuilding vectors.
- Prevent retired OpenClaw plugin instances from restarting their memory worker during reload or disposal.
- Avoid publishing vectors for files whose text indexing failed in the same pass; a later successful scan retries them.
- Reject overlapping ambiguous `mem_edit` matches before changing content.
- Report `mem_export` scan or read errors instead of silently producing an incomplete archive.
- Clean up incomplete destinations after failed `mem_promote` or create-only `mem_write` calls so they can be retried.
- Restore nonempty read-only snapshot directories with their permissions intact and clean up failed staging before retry.

## [0.2.12] - 2026-10-28

### Fixed

- **agent-memory**: Updated to v0.2.12, enforces persisted capture consent on each automatic OpenClaw observation through `memory_capture`, including changes made by another client; denied or failed captures remain retryable and successful captures appear in `memory_auto_created`. Upgrade the server and adapter together; an older server rejects the new hook call without falling back to manual observation. Manual writes remain available and existing observations are not relabeled (#8865)
- **agent-memory**: Attributes new observations to `MCP_CLIENT_NAME` immediately, so the observing agent can recall them under isolated scope and another agent's filtered search excludes them. Existing untagged index rows are not backfilled by restarting or running `mem_index_refresh` (#7776)
- **agent-memory**: Prepares complete replacements for `mem_edit` and `mem_write` overwrites before publishing them, preserving original content on preparation failures. Replacement requires readable/writable directories on one filesystem, Linux procfs and space for the new content; custom ownership and host security-label policies need validation, and other hard links retain old content. A reported post-publication sync failure means the new content is already visible; read it before retrying (#8982)
- **agent-memory**: Restores only the requested file with `mem_revert`, preserving Git HEAD, staged changes and other files' pending edits; its response now identifies the source commit. Stage the restored file explicitly before a manual commit if its previous contents remain staged (#9082)
- **agent-memory**: Validates gzip checksums and completion before publishing a restored snapshot, so damaged or truncated archives fail while the current memory files remain intact (#7631)
- **agent-memory**: Watches memory changes before startup indexing, refreshes resized files even when their timestamps are unchanged, and preserves newly indexed children when an old file becomes a directory, keeping keyword and vector results current across these startup cases. Rewrites retaining both timestamp and size remain outside the scan fingerprint's guarantee (#8880, #9127, #9089)
- **agent-memory**: Treats dotted filenames and `AND`, `NOT`, and `OR` as literal keyword-search text, so agents can recall terms such as `config.toml` without search-syntax errors; space-separated terms retain the existing all-term search and partial-match fallback (#8012)
- **agent-memory**: Reports unreadable search-index rows with recovery guidance instead of returning successful empty or partial results, making keyword, vector and hybrid search failures visible without creating spurious interests or lessons from failed searches (#8854)
- **agent-memory**: Preserves complete Unicode characters when shortening OpenClaw recall queries, preventing split emoji and malformed query prefixes (#4730)
- **agent-memory**: Bounds session-log tail reads to 1 MiB and preserves UTF-8 boundaries, so oversized recent entries no longer make log reads fail or falsely appear empty; an oversized entry may still be returned as a partial tail (#7896)
- **agent-memory**: Normalizes ASCII control characters in imported AMA frontmatter keys, values and list items to spaces, preventing injected metadata lines or premature frontmatter termination; these characters are intentionally not preserved during import (#4626)
- **agent-memory**: Preserves concept and file rankings in `memory_summary` after AMA export/import and keeps literal commas, quotes and backslashes within single-line list entries, so summary counts remain accurate without rewriting existing imported files (#8862)
- **agent-memory**: Preserves complete `MEMORY.md` link destinations when shortening long titles or descriptions, allowing agents to follow long paths while retaining the overall index size limit (#3621)
- **agent-memory**: Returns valid unified patches from `mem_diff` with one pair of file headers and correctly escaped control characters in filenames, so consumers can parse and apply the result (#3575)
- **agent-memory**: Keeps supersession markers inside valid leading frontmatter and logs failed index updates while retaining new facts, avoiding edits to ordinary note bodies and making repeated consolidation conflicts diagnosable (#3517, #3532)
- **agent-memory**: Leaves unrepresentable `N days ago` and `N 天前` phrases unchanged during consolidation, preventing date overflow failures and accidental replacement with today's date (#9144)
- **agent-memory**: Honors `ANOLISA_DRY_RUN=1` in OpenClaw install and uninstall scripts, previewing the applicable actions without installing, removing files or rewriting configuration; installation may still run the read-only CLI help probe (#7755)
- **agent-memory**: Lists all 38 runtime tools in the packaged MCP catalog, enabling descriptor-based clients to discover the previously omitted session, summary, context, profile and index-refresh tools (#9148)

## [0.2.11] - 2026-10-25

### Fixed

- **agent-memory**: Updated to v0.2.11, applies fact-category filtering before the keyword search result limit, so matching memories remain discoverable when other categories rank higher; this also covers short Chinese queries and fallback to keyword search, with case-sensitive category names. Vector/hybrid searches with an embedding provider still filter categories after truncation (#8721)
- **agent-memory**: Applies the configured cold-memory exclusion and filters superseded memories before vector ranking and result limits, so excluded memories no longer crowd eligible results out of vector and hybrid searches (#3805)
- **agent-memory**: Invalidates stale vectors after content edits and removes old search entries when files exceed the indexing size limit or stop being UTF-8, preventing keyword and vector results from serving obsolete content (#3803, #3820)
- **agent-memory**: Removes only the requested path and its literal descendants from the index, preserving unrelated memories with wildcard-like characters or different letter casing in their names (#3801)
- **agent-memory**: Skips redundant indexing and embedding calls for unchanged files after directory attribute updates, reducing embedding usage while preserving missing-vector recovery and files deleted and restored within one watcher batch (#8477)
- **agent-memory**: Serializes concurrent automatic incremental consolidation and releases its guard after an unwind, preventing duplicate facts and allowing later automatic consolidation to continue; episodes retaining identical tool calls are deduplicated before applying budgets, while distinct tasks and recovery episodes remain separate (#8303, #8305)
- **agent-memory**: Skips sanitized search-length markers when deriving interests and user profiles, preventing new `len=N` interests while preserving legacy recorded queries; previously generated junk facts remain and can be removed with `memory_forget` (#7928)
- **agent-memory**: Preserves frontmatter metadata when a closing fence has no trailing newline, so export/import retains IDs and categories and summaries and profiles do not treat metadata as body text (#8687)
- **agent-memory**: Preserves Chinese text, accents, and emoji when OpenClaw receives a reply split across pipe chunks, and releases the MCP worker after a failed initialization handshake before retrying, preventing corrupted tool results and orphaned processes (#8454, #8543)
- **agent-memory**: Rejects invalid time-decay settings before service startup and ignores non-finite environment overrides with a warning, preventing broken recency rankings. Before upgrading, correct file settings to finite `time_decay_lambda >= 0` and `time_decay_alpha` in `[0, 1]`; invalid file settings now stop startup (#8701, #8699)
- **agent-memory**: Keeps namespace initialization failures fatal on retry when user/group mappings were not completed, preventing a retry from starting the service with an incomplete isolation setup (#8439)

## [0.2.10] - 2026-10-15

### Added

- **agent-memory**: Updated to v0.2.10, provides Linux x86_64 and ARM64 raw release packages with the memory server and bundled OpenClaw adapter, users can install verified archives without building from source (#7648, #7649)

### Fixed

- **agent-memory**: Guides agents through the host's available Tool Search or direct tool calls, so deferred memory tools can be discovered and invoked with valid arguments (#7645)
- **agent-memory**: Waits for the MCP child process to exit and cleans it up when an OpenClaw plugin instance is disposed, preventing leftover memory processes during shutdown and reload (#7482, #7661)

## [0.2.9] - 2026-10-11

### Fixed

- **agent-memory**: Updated to v0.2.9, requires executable files when locating the OpenClaw adapter's binary, users receive a startup configuration error for directory-valued `binaryPath` settings and can use a valid executable or executable symlink later in `PATH` even when an earlier entry contains a directory named `agent-memory` (#4855)

## [0.2.8] - 2026-09-20

### Added

- **agent-memory**: Falls back to a private per-user runtime or temporary directory when the configured session directory is unusable, unprivileged installations can use session logs and `mem_promote` without creating a root-owned directory; fallback paths are checked for ownership, permissions, and symlink redirection (#3266)

### Changed

- **agent-memory**: **Breaking change:** renames the OpenClaw tools to `anolisa_memory_search` and `anolisa_memory_get`, agents can access ANOLISA memories alongside OpenClaw's own memory tools without name conflicts; update prompts and tool allowlists, restart the gateway, and start a new conversation. Internal MCP names and stored memories are unchanged (#3347)
- **agent-memory**: Declares all four plugin tools in OpenClaw's `coding` profile, agents retain access to the plugin tools under that profile without disabling `memory-core`; custom policies still need explicit tool entries, and disable markers from intermediate installers require the manual recovery described in the [user guide](../../docs/user-guide/en/agent-memory/index.md) (#3347)

### Fixed

- **agent-memory**: Accepts `sessionId` and `sessionDir` in the OpenClaw plugin schema and enforces the server's 128-byte UTF-8 identifier limit at plugin startup, users can pin session scratch across respawns and receive configuration errors before an invalid identifier changes their namespace (#3213)
- **agent-memory**: Ranks stronger BM25 matches first and aligns keyword scores with the higher-is-better convention, search, hybrid retrieval, and automatic recall prioritize the most relevant matching memories (#3296)
- **agent-memory**: Rejects the unsupported OpenClaw `expert` profile with guidance to use `basic` or `advanced` and stops the previous client before validating a reload, operators see actionable configuration errors without leaving the old memory process holding storage locks (#3238)
- **agent-memory**: Restores the required files in `make dist` source archives, source-package and RPM builders receive the example target, configuration, and adapter assets needed to build and install (#3231)

## [0.2.7] - 2026-09-09

### Fixed

- **agent-memory**: Negotiates OpenClaw installer flags from host help and grants declared capabilities by default, operators can install on hosts that require consent or withhold it with `AGENT_MEMORY_ACCEPT_CAPABILITIES=0`; deprecated no-op unsafe-install flags are omitted and failures distinguish consent rejection from unwritable destinations (#3149)
- **agent-memory**: Labels corpus hits as `agent-memory` and supplies read handles for `memory_get corpus=all`, agents can retrieve matching stored memories even when their paths overlap OpenClaw workspace memory and receive accurate `fromLine` / `lineCount` for windowed reads (#3177)
- **agent-memory**: Validates plugin configuration before locating the binary, operators see invalid `userId` / `sessionId` errors even when `agent-memory` is not installed (#3155)
- **agent-memory**: Declares its RPM component identity, ANOLISA can recognize the installed package as the `agent-memory` component (#2560)
- **agent-memory**: Declares Node.js >= 20 and npm as source-build dependencies in the unified build workflow, user-mode setup provisions the tools needed to bundle the OpenClaw adapter and system-mode preflight reports missing tools before building (#3187)

## [0.2.6] - 2026-07-30

### Fixed

- **agent-memory**: Updated to v0.2.6, retries short-token LIKE searches with OR matching when strict matching finds nothing and ranks stronger keyword matches first, agents can recall relevant memories from stopword-heavy prompts instead of receiving an empty result (#2040)

## [0.2.5] - 2026-07-27

### Fixed

- **agent-memory**: Updated to v0.2.5, derives focused recall queries from long English and CJK prompts and combines their results, agents can recall relevant memories from verbose prompts without silently dropping topics (#1574)

## 0.2.4

- fix(memory): auto-recall returns empty results after observe — synchronously reindex after memory_observe so before_prompt_build hook finds new content (#1520)
- fix(memory): install.sh sets allowConversationAccess for hooks (#1521)

## 0.2.3

- fix(memory): normalize OpenClaw content blocks from array of content blocks `[{type:"text", text:"..."}]` to string before trigger matching and hashing, so auto-capture actually fires instead of coercing to `"[object Object]"`
- fix(memory): add BM25 OR fallback — when implicit-AND FTS5 query returns 0 rows and there are multiple tokens, retry with `'\"token1\" OR \"token2\" OR ...'` so partial matches still surface instead of silent failures
- fix(memory): sanitize audit_log by replacing `format!("{:.120}", query)` with `format!("bm25:len={}", query.len())` to prevent user query content from leaking into log paths


## 0.2.2

- fix memory_observe hint sanitization so YAML-escaped hints round-trip through the hand-rolled frontmatter reader (which does not interpret YAML escapes): replace `yaml_escape_hint()` with `sanitize_hint()` that only substitutes newlines and ASCII control chars with spaces; add 8 unit tests plus a real-parser round-trip test covering Windows paths with backslashes
- add `max_hint_bytes` (default 512) to `MemoryConfig` with `MEMORY_MAX_HINT_BYTES` env override; thread `&MemoryConfig` through `memory_observe`, the `MemoryService` facade, and the MCP server
- fix `make install INSTALL_PROFILE=user PREFIX=$HOME/.local` failing with Permission denied at install-adapter-resources: honor `INSTALL_PROFILE` and derive `DATADIR`/`SHARE_DIR` from `$(PREFIX)` so all writable paths follow the profile (system mode unchanged); aligns with the tokenless/ws-ckpt install contract
- add `safe_fs` security-boundary unit tests (path escape, symlink traversal, sandbox root violations) plus formatting/import-order fixes exposed by `cargo fmt --all --check`

## 0.2.1

- fix vector/hybrid search panic and empty index when an embedding provider is configured: the index worker ran on a std::thread with no tokio Handle so embeddings were never produced, and memory_search mode=vector|hybrid called Handle::block_on from a worker thread; the runtime handle is now captured at spawn and threaded through to the worker, and the search path uses block_in_place
- fix memory_get_context leaking .git internals (e.g. .git/logs/HEAD) into agent context by extending the reserved-path filter to cover .git/ via a shared is_under_git predicate in safe_fs
- fix full_scan (startup and inotify-overflow recovery) only building the BM25 index and never dense embeddings, so preexisting files were invisible to vector search until modified; a paths_without_vec query plus a backfill pass now embeds them, centralised in an embed_sync helper shared with flush
- fix memory_search returning zero hits for short CJK query terms (< 3 chars, e.g. "花名"/"小云"): the trigram tokenizer emits no tokens for terms shorter than 3 characters, so such queries now fall back to a `body LIKE '%term%'` substring scan that preserves recall, agent-scope filtering, and cold/superseded exclusion
- resolve embedding dimensions from the first real response instead of hardcoding 1536 (DashScope text-embedding-v3 is 1024): dimensionality is stored in an AtomicUsize seeded with the estimate and overwritten on first embed
- add anolisa-cli adapter contract via .anolisa/component.toml so the CLI adapter manager can discover the openclaw plugin bundle through the [[adapters]] TOML schema

## 0.2.0

- add prompt-injection safety module (looksLikePromptInjection + escapeMemoryForPrompt) mirrored between Rust core and TS adapter
- add secret detection and PII redaction to the safety module
- add auto-recall before_prompt_build hook injecting relevant memories each turn
- add auto-capture agent_end hook with trigger filtering, SHA256 dedup and injection rejection
- add dense-vector semantic search via pluggable EmbeddingProvider (OpenAI /v1/embeddings, Ollama /api/embed)
- add files_vec table (schema v2) for per-file dense embeddings alongside FTS5 BM25
- add hybrid search with reciprocal rank fusion (RRF, k=60) of BM25 + vector scores
- add memory_search mode parameter (bm25/vector/hybrid) with graceful fallback to BM25
- add per-agent memory isolation via [memory].agent_scope (shared/isolated/filter), schema v5
- add memory sovereignty tools (memory_about/forget/auto_created/consent) with consent.toml preferences
- add 4-type closed memory classification (user/feedback/project/reference) to memory_observe
- add mem_export and mem_import for cross-agent memory migration (AMA archive format)
- add memory_summary tool for memory overview and source tracking
- add memory_session_context tool
- add memory_sessions and memory_timeline session history query tools
- add MEMORY.md index file and mem_index_refresh tool
- add user profile synthesis (Dreaming V3 mem_dream)
- add memory consolidation: auto-extract L1 atomic facts from session audit logs on shutdown
- add episodic memory extraction from coherent tool-call chains
- add cross-session task persistence and incremental consolidation
- add consolidation quality filters (mutual exclusion, non-derivable, date normalization)
- add time-decay ranking (exp(-λ×age_days)) applied to BM25/vector/hybrid scores
- add cold archival of old never-accessed files with mem_compact tool
- add conflict detection via BM25 similarity before writing new facts
- add category subdirectories (facts/<category>/) with memory_search category filter
- add token tracking (tokens field in AuditEntry)
- add mem_consolidate tool for manual consolidation trigger
- add corpus supplement registration for memory_search corpus=all
- add EmbeddingConfig (None/OpenAI/Ollama) with TOML parsing and env overrides
- extend memory_search signature with optional mode and category parameters
- cap memory_search query at 1024 characters to prevent FTS5 resource exhaustion
- truncate embedding error response bodies to 200 chars to prevent API key leakage
- distinguish CJK vs ASCII token estimation in ConsolidatedFact
- hold FactWriter JSONL file handle under mutex to prevent line interleaving
- derive BM25Store mount root from db path with canonicalize + starts_with traversal guard
- compute Episode duration from entry timestamps instead of chain length
- propagate session_id to extracted episodic facts
- return fact count from consolidate() for mem_consolidate reporting
- fix effectiveMode in search response to reflect actual mode used
- fix embedding API empty-response handling to return zero vector of correct dimensionality

## 0.1.0

- introduce filesystem memory MCP server for AI agents (Linux only) with 21 tools over stdio JSON-RPC 2.0 in three tiers (Tier A file ops, Tier B BM25 search, Tier C governance)
- add per-namespace mount under ~/.anolisa/memory/<ns>/ with optional user-namespace + private tmpfs isolation (auto/userland/userns strategies)
- enforce path sandbox via openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS) on every Tier A file open
- add SQLite FTS5 BM25 background index with transactional upsert, schema migrations, trigram CJK tokenizer and inotify-driven debounced flush
- add optional git versioning with auto-commit serialized under a per-handle mutex
- add tar.gz snapshots with strict id whitelist, atomic rename swap on restore and rollback entries under .anolisa/trash/
- add optional cgroup v2 memory.max self-limit applied before the tokio runtime starts
- add JSONL audit log (O_NOFOLLOW | O_CLOEXEC, Mutex<File>) with optional systemd-journald fan-out
- enforce profile gating (basic/advanced/expert) at both tools/list and tools/call with deny_unknown_fields on config structs
- add per-session scratch and log under /run/anolisa/sessions/<sid>/ (0700) with tmpfiles.d snippet
- add systemd user template anolisa-memory@.service with hardening (ProtectKernelTunables/Modules/Logs, SystemCallFilter, MemoryDenyWriteExecute, RestrictNamespaces, RestrictAddressFamilies=AF_UNIX)
- add RPM packaging with offline vendor tarball and single statically-linked binary (bundled SQLite + vendored libgit2)
- add OpenClaw plugin memory-anolisa with install/detect/uninstall lifecycle and 4 memory contract tools routed to the MCP server as a stdio child
- add single-source version sync from Cargo.toml into manifest/package/openclaw/mcp JSON and the bundle
- add mcp-harness example and 140 automated tests across 12 integration suites
