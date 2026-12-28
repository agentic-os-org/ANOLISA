# PII Checker V2: migration and future integration

[中文版](PII_V2_MIGRATION_zh.md)

This design separates the Rust PII migration from future policy-driven
enforcement. The approved delivery consists of five logical commits in one PR:
detector, centralized rules, runtime/audit, RPC/CLI, and acceptance/documentation.
The implementation reuses main's shared lifecycle, flat crate layout and merged OTel Context infrastructure. The phase-1 diagram describes the
implemented execution path; the acceptance section identifies its executable gates.
The repository [V2 architecture](AGENT_SEC_RUST_MIGRATION_zh.md) remains authoritative.

## Phase 1: execution path

```mermaid
flowchart TD
    CLI["Rust CLI: read text/file/stdin; shared CLI Context adapter"] --> UDS["UDS: bounded frame; kernel peer identity"]
    RPC["RPC caller: text and scan options"] --> UDS
    UDS --> CONTEXT["Shared ingress: extract top-level OTel carrier; enter request Context"]
    CONTEXT --> ENTRY["Explicit action.pii_scan route; LocalUser authorization"]
    ENTRY --> PARAM["PiiScanHandler: strict PiiScanParams validation"]
    PARAM -->|valid| APP["ActionService.pii_scan"]
    APP --> RT["Invocation: ActionRuntime.invoke"]
    PARAM -->|invalid| REJECT["ActionService: safe PII rejection; Invocation.reject"]
    RT --> EXEC["PiiScanExecutor"]
    EXEC --> CORE["PiiScanner: built-ins + shared immutable rules"]
    RULES["Daemon startup: compile rules; compose runtimes and Finalizer"] -.-> RT
    RULES -.-> CORE
    CORE --> REPORT["Typed report: status / findings / verdict / coverage / digests"]
    REPORT --> BOUND["Executor: bound response details; preserve verdict and counts"]
    BOUND --> PROJECT["PiiAuditProjector: explicit persistence allowlist"]
    PROJECT --> FINAL["Shared Finalizer: one terminal scan event; isolated outputs"]
    REJECT --> FINAL
    CONTEXT -.->|Finalizer reads correlation snapshot| FINAL
    FINAL --> SINK["Configured JSONL and SQLite sinks"]
    FINAL --> TELEMETRY["Configured telemetry: allowlisted scan scalars only"]
    FINAL --> RESPONSE["RPC response; CLI JSON/text and exit code"]
```

This path does not instantiate PIP, PDP, or PEP. Existing Hook adapters consume the
scan result and apply their existing host-specific behavior. `ActionRuntime` is an
execution/lifecycle service, not a PIP role: it does not obtain policy attributes on
behalf of a PDP, evaluate policies, or control the protected operation.

`asc-action-types` owns `PiiScanRequest`, `PiiScanOptions`, and the input-source enum.
`asc-capability-pii-scan` re-exports these contracts and owns the transport-free
`PiiScanner`, `PiiRuleSet`, report, executor, and audit projector. Crates live directly
under `v2/crates/`. `asc-daemon-handler` owns strict method adaptation;
`asc-daemon-core::ActionService` invokes the typed lifecycle port without depending
on a concrete capability. `asc-daemon` composes startup rules, runtimes and output
sinks in `apps/asc-daemon/src/actions.rs` and the process bootstrap. The Rust CLI only
reads local input and calls the daemon. It cannot fall back to Python or select
server-side files. The core can also be tested directly without daemon or storage.

### Detection and evidence

All 11 V1 built-in types retain validation, confidence adjustment, low-confidence
filtering, type/span deduplication, stable sorting, overlapping findings, merged
redaction, and long-private-key evidence omission. Spans count Unicode characters.
The frozen corpus records Python 3.11.6 outputs and source hashes; 234 synthetic
cases include validators, Unicode boundaries, JWT extensions and negative cases.
Builtin word and decimal classes are frozen to Python 3.11 / Unicode 14; exhaustive
scalar classification and case-folding fixtures protect the V1 boundary semantics.
Elapsed time, additive V2 metadata and the explicitly upgraded engine identity are excluded from comparisons.

