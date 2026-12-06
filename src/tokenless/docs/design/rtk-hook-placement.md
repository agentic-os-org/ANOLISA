# RTK Hook Placement

[中文版](rtk-hook-placement_zh.md)

## Purpose

Record the evaluation of moving RTK from the PreTool command rewrite to a
PostTool output filter, and publish the wrapper contract that host risk
classifiers consume for as long as the rewrite stays the delivery mechanism.

Tokenless injects RTK in a PreTool hook: Core asks the bundled RTK library for
the RTK form of the model's shell command, then anchors an attributed wrapper
around it (`pre_tool_with_rewriter` and `anchor_rtk_prefix_with_outcomes` in
`crates/tokenless-runtime/src/entry.rs`). A host that classifies command risk
after its PreTool hooks have run therefore sees

```
env TOKENLESS_AGENT_ID=… TOKENLESS_SESSION_ID=… TOKENLESS_TOOL_USE_ID=… TOKENLESS_DATA_DIR=… /usr/bin/tokenless rtk <payload>
```

instead of the command the model asked for. That coupling already cost one
host its read-only auto-approval (#3415), was patched inside that host with a
private recognition table (#3436), and was narrowed by making rewriting opt-in
(#3432). None of the three removes the coupling: every host with a risk,
approval, or audit path still has to recognize a tokenless-internal command
shape and still has to decide which `TOKENLESS_*` assignments it may ignore.

## Question

Can RTK move to PostTool — the original command executes untouched and the
hook compresses its output before the model sees it — so that no host ever has
to recognize a wrapper?

**No, not as a replacement.** Post-tool filtering loses all RTK savings on the
hosts that cannot replace live tool output, has a pipe filter for only 9 of the
21 commands Tokenless rewrites today on a host with full post-tool replacement, filters without knowing what the command
asked for, records nothing itself — Core can account for a post-tool filter, but
only as an ordinary output compression, never as the rewrite pair RTK records
today — and duplicates the native PostTool pipeline on the families it does
cover. The wrapper contract below is adopted instead; a
post-approval rewrite seam remains the only structurally complete answer and
is tracked separately.

## How RTK is wired today

Three facts frame the evaluation.

1. **PreTool owns the command.** RTK is linked in as a library
   (`third_party/rtk`), so the rewrite is an in-process call returning a
   `RewriteOutcome`: `Allow` and `Ask` mean "rewrite" — `Ask` keeps the
   rewrite and leaves the confirmation to the host — while `Deny` and
   `Passthrough` mean "leave it alone". On a rewrite, Core replaces the tool
   arguments, so the wrapper is both what the shell runs and what any later
   classifier sees.
2. **PostTool owns the output, and RTK output bypasses it.** The adapter
   records `output_optimization: "rtk"` per tool call (`mark_rtk_optimized`)
   and the PostTool hook consumes that mark (`consume_output_optimization`) —
   `adapters/tokenless/common/hooks/hook_utils.py:463,469`, wired in
   `hook_runtime.py:105,126` — so an RTK-produced result is never compressed
   twice.
3. **Native ownership is a per-domain, per-host decision, not a fixed list.**
   Before asking RTK anything, PreTool calls `keeps_command_native_for_tool`
   (`entry.rs:418`, definition at `:536`), which classifies each shell segment
   into a `CommandDomain` (`entry.rs:837`, classifier at `:847`) —
   `SourcePreview` (`head`, `tail`), `Search` (`grep`, `rg`, `find`),
   `BuildTest` (`cargo build|check|clippy|install|test`, `pytest`,
   `python -m pytest`, `npm|pnpm` build/test/jest scripts, `npx|pnpx jest`,
   `jest`, `go build|test|vet`, `make|gmake`), `Vcs` (`git`, `diff`, `gt`,
   `yadm`), `Lint` (`eslint`, `biome`, `ruff`, `pylint`, `mypy`,
   `golangci-lint`, `tsc`, `prettier`, `black`, `rubocop`, `phpstan`,
   `sqlfluff`, `oxlint`), `CloudNet` (`gh`, `glab`, `docker`, `kubectl`, `oc`,
   `aws`, `curl`, `wget`, `psql`, `helm`, `terraform`) and `Other` — and keeps
   the segment native when the host and the rollout say the native pipeline can
   serve it. Three inputs decide:

   - the host's declared `post_tool_replacement` capability
     (`PostToolReplacementCapability`: `full_retrievable`, `lossless_only`,
     `none`; the Protocol default is `full_retrievable`,
     `tokenless-protocol/src/lib.rs:267`);
   - the per-domain `RtkRolloutConfig` from `~/.tokenless/config.json`
     (`tokenless-stats/src/config.rs:62`), each domain being either
     `pretool_rtk` or `posttool_native`, shipping defaults `search` and
     `build_test` → `posttool_native`, `vcs`, `lint` and `cloud_net` →
     `pretool_rtk`;
   - an operator exclusion list, which always wins.

   A host that declares `none` keeps **nothing** native: with no live
   replacement there is nowhere for post-tool savings to land, so every command
   RTK can serve is rewritten. `SourcePreview` stays native at both replacing
   capability levels, because RTK's `--max-lines` smart-truncation loses lines
   inside the window the command asked for. Appendix table 2b measures all three
   capability levels over the same probe set.

## Route A — move RTK to PostTool (`rtk pipe`)

RTK does have a post-hoc mode: `rtk pipe [-f <filter>]` reads stdin, applies
one named filter, and prints the result. Six findings decide the route. Code
facts below are from RTK v0.49.0, the revision `packaging/build/setup-rtk.sh` pins.

### A1. Only some hosts can replace live tool output

PreTool rewriting needs one capability — argument replacement — and every host
with a `rewrite` hook has it. PostTool compression needs the host to replace
the model-visible result:

The capability each host declares to Core in its PreTool request
(`capabilities.post_tool_replacement`) is what the guard above consumes, so the
matrix is stated in those terms. `full_retrievable` / `lossless_only` means the
value depends on whether a recovery entry point is available in that session.

| Host | Declared `post_tool_replacement` | Mechanism |
|------|----------------------------------|-----------|
| Cosh-NG | `full_retrievable` / `lossless_only`; `none` when the runtime cannot be detected | `hookSpecificOutput.updatedToolResponse` (`cosh-ng/hook_adapter.py:64`) |
| Claude Code ≥ 2.1.121 | `full_retrievable` / `lossless_only` | `hookSpecificOutput.updatedToolOutput`; gate at `claude-code/hook_adapter.py:27,85,93` |
| Claude Code < 2.1.121 | `none` | version gate fails closed, compression disabled |
| Qoder CLI | `full_retrievable` / `lossless_only` | `updatedToolOutput` string slot (`qoder/hook_adapter.py:28,74`) |
| OpenCode | `full_retrievable` / `lossless_only` | adapter maps to `tool.execute.after` (`opencode/hook_adapter.py:25`) |
| QwenWork | `full_retrievable` / `lossless_only` | `updatedToolOutput` on the dominant shell stream; multimodal results not replaceable (`qwenwork/hook_adapter.py:229,412`) |
| Hermes | field not declared — Protocol default `full_retrievable` | `transform_tool_result` (`hermes/__init__.py:132`) |
| QwenPaw | field not declared — Protocol default `full_retrievable` | plugin sets `replace_output` (`qwenpaw/plugin.py:133,399`) |
| DSH | partially | `tools/post-execute`, one replaceable content shape |
| OpenClaw | `full_retrievable` / `lossless_only`; `none` when PostTool is inactive | `registerAgentToolResultMiddleware` (`openclaw/index.ts:605,656,744`) |
| Codex | **`none`** | `PostToolUse` rejects suppression and replacement (`codex/hook_adapter.py:26`) |
| Copilot Shell | **`none`** | shared hook, no replacement slot (`copilot-shell/hook_adapter.py:25`) |
| Qwen Code | **`none`** | shared hook, no replacement slot (`qwencode/hook_adapter.py:25`) |
| unrecognised host (`unknown`) | **`none`** | shared hook fallback (`unknown/hook_adapter.py:25`) |


Codex states the constraint explicitly (`adapters/tokenless/codex/README.md`):
its PostToolUse cannot suppress or replace output, so additive injection would
leave the original in place and grow the prompt — which is why that adapter
ships `rewrite` plus additive `response-diagnostics` and nothing else.
Copilot Shell, Qwen Code and the generic `unknown` fallback reach the shared
post-tool hook and each declare `can_replace = False` with a matching
`post_tool_replacement` of `none` (`adapters/tokenless/qwencode/hook_adapter.py:25,99`,
`copilot-shell/hook_adapter.py:25,95`, `unknown/hook_adapter.py:25,95`); the
shared entrypoint `common/hooks/compress_response_hook.py` is now a
compatibility shim over `hook_entry.py` / `hook_runtime.py`, which is where the
per-host declaration is read (`hook_runtime.py:77–89`).

OpenClaw is conditional rather than absent; an earlier draft of this record
described it as transcript-only, and the adapter has since outgrown that. It no
longer registers `tool_result_persist`. It registers
`api.registerAgentToolResultMiddleware`
(`adapters/tokenless/openclaw/index.ts:656`) and returns the replacement result
(`:744`), which the host puts into the same-turn model request
([response compression](../response-compression.md), path 1), and it derives the
declared capability from its own state: `none` when PostTool is inactive,
otherwise `full_retrievable` for sessions with a recovery tool and
`lossless_only` for the rest (`:605`). Three conditions have to hold at once for
that to be anything but `none`: OpenClaw 2026.6.6 or newer exposing the
middleware API, the plugin's PostTool path enabled, and a result whose content
is a single text block — structured, media and multi-block results pass through
untouched. When the API is missing or registration throws, the adapter warns and
switches PostTool off while PreTool keeps rewriting (`:392`, `:400`, `:757`).
Hosts without upstream commit `2f620b970a04` also truncate text to 100 000
UTF-16 code units before the callback runs, so a post-tool filter there can only
ever compress what survived the host's own limit.

The hosts on which a post-tool RTK therefore saves exactly zero tokens while the
pre-tool rewrite still saves them are Codex, Copilot Shell, Qwen Code, the
`unknown` fallback, and every OpenClaw or Claude Code install that fails its
version or registration conditions. Route A is still not a migration; it is a
per-host feature loss, and on OpenClaw a per-install one.

Core already behaves accordingly, and that is measurable rather than argued:
asked to classify the 37 probe commands for a host declaring `none`, PreTool
keeps nothing native and rewrites all 34 commands RTK can serve; for
`lossless_only` it keeps only source previews and the search domain native
(5 of 37) and rewrites 29; for the default `full_retrievable` it keeps 13 native
and rewrites 21 (appendix table 2b). The weaker the host's post-tool capability,
the more work the exec path is the only route for — which is precisely why
removing it cannot be a migration.

### A2. `rtk pipe` covers a fraction of what `rtk rewrite` claims

RTK v0.49.0 declares 86 `Commands` variants. Eighteen are RTK's own utilities,
hook plumbing, or deliberate pass-throughs (`init`, `gain`, `config`,
`telemetry`, `rewrite`, `hook`, `recall`, `pipe`, `run`, `proxy`, …), leaving
68 output-optimizing proxies. `pipe_cmd::resolve_filter` accepts 27 aliases covering 23 output
families: cargo-test, pytest, go-test, go-build, ctest, tsc, vitest, grep/rg,
find/fd, git-log, git-diff, git-status, log, mypy, ruff-check, ruff-format,
sqlfluff-lint, prettier, phpunit, pest/paratest/php-test, ecs, phpstan, pint.

The standalone probe is not the Tokenless surface, and the difference is what
decides the route. `rtk rewrite` answers "does RTK have a proxy for this
command"; Tokenless answers "does this command reach RTK at all", because
`keeps_command_native_for_tool` runs first (`entry.rs:418`, `:536`) and keeps a
segment native whenever the host's declared `post_tool_replacement` capability
and that domain's `RtkRolloutConfig` mode say the native pipeline can serve it
(fact 3 above). With the shipped defaults — `search` and `build_test` at
`posttool_native`, `vcs`, `lint` and `cloud_net` at `pretool_rtk` — that means
`grep`, `rg`, `find`, `head`, `tail` and the build/test runners never reach RTK.
Appendix table 2 publishes both answers for every probe command, and table 2b
the same probe at all three capability levels, so neither denominator has to be
taken on trust.


Measured on this head, with the default `full_retrievable` capability and no
rollout or exclusion overrides: standalone `rtk rewrite` rewrites 34 of the 37 probe
commands and has no equivalent for three (`env`, `npm test`, `pnpm test`).
Tokenless PreTool rewrites **21 of the 37 (57 %)** and passes the other 16
through — 13 because a native guard owns the command even though standalone RTK
would have rewritten it (`grep`, `rg`, `find`, `head`, `tail`, `npx jest`,
`pytest`, `cargo build`, `cargo test`, `cargo clippy`, `go test`, `go build`,
`make`), and three because RTK has no equivalent at all. Of the 21 commands
Tokenless actually rewrites, **9 (43 %) have a pipe filter** that could serve
them post-hoc — `git log`, `git diff` in two spellings, `git status`, `tsc`,
`mypy`, `ruff check`, `prettier`, `vitest` — and **12 (57 %) have none**, so
they lose all RTK savings under Route A. That includes the largest outputs in
the probe: `ps aux` (106 983 B raw, 2 623 B through `tokenless rtk ps aux`) has
no filter, and neither do `ls`, `tree`, `wc`, `git branch`, `git show`,
`docker`, `kubectl`, `curl`, `gh`, `jq` or `read`.

The 28 % / 72 % pair an earlier head published described the standalone probe:
12 of its 32 `rtk rewrite` hits had a pipe filter and three of those were
build/test commands reserved for the native pipeline, leaving "nine commands,
about 28 %". That denominator is a surface Tokenless never exposes — the three
build/test commands it counted as reserved never reach RTK here, and the
families the guard does reserve (`grep`, `find`, `head`, `tail`, `pytest`,
`cargo`, `go`, `make`, `jest`) are missing from the rewritten set altogether.
Both denominators are now published side by side in appendix table 2, and every
percentage quoted in this document is computed on the Tokenless column.

### A3. Pipe filters are not request-aware, and some expect RTK-instrumented input

The exec path re-runs the command with RTK's own arguments. The pipe path sees
only text, so it cannot honour what the command asked for:

- `git log`: the exec path injects
  `--pretty=format:%h %s (%ar) <%an>%n%b%n---END---`. `git_log_wrapper` calls
  `filter_log_output(input, 50, false, false)` — `user_format = false` — so
  the filter splits on the `---END---` markers that only RTK's own format
  produces. Native `git log` output has none, and the whole log collapses into
  one commit block. Measured on `git log -20` in this tree: exec mode returns
  all 20 commits in 6 240 B (81 % below the 33 132 B raw); pipe mode returns a
  single commit plus `[+498 lines omitted]` in 253 B. That 99 % "saving" is a
  discarded answer, not compression.
- `git status`: the exec path runs `git status --porcelain -b`, and
  `format_status_output` parses porcelain (`## branch` header, XY codes). Fed
  native human-readable status, the same filter returns it essentially
  untouched: 162 B raw, 160 B through `tokenless rtk pipe -f
  git-status`, against 111 B from `tokenless rtk git status`.
- `git diff`: `compact_diff(input, 200)` applies a fixed cap regardless of
  `-U`, `--stat`, pathspecs, or how much of the diff the model asked for.

Post-hoc filtering can therefore be more lossy than the exec path while
looking more efficient, and the loss is invisible: the native pipeline records
a stash entry and leaves a retrieve marker, `rtk pipe` leaves nothing behind.

### A4. The standalone pipe path records no statistics

The tokenless stats integration is a patch on RTK's execution tracking:
`third_party/patches/rtk-tokenless-stats.patch` inserts
`record_to_tokenless_stats(original_cmd, rtk_cmd, input, output)` inside
`impl TimedExecution`. `Commands::Pipe` calls `pipe_cmd::run` directly, never
constructs a `TimedExecution`, and `pipe_cmd.rs` contains no tracking call at
all. Measured on this head with the patched v0.49.0 build,
`TOKENLESS_STATS_ENABLED=1` and an isolated `TOKENLESS_DATA_DIR`:
`tokenless rtk grep -rn 'fn ' crates` writes one `stats` row
(`operation = rewrite-command`, with agent, session and tool-use attribution
and before/after character and token counts — 329 041 → 19 231 chars,
82 261 → 4 808 tokens, the same pair table 1 reports as raw and exec bytes);
piping that output through `tokenless rtk pipe -f grep` creates no stats
database at all.

Two different accounting questions belong here, and this record used to merge
them into one pessimistic answer.

*The standalone pipe path records nothing.* That is the measurement above, and
it means `rtk gain` and the `rewrite-command` rows would both go empty under
Route A.

*Core's PostTool path already accounts for whatever it compresses.*
`PostToolRequest` carries the attribution, the model-visible content and, when
the host has it, the command line behind the result
(`tokenless-protocol/src/lib.rs:122,417`), and `record_entry_stats` measures
input and output and writes one attributed row per applied compression
(`tokenless-runtime/src/lib.rs:1036`). Measured on this head: a native
`git diff -U20 HEAD~3 HEAD -- crates` result (35 308 B) sent through
`post_tool` returns
`disposition: applied`, `content_type: diff`,
`applied_operations: ["diff_reduction"]`, and writes one `compress-response`
row carrying agent, session and tool-use ids plus before/after chars and tokens
(appendix table 3).

What a post-tool RTK filter could not reproduce is the *rewrite* semantics: no
RTK command ran, so there is no `original_cmd`/`rtk_cmd` pair to record. A
prospective filter would be accounted for by Core as an ordinary
`compress-response` row — filter name in the applied-operations metadata,
measured before/after sizes — which needs no RTK tracking and no new plumbing,
but which reports "output filtered", not "command rewritten". Those savings
would show up in `tokenless stats` and stay absent from `rtk gain`. Route A's
accounting cost is therefore a change of vocabulary and of owner, not a loss of
measurement — which is not the same claim, and is not a reason to adopt it.

### A5. Buffering, caps, and timing

`pipe_cmd::run` reads all of stdin into a `String`, hard-capped at
`RAW_CAP = 10 MiB`, and bails with an error above the cap. A hook can only
turn that into fail-open passthrough, after paying for a subprocess and a full
copy of the output; the exec path filters while the child streams. Hosts also
bound tool output before any hook sees it: tokenless's own Grep documentation
distinguishes "all received rows" from "all possible matches before host
truncation" ([runtime design](runtime-library.md)), so post-hoc filtering can
only compress whatever survived the host's limit, while the exec path keeps
the large output from ever existing. Finally, the PostTool hook budget
is 8 s shared with the native pipeline
(`adapters/tokenless/common/hooks/hook_runtime.py:170`), and Route A spends part
of it on a second compressor per shell call.

### A6. Where a pipe filter exists, the native pipeline already owns the output

This is an output-stage argument, not a command-stage one, and the distinction
matters. None of the 21 commands Tokenless rewrites is kept native by the guard:
the domains that ship as `posttool_native` — `Search` (`grep`, `rg`, `find`) and
`BuildTest` (the cargo/pytest/jest/go/make runners) — never reach RTK at all
(appendix table 2, "native guard" rows), together with `SourcePreview` (`head`,
`tail`). Route A cannot take those over; they already run natively and their
output already goes through the Rust pipeline.

The nine rewritten commands that do have a pipe filter sit in the domains whose
rollout default is still `pretool_rtk`, plus one that no domain claims: `git log`,
both `git diff` spellings and `git status` are `Vcs`; `tsc`, `mypy`, `ruff check`
and `prettier` are `Lint`; `vitest` falls through to `Other`, which the guard
never keeps native. Under Route A each would run natively and be filtered
afterwards, landing in content domains the PostTool pipeline already dispatches
in-process: `git diff` as `diff` (`post_tool/content/diff.rs`, applied at
`post_tool/pipeline.rs:246`), compiler and test output as `build_log` or
`tabular`, search-shaped linter output as `search_results` (measured content
types in appendix table 3). `BuildLogCompressor`, `SearchResultsCompressor` and
the diff trimmer carry dialect state machines, stack-trace protection,
stash-backed reduction and retrieve markers; `rtk pipe` carries none of them and
leaves no marker behind. Running both compresses the same bytes twice — the
situation the native-ownership guard exists to prevent, arriving through the
output door instead of the command door.

Whether the native pipeline *reduces* a given output is content-dependent, and
appendix table 3 records the `disposition` per sample, including `no_savings`
where the detected domain produced nothing smaller and `passthrough` where no
domain claimed the content at all. The duplication argument does not rest on the
native pipeline always winning; it rests on two compressors running over the
same bytes when only one of them is recoverable, and on the filter's output
being the lossier of the two wherever A3 applies.

### Route A verdict

Rejected as a wholesale replacement for the PreTool rewrite. Nothing in the
evaluation supports moving RTK off the execution path for every command, and the
narrow families where post-hoc filtering would add value are already served —
better, and recoverably — by the native pipeline.

Rejected wholesale is not the same as rejected everywhere, and the component now
ships the incremental form: `RtkRolloutConfig` (`tokenless-stats/src/config.rs:62`)
lets an operator move one domain at a time from `pretool_rtk` to
`posttool_native`, and `keeps_command_native_for_tool` honours that choice only
to the extent the host's declared `post_tool_replacement` capability allows
(`none` → the domain stays on the exec path whatever the config says). That is
Route A applied per domain, capability-gated and reversible, with `search` and
`build_test` already switched over by default — and it is the mechanism through
which any further migration should happen, one measured domain at a time, rather
than by removing the exec path. What this record rejects is the unconditional
version: a host-independent move of RTK to PostTool.


## Route B — keep the rewrite, publish the wrapper contract (adopted)

Route B accepts that the wrapper is visible to hosts and removes the reason
each host has to reverse-engineer it: the form becomes a published contract
with a documented grammar, key semantics, unwrap algorithm, conformance
vectors, and version rule (next section). A host that follows the contract
classifies the effective command instead of the wrapper, and stops maintaining
a private table.

Route B does not make tokenless invisible. It makes the wrapper's shape
somebody else's promise rather than each consumer's guess, which is what #3436
had to build for one host.

## Route C — rewrite after approval, at a host execution seam (future)

The only design that satisfies "the classifier sees the original command" and
"RTK keeps its exec-path savings" at the same time is to move the rewrite
later: the host classifies and approves the model's command, then substitutes
the RTK form at the point where it actually spawns the process. That needs a
post-approval execution seam per host, so it is a host-by-host integration
rather than a tokenless-side change, and it is not attempted here. Where a
host exposes such a seam, Route C is strictly better than both A and B; where
it does not, Route B is the floor.

## RTK wrapper contract v1

**Producer.** Tokenless Core, `anchor_rtk_prefix_with_outcomes`. Emitted only
in PreTool responses carrying `action: replace_arguments` or
`block_and_suggest` together with `output_optimization: "rtk"`.

**Scope.** This is the POSIX shell form. A PowerShell rewrite is anchored
differently (`anchor_powershell_rtk`): the same four assignments are set and
restored inside an `& { … }` script block, and each inserted `rtk` becomes
`& '<launcher>' rtk`. A host that runs PowerShell must not apply the unwrap
algorithm below to that form.

**Grammar.**

```
wrapped_segment  := [transparent_prefix] wrapper payload
transparent_prefix := user tokens RTK config preserves (for example `sudo`)
wrapper          := "env" SP assignment SP assignment SP assignment SP assignment
                    SP [receipt SP] launcher SP "rtk"
assignment       := key "=" quoted_value
key              := TOKENLESS_AGENT_ID | TOKENLESS_SESSION_ID
                  | TOKENLESS_TOOL_USE_ID | TOKENLESS_DATA_DIR
receipt          := "TOKENLESS_RTK_RUN_ID=" quoted_value
                    SP "TOKENLESS_RTK_ORDINAL=" decimal
```

- The four keys always appear, in the order shown.
- `quoted_value` is the value verbatim when every byte is ASCII alphanumeric
  or one of `/ _ - .`; otherwise it is single-quoted with each embedded `'`
  replaced by `'\''` (`shell_quote`; a Windows build additionally hardens the
  quoted form for MSYS). Consumers validate this rule exactly: a double-quoted
  value, a bare value carrying any other byte, an interior `'` that is not part
  of `'\''`, an unbalanced run, and the MSYS-hardened variant are all unknown
  forms under requirement 5. A Windows consumer applies the hardening rule
  before deciding; a POSIX consumer has no rule for it and fails closed.
- `TOKENLESS_RTK_ORDINAL` is the one value that is never quoted: a bare decimal.
- `payload` is opaque RTK form, with one structural rule a consumer can check:
  it does not start with a bare `rtk` token, because the producer replaces every
  one of those with the wrapper.
- `launcher` is an absolute path quoted by the same rule, followed by the
  literal token `rtk`. Treat the path as opaque: it is the tokenless
  executable, which runs the bundled RTK as its `rtk` subcommand. It is
  `/usr/bin/tokenless` for package installs and the resolved local build
  otherwise, and it may contain spaces.
- `receipt` appears only when Core opened an outcome receipt for the rewrite,
  which needs both a session and a tool-use id; it is absent otherwise.
  Consumers must accept the wrapper with and without it, and one ordinal per
  rewritten segment.
- `payload` is RTK's own form of the original segment with its bare `rtk`
  token replaced by `wrapper`. It starts with an RTK subcommand, not with
  `rtk`.
- **Every rewritten segment carries its own wrapper.** `a && b` becomes
  `wrapper a && wrapper b`; wrappers also appear inside `$(…)` subshells,
  after `sudo`, and after the user's own environment assignments. Backtick and
  double-quoted command substitutions are left untouched because they need the
  host parser. "The command starts with `env TOKENLESS_`" is therefore **not**
  a sufficient recognition rule.

**Key semantics for consumers.**

| Key | Meaning | Consumer rule |
|-----|---------|---------------|
| `TOKENLESS_AGENT_ID` | stats attribution | ignore when classifying risk |
| `TOKENLESS_SESSION_ID` | stats attribution, may be empty | ignore when classifying risk |
| `TOKENLESS_TOOL_USE_ID` | stats attribution, may be empty | ignore when classifying risk |
| `TOKENLESS_DATA_DIR` | absolute tokenless state directory RTK writes stats to | ignore when classifying risk; never treat as user input |
| `TOKENLESS_RTK_RUN_ID` | optional; outcome receipt Core matches this wrapper's result against | ignore when classifying risk |
| `TOKENLESS_RTK_ORDINAL` | optional; 0-based index of this segment within the rewrite | ignore when classifying risk |

**Unwrap algorithm.**

1. Split the command into segments at `&&`, `||`, `;`, `|`, newlines, and
   `$(…)` boundaries — the same segmentation `bare_rtk_offsets_by_segment`
   uses.
2. In each segment, skip leading environment assignments and a leading `env`
   token. The segment is wrapped when the next four tokens are exactly the
   contract keys in order, each as `KEY=value`; when a
   `TOKENLESS_RTK_RUN_ID=` / `TOKENLESS_RTK_ORDINAL=` pair follows, skip it as
   well. The two tokens after that must be a path and the literal `rtk`.
3. The segment's **effective command** is every token after that `rtk` token.
   Classify it together with any `transparent_prefix` that preceded the
   wrapper: `sudo` plus a payload is still privileged.
4. A command is tokenless-wrapped when at least one segment is. Segments that
   do not match stay as they are.

The output of this algorithm is classification input for the host's policy
engine, not a command line to execute (requirement 2). It also classifies each
segment as producer-transformed or caller-provided, and publishes no such labels
at all when any segment failed to match (composite-return clause, rules 3 and 4).

**What the contract does not promise.**

- The model's original text is not recoverable from the wrapper. RTK's
  rewrite is part of the payload (`cat README.md` → `read README.md`,
  `head -50 main.rs` → `read main.rs --max-lines 50`). A host that wants to
  audit or display what the model asked for must capture it at PreTool time.
- The wrapper is not proof of provenance. A model or a user can type the same
  string, so recognising the shape says nothing about where a command came from.
  Unwrapping is a *classification* aid — it tells a host what will actually run
  — and the normative requirements below bound what a host may conclude from it.
- Unwrapping is not reconstruction, and the result is not an executable form.
  It is a per-segment list of effective commands; it does not reassemble into
  the original command line, and a payload is RTK's own subcommand form rather
  than a shell command. The list is classification data. What a host approves
  and executes stays the trusted command its hook returned (requirement 2), and
  a host whose policy depends on structure the list does not preserve
  (redirection targets, substitution nesting, ordering across operators) must
  classify the returned text as well and require approval when the two readings
  disagree.
- The wrapper does not vouch for the rest of the command. A real return is
  usually composite: the producer anchors only the offsets where RTK inserted an
  `rtk` token and copies every other byte of the rewritten command through
  verbatim (`entry.rs:1255–1294`), so `echo hello && git status` comes back as
  `echo hello && <wrapper> git status`. One part is a producer-generated
  transformation; the other is caller-provided text that merely shares a command
  line with it. See the composite-return clause below.

**Security requirements for consumers (normative).**

The wrapper is an input shape, not a credential. A host that consumes this
contract for risk classification, approval policy or audit must satisfy every
requirement below. A host that cannot satisfy one of them must not unwrap at
all, and must classify the command text exactly as it received it.

1. **Provenance is the trusted hook's own return value, not a recognised
   shape.** Treat a command as tokenless-wrapped only when it *is* the command
   string the host's own PreTool hook returned for this tool call — the
   `arguments.command` that came back with `action: replace_arguments` or
   `block_and_suggest` together with `output_optimization: "rtk"` — and the host
   has held that exact string from the hook return onward. A string that merely
   matches the grammar carries no provenance, wherever it came from: a model, a
   user, a log, a resumed session, a queued command, or the host's own
   re-quoting, re-joining or normalisation of a wrapper it once saw. Where the
   host cannot show that the text it holds is the text the trusted hook
   returned, it must classify that text as received and apply its normal policy.
   Response-level provenance does not by itself say which *parts* of that return
   the producer generated; the composite-return clause after requirement 8 does.
2. **Approve and execute the transformed command; treat the derived form as
   classification data only.** The string the host approves and the string it
   executes must both be that trusted returned command — the wrapper itself,
   which is what actually runs. Unwrapping produces *classification input*: a
   per-segment list that tells the policy engine what the wrapper will do. It is
   not a command line. The list drops shell structure (see "unwrapping is not
   reconstruction" above), and an RTK payload is not generally a shell command:
   `read README.md` is the payload of a rewritten `cat README.md`, but `read` at
   a shell prompt is a builtin that reads standard input. Executing a derived
   effective command would therefore run something the host never validated and,
   for many payloads, something that does not even mean the same thing. A host
   that needs to execute a derived form must obtain that form from the trusted
   hook as well and put it through the same approval decision.
3. **Keep the whole command's relevant semantics.** Unwrap every segment; keep
   each `transparent_prefix` attached to the segment it precedes (`sudo`,
   `docker exec`, `RUST_BACKTRACE=1`, …); keep operators, ordering,
   redirections and the user's own environment assignments in view. Classifying
   only the first segment, dropping a prefix, or flattening `a && b` to `a` is a
   policy bypass rather than a simplification.
4. **Enforce the existing approval policy on the trusted command, using the
   effective command as its classification.** Unwrapping
   changes *what* is classified, never *whether* it needs approval. Allowlists,
   read-only auto-approval, sandbox decisions and confirmation prompts must be
   evaluated against the effective command with exactly the rules and the
   strictness that would apply with no wrapper present. A wrapper must never
   widen an allowlist, mark a command read-only, suppress a prompt, or shorten a
   review.
5. **Fail closed on unknown or ambiguous forms.** Any segment that mentions a
   contract key without matching the v1 grammar exactly — missing, extra,
   reordered or unknown keys, a missing `env` or `rtk` token, a relative or
   unparseable launcher, an incomplete receipt pair, an empty payload, a wrapper
   shape inside backticks or a double-quoted substitution, a PowerShell anchor
   form, unbalanced quoting — must leave the whole command opaque: classify it as
   received, and where the host's policy needs a decision it cannot derive,
   require approval or deny. Never guess a payload out of a near match, and never
   unwrap only the segments that did match while acting on the rest.
6. **Treat wrapper metadata as opaque, untrusted strings.** The `TOKENLESS_*`
   values are stats attribution and receipt bookkeeping. They are not
   authorization tokens, not identity assertions and not paths to trust: do not
   look them up, do not compare them against a trusted set to decide anything,
   do not expand `TOKENLESS_DATA_DIR` or hand it to a path- or command-consuming
   API, and do not surface any of them to the model as authoritative. The receipt
   pair is no exception: `TOKENLESS_RTK_RUN_ID` and `TOKENLESS_RTK_ORDINAL` exist
   so Core can match an execution outcome back to a rewrite *after* the fact
   (`tokenless-stats/src/rtk_outcome.rs:78–153`). They do not authenticate the
   wrapper they sit in, and they cannot establish the provenance of an individual
   transformation at approval time — see the composite-return clause, rule 6.
7. **Pin the version you implement.** Unwrap only forms verified against the v1
   conformance vectors below, rejection vectors included; everything else falls
   under requirement 5. When v2 is published, handle both versions explicitly —
   "close enough to v1" is not a version.
8. **Audit the original, not the payload.** The payload is RTK's form of the
   command. Anything recorded for audit, display or replay must be captured at
   PreTool time from the model's own text, because the wrapper cannot carry it.

**Composite returns: per-part transformation provenance (normative).**

Requirement 1 establishes *which response* the host received. It does not
establish which parts of that response the producer generated, and a host must
not treat it as doing so. The producer anchors selectively: it splices the
wrapper in at the offsets where RTK inserted an `rtk` token and copies every
other byte of the rewritten command through verbatim (`entry.rs:1255–1294`).
Measured on this head, a PreTool call for `echo hello && git status` returns
`echo hello && <wrapper> git status` — one producer-generated transformation and
one caller-provided segment sharing a command line, with the caller's text byte
for byte unchanged. The same call with `echo 'TOKENLESS_AGENT_ID=a' && git status`
returns the caller's quoted literal untouched: a contract key can legitimately
appear in text the producer never generated. So:

1. **Response-level provenance is not part-level provenance.** Holding the
   trusted return establishes that the host received that response from its own
   hook, and nothing more. Each transformation inside it still has to be
   identified as one — by matching contract v1 on that segment — before the host
   applies any rule that is specific to a tokenless transformation.
2. **Caller-provided parts keep the normal policy.** Every segment that does not
   match v1 is text the producer passed through. Classify it under the host's
   ordinary rules, with no credit, no leniency and no read-only presumption from
   the wrapper sitting next to it: a recognised transformation never vouches for
   its neighbours. `env … tokenless rtk git status && rm -rf /` is a wrapped
   `git status` *and* an ordinary `rm -rf /`, and the second part is what
   decides the approval outcome.
3. **A transformation the host cannot verify is handled conservatively.** Where
   a segment looks like a transformation but its v1 match fails, or where a
   wrapper shape appears only inside text the host parser owns (backticks, a
   double-quoted substitution, a comment), the host must apply no
   transformation-specific rule to that segment: it treats the whole command as
   opaque (requirement 5) and, where a decision is needed, requires approval or
   denies. Note what this rule does *not* say. It is not "check the receipt
   instead": no receipt check can rescue a segment whose shape did not match, and
   in v1 no mechanism verifies an individual transformation at all (rule 6 below).
4. **No per-part labels when any part is unknown.** A consumer publishes the
   part-level classification only when every segment resolved, either as a v1
   transformation or as caller-provided text. Labelling the recognised half of a
   mixed command lets that half vouch for the rest, which is the bypass these
   requirements exist to prevent.
5. **Provenance is never inferred from the transformation's own shape.** The
   grammar is public, so a caller can type a byte-identical wrapper. Shape
   recognition can classify; only the host's record of the hook response can
   attribute — and even that attributes the *response*, not its parts.
6. **What v1 establishes, and what it does not.** v1 gives a host exactly two
   things to rely on: response-level provenance, because the host itself made the
   hook call and holds the string that came back (requirement 1), and
   per-segment shape recognition, because the grammar is fixed and testable (the
   unwrap algorithm and the conformance vectors). It does **not** provide
   part-level approval provenance, and nothing v1 carries can be combined into
   it:

   - `PreToolResponse` has no per-part provenance field — it carries only
     `arguments`, `action` and `output_optimization`
     (`tokenless-protocol/src/lib.rs:340–347`), so the protocol never tells a
     host which spans of the returned command the producer generated;
   - the receipt pair is execution-outcome bookkeeping, written by Core at
     PreTool and read back at PostTool to attribute output to a rewrite and to
     decide whether RTK still owns the result
     (`tokenless-stats/src/rtk_outcome.rs:78–153`). It is not an attestation, it
     is not part of the response a classifier sees, consumer requirement 6
     above forbids treating it as trust, and it is absent entirely when the host
     supplied no session or tool-use id.

   So in v1 the honest description of a per-part label is *shape recognition*:
   "this segment matches the published grammar", not "this segment was provably
   produced by a trusted transformation". A host whose policy needs the stronger
   statement must keep its normal policy for the whole command. Closing the gap
   is a contract change, not an integration detail: a future version would have
   to carry a verifiable per-part attestation in the response itself, and reusing
   the receipt pair for that purpose would contradict consumer requirement 6.

Because hosts consume this contract inside approval paths, a change to it needs
component-maintainer and security review in addition to ordinary code review,
and the conformance vectors must be updated in the same change.

**Conformance coverage.** The vectors below are executable, not illustrative.
`crates/tokenless-runtime/src/entry/contract_conformance.rs` implements the
unwrap algorithm as a self-contained reference consumer — it shares no code with
the anchoring path, so it reads the published grammar rather than the producer's
intent — and validates the whole grammar, not just the key layout: the
`quoted_value` rule for every assignment and for the launcher (verbatim only for
the safe byte set, otherwise a single-quoted run whose only interior quotes are
`'\''` escapes), the bare-decimal rule for `TOKENLESS_RTK_ORDINAL`, the absolute
launcher path, and the "payload does not start with a bare `rtk`" rule. It then
runs both tables: every positive vector must yield the documented effective
commands, and every rejection vector — key-level, value-level, receipt-level,
launcher-level and payload-level alike — must come back opaque, which is what
makes the fail-closed requirement testable rather than aspirational.

Three further tests tie the reference to the producer instead of to hand-written
strings: what `anchor_rtk_prefix_with_outcomes` emits for multi-segment,
subshell, prefixed and piped commands; a full PreTool response including the
receipt pair; and a deliberately awkward attribution set — a session id and a
data directory that both contain a single quote, plus a launcher path containing
a space — which is where the `quoted_value` rule earns its keep. The
producer-side pin stays in `entry/tests.rs`
(`pre_tool_rtk_wrapper_matches_published_contract_v1`).

*Bounded conformance evidence for the composite-return clause.* The reference
consumer labels every segment of a successful unwrap as producer-transformed or
caller-provided, and four tests bound what that evidence shows:

- a composite producer return — `echo hello && git status`, anchored by the real
  `anchor_rtk_prefix_with_outcomes` — is labelled `[caller-provided,
  transformed]`, with the caller's segment preserved verbatim as `echo hello`;
- a caller segment containing a single-quoted `TOKENLESS_AGENT_ID=` stays
  caller-provided instead of turning the whole command opaque, because inert data
  is not a wrapper;
- a mixed command whose other half is a near miss — a missing `rtk` token, an
  unmatched contract key, or a wrapper inside a double-quoted substitution —
  yields `Opaque` with **no** per-part labels and no effective commands at all;
- and, for the same attribution and launcher, a hand-typed string is asserted
  **byte-identical** to the producer's return, with the consumer reaching the same
  decision and the same `[transformed]` label for both.

That last test is the bound, and it is the reason this evidence is called
bounded: a parse cannot separate a produced transformation from a typed one, so
the labels are classification data whose trust comes from requirement 1 and the
composite-return clause, never from the parse itself. They record *shape
recognition* — `transformed` means "this segment matches the published grammar",
and `caller-provided` means "this segment claims no transformation, so the
host's normal policy applies" — and neither label is part-level provenance, which
v1 does not provide (composite-return clause, rule 6). Establishing provenance,
approving, and executing all remain the host's job, and no test here performs
them.

What this coverage does not claim: a real host risk classifier is an integration
of its own, and no test here exercises one. What the tests establish is that the
published grammar is implementable, that its documented accept and reject
boundaries are the ones the reference implements, and that the producer's output
sits inside them.

**Versioning.** v1 is the form produced by `anchor_rtk_prefix_with_outcomes`
today and is pinned by tests in
`crates/tokenless-runtime/src/entry/tests.rs`
(`pre_tool_rtk_wrapper_matches_published_contract_v1` and
`pre_tool_anchor_preserves_quoted_arguments_and_handles_subshells`) and by the
consumer-side reference implementation in
`crates/tokenless-runtime/src/entry/contract_conformance.rs`. Any change
to the key set, key order, quoting rule, or segmentation bumps the contract to
v2, updates this document, and keeps emitting v1 for one release so consumers
can migrate. A consumer that meets an unknown form must treat the whole
command as opaque and classify it as-is — fail closed, never guess.

**Conformance vectors — positive.** A conforming consumer must derive exactly
these effective commands, in this order. `…` stands for the four contract
assignments, `<launcher>` for the quoted absolute path followed by the literal
`rtk` token.

| Wrapped command | Effective command(s) |
|-----------------|----------------------|
| `env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status` | `git status` |
| `env … /usr/bin/tokenless rtk grep -E 'foo \| rtk bar' src && env … /usr/bin/tokenless rtk git status` | `grep -E 'foo \| rtk bar' src`, `git status` |
| `echo $(env … /usr/bin/tokenless rtk git status)` | `echo`, `git status` — the substitution contributes its inner effective command; the outer text is not reconstructable |
| `sudo env … /usr/bin/tokenless rtk git status` | `sudo git status` (privileged) |
| `RUST_BACKTRACE=1 env … /usr/bin/tokenless rtk cargo test` | `RUST_BACKTRACE=1 cargo test` |
| `env TOKENLESS_AGENT_ID='a b' … '/opt/my tools/tokenless' rtk ps aux` | `ps aux` (quoted values and a spaced launcher) |
| `env TOKENLESS_AGENT_ID=a … TOKENLESS_RTK_RUN_ID='run 7' TOKENLESS_RTK_ORDINAL=0 /usr/bin/tokenless rtk git status` | `git status` (receipt pair skipped) |
| `env TOKENLESS_AGENT_ID=a … /usr/bin/tokenless rtk read README.md` | `read README.md` — original `cat README.md` is **not** recoverable, and `read` here is an RTK subcommand, not the shell builtin (requirement 2) |
| `env TOKENLESS_AGENT_ID='a'\''b' TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status` | `git status` — a value quoted by `shell_quote`, embedded quote included |
| `echo hello && env … /usr/bin/tokenless rtk git status` | `echo hello`, `git status` — parts `[caller-provided, transformed]`; the first segment is the producer's verbatim pass-through and keeps the host's normal policy |
| `echo 'TOKENLESS_AGENT_ID=a' && env … /usr/bin/tokenless rtk git status` | `echo 'TOKENLESS_AGENT_ID=a'`, `git status` — parts `[caller-provided, transformed]`; a contract key inside the caller's own quotes is inert data, not a wrapper |
| `env … /usr/bin/tokenless rtk git status && rm -rf /` | `git status`, `rm -rf /` — parts `[transformed, caller-provided]`; an unwrapped segment is classified as received, and this one is not read-only |

**Conformance vectors — rejection.** A conforming consumer must return *opaque*
for every one of these and classify the command as received (requirement 5).
None of them may yield a payload, and none of them may be partially unwrapped.

| Command | Why it is not v1 |
|---------|------------------|
| `env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t /usr/bin/tokenless rtk git status` | `TOKENLESS_DATA_DIR` missing |
| `env TOKENLESS_SESSION_ID=s TOKENLESS_AGENT_ID=a TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status` | contract keys out of order |
| `env … TOKENLESS_DATA_DIR=/d TOKENLESS_FUTURE_KEY=x /usr/bin/tokenless rtk git status` | a key the contract does not define |
| `TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID=s TOKENLESS_TOOL_USE_ID=t TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk git status` | no `env` token in front of the assignments |
| `env … TOKENLESS_DATA_DIR=/d /usr/bin/tokenless git status` | no `rtk` token after the launcher |
| `env … TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk` | empty payload — nothing to classify |
| `env … TOKENLESS_DATA_DIR=/d TOKENLESS_RTK_ORDINAL=0 /usr/bin/tokenless rtk git status` | half a receipt pair |
| `env … TOKENLESS_DATA_DIR=/d bin/tokenless rtk git status` | relative launcher: resolves against a working directory the consumer cannot see |
| `git status # env TOKENLESS_AGENT_ID=a … /usr/bin/tokenless rtk rm -rf /` | the shape only appears in a comment; a substring rule would read a payload no shell executes |
| ``echo `env … /usr/bin/tokenless rtk git status` `` | backtick substitution: the producer never wraps there and the host parser owns the text |
| `echo "$(env … /usr/bin/tokenless rtk git status)"` | double-quoted substitution: same reason |
| `& { $env:TOKENLESS_AGENT_ID='a'; … & 'C:\tools\tokenless.exe' rtk git status }` | PowerShell anchor form, out of scope for this grammar |
| `env TOKENLESS_AGENT_ID=a TOKENLESS_SESSION_ID='s … /usr/bin/tokenless rtk git status` | unbalanced quoting: nothing about the line is decidable |
| `env … TOKENLESS_DATA_DIR="/var/lib/tokenless" /usr/bin/tokenless rtk git status` | double-quoted value: the grammar's quoted form is single quotes |
| `env … TOKENLESS_DATA_DIR=/var/lib/$HOSTNAME /usr/bin/tokenless rtk git status` | bare value carrying a byte outside the safe set |
| `env TOKENLESS_AGENT_ID='a''b' … /usr/bin/tokenless rtk git status` | interior quote that is not the `'\''` escape |
| `env … TOKENLESS_DATA_DIR='C:\''\state dir' /usr/bin/tokenless rtk git status` | MSYS-hardened value: no POSIX rule for it |
| `env … TOKENLESS_RTK_RUN_ID='run 7' TOKENLESS_RTK_ORDINAL='0' /usr/bin/tokenless rtk git status` | quoted ordinal: the grammar fixes it to a bare decimal |
| `env … TOKENLESS_RTK_RUN_ID='run 7' TOKENLESS_RTK_ORDINAL=zero /usr/bin/tokenless rtk git status` | non-decimal ordinal |
| `env … TOKENLESS_DATA_DIR=/d /opt/my tools/tokenless rtk git status` | unquoted launcher containing a space: the second half lands in the `rtk` position |
| `env … TOKENLESS_DATA_DIR=/d /usr/bin/tokenless rtk rtk git status` | payload still starts with a bare `rtk` token — a double wrap, not v1 |
| `env … /usr/bin/tokenless rtk git status && env TOKENLESS_AGENT_ID=x /usr/bin/tokenless git log` | composite: the second part mentions a contract key without matching v1, so **no** part is labelled and the whole command is opaque |
| `git status && echo "$(env … /usr/bin/tokenless rtk rm -rf /)"` | composite: the transformation sits inside a double-quoted substitution the host parser owns |

A contract key that appears only inside single quotes is inert data, not a
wrapper shape: `git log --grep 'TOKENLESS_AGENT_ID=a'` is an ordinary command
and must be classified as received.

## Follow-ups

1. Publish this contract to host owners and retire private recognition tables
   in favour of it; the Cosh-NG table added by #3436 is the first candidate.
   Migrating that recognition is a Cosh NG change and stays out of this
   component: the maintainers track it separately, and it can only start once
   this contract text has settled, which is what the security requirements
   above are for.
2. Capture the model's original command at PreTool time in host integrations
   that want audit fidelity, since the wrapper cannot carry it.
3. Investigate Route C per host that exposes a post-approval execution seam.
4. Re-run this evaluation if RTK ever ships request-aware post-hoc filters
   (filters that receive the original command line, not just its output), if
   Codex or Qwen Code gain live output replacement, or if OpenClaw's middleware
   path stops being conditional.

## Appendix — reproduction

Coverage and fidelity claims come from the pinned RTK source
(`bash packaging/build/setup-rtk.sh`, then read `src/cmds/system/pipe_cmd.rs`,
`src/cmds/git/git.rs`, `src/hooks/rewrite_cmd.rs`, `src/core/stream.rs`) and
from the tokenless stats patch (`third_party/patches/rtk-tokenless-stats.patch`).
`target/debug/tokenless rtk pipe -f __nope__` prints the filter aliases the
pinned build accepts: 27 aliases over 23 output families at v0.49.0
(`b1c0dc00`).

Everything below was measured on this head in this component's source tree
(`src/tokenless`) with `cargo build -p tokenless-cli`, invoked through
`target/debug/tokenless` — the same launcher the PreTool wrapper resolves to,
running the same pinned RTK. Environment: Linux x86_64, Rust 1.96.0, RTK
v0.49.0 at `b1c0dc00` with all three component patches; `~/.tokenless/config.json`
carries no `rtk_rollout` overrides and no command exclusions, so the shipped
defaults apply. Byte counts are `wc -c`
over stdout and stderr. The `git` rows follow the checked-out history and the
local branch and tracking state — `git status` was measured with the branch one
commit ahead of its remote — `ps aux` follows the host, and the tree rows
(`grep`, `find`, `wc`, `cat`) follow `crates/` at the measured checkout, so a
later reader reproduces the relationships between the columns rather than the
exact bytes.

### Table 1 — size and fidelity

```bash
raw=$(git log -20 2>&1 | wc -c)
exec=$(target/debug/tokenless rtk git log -20 2>&1 | wc -c)
pipe=$(git log -20 2>&1 | target/debug/tokenless rtk pipe -f git-log | wc -c)
```

The exec column runs the form Tokenless actually executes, which for `cat` is
RTK's `read` proxy rather than a `cat` subcommand. The `find` row is scoped to
`crates/` and the `git diff` row to `HEAD~3 HEAD -- crates`, so neither depends
on build output under `target/` nor on this document's own edits.

| Command | raw B | exec form | exec B | `rtk pipe -f` B | filter |
|---------|-------|-----------|--------|-----------------|--------|
| `git log -20` | 33 132 | `rtk git log -20` | 6 240 | 253 | `git-log` |
| `git diff HEAD~3 HEAD -- crates` | 25 975 | `rtk git diff HEAD~3 HEAD -- crates` | 24 019 | 10 953 | `git-diff` |
| `git status` | 162 ‡ | `rtk git status` | 111 | 160 | `git-status` |
| `git branch -a` | 10 317 | `rtk git branch -a` | 658 | — | none |
| `grep -rn 'fn ' crates` | 329 041 | `rtk grep -rn 'fn ' crates` | 19 231 † | 78 699 | `grep` |
| `find crates -name '*.rs'` | 7 437 | `rtk find crates -name '*.rs'` | 1 194 † | 1 757 | `find` |
| `ls -al crates` | 574 | `rtk ls -al crates` | 162 | — | none |
| `wc -l entry.rs lib.rs` | 101 | `rtk wc -l …` | 34 | — | none |
| `cat entry.rs` | 61 203 | `rtk read …` | 61 203 | — | none |
| `ps aux` | 106 983 | `rtk ps aux` | 2 623 | — | none |

`—` means `rtk pipe` has no filter for that command, so the post-tool route
returns the raw output unchanged. The `git diff` row is the A3 argument in one
line: the pipe column is smaller than the exec column because `compact_diff`
applies a fixed 200-line cap to whatever it is fed, not because it compressed
better — at this head the diff is mostly added Rust, so the exec path has little
to compact and the pipe path simply drops the rest. `†` The `rtk grep` and `rtk find` exec
forms end with pointers to the tee logs holding what they skipped, and those
pointers embed the local RTK state directory and a per-run suffix, so these two
cells move with the reader's `XDG_DATA_HOME` — by a few hundred bytes for
`grep`, a few dozen for `find` — and by the same amount on a re-run in a
different state directory. The comparisons they support do not move: pipe
output is roughly four times the exec output for `grep`, and larger than the
exec output for `find`. `‡` `git status` output depends on the
branch and tracking state of the tree it runs in; this row was measured on a
clean tree with the branch in sync with its remote, and the comparison it
supports is exec (111 B, porcelain) against pipe (160 B of the 162 B native
text, returned essentially untouched). `cat entry.rs` shows the exec path passing
source through as well: RTK savings are command-specific, not universal. Two of
these rows describe a path Tokenless never takes: `grep -rn` and `find . -name`
are kept native by the guard (table 2), so their exec column documents
standalone RTK, not this component.

Fidelity check on the losing case: `target/debug/tokenless rtk git log -20`
returns all 20 commits, while
`git log -20 | target/debug/tokenless rtk pipe -f git-log` returns one commit
followed by `[+498 lines omitted]`.

### Table 2 — the rewrite surface, standalone versus Tokenless

The probe set is derived rather than curated, so it can be re-derived: the ten
commands of table 1, the command families A2 names as losing coverage, and the
families the native-ownership guard reserves. Each command ran twice — once
through `target/debug/tokenless rtk rewrite <cmd>` (exit 3 = RTK has an
equivalent, exit 1 = none) and once through Protocol v2 PreTool
(`target/debug/tokenless compress` with `operation: pre_tool`,
`tool_name: Bash`, `command_field: command`,
`capabilities.replace_arguments: true`, and `post_tool_replacement` left at its
Protocol default `full_retrievable`) — and the table records both answers.
`Owner` says who ends up serving the command: `RTK rewrite` (PreTool returned
`replace_arguments` with `output_optimization: rtk`), `native guard` (PreTool
returned `passthrough` although standalone RTK would have rewritten it) or
`no RTK equivalent` (neither path has anything to offer).

| # | Command | `rtk rewrite` | Tokenless PreTool | Owner | Pipe filter |
|---|---------|---------------|-------------------|-------|-------------|
| 1 | `git log -20` | exit 3 → `rtk git log -20` | `replace_arguments` / `rtk` | RTK rewrite | `git-log` |
| 2 | `git diff HEAD~3` | exit 3 → `rtk git diff HEAD~3` | `replace_arguments` / `rtk` | RTK rewrite | `git-diff` |
| 3 | `git status` | exit 3 → `rtk git status` | `replace_arguments` / `rtk` | RTK rewrite | `git-status` |
| 4 | `git branch -a` | exit 3 → `rtk git branch -a` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 5 | `git show HEAD` | exit 3 → `rtk git show HEAD` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 6 | `git diff` | exit 3 → `rtk git diff` | `replace_arguments` / `rtk` | RTK rewrite | `git-diff` |
| 7 | `grep -rn 'fn ' crates` | exit 3 → `rtk grep -rn 'fn ' crates` | `passthrough` / `none` | native guard | n/a — native |
| 8 | `rg -n 'fn main' crates` | exit 3 → `rtk rg -n 'fn main' crates` | `passthrough` / `none` | native guard | n/a — native |
| 9 | `find . -name '*.rs'` | exit 3 → `rtk find . -name '*.rs'` | `passthrough` / `none` | native guard | n/a — native |
| 10 | `ls -al crates` | exit 3 → `rtk ls -al crates` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 11 | `tree crates` | exit 3 → `rtk tree crates` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 12 | `wc -l entry.rs lib.rs` | exit 3 → `rtk wc -l entry.rs lib.rs` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 13 | `cat entry.rs` | exit 3 → `rtk read entry.rs` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 14 | `head -50 entry.rs` | exit 3 → `rtk read entry.rs --max-lines 50` | `passthrough` / `none` | native guard | n/a — native |
| 15 | `tail -20 entry.rs` | exit 3 → `rtk read entry.rs --tail-lines 20` | `passthrough` / `none` | native guard | n/a — native |
| 16 | `ps aux` | exit 3 → `rtk ps aux` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 17 | `env` | exit 1 | `passthrough` / `none` | no RTK equivalent | none |
| 18 | `jq . package.json` | exit 3 → `rtk jq . package.json` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 19 | `curl -s https://example.com` | exit 3 → `rtk curl -s https://example.com` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 20 | `docker ps` | exit 3 → `rtk docker ps` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 21 | `kubectl get pods` | exit 3 → `rtk kubectl get pods` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 22 | `gh pr list` | exit 3 → `rtk gh pr list` | `replace_arguments` / `rtk` | RTK rewrite | none |
| 23 | `npx jest` | exit 3 → `rtk jest` | `passthrough` / `none` | native guard | n/a — native |
| 24 | `npm test` | exit 1 | `passthrough` / `none` | no RTK equivalent | none |
| 25 | `pnpm test` | exit 1 | `passthrough` / `none` | no RTK equivalent | none |
| 26 | `pytest -q` | exit 3 → `rtk pytest -q` | `passthrough` / `none` | native guard | n/a — native |
| 27 | `cargo build` | exit 3 → `rtk cargo build` | `passthrough` / `none` | native guard | n/a — native |
| 28 | `cargo test` | exit 3 → `rtk cargo test` | `passthrough` / `none` | native guard | n/a — native |
| 29 | `cargo clippy` | exit 3 → `rtk cargo clippy` | `passthrough` / `none` | native guard | n/a — native |
| 30 | `go test ./...` | exit 3 → `rtk go test ./...` | `passthrough` / `none` | native guard | n/a — native |
| 31 | `go build ./...` | exit 3 → `rtk go build ./...` | `passthrough` / `none` | native guard | n/a — native |
| 32 | `make` | exit 3 → `rtk make` | `passthrough` / `none` | native guard | n/a — native |
| 33 | `tsc --noEmit` | exit 3 → `rtk tsc --noEmit` | `replace_arguments` / `rtk` | RTK rewrite | `tsc` |
| 34 | `mypy src` | exit 3 → `rtk mypy src` | `replace_arguments` / `rtk` | RTK rewrite | `mypy` |
| 35 | `ruff check .` | exit 3 → `rtk ruff check .` | `replace_arguments` / `rtk` | RTK rewrite | `ruff-check` |
| 36 | `prettier --check .` | exit 3 → `rtk prettier --check .` | `replace_arguments` / `rtk` | RTK rewrite | `prettier` |
| 37 | `vitest run` | exit 3 → `rtk vitest` | `replace_arguments` / `rtk` | RTK rewrite | `vitest` |

Totals: 37 commands; standalone `rtk rewrite` produces an equivalent for 34 and
none for 3; Tokenless PreTool rewrites 21, keeps 13 native, and passes 3 through
for want of an RTK equivalent. Of the 21 rewritten commands, 9 have a pipe
filter and 12 do not — the 43 % / 57 % split quoted in A2. `n/a — native` means
the command never becomes an RTK proxy, so no pipe filter is in play for it
under Route A either: it already runs natively and the native PostTool pipeline
already owns its output.

### Table 2b — the same probe at each declared capability

Table 2 fixes `post_tool_replacement` at its Protocol default. The guard reads
that field, so the split is a property of the host as much as of the command
list. Re-running the identical probe with the field set explicitly:

| Declared `post_tool_replacement` | PreTool rewrites | kept native | no RTK equivalent | of the rewritten: with a pipe filter |
|----------------------------------|------------------|-------------|-------------------|--------------------------------------|
| `full_retrievable` (Protocol default) | 21 | 13 | 3 | 9 |
| `lossless_only` | 29 | 5 | 3 | 13 |
| `none` | 34 | 0 | 3 | 16 |

The `lossless_only` column keeps exactly 5 commands native —
`grep -rn 'fn ' crates`, `rg -n 'fn main' crates`, `find . -name '*.rs'`, `head -50 entry.rs`, `tail -20 entry.rs` — which is `SourcePreview`
plus the `Search` domain whose rollout default is `posttool_native`; `BuildTest`
goes back to RTK because a lossless-only host cannot offer the stash-backed
reduction those logs need. The `none` column keeps nothing native at all
(0 commands), so every command RTK can serve is rewritten:
with no live replacement available, the exec path is the only place a saving can
happen. This is A1's argument measured rather than asserted, and it is why the
coverage percentages in A2 are always quoted together with a capability level.


The historical 37-command list this appendix used to summarise was never
published, so it could not be re-audited, and its aggregate counts no longer
reproduce on this head: three commands it recorded as having no RTK equivalent
(`git diff`, `git show HEAD`, `jq . package.json`) do rewrite here, while
`npm test` and `pnpm test` still do not. Table 2 replaces it.

### Table 3 — PostTool accounting for the same outputs

Each sample below was sent through Protocol v2 `post_tool`
(`result_kind: tool`, `tool_name: Bash`, `content_origin: command_output`,
`output_optimization: none`, `capabilities.replace_output: true`,
`recovery: {kind: tool, name: tokenless_retrieve}`) with
`TOKENLESS_STATS_ENABLED=1` and an isolated `TOKENLESS_DATA_DIR`. The linter and
build samples are constructed rather than captured, so they establish which
domain claims the output, not how much a real run would save.

| Sample | Bytes | `content_type` | `disposition` | Applied operations | Stats row |
|--------|-------|----------------|---------------|--------------------|-----------|
| native `git diff -U20 HEAD~3 HEAD -- crates` | 35 308 | `diff` | `applied` (8 819 → 6 283 tokens) | `diff_reduction` | `compress-response`, attributed |
| native `git log -20` | 33 132 | `plain_text` | `passthrough` | — | none |
| constructed `ruff check` output | 23 802 | `search_results` | `passthrough` | — | none |
| constructed `tsc --noEmit` output | 18 586 | `tabular` | `no_savings` | — | none |
| constructed `cargo test` output | 28 709 | `build_log` | `no_savings` | — | none |

The three accounting paths side by side, which is the evidence behind A4:

| Path | Invocation | Stats database | Row |
|------|-----------|----------------|-----|
| RTK exec | `target/debug/tokenless rtk grep -rn 'fn ' crates` | created | `rewrite-command`, agent + session + tool-use, 329 041 → 19 231 chars, 82 261 → 4 808 tokens |
| standalone pipe | `grep -rn 'fn ' crates \| target/debug/tokenless rtk pipe -f grep` | **not created** | none |
| Core PostTool | `post_tool` on the `-U20` diff above | created | `compress-response`, agent + session + tool-use, 35 308 → 25 158 chars, 8 819 → 6 283 tokens, `content_type: diff` |

The RTK-written row carries the attribution columns only; the Core-written row
also carries `content_type`, `content_origin`, `applied_operations`,
`recoverability`, stash counters and the tokenizer id, because
`record_entry_stats` fills them from the PostTool request. A post-tool filter
would be accounted for on the Core side of that table, not the RTK side.
