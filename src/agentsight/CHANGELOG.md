# Changelog

## 0.19.1

### Fixes
- Retain multiline SSE frames split across reads, report invalid stored token JSON, and honor collector stop signals before scanning and at zero interval.
- Preserve request evidence in long causal steps. Recognize ChatML tool replies and role aliases, and count developer prompt tokens.
- Keep embedded trajectory reference IDs distinct and use the latest Hermes activity timestamp.
- Preserve cache-only usage in batch ATIF exports and group latency results case-insensitively, matching the database collation.
- Resolve duplicate static SSL read candidates and reject non-decimal epoch values in Dashboard URL filters.
- Validate capture and fault-report totals and h2load counts, count timestamped resource samples, and align repeated A/B sample times.
- Skip the enforcer when the kernel release contains only whitespace, and fix make fragment resolution in checkout paths containing spaces.

## 0.19.0

### Deployment
- On Linux 7.0, the packaged service launcher skips the optional enforcer because of an eBPF verifier incompatibility. The main service still starts trace and Dashboard. The enforcer binary remains packaged; invoking it directly does not apply the launcher's kernel check.

### Fixes
- Detect structured SSE errors with numeric codes or statuses, and read nested `response.error` when the top-level `error` is null or empty.
- Preserve image-only user turns and `input_text` blocks in batch ATIF exports. Merge sparse Claude usage snapshots without dropping prior input and cache counters; Claude requests sharing a message ID are counted separately when their request IDs differ.
- In Dashboard, deduplicate same-PID resource samples within each one-second bucket and clear stale chart or trace data when filters change. Validate restored time ranges and use the last successful query's filters for Token Savings links.
- Cancel outstanding reuse-label and LLM-judging requests when leaving the page, prevent duplicate actions from rapid clicks, and preserve active filters when refreshing a rejudged row.

## 0.18.1

### Security
- Restart agents with their original UID, GID, supplementary groups, working directory and environment instead of inheriting a privileged server's root identity. Reject missing or inconsistent credentials and cross-user restarts from an unprivileged server.
- Reject symlinked directories and metadata files during trajectory scans, preventing private files outside the intended roots from being read through symlinks.

### Fixes
- Reassemble split initial HTTP/1 request headers, including method-token fragments, and correlate them with their responses. Keep HTTP/2 continuations out of the HTTP/1 prefix gate.
- Retain subsequent Content-Length-delimited pipelined HTTP/1 requests and replay them in response order within existing budgets; chunked pipelines and independently captured concurrent requests are not covered.
- Retry failed plaintext-tap reattachments while retaining potentially valid old links, and use a verified inode descriptor for tap discovery and attachment when the original process exits.
- Preserve Qoder wire session IDs and deliver explicitly resolved calls without waiting for PID fallback; decode wrapped SSE results, object tool arguments, model_config models, trace IDs and tool IDs on live and drained paths.
- Classify inference paths without query parameters so token, audit and GenAI gates agree, while stored-operation subpaths remain excluded and raw HTTP paths are preserved.
- Read local JSONL session headers as JSON instead of substring markers, supporting alternate spacing and Unicode escapes and preserving authoritative metadata session IDs.
- Query historical pre-v10 GenAI session schemas read-only without requiring migrations, retaining cache-inclusive billing and excluding unmigrated auxiliary rows. Skill metrics exclude pending/auxiliary calls, normalize suite-prefixed names and compute hotness only across consecutive buckets.
- Resolve grounding observations by call identity with exact IDs preferred, keeping parallel sibling calls isolated and rejecting ambiguous aliases or blank echoes.
- Trust structured grader tool outcomes instead of treating successful results, assistant prose or tool arguments as failure text; preserve populated structured errors.
- Treat blank accuracy tool-call IDs as unanchored so unrelated calls do not share evidence or deduplication keys. Requirement checks exclude failed writes and retain every Codex apply_patch file target.
- Normalize preference categories and exclusive keys across case/whitespace variants, keep corroborated conflicts visible, and compare full values before display truncation.
- Keep injected user steps out of idle-gap detection and unreplayed trailing prompts out of waste candidates; avoid false crash attribution across clean and crashed sibling PIDs.
- Drain SQLite retry overflow during graceful shutdown when the database is writable or unlocks within the bounded shutdown window, instead of dropping completed captures immediately.
- Clear stale agent-health results on errors and retire obsolete token-savings responses. Preserve containment dialog input and submission state across locale changes and stop timers for terminal actions.
- Preserve the requested time cutoff in unprefixed streaming validation; harden metric socket scans, proc-stat parsing, h2load summaries and statistical calculations against races, unreadable inputs and non-finite values.

### Compatibility
- Configuration schema remains 6, C FFI signatures and event layouts are unchanged, and the three-RPM layout with optional plugin weak dependency is retained.
- A restarted agent keeps its own identity rather than root privileges; restarts that cannot safely recover target credentials now fail instead of escalating privileges.

## 0.18.0

### Features
- Navigate matching trajectory rounds with previous/next controls or Enter/Shift+Enter, reveal offscreen matches, and synchronize the flame-chart session selection without losing filter focus.
- Filter collected trajectories and local sessions by activity windows, forward the selected range to session logs, and group sub-agents by their collected parent while keeping orphans visible.
- Expose `Http2TrackingState` and parser tracking helpers to distinguish untracked connections, clean frame boundaries and incomplete frames; clear stale HTTP/2 state when a reused connection begins HTTP/1.

### Security
- Do not follow redirects in health probes: treat local 3xx responses as answered without making outbound requests or misclassifying redirecting agents as hung.
- Scrub URL login tokens even when login fails, refresh authentication status after login, and redirect mutating Dashboard requests to login on 401.
- Do not display negated or failed security verdicts as successful; retain nonblank fallback details and reject invalid timestamps instead of crashing timelines.

### Fixes
- Preserve streamed Gemini tool calls, tool definitions, sampling settings, model and response IDs, signatures and raw SSE endings; correlate response IDs even when encoded JSON contains spacing.
- Recover truncated SSE usage and model fields, scope partial-usage recovery to the correct call, and complete SSE streams framed by Content-Length.
- Recover terminal OpenAI Responses messages, reasoning and sibling tool calls on live, drained and non-streaming paths without duplicating previously streamed output.
- Exclude stored Chat Completion reads, metadata updates and deletion from inference, pending-call, token, audit, GenAI and resource accounting while retaining POST inference creation.
- Retain interleaved Claude usage exactly once, preserve Codex baselines across missing/null usage and rollout tails, and accumulate retried Cline step usage. Retry unreadable Cline sidecar files and handle null Hermes columns and usage.
- Preserve answer/result completion timestamps and grouped activity, use Step end times for performance accounting, and keep tool-failure/retry ordering even when timestamps are absent.
- Count ATIF tool-definition tokens separately from system prompts, normalize trace-detail totals, and preserve provider patch-call outcomes and nullable Tokenless statistics IDs.
- Do not let auxiliary or failed calls corrupt prompt-cache comparison chains; support cache diagnosis on historical read-only GenAI schemas.
- Persist optimization trajectories through a writable store, read legacy optimization, audit, AW-audit, interruption and trajectory schemas without migrations, and do not cache failed LLM preference queries.
- Preserve independent collected-session results and search fallbacks when eBPF queries fail, open collected ATIF after capture-export errors, and distinguish duplicate sibling/session aliases correctly.
- Classify Hermes children and converter-described sub-agents consistently, exclude Codex children from human preferences, scope tool-observation rounds correctly, and ignore injected user steps in rounds and triage.
- Preserve snapshot time ordering, restart stale snapshot pagination, classify snapshot request errors, retarget causal analysis on sub-agent selection, and clear stale security/enforcement data on read errors.
- Retire obsolete removal and preview reads, reload agents when ranges change, reset missing skill-metrics agents, and clear custom models on provider switches.
- Preserve resolved interruption state and deduplicate crash exports; apply exit handling to all tracked agents, including DNS-tracked processes.
- Cover existing descendants through verified namespace-local policy targets, retain active policy revisions and bind scans to the current protection draft. Verify held file identities and report identity gaps without deleting state owned by a reused PID.
- Keep proc-map paths and non-UTF-8 proc entries readable, skip directories during session discovery, and preserve negative SSL detection caches across detach; retry unreadable plaintext-tap probes.
- Preserve repeated HTTP/1 content codings and HTTP/2 split-frame routing, keep quoted probe separators intact, and treat probe invocation errors as failures.
- Prevent stale asynchronous UI reads from restoring obsolete selections, previews or timelines; clipboard fallback restores focus and reports success only after a successful copy.
- Strip injected system-context tags without consuming genuine content, and ignore prose brackets when extracting JSON.
- Make resource reports robust to nullable fields, malformed CSV and manifest/config types, and decoder-limit failures in batch analysis; align capacity-search and soak QPS.

