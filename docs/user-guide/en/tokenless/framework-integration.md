# Tokenless Agent Integration

[中文版](../../zh/tokenless/framework-integration.md)

Tokenless connects to Agent products through plugins, hooks, and extensions. This guide covers
product adapters. The Python SDK and its AgentScope-specific child document live under
[Python SDK](../../../developer-guide/en/sdk/tokenless/index.md).

## Agent adapter support matrix

| Agent product | Value | Tool Ready | Rewrite behavior | Response delivery | TOON | Schema |
|-----------|-------|------------|------------------|-------------------|------|--------|
| cosh-ng | `cosh` | Hard-disabled | Replaces supported shell input | Cosh-NG replaces supported JSON results; legacy Copilot Shell passes through | Pipeline-selected for replaceable text | Passthrough; no static recovery tool |
| OpenClaw | `openclaw` | Hard-disabled | Replaces the `exec` command input | Replaces single-text tool results before model consumption | Core-selected for replaceable text | — |
| Hermes | `hermes` | Hard-disabled | Off by default; set `TOKENLESS_HERMES_PRETOOL_RTK=1` to block the first call and suggest Core's rewrite | Replaces accepted terminal/error results; supports Marker command recovery | Core-selected for replaceable text | — |
| Qoder | `qoder` | Hard-disabled | Emits rewritten shell input | Replaces output through `updatedToolOutput` | Pipeline-selected for replaceable text | — |
| QwenWorkCN (macOS) | `qwenwork` | — | Routes standalone recovery commands to the bundled CLI | Replaces eligible full results; telemetry-only MCP wrappers pass through | Pipeline-selected for replaceable text | — |
| Claude Code | `claude-code` | Hard-disabled | Replaces Bash input | Replaces output on 2.1.121 or later; otherwise passes through | Pipeline-selected for replaceable text | — |
| Codex | `codex` | Hard-disabled | Replaces supported shell input | Keeps the original (PostTool environment diagnostics retired as silent pass-through) | — | — |
| DeepSeek Harness | `dsh` | — | Off by default; set `rtkEnabled: true` to block the first call and suggest Core's rewrite | Delegates accepted single-text and replaceable command-error results to Core; supports Marker command recovery | Core-selected for replaceable text | — |
| OpenCode | `opencode` | Hard-disabled | Replaces Bash input | Replaces tool output | Pipeline-selected for replaceable text | Passthrough in the V1 plugin |
| Qwen Code | `qwencode` | Hard-disabled | Emits rewritten shell input | Passes through because the host has no replacement field | — | — |
| QwenPaw | `qwenpaw` | — | Replaces the `execute_shell_command` input | Replaces text blocks of the tool result inside the AgentScope middleware chain | Core-selected for replaceable text | ✅ |
| WorkBuddy | `workbuddy` | Hard-disabled | Passes Bash input through by default; `TOKENLESS_WORKBUDDY_AUTO_ALLOW=1` opts in to replacing it via `modifiedInput` | Replaces output on CodeBuddy Code CLI hosts; other WorkBuddy hosts pass through unchanged | Attempted after response compression | — |

“—” means that the capability is not available: the current adapter does not register it, or current host releases do not run it. The corresponding Tokenless CLI command may still be available.

Cosh-NG uses the adapter value `cosh` and the existing `.copilot-shell` extension directory.

Schema compression is active in QwenPaw and the AgentScope SDK integration, which supply a static recovery tool and current model-call marker authorization. Cosh-NG's `BeforeModel` hook and OpenCode's V1 `tool.definition` hook call the Common Hook without that recovery capability, so Core preserves their schemas. Qwen Code skips the declared, unsupported `BeforeModel` event at registration.

### Compression coverage and protocol limits

Every replaceable text result reaches the same Core candidates: JSON/TOON, build logs, CSV/TSV,
search paths, HTML, Diff cropping, VCS status compaction, VCS log compaction, and browser-snapshot re-encoding. Content origin, lossless
recovery, and savings gates still apply; this does not mean every result is compressed. QwenPaw
and AgentScope inherit `TOKENLESS_COMPRESSION_ENABLED`, `TOKENLESS_SEARCH_PATH_SHARING_ENABLED`,
`TOKENLESS_HTML_EXTRACTION_ENABLED`, `TOKENLESS_DIFF_COMPRESSION_ENABLED`,
`TOKENLESS_VCS_STATUS_ENABLED`, `TOKENLESS_VCS_LOG_ENABLED`, `TOKENLESS_BROWSER_SNAPSHOT_ENABLED`, and
`TOKENLESS_MIXED_CONTENT_ENABLED` when their SDK configuration is constructed. Explicit SDK
arguments override environment defaults. Diff, VCS status, VCS log, and browser-snapshot compression are on
by default; mixed-region compression is off by default. The global compression switch selects
dry-run and does not disable RTK rewriting.

| Host or integration | Remaining boundary |
|---------------------|--------------------|
| Codex, Qwen Code | Current PostTool hooks cannot replace the original result. JSON/TOON, logs, tables, search, HTML, Diff, VCS status, VCS log, and browser snapshots cannot reduce model input there; RTK command rewriting remains available. Neither integration has a usable model-tool-schema replacement event. |
| Claude Code | Response replacement requires 2.1.121 or later. Structured outputs retain their types; only text slots can use TOON, table/search views, HTML pages, Diff, VCS status, VCS log, or browser-snapshot views. HTML inside JSON string values can be rendered in either, because the result stays JSON. No model-tool-schema replacement hook is registered. |
| OpenClaw | Static `tokenless_retrieve` enables recoverable PostTool compression when the tool factory receives a conversation UUID. Keep this tool allowed by the host tool policy. Without the tool API or UUID, only lossless candidates apply. Prompt hooks expose messages but cannot replace tool schemas. Multi-block and multimodal results pass through. |
| Cosh-NG / legacy Copilot Shell | Cosh-NG can replace supported results, but the Common BeforeModel hook cannot publish an executable static recovery tool. Legacy Copilot Shell cannot replace PostTool results. |
| OpenCode V1 plugin | `tool.definition` lacks session/model-call context for marker-scoped static recovery and excludes MCP definitions; Schema stays unchanged. OpenCode's V2 plugin API is a separate migration, not supported by this V1 adapter. This is not a claim that V2 cannot support Schema compression. |
| Qoder, QwenWork, Hermes, DSH | Their current integration seams do not expose a mutable model-tool-schema list with static retrieval authorization. Hermes and DSH default PreTool RTK to off (extra round trip) and support opt-in block-and-suggest (`TOKENLESS_HERMES_PRETOOL_RTK=1` or `rtkEnabled: true`); DSH freezes and audits arguments before its pre-execute hook, so direct argument mutation is prohibited. |
| QwenWork shell recovery | The macOS recovery hook routes to the bundled CLI and the same Stash. Workspace Shell and plugin-private runtimes use lossless candidates when this path is unavailable. |
| QwenPaw / AgentScope | All current Core domains are connected, including Schema and static retrieval. Intermediate stream chunks and non-text blocks remain unchanged. Custom AgentScope tools require an explicit content-origin contract. |

OpenClaw recovery is authorized by markers in the current history and newly delivered results,
isolated by conversation UUID. History refresh removes compacted-away markers; `/new`, `/reset`,
and session end do not authorize another conversation's originals. Retrieved content bypasses
compression. Stash expiry still applies.

Tool Ready remains registered by these adapters but is unconditionally hard-disabled before checking, repair, or blocking. No runtime setting can re-enable it. Post-tool environment-error attribution (`[tokenless:env]`) is also retired.

`additionalContext` is an additive hook field. The shared hook does not place compressed copies
there because the original would remain visible and total context would grow. A statistics record proves that a candidate became
smaller, not by itself that the host removed the original from its model request.

PostTool leaves the entire JSON response unchanged when its parser cannot preserve a numeric value. Otherwise, cleanup and record reduction can proceed; Core selects TOON only when decoding it recovers the same retained values and types.

WorkBuddy currently uses the bundled lifecycle script documented below and is not registered with
the `anolisa adapter enable` driver set in this release.

## Adapter processing rules

The Cosh-NG, Qoder, QwenWork, Claude Code, and OpenCode adapters each send one
`post_tool` request to `tokenless compress`. When the host can replace the result and bare
`tokenless` resolves on its shell `PATH`, a Marker can direct the model to recover omitted content
with the existing shell tool.
Otherwise Core accepts only lossless candidates. Every non-`applied`
disposition keeps the original. The hook currently routes:

