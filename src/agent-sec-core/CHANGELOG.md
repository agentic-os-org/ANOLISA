# Changelog

## 1.5.1

**Breaking Changes**

- Rejected numeric `observedAt` values in V2 observability ingestion; epoch
  integers, decimal strings and numeric-coerced values now fail with a type
  error. Convert all producers to emit timezone-aware ISO 8601 date-time
  strings before upgrading. (#15360)

**RPM User-facing Changes**

### Code Scanner & Prompt Scanner

- Matched Python subprocess `args` keyword argument in any positional slot,
  not only the first. (#13385)
- Normalized decoded prompt variants so invisible word-splitting characters
  no longer cause false negatives. (#13703)
- Scanned all inline interpreter forms including path-qualified, versioned,
  flagged and compound invocations. (#13702)
- Checked scan-code frame boundaries by encoding instead of raw bytes,
  preventing misaligned frame detection. (#14902)
- Respected Bash command boundaries so quoted and escaped separators no
  longer split a single command into fragments. (#15024)
- Kept inline payloads in large Bash inputs so the regex budget no longer
  drops inner command findings. (#14988)
- Applied code_scan wire defaults (`language=bash`, `code=""`) when callers
  omit them. (#14932)
- Made prompt_scan `--mode` case-insensitive so `LLM`, `llm` and mixed
  casing all resolve correctly. (#15013)
- Scanned escaped Python commands including triple-quoted and
  backslash-escaped inline code. (#15028)
- Honored prompt model endpoints so the CLI sends `modelServiceBaseUrl`
  through to the daemon. (#15323)
- Normalized invisible prompt characters (format controls, variation
  selectors, dedup) before pattern matching. (#12231)
- Handled split ANSI-C quote openers in Bash scan normalization. (#11566)
- Resolved tilde paths and value flags in inline interpreter extraction.
  (#14581)
- Scanned extra scripts and shebangs including `.bash`, `.zsh`, `.dash`,
  `.ksh`, `.pyw` and dotted shebangs. (#13704)
- Honored `ExecutionControl` in code and prompt scan executors so denied
  commands are not silently skipped. (#12237)

### PII & Credentials

- Redacted `auth_token` and `x-api-key` fields in V2 PII output. (#15009)
- Detected cookie secret fields in the V2 PII scanner. (#13510)
- Normalized pii_scan text (`null` → empty) and source (`unknown`
  normalization). (#15100)

### Cedar Policy Engine

- Bound Cedar file rules to cgroups through a new `SecCore::Cgroup`
  principal and SQLite v4 schema. (#15026)
- Reused empty Cedar registrations to reduce allocation traffic in policy
  evaluation. (#14455)
- Deduplicated CWD writable root and required `gitdir:` prefix in `.git`
  file pointers. (#14349)
- Rejected gitdir pointers above writable roots. (#14626)
- Rejected doubled intent path slashes. (#14680)
- Escaped invalid prompt model names to prevent control characters in
  diagnostics. (#14681)
- Reported curl uploads written as option clusters or sibling options.
  (#13877)
- Withheld execution grants on alias when Landlock enforcement is
  best-effort, failing closed. (#15476)

### Sandbox

- Explained Landlock startup failures with kernel limit, LSM ordering and
  Cedar `forbid` context messages. (#15358)
- Staged noexec mounts before bwrap to prevent `EPERM` on nested sandbox
  launches. (#14973)
- Hardened sandbox proxy bridge by denying `process_vm_readv`/`writev` and
  clearing `PR_SET_DUMPABLE`. (#11676)
- Added validated container wrapper with socket, data and policy path safety
  checks. (#15233)

### SkillSec & Skill Score

- Preserved SkillSec snapshot file permissions across save and restore.
  (#13881)
- Kept skill-score evidence collection alive on damaged artifacts instead of
  aborting the assessment. (#14836)
- Scanned `bat`/`cmd`/`fish`/`lua`/`php`/`psm1` scripts in skill-sec
  static checks. (#14597)
- Hardened skill-sec static checks with case-insensitive secret file
  detection, BOM handling and extra extensions. (#13728)

### Events & Observability

- Kept V1 envelope on AgentSight dispatch timeouts instead of dropping the
  response. (#15037)
- Parsed trace after global options so socket path no longer breaks trace
  context. (#15038)
- Reported empty observability IDs in queries instead of silently skipping
  them. (#15036)
- Rounded ISO time bound ranks up for sub-microsecond queries. (#14986)

### Codex & OpenClaw Hook Integrations

- Hardened Codex user-prompt hooks with UTF-8 normalization, bounded
  timeouts and JSON resilience. (#15254)
- Resolved Qwen skills in Rust by declared name instead of directory name.
  (#14949)

### Build & Packaging

- Reduced daemon memory use through Cedar validator sharing, `opt-level=z`
  LTO, RELR packing and off-by-default SkillSec directories. (#13709)

**Source-only Changes (not included in this RPM release)**

- Aligned policy DB state directory permissions for Deb `/var/log 0775`.
  (#14588)
- Matched `cosh-shell` in the built-in cosh matcher for Deb packaging.
  (#14584)
- Handled AppArmor userns `EPERM` in linux-sandbox for Deb hosts. (#14579)

**Testing & CI**

- Repaired prompt scan warmup tests. (#15653)

**Documentation**

- Clarified version-level clear rules. (#15040)

## 1.5.0

**Breaking Changes**

- Added two-step AW approval for sandboxed Bash `STEP_UP` invocations: `prepare_shell`
  and `resume_shell` now require a `shell_input_digest` field. Upgrade the
  sec-core Provider, CLI and daemon together; a mixed-version deployment will
  fail because the required field is missing. (#12854)

**RPM User-facing Changes**

### Cosh Intent & Guardian

- Added intent drift detection hooks for Cosh with pre-action checks and
  background trajectory audits, controlled via `ASC_INTENT_DRIFT_MODE` and
  `ASC_INTENT_DRIFT_AUDIT`. (#12833)
- Added Guardian approval for Cosh sandbox requests with `shadow` and `auto`
  delegated-review modes; the default remains `manual` (no behavior change). (#13198)
- Added interactive guided authoring (`intent init/propose --interactive`) and
  Cedar policy verification (`intent verify`) with symbolic cross-checking. (#13569)
- Allowed concurrent intent requests so independent policy evaluations proceed
  in parallel instead of serializing on a single lock. (#13432)

### Sandbox & Policy

- Added structured denial explanations to sandbox decisions, including optional
  `@message` on Cedar `forbid` statements and differentiated denial reason codes
  in event queries. (#13066)
- Blocked `always_allow` resurrection on recovery so a revoked permission
  cannot be re-applied from stale state. (#12904)
- Reported invalid linux-sandbox CLI input instead of silently ignoring it. (#13347)
- Preserved the `analyze` bad-input exit code through the daemon RPC path. (#12986)
- Rejected unsafe JSONL append paths that escape the audit or events directory. (#11746)
- Hardened scans and Landlock launch against boundary conditions and
  misconfigured sandbox profiles. (#13345)

### Code Scanner & Prompt Scanner

- Flagged any `GIT_SSL_NO_VERIFY` value (including empty and non-`1`) as a
  TLS-bypass risk. (#13352)
- Rejected Docker `--security-opt` and related container escape options on
  Linux scans. (#13348)
- Rejected invalid `scan-code` modes with a clear error instead of falling
  through to an unintended default. (#13344)
- Prevented engine resource exhaustion when Bash input begins with large runs
  of whitespace. (#13390)
- Matched wrapped interpreters behind path components such as
  `/usr/bin/env python`. (#13332)
- Lowered regular scan rules to compiled regex where the model was not
  contributing additional coverage, reducing latency and cost. (#13126)
- Validated the `maxFileBytes` scanner option and rejected values that exceed
  the practical limit. (#12236)
- Normalized Bash inline backslash and quote obfuscation before pattern
  matching. (#11402)
- Honored case and whitespace variants of `scan --mode llm` instead of
  rejecting them as unknown. (#11285)
- Decoded every Base64 token in the prompt scanner instead of stopping at the
  first decode failure. (#11840)
- Kept quoted separators in prompt segments so `"key=value"` is not split at
  the `=`. (#11836)

### PII & Credentials

- Added detection for 21 Alibaba Cloud credential environment variable names
  with appropriate classification and redaction. (#12147)
- Surfed PII text truncation in OpenClaw hook output so incomplete matches are
  visible. (#13218)
- Aggregated PII summary `by_type` counts across findings instead of listing
  each individually. (#13219)
- Validated card fragments separately before merging, preventing malformed
  card content from corrupting the combined result. (#13220)
- Masked adjacent card fragments so overlapping PII regions are fully
  redacted. (#13079)
- Scanned oversized Qwen PII hook input by truncating to the configured limit
  instead of failing or skipping. (#13331)

### Agent Hook Integrations

- Redacted Qwen stop reasons in observability output to avoid leaking model
  internals. (#13330)
- Authenticated `COSH_RC` bypass tokens instead of accepting them
  unconditionally. (#11559)
- Guarded Cosh `code_scanner_hook` inputs against missing or malformed fields.
  (#11549)
- Failed open on unknown prompt scanner verdicts rather than blocking benign
  actions. (#11500)
- Failed open on non-object findings in the Qwen hook path, avoiding
  zero-finding block notices. (#12022)
- Failed open on non-object JSON payloads in the Cosh `prompt_scanner_hook`.
  (#6115)

### SkillSec

- Added opt-in `ownershipIsolation` that binds SkillSec operations to the
  filesystem owner; default remains off. (#11780)
- Counted V2 skill ledger checks in the daemon metrics so they appear in
  observability output. (#13326)
- Deduplicated Codex skill roots so the same canonical root is not scanned
  twice. (#13191)
- Stopped skill fallback at `Block` so a denied skill does not fall through to
  a less restrictive entry. (#11698)

### Events & Observability

- Exposed `nextOffset` on list pages so callers can resume from the last
  returned record without recalculating. (#11365)
- Counted Hermes placeholder turns in V1 session queries so repeated
  `before_agent_run` entries are not undercounted. (#11511)
- Deduplicated Qwen metric scans so identical requests do not inflate
  observability counts. (#11391)
- Stabilized V2 SQLite pagination so concurrent writes do not cause
  inconsistent page boundaries. (#11570)
- Rejected trailing newlines in the security-event stream name whitelist. (#9598)

### Gateway

- Rebound live gateway processes so a configuration reload reconnects running
  instances without requiring a restart. (#11806)
- Tracked the connected shell launcher so the gateway reports which shell
  backend is active. (#12508)

**Source-only Changes (not included in this RPM release)**

- Added the `drain` control command to the Lua-LSM template and a client
  capability to detect drain support from saved deployment evidence; no RPM
  runtime behavior change. (#12245)

**Testing & CI**

- Trimmed shared and component checkouts to reduce CI download time. (#13663)
- Isolated full scan timing test in nextest to avoid interference from
  parallel suites. (#12174)
- Ran slow V2 SQLite tests first to surface failures earlier in CI. (#11944)
- Pinned non-dict `tool_input` fail-open for Codex `code_scanner_hook`. (#11404)
- Pinned the `scan-prompt` mode and subcommand in the Qwen CLI argv. (#6490)

**Documentation**

- Fixed the PII checker stdin example. (#13325)
- Defined Binding member lifetime in the library documentation. (#12177)
- Used `events --summary` in the agent-sec-cli README. (#12028)

## 1.4.1

**RPM User-facing Changes**

### Intent & Landlock

- Added the opt-in `agent-sec-cli intent drift --input FILE` advisory check and
  `intent.drift` RPC, comparing a confirmed task with a proposed action through the
  configured cloud model. Results do not replace Cedar/PDP authorization. (#11791)
- Added `agent-sec-cli landlock --probe` filesystem checks and projected static
  Cedar `file.exec` paths onto executable access; available checks depend on the
  running Linux Landlock ABI. (#11760)
- Preserved the leading `--` terminator when proposing deletion policies, so literal
  `-`-prefixed operands of `rm`, `rmdir` and `unlink` use the existing local
  parent-directory write proposal instead of unnecessarily requiring a model.
  (#11884)
- Constructed Cedar entity identifiers directly, allowing permitted paths and
  program names containing control characters to reach normal authorization and
  permission projection without JSON-escape parse failures. (#11530)

### Code Scanner & CLI

- Added mutually exclusive `--code-file FILE` and `--stdin` (`--code-stdin`) source
  channels to `scan-code`, with UTF-8 and business-frame bounds, for input larger
  than a single operating-system argv entry. (#11908)
- Scaled and cached the Rust Python inline-command extractor's bounded regex budget
  by input size, retaining findings when benign padding makes the source large.
  (#11903)
- Kept underscores inside ASCII verdict words, so model fragments such as `PASS_`
  and `DENY_FLAG` report an unparsable result rather than a guessed verdict.
  (#11907)
- Reported invalid chat response body, message and content types in LLM code-scan
  diagnostics instead of flattening them into an empty error. (#11909)
- Extended the shipped kernel-module rule to `/usr/sbin/` spellings of `insmod`,
  `modprobe` and `rmmod`, matching the existing bare-name and `/sbin/` judgments.
  (#11905)

### Events & Observability

- Ignored `--offset` in the V2 `events --count` and `--count-by` aggregate requests,
  preserving offset-based ordinary list paging. (#11955)
- Clamped extreme `--last-hours` windows to the epoch with integer arithmetic,
  avoiding timestamp-subtraction panics in list and summary queries. (#11927)
- Reduced an oversized events page at the same cursor on `resource_exhausted`,
  allowing complete JSON, JSONL and summary reads when smaller pages fit; a single
  oversized record still fails without a partial report. (#11914)
- Counted repeated Hermes `before_agent_run` entries with the placeholder run ID
  as separate turns in both V2 SQLite session-query entry points. (#11685)
- Accepted the supported V1 basic/extended timestamp and compact-offset spellings
  in Rust while retaining leap-second rejection, UTC range checks and existing
  precision; previously stored out-of-range rows remain readable. (#11263)

### Agent Hook Integrations

- Included requested permissions in Cosh `ask` approval details and truncated long
  display lines without discarding the surrounding summary; PDP decisions and
  blocked-request messages remain authoritative. (#11892)
- Failed open on malformed Codex code-scan verdicts or findings rather than
  blocking benign actions or raising an exception; well-formed results retain
  their existing allow/block behavior. (#11913)
- Guarded Qwen Code code-scan verdict, findings and finding metadata types, avoiding
  malformed-result crashes and zero-finding block notices. (#11502)
- Guaranteed a string fallback for OpenClaw PII text conversion when serialization
  or string coercion fails. (#11498)
- Deduplicated OpenClaw observability tool calls by normalized ID while retaining
  distinct IDs and entries without IDs. (#11278)
- Skipped Qoder observability redaction calls for null and blank sensitive values,
  avoiding unnecessary PII scans and misleading drop diagnostics. (#11633)

### SkillSec & Packaged Skill Score

- Returned retained backup listings with `intentError` and unknown `liveBackup`
  when intent metadata is damaged or mismatched; explicit removal still fails
  closed when active recovery state cannot be verified. (#11930)
- Listed only valid removable backup names in `backups` and reported other directory
  entries separately in the additive `unrecognized` field. (#11933)
- Rejected uppercase backup-name spellings instead of silently accepting a name
  that cannot match the canonical lowercase copy. (#11935)
- Reported each successfully removed backup once when `--remove` arguments repeat.
  (#11934)
- Confined Skill scanner symlink classification to the Skill root descriptor,
  rejecting paths escaping that root without probing privileged host paths.
  (#11517)
- Redacted complete quoted credentials and sensitive mapping keys in the packaged
  x86_64 Skill Score shared evidence code, and scrubbed overlapping runtime secrets
  longest-first. The optional runtime still needs its documented preparation;
  this does not add the Python V1 CLI to the RPM runtime. (#11387)

### Linux Sandbox & Policy Storage

- Denied Unix-datagram `sendmsg` in restricted sandbox networking and blocked x32
  ABI syscalls in restricted and proxy-routed modes on x86_64. (#11555)
- Rejected orphaned Policy SQLite `-journal` sidecars before directory preparation,
  lock acquisition or database creation, matching the existing `-wal`/`-shm` guard.
  (#11929)

**Source-only Changes (not included in this RPM release)**

- Matched additional destructive `rm` and `kill` option forms in the Python V1
  classifier; this does not change the RPM Rust CLI's classification. (#11646)
- Replaced backtracking inline-code extraction with a linear scanner in the Python
  implementation; this is not a correction to the RPM Rust `scan-code` path.
  Python scanner sources in optional image recipes are not a default CLI entry.
  (#11382)
- Required direct URI-prefix adjacency for remote-identity email classification in
  Python and pinned the already-strict Rust behavior with tests; there is no new
  RPM Rust PII detection behavior from this change. (#7000)

**Source/library Changes (RPM delivery unconfirmed)**

- Rejected final-component symlinks in the library's user-tier data-directory
  resolver. The daemon already uses its separate hardened system resolver; no
  newly affected installed user entry point was confirmed. (#11130)

**Testing & CI**

- Calibrated Codex PII examples and E2E assertions to distinguish personal-data
  warnings from credential-level blocks without changing hook policy. (#11473)
- Synchronized OpenClaw timeout-cleanup regression tests with child readiness and
  mock timers instead of a fixed startup window; runtime behavior is unchanged.
  (#11189)

## 1.4.0

**Breaking Changes**

- Unified the `seccore.system` Cedar schema at revision 3: the intent compiler, CLI and
  daemon consume the runtime schema, and the authoring skill ships a regular file whose
  staged bytes are compared with it. Re-author and re-deploy existing Cedar policies so
  their schema references match revision 3. (#10814)
- Bound the built-in `cosh` matcher to `processName=cosh`. Re-apply the policy binding
  for hosts that relied on the previous built-in selector. (#11040)
- Made Scope CLI and RPC operations read-only and moved deploy and withdraw to the source
  Policy while retaining the last admitted execution snapshot. Switch scripted scope
  deployments to Policy-based deploy and withdraw, and target packaged GitHub credential
  grants to an Agent type and non-root owner UID. (#11295)

**Policy Enforcement Backends**

- Added a native Lua-LSM PEP backend with a translator, protocol and deployment client
  that persists a receipt before registration, verifies kernel module state and resumes
  incomplete initialization after a daemon restart. (#10506)
- Deployed each selected route independently and reported per-route translate and deploy
  results in `status.deployments[]`, so a failing route no longer blocks the others.
  (#11025)
- Marked file permits as skipped in AgentSight selection and pinned each skip's source
  statement and reason onto the policy revision and process scope. (#11100)
- Added `agent-sec-cli landlock --policy FILE -- PROGRAM` and the `asc-landlock` crate,
  projecting positive Cedar file and directory grants onto Landlock ABI 3. (#11262)
- Projected directory grants onto their descendants and tracked file restrictions that
  Landlock cannot guarantee as separate diagnostics before building a ruleset. (#11301)
- Added a Landlock rehearsal mode and versioned launch reports on a separate status pipe,
  with runtime ABI probing that selects filesystem rights per version (ABI 2 `REFER`,
  ABI 3 `TRUNCATE`, ABI 5 device `IOCTL_DEV`). (#11375)

**Cedar Policy Engine**

- Accepted `@id`-labelled Cedar file-protection rules and either a bare `principal` or
  `principal is SecCore::Subject` in the shared compiler, while automatic deployment
  still requires a verifiable process target. (#11067)
- Derived parent-directory write requests for literal `rm`, `rmdir` and `unlink` operands
  and documented the request in the bilingual policy CLI guide. (#11112)
- Added read requests for the Linux resolver and NSS files when a combined command and
  runtime preset request network access, sending them through normal path binding and
  PDP evaluation. (#11114)
- Shared task rendering between daemon and CLI, exported subject rules with the agent
  guard and consecutive numeric IDs, and normalized redundant file-operation forbids and
  read exclusions. (#11188)
- Charged list operands of comparison conditions against the shared node budget, so `in`
  and array `eq`/`ne` rules are bounded like scalar rules. (#11268)

**Scanner & Policy Engine**

- Ignored flag values when extracting subcommands for git, npm, pip, docker, cargo, go,
  gem, yarn, pnpm and bundle rules, so option arguments are no longer read as commands.
  (#11023)
- Accepted `],` as a list terminator in rule authoring, matching the existing entry-level
  comma tolerance. (#11058)
- Applied the linear candidate prefilter to any plain regex rule above the budget ceiling
  instead of only Bash rules, keeping findings unchanged while bounding large Python
  scans. (#11068)
- Rejected non-mapping rule documents and non-string `regex` fields with the existing
  typed validation error. (#11104)
- Extended sibling scan rules to `rmmod`, `dill`/`cPickle` deserialization and further
  data-exfiltration APIs. (#11113)
- Matched fallback Judge verdicts on standalone ASCII tokens only and reported ERROR
  instead of inventing a verdict when no token is present. (#11282)
- Rejected non-string `target_regexes_ref` values with the existing rule-reference error
  instead of a raw `TypeError`. (#11289)
- Validated Ollama response bodies as JSON objects and raised a descriptive error for
  array, null, string, number and boolean bodies. (#11045)

**Agent Hook Integrations**

- Bypassed PII scanning for explicit `None` metrics and deduplicated per-record scans in
  the Hermes plugin. (#10886)
- Extended the Codex hook payload guard to `prompt_scanner_hook.py` and
  `skill_ledger_hook.py`, returning silently on non-object payloads. (#11096)
- Normalized the trimmed `qwen-code` alias to `qwencode` in both hook generations.
  (#11101)
- Added a `Requested permissions` section to Cosh command-mode governance notifications,
  grouped by the five shell action categories. (#11127)
- Failed open on malformed prompt-scanner results in the Codex and Cosh hooks and coerced
  non-string verdicts to `pass`. (#11252)
- Coerced non-string Qwen prompt-scanner verdicts to `pass` before the pass/error check.
  (#11255)
- Validated Hermes code-scan `tool_name`, `args` and `args[args_key]` types and warned on
  non-object scan JSON. (#11257)
- Short-circuited null and undefined observability values in the OpenClaw plugin and
  guaranteed a string fallback for serialized stdin. (#11259)

**Daemon, Event Store & Telemetry**

- Removed staged maintenance marker temp files on every error path in both the V1 and V2
  implementations. (#10676)
- Preserved sub-second precision when rendering nanosecond timestamps and truncated
  sub-microsecond nanoseconds onto the correct second. (#10700)
- Persisted the cleaned `traceId` alias as `trace_id` in the daemon client without
  mutating caller payloads. (#10873)
- Raised contextual `ValueError`s on time overflow instead of leaking conversion errors.
  (#11041)
- Validated daemon client timeouts as positive non-boolean integers within the protocol
  limit before any socket I/O. (#11047)
- Counted session security events with a scoped SQLite `GROUP BY category, result`
  instead of the bounded correlation-candidate list. (#11083)
- Shared one candidate read per correlation group and kept tail matches when a group
  filled a full candidate page. (#11084)
- Treated non-finite maintenance marker values as absent so the next call can replace
  them with a normal timestamp. (#11169)
- Opened maintenance gate files with `O_NOFOLLOW` and required a regular file, reading
  hostile entries as absent. (#11261)
- Rejected leap-second timestamps in `parse_iso` and at the repository boundary.
  (#11265)
- Tolerated malformed stored session metrics by returning an empty mapping and treating
  non-integer byte counters as zero. (#11269)
- Ordered equal timestamps by `event_id` in the newest-first security event query, count
  and summary subqueries. (#11270)
- Retried interrupted telemetry writes instead of dropping the record. (#11293)
- Rejected orphaned policy database sidecars before directory preparation and lease
  acquisition. (#11297)

**Linux Sandbox**

- Snapshotted the environment through `vars_os()` and skipped non-Unicode entries when
  planning host proxy routes. (#11266)
- Resolved loopback proxy endpoints through parsed URL hosts, accepting IPv6 loopback
  addresses alongside `localhost`. (#11267)
- Replaced regex unescaping in the sandbox failure handler with a single-quote payload
  scanner that preserves literal backslashes. (#11288)

**CLI & Reporting**

- Rendered exact `--last-hours` values in the summary label and omitted the `.0` suffix
  for whole hours. (#10640)
- Ignored `--offset` for `--count` and `--count-by` aggregates while keeping it for list
  paging. (#10657)
- Escaped control bytes as visible `\xNN` mnemonics in human-readable scan-prompt
  summaries and event output. (#11292)

**Skill Score & Skill Ledger Runtime**

- Skipped dangling symlink entries during skill discovery and propagated only real stat
  I/O errors. (#11059)
- Added a `backups` SkillSec command that lists retained rollback copies and removes only
  explicitly named ones under the per-Skill lock. (#11064)
- Streamed Skill Score Judge replies across SSE events and used cumulative token counts
  with the existing bounded truncation retry. (#11152)

**Testing & CI**

- Waited for the daemon listener with a shared bounded retry in the local and CI tracing
  suites. (#10908)
- Imported a Cedar fixture in the SecCore Linux E2E job and verified AgentSight forbids,
  skipped file permits and the Gateway credential rule. (#11145)
- Retried copied-executable spawns on `ETXTBSY` in scope-discovery tests. (#11264)

## 1.3.1

**Breaking Changes**

- Limited AW stack builds to component cores, bundled skills and matching Providers;
  select a component without `aw` to build and stage its full standalone adapters, and
  inventory and retire overlapping native Hooks on installed hosts before enabling
  AW. (#9736)

**Skill Score**

- Added optional Skill Score assessment: `agent-sec-cli skillsec score plan/run` binds
  the Skill source to a plan, evaluates evidence and reports a score, while the probe
  runtime installs explicitly through `install-runtime` from a versioned recipe
  archive. (#9430)
- Reported the failing operation, error category and runtime artifact in Skill Score
  diagnostics, classified Judge response and output-validation errors, and retried a
  confirmed incomplete transfer once within the existing budget. (#10505)
- Accepted valid Judge replies with absent or null usage, allowed a Judge request up to
  600 seconds with validation-error corrections, and applied model-specific output
  limits with an optional `remote.judgeMaxTokens` override. (#10604)

**Cedar Policy Engine**

- Emitted recursive read targets with scoped exclusions for Cedar `file.read` policies,
  so a forbid can protect a directory tree including files added after Apply. (#10523)
- Generated task policies by requirement with rule-by-rule review text, checked
  sandbox-launch and AgentSight compatibility, and derived file requests for common
  `cat` glob and `tar` creation operands. (#10529)
- Requested name-scoped `process.spawn` for recognized PATH utilities in command
  proposals and returned a clarifying reason instead of a partial policy when a file
  target depends on shell parameter expansion. (#10614)

**Sandbox & Hook Security**

- Quoted the hook-provided sandbox policy cwd with single-quote escaping, so
  metacharacter workspace paths reach `--sandbox-policy-cwd` literally instead of being
  expanded by the outer shell. (#9211)
- Enforced explicit read-only subtrees inside writable workspaces by applying each
  recursive read-only bind after its writable parent, and reported unenforceable paths
  before the command starts. (#10306)
- Added `agent-sec-cli sandbox run --landlock off|auto|required` to install an ABI 3
  filesystem write ruleset derived from the writable mounts, with `auto` falling back
  to the strict sandbox when Landlock is unavailable. (#10391)
- Derived read and process-start grants from the prepared launch spec, so Cosh command
  mode runs without a host-specific runtime preset and the launch contract gains an
  optional directory-only cwd entry. (#10588)

**Runtime Stability**

- Counted only repairs recorded after the latest usable compliance scan in
  `agent-sec-cli events --summary`, so rescans no longer inflate the repaired rule
  count. (#10229)

**Scanner & Policy Engine**

- Started `target_regexes` matching after the start of the main pattern match, so
  sensitive targets that also appear before the operator are no longer missed. (#10473)

**Testing & CI**

- Added an unattended intent-policy-enforcement E2E suite covering the intent, sandbox,
  AgentSight and Gateway entrypoints, and stopped `events --event-type
  authorization_receipt` from warning about an unknown event type. (#10524)
- Replaced the time-budget-dependent PII finding-limit test with a test-local clock and
  untimed matching. (#10528)

## 1.3.0

**Breaking Changes**

- Replaced the native credential execution contract with explicit Cedar policy:
  `gateway key add` and `gateway credentials` are removed, HTTP credential policies
  need `--schema-revision 2`, pair administration uses opaque IDs, and existing
  gateway state must be re-registered. (#9836)
- Made `responseRewrite` a required boolean in authored policies, gateway plans and
  addon decisions; existing string values such as `"buffered"` are rejected and must
  be rewritten as `true` or `false`. (#9854)
- Made raw Cedar the default `policy create/update --file` input and removed
  `policy default --cedar`; callers that still pass JSON envelopes must add
  `--language json`. (#9858)
- Removed `AGENT_SEC_COSH_SANDBOX_PERMISSIONS` in favor of the installed
  `sandbox/permissions.json.template`, and gated all-shell authorization behind
  `AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1`. (#9954)
- Dropped the deployment authorization configuration: `baseline_policy`,
  `task_policy`, `environment_permissions` and the configurable TTL are rejected, and
  the daemon authorizes every ordinary startup from the current PAP policy set with a
  fixed 60-second decision window. (#10053)
- Skipped Gateway startup by default; deployments that use the Gateway must start
  `agent-sec-daemon serve --enable-gateway` or add the flag to their unit. (#10220)
- Moved the Gateway Binding payload to `agent-sec-gateway-binding/v2` without the
  authored mixed Policy text, so daemon and gateway must be upgraded together. (#10258)

**Cedar Policy Engine**

- Resolved request authorization from PAP-maintained policies instead of configured
  baseline/task Policy IDs, caching one compiled set and failing closed on read or
  compilation errors. (#9902)
- Added `intent propose-command` so a PreToolUse hook can turn a rewritten shell
  command and cwd into a validated Cedar candidate without the original task text. (#9879)
- Added the local `agent-sec-cli intent init` subcommand, which compiles explicit
  allow/deny rules into validated Cedar without a model or network. (#9915)
- Added `AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE=command` to generate the sandbox
  permission request from the original command and canonical cwd. (#9918)
- Mapped missing-path `create` grants onto write access for the existing parent
  directory, so commands such as `mkdir -p a/b` run under a directory write grant. (#10241)

**Sandbox Backends**

- Added the `asc-sandbox-docker` crate and `agent-sec-cli sandbox run --backend docker`,
  translating only the exactly expressible permission subset onto one container and
  failing closed as `Unsupported` for anything containers cannot express. (#9906)
- Added optional `excluded_paths` on deny rules, so a granted child directory stays
  usable beneath a denied parent while parent enumeration and siblings remain
  inaccessible. (#10255)

**Credential Protection**

- Added `agent-sec-cli inject-credential --builtin github` to generate the fake,
  register the packaged GitHub Policy and assign the Scope in one command. (#10184)
- Released the credential store `flock` explicitly on drop, so reopening the store
  succeeds even when child processes inherited the descriptor. (#10273)

**Runtime Stability**

- Retired previous-boot Bindings after a reboot by filtering recovery instances through
  the current boot ID before discovery. (#10191)
- Isolated torn JSONL tails so an interrupted record no longer absorbs the next event
  written by the Rust event log. (#10202)
- Reported the actual latest hardening scan outcome in `agent-sec-cli events --summary`
  and labeled measurements from older scans as historical. (#10108)
- Percent-encoded SQLite read-only URIs so event and observability readers open data
  directories whose paths contain URI delimiters or percent escapes. (#9993)

**Scanner & Policy Engine**

- Rejected non-object JSON in `scan-prompt` multi-turn mode with a usage error instead
  of an attribute failure. (#8800)
- Scanned large Bash scripts with linear start detection and bounded verification, so
  benign near-matches no longer exhaust the regex budget before the relevant command. (#10107)

**Build & Packaging**

- Aligned `make uninstall` file paths with `make install`, so the systemd unit and the
  five adapter payloads installed by the public target are also removed. (#10131)

**Testing & CI**

- Replaced the time-budget-dependent PII report case with a deterministic report unit
  test. (#9917)
- Aligned the gateway recovery fixture with the boolean `responseRewrite` schema. (#9960)
- Copied the CLI through a child process in tests to avoid `ETXTBSY` from inherited
  descriptors. (#9961)
- Split sec-core validation into component, V2 and Linux E2E coverage producers behind
  one coverage gate. (#10019)

## 1.2.1

**Breaking Changes**

- Moved the maintained source-build entrypoint onto the unified stack build: the
  default build now prepares and stages all maintained backends, AW and its providers,
  and the script requires Bash 4.4 or newer. Legacy `/etc` service units that shadow the
  new prefix layout must be migrated with the administrator-reviewed steps in the
  sec-core guide. (#9657)

**Cedar Policy Engine**

- Accepted raw Cedar and Cedar source envelopes as permission input for sandbox
  launches and PDP requests, binding file boundaries before policy canonicalization and
  rejecting writable-ancestor and hardlinked file aliases. (#9794)
- Deployed supported `file.read` forbids as exact-file read denial through the existing
  Scope and Binding path, rejecting unsupported backends before old targets are removed. (#9895)

**Sandbox Authorization**

- Warned on stderr when a restricted sandbox starts with a read-only root and writable
  mounts, making the accepted hardlink boundary visible without rejecting legitimate
  workspaces. (#9868)

**Credential Protection**

- Rejected Scopes that reference globally retired credentials instead of admitting them
  as `ACTIVE`, while startup recovery restores mixed Scopes tolerantly. (#9793)
- Added `--cmdline-arg` process matching for Scopes, so script Agents such as
  npm-installed CLIs can be selected without capturing every interpreter process of the
  owner UID. (#9894)
- Isolated gateway Binding faults so a forking or exiting descendant no longer stops the
  proxy, nftables routing and runtime for every Scope; the failed Binding retries on its
  own. (#9896)

**Scanner & Policy Engine**

- Detected structured PII tokens directly adjacent to Chinese, Japanese and Korean text
  and advanced the Rust scanner semantics version to 2.1.2. (#9867)
- Rejected blank `agent-sec-cli scan-prompt --text` input with a usage error and exit
  code 1 instead of reporting success with no verdict. (#9786)

**Build & Packaging**

- Made the `agent-sec-core` RPM `Recommends` the `agent-sec-plugins` and
  `agent-sec-skills` subpackages at the exact version, so default installs bring the
  adapter resources and weak-dependency-disabled installs keep the previous behavior. (#9766)

**Testing & CI**

- Stabilized the SQLite policy repository lock tests by probing SHM locks out of process
  and moving the crash scenario into its own test binary. (#9635)
- Accepted `ESRCH` in the Linux gateway cleanup test helper. (#9883)
- Joined the retention task before asserting its periodic completion log. (#9900)
- Checked real descriptor and memory access denial in the helper isolation test, with a
  non-root pass followed by a root Strict-profile pass. (#9903)

## 1.2.0

**Breaking Changes**

- Defaulted source installations to the shared `anolisa` namespace across the
  component installers; existing independent layouts are left in place and must be
  migrated with the original path overrides followed by `make uninstall AWPRJ=`, or
  kept on the previous layout by continuing to pass `AWPRJ=`. (#9462)

**Cedar Policy Engine**

- Added a Cedar policy frontend that validates source against the application schema
  and stores the original source through the policy create and update paths. (#9298)
- Deployed supported Cedar file-protection policies through the existing Scope, Binding
  and reconciliation lifecycle, rejecting translations that exceed the supported subset. (#9442)
- Added `agent-sec-cli policy default`, printing a restrictive baseline policy for
  Scopes without a bound policy. (#9522)
- Added `agent-sec-cli intent propose` to generate reviewable Cedar candidates from a
  task description through the optional `intent.propose` daemon method. (#9450)
- Added a self-contained `policy-authoring` skill with intent disambiguation, rule
  formalization, worked examples and a self-check checklist. (#9463)

**Sandbox Authorization**

- Added `agent-sec-cli sandbox run` to execute a command under an explicit OS
  permission set without a policy service. (#9311)
- Routed Cosh sandbox hooks through Cedar authorization, native approval and receipts,
  and showed only the resource operations that require confirmation. (#9379)
- Split OS permission, invocation and lifecycle contracts into dedicated sandbox
  contract crates shared by the standalone sandbox and policy paths. (#9456)

**Credential Protection**

- Added an opt-in secret gateway that replaces Scope-specific fake credentials with
  real values for authorized GitHub REST and HTTPS Git traffic. (#9265)

**Scanner & Policy Engine**

- Retained outer Bash findings when an inline interpreter payload is scanned, merging
  findings per rule and de-duplicating identical evidence. (#9418)
- Hardened prompt-scan and code-scan verdict parsing against echoed verdict lines and
  verdict words embedded in larger words. (#9446)
- Sped up PII boundary matching for near-limit scans while preserving exact spans and
  redacted output. (#9453)

**Codex & OpenClaw Hook Integrations**

- Blocked native OpenClaw plugin disable and uninstall of `agent-sec` through the Code
  Scanner hook, including in observe mode. (#9491)

**Build & Packaging**

- Preserved service enablement and activity state when rolling back split RPMs to the
  legacy package layout. (#9472)

**Raw Packaging**

- Preserved distribution-owned discovery contracts during ANOLISA raw install, repair,
  update, rollback and uninstall; new archives now require ANOLISA 0.3.21 or later. (#9351)

**Testing & CI**

- Measured the full V2 workspace in the incremental coverage gate instead of a fixed
  package allowlist. (#9502)
- Stabilized daemon startup and UDS admission tests across the SecCore E2E, Rust and
  packaging CI targets. (#9323)

## [1.1.2] - Unreleased

### Changed

- Install the security runtime, framework integrations and skills through separate RPMs.

## 1.1.1

**Breaking Changes**

- Removed the unsupported `--cgroup-id` flag from `scope create`; cgroup assignment
  was never accepted by PAP or the AgentSight Adapter, and the flag now fails locally
  with exit code 2. Select target processes with `--pid`, `--process-name`, or
  `--executable` instead. (#9134)

**Code Scanning**

- Evaluated command strings passed to Python process APIs (`os.system`, `os.popen`,
  `subprocess`) against the existing Shell rules, with native rule IDs, severity, and
  evidence retained; dynamically built commands and argv arrays remain uninferred.
  (#9128)

**Skill Ledger Runtime**

- Added `skillsec` as the primary `agent-sec-cli` command group name, retaining
  `skill-ledger` as a compatible alias with identical arguments, output, and exit
  codes. (#8907)
- Escaped the YAML-sensitive characters that JSON quoting leaves literal in a pending
  Skill placeholder, so accepted Skill names containing control characters or Unicode
  separators survive publication and frontmatter parsing unchanged. (#8948)

## 1.1.0

**Breaking Changes**

- Switched source builds and installs to the V2 Rust CLI and host-level systemd
  daemon, replacing the source-build Python runtime, user sandbox, and venv
  layout; source-install scripts must migrate to the V2 hook-facing command
  surface. (#3510)

**V2 Policy & Daemon Runtime**

- Rejected stale policy reconciliation results atomically, tracked real write-receipt
  versions, and let newer Delete intents supersede exhausted Apply retries, with
  deterministic crash-recovery coverage for SQLite persistence. (#6944)

**Storage Safety**

- Fell back to `/var/lib/agent-sec/policy/policy-state.db` for default Policy storage
  when the primary directory is unsafe, checking both candidates before initialization
  and rejecting conflicting databases with actionable diagnostics. (#8782)

**Skill Ledger Runtime**

- Raised a typed `SkillLedgerError` instead of a raw `NotADirectoryError` when
  `skill export --output` points to an existing file. (#6105)

**Build & Packaging**

- Updated rustls to 0.23.45 to address a Dependabot security advisory. (#7783)

**Raw Packaging**

- Added a Linux x86_64 sec-core prebuilt raw-archive release target with SHA-256 and
  CycloneDX SBOM sidecars. (#8461)

## 1.0.1

**Breaking Changes**

- Removed SkillSec key rotation: `rotate-keys` and `init --force-keys` are rejected before any
  write, and the current signing key is retained. Scanned and certified Skills are remembered as
  exact paths in the daemon's `managedSkillDirs`; remove an entry and restart the daemon to revoke
  it. (#7629)

**Skill Ledger Runtime**

- Authorized and scanned standard system and local-user Skill directories by default through
  `enableDefaultSkillDirs`, deriving user homes from local account records in the daemon. (#7419)
- Kept SkillFS notify acceptance within the 64 KiB session response frame so accepted notifies
  are no longer dropped and retried. (#7188)

**V2 Policy & Daemon Runtime**

- Verified that the connected daemon runs as root before V2 clients send requests, and replaced
  the legacy shell health check with the `agent-sec-daemon-health` probe. (#7122)
- Limited daemon connections per user, reserving connections for root so other users cannot
  starve it. (#7103)
- Retained `CAP_SYS_PTRACE` in `agent-sec-core.service` so Scope discovery can read protected
  process links. (#7404)
- Ran observability-store retention while the daemon is active, including startup catch-up. (#7099)
- Removed the process-local policy engine repository and prevented polling lock starvation. (#7111)

**Storage Safety**

- Rejected symlinked and non-regular read-only SQLite database paths instead of following them. (#7295)
- Rejected symlinked and non-regular writable SQLite database paths before opening them. (#7296)

**V2 Security Operations**

- Stripped information-separator characters from `capabilities` environment values and filters
  as V1 does. (#7194)

**Build & Packaging**

- Changed the default agent-sec-core RPM build target to V2 while keeping an explicit V1 target. (#7563)

**Testing & CI**

- Restored the V2 workspace clippy gate for prompt-scan crates. (#6680)

## 1.0.0

**Breaking Changes**

- Security operations require a running root daemon; the CLI does not start it or execute locally.
  Manage `agent-sec-core.service` with system `systemctl`; the default socket is
  `/run/agent-sec-core/daemon.sock`. (#3217)
- `AGENT_SEC_DATA_DIR` and `AGENT_SEC_MODEL_SERVICE_*` are now daemon-wide settings; CLI/hook
  exports no longer apply. Configure the daemon environment and restart. Storage defaults to
  `/var/log/agent-sec`, without per-user fallbacks; test isolation requires a separate test daemon,
  data directory, and socket. (#7283)
- Shared-store queries isolate by trusted OS UID, not account lifetime; root sees all UIDs.
  Reusing a UID exposes its retained records to the new account. Keep UIDs stable and have
  administrators handle old data and permissions before reassignment. (#7277)
- PII custom rules now use `/etc/agent-sec/pii-checker/rules.yaml` instead of the per-user default.
  Move custom rules there and restart the daemon to apply changes. (#3286)
- Skill Ledger uses a shared system signing key; V1 keys, keyrings and history are not imported.
  Rescan Skills to establish V2 trust; key rotation requires root. (#3295)
- Skill operations require administrator-configured `managedSkillDirs` or authenticated SkillFS
  mounts. All local users can operate managed Skills; no per-user Skill ACLs are provided. (#3295)
- V1 per-user Security Events and Observability history is not automatically imported into the
  V2 system store. No supported cross-store import tool is shipped; preserve V1 data. (#6605)
- Legacy `harden`, `verify` and `log-sandbox` commands are unavailable in the V2 CLI.
  Update dependent scripts before switching to V2.

**V2 Security Operations**

- Added native V2 PII scanning with V1-compatible CLI and Hook contracts. (#3286)
- Added V2 prompt scanning through the daemon and CLI, including loopback-only model classification. (#3384)
- Added local-model LLM mode for V2 code scanning. (#6596)
- Restored owner-scoped V2 security-event queries and the `events` CLI command. (#6745)
- Added V2 observability recording through the CLI and daemon. (#3397)
- Added V2 observability queries, reports, reviews, and owner-scoped correlation through the daemon. (#6826)
- Reported the V2 prompt-scan L2 default and unsupported model overrides through `agent-sec-cli capabilities`. (#6595)
- Corrected PII card and email detection boundaries to reduce false warnings and preserve sentence punctuation. (#6597)
- Added CI/CD and cloud token-prefix detection to V2 PII scans. (#6219)
- Added compound credential field-name detection to V2 PII scans. (#6234)

**Skill Ledger Runtime**

- Migrated Skill Ledger scanning, signing, activation, and recovery to the V2 daemon. (#3295)
- Migrated Agent hooks to V2 daemon-owned Skill Ledger trust and command handling. (#3505)
- Cleaned failed Skill Ledger export artifacts so callers can retry the same output directory. (#4004)
- Retained all Skill Ledger rollback backups for later recovery and inspection. (#3989)
- Reclaimed stale private-key temporary files after interrupted Skill Ledger initialization or rotation. (#4430)
- Reported signed-but-unscanned directories as Skill Ledger warnings. (#4447)
- Detected credential material outside hidden directories in Skill Ledger scans. (#6201)
- Reported FIFOs, sockets, and device nodes in Skill Ledger scans. (#6211)
- Rejected oversized Skill Ledger worker frames before spawning a worker. (#5671)

**V2 Policy & Daemon Runtime**

- Added persisted V2 policy assignments and AgentSight reconciliation. (#6931)
- Started the V2 daemon automatically after installation. (#6846)
- Ran V2 security-event retention while the daemon is active, including startup catch-up and failure retries. (#6679)
- Preserved daemon cancellation behavior during V2 worker shutdown. (#3470)

**Build & Packaging**

- Added reproducible offline V2 RPM builds and installed-artifact validation. (#3257)
- Changed the raw package to install V2 CLI and daemon binaries with the system service. (#6551)

**Agent Hook Integrations**

- Updated OpenClaw plugin deployment and runtime compatibility for OpenClaw 2.0. (#3408)
- Moved OpenClaw PII scanning to the supported model-entry gate while retaining legacy-host compatibility. (#3503)
- Moved OpenClaw prompt scanning to the supported model-entry gate. (#6571)
- Kept Codex PII and Code Scanner Hooks fail-open for non-object input payloads. (#6341)
- Kept the Codex PII Hook fail-open for non-object scan results. (#6654)
- Aligned V2 Code Scanner contracts across CLI, daemon, and installed RPM behavior. (#6822)
- Restricted PII scanning to the current model prompt. (#6970)
- Bounded approval descriptions before they reach the security decision flow. (#6972)
- Preserved native device identity checks for V2 storage and export operations. (#6955)

## 0.13.2

**Build & Packaging**

- Enabled ANOLISA RPM adapter installation to discover hook and skill payloads split across agent-sec-core subpackages. (#3480)

## 0.13.1

**OpenClaw Hook Integration**

- Updated OpenClaw plugin deployment and runtime compatibility for OpenClaw 2.0, including capability consent and SQLite-backed session evidence. (#3440)

## 0.13.0

**V2 Policy & Daemon Runtime**

- Added V2 daemon Policy, Scope, and Binding CRUD APIs with root-only authorization. (#3062)
- Added V2 CLI commands for Policy, Scope, and Binding management through the daemon. (#3097)
- Added AgentSight policy adapters, client integration, and binding reconciliation. (#3103)
- Added bounded concurrent reconciliation workers so one binding failure cannot block the daemon. (#3194)

**V2 Security Operations**

- Added the V2 daemon-backed Bash and Python regex Code Scanner with compatible structured results. (#3203)
- Added the V2 `capabilities` command with V1-compatible environment capability reporting. (#3243)
- Added V1-shaped JSONL and SQLite persistence for accepted V2 code-scan events. (#3246)
- Added shared scan lifecycle recording and allowlisted telemetry sinks for V2 security operations. (#3300)

**Skill Ledger Runtime**

- Skipped unmanaged read-only raw user Skills during default batch initialization and scanning. (#3183)
- Unified Skill Ledger CLI and configuration inputs around supported names, initialization, and policies. (#3253)

**Build & Packaging**

- Delivered the V2 daemon as a hardened systemd system service. (#3217)

**Skills**

- Added the bundled `pii-checker` Skill for PII and credential scans with optional redaction. (#3241)

**Testing & CI**

- Added installed V2 RPM end-to-end coverage for CLI, daemon, plugins, and service contracts. (#3162)

**Documentation**

- Added AARM registry and OWASP Agentic Top 10 security-control mappings. (#3227)

**Maintenance**

- Flattened the V2 crate layout and updated internal references. (#3319)

## 0.12.0

**cosh & Cosh-NG Hook Integration**

- Normalized legacy cosh and Cosh-NG Skill invocation payloads in the cosh Skill Ledger hook so Cosh-NG invocations follow the configured policy instead of bypassing the check. (#2871)

**Skill Ledger Runtime**

- Tightened six Skill scanner detector patterns to remove deterministic false positives and bumped the static scanner identifier to `cisco-static-only-0.1.1`. (#2928)
- Completed the `skill-ledger` and `check` help output with all eight integrity statuses and their production conditions. (#2707)

**Daemon Runtime**

- Added a POSIX shell `daemon.health` probe that avoids Python cold start for container health checks. (#2879)

**Rust v2 Framework**

- Added the v2 foundation and policy type crates as the base for the Rust security core migration. (#3007)
- Added the v2 daemon service framework with UDS server, request dispatch, and shutdown handling. (#3040)
- Added the v2 PAP service with Policy, Scope, and Binding CRUD over a repository abstraction. (#3027)

**Build & Packaging**

- Raised the `cryptography` runtime floor to 50.0.1 and refreshed the lock and exported requirements. (#3015)

**Documentation**

- Added design docs for the current daemon protocols and the v2 framework requirements. (#2881)

## 0.11.1

**Prompt Scanner**

- Restricted the invisible-character injection rule so emoji ZWJ sequences, Persian ZWNJ, and leading BOM no longer score as critical injections. (#2900)
- Refused non-loopback model service base URLs derived from the environment in both the Rust and Python model service paths. (#2893)
- Reported `daemon.health` prompt_scan state as untracked instead of unconditionally ready now that scanning runs in-process. (#2892)
- Dropped the dead prompt model preload environment flag and the obsolete scan-prompt protocol document. (#2886)

**Skill Ledger Runtime**

- Skipped host-backed read-only system Skills in batch `scan --all` and default `init` instead of failing them. (#2906)
- Rejected the placeholder `set-policy` and `rotate-keys` commands so they no longer report false success. (#2876)

**Asset Verification**

- Reported explicit `CHECKED` / `PASSED` / `FAILED` counters and a distinct zero-candidate outcome for `agent-sec-cli verify`. (#2875)

**Security Events & CLI**

- Enforced owner-only permissions on files created by the CLI. (#2873)

**Documentation**

- Documented the five hidden `agent-sec-cli` integration commands and their contract caveats. (#2887)
- Documented the rule-only L1 detection boundary and how to read `pass` together with degraded fields. (#2895)

## 0.11.0

**Prompt Scanner**

- Rewrote prompt scanner core in Rust for native performance. (#2409)
- Added ATR (Agent Threat Rules) rule packs and reduced compile time. (#2531)
- Added Warden-Gen L2 backend option for prompt scanning. (#2699)
- Routed Rust native extension logs to Python logging framework. (#2640)
- Corrected warmup documentation to describe model availability checks and silenced per-invocation scan mode logging in the Codex, cosh, and Qwen Code prompt scanner hooks. (#2745)

**Hermes Hook Integration**

- Dropped Hermes synthetic warning injection; PII and Skill Ledger policies now use native observe/block boundaries. (#2712)

**PII Checker**

- Refined PII detection to reduce JWT and Email false positives and aligned user notices across all host adapters. (#2443)

**Skill Ledger Runtime**

- Added SkillFS HMAC peer authentication for cross-container Skill Ledger deployments. (#2493)

**Security Events & CLI**

- Added `agent-sec-cli capabilities` subcommand for environment-based hook configuration inspection. (#2356)
- Set observability hook timeout to 10s and CLI default timeout to 5s. (#2346)
- Added security observability skill for structured event and session report queries. (#2245)

**Documentation**

- Corrected and restructured user docs to align with 0.10.x shipped behavior. (#2456)

## 0.10.1

**OpenClaw & cosh Hook Integrations**

- Piped prompt text through stdin instead of command-line arguments in the OpenClaw and cosh prompt scanner hooks. (#2445)

**Security Events & CLI**

- Validated events query parameters in the CLI and the daemon security query handlers. (#2451)

## 0.10.0

**Agent Hook Policy Controls**

- Added code scanner enable flags for agent hooks. (#2001)
- Unified hook policy controls across agent integrations. (#2141)
- Added an observability hook environment toggle. (#2199)
- Restored scanner mode environment variable names. (#2212)
- Aligned code scanner hook flags across supported agent integrations. (#2229)
- Added environment-based prompt scanner gating. (#2239)

**OpenClaw Hook Integration**

- Added block mode support for the OpenClaw code scanner hook. (#2242)

**Prompt Scanner**

- Widened prompt scan inbound text field coverage. (#2277)

**Skill Ledger Runtime**

- Added read-only skill analysis. (#2044)
- Included raw skill directories in skill ledger checks. (#2201)
- Authenticated manifests before loading skill package contents. (#2185)

**Security Events & CLI**

- Added session and run filters to agent-sec-cli events queries. (#2132)

**Raw Packaging**

- Added component-owned raw package build targets and archive validation. (#2133)
- Updated raw hooks to use the bundled Python launcher. (#2255)

## 0.9.0

**Qoder CLI & Qwen Code Hook Capability Expansion**

- Added Qwen plugin and observability hooks. (#1473)
- Added Qoder CLI hook framework support. (#1480)
- Added Qoder prompt injection scanner hook integration. (#1529)
- Added Qwen prompt scanner hook integration. (#1538)
- Added code scanner hook integration for Qoder CLI and Qwen Code. (#1535)
- Added Qoder CLI Skill PreToolUse skill ledger checks for user and project skills. (#1552)
- Added Qwen PII hooks. (#1559)
- Added Qwen skill ledger hook integration. (#1561)
- Added Qoder CLI observability hook integration. (#1580)
- Unified Qwen Code hook trace context handling. (#1738)

**Codex & OpenClaw Hook Integrations**

- Added observability capability in the Codex plugin. (#1495)
- Added Codex PreToolUse PII checker hook integration. (#1501)
- Showed OpenClaw policy hints in hook responses. (#1525)

**Scanner & Policy Engine**

- Skipped prompt model downloads when the model cache already exists. (#1467)
- Added custom PII regex rules. (#1522)
- Satisfied L1-L3 telemetry requirements. (#1527)
- Added Chinese prompt-injection and jailbreak rules covering instruction override, authority escalation, encoding evasion, and role-play framing. (#1554)
- Unified model resources into handles to make prompt scanning resource lifecycle more consistent. (#1553)
- Made prompt scan mode configurable through environment variables. (#1620)
- Hardened audit, PII, and notify hook behavior. (#1649)

**Skill Ledger Runtime**

- Isolated the skill ledger worker for more reliable hook execution. (#1492)
- Resolved canonical skill roots for skill ledger checks. (#1558)
- Exposed skill ledger verdicts to hook callers. (#1577)

**Build & Packaging**

- Moved prompt-scan benchmarks to a standalone repository to keep the CLI package lean. (#1557)
- Rejected stale CLI wheels during packaging and runtime validation. (#1651)
- Replaced and restarted the daemon service when upgrading RPM packages. (#1681)

**Testing & CI**

- Fixed OpenClaw E2E test dependencies by excluding ML packages. (#1631)
- Fixed skill-ledger E2E test execution on macOS. (#1643)

**Documentation**

- Centralized user guides and added documentation lint CI. (#1586)

## 0.8.0

**Build & Packaging**

- Installed the Codex plugin during source builds so source deployments include the same Codex integration as packaged installs. (#1302)
- Updated source build scripts for the sec-core install flow. (#1348)
- Fixed system-mode source builds by placing uv-managed Python under the shared sec-core library directory and adding a system install smoke check. (#1400)

**Code Scanner**

- Added sensitive file path rules for common agent credentials to block API key exposure. (#1401)

**OpenClaw Plugin**

- Hardened OpenClaw deploy compatibility handling and covered deployment edge cases with unit tests. (#1358)
- Added an OpenClaw plugin cross-version E2E matrix that validates packaged plugin loading, Gateway flows, policy behavior, and observability across supported OpenClaw hosts. (#1372)

**Documentation**

- Added bilingual agent-sec-core user guide documentation and documentation maintenance rules. (#1311)
- Documented OpenClaw plugin deployment, compatibility, and upgrade guidance. (#1370)

## 0.7.1

**Prompt Scanner**

- Degraded scan-prompt to fast mode when model unready; rewrote DENY to WARN and enriched degraded reason with diagnostics. (#1258)

**Skill Ledger**

- Clarified skill ledger fallback warnings and sanitized finding summaries. (#1240)
- Tamed ledger reconcile noise and typed live-root skip errors. (#1232)

**Security Observability**

- Added observability mapping for new pii_scan at before_tool_call & after_tool_call. (#1229)

## 0.7.0

**Codex Plugin — Full security integration for OpenAI Codex**

- Added codex-plugin with code scanning, prompt scanning, skill ledger, and PII checking hooks. (#1074)
- Supported packaging codex-plugin into RPM. (#1138)
- Fixed codex-plugin paths in Makefile and CI for correct RPM install verification. (#1165)

**Code Scanner**

- Added code-scanner LLM mode for AI-assisted security analysis. (#1108)
- Added code-scanner static rules for expanded coverage. (#1033)

**Prompt Scanner**

- Added L4 multi-turn intent detection with ollama model service. (#1060)
- Routed prompt scan to daemon and added prompt model preload for reduced latency. (#786)
- Controlled prompt scan call to use daemon by env variable. (#933)

**Skill Ledger — Activation daemon and policy engine**

- Added Skill Ledger activation daemon for background integrity monitoring. (#857)
- Added runtime activation resolver for skill trust decisions. (#826)
- Added skill ledger activation policy for configurable enforcement. (#944)
- Updated skill ledger activation and event contracts. (#983)
- Updated Skill Ledger hook defaults and reconcile notify behavior. (#1086)
- Aligned skill ledger hooks across all agent platforms. (#1135)
- Resolved Skill Ledger FUSE and unmanaged roots handling. (#1141)
- Fail-open unsupported Hermes skill ledger scenarios. (#1155)

**Daemon & Telemetry**

- Added daemon service with systemd integration and RPM build support. (#1090)
- Exposed SQL query endpoint at daemon for observability queries. (#1042)
- Enhanced daemon logging including requests and jobs. (#871)
- Added telemetry schema definition and SLS JSONL writer. (#977, #1008)
- Passed agent_name to telemetry data for multi-agent identification. (#1032)
- Added logging system for structured agent-sec-cli output. (#651)
- Added security daemon socket fallback under `/run/user/<uid>` for user-scoped deployments. (#1129)

**PII Scanner**

- Extended PII scanning coverage with additional pattern detectors. (#925)

**Security Observability**

- Added session report command for post-session security summaries. (#703)

**Sandbox**

- Converged sandbox trigger rules for consistent enforcement. (#979)

**Adapter & Build**

- Added ANOLISA CLI component.toml for adapter manifest integration. (#1067)
- Added systemd-rpm-macros as RPM build dependency. (#1156)

## 0.6.0

**Self-Protection — Tamper-resistance for agent-sec-core itself**

- Added self-protect code-scan rules that block disabling/uninstalling agent-sec plugins on OpenClaw and Hermes. (#692)
- Optimized self-protect rules in code-scan to eliminate false positives on prefix-matched plugin names and cover Hermes uninstall/rm patterns. (#710)

**Prompt Scanner**

- Unified prompt-scan warning format across cosh-extension, hermes-plugin, and openclaw-plugin with structured fields (threat type, risk level, interception stage, model confidence). (#709)

**Agent-Sec-CLI**

- Added daemon process for agent-sec-cli to amortize startup latency across hook invocations. (#677)

**Adapter & Manifest**

- Added standalone ANOLISA adapter entry `anolisa-for-openclaw` to package sec-core OpenClaw adapter scripts and drive install/detect/uninstall via the adapter manifest. (#549)
- Added Hermes adapter runner: refactored the OpenClaw entry into a target-agnostic `anolisa-adapter-runner` and added `anolisa-for-hermes` wrapper, with per-agent adapter directory layout under sec-core. (#617)
- Centralized sec-core adapter manifest parsing across adapter scripts and moved the manifest under the cli package. (#617)

**OpenClaw Integration**

- Normalized OpenClaw state directory handling: use `OPENCLAW_STATE_DIR` for adapter filesystem state, unset `OPENCLAW_HOME` when invoking the OpenClaw CLI, and aligned plugin install/list/uninstall handling. (#641)

## 0.5.0

**PII Scanner — Personal information leak detection**

- Added PIIChecker scan CLI with text/file input, regex/validator-based detection, redaction, and security middleware integration. (#525)
- Added PIIChecker hooks for cosh and OpenClaw with stdin-based input passing. (#539)
- Added Hermes PII checker hook. (#556)
- Fixed scan-pii module mode detection via subprocess. (#540)

**Security Observability — Agent run metrics & posture insights**

- Added security observability schema, metrics definition, and CLI with jsonl writer for agent runs. (#488)
- Added openclaw plugin for security observability. (#515)
- Added cosh hook for security observability. (#528)
- Persisted observability records to sqldb with CLI review command. (#544)
- Added observability plugin for hermes. (#553)
- Correlated security events with observability events and supported batch query. (#578)
- Respected trace-id filter in count queries. (#595)

**Hermes Plugin — AI Agent integration framework**

- Added hermes-plugin framework with abstract hook class and code scan capability. (#536)
- Added Hermes prompt-scan capability. (#579)
- Added Hermes PII checker hook. (#556)
- Added Hermes skill ledger hook. (#565)
- Added observability plugin for hermes. (#553)
- Supported correlation context in hermes agent plugin. (#590)
- Added hermes plugin install for rpmbuild and build from scratch. (#577)
- Stabilized Hermes skill-ledger warning delivery for non-pass skill checks. (#600)

**Correlation & Tracing Context**

- Unified caller tracing context across CLI, OpenClaw, and cosh with `--trace-context` JSON and SQLite schema v2. (#569)
- Supported correlation context in hermes agent plugin. (#590)
- Correlated security events with observability events. (#578)

**Skill Ledger**

- Integrated code-scanner with skill-ledger for unified security assessment. (#505)
- Updated skill ledger security interactions. (#529)
- Made openclaw skill ledger approval configurable. (#575)
- Added Hermes skill ledger hook. (#565)
- Refined skill ledger scan workflow and aligned documentation. (#529)
- Included skill-ledger e2e in install flows. (#573)
- Fixed skill-ledger hook scope limitation. (#497)
- Fixed managed skill dirs for discovery. (#510)
- Expanded home paths for skill-ledger. (#596)
- Hardened skill ledger recovery and key UX. (#575)

**Code Scanner**

- Added code-scan requireApproval config for openclaw. (#560)
- Added OpenClaw enableBlock hook policies. (#586)

**Security Middleware & Event System**

- Fixed TOCTOU race condition at sqldb read path. (#546)
- Made SQLAlchemy lazy import for non-DB subcommands. (#581)
- Lowered frequency for SQL maintenance operations. (#546)

**Prompt Scanner**

- Added Hermes prompt-scan capability via hermes plugin. (#579)
- Fixed warmup detection from error-string matching to file-based check. (#500)
- Fixed prompt text passing via stdin instead of argv. (#579)

**Toolchain & CI**

- Added build-all support with local space install for sec-core. (#527)
- Added hermes plugin install for rpmbuild and from-scratch build. (#577)
- Included skill-ledger e2e in install flows. (#573)
- Added adapter manifest for capability discovery. (#577)

## 0.4.0

**Prompt Scanner**

- Prompt scanner hook now asks user on missing model instead of fail-open. (#463)
- Added prompt injection detection benchmark dataset and evaluation toolkit. (#464)

**Security Middleware & Event System**

- Refactored security_events SQLite storage to SQLAlchemy ORM with multi-table extensibility and typed repositories. (#459)

**Skill Ledger**

- Fixed sign-skill auto-register config (exact awk match) and parse openclaw stdout unconditionally. (#445)
- Unified XDG paths under `agent-sec/skill-ledger` vendor namespace. (#445)
- Unified single-skill verify into structured result for consistent output. (#445)
- Converted integration tests from subprocess to Typer CliRunner. (#445)

**OpenClaw Integration**

- Registered plugin at openclaw gateway explicitly to support Gateway startup planning. (#446)

**Refactoring**

- Removed deprecated agent-sec-core skill directory; aligned README and spec with agent-sec-cli workflow. (#454)

**Toolchain & CI**

- Added coverage report for sec-core CI. (#431)
- Enabled rpmbuild and e2e test CI for main branch. (#432)

## 0.3.0

**Prompt Scanner — Multi-layer prompt injection & jailbreak detection**

- Added prompt injection/jailbreak detection scanner architecture with L1 rule engine (YAML-based) and L2 ML classifier (Prompt Guard 2). (#253)
- Integrated prompt scanner into cosh hook and openclaw plugin with security middleware lifecycle. (#261, #294)
- Added `list-scanners` command, improved CLI help, and made `--scanner-version` optional. (#284)
- Added prompt scan summary and backend tests. (#294)
- Added prompt-scanner skill definition. (#256)
- Added model warmup, audit logging, and comprehensive documentation. (#253)
- Stabilized batch scanning and verdict logic with thread-safe model loading. (#253)
- Unified prompt scanner response to use "ask" instead of "block". (#341)
- Added prompt-scanner e2e test suite and Makefile target. (#352)

**Code Scanner — Static code security analysis**

- Added code scanner component with rule-based detection for obfuscation, permission abuse, and more. (#234)
- Integrated code scanner into cosh hook (with ask decision support) and openclaw plugin adapter. (#234)
- Added code scanner CLI entry, error codes, and unit tests. (#234)
- Fixed code scan bugs and added e2e test. (#342)

**Skill Ledger — Skill integrity tracking and signing**

- Added skill-ledger CLI with middleware integration for skill integrity verification. (#252)
- Added skill-ledger skill definition. (#266)
- Added skill-ledger cosh hook for PreToolUse and openclaw-plugin capability. (#292, #281)
- Improved skill-ledger CLI and cleaned up imports. (#284)
- Restructured skill-ledger config defaults and documentation. (#296)
- Aligned skill-ledger tool name and added path validation. (#317)
- Reworked skill-ledger status, output, and check signing. (#335)
- Skill-ledger hook hardening, e2e suite, and posture integration. (#339)
- **Known limitation:** skill directory resolution assumes dir name matches SKILL.md `name` field; see #381.

**Security Middleware & Event System**

- Added security middleware framework with unified CLI entry point and metrics integration. (#121, #220)
- Added sqldb writer & reader with query command at CLI interface for security event persistence. (#254)
- Fixed cross-process event loss in SecurityEventWriter. (#226)
- Applied corruption whitelist to stop false-positive DB rebuilds. (#338)
- Added e2e test and fixed bugs revealed during testing. (#330)

**Linux Sandbox**

- Added sandbox guard and failure handler hooks. (#362)

**OpenClaw Integration**

- Added hook plugin for openclaw with integrated security scanning capabilities. (#242)
- Added jq requires for openclaw hook package. (#370)

**Cosh Extension Integration**

- Integrated with new cosh extension API and added builtin commands. (#302)

**Performance**

- Lazy-load ML dependencies to speed up non-ML subcommands. (#318)

**Toolchain & CI**

- Migrated Python toolchain to uv package manager and pinned Python 3.11.6. (#227)
- Added sec-core RPM build CI and adapted nightly build pipeline. (#295)
- Initialized code format check CI with python-code-pretty. (#229)
- Added e2e test in RPM build CI. (#369)

**Bug Fixes**

- Preserved seharden wrapper defaults. (#236)
- Removed dynamic import at middleware router. (#277)
- Improved missing loongshield guidance. (#289)
- Fixed build errors. (#288)
- Removed openclaw hook examples and fixed documentation. (#282)

## 0.2.0

- Added Hardened skill signing pipeline and added `.skill-meta` layout. (#129)
- Added `Cargo.lock` to version control. (#149)
- Added `make install-sandbox` target. (#68)
- Fixed bubblewrap version compatibility for `--argv0` option. (#112)
- Changed Refactor SKILL.md to executable protocol and align sub-skills. (#130)