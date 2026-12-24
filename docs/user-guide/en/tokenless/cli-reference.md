# Tokenless CLI Reference

[中文版](../../zh/tokenless/cli-reference.md)

The `tokenless` CLI exposes a unified content-aware compression command, direct schema/JSON/TOON
operations, Stash retrieval, environment status, and statistics. Shared Agent hooks use
`tokenless compress`; the direct commands remain useful for scripts and diagnosis.

## Command overview

| Command | Purpose |
|---------|---------|
| `tokenless compress` | Run one Protocol v2 lifecycle operation |
| `tokenless compress-schema` | Compress Function Calling tool schemas |
| `tokenless compress-response` | Compress JSON/API/tool responses |
| `tokenless compress-toon` | Encode JSON as TOON |
| `tokenless decompress-toon` | Decode TOON to JSON |
| `tokenless retrieve` | Recover a payload truncated into Stash |
| `tokenless env-check` | Report the hard-disabled state of the legacy environment check |
| `tokenless stats` | Query and control local statistics |
| `tokenless rtk` | Run the bundled RTK commands that PreTool rewrites to; see [Bundled RTK commands](#bundled-rtk-commands) |

Use the installed version's help as the final argument reference:

```bash
tokenless --help
tokenless <command> --help
```

## Common input rules

Compression and encoding commands accept input in two ways:

```bash
tokenless compress-response --file response.json

cat response.json | tokenless compress-response
```

- `-f` is the short form of `--file`.
- Without `--file`, input must be provided on stdin.
- The per-call input limit is 64 MiB.
- JSON commands require valid JSON.
- If compression does not reduce the estimated token count, the CLI explains this on stderr and returns the original.
- `compress-schema`, `compress-response`, `compress-toon`, and `retrieve` write their payload to stdout
  byte-for-byte: no trailing newline is added or stripped. Passthrough and no-savings runs therefore
  reproduce the input exactly, so comparing stdout with the input payload is a reliable encoding check.
  For the compression commands the emitted bytes equal the `after` text the statistics recorder
  measures in active mode; in dry-run mode (`TOKENLESS_COMPRESSION_ENABLED=0`) the two differ, because
  stdout keeps the original input while the record stores the smaller predicted candidate as
  `after_text`. A dry-run record's `after_chars` and `after_tokens` therefore describe a predicted
  saving, not the bytes emitted (see [Minimum useful payload](#minimum-useful-payload)).

If Stash cannot open or save a removed payload, `compress-schema` and
`compress-response` report the error on stderr and keep the complete JSON data.
They emit lossless compaction when it saves tokens and otherwise return the
original input. Pass `--no-stash` to allow truncation without retrieval.

### Minimum useful payload

`compress-schema` and `compress-response` have no fixed minimum input size. For
every accepted valid JSON input, the CLI builds a candidate and estimates both
versions as one token per CJK character plus one token per four other characters,
rounded up. In active mode, it emits the candidate only when its estimate is strictly
lower than the original (`after < before`). Otherwise stdout receives the original
input, stderr reports `did not reduce size`, and no statistics record is written.
In dry-run mode (`TOKENLESS_COMPRESSION_ENABLED=0` or
`compression_enabled=false`), stdout always receives the original input; a smaller
candidate is recorded as a predicted saving when statistics or SLS recording is enabled.

The break-even point therefore depends on content and JSON shape, not only on
bytes or characters. A small, pretty-printed JSON payload can shrink through
formatting compaction, while a larger already-compact payload can pass through
unchanged. The description, string, array, and depth thresholds below only decide
when individual transformations run; they are not minimum total payload sizes.
Agent adapters can apply separate pre-spawn size gates; see
[Adapter processing rules](framework-integration.md#adapter-processing-rules).

## `compress`

`compress` is the strict Protocol v2 transport used by shared Agent hooks. The command name is
unchanged, but the wire format is intentionally incompatible with Protocol v1. Every envelope has
exactly four top-level fields: `protocol_version`, `operation`, `attribution`, and `input` for a
request or `result` for a response. Unknown envelope and operation fields are rejected.

PostTool example:

```bash
jq -n \
  --rawfile content build.log \
  '{
    protocol_version: 2,
    operation: "post_tool",
    attribution: {
      agent_id: "my-agent",
      session_id: "session-42",
      tool_use_id: "tool-7"
    },
    input: {
      result_kind: "tool",
      tool_name: "Bash",
      content: $content,
      status: "success",
      content_origin: "command_output",
      command: "cargo build",
      output_optimization: "none",
      capabilities: {
        replace_output: true,
        recovery: {kind: "none"},
        replace_with_text: true
      }
    }
  }' \
  | tokenless compress \
  | jq '{operation, result: (.result | {disposition, content_type, applied_operations, recoverability, output})}'
```

Operations:

| `operation` | Required `input` facts | Result |
|-------------|------------------------|--------|
| `before_model` | `tools`, model-visible context without tools, tool replacement capability, and whether the integration has marker-authorized recovery | Transformed tools and sorted visible Marker hashes |
| `pre_tool` | Tool name, arguments, explicit command field, and argument replacement/block capabilities | Arguments, `passthrough`/`replace_arguments`/`block_and_suggest` action, and `none`/`rtk` output optimization state |
| `post_tool` | Result kind, tool name, content, status, explicit content origin, carried output optimization, and output capabilities | Output, disposition, detected type, applied operations, recoverability, token counts, and Stash keys |
| `retrieve` | Hash or Marker plus the Marker set currently visible to the model | Normalized hash and byte-identical payload after authorization |

When an accepted `before_model` compression reuses an existing schema recovery
payload, its statistics still record the emitted artifact and classify it as
`retrievable`. Refreshing a payload does not make truncation lossless or transfer
rollback ownership. Rejected candidates do not acquire emitted-artifact records;
existing payloads remain available to earlier callers. Historical statistics are
not rewritten by this correction.

`post_tool` is the only operation that enters `PostToolPipeline`. Current production routing is:

- Retrieve results and interrupted or denied calls bypass compression.
- RTK output bypasses compression unless complete execution receipts confirm unchanged bytes and
  the call succeeded. PostTool must supply the exact registered execution command in `command`;
  a missing or modified command retains the bypass. Core restores the original command before routing. Changed or unconfirmed
  output retains the bypass; a tied token estimate does not authorize fallback. Receipt-state
  failures warn and retain the bypass without failing the PostTool operation.
- Tool errors pass through unchanged as `tool_error` when `exit_code` is omitted (preserving prior behavior for unmodified hosts). When a caller supplies `exit_code`, hard execution/signal exits (`126`, `127`, `< 0`, `>= 128`) or outputs shorter than `error_min_input_chars` (default `400` chars) enter Level E1 passthrough, while longer failures enter Level E2 compression across `BuildLogCompressor` (`DiagnosticFailure`), Diff, JSON, and lossless Search path sharing (excluding HTML, Browser Snapshot, Tabular, and Mixed domains) and require `FactInvariantGuard` verification before commit (rolling back to `tool_error` if any fact disappears or any anchor category exceeds `256`). Environment-error attribution (`additional_context`) is retired (`None`).
- Successful JSON uses `JsonCompressor`; compact JSON or TOON may be selected.
- Recognized successful build/test/package-install output uses `BuildLogCompressor`.
  `terminal_cleanup` removes SGR colors. The existing `build_log_reduction` label covers
  both pnpm layout compaction and routine-progress reduction, including combined results.
  Layout-only output is semantically `lossless`, writes no Stash and remains eligible
  with `recovery.kind = none`; progress omissions require recovery and report `retrievable`.
  See [pnpm boundaries](index.md#pnpm-install-output).
- Successful CSV/TSV uses `TabularCompressor` when the host supports arbitrary text replacement.
  Only complete, cell-preserving compaction is applied when both characters and estimated tokens
  decrease; otherwise the original passes through. No Stash or recovery capability is required.
  File-origin results pass through; see [CSV/TSV compaction](index.md#csvtsv-compaction-preserves-complete-tables).
- Other content types pass through until their domain compressor is connected.

Only `disposition: "applied"` means `output` differs from the original. `dry_run`, `passthrough`,
`no_savings`, `recoverability_unavailable`, `timeout`, and `tool_error` carry the original content.
`content_type: "json"` replaces the old JSON label, and `applied_operations` reports the actual
transformations instead of a configured compressor list.

`before_model` and `post_tool` require `capabilities.recovery`: `{"kind":"none"}`,
`{"kind":"shell"}`, or `{"kind":"tool","name":"tokenless_retrieve"}`. Tool names contain
1–64 ASCII letters, digits, underscores, or hyphens. Unknown fields, missing recovery, and the former
`retrieval_available` boolean are rejected. The wire version remains 2; BuildLog uses
existing operation labels and adds no SDK enum. Optional v2 fields (`PreToolCapabilities.post_tool_replacement` and `PostToolRequest.exit_code`, `stderr`, `original_command`, `cwd`) default to backward-compatible behavior when omitted; Core actively consumes `post_tool_replacement`, `exit_code`, and `original_command` (checked alongside `command` against `exclude_commands`), while `stderr` and `cwd` are currently reserved fields accepted for wire compatibility and not yet read by Core (callers can omit them). Because Protocol v2 request payloads enforce `#[serde(deny_unknown_fields)]`, Core must be upgraded before or alongside callers that send any of these fields. Only a static Tool enables recoverable
BeforeModel schema truncation; shell recovery applies to PostTool and does not add
or change Agent tools.

Exit codes are part of the transport contract:

- `0`: a normal operation result, including passthrough, no savings, dry-run, unavailable
  recoverability, RTK not applicable, and tool errors.
- `1`: an operation failed, including a missing RTK launcher or state directory, unauthorized or
  missing Retrieve, Stash failure, or Pipeline failure. The error is written to stderr and no response JSON is emitted.
- `2`: malformed JSON, unsupported protocol version, or an invalid envelope/payload shape.

A `pre_tool` rewrite has 5 seconds, because RTK can wait on `git` without a limit. On timeout
`compress` writes the error to stderr, emits no response JSON and exits `1`, and the processes RTK
started, such as a stalled `git`, end with the rewrite. On Linux and macOS the rewrite runs in a
child `tokenless` process that leads a process group of its own, so a timeout never signals the
caller's other processes. The 5 seconds cover everything the child does after it reads the request,
including opening the configuration and stores, so a caller that stops only `compress` leaves the
child and the processes it started running for at most that long. On Windows the rewrite runs inside
a job object that ends with `compress`, so a caller that stops `compress` also stops the processes
RTK started. If `compress` cannot set up that process group or job, it writes the error to stderr
and exits `1` without running RTK.

The `pre_tool` operation rewrites commands with the RTK library linked into Tokenless; it does not
search `PATH` for a separate `rtk` executable. Rewritten commands call the running `tokenless`
executable by its absolute path as `tokenless rtk`, so they always run the same RTK version.
Under the default `capabilities.post_tool_replacement: "full_retrievable"`, recognized Cargo, pytest,
npm/Jest, Go, and Make build/test commands (direct or wrapped) stay native so their output has a single PostTool owner, and entire commands containing a recognized native `find`, `head`, `tail`, `grep`, or `rg` invocation also stay native. `"lossless_only"` restricts native preservation to `head`/`tail` previews and `find`/`grep`/`rg` searches while letting RTK rewrite build/test calls, and `"none"` disables both exemptions so RTK rewriting applies. Wrapper protection covers direct calls and RTK's built-in prefixes: `env` (including `-u`/`--unset`, `-C`/`--chdir`, `-P`, `--`, clustered short flags such as `-vS`/`-iS`/`-vC`, and bounded GNU `-S`/`--split-string` operands), `command`, `exec`,
`noglob`, `nocorrect`, `builtin`, `timeout`, `time`, `nice`, `nohup`, and `uv run`, including nesting
and shell backslash-newline continuations. `post_tool` shares the same wrapper stripping to recognize shell-invoked `tokenless retrieve` calls and pass their output through unchanged. Process-wrapper options follow the bundled RTK grammar;
unknown options stop recognition. This remains true when `TOKENLESS_SEARCH_PATH_SHARING_ENABLED=0`.
Custom `hooks.transparent_prefixes` are not inspected and may still let RTK rewrite wrapped calls;
other supported commands may also be rewritten.

`head` and `tail` retain their native execution semantics for all arguments, including byte windows
and follow mode. If a recognized call appears in a pipeline or compound command, the entire command
bypasses rewriting. This avoids RTK's `head` → `read --max-lines` structural truncation, which can
omit function bodies inside the requested line window. Explicit `rtk` commands remain explicit.
This PreTool rule does not disable eligible PostTool compression; file-read policy is unchanged.
Recognized `grep` and `rg` calls keep all modes native and use only the search compressor in
PostTool. Disabled search compression, unsupported formats, and no savings preserve the output,
including with `force_json`.

The same protection covers the complete output of compound commands containing a recognized
search, including `grep -q needle Cargo.toml && cargo build`: mixed build/test logs currently
remain unchanged because output boundaries between commands are unavailable. This can produce
larger results than the previous log-compression route. Tokenless does not truncate these
results; only host output limits apply. `git grep`, `xargs grep`, and custom wrapper prefixes
are outside the native grep/rg recognition described here.

Agent-facing `retrieve` authorizes the requested hash against `visible_markers` before reading Stash.
The standalone `tokenless retrieve` command below is a separate trusted local operations path and
does not require model-visibility context.

## Bundled RTK commands

Tokenless links RTK 0.49.0 and exposes its commands as `tokenless rtk`. The behavior
below applies to that subcommand; a separately installed `rtk` on `PATH` can be a
different version. Check `tokenless rtk --version` to confirm the bundled version.

A `--` before the command is the end-of-options delimiter: Tokenless consumes it,
so `tokenless rtk -- ls` runs the same command as `tokenless rtk ls` and
`tokenless rtk -- --version` reports the bundled version. A `--` after the command
name still reaches RTK unchanged, as in `tokenless rtk run -- echo hi`.

### Search flags

`tokenless rtk grep` forwards native search flags to `grep`: `-l` lists matching file names,
and `-m N` limits matches per file. They no longer mean RTK's line-length or display
limits. Use the long options `--max-len` and `--max` before the pattern to control
those RTK display limits. The former RTK `-t` / `--file-type` option is removed;
use `tokenless rtk rg -t rust` for ripgrep's native file-type filtering. Passing `-t` to
`tokenless rtk grep` now exposes the underlying grep's unsupported-option error.

```bash
tokenless rtk grep -l 'TODO' src/*.rs
tokenless rtk grep -m 3 'TODO' src/*.rs
tokenless rtk grep --max 20 --max-len 120 'TODO' src/*.rs
tokenless rtk rg -t rust 'TODO' src/
```

### Shell rewriting

RTK handles supported commands across multiple lines and applies conservative
rules to pipelines. It can rewrite a supported final stage, or a supported producer
when every downstream stage is an allowed display command such as `head`, `tail`,
or `cat`. Pipelines that count or parse raw output may remain unchanged; rewriting
is not guaranteed for every shell expression. `sudo` commands pass through unchanged,
so automatic rewriting does not insert RTK into a privileged command.

Use `tokenless rtk rewrite 'COMMAND'` to inspect a proposed rewrite without executing the
command. It uses RTK's four-code permission protocol: `0` prints an allowed rewrite,
`1` passes through with no output when no rule applies, `2` defers to the host's deny
rule with no output, and `3` prints a rewrite that still requires the host's default/ask
confirmation. Custom shell hooks should handle both `0` and `3` instead of `|| exit 0`
(which discards ask/default rewrites); exiting `0` on `1` or `2` leaves the host's
native passthrough or deny decision intact:

```sh
RC=0
REWRITTEN=$(tokenless rtk rewrite "$CMD") || RC=$?
case "$RC" in
  0) ;; # auto-allow $REWRITTEN
  3) ;; # rewrite to $REWRITTEN, let host prompt
  *) exit 0 ;; # passthrough (1) or host deny (2)
esac
```

Tokenless keeps its recognized build/test commands and native `find`, `head`, `tail`,
`grep`, and `rg` calls, including whole compound commands containing such a call,
outside RTK rewriting as described above. PostTool can share profitable pure path
lists; mixed output and unsupported `find` formats remain native.

### Output recovery

With the default RTK configuration, supported filters store failure output of at
least 500 bytes and explicitly truncated output in a local SQLite recovery store.
When a recovery hint appears, run `tokenless rtk recall HASH` with the displayed hash;
`tokenless rtk recall --full HASH` requests all stored output, and `--from`, `--lines`, and
`--grep` narrow the result. `tokenless rtk recall --list` lists retained entries. Storage limits
and expiry apply, so recall is not a permanent archive. Existing legacy tee
configuration continues to use its file-based recovery mode.

RTK recovery state is scoped to the host OS user, not to a Tokenless tenant or
session. On Linux the default store is `$XDG_DATA_HOME/rtk/recall.db`, or
`~/.local/share/rtk/recall.db` when `XDG_DATA_HOME` is unset. `TOKENLESS_DATA_DIR`
does not relocate it. Sessions sharing the same OS user and RTK store can list
and recall each other's retained output. Configure `RTK_RECALL_DB` in the command
execution environment to select a separate store, or `RTK_RECALL=0` to disable
recovery. Separate paths do not provide an OS permission boundary for the same user.

RTK recall hashes belong to RTK's store. Use `tokenless retrieve HASH` for Tokenless
Stash markers; the two recovery commands are not interchangeable.

## `compress-schema`

Compress one OpenAI Function Calling schema:

```bash
tokenless compress-schema -f tool.json
```

Compress a JSON array:

```bash
cat tools.json | tokenless compress-schema --batch
```

Accepted item shapes (detected per item):

- OpenAI function wrapper: `{"function": {"name", "description", "parameters"}}`
- Direct schema: `{"name", "description", "parameters"}`
- Gemini / copilot-shell wrapper: `{"functionDeclarations": [{"name", "description", "parameters" | "parametersJsonSchema"}, ...]}`; copilot-shell BeforeModel hooks deliver tool declarations in this shape (`llm_request.config.tools`). Declarations inside the wrapper are compressed individually (the parameter schema is read from `parametersJsonSchema` when present, otherwise from `parameters`); the wrapper itself and any sibling fields are preserved.

An array input enables batch handling automatically.

A complete request object with a top-level `tools` array is also accepted. Its
Function Calling entries may be OpenAI `{"function": {...}}` wrappers, Gemini
`{"functionDeclarations": [...]}` tool objects, or bare
`{name, description, parameters}` declarations. Do not pass `--batch` for this
shape; non-function tools and fields outside `tools` are preserved.

If any number cannot retain its exact value during schema parsing (for example,
`18446744073709551617`, `1.234567890123456789`, or `1e-400`), the CLI only removes
formatting whitespace when that saves tokens. Every number and string literal,
description, and batch item is retained. This also applies with `--no-stash` and
in dry-run mode: no descriptions are stashed, and actual or predicted savings
reflect only lossless compaction. Numeric text inside strings does not trigger
this check. The Rust/Python `compress_schema` raw-string API returns the complete
original bytes as `passthrough` without predicting savings. Neither entry can
recover precision already lost before the caller supplies JSON.

```bash
tokenless compress-schema -f request.json
```

Common options:

| Option | Description |
|--------|-------------|
| `-f, --file <path>` | Input file; omit to read stdin |
| `--batch` | Treat the input as a schema array |
| `--agent-id <id>` | Agent identifier in statistics |
| `--session-id <id>` | Session identifier in statistics |
| `--tool-use-id <id>` | Tool-call identifier in statistics |
| `--no-stash` | Do not save truncated descriptions; truncation becomes irreversible |
| `--stash-db <path>` | Override the Stash database; an invalid path is rejected as an override and falls back to the environment or default path |

Default processing rules:

| Item | Default |
|------|---------|
| Maximum function-description length | 256 characters |
| Maximum parameter-description length | 160 characters |
| Drop `examples` | yes |
| Drop `title` | yes |
| Remove fenced and inline code, then collapse whitespace in descriptions | yes |
| Maximum recursion depth | 32 |

After normalization, descriptions at or below their character limit are kept
without truncation or Stash writes. Longer descriptions are truncated so the
emitted text, including any recovery instruction, fits within the limit.

Example:

```bash
tokenless compress-schema -f tools.json --batch \
  --agent-id demo-agent --session-id session-001
```

## `compress-response`

Compress a JSON response:

```bash
tokenless compress-response -f response.json
```

JSON compaction preserves every field, including `debug`/`trace`/`logs`, and retains `null` and empty strings/arrays/objects at every level. Empty array elements keep their positions. A JSON response with repeated member names in any object passes through byte for byte. Record reduction and explicit string, array, and depth limits can still omit content under the existing recovery policy. Common options:

| Option | Default | Description |
|--------|---------|-------------|
| `-f, --file <path>` | stdin | Input file |
| `--truncate-strings-at <n>` | `4096` | String truncation threshold |
| `--truncate-arrays-at <n>` | `32` | Array length that triggers truncation; the first `n` items are kept. Object record arrays use record reduction instead (see below) |
| `--array-tail-preserve <n>` | `8` | Items preserved from the tail of truncated arrays; `0` disables tail preservation. Does not apply to object record arrays |
| `--max-depth <n>` | `8` | Maximum nesting depth |
| `--agent-id <id>` | `cli` | Agent identifier in statistics |
| `--session-id <id>` | — | Session identifier in statistics |
| `--tool-use-id <id>` | — | Tool-call identifier in statistics |
| `--no-stash` | off | Disable reversible Stash |
| `--stash-db <path>` | `~/.tokenless/stash.db` | Override the Stash database; an invalid path is rejected as an override and the CLI falls back to the environment or default path |

Array truncation keeps a head window of `--truncate-arrays-at` items and a tail window of `--array-tail-preserve` items, with a truncation marker in between. Middle items are dropped only when the array is longer than both windows combined, so under the defaults a command can retain `n + 8` items plus the marker; when the two windows cover the whole array, every item is retained without a marker. Set `--array-tail-preserve 0` for head-only truncation.

Object record arrays are an exception. Any array of at least 33 JSON objects is reduced against a base budget of 32 records plus a retrieval marker, regardless of the `--truncate-arrays-at` and `--array-tail-preserve` values. The selection keeps the first 4 and last 4 records, records carrying error or anomaly signals, numeric outliers, and a stable sample of the remaining records; critical records can exceed the base budget. The complete original array is written to the Stash as one entry so `tokenless retrieve` can restore it. Record reduction requires the Stash, so with `--no-stash` every record of such an array is kept instead of reduced.

Override thresholds:

```bash
tokenless compress-response -f response.json \
  --truncate-strings-at 2048 \
  --truncate-arrays-at 16 \
  --max-depth 6
```

Compaction changes formatting; TOON can change the representation when the host accepts text and a round trip preserves values and types. Explicit truncation and record reduction produce bounded views. Save representative samples and compare the result before processing critical payloads.

Stash applies to complete original arrays used by record reduction, truncated strings, the dropped middle segment of other truncated arrays, and deep subtrees. Tail items are kept inline, not stashed. Fields are never removed solely because of their name or an empty value.

Most adapters override these standalone defaults. Their shared shell profile uses `65536`, `128`, and `8`; the other-structured-tool profile uses `1048576`, `65536`, and `32`. Content-retrieval tools are skipped. See [Agent integration · Adapter processing rules](framework-integration.md#adapter-processing-rules) and [User manual · Compression trigger conditions and thresholds](index.md#compression-trigger-conditions-and-thresholds).

## `compress-toon` and `decompress-toon`

JSON to TOON:

```bash
echo '{"name":"Alice","age":30}' | tokenless compress-toon --min-toon-chars 0
```

Payloads shorter than 500 characters pass through unchanged by default: TOON savings on small JSON are near-zero, so the CLI applies the same minimum length as the adapter hooks. Pass `--min-toon-chars 0` to encode any payload that yields token savings anyway. Input is validated as JSON before the length check, so invalid JSON exits with code 2 even when it is below the threshold.

TOON to JSON:

```bash
printf 'name: Alice\nage: 30\n' | tokenless decompress-toon
```

Round-trip verification:

```bash
echo '{"name":"test","value":42}' \
  | tokenless compress-toon --min-toon-chars 0 \
  | tokenless decompress-toon
```

Both commands accept the input as a file instead of standard input:

```bash
tokenless compress-toon --file payload.json
tokenless decompress-toon --file payload.toon
```

`-f` is the short form of `--file`. Without it, the input is read from standard
input, which is what the examples above use.

`compress-toon` supports `--agent-id`, `--session-id`, `--tool-use-id`, and `--min-toon-chars`. When a payload is below the minimum length, has repeated member names in an object, holds a number TOON cannot carry exactly (`1e-400`, `-0.0`, `1e3`, or a decimal longer than an `f64`), or encoding provides no savings, it returns the original JSON and does not record that operation. The exit code is still `0` in these passthrough cases, and the note on stderr is informational only: when scripting, detect whether encoding happened by comparing stdout with the input payload instead of relying on stderr. Passthrough and no-savings runs reproduce the input byte-for-byte on stdout (no trailing newline is added or stripped), so any byte difference means the payload was encoded; checking whether stdout is still valid JSON works as a fallback.

## `retrieve`

This optional instruction in compressed output means that removed content was written to Stash:

```text
12 passing-test lines omitted. If needed, run in shell: tokenless retrieve 0123456789abcdef01234567
```

Retrieve by bare hash:

```bash
tokenless retrieve 0123456789abcdef01234567
```

AgentScope uses its configured static Tool instead of a shell command:

```text
12 passing-test lines omitted. If needed, call tool tokenless_retrieve with hash_or_marker=0123456789abcdef01234567
```

Historical markers remain accepted but are no longer generated:

```bash
tokenless retrieve '<<tokenless:0123456789abcdef01234567>>'
```

Override the database:

```bash
tokenless retrieve 0123456789abcdef01234567 \
  --stash-db ~/.tokenless/stash.db
```

The hash must contain 24 hexadecimal characters and is case-insensitive. The default SQLite Stash TTL is one hour and its live-entry capacity is 10,000. Retrieval fails after expiry or capacity eviction, with `--no-stash`, in dry-run mode, after a failed write, or when a different database path is used.

## `env-check`

Tool Ready is hard-disabled. Text output reports that state without reading the
specification or changing the environment. No environment variable can
re-enable it.

Every JSON invocation returns exactly three fields:

```json
{"tool":"Shell","status":"UNKNOWN","enabled":false}
```

`tool` is the requested tool name, `all`, or `checklist`. The hard-disabled
contract never includes the dormant legacy checklist's `tools` or `summary`
fields.

Report the disabled state for one tool:

```bash
tokenless env-check --tool Shell
```

Report the disabled state for all-tools or checklist mode:

```bash
tokenless env-check --all
tokenless env-check --all --json
tokenless env-check --checklist
tokenless env-check --checklist --json
```

Automatic repair:

```bash
tokenless env-check --tool Shell --fix
```

> While the hard bypass is active, `--fix` does not invoke a package manager or modify the environment. The retained legacy implementation would attempt only missing required dependencies if it were redesigned and re-enabled in a future release.

## `stats`

### Read-only HTTP queries

Run a standalone query service over an existing statistics database:

```bash
tokenless stats serve --data-dir /var/lib/tokenless \
  --credential-file /run/secrets/tokenless-query
```

Both paths are deployment placeholders. `--data-dir` must be an absolute
directory containing `stats.db`; the service never creates or migrates it.
`--credential-file` contains a nonempty ASCII Bearer credential without spaces
(up to 4096 bytes, including any final newline). It is read at startup, so
restart the service after rotation. Mount a credential file or Kubernetes Secret;
AgentSight's backend uses it independently of AgentSight's user login.

The default listener is `127.0.0.1:7397`. Use `--listen <address>:<port>` for
a private service endpoint. Protect remote transport with a private network
or TLS reverse proxy; this listener provides HTTP, not TLS. Startup warns
when the listener is not loopback. On Unix, use owner-only mode 0600 for the
credential file; group/other permissions produce a startup warning without
blocking the service. Authentication precedes reading a batch request body.

A corrupt matching record returns HTTP 500 with `error.code=invalid_record`,
`error.record_id` and `error.field`; no invalid value or content is returned.
Repair the identified source record and retry. Manual `before_id=<record_id>`
queries can inspect older records but deliberately omit data and must not be
treated as complete statistics. After authentication, unknown paths, including
trailing slashes, return 404 before method checks. Both GET routes support HEAD
with the same query validation and status but no response body. HTTP 405 includes
`Allow: GET, HEAD` or `Allow: POST` for the recognized route.

At startup, a source missing `idx_tool_use_id` triggers one warning: tool queries
may scan until an upgraded native recorder opens that database. The service
continues without creating an index or migrating the source.

| Endpoint | Query options or JSON body | Response |
|---|---|---|
| `GET /v1/stats/records` | `limit` (default 50, maximum 100), `before_id`, `session_id`, `tool_use_id` | `schema_version: 1`, `records`, `next_before_id` |
| `GET /v1/stats/records/<id>` | `include_content=true` to request stored text/output | `schema_version: 1`, `record` |
| `POST /v1/stats/records/query` | JSON: `tool_use_ids` (1–128 nonempty IDs, at most 1024 bytes each), `limit` (1–100), optional `before_id`; body at most 1 MiB | `schema_version: 1`, `records`, `next_before_id` |

Every request requires `Authorization: Bearer <credential>`. Missing, invalid,
or duplicate credentials return 401; cookies and query-string credentials are
not accepted. Data responses use `Cache-Control: no-store`.

List responses exclude content. Details return all requested stored content;
`content_included` distinguishes excluded content from null content that was
not stored. Responses over 8 MiB fail with 413 instead of truncating content.
Original record times and fields are preserved, including null historical mode
values and RTK records. Pagination browses the current database and does not
provide recovery after clearing or replacing it.

Errors have the shape `{"schema_version":1,"error":{"code":"..."}}`:
400 for invalid queries, 404 for absent records/routes, 405 for other methods,
500 for corrupt records, and 503 for unavailable/unsupported databases.
Producer CLI/hook processes may exit while this service continues querying
their committed records. Stopping the service does not affect compression.

### Local commands

```bash
tokenless stats summary
tokenless stats summary --json
tokenless stats summary --limit 1000
tokenless stats list --limit 20
tokenless stats show <record-id>
tokenless stats diff <record-id>
tokenless stats diff --session <session-id>
tokenless stats status
tokenless stats enable
tokenless stats disable
tokenless stats prune --older-than 30
tokenless stats prune --older-than 7 --trim-text --compact
tokenless stats compact
tokenless stats clear --yes
```

Without `--yes`, `stats clear` requires terminal input and output for the confirmation. Automation must pass `--yes` explicitly.

Summary gross savings cover the newest selected records (10,000 by default),
excluding dry runs. If that window omits stored rows, retrieval costs and net
savings are omitted because whole-history costs cannot be assigned to the
window reliably. Text output explains the omission; JSON adds `summary_scope`
with `records_selected`, `records_total` and `complete`, counted before dry-run
exclusion. Complete windows retain retrieval and net totals. Counts, records
and costs are read from one SQLite snapshot; no stored data is migrated.
The coverage fields describe the compression rows retained in the database.
During automatic pruning, compression rows and retrieval events can be
removed at different rates.


Dual-run comparison:

```bash
tokenless stats summary --compare <baseline-session> <active-session>
```

A missing session ID fails with a non-zero exit instead of a 0% comparison, matching `stats diff --session`. `stats summary --limit` must be a positive integer; `--limit 0` is rejected at parse time, matching `stats diff --limit`.

If either session contains an unreadable record within the selected window, the command exits with a query error and prints no comparison. `--limit` selects the newest records in each session before decoding. Older records outside that window do not affect the comparison.

The percentage fields in `stats summary --json` (`chars_saved_percent`, `tokens_saved_percent`) and in `--compare --json` (`saved_percent`) are all computed as a saved amount divided by the original, uncompressed amount; the summary and compare fields clamp the saved amount to zero while `stats diff --json` keeps negative values. See [Measuring savings → Saving-rate field definitions](measuring-savings.md#saving-rate-field-definitions).

Inspect one record or the verified stages of one tool call:

```bash
tokenless stats diff <record-id> -U 5
tokenless stats diff --session <session-id> \
  --tool-use-id <tool-use-id>
```

`stats show` prints the complete stored before/after text. `stats diff` explains estimated savings and renders changed lines. Its main options are:

| Option | Applies to | Behavior |
|--------|------------|----------|
| `<record-id>` | One record | Conflicts with `--session` |
| `--session <id>` | Session | Shows a metrics-only overview |
| `--tool-use-id <id>` | Session | Expands one tool call; requires `--session` |
| `-l, --limit <n>` | Session overview | Maximum chains, default `20` |
| `--sort saved\|time` | Session overview | Largest saving first by default, or newest first |
| `-U, --context <n>` | Content diff | Unchanged lines around changes, default `3` |
| `--no-color` | Text output | Disables ANSI colors |
| `--json` | Any scope | Emits schema `1.0` JSON. Session overviews contain only metrics. Record and tool-use reports can include structured diff hunks. |

Content diffing is omitted when either endpoint is unavailable or exceeds 1 MiB, and rendered hunks stop after 500 lines. Take care when using a shared terminal or collecting output because record and tool-use diffs can contain stored source text. See [Measuring savings](measuring-savings.md) and [Configuration and data privacy](configuration-and-privacy.md).

`stats status` reports the local-statistics and SLS switches plus the configured `stats.db` row and text retention policies and their source (`env override`, `config file`, or `default`). The current status path does not read the compression switch, so it does not display `compression_enabled`; inspect `TOKENLESS_COMPRESSION_ENABLED` and `~/.tokenless/config.json` for that setting.

Prune old records or stored text payloads, and reclaim SQLite disk space:

```bash
tokenless stats prune --older-than 30 --json
tokenless stats prune --older-than 7 --trim-text --compact
tokenless stats prune
tokenless stats compact --json
```

`stats prune` options:

| Option | Behavior |
|--------|----------|
| `--older-than <days>` | Positive integer cutoff in days; omitting it applies the effective policy (default `30` days for rows, `7` days for text; exits `2` if both windows are disabled via `0`/`null`) |
| `--trim-text` | Clear stored before/after text payloads and orphaned `compression_artifacts` while preserving numeric counts and `retrieve_events` |
| `--compact` | Run best-effort `VACUUM` and non-blocking `PRAGMA wal_checkpoint(TRUNCATE)` after pruning |
| `--json` | Output schema `1.0` JSON counts (and optional `reclaim` details when `--compact` is set) |

`stats compact` runs best-effort `VACUUM` and non-blocking `PRAGMA wal_checkpoint(TRUNCATE)` while keeping `0600` permissions on `stats.db`. `stats clear --yes` also runs best-effort WAL truncation and `VACUUM` after clearing all tables.

## Errors and degradation

- CLI errors are written to stderr and return a non-zero exit status.
- Hooks and plugins normally catch errors and pass through the original response.
- No compression savings is not an error; the CLI returns the original.
- If the Stash database cannot open or save a removed payload, `compress-schema`
  and `compress-response` report the error and keep the complete JSON data.
- With `--no-stash`, either command may truncate without retrieval. See
  [Common input rules](#common-input-rules).

See [Troubleshooting](troubleshooting.md) for input, database, and adapter errors.