| Content | Current shared-hook behavior |
|---------|------------------------------|
| JSON | Lossless structural cleanup; TOON may be selected for text-capable replacement slots |
| JSON requiring record reduction or string, array, or depth truncation | Applied only when Marker command recovery is available; otherwise rejected with `recoverability_unavailable` |
| Build/test/package logs from command output | Terminal cleanup and routine-progress reduction; every omitted run carries an in-place retrieval marker |
| CSV/TSV tables when the host can replace output with text | Complete cell-preserving compaction only when characters and estimated tokens decrease; otherwise passthrough. No Stash writes or recovery requirement |
| Numbered API search records, recognized native shell searches, or pure path lists from non-file command/API results, when path sharing is enabled and the host can replace output with text | Lossless sharing of consecutive paths or a directory prefix; every received record is retained, without Stash or retrieval |
| Complete Git diffs (`git diff`, `git show`, `git log -p`, inline `git format-patch`) and bare unified `diff -u` / `diff -ru` from command output or shell file reads when the host can replace output with text (enabled by default; `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` disables it) | Stage 1 losslessly strips unambiguous outer framing ANSI without Stash (passing colored Git diffs with residual SGR after outer cleanup through intact); when recovery is available, Stage 2 additionally strips uniform Git `+` sign-split framing and crops unchanged context per hunk while keeping every changed line and Stash recovery, rejecting marginal candidates |
| Standard English `git status` command outputs (not file reads or errors) when the host can replace output with text (enabled by default; `TOKENLESS_VCS_STATUS_ENABLED=0` disables it and remaps the wire label back to `plain_text`) | Stage 1 losslessly strips ANSI SGR framing, CLI usage hints, and redundant trailing reminders, compacts `Staged:`/`Unstaged:` status labels to single-letter codes, and shares `>= 3` plain directory prefixes with shell brace syntax (`dir/{a,b,c}`) when strictly smaller — without Stash or recovery; `--short`/`--porcelain`, non-English, `git status -v`, ambiguous paths, and compound outputs fail open unchanged |
| Standard `git log` / `git show --stat` command outputs (`medium`/`full`/`fuller`/`short` + optional `--stat`/`--shortstat`/`--numstat`/`--name-status`, not file reads or errors) when the host can replace output with text (enabled by default; `TOKENLESS_VCS_LOG_ENABLED=0` disables it and remaps the wire label back to `plain_text`) | Small/medium logs (`<= 10` commits or `< 1,500` Stage 1 tokens) and hosts without recovery stay in lossless Stage 1 (zero Stash) preserving full SHAs, emails, dates, bodies, and `--stat` bars while stripping ANSI, header labels, body indent, and `--stat` padding; larger logs with recovery enter Stage 2 when saving `>= 500` extra tokens over Stage 1, folding prose bodies, boilerplate trailers, timestamp seconds, and (for `medium` / `short` logs) author emails behind single-key Stash while keeping all commits, full SHAs, `Merge:` parents, full author/committer identities (`Name <email>`) and `CommitDate` for `full` / `fuller` logs, timestamps with minute precision and preserved UTC offsets, subjects, key trailers, and all filenames; `--graph`, `--name-only`, `--raw`, `gpg:`, `Notes:`, `tag`, `git log -p`, and compound tails pass through unchanged |
| Complete HTML documents from command output or API responses (not file reads) when the host can replace output with text and Stash-backed recovery is available; enabled by default, `TOKENLESS_HTML_EXTRACTION_ENABLED=0` disables it | Main-content rendering as Markdown with removal counts in the view header; the complete original stays retrievable through Stash, and marginal candidates are rejected |
| Playwright MCP / chrome-devtools-mcp accessibility snapshots from command output or API responses (not file reads) when the host can replace output with text and Stash-backed recovery is available; enabled by default, `TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` disables it | Playwright snapshots: lossless TSV record-table re-encoding with interactive-role cursor pruning and net-benefit URL prefix sharing; wrappers, trailers, and every ref stay intact, unparseable input passes through whole, the complete original stays retrievable through Stash, and marginal candidates are rejected. chrome-devtools-mcp uid snapshots are recognized but passed through unchanged (raw-quote serialization has no explicit record boundaries) |
| HTML fragments or documents inside JSON string values from command output or API responses (not file reads) when Stash-backed recovery is available; same switch as HTML pages | Each value is rendered whole as Markdown in place, with types, numbers and other fields unchanged; values whose view could drop visible text, targets, form state, or meaning carried by styles, attributes, line breaks, list numbers or table headers, or reveal text hidden on screen, pass through, and each original value stays retrievable through Stash. See [HTML inside JSON values](configuration-and-privacy.md#html-inside-json-values) |
| Mixed tool outputs that no whole-content domain handles, when `TOKENLESS_MIXED_CONTENT_ENABLED` opts in (default off) and the host can replace output with text | Fenced `json`/`csv`/`tsv` blocks and bracket-balanced bare JSON documents compress per region with the same policy as their standalone routes; surrounding text stays byte-for-byte and a rejected region stays verbatim |
| Recognized source code | Preserved in full, including literals that resemble mixed data regions |
| Long plain text, stack trace, unknown | Passthrough until a matching domain compressor is connected |

Content detection, the 200-character PostTool gate, tool-origin thresholds, diagnostics, TOON
selection, and final acceptance are Core policy. The hook maps host objects to v2 fields and may
skip obvious non-JSON skill files only to avoid an unnecessary subprocess.

Native shell envelopes expose their dominant `stdout` or `stderr` text from 200 characters
onward, so short logs reach the same domain compressors as plain text. Qoder's native Bash
selects string `stdout` (including short or empty values) and keeps an object replacement
only when `kind` is absent or `"completed"`, `stderr` is empty, and no auxiliary or failure
field (`returnCodeInterpretation`, `staleReadFileStateHint`, `persistedOutput`,
`persistedOutputPath`, `persistedOutputSize`, `backgroundTaskId`, `errorMessage`,
`signal`, `error`, `interrupted`, `timedOut`, `isError`, `isImage`, or multimodal blocks) is set:
`qodercli` extracts only `stdout` from an object replacement, while CodeMode expects
`toolUseResult` to stay a completed object. Otherwise Qoder leaves the Bash result unreplaced.
Qoder's `PowerShell` formats eligible replacements as plain text (`stdout:`, `stderr:`, and any
`returnCodeInterpretation`) when net benefit holds, skipping nonzero exit codes (across recognized
exit-code aliases, nested `process`, or payload metadata), `errorMessage`, `staleReadFileStateHint`,
backgrounded, persisted, interrupted, timed-out, signal-terminated, or error-flagged output; when `qodercli` omits `staleReadFileStateHint` from
`PowerShell`'s `tool_response`, that host-side hint cannot be preserved across a replacement. Both Qoder and QwenWork omit `suppressOutput` from `PostToolUse` responses because
`qodercli` and `qoderclicn` overwrite `returnDisplay` with `"[Output suppressed by hook]"` when
it is `true`.
Claude Code's Bash selects a non-empty string `stdout` at any length when `stderr` is empty: the
envelope then carries that single stream, whether the command succeeded or failed. When both are
empty, the envelope keeps its usual route. Qoder's clean native Bash stdout and
Claude Code keep object replacements. QwenWork skips shell objects that omit both `stdout` and
`stderr` (and carry no `process`, `error`, or `isError` field) without invoking `tokenless compress`,
forwards `exit_code` on shell results, composes
any local `[stderr]`, `[stdout]`, and `[exit code: N]` into a single text string only when net
benefit holds and no unrecognized metadata, interruption, or image is present, passes through
non-replaceable envelopes untouched, and keeps object and array types for structured non-shell
MCP results. Cosh-NG unwraps shell JSON carried in `llmContent` and serializes the updated
envelope into its required string replacement; shell text that carries host framing is split
around it at any length, so only the primary stream goes to Core and the framing — status
lines for an incomplete capture, the `[stderr]` section, the host's output-truncation notice,
and the retained or not-retained line behind a truncation notice — is restored verbatim around
the replacement. A trailing `[exit code: N]` line is framing only for `run_command`; `shell`
prints one only for an incomplete capture. The exit status the host printed is forwarded as
`exit_code`, and the peeled stream is handled as text even when it parses as JSON. OpenCode keeps its
string output contract and forwards integer `metadata.exit` as `exit_code`.

The Common BeforeModel hook likewise has no marker-authorized recovery path. Current schema
transformations are lossy, so Core passes the tools through unchanged, including OpenCode's V1
per-tool definition path. The direct `compress-schema` command remains available.