Detection semantics are versioned as `summary.scanner_version=2.2.4`, included in `ruleset_id`
and successful/failed reports and audit results. Built-in engine identity is `regex_v2`; custom
identity is `fancy_regex`. This version is independent of the package version.
Scanner 2.2.3 treats `Cookie`, `Set-Cookie` and `set_cookie` fields as secret fields.
Scanner 2.2.4 excludes complete built-in masks from generic secret and Alibaba Cloud
assignment findings. A middle mask must retain exactly four Unicode characters at
each end. A card mask with a suffix must contain exactly four decimal digits.
The generic rule checks both the captured value and the span that includes quotes,
because the redactor can retain those quotes. In compact JSON, the Alibaba Cloud
rule recognizes a closing string delimiter after a bare assignment. This keeps
the mask consistent with the decoded tool result. Other detectors run independently.
`tests/redaction_rescan.rs` checks this V2 change against synthetic assignments.

Version 2.0.0 fixes
empty-claims JWT detection, retains nonrecursive structural checks for large integers/deep JSON,
normalizes Chinese ID decimal dates/check digits and fullwidth X, and rejects all-zero card
placeholders. The 234 V1 cases continue to check retained behavior; `tests/detection_quality.rs`
adds positives/negatives for all 11 types and the new boundaries without regenerating V1 outputs.
Existing large-input, Unicode, overlapping-redaction, backtracking and finding-limit tests remain.