### Build and compatibility
- Repository builds install DSH plugin dependencies from the committed pnpm lockfile using frozen installs (pnpm 11.25.0), then explicitly compile the plugin.
- Configuration schema remains 6; C FFI signatures and event layouts, the three-RPM split, and the plugin weak dependency are unchanged.
- Namespace-aware protection still requires verifiable process/file identities and bounded preflight checks. Mounts created after binding do not automatically inherit protection; bind inner processes after their mounts exist.

## 0.17.1

### Features
- Import public AW execution audit in the Linux `serve` process with `--aw-binary` and `--aw-audit-state-dir`, and query the private projection with `agentsight aw-audit`. Immutable execution objects and chain cursors are committed together; import reachability is reported separately from the last successful check.

### Security
- Create the configuration-encryption salt atomically with owner-only read permissions, reject symlinks and FIFOs on reads, and coordinate creation on filesystems without hard-link support.
- Treat leading-dash fact-check symbols as literal grep patterns and constrain file/path checks to the repository, including symlink resolution; skip blank symbols and accept contained absolute paths.

### Fixes
- Pin shared SSL images through the observed process namespace and verify their mapping identity, so the original process exiting during attachment cannot invalidate the remaining probes. Keep startup warm-up probes across process exits and refresh replaced launchers.
- Preserve Gemini `modelVersion` and `responseId` in drained SSE streams, fall back when primary fields are empty, clamp unindexed candidates to the merged length, and label non-streaming Responses usage as OpenAI.
- Fold SSE usage before continuation buffers reach their cap, preserve authoritative Anthropic `message_delta` usage against stale prefixes, and propagate folded usage through delivery analysis. Recover unterminated or newline-terminated unframed tails and decode stacked SSE content codings.
- Key Anthropic content blocks by stream index, bound block indices, preserve native tool calls on empty chunks, avoid duplicate tool enrichment, and normalize empty tool-call/result IDs.
- Preserve request bodies across split HTTP/1 headers and interim 1xx responses, count pending body bytes in retention, and flush them on incomplete-header abandonment.
- Defer HTTP/2 stream retirement until END_STREAM header/trailer continuations finish, and reset stale HPACK state when oversized continuations are dropped.
- Apply late provider usage semantics and normalize exclusive cached prompt totals in ATIF final metrics; retain real cached usage and final-prompt hints in recorded optimization roots.
- Keep newer activity polls and completed manual evaluations from being overwritten by older reads; treat non-object evaluation fields safely and use cached request JSON when a parsed request is absent.
- Reapply reuse-review filters after decisions, retire reads started before a decision, clear failed audit-list snapshots, and reset selection mode when toggling pending rows.
- Preserve confirmed storage saves when a follow-up usage refresh fails, preserve keys edited during a save, and report clipboard fallback success only when copying succeeds.
- Resolve external sub-agent references with empty or explicit trajectory IDs, preserve marker-named project directories, and retire stale analysis runs on history navigation.
- Restrict resource-timeline evidence to protocol tool responses and call IDs instead of matching result-shaped JSON inside unrelated payloads; retain legacy boolean and `[` commands.
- Use all active bindings for global capacity checks, retain trusted targets from the activation preview, and keep structured directory-tree denials from poisoning runtime health.
- Scope enforcer subscription cleanup by registration generation so an old unsubscribe cannot close a replacement stream; preserve containment compare-and-swap timestamps when recording blocked evidence and align clamped violation offsets to page boundaries.
- Stop and join FFI worker threads before closing eventfd, and deliver drained `CleanExitPartial` LLM calls to FFI even without SQLite. C FFI signatures and event layouts are unchanged.
- Deduplicate default and explicit logtail exporters by kernel file identity, drain pending handoffs, and retain exporter registration across reactivation.
- Resolve relative configuration and PID-file paths before daemon chdir, and clamp out-of-range purge cutoffs consistently in token, HTTP and token-consumption stores.
- Trim agent filters consistently in cache and GenAI queries, and make empty cache CLI filters match the API.
- Isolate temporary-input and cleanup failures to individual batch-analysis sessions rather than aborting remaining work or discarding completed results.
- Reject malformed campaign QPS/repetition values, skip malformed k6 metric names with diagnostics, group reports by recorded QPS, honor SVG point limits, and fit RSS trends from all samples.
- Count benchmark losses across counter resets, attribute probe drops by phase, and report unavailable capacity attribution when a positive counter series disappears instead of treating it as zero loss.
- Associate DateTimePicker labels with their inputs for accessible time selection.

### Performance
- Bound rolling RSS window lookups without changing the sample-based trend calculation.

### Upgrade notes
- AW audit import is optional, Linux-only, and must run as the owner of AW state using an absolute path to a trusted AW executable. The private `aw-audit/audit.db` projection has a 64 MiB main-file cap; regular retention does not prune it.
- Preserve the existing `.secret_salt` with encrypted configuration when upgrading or rolling back; this release does not require a configuration-schema migration (schema remains 6).

## 0.17.0

### Breaking changes
- The Rust library removes `AnalysisResult::Http(HttpRecord)`. Match `AnalysisResult::HttpContext` and read `.http` instead. `HttpContext::new` remains available and fields stay public; C FFI signatures and event layouts are unchanged.

### Features
- Add prompt-cache diagnosis through `agentsight cache`, `GET /api/metrics/cache`, and the Dashboard: report token-weighted hit rates, field coverage, low-hit causes and baseline comparisons. Cost estimates require all four caller-supplied prices; one window covers at most the newest 20,000 calls.
- Add directory-tree read protection through `POST /api/enforcement/file-read-bindings` with `kind: directory_tree`, covering regular files created, replaced or moved into the tree after Apply.
- Show workspace snapshots at ATIF Steps and round boundaries, compare file changes, and offer explicitly confirmed guarded restore through authenticated workspace snapshot APIs. AgentSight invokes the local ws-ckpt CLI; restore is disabled by default and trajectories remain available when snapshot support is unavailable.