OpenClaw, Hermes, and DeepSeek Harness delegate their PostTool decisions to Core. The standalone
`compress-response` command remains the explicit JSON cleanup interface.

For JSON response cleanup, adapters map host tools to Core's content origins as follows:

| Class | Default adapter behavior |
|-------|--------------------------|
| Content retrieval and file edits, including Read/Glob/Grep/LSP/NotebookRead aliases plus `Write`/`Edit` | Skip response compression |
| Shell/exec | 65,536-character strings, 128 retained array items, depth 8 |
| Other structured tools | 1,048,576-character strings, 65,536 retained array items, depth 32 |

The PostTool size gate, tool-origin thresholds, and TOON selection belong to Core for Common Hooks,
OpenClaw, and Hermes. TOON runs only when the selected host slot accepts text and Core finds a
smaller valid representation. The standalone `compress-toon` CLI and SDK TOON path retain their
documented default minimum, while the CLI can lower it per call with `--min-toon-chars`. Codex and
Qwen Code do not run response compression or TOON because their current PostToolUse contracts
cannot replace the original model-visible output.

Common Hooks and OpenClaw carry RTK ownership into the matching PostTool call. Hermes supports older
host releases by blocking and suggesting a retry; its final-result hook recognizes the attributed
RTK wrapper, including optional execution-generation assignments, from the command Hermes actually executed. Core resumes PostTool only after complete
receipts confirm unchanged output from a successful call, using the saved original command for
file-origin checks. The host must return the exact registered execution command in PostTool `command`;
missing or modified commands retain the bypass, as does changed or unconfirmed output. All three adapters declare
`recovery: none` for RTK output before receipt lookup, so fallback accepts only lossless candidates;
it does not enable Stash/retrieve recovery for these calls.

Claude Code requires version 2.1.121 or later for `updatedToolOutput`. On older or unknown versions, response compression is disabled to avoid duplicating the original. `Write` and `Edit` are excluded from the `PostToolUse` matcher and routed as `file_content` so their confirmations stay intact. Structured tool outputs preserve their host schema and do not switch to textual TOON; JSON carried as a string can use TOON when it is smaller. Multimodal MCP content-block results pass through unchanged. For text-only MCP content-block arrays (and `content` arrays inside MCP result objects), bare omission-notice strings emitted by Core are wrapped as `{"type": "text", "text": "..."}` blocks and applied only when serialized size—and, when a notice is wrapped, visible text—strictly decreases in both characters and estimated tokens.

For an MCP `browser_snapshot` result with one text block, the Claude Code adapter sends its text to Core. When Core accepts compression, `updatedToolOutput` retains the MCP array and block metadata and replaces the text in that block.

### QwenWork (Windows x64 local mode)

Tokenless automatically reduces supported command and tool output in QwenWork,
while preserving file reads. Windows support covers QwenWorkCN 1.3.2 local
sessions on x64, with Node.js/npm and Python 3.10+ installed. Windows ARM64 and
security-workspace/VM sessions are unsupported; other Windows agents have not
been validated.