Version 2.0.1 and the retained Python detector validate complete card expressions against
supported grouping and network prefix/length pairs before Luhn. The supported seven-network
matrix and expression boundaries are documented in the [user guide](../../../../docs/user-guide/en/agent-sec-core/pii-checker.md#supported-card-number-formats).
`tests/fixtures/credit_cards.json` is shared by Python and Rust quality tests, including
the original benign Host outputs; the historical V1 oracle is unchanged.

Version 2.1.1 matches negative-context markers `example`, `dummy`, `test`, and `sample`
as ASCII-case-insensitive whole words using the frozen word class and original text boundaries.
Clipping the 64-character context window does not create a word boundary. Ordinary words such
as `latest` no longer lower confidence; `test-only` and `sample-data` remain fixture contexts.
The `.invalid` substring marker, positive-context normalization, scoring weights, filtering
threshold, and email/private-key exemptions are unchanged. `tests/compatibility.rs` explicitly
classifies the confidence differences for `sk-test987…` and `LTAI5tQnKxExampleToken12` contexts
without rewriting the frozen V1 corpus or ignoring other expected fields.

Version 2.1.2 treats CJK prose as a boundary for API keys, email addresses, Chinese IDs,
Alibaba Cloud access key IDs and Bearer labels. `CJK_WORD_RANGES` is the intersection of the
frozen Python word table with Unicode 16 Han/Hiragana/Katakana/Hangul Script_Extensions from
the locked regex-syntax 0.8.11 tables. Generic fields, context scoring, custom rules and other
Unicode continuations retain their previous semantics. API keys keep all permitted suffix
bytes before CJK prose; email period/domain-continuation checks remain unchanged.
`tests/compatibility.rs` explicitly upgrades six named V1 observations, including an API-key
span previously cut at an internal hyphen, while retaining the original `v1.json` and its
provenance. `tests/cjk_boundaries.rs` defines spans, redaction and negative controls;
the existing CLI/daemon suite covers text, stdin and file inputs and sanitized audit.

Version 2.2.0 adds the [approved Alibaba Cloud assignment contract](https://github.com/agentic-os-org/ANOLISA/issues/2146#issuecomment-6413346837).
It replaces the bare AccessKey prefix rule with 21 case-sensitive names. The span of a quoted
assignment covers the value inside the quotes. Same-assignment legacy matches yield to the
provider finding, while independent JWT findings remain. Audit retains provider and credential
kind together only for approved finding types. The three affected V1 expectations are migrated
explicitly in `tests/compatibility.rs`, and the original corpus remains frozen.
Python V1 is an unchanged historical oracle for version 2.2.0; those Alibaba changes
apply only to the Rust V2 scanner.

Version 2.2.1 accepts the approved card-recognition contract adjustment in both Python V1
and Rust V2. When the complete expression fails validation, whitespace-delimited fragments
are validated independently after trimming trailing spaces/hyphens from each fragment, and
only fragments that pass the supported structure and Luhn checks are masked; hyphen-connected
and other malformed fragments remain rejected.

Rust V2 scanner 2.2.2 checks up to five complete space-delimited groups at each field
boundary and selects the longest valid card. The existing grouping, network and Luhn
checks apply to the original span. This preserves neighboring fields and avoids retrying
inside malformed tokens. In `tests/fixtures/credit_cards.json`, `cases` remains shared
and `v2_cases` covers grouped cards beside other numbers. The historical V1 oracle is
unchanged.

Remote-identity classification requires the URI prefix to end immediately before the address.
The V1 oracle anchored `_REMOTE_EMAIL_URI_RE` with `$`, which in Python also matches before
one trailing newline: `scheme://\nuser@host` was therefore classified as a remote identity
while a space or a blank line in the same position was not. The Rust port's `$` is a strict
end-of-input anchor and never reproduced that behavior, so the engines silently disagreed.
The Python anchor is now `\Z`; both engines keep the full-confidence finding whenever any
character — including a single newline — separates the URI from the address. The frozen
V1 corpus contains no newline-terminated URI prefix, so the oracle bytes are unchanged.

The short-credential change is an intentional redaction-only difference from the frozen
V1 corpus. Rust V2 fully masks values of up to 16 Unicode characters
where the default mask would otherwise retain four characters at each end. Longer values
keep that partial mask. The rule applies to finding evidence and the optional redacted text.
`tests/compatibility.rs` adjusts only `evidence_redacted` for eight historical 16-character
cases. Detection, spans, verdicts and the original fixture remain unchanged.

The top-level V1 fields remain `ok`, `verdict`, `summary`, `findings`, `elapsed_ms`,
and optional `redacted_text`. `summary` separates execution status from coverage:

| Coverage | Interpretation |
|----------|----------------|
| `complete` | Received input and configured detectors were fully evaluated |
| `partial` | Input was truncated, custom rules invalid, or matching was limited |
| `unavailable` | Execution failed without usable scan evidence |

Stable reasons include `input_truncated`, `custom_rules_invalid`,
`custom_matching_limited`, `custom_budget_exhausted`, `custom_findings_limited`,
`custom_empty_match`, and `scan_failed`. Verdict aggregates retained findings even
when coverage is partial. Digests identify received and scanned text separately;
neither asserts the identity of content omitted before the request. A future PIP
must bind evidence to the actual protected content and inspect coverage.


V2 bounds retained finding details while matching and builds redacted text incrementally.
The returned report fits within 512 KiB of formatted JSON. Oversize reports retain the first
finding of each type/severity and omit raw
evidence. `summary.findings_truncated=true` records reduced findings or evidence. Verdict,
`summary.total`, category/severity
counts, digests and scan coverage still describe all findings detected in the scanned input.
Hook notices use these totals and indicate omitted details. The returned findings are then
representative evidence, not an exhaustive list of locations.

If the full `redacted_text` still exceeds that budget, V2 returns
`[REDACTED: output size limit]` for the entire text and sets
`summary.redacted_text_omitted=true`; it never returns a partly redacted remainder.
Both markers are absent when false. Output reduction alone does not make scan coverage partial,
and completed scans still exit `0`. The transport-free `PiiScanner` applies the same bound;
it continues counting and classifying all matches after detail or redaction output is reduced.

The daemon admits at most two concurrent PII scans without queuing; another request receives
`scan_busy`. A worker holds its slot until execution actually exits, including after a
transport timeout. The executor checks existing cancellation at entry and the inherited
deadline between matching operations and during long scanning loops. These failures return
`scan_cancelled` or `scan_deadline_exceeded`, with `ok=false`, verdict `error`, coverage
`unavailable`, and CLI exit `1`, through the same audit projection and Finalizer.
A single regex call remains bounded by its engine backtracking limit; it cannot be forcibly
interrupted by the deadline. No general cancellation framework or retry queue is added.
The transport or CLI timeout can win the response race; in that case the caller receives a
transport failure while the worker still finalizes its safe scan error and releases its slot.

### Rule ownership and limits

Built-ins ship with the binary. The daemon loads `/etc/agent-sec/pii-checker/rules.yaml`
or its explicit absolute `--pii-rules` path once and shares `Arc<PiiRuleSet>` across
requests. All callers use the same immutable set; no HOME/owner selection, live
reload, user-directory aggregation, per-request paths, or version-management service
is introduced. Restart applies updates.

Custom YAML retains `type / regex / severity`. The whole custom set becomes invalid
on any schema/compile/read failure; built-ins continue with partial coverage. A
missing default file is `absent`; a missing explicitly selected file is `invalid`.
Bounds remain 256 KiB, 100 rules, 2,048 pattern characters, YAML depth 64, and 100 custom
findings. `fancy-regex` allows 1,000,000 backtracks; the 200 ms budget is checked between matching
calls and does not promise to interrupt one call after 20 ms. V2 uses the native dialect directly;
a difference from Python does not produce `invalid_regex`, and administrator patterns are not
rewritten. That code denotes actual parse/compile/engine-limit or load-time evaluation failures.
The group recursion limit includes the root frame: 63 nested groups are accepted, while 64 can
fail; nested character classes have separate engine limits. Positive/negative cases pin V2
newline anchors, Unicode folding, `\h`/`\H`, `\Z`/`\z`, conditionals and set operations.
The first omitted finding after 100 stops further custom matching. Earlier findings
remain visible and coverage becomes partial. Counters and budgets are request-local.

### Finalizer, errors, and privacy

The Finalizer owns terminal event submission after execution and projection. Normal,
partial, and failed scans use the same path. After method identification and
authorization, the PII application rejection method constructs a fixed error code
and an empty request projection, then calls `Invocation.reject`. `ActionRuntime`
implements rejection using the same Finalizer; the handler then returns immediately,
without invoking the
executor. Envelope/method/authorization/transport rejections belong to their own
entry boundaries. One terminal submission is guaranteed during normal lifecycle,
not after crashes or forced termination. The existing runtime catches execution
panics and returns a payload-free `InvokeError` after finalization; the handler maps
it to a controlled internal RPC error. Audit projection and output failures remain
isolated from the scan outcome.

Audit records use an explicit allowlist: digests, lengths, source, rule identity,
coverage, redacted findings, bounded correlation and safe error codes. Raw text,
`raw_evidence`, complete `redacted_text`, regex content, input-derived field spelling,
and arbitrary exception strings are excluded. Scan outcome and sink health are
separate; the existing daemon still requires SQLite warm-up at startup. Runtime
tests exercise JSONL/SQLite failure combinations. Audit persistence is independent
of tracing sampling/exporters.

Telemetry reuses the existing Finalizer output and scalar allowlist. It records
PII verdict and elapsed time alongside existing lifecycle fields, but never input,
findings, redacted text or rule contents. The shared CLI `--trace-context` adapter applies
V1 aliases, trimming and the 256-character limit to one OTel Context. The client propagates
W3C carrier/Agent Baggage through top-level `traceContext`; top-level `compatibility` carries
opaque trace labels. Unpublished `params.traceContext` is removed and rejected as an
unknown parameter; there is no dual input contract.

`Invocation.invoke/reject` explicitly receives only UDS-derived `CallerIdentity`, without
correlation arguments. Before calling any sink, Finalizer snapshots the active Context
once for event session/run/call/tool-call fields, the opaque trace label and the telemetry
Agent-product allowlist. The PII handler projects bounded `agent_name` from the same Context
into the existing request field, preserving safe `details.request.agent_name` audit metadata.
The detector has no OTel dependency. Existing event `trace_id` remains a compatibility label,
not an SDK TraceId or daemon request ID. Both product entrypoints reuse shared initialization
and bounded shutdown; PII adds no second propagation or output pipeline.

### Interface and compatibility classification

| Surface | Phase 1 contract |
|---------|------------------|
| RPC | Only `action.pii_scan`; LocalUser; strict camelCase DTO, unchanged envelope |
| Input | Required `text`; source and scan booleans; optional byte/truncation metadata; no `params.traceContext` |
| CLI | One of `--text`, `--stdin`/`--text-stdin`, `--input`; existing scan flags |
| Limits | No default input truncation; explicit UTF-8-safe prefix; 4 MiB business request plus a separate 32 KiB propagation budget; 4 MiB responses, including serialization and LF overhead |
| Exit | `pass/warn/deny`: 0; scan/connection/shared legacy-trace input failure: 1; ordinary CLI usage: 2 |
| Identity | UID/GID/PID from UDS peer; trace and `agent_name` never confer authority |
| Trace | Top-level CLI `--trace-context`, V1 aliases/trim/256-character limits; shared Context/top-level carrier; opaque labels are not OTel IDs |
| Rules | Versioned change from V1 per-user/next-scan reload to central/startup load |
| Detection version | `scanner_version=2.2.4`. Builtin quality changes and native custom syntax have separate cases. |
| Regex | Native fancy-regex; actual invalid syntax, YAML alias/multiple-document rejection, execution budgets/engine limits |
| Runtime | Rust detector/client/daemon; retained V1 is an independent rollback oracle |

The full request schema and executable rejection cases live in `PiiScanParams` and
`tests/v2/e2e/test_pii_cli_e2e.py`. Failed action reports remain inside successful
daemon responses; parameter errors and caught unhandled execution failures are
daemon errors. No generic arbitrary-action
method, PAP detector policy, empty PIP/PDP/PEP scaffold, or cancellation overhaul is added.

## Phase 2: future complete architecture

The following is a target, not implemented phase-1 functionality:

```mermaid
flowchart TD
    OP["Protected operation"] --> GATE
    subgraph PEP["PEP: trusted interception and execution boundary"]
        GATE["Authenticate operation and freeze content"]
        APPLY["Enforce decision and obligations: allow / deny / redact"]
        RUN["Execute permitted operation"]
        FEEDBACK["Report enforcement/operation outcome"]
        APPLY --> RUN --> FEEDBACK
        APPLY -->|denied or failed| FEEDBACK
    end
    subgraph PDP["PDP: policy decision and outcome processing"]
        DECIDE["Evaluate policies; request missing evidence"]
        CLOSE["Correlate feedback; audit; reassess only when policy requires"]
    end
    subgraph PIP["PIP: evidence acquisition and projection"]
        PROVIDER["PII ContextProvider / Evidence adapter"]
        EVIDENCE["Bind report to content, rules, coverage and freshness"]
    end
    subgraph EXECUTION["Shared action execution and audit services"]
        RT2["Typed execution entry → Invocation / ActionRuntime → PiiScanExecutor → PiiScanner"]
        FIN2["PiiAuditProjector → Finalizer → audit / telemetry"]
        RT2 --> FIN2
    end
    PAP["PAP: author detection requirements and enforcement policy"] --> DECIDE
    ARTIFACT["Managed detector rule artifacts"] --> RT2
    GATE -->|decision request| DECIDE
    DECIDE -->|evidence request| PROVIDER
    PROVIDER --> RT2
    FIN2 -->|typed scan report| EVIDENCE
    EVIDENCE -->|Evidence / AttributeBundle| DECIDE
    DECIDE -->|decision + obligations| APPLY
    FEEDBACK --> CLOSE
    CLOSE -->|if reassessment is required| DECIDE
```

The trusted PEP entry triggers PDP evaluation. PDP calls PIP for information needed
to decide; PIP reuses the phase-1 execution/audit service. The PIP scope covers
acquisition, projection and evidence validity, not all underlying runtime/storage
components. The detector owns PII recognition; policy evaluation remains a separate concern.
PEP reports outcomes to PDP, closing the decision/enforcement lifecycle; it does not
re-run the original decision automatically for every result or claim to undo side effects.

PAP should manage policies such as required detectors, permitted data categories,
coverage requirements, and redaction/denial obligations. Regexes, validators, and
confidence heuristics are detector artifacts with a different lifecycle. A future
PAP policy may reference a validated rule profile/version managed by a configuration
service; converting each regex to an authorization policy would mix evidence with
decisions and is not part of this migration.

Future work must define typed Evidence/AttributeBundle projection, protected-content
binding and freshness, behavior for partial/unavailable evidence, actual PDP policy
evaluation, PEP capabilities and obligations, and correlated decision/enforcement
events. Future PIP calls reuse the current Context propagation and audit path, carrying
Context across task/thread boundaries through the shared framework, without restoring
private trace parameters. The current report, digests, rule identity and common Finalizer
provide reuse points without pre-implementing those services.

## Acceptance and rollback

This framework adaptation has two validation stages. On macOS, run only formatting,
manifest/lockfile, architecture and standalone Hook mock checks; do not build Linux-only
components. These checks do not establish Rust compilation, real UDS, Rust Hook subprocess
or installed-RPM acceptance. Once the test machine is available, run the Linux gates below
against the final revision and compile each of the five logical commits at its stage.
A local pass means "adaptation developed; minimum local checks passed; Linux runtime and
RPM acceptance pending." Do not reuse pre-adaptation passes or automatically mark Ready/merge.

| Gate | Executable evidence |
|------|---------------------|
| V1 differential/core | Capability `tests/compatibility.rs`, frozen `v1.json`, validator unit tests |
| Rule isolation/limits | `tests/custom_rules.rs`, rule/custom unit tests |
| Runtime/privacy/sinks | Capability `tests/runtime.rs`, shared runtime and event-sink tests |
| Framework boundaries | `tests/v2/test_action_architecture.py`; typed invocation/rejection and isolated telemetry tests |
| RPC/CLI | `tests/v2/e2e/test_pii_cli_e2e.py`, daemon/CLI protocol tests |
| Shared V1/V2 behavior | `tests/e2e/cli/test_scan_pii_e2e.py`, selected by `PII_E2E_RUNTIME` |
| Six Hook contracts | `tests/v2/e2e/test_pii_hook_contracts.py`; real Rust subprocess, fixed input events |
| Installed RPM | `make test-e2e-rpm-v2`; installed Hook assets, V1 detection source/package hidden |

Hook tests exercise existing Codex, Qoder, Qwen Code, Cosh, Hermes and OpenClaw code.
Only the unmigrated observability record sink is isolated; PII results are never
mocked. No complete Agent host or model is started. CI retains exclusions for
unmigrated mixed-capability suites rather than declaring them migrated wholesale.
Archive the tested commit, commands, environment, artifact hashes and results in
the run evidence. The PR body records developer-run checks and pending gates only; GitHub checks display CI status.

Deploy the carrier-capable daemon before the CLI. For an OTel-only rollback, reverse
that order: roll back callers before the daemon; never strip the carrier and retry.

Rule rollback restores the previous central YAML and restarts the daemon. Runtime
rollback stops the V2 validation process and restores the V1 package/entrypoint and
its retained rules. V1 detector code and user rules are not modified. This phase
establishes PII core and Hook-contract readiness for a later host switch; it does not
perform that switch, hybrid deployment, full PIP/PDP/PEP integration or generic cancellation work.