### Fixes
- Self-verify scanned static SSL offsets before caching them and rotate response-only write candidates. Retain early request evidence across delayed process discovery without replaying it onto reused PIDs or new candidates, and reject changed or missing binaries before rotation.
- Pre-attach Claude Code and Codex binaries found on `PATH` at startup to capture short-lived agents' first request. Preserve the shipped table's handshake probes, clear verification state when probes detach, and allow a late request to verify the final candidate after its warning.
- Restore the RFC 7541 HPACK static table ordering, including `cookie`, so HTTP/2 captures that start mid-connection retain the encoded header names instead of shifting names such as `host` and `user-agent`.
- Preserve command and file identities in cost-ledger action signatures for Codex `exec_command`, argv-form `local_shell_call`, `script` tools and `filePath` edits, avoiding false repeated-action reports for distinct operations.
- Keep audit processes and their descendants visible when historical PID reuse creates parent cycles in the displayed process tree; raw audit evidence remains unchanged.
- Treat copied request history as input rather than new agent executions in recorded analyses, so JSON-repair requests do not inflate call counts and independent requests do not accumulate each other's context.
- Adopt existing host-visible descendants when installing enforcement bindings, retain surviving reparented children, and report `Degraded` when coverage is partial or cannot be confirmed.
- Resolve child PID namespace targets, accept nsfs mount roots, and pin guarded ancestors through the target root for file guards such as systemd PrivateTmp.
- Recover incomplete terminal Responses output and drained custom tool calls; preserve late tool results across conversation changes, declared batch outcomes, Gemini tool input and reasoning tokens, and null Anthropic SSE usage.
- Deduplicate repeated Gemini function calls on live and drain paths, stop JSON at its document boundary, and honor chunked request framing even when a Content-Length is also present.
- Restore token-burn and similarity loop detection without treating whitespace-only output as meaningful activity.
- Keep preference turn cutoffs, complete system snapshots, nested optimization dimensions, cached usage and tool dispatch timing accurate; do not treat label decisions as fresh trajectory evidence.
- Resolve trace IDs in the served database, return 413 for oversized JSON bodies, bound detail savings windows, and number turns past records without a call ID.
- Accept BOM-marked ATIF input, validate embedded step IDs, follow changed ATIF URL targets, preserve settings changed during concurrent saves, and keep resolved interruptions hidden.
- Tolerate unavailable causal history and report step-scan truncation only when another matching step exists.
- Reduce repeated enforcer-absent diagnostics and stream calibration database rows instead of collecting them all in memory.

### Performance
- Reserve 1 KiB ring records for small TLS events without truncating larger records, and pace WAL checkpoints and capture scheduling while retaining capacity for deferred delivery and retries.

### Upgrade notes
- Directory-tree reads require `agent-file-guard`, BPF LSM and `directory_tree_read_protection: true`. Apply rejects existing file mappings, multiply-linked files and trees exceeding 100,000 entries. Directory listings, unbound processes' later hard links, and io_uring/AIO are outside the coverage guarantee.
- Enforcer activation layout and pinned profile markers changed; upgrade the client and enforcer together and allow incompatible pinned engines to be reinstalled.
- Workspace snapshots require a compatible local ws-ckpt CLI and daemon. Enable restore explicitly only when wanted; queries and restore require Dashboard authentication even over loopback.

## 0.16.2

### Fixes
- Capture the first TLS call of warm agents such as Claude Code: ship static SSL offsets for Claude Code 2.1.301, 2.1.319 and 2.1.322, reuse offsets learned from earlier scans across restarts (stored as `ssl_offsets_learned.json` in the storage directory), and drain every finished scan result per tick.
- Keep active SSE responses under memory pressure: reject new HTTP/1 flows and HTTP/2 streams at the byte budget instead of evicting the oldest retained flow. This fix reached `main` just before the 0.16.1 version commit, but the `sight/v0.16.1` tag and its packages do not contain it, so it first ships in 0.16.2.
- Record Gemini prompts blocked by `SAFETY`, `BLOCKLIST`, `PROHIBITED_CONTENT` or `IMAGE_SAFETY` as `safety_filter` interruptions, count Gemini tool prompt tokens as input, and preserve Gemini wire tool IDs.
- Export tool results that Anthropic server tools return inline in the same response, and retain Codex tool completion times at the end of a rollout.
- Replay changed system prompts in order in cost analysis instead of summing every snapshot, and count backtracks from argv-form Codex shell calls.
- Invalidate cached causal analyses when a session gains a new round.

### Docs
- Correct the 0.16.1 note on ActPlane: policies still apply in a container's default PID namespace; only block policies without an active BPF LSM are rejected.

## 0.16.1

### Security
- Stop trusting every loopback request: the dashboard skips authentication only for same-origin requests to a loopback host, and both `serve` and the macOS local viewer restrict CORS to their own origin, so a visited web page can no longer read sessions, trajectories or security events through `127.0.0.1`.

### Features
- Resolve the init-namespace identity of targets inside PID namespaces: enforcer map operations, tracepoint holders and events use kernel PIDs, and inode-only paths resolve through the target root.
- Discover Cline sessions in the trajectory collector, pair Cline usage with its response, and refresh usage that Cline saves after a task finishes.

### Changed
- The `agentsight` compatibility RPM recommends the matching `agentsight-plugins`, so a default `dnf install agentsight` also delivers the DSH plugin resources.
- ActPlane rejects block policies when the BPF LSM is not active, before mutating BPF state.

### Fixes
- Capture Claude Code builds again after Bun's 2026 BoringSSL rebuild reordered the SSL functions; reattach SSL probes on each new PID and retry SSL libraries that load late.
- Raise the memlock limit before loading probes, so 5.10 vendor kernels no longer fail every probe with `EPERM` in containers.
- Persist file-delete audit evidence, label denied file operations as blocked, scope the evidence link to the filtered agent, and warn on exec patterns that can never match.
- Discover Qoder CLI launched through Node with one V8 flag, decode overlay mount paths, read non-UTF-8 process names, and probe the IPv6 loopback for health ports.
- Read streamed Anthropic tool results; preserve Gemini text parts and project metadata, canonicalize and normalize Gemini request contents, and fold Gemini thinking tokens into partial usage.
- Match Codex command outcomes, scope reasoning replay suppression, count tools in raw fallback token estimates, discount prompt edits for cache hits, and bound decoded HPACK block bytes.
- Keep collected results without an owner, collected and local completion times, local tool outcomes and shell output, recorded dispatch timing, and complete command evidence for accuracy checks.
- Show and analyze replayed user observations, strip injected tags in local sessions, keep useful single-step sessions, isolate optimization session roots, and report local label-store errors.
- Order and distinguish repeated preference turns, fold evaluator outcome variants, validate citations against the prompt, reject stale model judgements, and accept semantic ranking envelopes.
- Harden claim extraction for embedded JSON, bracketed lists, paths, URLs, Markdown references and semicolon-delimited values; skip verified rows in the triage window.
- Stop the causal probe from loading whole response bodies into memory, sanitize causal attribution errors, keep concurrent analysis artifacts, order the savings strategy breakdown, and reject negative batch limits.
- Clear stale interruptions on completion, exclude tool work from user idle time, and deduplicate crash backups by conversation.
- Retry a busy WAL conversion, prune legacy evaluation tables, preserve config symlinks and modes, replace optimize configs atomically, read BOM-marked optimize configs, keep a rejected config from applying, and degrade `serve` instead of aborting on malformed JSON.
- Guard dashboard settings saves until the configuration loads, validate trajectory labels before querying the store, and build Linux-only targets only on Linux.

### Performance
- Run static SSL signature scans on one paced background worker instead of the capture event consumer.
- Cache, index and borrow claim extraction fast paths.

### Docs
- Document container target identity, the EPERM denial invariant, and the Chinese build-all note.

### Upgrade notes
- The default configuration adds a `QoderCLI` rule `["*node*", "*", "*qodercli*"]` for Node launches with one V8 flag. Existing `cmdline` sections are kept as they are on upgrade; add the rule manually to discover such launches.
- With weak dependencies enabled (the dnf default), upgrading or installing `agentsight` also pulls `agentsight-plugins`, which requires `nodejs >= 22`; exclude it with `--setopt=install_weak_deps=False` when the DSH integration is not wanted.

## 0.16.0

### Breaking changes
- Model aliases that resolve to the same tokenizer share one cache slot; automatic aliases no longer appear as separate low-level registrations.

### Features
- Add secret-file read protection: an enforce-only template stops a selected agent process tree from reading explicitly configured secret files, exposed through a dedicated HTTP route.
- Observe Qoder CLI gateway calls and record prompts, tools, session IDs and token usage; the schema 6 default configuration adds Qoder discovery and gateway rules for new installations (upgrades need a manual step, see Upgrade notes).
- Add a Cline session parser to the trajectory collector.
- Sort token savings sessions by the displayed metrics; CSV export follows the visible order.