Install the published package with `npm install -g anolisa-tokenless`. For source builds, follow the
[Windows build instructions](../../../developer-guide/en/tokenless/windows.md#build-and-test-on-windows)
to build and install the local npm packages.

After installing the npm package, quit QwenWorkCN and run in PowerShell:

```powershell
$adapter = Join-Path (npm root -g) 'anolisa-tokenless/adapters/tokenless/qwenwork/scripts/lifecycle.ps1'
& $adapter -Action detect
& $adapter -Action install
```

Restart QwenWorkCN, enable the Tokenless plugin in the application if needed,
and open a new local session. Continue using QwenWork as usual; supported output
is reduced automatically.

The adapter registers `PostToolUse` for tool output compression. Shell commands
execute with their original arguments.

If Python cannot be found, add `-Python 'C:/path/to/python.exe'` to the commands
above. For a custom QwenWork installation, set `TOKENLESS_QWENWORK_APP` to the
directory containing `QwenWorkCN.exe` before running them.

To remove the integration, quit QwenWorkCN, run the following, then restart it:

```powershell
& $adapter -Action uninstall
```

### QwenWork (macOS)

The `qwenwork` adapter targets QwenWorkCN (千问办公), independently of Qoder CLI,
Qwen Code, and QwenPaw. QwenWorkCN 1.2.5 macOS local sessions have been tested for
Bash output compression, full MCP response replacement, JSON-to-TOON output, and Read
passthrough. The adapter also accepts the macOS workspace Shell contract observed
in QwenWorkCN 1.3.2. The adapter manifest declares `compatibleVersions`
`1.2.5 || 1.3.2 || 2.6.2`; `anolisa` and `lifecycle.py` version warnings still
target `1.2.5` and `1.3.2`. Linux VM execution remains unsupported; the hook dispatcher
passes through outside macOS.

The adapter uses `PreToolUse` only for standalone `tokenless retrieve <hash>`
commands. Ordinary shell commands execute with their original arguments.
`PostToolUse` sends eligible full Bash and non-Bash results to the shared
policy. Metadata-only callbacks from `mcp_list`, `mcp_get`, or `mcp_call`
pass through because replacing their real output with telemetry would lose content;
full `mcp_call` responses still use normal compression. Accepted results replace
the original through `updatedToolOutput`: eligible native shell envelopes and
plain text slots return strings (composing any sibling stream or non-zero exit
code in text so text slots can use TOON without serializing the shell envelope,
while passing through interrupted, signal-terminated, image, error-flagged, or
multimodal shell results), while structured non-shell MCP objects and arrays
retain their types when the delivered replacement decreases both characters and
estimated tokens (for text-only content-block arrays and `content` arrays inside
result objects, bare omission-notice strings are wrapped as
`{"type": "text", "text": "..."}` with a leading newline when the preceding text
block does not end with one, and wrapped results also require net savings in
visible text). Two host-runtime limits observed in QwenWorkCN 2.6.2 are left as
documented constraints: `flash-cli` truncates hook `stdout` at 64 KiB before
`JSON.parse` (falling back to `{}`), and non-plugin `UserSettings` / `Profile`
hooks require `updatedToolOutput` to be a string; Tokenless does not apply a
global 64 KiB cap or unconditional string coercion because the hook payload does
not distinguish those modes from plugin-mode `qoderclicn` / `qwencode`. File-content protection and unsupported-content passthrough apply.
Statistics use the separate Agent ID `qwenwork`.

On macOS, native `Bash` results pass through unchanged without creating a
compression record when their output reaches 16 KiB in UTF-8 or 2,000 lines.
The adapter counts `stdout` and `stderr` together and applies the same limits
to plain-text results.
Because the desktop `PostToolUse` payload omits the truncation flag and
saved-output path, keeping the original result preserves any host-rendered
`Full output saved to: …` reference; shorter native `Bash` outputs and
workspace Shell results still use normal compression.

A workspace Shell result containing exactly one plain MCP text block enters the
text slot, enabling JSON-to-TOON compression. Multi-block, multimodal, or annotated
block arrays pass through. Other MCP tools retain their existing structured-output
handling. For QwenWork workspace Shell hooks, Tokenless databases use the default
`~/.tokenless` directory or the absolute path specified by `TOKENLESS_DATA_DIR`.
The operating system's user identity supplies the default home directory.
The adapter preserves that variable
and no longer selects a workspace-local directory automatically. Existing databases in
`<cwd>/.tokenless` are not automatically migrated; explicitly select that directory
to query earlier records.

An unset or empty `TOKENLESS_DATA_DIR` uses the default. Invalid paths (relative,
filesystem root, parent traversal, non-directory targets, or unresolvable links)
make workspace Shell hooks pass through without creating a data directory.
The same applies when no system home is available and no override is set.

The hook process writes compression statistics subject to its permissions.
Installation and detection show the data directory they resolve in their own process.

When the plugin bundles `bin/tokenless`, the recovery hook routes the
standalone command to that executable and the same Stash used by PostTool.
Workspace Shell and plugin-private runtimes use lossless compression when this
path is unavailable. The native Shell can use a separately installed CLI on its
`PATH` when the adapter uses that same CLI and Stash. The retrieve command opens
an existing Stash in read-only mode. Exact recovery results bypass compression.

After an upgrade, a Stash last closed by an older writer may be missing its
SQLite WAL files. If the tool Shell cannot write to that directory, let the
updated plugin complete a compression that writes to the same Stash before
trying an earlier recovery reference. The updated writer retains both files
when it closes.

Install Tokenless with `anolisa install tokenless` first. This adapter needs Bash,
Python 3.9+, and the Tokenless binary. Verify binary availability in the desktop
session that will use the plugin.

Quit QwenWorkCN before installation or upgrade, then run:

```bash
anolisa adapter scan
anolisa --dry-run adapter enable tokenless qwenwork
anolisa adapter enable tokenless qwenwork
anolisa adapter status tokenless
```

The CLI copies a self-contained plugin to `~/.qwenworkcn/plugins-custom/tokenless`
and records file ownership. Restart QwenWorkCN and open a new session;
check plugin activation in the application. `status` verifies application presence
and managed files, while loading and activation remain `unknown`. Sideloading
never changes settings, permissions, databases, or disabled/blocked plugin lists.

`TOKENLESS_QWENWORK_APP` selects a non-default application bundle;
`TOKENLESS_QWENWORK_HOME` selects its data directory. Defaults search `/Applications`
and `~/Applications`, with data under `~/.qwenworkcn`. Use absolute paths (a leading
`~` is supported). Keep the same data directory for status, disable, and re-enable;
to move it, disable using the original setting first. Do not use Qoder CLI or
Qwen Code configuration directories.

Existing installations without a CLI receipt are not adopted. If you previously
used the bundled scripts or `make qwenwork-install`, uninstall with the original
script before enabling through the CLI (adjust the resource path as needed):

```bash
bash ~/.local/share/anolisa/adapters/tokenless/qwenwork/scripts/uninstall.sh
anolisa adapter enable tokenless qwenwork
```

Use the CLI to remove CLI-managed copies:

```bash
anolisa --dry-run adapter disable tokenless qwenwork
anolisa adapter disable tokenless qwenwork
```

Removal does not require the application, source bundle, or hook dependencies.
It removes only unchanged receipt-owned files and empty plugin directories;
unrelated files remain. Modified files are preserved and keep a failed-cleanup
receipt: restore or remove the reported conflict, then retry. Re-enable refuses
to overwrite user changes. Interrupted copies retain a receipt for retry or cleanup.
Restart the application after removal as well.

The standalone bundled scripts and source-checkout `make qwenwork-install` /
`make qwenwork-uninstall` remain separate alternatives. CLI copies exclude those
lifecycle scripts and their ownership marker. Neither route uses the embedded
Qoder CLI or undocumented desktop APIs. To return to standalone management,
disable the CLI-managed adapter first, then use the standalone installer.

### DeepSeek Harness native processing

The source bundle supports DSH 0.1 from `0.1.0-rc.2` and DSH 0.3 from
`0.3.0-rc.3`. Versions in the range `>=0.2.0 <0.3.0-rc.3` are unsupported.
DSH includes prereleases in its checks, so `0.2.0-rc.1`
still matches the older range. For a packaged bundle, check the DSH
peer dependencies in `adapters/dsh/package.json`.

Use a Node.js version that satisfies both the plugin (22 or later) and
the `engines.node` field of `@deepseek-ai/dsh` for your
[DSH release](https://github.com/deepseek-ai/deepseek-harness/releases).
The tested DSH 0.3 builds require Node.js 24.x from 24.22.3 or Node.js
26.13.1 and later.

Pass all desired profile names in one enable command, then start DSH with
one of those names.

```bash
anolisa adapter enable tokenless dsh \
  --profile web \
  --profile headless
dsh --profile web
```

`--profile` is required and repeatable. Each enable or re-enable treats its
arguments as the complete desired profile set. It removes the bundle from any
profile recorded by the prior receipt but omitted from the new command, so
always include every profile that should retain Tokenless. ANOLISA records the
selected profiles and their resolved DSH home in the adapter receipt, so later
status, disable, and re-enable operations continue to address the same profile
tree.

PreTool RTK rewriting (`tools/pre-execute`) defaults to disabled (`rtkEnabled: false`) to avoid
extra tool-call round trips. When `rtkEnabled: true` is set, the plugin denies an otherwise
allowed supported root shell command with Core's RTK retry suggestion while preserving the
arguments already recorded by DSH; existing denials, cancellations, and approvals remain unchanged.
The exact suggested command is allowed on retry and its output retains RTK ownership to avoid
repeated compression.

The plugin runs on DSH's `tools/post-execute` waterfall and sends replaceable
root results containing one text block — as well as replaceable non-`isError`, non-signaled,
non-timed-out structured command failures — to `tokenless compress`, forwarding `exit_code`. A
successful foreground shell result whose structured `result.value` holds `stdout` beside non-empty
`stderr` sends only the longer stream when the rendered text starts with the host's frame for those
streams — stdout on equal lengths, so stderr alone when stdout is empty. The replacement keeps the
other stream and whatever the host rendered after it, such as `[exit code: N]`, and is applied only
when the whole model-visible text shrinks in UTF-8 bytes. A truncated stream is never sent: a truncated stdout, or a truncated
stderr that is the longer stream, keeps the rendered text. Every other result sends the rendered
text. Core owns
content detection, JSON, Build Log, and diagnostic error compression, TOON selection, size gates,
tool-origin thresholds, and final acceptance (`additional_context` attribution is retired). Unsupported content domains and
file-content results pass through. When bare `tokenless` resolves on DSH's shell `PATH` to the same
executable selected for the Core call, a Marker can ask the model to run a
standalone `tokenless retrieve` command; its successful output bypasses
compression. Multiple blocks, images, Code Mode child successes, and canonical
values replaced by a later waterfall listener remain untouched. A missing,
failing, or timed-out CLI also preserves the original content.

DSH removes inherited `TOKENLESS_*` variables from model shell commands. The
adapter publishes managed aliases for the selected data directory and optional
statistics/Stash database overrides so Core and the shell recover from the same
state. By default this state is stored in `.tokenless` under the session
workspace. The adapter creates `.tokenless/.gitignore` with `*` so complete tool
text and Stash payloads are not included by `git add -A`. Set
`TOKENLESS_DATA_DIR`, `TOKENLESS_STATS_DB`, or `TOKENLESS_STASH_DB` before
starting DSH to use another absolute path accessible to its shell sandbox;
protect and exclude custom paths according to your repository policy.

Add an override for the installed row to
`$DSH_HOME/profiles/<profile>/cordis.patch.yml`, then restart that DSH profile:

```yaml
- id: anolisa-tokenless
  config:
    rtkEnabled: false
    responseCompressionEnabled: true
    timeoutMs: 5000
    maxBuffer: 4194304
```

Later DSH patch layers replace the row's complete `config` value. The plugin
supplies defaults for omitted keys, so the override may contain only the keys
that need to differ.

| Option | Default | Behavior |
|--------|---------|----------|
| `rtkEnabled` | `false` | Opt-in switch for PreTool `tools/pre-execute` block-and-suggest RTK rewriting (off by default to avoid extra tool round trips). |
| `responseCompressionEnabled` | `true` | Enables response and replaceable command-error compression. |
| `tokenlessBin` | `$TOKENLESS_BIN`, then `tokenless` | Selects the Tokenless CLI executable. A non-empty plugin value takes precedence over the environment variable. Marker recovery additionally requires bare `tokenless` on the shell `PATH` to resolve to this same executable. |
| `timeoutMs` | `3000` | Bounds one Tokenless child process in milliseconds. Only a positive integer is accepted. |
| `maxBuffer` | `2097152` | Bounds captured child-process output in bytes. Only a positive integer is accepted. |
| `agentId` | `dsh` | Sets the Agent attribution recorded by Tokenless statistics. |

The plugin maps DSH's built-in read/search tools to `file_content`, command
tools to `command_output`, and unknown tools to `api_response`. These mappings
only describe host facts; Core owns the resulting policy. When a later waterfall listener replaces the
canonical `value`, Tokenless examines only that replacement and never applies
content compression to it.

For the full trigger conditions (compression switch, minimum response length, supported content domains, strictly-smaller guard) and threshold semantics, see [User manual · Compression trigger conditions and thresholds](index.md#compression-trigger-conditions-and-thresholds).

## Manage adapters with anolisa (recommended)

These commands require an ANOLISA component record. If Tokenless was installed
directly with YUM, record the RPM once before continuing:

```bash
sudo yum install anolisa
sudo anolisa --install-mode system adopt tokenless
```

The YUM-installed CLI is available on sudo's system path; the user-local CLI
installed by `get.agentic-os.sh` may be hidden by sudo's `secure_path`.

Run the adapter commands below as the user who owns the target Agent
configuration. A user-scoped adapter operation can discover the adopted system
package while keeping the framework mutation in that user's configuration.

### 1. Scan Agent products

```bash
anolisa adapter scan
```

If the target framework is absent, confirm that its CLI or application is installed, then scan again.

### 2. Enable one adapter

```bash
anolisa adapter enable tokenless <framework>
```

Examples:

```bash
anolisa adapter enable tokenless cosh
anolisa adapter enable tokenless openclaw
anolisa adapter enable tokenless hermes
anolisa adapter enable tokenless qoder
anolisa adapter enable tokenless claude-code
anolisa adapter enable tokenless codex
anolisa adapter enable tokenless opencode
anolisa adapter enable tokenless qwencode
anolisa adapter enable tokenless qwenpaw
anolisa adapter enable tokenless dsh \
  --profile web \
  --profile headless
```

Enable only Agent products that you use. Run and verify each product's command
separately. For DSH, include every desired profile in its single enable
command.

DeepSeek Harness is profile-scoped and therefore requires at least one
`--profile`. Each name must match one passed to `dsh --profile <profile>`; the
generic command without a profile is rejected. A later enable or re-enable
must repeat every profile that should remain registered.

Running OpenClaw adapter enable or the tokenless OpenClaw `install.sh` accepts
the plugin's declared capabilities. Both entry points pass
`--accept-capabilities` only when `plugins install --help` advertises that
exact option, so older hosts keep working. The standalone `install.sh` also
passes `--dangerously-force-unsafe-install` only while the installer advertises
the option as effective; hosts that list it as a deprecated no-op (OpenClaw
2026.6.5+) no longer receive it, and the safety scan there follows
`security.installPolicy`.

For OpenClaw, anolisa first attempts a normal install and does not add an unsafe-install bypass by default. If OpenClaw rejects the plugin on its safety scan, read the reported findings. Only after accepting them, retry explicitly:

```bash
anolisa adapter enable tokenless openclaw \
  --allow-unsafe-plugin-install
```

On OpenClaw releases where the underlying bypass is unsupported or a deprecated no-op, anolisa refuses this option; follow the error's `security.installPolicy` guidance instead.

The component package may be system-scoped while the adapter receipt remains
user-scoped. Use `sudo` only when the target framework configuration and its
adapter receipt are intentionally owned by root.

### 3. Check status

```bash
anolisa adapter status tokenless
anolisa doctor tokenless
```

Restart the target agent CLI or IDE afterwards. A running session normally does not load a newly installed hook or plugin dynamically.

### 4. Disable

```bash
anolisa adapter disable tokenless <framework>
```

Disable the adapter with the same user that enabled it. A root-owned receipt is
the exception and requires `sudo` for both operations.

Restart the target agent after disabling. All enabled adapters must be released before Tokenless can be uninstalled.

## Manual integration after npm installation

The npm postinstall script attempts to copy adapter resources under:

```text
~/.local/share/anolisa/adapters/tokenless/
```

Confirm that this directory exists. Adapter copying is supplementary and fails open with a warning; a successful binary install can therefore exist without this copy. If it is absent, review the npm postinstall warning and prefer an anolisa-managed installation.

An npm install does not create an anolisa component installation record, so do not assume that `anolisa adapter enable` can manage it. OpenClaw, Hermes, Qoder, Claude Code, Codex, OpenCode, Qwen Code, and QwenPaw provide their own install scripts:

```bash
bash ~/.local/share/anolisa/adapters/tokenless/<framework>/scripts/install.sh
```

For example:

```bash
bash ~/.local/share/anolisa/adapters/tokenless/claude-code/scripts/install.sh
bash ~/.local/share/anolisa/adapters/tokenless/opencode/scripts/install.sh
```

Uninstall the same adapter with:

```bash
bash ~/.local/share/anolisa/adapters/tokenless/<framework>/scripts/uninstall.sh
```

The scripts call the framework's own plugin or extension mechanism. Follow their restart instructions. If a script is missing, fails, or reports an incompatible framework version, prefer an anolisa-managed installation.

On hosts whose installer still enforces the safety scan, the OpenClaw install script invokes `plugins install` with `--dangerously-force-unsafe-install` because the plugin launches the `tokenless` binary through Node.js child-process APIs. Hosts that advertise the option as a deprecated no-op no longer receive it; there the scan follows `security.installPolicy`. Review the installed adapter source and your OpenClaw policy before running it. If that policy does not permit the override, do not install the plugin.

### npm with Cosh-NG

Cosh-NG uses an Extension directory and does not provide a separate `scripts/install.sh`. Copy the npm-installed shared resources into the user Extension directory:

```bash
mkdir -p ~/.copilot-shell/extensions/tokenless
cp -R ~/.local/share/anolisa/adapters/tokenless/common/hooks \
  ~/.local/share/anolisa/adapters/tokenless/common/commands \
  ~/.local/share/anolisa/adapters/tokenless/common/cosh-extension.json \
  ~/.copilot-shell/extensions/tokenless/
```

Restart Cosh-NG afterwards. Before removing it, exit Cosh-NG and confirm that the target directory is the Tokenless Extension created by this npm installation.

## Agent adapter activation notes

### Cosh-NG

Extensions are discovered at startup. Restart Cosh-NG, run a shell-tool task, and inspect `tokenless stats list`.

### OpenClaw

If the OpenClaw CLI is unavailable, Tokenless checks `plugins/tokenless` and
`extensions/tokenless` under the state directory and looks for Tokenless in
`openclaw.json` (or `OPENCLAW_CONFIG_PATH`). If either path exists, the config
still mentions the plugin or the file cannot be read, the standalone uninstaller
stops with a nonzero status and keeps the adapter and install receipt for retry.

Inspect and back up the profile first. Restore the CLI and retry uninstall, or
move the remaining plugin paths aside and clear stale Tokenless registrations
from `plugins.allow` and `plugins.entries` before retrying. Without the CLI,
the check scans the entire file. Even a note such as `see tokenless docs`
can stop cleanup. Restore the CLI to retry without changing unrelated settings.

RPM erase warns and continues if plugin removal fails. After checking the
affected profile, you can run `openclaw plugins uninstall tokenless` there.

The install script uses OpenClaw's unsafe-install override on legacy hosts, as described above. Restart the gateway after accepting and installing the plugin. OpenClaw 2026.6.6 or later is required. Explicitly enable the Tokenless plugin so its declared tool-result middleware can replace text before the same-turn model request. Response compression and RTK rewriting default to enabled; PreTool declares `post_tool_replacement` (`full_retrievable`, `lossless_only`, or `none`) so Core can coordinate native command handling and RTK exemption, while PostTool forwards integer `exit_code` for error-log compression. Core selects eligible lossless TOON candidates. The plugin's Tool Ready option currently has no effect because the underlying check is hard-disabled.

The plugin declares `tokenless_retrieve` in its manifest; the host tool policy must
allow it for recovery to be usable. Prompt submission rebuilds authorization from
the current history. Automatic compaction revokes all previous Marker grants
because the event supplies counts rather than retained messages. Markers that
survive compaction become usable again at the next prompt submission; newly
compressed results can be recovered immediately.

Tokenless processes only the result delivered by OpenClaw. On legacy hosts such as
2026.8.2, registering any applicable result middleware causes the host to cap each
text block at 100,000 UTF-16 code units before the callback, even if the middleware
returns no replacement. Large `details` may also be truncated, losing fields such
as exit status. Fail-open preserves this received result; it cannot recover text
or metadata already removed by the host. A clipped JSON document may therefore
pass through without compression. These hosts remain supported within that limit.

For full native text input at this boundary, prefer an OpenClaw build containing
[upstream commit `2f620b970a04`](https://github.com/openclaw/openclaw/commit/2f620b970a0458531588d6c8067540164197580e).
The tested build and the earlier release both report `2026.10.2`, so the version
string alone does not establish that the fix is present. Legacy nested
`toolResult` normalization, individual tools and downstream model-context budgets
can still limit output. Tokenless does not automatically read a saved full-output
file or restore a discarded tail. Set `post_tool_enabled: false` to stop Tokenless
from registering this middleware; other plugins may still register their own.

The optional `selective-claw` context engine has its own configuration under
`plugins.entries.selective-claw.config`, separate from the response adapter:

```json
{
  "plugins": {
    "entries": {
      "selective-claw": {
        "config": { "enabled": true, "freshTailTurns": 3, "dbPath": "~/.openclaw/selective-claw.db" }
      }
    }
  }
}
```

`~/` expands to the current user's home directory. With no `dbPath`, the archive
is `selective-claw.db` under `OPENCLAW_STATE_DIR`, or under `~/.openclaw` when that
variable is unset. Setting the plugin's `enabled` option to `false` skips database,
context engine and recall tool registration.

The context engine keeps the recent turns intact and fills the remaining locally
estimated token budget with a contiguous suffix of historical summaries. Omitted
turn ranges include an `expand_turn` marker when it fits; otherwise a host warning
still records the omitted range. Original archived messages remain available. If
the recent tail alone exceeds the budget, assembly throws `TokenBudgetExceededError`
(a `RangeError` subclass exported from the plugin entry). Hosts can inspect
`requiredTokens`, `tokenBudget`, `freshTailTurnCount`, and `freshTailMessageCount`,
then reduce recent input or increase the budget before retrying. Tool-call and
tool-result payloads are never truncated to fit.

Missing, non-finite or non-positive host budgets use the existing 128,000-token
default. When no omission marker fits, the model cannot see the omitted range;
host logs do not guarantee that it will discover or recover the missing context.
Archive recall numbering and cache behavior are unchanged. This bound applies
only to a successful plugin result under its local estimator, not host-added
messages or the provider's token count. OpenClaw 2026.5.22 catches assembly
failures and continues with the original pipeline messages, so rejection by
this plugin does not enforce a host-wide request limit.

#### Selective-Claw archive write failures

Selective-Claw groups the message inserts of each bootstrap or history-reconciliation
batch in one SQLite savepoint. A failed batch rolls back its inserts and propagates
the original error, so an empty archive remains eligible for the initial import.
Resolve the storage failure, such as exhausted capacity, then retry the failed
operation. Previously partial imports from older code are not repaired automatically.

An import inside a caller-owned SQLite transaction still needs the caller's commit.
SQLite can itself abort that entire transaction on errors such as `SQLITE_FULL`;
callers must handle that outer failure. Cleanup cannot guarantee rollback through an
unusable connection. If savepoint cleanup also fails, the plugin logs that secondary
error and still propagates the original import error. This warning alone does not
establish whether SQLite has already ended the transaction. Reopen the plugin's
database connection before reuse if cleanup cannot be completed. This batch
boundary does not cover later summarization or
assembly failures, other lifecycle calls, or earlier committed messages. No schema
migration is required.

#### selective-claw recall window

`expand_turn` uses the turn numbers of the last successfully assembled context window.
Each `assemble` replaces both the in-memory recall window and its SQLite mapping to the
original archived turns. `afterTurn` continues archiving messages and generating summaries
without changing that published window. A complete turn whose archived messages match its
published roles and content can be recovered after cache eviction or a restart. Its saved
message boundary excludes rows later appended to the same archive turn. If the boundary
or published representation cannot be recovered, the turn is missing after cache loss.
This includes partial or rewritten turns, mismatched tool role spellings, and older
mappings saved without a message boundary. Numbers outside the window use the existing
direct archive lookup and return the stored role and content. A label retained from an older
window is resolved against the latest successful window: if that number now identifies a
different turn, `expand_turn` returns that turn's content without indicating the remap,
rather than reporting the stale label as missing. For example, label `1` can change from
archive turn 3 to turn 6 after a later assembly. Calls in one session have no window or
run identifier to distinguish those labels; concurrent runs share this same limitation.

Each assembly reads the session's saved mapping. An exactly matching mapping is reused
without an alias write transaction, so an already published window does not need a writer
lock merely to republish unchanged aliases. First publication or any mapping change still
requires a write. Earlier message imports and summary updates may also write; this does
not make the whole assembly read-only or coordinate concurrent runs in one session.

Saving a new or changed mapping is required: a SQLite write failure rejects `assemble` before new recall-cache
entries or a context result are published, retaining the previous complete mapping. The host
receives a context-assembly error; the plugin does not silently fall back or retry the write.
An operator must repair the archive's write access, available space, or other reported SQLite
problem before retrying the operation. Message imports that happened earlier in the call are
not rolled back. If savepoint cleanup also fails, the plugin logs that secondary error
while propagating the original alias-write error. A warning does not establish that the
connection has recovered; reopen the plugin's database connection before reuse.
`afterTurn` does not write recall aliases. The additive `recall_aliases` table
does not rewrite archived messages; older versions ignore it and reverting restores the
previous recall behavior.

### Hermes

The plugin takes effect in a new Hermes session. Restart Hermes and run a JSON-returning or noisy
command tool to verify result replacement; PreTool RTK block-and-retry rewriting defaults to off
and activates only when `TOKENLESS_HERMES_PRETOOL_RTK=1` is set in the Hermes environment. When bare
`tokenless` resolves on the shell `PATH`, a Marker can ask Hermes to run `tokenless retrieve`; the
successful recovery result is returned without another compression pass. For failing shell commands
without a separate host `error` envelope field, Hermes forwards `exit_code`
so Core can compress large diagnostic output while preserving facts cleanly. A `terminal` call that
exits non-zero or times out counts as failed even when Hermes labels it `ok`.

JSON returned by other Hermes tools stays valid JSON with its top-level fields, because Hermes reads
values such as `bytes_written` and `success` from it. These results do not use TOON or another text
form. `todo` results are never shortened, because Hermes restores its todo list from them. Diagnostics
for a failed JSON object result are added as an `additional_context` field.

Uninstall disables the plugin and removes the installed `plugin.yaml` and
`__init__.py` links. Other files in the plugin directory are preserved.
If either entry has been replaced, or a broken link points to a different
installation prefix, the adapter stops before disabling the plugin. Inspect the
reported path and move any local customization aside before retrying. Hermes
may keep `tokenless` in `plugins.disabled` until the next enable.

### Qoder

Qoder IDE and qodercli may cache plugin configuration. Fully restart the IDE after enabling or upgrading. If an old hook path is reported, see [Qoder plugin cache issue](troubleshooting.md#qoder-plugin-cache-issue).

For lazy-loaded MCP calls (`tool_name: "mcp_call"`), the Qoder adapter resolves the target tool name from `mcp_context` (`server_name` and `tool_name`) and falls back to `tool_input.toolName` (plus optional `serverName`/`server_name`), keeping bare names under the `mcp__` namespace so they never collide with native file or shell tool categories and always stay on the `api_response` route, while skipping telemetry-only `mcp_list`, `mcp_get`, and `mcp_call` callbacks (`mcp_operation` + `mcp_invocation_path`). Multimodal MCP content-block results pass through unchanged. Text-only MCP content-block arrays wrap bare omission-notice strings as `{"type": "text", "text": "..."}` (with a leading newline when the preceding block lacks one) and return a raw JSON array when net savings hold, while generic structured objects remain serialized as JSON strings.

### Claude Code

The marketplace plugin takes effect after restarting Claude Code. The install script may also offer a plugin refresh command.

### Codex

The bundled Codex `install.sh` and `uninstall.sh` scripts use
`anolisa/codex-marketplace` under `XDG_DATA_HOME` (default `~/.local/share`).
Back up and move conflicting files aside before retrying installation.
When the installer creates `marketplace.json`, it records ownership with a
hard link named `.tokenless-manifest` beside it. After deregistration the
uninstaller removes the matching plugin link. It removes the manifest only
if it is unchanged and still shares the same file with the ownership record.
Older, copied or unmarked manifests are kept, including on file systems
without hard links.

When the standalone scripts uninstall an older adapter or switch from npm
to a source build, they preserve the old marketplace directory. Check any
remaining `tokenless` link before reinstalling. Back up local files before
moving an obsolete directory aside.

The managed `anolisa adapter enable tokenless codex` command uses
`anolisa/codex-marketplaces/<marketplace>/`. Disabling the adapter removes
the entire directory recorded in its receipt, which can be the old
`anolisa/codex-marketplace` path. Keep personal files outside both locations.

Codex lifecycle and detection scripts use `HOME` for user-local Codex and Tokenless CLI discovery only when it is an absolute path. An unset, empty or relative `HOME` adds no user-local candidate. Absolute paths containing spaces remain supported. Explicit `CODEX_BIN`, `PATH`, and system CLI discovery retain their existing priority. This rule applies only to CLI discovery.

The plugin loads in a new Codex session. Close the old session and start a new one before verifying behavior. Codex PostToolUse cannot replace or suppress the original output, so the plugin does not append compressed content or record response-compression candidates. It adds context only for classified environment failures. Actual first-pass savings come from RTK rewriting supported shell commands before execution.

### DeepSeek Harness

The native bundle loads when the selected DSH profile starts. After enabling
or changing its profile patch, restart `dsh --profile <profile>`, run a tool
that returns compressible JSON, and inspect `tokenless stats list`. Disable the
adapter with `anolisa adapter disable tokenless dsh`; the receipt already
records the profile names, so disable does not accept another `--profile`.

### OpenCode

Schema compression uses the host's model-facing JSON Schema while preserving its runtime
parameter validator. Hosts that expose only a runtime validator skip schema compression;
response compression and command rewriting remain available.

OpenCode discovers global local plugins at startup. For an ANOLISA-managed installation, use:

```bash
anolisa adapter enable tokenless opencode
anolisa adapter status tokenless
anolisa adapter disable tokenless opencode
```

The built-in driver resolves the configuration directory from `OPENCODE_CONFIG_DIR`, then
`XDG_CONFIG_HOME/opencode`, and finally `~/.config/opencode`. It does not read
`TOKENLESS_OPENCODE_CONFIG_DIR`; use `OPENCODE_CONFIG_DIR` for a custom directory shared with
the standalone scripts. Keep the same directory setting when disabling the adapter.

The bundled lifecycle scripts described above remain available for npm and manual installs;
source builds can use `make opencode-install`. These scripts additionally accept
`TOKENLESS_OPENCODE_CONFIG_DIR` as their highest-priority override. Both paths create
`plugins/tokenless.js` and refuse conflicting files or links. ANOLISA enable adopts an existing
link to the same plugin source into its receipt, and subsequent disable removes that link.
Relative links are resolved from their original directory and must match the recorded source
path lexically; links through directory aliases or a different installation prefix are preserved
as conflicts. This keeps cleanup possible after the source directory is removed.

Before enabling through ANOLISA, uninstall a conflicting standalone link using its original
installation profile and any original `PREFIX` or `SHARE_DIR` overrides. For example, from the
Tokenless source checkout, remove a link installed with the default system prefix:

```bash
make opencode-uninstall INSTALL_PROFILE=system PREFIX=/usr
anolisa adapter enable tokenless opencode
```

Keep the original configuration-directory settings for both commands. If using the bundled
`scripts/uninstall.sh`, run the copy in the original adapter bundle with a matching
`ANOLISA_ADAPTER_DIR` if that variable is set. Uninstalling from another prefix leaves the link
in place and exits 0 with a warning; check that the link was removed before enabling. If the
original bundle is unavailable, inspect `plugins/tokenless.js` with `readlink` and manually
remove only the confirmed stale symlink; preserve unrelated files and directories.

To return to standalone management, first complete `anolisa adapter disable tokenless opencode`,
including any pending recovery. Keep reported recovery directories until cleanup succeeds;
standalone scripts do not recover ANOLISA receipts or journals. Then rerun
`make opencode-install` or the bundled `scripts/install.sh`.

Restart OpenCode after enabling or disabling the plugin: an existing process keeps its loaded
plugin, including tool-output replacement, until restart. After enabling and restarting, run a
tool call and inspect `tokenless stats list`.

### Qwen Code

The standalone adapter scripts accept `QWEN_BIN` as an executable name on `PATH`
or an executable file path. Keep the same value for installation, detection,
and removal. With `ANOLISA_DRY_RUN=1`, installation and removal only preview
their actions and do not invoke the Qwen CLI.

The extension loads in a new Qwen Code session. Restart and run one tool call to verify it.

Without the Qwen CLI, cleanup of an existing `~/.qwen/extensions/tokenless`
directory requires Python 3. The uninstaller can remove an empty directory
or one containing only legacy registration files whose top-level name is
`tokenless`. It stops for linked registrations, additional files or unverifiable
records. Back up local changes, restore the Qwen CLI and retry. After RPM
removal, run `qwen extensions uninstall tokenless` to finish cleanup.

### QwenPaw

The adapter is a QwenPaw plugin. The bundled install script, also used by
`make qwenpaw-install`, asks QwenPaw to prepare the bundle in an isolated
profile before publishing it to `<working dir>/plugins/tokenless/`.
Publication requires Python 3 and a filesystem that supports exclusive rename.
The separate `anolisa adapter enable tokenless qwenpaw` command uses ANOLISA's
built-in driver. It checks its own ownership receipt and backs up the previous
directory on managed upgrades. The driver and the script use different
ownership markers, so use the same installer for subsequent upgrades.

That requirement is the `anolisa_tokenless` wheel from the matching GitHub Release, so the first install needs network access. QwenPaw only runs pip when `anolisa_tokenless` is missing from its interpreter's package metadata, so on an offline host `pip install` the wheel into QwenPaw's Python environment first; the same rule means an already installed older wheel is never upgraded by `plugin install`. The install script therefore checks, through the interpreter behind the `qwenpaw` command, that `anolisa_tokenless` imports and carries the SDK surface the plugin needs, and fails when no wheel matched the platform (`requirements.txt` lists Linux x86_64 and aarch64, plus macOS arm64 and x86_64). The plugin itself refuses to register against an older wheel and logs the required release instead of failing at the first model call. The plugin requires the recovery entry points and `PostToolRequest.exit_code` surface introduced through Tokenless 0.9.8. Install the SDK wheel matching the plugin release into QwenPaw's Python environment; older wheels (such as 0.7.14 or 0.8.0) do not provide these APIs. The working directory is resolved like QwenPaw itself: `QWENPAW_WORKING_DIR`, else `COPAW_WORKING_DIR`, else an existing `~/.copaw`, else `~/.qwenpaw`. Without a `qwenpaw` command the install script prints a hint and exits 0 so `make setup` completes on hosts without QwenPaw.

A running QwenPaw hot-loads the plugin; otherwise start QwenPaw. Schema compression and the `tokenless_retrieve` tool apply from the next model call, and command rewriting runs after QwenPaw's approval step, so an approved `execute_shell_command` executes the rewritten command. Tool classification matches the other Tokenless host adapters: `execute_shell_command` is command output (with PreTool RTK rewriting; non-zero failures parse QwenPaw's exit-code header and forward `exit_code` into Core's error branch), explicit file-reading, media-viewing, and context-recall built-ins (`read_file`, `migration_compat_read_file`, `recall_context`, `recall_history`, `recall_history_python`, `view_image`, `view_video`, and `view_audio`) pass through untouched as file content, `tokenless_retrieve` bypasses PostTool compression, and every other tool — remaining built-ins, MCP tools, skills, custom plugin tools, and tools added by later QwenPaw releases — defaults to API response compression without PreTool RTK rewriting (plain text and source code still pass through Core untouched). QwenPaw's own tool-result pruning runs after Tokenless and keeps the head of each result (50000 bytes for the two most recent tool results, 3000 bytes for older ones, overflow written to `tool_results/`), so a recovery instruction at the end of a compressed result survives only while the result fits that budget; the omitted content stays retrievable from the stash with `tokenless retrieve`. Records land under `<workspace>/.tokenless` by default. Set an absolute `TOKENLESS_DATA_DIR` in QwenPaw's environment to override that location; relative paths are rejected. Point `tokenless stats list --data-dir` to the effective directory.

New installations carry a `.tokenless-owner` marker. On upgrade, the installer preserves the complete old directory under `<working dir>/plugins/.anolisa-tokenless-backup.<random>/tokenless` and prints its location; extra user files remain in that backup and are not copied into the new bundle. If the three bundle files already match, the directory and extra files remain untouched; no dependencies are reinstalled on this path. An older installation without the marker, or a foreign directory, is left unchanged when its files differ. To explicitly replace such a directory while retaining it as a backup, set `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1` for the install command. A destination symlink or regular file is always refused. If publication fails, the installer attempts to restore the previous directory and reports the backup location if another path prevents restoration. Preserve anything needed before uninstalling.

When upgrading from 0.9.10 or earlier, an unmarked directory with different
files stops `make setup` at the QwenPaw step with `ownership is unverified`.
Check the path and contents. If you originally used the bundled Tokenless
script, retry just this step once from `src/tokenless` with the same install
settings. For a default installation, run

```bash
ANOLISA_TOKENLESS_FORCE_ADAPTERS=1 make qwenpaw-install
```

Note the backup path and restart QwenPaw to load the new plugin. If you used
`anolisa adapter enable tokenless qwenpaw`, keep using that command for upgrades.

Frozen QwenPaw desktop builds have not
been validated: versions that install dependencies inside the temporary profile
could lose them when that profile is removed.

The uninstall script preserves same-name plugins from other authors. It uses
Python to read the installed manifest before removing an ANOLISA bundle,
including when the QwenPaw CLI is unavailable. If the script cannot read the
manifest, it exits with an error and the component uninstaller keeps the
adapter files for a retry. Inspect the plugin path printed by the script and
follow the reported steps before retrying.

### WorkBuddy

WorkBuddy (Tencent CodeBuddy) shares one hook protocol across its product surfaces: the CodeBuddy Code CLI, WorkBuddy desktop (IDE) and WorkBuddy Enterprise all read a `hooks` key from the user-level `~/.codebuddy/settings.json`, following the Claude Code matcher-group shape. Recent CodeBuddy CLI releases also ship a plugin system, but `settings.json` hooks remain the only integration surface common to all three hosts, so the bundled lifecycle script merges the Tokenless hook groups there:

```bash
# After `make -C src/tokenless install` (or the RPM) staged the adapter resources:
make -C src/tokenless workbuddy-install
# or run the script directly:
bash ~/.local/share/anolisa/adapters/tokenless/workbuddy/scripts/install.sh
# remove again:
bash ~/.local/share/anolisa/adapters/tokenless/workbuddy/scripts/uninstall.sh
```

User-configured hooks and every other settings key are preserved; the uninstall script removes only the Tokenless-owned entries. Both scripts rewrite `settings.json` through a temporary file and never loosen the existing file mode, because the `.codebuddy` home may carry credentials (`settings.json.env` officially supports `CODEBUDDY_API_KEY` and auth tokens); a newly created `settings.json` defaults to `0600`. The staged file must also come back with the original owner and group: when that restore is not permitted — a cross-account run without privilege to `chown` — both scripts abort with `cannot preserve the ownership of …` and leave the existing `settings.json` untouched instead of replacing it with a file whose `0600` mode the real owner may no longer be able to read. Re-run the script as the file's owner. When `settings.json` is a symlink — the usual shape for a dotfiles-managed setup — both scripts resolve it and rewrite the file it points at, so the link survives and the hooks land in the config the user actually manages; a link that points nowhere, or at something that is not a regular file, is refused with `… is a symlink to …` rather than replaced. The resolved target must also belong to the same account as the link: a privileged cross-account run refuses `… is a symlink to …, which is owned by uid …` instead of writing wherever the link points, so a dotfiles link keeps working while a link planted at somebody else's file cannot redirect the rewrite.

The rewrite hook emits WorkBuddy's `modifiedInput` partial field override together with `permissionDecision: "allow"`, which the official PreToolUse contract requires for parameter changes to take effect (the contract's troubleshooting guidance says the tool keeps its original parameters under any other decision). Because `allow` bypasses the host permission prompt, the hook only emits it for attested rewrites. Protocol v2 moved the rtk run into the Tokenless Core, which deliberately reports Allow verdicts (rtk permission rules approved) and Ask/Default verdicts (unattested) identically to hooks, so the hook cannot prove the attestation. The WorkBuddy contract cannot combine `modifiedInput` with a confirmation prompt (`ask` would silently drop the change), so by default the hook passes the original command through unchanged and keeps the host's normal permission flow. Users who accept running rewrites without the host confirmation can set `TOKENLESS_WORKBUDDY_AUTO_ALLOW=1`; the hook then emits the rewrites with `allow`, and the decision reason records the bypass. Response compression replaces the tool result via `updatedToolOutput` when the hook runs under the CodeBuddy Code CLI. The CLI host is recognized through multi-signal classification in which every signal fails safe to the non-CLI path: `CODEBUDDY_FORCE_HEADLESS_BUNDLE` (set by WorkBuddy hosts before spawning the headless bundle since CLI 2.136.0) is positive hosted evidence; `CODEBUDDY_SESSION_KIND=daemon` marks the resident daemon worker (the Daemon Mode reference documents the variable as the worker type, and `daemon start` forks the resident child with `--serve` prepended); a CLI-binary ancestor (`codebuddy` / `codebuddy-code` / `cbc`) carrying a hosted sidecar flag (`--prewarm` / `--prewarm-force` / `--teammate-mode`) is a spawned headless process even in packages predating the marker; a CLI-binary ancestor free of these hosted signals is a standalone CLI. A controlling terminal is deliberately not required — the supported headless shapes (`-p` / `--print` for CI/CD and stdin pipelines, `--acp`, `--bg`, and the user-started `--serve` Web UI) legitimately run without a TTY and the CLI Hooks contract still honors `updatedToolOutput` there. `--serve` is deliberately not hosted evidence: the Web UI reference documents users starting `codebuddy --serve` directly, which is a standalone CLI session; the daemon child with an identical argv shape is separated by the daemon session kind instead. Session kinds other than `daemon` (`interactive` / `bg` / unset) are never treated as hosted evidence because the standalone CLI declares them for its own sessions (`codebuddy --bg` declares `bg`). An absent marker is never treated as proof of a standalone CLI: it only exists from CLI 2.136.0 on, while the declared support range starts at 1.16.0 and the earlier artifacts already ship the hosted modes; a pre-marker sidecar shape carrying none of the hosted signals above is treated as a CLI, which is benign because such a bundle executes the same CLI Hooks contract. `CODEBUDDY_PROJECT_DIR` cannot discriminate either because the IDE Hooks reference documents it for IDE hook scripts too (CLI hooks require CodeBuddy Code v1.16.0 or newer). The host is classified before any compression runs, so non-CLI hosts do no compression work and create no compression statistics or stash entries: the PostToolUse hook still spawns one `tokenless compress` child, which classifies the host and returns the tool result unchanged, and on platforms without `/proc` (macOS) that classifier also runs one `ps` scan per call. The IDE and Enterprise surfaces document only the additive `additionalContext` for PostToolUse, which keeps the original tool result; compressing through it would grow the context instead of shrinking it, so on these hosts compression is disabled and only genuinely additive environment attribution is delivered. Restart WorkBuddy/CodeBuddy after installing or removing; the CodeBuddy CLI `/hooks` panel may ask you to review externally added hooks before they take effect.

The lifecycle scripts are staged by `make -C src/tokenless install`, the RPM, the npm postinstall copy, and the raw `anolisa install` component contract, whose `[[adapters]]` entry for `workbuddy` lays this adapter directory beside the other adapters. WorkBuddy still has no built-in anolisa driver and is not registered with `anolisa adapter enable` in this release; run the lifecycle scripts to install or remove the hooks.

`scripts/detect.sh` is read-only and reports adapter state with the same tri-state exit code as the other lifecycle adapters: `0` = WorkBuddy/CodeBuddy present and the Tokenless hooks installed; `1` = present but hooks not installed yet; `2` = prerequisites missing. A missing `~/.codebuddy` means WorkBuddy/CodeBuddy is not installed, so `detect.sh` reports `2`; `install.sh` treats the same condition as a graceful no-op and exits `0`, so lifecycle runs on hosts without WorkBuddy never fail. Missing `tokenless` or `rtk` binaries are also reported as missing prerequisites (exit `2`) in this release.

The RPM uninstall hook (`%preun`) runs as root, so it removes the hooks only from root's `~/.codebuddy/settings.json`. On multi-user hosts, other users must run `uninstall.sh` themselves.

## AgentScope framework integration

AgentScope is the second Python SDK layer, not a product adapter. Its complete build, version,
attachment, configuration, and validation guidance now lives in
[AgentScope SDK integration](../../../developer-guide/en/sdk/tokenless/agentscope.md). This heading remains as a compatibility pointer for
existing links.

## Verify an Agent adapter

For an Agent adapter, do not treat a zero install exit code as the only success criterion. At
minimum, run:

```bash
tokenless --version
anolisa adapter status tokenless
tokenless stats list --limit 5
```

Then execute a tool task with visible output in the target agent. If `stats list` remains empty, follow [No statistics appear after enabling the adapter](troubleshooting.md#no-statistics-appear-after-enabling-the-adapter).

## Related documents

- [Quick Start](index.md)
- [Python SDK](../../../developer-guide/en/sdk/tokenless/index.md)
- [AgentScope SDK integration](../../../developer-guide/en/sdk/tokenless/agentscope.md)
- [Measuring savings](measuring-savings.md)
- [Configuration and data privacy](configuration-and-privacy.md)
- [Troubleshooting](troubleshooting.md)