### Fixes
- Keep Codex shell calls in requests, answers and streams, retain Codex result ownership, and include last-only Codex usage tails.
- Open listed Gemini sessions, isolate Gemini tool responses, count Gemini reasoning tokens, read the generation config, classify the remaining stop reasons, and clear rewound Gemini snapshots.
- Read null Anthropic usage, SysOM response envelopes and tool_use snapshots, DeepSeek resource stops, and skip Responses sub-endpoint usage while labelling Responses and native operations.
- Flatten null tool outputs and results to empty, decode block arrays encoded as strings, and preserve string assistant replies, native stop strings and unknown risk reason text.
- Retain unmatched batch results, batch tool completion times, recorded identity in batch exports, and local session usage.
- Isolate concurrent storage writes and write agent configuration atomically.
- Bound LLM HTTP request attempts with per-attempt timeouts, gate the LLM preferences query, guard optimize endpoint retargeting, and serve non-object trajectories intact.
- Merge overlapping inference windows, measure structured triage messages, require complete RSS evidence, correct signed RSS trend claims, reject nonfinite capture timings, and guard the token-limit ratio against a zero cap.
- Report process termination status, replay interrupted recovery phases, canonicalize exported result IDs, and share tool-failure precedence.
- Keep a tool result the provider declared successful instead of re-judging it from the result text.
- Keep the parsed file path in the post-edit format hook when the payload carries non-list `edits`, so formatting is no longer silently skipped.
- Reduce the `recvfrom` SCM_RIGHTS eBPF stack usage below the verifier's 512-byte limit in the x86_64 and aarch64 enforcer objects.
- Make the endpoint match-nothing sentinel unreachable in the policy compiler.
- Reset the causal panel when the identity changes.
- Harden benchmark campaigns: tolerate partial artifacts, count only usable checks, skip recovery records that cannot be grouped, treat a null evaluation block as a failed gate, stop tracer and server process groups, and make `test.sh` exit non-zero on failures.

### Docs
- Document LLM query authentication in the dashboard guide.

### Upgrade notes
- Configuration moves from schema 5 to 6. The upgrade merges top-level sections only: sections already present, such as `cmdline` and `https`, are kept as they are and do not receive new default entries. A configuration carried over from 0.15.3 therefore lacks the Qoder CLI rules; to observe Qoder CLI, add `cmdline.allow` entries with `agent_name` `QoderCLI` for `["qodercli*"]`, `["*/qodercli*"]`, `["*node*", "*qodercli*"]` and `["*node*", "*", "*qodercli*"]`, and add `*.qoder.sh` to the `https` rules, as in the shipped default `src/agentsight/agentsight.json`.
- The pre-upgrade file is saved beside the active configuration as `<file>.bak.<timestamp>`, for example `/etc/agentsight/config.json.bak.<timestamp>` for RPM installations.
- The enforcer map layout changed, so stale pinned engines are reinstalled on upgrade rather than reusing incompatible pins.

## 0.15.3

### Fixes
- Preserve final token usage in cost analysis and scope final answers to the latest turn.
- Preserve ATIF developer instructions and recorded tool completion times.
- Decode stacked HTTP content codings and keep missing throughput measurements unknown.
- Preserve Hermes fallback call identity and clear empty Hermes histories.
- Cover legacy guards in write-access preflight and close file-guard content-loss entries.
- Validate resource capture quality before accepting benchmark results.

### Changed
- Keep ANOLISA discovery contract ownership in the distribution.

## 0.15.2

### Features
- Enforce structured file-protection policies: classify policy paths, lower them into map entries, apply them, and enforce structured kernel deletion, rename/exchange, and ordinary file writes.
- Advertise structured file protection as a capability.

### Changed
- Choose the runtime and DSH integration separately using the core and plugins RPMs: `agentsight-core` owns programs, configuration and services; `agentsight-plugins` holds the DSH integration; `agentsight` remains as a compatibility package that depends on the exact-version core.
- Programs install to the system binary directory, and `make install` consumes prebuilt files without activating services. (BREAKING)

### Tests
- Cover structured policies end to end and assert matched file guard audit rules.

## 0.15.1

### Breaking changes
- Unify file installation: `make install` now installs prebuilt files without activation, `make install-core` and `make install-plugins` select programs, configuration and services or native host integration resources, local installation defaults to `PREFIX=/usr/local` with an empty `AWPRJ`, and `DESTDIR` only prepends the packaging root. `make build` still compiles components through the root Makefile.

### Features
- Enforce structured file protection: activated policies deny `unlink`, `rmdir`, boundary-crossing rename and exchange, and ordinary `write`/`pwrite` on protected regular files, with denial events naming the operation. Truncate, `O_TRUNC`, shared writable mmap and dynamic mounts stay out of scope, and no content-immutability guarantee is claimed.
- Accept structured policies through ActPlane in enforce mode and report four supported structured capabilities in the health response; the integration guide now documents ordinary-write and Apply stability limits instead of blanket rejection.
- Add the structured file-protection policy contract behind the above: normalized protections, static and re-resolved protected topology, race-safe path resolution, legacy `path_rename` hook support, self-owned policy activation and detach, transactional policy map staging, policy generations in pinned maps, and a structured policy map ABI.
- Add resource limit checks.

### Changed
- Choose the runtime and DSH integration separately using the core and plugins RPMs.
- Split RPM file ownership into `agentsight-core` and `agentsight-plugins`; core owns service resources and installs independently.

### Performance
- Cache GenAI identifier hashes, vectorize SSL executable scans, and stream capture database queries.

### Fixes
- Explain file guard activation, report file guard capability, and validate file protection boundaries.
- Ship per-architecture BPF objects so the enforcer payload follows the build target.
- Attach SSL uprobes earlier to catch the first TLS connections, add verified Codex TLS offsets, and bound unknown process registration.
- Preserve partial Qoder batch usage, usage-only batch records, bare JSON SSE usage, and the last usable batch usage.
- Honor successful Gemini tool calls, retain Gemini function responses, and replay Gemini session previews.
- Retain local session identity, attach local replies to their calls, disambiguate echoed tool call IDs, and compare complete repeated turns.
- Preserve user config on schema migration and make session controls accessible.
- Report cleanup errors from a failed activation without losing the original compile or kernel failure classification.
- Keep partial campaign reports and worker results, lock resource build publication, reject impossible benchmark metrics, preserve missing drop counters, bound recovery evidence by phase, and verify executed regression commands.

### Upgrade notes
- The enforcer control protocol moves from v4 to v5 and is not backward compatible: a 0.15.0 client paired with a 0.15.1 enforcer has every request rejected as `UnsupportedVersion`, including health checks. Upgrade the client and the enforcer together.
- Full and agent-file-guard upgrades replace stale v4 hook layouts instead of silently accepting unenforced ordinary-write policies.
- Review the installation targets above before rollout: `make install` no longer activates what it installs, and deployments relying on the previous single-target behavior must call `make install-core` and `make install-plugins` explicitly.

## 0.15.0

### Features
- Discover Gemini CLI JSONL chats under `~/.gemini/tmp/<project>/chats/` in the trajectory collector and local viewer, including sub-agent transcripts and project names; the viewer also opens legacy whole-file chats. Sub-agent composite IDs do not link back to the parent row.
- Add `--stats-only` to the standalone `analyze` CLI and batch-analysis wrapper for local `perf`/`cost` statistics without API credentials or LLM requests; `accuracy --stats-only` is rejected, and omitting the option retains model-backed analysis.
- Expose the probe-independent `PipelineCore` Rust library API for parsing, correlating and analyzing events without attaching probes, and re-export `HttpContext` as `agentsight::analyzer::HttpContext` so library callers can name the HTTP data carried by `AnalysisResult::HttpContext`; existing command syntax and capture behavior are preserved.

### Fixes
- Bound the Tokenless savings numerator by the request window when timestamps are available, excluding older optimizations when the Dashboard range narrows. Legacy local `stats.db` tables without `timestamp` retain all matching records, so their savings can still include out-of-window optimizations.
- Count Tokenless records with a missing, null or upper-case mode as applied savings; only dry-run records are excluded.
- Keep Anthropic server-tool and MCP tool calls, including their arguments, when a stream is reconstructed after the connection drains.
- Treat a tool result that opens with a JVM or SQL exception as a tool failure in conversation grading and interruption detection, matching the grounding classifier.
- Preserve non-streaming Anthropic, Responses, Gemini and legacy-completion answers and tool calls in token breakdowns instead of reporting zero output.
- Preserve Gemini prompts, answers, tools and finish reasons when building calls from parsed messages without raw HTTP bodies.
- Render the DeepSeek Harness `agentsight_status` tool result through text content blocks so the host and model receive the validated status.
- Detect SSL symbols in Python executables and shared libpython images for the existing TLS capture path; retain retryable image reads and startup error causes.
- Reject fault attempts that were not fully delivered instead of reporting a passing benchmark campaign. (#8890)
- Recover interrupted benchmark campaigns by validating resume checkpoints, archiving unusable results and atomically replacing checkpoints. (#8857)
- Reject invalid benchmark time controls before network/file operations and prevent PID reuse from corrupting process-survival and resource evidence. (#8889, #8856)
- Preserve literal capture-database paths containing URI punctuation and valid JSONL records around damaged lines, with warnings for discarded records.
- Treat missing or invalid recovery observations as gaps, reject invalid final drop counters, and report unproven recovery gates instead of claiming an improvement.
- Read modern h2load request-latency summaries correctly, preserving mean, median, p95 and p99 without borrowing fields from adjacent rows.
- Restore the macOS release builds so the published 0.15.0 artifacts include the macOS package.
- Publish benchmark campaign artifacts atomically so an interrupted run cannot leave a partially written manifest.

### Performance
- Compute benchmark latency percentiles from one sorted snapshot and release unused fallback samples to reduce long-run work and memory use. (#8888)

### Docs
- Flatten the user manual layout.
- Move the integrated ANOLISA container image sources from `docker/` to `distribution/docker/` and update the AgentSight deployment guide's entrypoint path; CLI syntax, image tags and container behavior are unchanged.

## 0.14.3

Combined release notes for the 0.14.2 and 0.14.3 release work. Previously shipped fixes recorded in 0.14.2 are identified separately below.

### Features
- Add read-only Hermes `state.db` trajectory collection and Claude SDK session discovery, including tool-result matching by call ID. (#8713)
- Add Gemini CLI chat-file conversion to ATIF, including legacy JSON files and replay of conversation corrections; automatic discovery of `~/.gemini` chat files is not included. (#8801)
- Add type, state and agent filters to interruption queries where applicable, agent-scoped summary totals, and JSON output for interruption resolution.
- Add batch ATIF export without analysis and configurable parallel batch analysis.
- Add `token --db`, `summary --tokenless-db`, and per-agent metrics in JSON for offline queries and scripts.
- Add remote Tokenless statistics, refresh savings before queries, and count only savings from applied transformations.
- Add daily skill-hotness reporting and RSS/CPU benchmark metrics.

### Performance
- Reduce capture overhead and database work, stream batch JSONL conversion, and reuse benchmark metric snapshots.
- Add cooperative CPU pacing through `runtime_limits.cpu_budget_percent` (default 25% of one logical CPU; `0` disables pacing) and increase the default connection capacity from 32 to 128.

### Fixes
- Resolve gateway prefixes, vendor names and dated model aliases to usable tokenizers, including Gemini 2.5/latest/preview, GLM 4.5, Qwen 3.6, Kimi K2, GPT-5, and OpenAI audio/realtime families.
- Preserve response text, reasoning, refusals, server-tool blocks and stop reasons across Anthropic, Gemini, Responses, OpenAI-compatible, GLM, Codex and DashScope providers, including incomplete, filtered and non-streaming responses.
- Count streamed, cached and replayed token usage without duplication; retain complete token observations and fall back to raw-token counting when template rendering fails.
- Keep parallel tool calls and results associated by choice and call ID, preserve partial tool inputs, and report tool outcomes and first-output timing accurately.
- Preserve pending SysOM metadata and session attribution; retain main sessions, reasoning-only steps and parallel tool results during batch conversion, and isolate individual analysis failures.
- Keep slow TLS handshakes from blocking new connections, isolate cancelled HTTP/2 streams, preserve final headers after interim HTTP responses, and report HTTP/2 first-token latency.
- Include custom `serve --db` files in the storage budget and support BOM-prefixed storage, optimization and Tokenless configs.
- Require credentials for storage settings and LLM-spending endpoints, use the Agent Security V2 socket, handle IPv4-mapped rule addresses, and bound Agent Security response lines.
- Keep collected trajectories inspectable without GenAI records, refresh audit filters and trajectory savings, preserve UTF-8 previews, and retire stale model labels when content changes.
- Improve session search, preference counting and causal evidence matching; distinguish handled tool failures from unresolved failures and require continuous evidence for recovery claims.
- Record idle-agent OOM interruptions without duplicate kill reports, preserve truncated-turn state, and handle malformed counters, missing CPU measurements and failed reads explicitly.
- Reuse the global Prometheus recorder and initialize metrics before workers; skip Python executables during static-SSL probing.

### Previously shipped fixes recorded in 0.14.2
- Preserve calls with no response body when an agent exits, and keep recap-only sessions inspectable with correct analyzer-row classification and per-session aggregates. These fixes were already present in 0.14.1 and are included here for the combined release summary, not as new 0.14.3 behavior. (#7271)

### Upgrade notes
- Review CPU pacing and connection limits before rollout; explicit existing connection limits are preserved, and CPU pacing is a cooperative target rather than a hard quota.
- Scripts changing storage settings or invoking LLM-spending endpoints must supply credentials. Trajectory collection remains opt-in; Hermes collection requires access to its database and WAL files.

## 0.14.2

### Fixes
- Record previously shipped fixes for calls with no response body at agent exit and recap-only session inspection, analyzer-row classification and per-session aggregates; the code was already included in 0.14.1. (#7271)

## 0.14.1

### Features
- Accept `--db` in the query commands. (#7478)
- Content-probe unknown executables for static BoringSSL, with negative caching of misses.
- Support explicit prebuilt targets and build prebuilt agentsight artifacts in CI.

### Fixes
- Map OpenAI, Claude, Qwen3, InternLM, Baichuan, phi-3-small and yi-9b-chat model names to real, loadable tokenizers.
- Parse Gemini streaming responses, honor final Anthropic usage, fold whole-message chat SSE snapshots, and parse CR-ended SSE lines. (#7329, #7193, #7398)
- Aggregate HTTP/2 responses that finish before the request, cut chunked terminators only at line boundaries, and honor previously inert HTTP config options. (#6562)
- Keep unindexed and nameless tool calls apart, match late results by tool call, and retain mixed tool results. (#7385)
- Exempt trusted sinks by address, let exec wildcard basenames match any command, and map every legacy rule verb to an enforcement mode.
- Preserve numeric JSON keys, null payload members, evidence numbers, and full cost signatures; keep every skill in reports and tolerate null agent names in CSV export. (#7451, #7032, #7403, #7413)
- Treat CJK punctuation and pipes as literal delimiters, and keep health reporting working with a pre-epoch clock. (#7488, #7479, #7239)
- Merge case-variant agents and models across filters, token breakdowns and model series. (#7456, #7184)
- Isolate SQLite maintenance, serialize opt-store migration, and warn when purge stalls within the size limit.
- Bound payload memory lifetimes and the protection scan directory. (#6781)
- Harden audit windows, ATIF token totals and session ids, containment snapshots, and grounding evidence matching. (#7326, #7467)
- Fix dashboard pagination, ranking refresh, cached-only step metrics, idle gaps, and timestamp precision. (#7183, #7093, #7091, #7089, #7095)
- Let recap-only sessions materialize, retain captured session children, and split analyzer call kinds.
- Gate server-only modules behind the server feature.

## 0.14.0

### Features
- Unify SQLite storage under one configurable total cap (default 2200 MB); the largest databases are trimmed first and the cap is re-read without a restart.

### Fixes
- Preserve and correctly count streamed content, reasoning, tool calls, response IDs, finish reasons, and token usage across Anthropic, Gemini, Codex, and Responses providers.
- Make agent discovery, trajectory filtering, reuse labels, semantic search, dashboard metrics, savings, and interruption aggregates more accurate and robust.
- Harden enforcement, credential discovery, IMDSv2 access, BPF polling, process restart, OOM detection, and audit/event validation paths.
- Make SQLite maintenance, storage budgeting, UTF-8 handling, SSE/HPACK parsing, and time handling resilient to malformed or edge-case input.
- Support legacy kernel enforcement, wrapped inode guard labels, legacy function-call tool requests, and additional process/file reference formats.

### Tests
- Expand provider, SLS, trajectory, dashboard filter, storage-budget, and enforcement regression coverage.

## 0.13.1

### Features
- Add JSON output and graceful CLI errors.

### Fixes
- Resolve namespace PIDs to host PIDs with an init-namespace self-check. (#3041)
- Honor the RUST_LOG regex in the main logger. (#3186)
- Add inode guard support for file-delete-guard on 5.10/6.6 kernels.
- Drop the trace_id alias in the traces list. (#3261)
- Fix a stale file descriptor in the enforcer ringbuf consumer after mmap advance.
- Harden credential discovery.
- Pin the drain trigger to membarrier.
- Add a token-plan provider preset.
- Recover empty tool_call names from request tool definitions.
- Log semantic-search degradation causes. (#3443)
- Harden the SQLite lifecycle.
- Map qwen3.8-max to its tokenizer. (#3409)
- Restore `agentsight-enforcer` automatically when an upgrade leaves a stale enforcement layout, so file-delete guard and enforcement health do not require manual cleanup. (#3445)
- Keep an application's process tree under policy when its binding is recreated. (#3370)
- Reject unsupported event filters on audit cases instead of silently ignoring them.

## 0.13.0

### Features
- Add `GET /api/preferences` and `GET /api/preferences/export` to surface the
  working habits inferred from recent conversations (language, plan-first
  workflow, test expectations, correction patterns, tool leanings), with
  `/api/preferences/turns` exposing the user turns an analysis was based on.
  Analysis runs per request over `genai_events` on Linux or collected
  trajectories elsewhere, so there is no derived state to migrate or go stale.
- Add `GET /api/trajectories/steps` to find ATIF steps by derived category
  (`user_input`, `system`, `agent_message`, `thinking`, `tool_call`,
  `tool_result`), returning each hit with its neighbouring steps. Categories are
  multi-label because a single agent step can carry a message, reasoning, tool
  calls and observations at once.
- Label trajectories for reuse triage, let a person settle a trajectory's label,
  add the reuse-label review page, and gate search to serve labelled trajectory
  history.
- Add an inode guard for file-delete-guard on 5.10/6.6 kernels, with domain
  isolation, violation events, and startup cleanup.

### Fixes
- Initialize logging in the macOS `trace` path so trajectory collection failures
  surface instead of being silently dropped.
- Add a token-plan provider preset.
- Fix a stale fd in the enforcer ringbuf consumer after an mmap advance.
- Drop the trace_id alias in the traces list. (#3261)
- Honor the RUST_LOG regex in the main logger. (#3186)
- Resolve namespace PID to host PID with an init-ns self-check. (#3041)
- Add the conversation_id column before its index. (#3378)

## 0.12.1

### Breaking
- Align kernel event timestamps by calibrating BPF monotonic clocks against realtime instead of container uptime. Historical wall-clock steps for events queued at the time cannot be reconstructed; already persisted records are unchanged.

### Features
- Capture rustls plaintext for cosh-ng and attach the cosh plaintext tap by name. (#3191)

### Fixes
- Stop counting cached tokens twice in token totals. (#3081)
- Stream the static SSL pattern scan. (#3087)
- Shorten the SSL uprobe re-attach TTL to 30s.
- Assemble fragmented HTTP responses.
- Complete HTTP/2 streams when SSE ends, and record streaming calls that signal via request headers instead of a body flag. (#3147)
- Merge duplicate records when a long-running call completes after an idle snapshot.
- Retry startup database cleanup when the database is locked, and recognise structured oom-kill records during startup recovery. (#3135)
- Match the OpenClaw gateway launched with the --max-old-space-size V8 flag.
- Add agentsight-enforcer logging.

## 0.12.0

### Features
- Add `--no-ebpf` trajectory-only trace mode for environments where eBPF is unavailable.
- Support the DashScope/Bailian native protocol. (#2954)
- Add Kubernetes DaemonSet packaging. (#2976)
- Monitor agent resource usage. (#3005)
- Ground causal attribution in deterministic, re-checkable evidence. (#3011)
- Add an LSM-only agent file-delete guard profile and report its capability. (#2979)
- Add a vendored ABI guard, one-click audit protection, and Dashboard linkage. (#2775)

### Fixes
- Avoid cgroup OOM during database purge by skipping VACUUM. (#2916)
- Merge Anthropic SSE token usage across events. (#2920)
- Warn when the data directory is on overlay storage. (#2977)
- Resolve PID lookups through a configurable procfs root.
- Keep conversation counts scoped by session. (#3014)
- Preserve tool results for causal attribution.
- Synchronize ActPlane policy deltas and prevent fail-open enforcement. (#2979, #3016)
- Reject oversized enforcement file paths instead of truncating them.
- Extract container IDs from systemd cgroup driver layouts. (#2997)
- Recognize modern OOM-kill dmesg format. (#3001)
- Resolve the PID namespace before seeding BPF `cap_task` state. (#3022)
- Pin Dockerfile RPM package selection to `TARGETARCH`. (#3025)

### Docs
- Document `--no-ebpf` trace mode.

## 0.11.2

### Features
- Show historical agent activity. (#2817)

### Fixes
- Re-attach stale SSL uprobes after kernel-side consumer deregistration so capture self-heals without a restart. (#2792)
- Restart agentsight after an OOM kill. (#2925)
- Bound probe event channel by bytes to cap memory under event bursts. (#2925)
- Align CLI and dashboard with docs and de-duplicate the guide sidebar. (#2899)
- Trim oversized db by row fraction. (#2872)
- Trim interruption db to size limit. (#2823)
- Keep binding API state consistent. (#2794)

### Docs
- Expand the AgentSight user guide into task pages. (#2825)

## 0.11.1

### Fixes
- Keep null-session interruptions in breakdowns so per-session and per-conversation counts always sum to the total. (#2796)
- Add Bun SSL_do_handshake prologue pattern so Claude Code (Bun builds >= 2.1.113) LLM traffic is captured. (#2782)

## 0.11.0

### Changes
- Version bump for RPM packaging; no functional changes since 0.10.3.

## 0.10.3

### Features
- Add semantic search to the sessions list. (#2733)
- Add dsh plugin for DeepSeek Harness.
- Group agents by type in discovery.
- Add filtered_count to agent-health.
- Add /api/docs route inventory.
- Show LLM latency metrics in agent health cards. (#2586)

### Fixes
- Drop hardcoded minus on savings. (#2754)
- Classify analyzer calls as internal. (#2755)
- Return savings rates as fractions. (#2732)
- Match tool args in loop detection. (#2719)
- Probe companion components for dashboard capabilities. (#2696)
- Scope graceful reap to worker agents.
- Count no_port gateways as healthy in dashboard. (#2694)
- Print deadloop hint on fresh install.
- Reload config on SIGHUP.
- Fill provider and session_id in audit events.
- Demote decompress fallback to debug level.
- Exclude sftp-server from agent discovery.
- Correct copilot cmdline rule typo.

## 0.10.2

### Features
- Enforce size limits on sqlite stores. (#2644)
- Make dashboard UI bilingual (en/zh). (#2612)
- Add raw packaging for immutable release artifacts. (#2550)
- Add LLM latency metrics API. (#2578)

### Fixes
- Match latency agents case-insensitively. (#2590)
- Address latency metrics CI follow-ups. (#2583)

## 0.10.1

### Features
- Bootstrap dashboard i18n with preferred browser locale matching.
- Add agentscope framework to agent discovery rules.
- Streamline component onboarding docs and clarify service startup.

### Fixes
- Treat pause_turn as a normal SSE finish. (#2320)
- Keep tool_call name across SSE continuation deltas.
- Report pids in the observer namespace. (#2360)
- Validate enforcer RPM payload, preserve RPM staging targets, and suppress repeated enforcer errors.
- Wrap extractor errors in JSON envelope and classify store errors by variant. (#2417, #2418)
- Dedupe unavailable state and refine dashboard metadata sync.

## 0.10.0

### Features
- Add case containment lifecycle with policy handoff, no-gap replacement, dedicated API, and dashboard views.
- Add system audit protocol, event storage, dashboard, and extract audit service into a dedicated crate.
- Add ActPlane risk enforcement with enforcer service, hardened file controls, secure lifecycle, and risk enforcement dashboard.
- Convert Codex rollout JSONL to ATIF and cover Codex routing and tool calls with tests.
- Report process metadata on raw HTTPS events and carry it in the generic envelope.

### Fixes
- Keep turn open on tool-call stop and add user_message_count to turn.id bucket key.
- Stream-decode fragmented zstd SSE responses.
- Improve QwenCode trace data accuracy and add QwenCode allow rules to agentsight config.
- Keep session across cosh restarts.
- Map cosh session temporary file writes. (#2080)

## 0.9.1

### Features
- Rework optimization dashboard views and add detour-based cost waste analysis.
- Move agent health and interruptions to a dedicated dashboard page.

### Fixes
- Extract cache tokens for OpenAI (`prompt_tokens_details.cached_tokens`) and DashScope (top-level `cached_tokens`) responses, and extract real user query from cosh-ng adapter prompt template.
- Capture Claude Code launched via absolute path or node wrapper.
- Skip `agent_crash` detection on clean exit and flush deferred GenAI events on agent exit.
- Skip message parse for non-LLM paths.
- Encrypt optimization config API key.
- Show known agent rules.

### CI
- Pin eBPF build to clang 15 and use dedicated runner pools.

## 0.9.0

### Features
- Add optimization analysis workspace, APIs, persistent analysis history, and dashboard pages for accuracy, performance, and cost reviews.
- Add Qoder trajectory collection, ATIF v1.7 export, batch analysis tooling, and subagent trajectory navigation with topology-style views.
- Add command-line discovery rules for CoshNG and normalize LLM event attribution with command-line context.
- Add six new interruption types and fallback capture for unparsable LLM HTTPS traffic.

### Fixes
- Fix Anthropic SSE parsing, system prompt injection, and cache token accounting.
- Fix ATIF batch output to use the shared ATIF v1.7 schema and drop stale v1.6 paths.
- Fix optimization and trajectory collection edge cases, including stale conversation anchors and syscall tracepoint probe attach.
- Fix dashboard empty states, error banner wording, auth loopback handling, and session navigation behavior.
- Make raw HTTPS FFI output opt-in and skip duplicate SSE message parsing for OpenAI and Anthropic streams.

### Changed
- Group optimization dimension analyses under per-target run roots and represent parallel LLM calls as ATIF subagent trajectories.
- Slim and gate default SLS output so trace content is not uploaded unless explicitly enabled.

## 0.8.1

### Fixes
- Replace `lock().unwrap()` with poison-safe `unwrap_or_else` for mutex recovery.
- Correct SSL library attribution from aws-lc/BoringSSL to OpenSSL 3.x.
- Add Claude process name to BoringSSL classification.
- Preserve user config on schema migration instead of overwriting.
- Don't auto-overwrite invalid JSON configs; record process pid not thread tid in ns pid helper.
- Downgrade high-frequency event logs from debug to trace to reduce noise.

### Tests
- Expand unit tests for handlers, interruption store, and token store.
- Add poison-recovery tests for mutex `unwrap_or_else` changes.

## 0.8.0

### Features
- Add dashboard token-based authentication with file-only auth config.
- Add LAN/public IP address display and Chinese output in dashboard CLI.
- Add ECS security group guide and metadata integration to dashboard.
- Add conversation grader API and dashboard controls.
- Add `COSH_SESSION_ID` export for per-run session correlation.
- Auto-upgrade stale configs via `schema_version`.

### Fixes
- Fix Codex SSL capture and SSE token extraction.
- Fix false interruption signals.
- Persist idle streams and tool results to avoid snapshot loss.
- Detect SSE stream errors explicitly.
- Restrict `/health`, `/metrics`, and server auth to localhost/file-only config.
- Remove `hf-hub` git fork from default build dependency.
- Fix IMDSv2 token fetching, probe deadlines, and ECS metadata deduplication.
- Fix RPM build to copy `agentsight.json` into source tarball.
- Address clippy `single_match`, nested if-let, and architecture boundary issues.

### Tests
- Add dashboard mock HTTP and unit tests for coverage gate.
- Add `build_output` and `public_address` tests.
- Mark probe tests as `#[ignore]` for CI ECS runners.

## 0.7.1

### Fixes
- Improve severity labels and agent sidebar UX.
- Show all verdicts in the summary command.
- Sync component.toml version with package version.

## 0.7.0

### Features
- Add Codex CLI adaptation with three-tier SSL probe attach (symbol table → byte pattern → offset table) and cross-chunk SSE continuation buffer.
- Add security observability dashboard and server proxy for agent threat visibility.
- Add memory optimization with bounded event buffers, feature flags (`features.*`) and configurable runtime limits (`runtime_limits.*`).
- Add `container_id` to `AgentsightLLMData` for container-level attribution.
- Derive `session_id` from process environment variables and request metadata instead of message content.
- Add `call_kind` classification (chat / completion / embedding / tool_use) to GenAI semantic events.
- Add `--exclude` filter to `agentsight audit` CLI for noise reduction, and show non-streaming LLM calls in audit output.
- Add unified `agentsight summary` command for one-shot status overview.
- Enhance token savings page with baseline comparison, strategy breakdown, line-level diff highlighting and optimization tips.
- Upload skill metrics via SLS Logtail exporter.
- Improve agent health UX: role badges (P1/P2), TTL-based cleanup, process-ancestry grouping, and Session ID help tooltip.
- Filter client processes from health API to reduce dashboard noise.
- Add anolisa component contract for RPM lifecycle integration.

### Fixes
- Fix sslsniff BPF verifier rejection on kernel 5.15 and add BPF load tests.
- Fix traced_processes BPF map leak causing uprobe attach failure after long runtime.
- Prevent duplicate uprobe `Link`s by retaining inodes in `traced_files` on detach.
- Decode compressed (zstd/brotli) SSE streams so Claude Code and similar agents are fully captured.
- Harden compressed SSE decode against partial chunk boundaries.
- Extract token usage from non-streaming and HTTP/2 responses.
- Fix namespace PID usage in udpdns and tcpsniff probes.
- Strip `/proc/{pid}/root` prefix for uprobe attach in containerized environments.
- Implement tiered SSL and tcpsniff ring buffer reservations to reduce dropped events.
- Clamp before mask in filewrite/udpdns BPF probes; cap stdout payload to `MAX-1`.
- Change cgroup gate to OR semantics and add `trace_cgroup` FFI interface.
- Tighten SSE truncation detection and write pending row for deferred GenAI calls.
- Respect dynamic sysom path in SLS exporter mode selection; replace removed `sysom_logtail_path` with `logtail_path` filter.
- Validate ring buffer size is power-of-two at startup.
- Wire feature flags and runtime limits to actual runtime code paths.

### Refactoring
- Split `genai/builder.rs` into 4 focused modules and `genai.rs` into 5 submodules.
- Bundle shared BPF maps into `SharedMaps` for reduced duplication.
- Extract background threads module with stop-signal support.
- Replace remaining `unwrap()` calls with `if-let` / `?` patterns.

### CI & Quality
- Add fmt, clippy, unit test coverage, and architecture boundary check CI gates.
- Add `clippy.toml` + `cargo-deny` for lint and supply-chain auditing.
- Add architecture boundary check script (`check-arch-boundary.py`).
- Add scoped AGENTS.md for FFI, unified orchestrator, and storage modules.
- Define Footprint Ladder for code surface growth control.
- Add `agentsight-code-review` and `pr-body` develop-skills.

## 0.6.1

- Add real-time agent_crash detection in trace mode.
- Add OOM crash detection.
- Add cgroup-level event filtering with v1/v2 compatibility.
- Support QwenCode skill discovery via per-user home scanning.
- Support SLS Logtail activation reversible via dynamic path.
- Support bridging ilogtail `SLS_LOG_PATH` into config via token-collector switch.
- Default `traceEnabled` to false to drop conversation content from SLS by default.
- Drop `gen_ai.system_instructions` from SLS uploads when `traceEnabled=false`.
- Refactor session_id and conversation_id derivation from response_id instead of message content.
- Fix CJK deadloop detection, `kill()` error check, and SIGKILL escalation.
- Fix SQLite read/write contention via VACUUM optimization.
- Fix rpm-build.sh agentsight build failures.
- Fix allow log path re-init on repeated new+start.

## 0.6.0

- Add deadloop detection and auto-kill mechanism for runaway agent processes.
- Add retry storm detection and `/metrics` interruption counters.
- Add BPF-layer HTTP protocol filter and wildcard capture (`*`) for unknown IP/port targets.
- Add client-side hybrid encryption for sensitive message fields.
- Add `traceEnabled` configuration toggle with SLS upload layer enforcement.
- Add HTTP domain rules resolved to tcpsniff BPF map via DNS.
- Add default DashScope HTTPS rule and `anolisa_release` module.
- Add FFI interface for `tcp_targets` and `input_delta` config.
- Add CO-RE compatibility to UDP DNS probe for kernel 6.0+.
- Support runtime SLS logtail path via config hot-reload.
- Expand interruption types and add logtail export.
- Restructure config to `https`/`http` rules.
- Refactor query `stats.db` by `tool_use_id` and unify savings display.
- Refactor load encryption public key from `agentsight.json`.
- Fix decode HPACK Huffman headers.
- Fix BoringSSL probe attachment, FFI event delivery, and chunked-body panic.
- Fix preserve initial SSE chunk in event-stream responses.
- Fix `c_char` / BPF comm portability (i8 vs u8).
- Remove dead code and deprecated APIs.

## 0.5.0

- Add Claude Code support including SSL probe attach for BoringSSL, Anthropic SSE thinking/tool_use content blocks, and `message.id`-based session correlation.
- Add tcpsniff probe for plain HTTP traffic capture with configurable IP/port filtering (disabled by default with empty `tcp_targets`).
- Add User-Agent based agent detection with `comm` fallback for simplified agent matching.
- Add UDP DNS probe for agent discovery (replacing TLS SNI probe) with QNAME parsing moved to userspace.
- Add TLS SNI probe module and refactor discovery to config-driven rules.
- Add connection scanner for pre-established LLM API connections.
- Add `tools` field to `AgentsightLLMData` FFI struct, passed through as raw JSON.
- Add container PID namespace support in BPF traced process filtering and event emission.
- Add agent matching rules and reduce BPF ring buffer to 32MB.
- Add `uid` field to SLS logs with `OnceLock` cache and startup validation.
- Support profile-based installs.
- Fix `duration_ns` calculation in LLM data.
- Fix SSL probe cleanup of stale inodes on process exit.
- Fix BPF verifier `-E2BIG` issues by removing nested `#pragma unroll` in `udpdns.bpf.c` and masking `payload_len` on older kernels.
- Fix skill extraction for Hermes agent architecture.
- Fix Node.js `process.title` change handling in OpenClaw matcher.

## 0.4.0

- Add HTTP/1.1 request body reassembly for fragmented SSL writes.
- Add skill metrics analysis with cosh filesystem-based discovery.
- Add SLS upload and Logtail file exporter for GenAI events.
- Add hermes agent matcher for LLM process discovery.
- Detect uv Python static OpenSSL in SSL sniffer.
- Remove AK/SK-based SLS direct upload, keep Logtail file export.

## 0.3.1

- Fix simplify agent_crash detection and fix multi-process dedup. (#411)
- Fix use SqliteConfig for audit CLI db path. (#399)
- Fix hide Cosh from agent health UI and remove keepalive support. (#401)
- Fix API endpoint table in AGENTS.md. (#397)

## 0.3.0

- Add interruption detection system with drain mechanism and dashboard integration. (#315)
- Add token savings page and API endpoint for optimization visualization. (#310)
- Add compounded token savings and request count tracking. (#320)
- Add C FFI API with cbindgen header generation. (#306)
- Add filewatch and filewrite eBPF probes for file access monitoring. (#308, #309)
- Support SysOM AK/SK GenAI capture for cosh. (#305)
- Use LLM API response_id as trace_id and add conversation_id field. (#304)
- Resolve session_id from agent's own session via ResponseSessionMapper. (#303)
- Fix interruption CLI and align conversation_id naming. (#318)
- Fix cosh session_id recognition by supporting snake_case response_id. (#307)
- Fix wrong tool call id in token savings compounding. (#316, #317)
- Fix standardize call_id, add tool_call_ids column. (#319)
- Fix session_id and response_id mapping in genai builder and storage. (#321)
- Fix token savings display in conversation list. (#322)
- Fix cache agent name by pid for dead process resolution. (#358)
- Fix remove custom db path and use default paths. (#359)
- Support nightly docker image build in CI. (#302)

## 0.2.2

- Support starting backend-server for dashboard with AgentSight service.
- Fix dashboard frontend dynamic width for multiple display-size.

## 0.2.1

- Add `/usr/lib/copilot-shell` path to CoshMatcher for agent discovery. (#190)
- Add 200MB size limit for `genai_events.db` to prevent unbounded growth. (#211)
- Remove `/api/stats` endpoint returning incorrect data. (#197)
- Extract audit from HttpRecord and filter non-LLM calls. (#196)
- Always show comparison data when `--compare` flag is used in token queries. (#194)
- Fix incorrect `discover` command in README documentation. (#191)
- Remove breakdown command and keep token consumption commented. (#193)
- Replace deprecated `MemoryLimit` with `MemoryMax` in systemd service file. (#181)

## 0.2.0

- AgentSight Dashboard web UI with real-time monitoring interface. (#74)
- Agent health monitoring with offline alerting and hung process dashboard restart. (#158)
- One-click navigation from dashboard to ATIF trace analysis page. (#116)
- /metrics endpoint to expose standard Prometheus-format data. (#134)
- Support for HTTP 2.0 protocol. (#147)
- Support to build RPM package. (#166)
