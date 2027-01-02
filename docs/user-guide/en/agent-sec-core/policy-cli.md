# Policy CLI User Guide

[中文版](../../zh/agent-sec-core/policy-cli.md)

Publish a Policy with `agent-sec-cli`. The V2 daemon derives Scopes from the Policy's
Agent type, discovers matching processes, and deploys a Binding for each instance.
Query Scopes and Bindings to inspect deployment. Upgrade the V2 CLI and daemon together.

## Connect to the daemon

Use the absolute socket path supplied by your deployment administrator. The examples
below assume `SOCKET` contains that path and your user is authorized to administer Policies.
An unauthorized caller receives `permission_denied`. The CLI does not start the daemon
or grant permissions.

```bash
agent-sec-cli --socket "$SOCKET" policy list
```

## Lua-LSM file backend

The packaged daemon rejects `AGENT_SEC_FILE_BACKEND=lua-lsm` at startup.
Only a Linux daemon built with the `lua-lsm-testing` feature accepts this setting
for new file Bindings. Lua-LSM accepts only Cedar policies. AgentSight remains
the default. Saved deployments keep their route. This backend requires a compatible Lua-LSM kernel and effective
`CAP_MAC_ADMIN` in the initial user
namespace and writable securityfs. Native Translator/Client enforcement tests for the earlier inode-label template
passed on Alibaba Cloud Linux 4. A later full
daemon test on that host encountered a known Lua-LSM kernel crash during module
removal. The Lua-LSM owner is backporting the fix. Verification of the backport
and systemd deployment is pending. Use the test daemon to clean up Lua-LSM Scopes
and confirm module removal before switching back to the packaged daemon. See
the [implementation and setup](../../../../src/agent-sec-core/v2/crates/asc-lua-lsm/README.md).

Lua-LSM matches the path used for each operation. A rule can cover files created after deployment. Existing hard links do not block deployment. Access through a hard-link name outside the protected paths is currently outside the guarantee.

Deployment rejects targets and protected directory submounts on overlayfs
(`LUA_LSM_OVERLAYFS_UNSUPPORTED`) or Btrfs (`LUA_LSM_BTRFS_UNSUPPORTED`).
The check includes empty directories. For a target that does not yet exist, the nearest existing ancestor determines the mount.

Keep the process tree stable during first deployment when all descendants must be protected.
If an unmarked descendant is reparented outside the tree before the client discovers it,
the Binding can reach `Ready` while that descendant remains unprotected.
Retrying an incomplete initial deployment removes the partial module and starts
with the root's current process tree. Descendants that have left the tree lose
that module's protection.

Lua modules survive daemon stops. When discovery observes a root process exit or
an administrator withdraws its Policy, the daemon schedules Binding cleanup. Any
surviving descendants lose that Binding's protection when the module unloads.
A same-boot daemon restart preserves Ready Bindings. A write-protected file
also rejects atomic replacement by rename. Preserve the Client state directory with the Policy
database. Changing the default does not migrate existing deployments.
Applying read protection rejects existing file mappings; write protection rejects
existing shared writable mappings. See the backend coverage table for tested
syscall entries, semantic differences and remaining acceptance work.

## Built-in credential injection (unreleased V2)

Publish a GitHub credential Policy from the packaged template. Use a matching
V2 CLI and daemon with the gateway assets installed.

```bash
sudo agent-sec-cli inject-credential --builtin github \
  --real-token-file /root/github.token \
  --owner agentuser --agent-type cosh
```

Run as root. Select a registered Agent type and its non-root owner (`--owner` or
`--owner-uid`). Each generated grant targets this type and UID.
The real token file must be private and owned by root or the owner; every ancestor
must be trusted and non-writable by group/others. Keep the real token inaccessible
to the Agent. The root-owned packaged template is never changed or embedded in the CLI.

The JSON result contains IDs, `fakeTokenFile`, gateway status and teardown commands,
never token values. When the run used a non-default daemon socket, every returned
teardown, recovery and next-step command includes the same `--socket`. A second
concurrent run fails immediately with a lock error and creates no records; retry after
the first finishes. Generated fakes default to the owner's
`.config/agent-sec/gateway/`; `--output-dir` selects another owner-writable directory.
`--fake-token-file` instead uses an existing private fake. The original real file
is unchanged; staged copies are removed after successful registration. Admission
failure retains root-only recovery files; follow the error's manual recovery and
cleanup commands. Keep the delivered fake for Agent startup. Configure `GH_TOKEN`/`GITHUB_TOKEN` yourself; no `agent.env` is written.

The command never enables the gateway. Enable it separately with
`sudo agent-sec-cli gateway enable`, then obtain the shared CA with
`agent-sec-cli gateway ca` and configure the Agent's TLS trust. Binding acceptance
alone does not establish traffic protection. `--wait-seconds N` waits for existing
matching processes to reach READY and the Gateway to serve this Policy revision; timeout still prints the result and exits 1.
`gateway status` lists forwarded Binding IDs in `automatic.routedBindings` and their serving
Policy revisions in `automatic.policies`. After a restart, a saved Binding can appear in
`bindings` before the daemon verifies the process and restores forwarding.
`--dry-run` reads only the template, without token reads or daemon calls.
To revoke this grant, run the returned `policy delete` command. Check that the
Policy ID has disappeared from the serving rules in `gateway status`.
Other grants in the same Scope keep serving when Gateway admits the remaining rules.
If those rules fail validation, Gateway suspends that Scope until a valid Policy is published.
If you withdraw the Policy before its first assignment, its registered pair can remain in
`gateway key list`. Before retiring a returned `pairId` with `gateway key remove <pairId>`,
check that no remaining Policy or Scope snapshot references it. Retirement affects every grant using that pair.
See the [Gateway contract (Chinese)](../../../../src/agent-sec-core/docs/design/V2_SECRET_GATEWAY_DESIGN_zh.md#22-scope-准备与发现)
for readiness, response-rewrite limits and partial-failure recovery.

## Policy database location

The daemon creates new Policy databases at
`/var/lib/agent-sec/policy/policy-state.db`. The systemd unit creates the
Policy directory with mode `0700`. Security events and observability data keep
their existing paths. The CLI queries the daemon over its socket.

With `AGENT_SEC_DATA_DIR` unset or empty, the daemon checks the new path and
the legacy path `/var/log/agent-sec/policy-state.db` before it opens either database.

- If only the legacy database exists, the daemon keeps using it if its path is safe.
  An unsafe path, such as a group-writable `/var/log` with mode `0775`, blocks startup.
- If both databases exist, stop the service and back up both sets of files.
  Identify the authoritative set and archive the other set outside both paths.
- If the legacy database is absent, the daemon uses the new path, even if
  the permissions on `/var/log` change.

A nonempty `AGENT_SEC_DATA_DIR` selects only `$AGENT_SEC_DATA_DIR/policy-state.db`.
For example, `AGENT_SEC_DATA_DIR=/var/lib/agent-sec` selects
`/var/lib/agent-sec/policy-state.db` and also changes the audit directory.
Leave this variable unset for the default Policy directory.

Ancestors must belong to root or the daemon UID. Group or other write access is
permitted only on root-owned sticky directories. The daemon rejects symlinks
and checks ancestors before it sets an owned database directory to `0700`.
Database and auxiliary files require mode `0600`. A wrong owner, failed
permission repair, read error, incompatible schema, lock conflict or corruption
blocks startup. The daemon never switches databases on these errors.

If a checked path has a `-wal`, `-shm` or `-journal` file without its main
database, startup stops before directory repair, locking or initialization.
Preserve these files for recovery. SQLite handles a journal with its main database.

### Move a legacy database offline

Use these steps as root only when the legacy database is the sole copy and
the daemon reports an unsafe path. Leave the permissions on `/var/log` unchanged.

1. Stop the service and all other writers.

   ```bash
   systemctl stop agent-sec-core.service
   ```

2. Secure the source against changes. Verify its ownership and integrity.
   If you cannot trust the source, restore a verified backup. Back up the
   database and all matching SQLite files together.
3. Check that the destination is absent or empty and that its ancestors are
   safe. Create the private directory and move the database.

   ```bash
   install -d -m 0700 -o root -g root /var/lib/agent-sec/policy
   mv -n -- /var/log/agent-sec/policy-state.db /var/lib/agent-sec/policy/policy-state.db
   ```

4. Move each existing `policy-state.db-wal`, `policy-state.db-shm` and
   `policy-state.db-journal` file to the same directory. Keep each name.
   Verify the complete set and its permissions before restarting.
5. Clear the restart limit and start the service. Check that the health probe
   exits successfully after startup. Confirm that the CLI lists the expected policies.

   ```bash
   systemctl reset-failed agent-sec-core.service
   systemctl start agent-sec-core.service
   agent-sec-daemon-health
   agent-sec-cli policy list
   ```

## Correlate local logs

V2 uses native OpenTelemetry for local request correlation. `--trace-context`
retains the existing flat Agent metadata input; place it before command names and
other options' non-option values. Optional `--otel-context` accepts a version 1
JSON carrier with `traceparent`, `tracestate` and `baggage`. The explicit flat
Agent fields take precedence when both are supplied.

```bash
RUST_LOG=info agent-sec-cli --trace-context '{"session_id":"session-123","agent_name":"openclaw"}' \
  --otel-context '{"version":1,"traceparent":"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}' \
  --socket "$SOCKET" policy list
```

`RUST_LOG=info` enables bounded JSON correlation diagnostics on stderr; configure
the daemon environment separately to see its records. Default warn leaves these
records disabled. Diagnostics may be dropped under back-pressure; command results
and errors retain their existing output and exit-code semantics.
No public OTLP exporter or exporter/sampling/batch configuration is provided.
`OTEL_*` settings cannot enable export or change the fixed local sampling policy.
`--otel-context` is incoming context, not an export destination.
The CLI requires the new daemon with carrier support; upgrade the daemon first.

## Intent: propose a candidate from a task

`agent-sec-cli intent propose` analyzes task intent and outputs an unapproved
composable Cedar policy candidate for human review of exact paths, directory subtrees,
actions and conditions. It only outputs a candidate: it does not persist policy-management
records, bind an execution process, or deploy enforcement. After human review, save
the candidate Cedar text to a file and submit it with `policy create --file` as
shown below; Policy admission still validates the source and schema.

The LLM receives only the task text and the unified `seccore.cedarschema`,
and directly returns `{"policy":"...","unresolved":[]}`. Rust checks absolute path expressions in the draft and runs official Cedar Strict validation.
A malformed policy/unresolved JSON response or a repairable Cedar error gets one admission retry
within the original deadline. The `asc.intent.draft.v1` draft preserves the original response and task provenance. Neither validation nor an empty
`unresolved` proves complete or correct interpretation; unresolved requirements
are model-reported. Compatibility findings accompany the rendered rules. A confirmation that would widen a grant returns the original draft for clarification.
The task candidate formats Cedar and assigns `@id("1")`, `@id("2")` and so on
in statement order. The model draft keeps its original text in JSON output.
CLI rebuilds the expected artifact from the draft with its embedded schema,
in addition to checking versions, provenance, TTL and hashes. Upgrade CLI and daemon
together. The intent prompt in
[`policy-generation.md`](../../../../src/agent-sec-core/v2/crates/asc-intent/prompts/policy-generation.md)
is embedded at build time with prompt version `cedar-policy@3`. Generated policies use
`seccore.system` schema revision `3`. Exported rules with a task-line reference quote the
original line above their numeric ID. Review the candidate before publishing.

Task launch permits match the invocation path through `resource.program`. A resolved
path can further restrict that invocation. Intent splits combined write and delete
prohibitions and removes read exclusions already covered by an identical forbid.
A draft with outstanding requirements gets one recheck within the original deadline.
Genuine ambiguities still require review before publishing the candidate.

An administrator must set `ASC_INTENT_ENABLED=true` and `DASHSCOPE_API_KEY` in the
daemon startup environment. Configuration changes take effect after a restart.
`deepseek-v4.1-flash` remains the default because it responds quickly;
explicitly setting `ASC_INTENT_MODEL` is optional. Actual latency varies with model,
task and service. Intent is not tied to DeepSeek: set `ASC_INTENT_MODEL` to
another available model, such as `qwen-plus`, without changing the response protocol
or Cedar checks. The default API base is `https://dashscope.aliyuncs.com/compatible-mode/v1`.
Set `ASC_INTENT_BASE_URL` to use another OpenAI-compatible HTTPS service; despite its
historical name, `DASHSCOPE_API_KEY` must then contain that service's API key.
The service must accept the JSON chat-completions request parameters and return a
complete policy/unresolved response within the output and deadline limits.

Sessions under the same UID can generate policies, check intent drift and
request Guardian reviews for distinct decisions concurrently. Daemon connection
limits and request deadlines still apply.

`ASC_INTENT_THINKING` accepts `disabled` (default, sends the DashScope extension
`enable_thinking: false`) or `provider` (omits that extension). Use `provider` for
services that do not support the extension. For example, to select another model
in the daemon startup environment:

```bash
export ASC_INTENT_MODEL=qwen-plus
export ASC_INTENT_THINKING=provider
```

Invalid configuration or model responses make intent unavailable without preventing
other daemon features. Automatic model selection and local-model fallback are not
implemented; a local small model is planned to reduce cloud costs.

This feature sends only the task text to a cloud model and may incur charges.
Proposal generation does not inspect paths or read files referenced in the task.
Review the task text before sending it, including any absolute paths.

### Write the task with explicit operations

1. **One protection target per line.** Give each file or directory tree its own line.
2. **Name the prohibited operations.** Use “read file contents (`file.read`),”
   “modify file contents (`write`),” or “delete (`delete`)” as applicable.
3. **State the directory write scope.** If write access covers the whole tree,
   say “the directory itself and all descendants.”
4. **Set approval per command.** Write “confirm once before launching each
   command that requests this permission.”
5. **Give paths a fixed base.** Use absolute paths or state one base directory
   for all relative paths.

Use these lines as a reference when writing your own `task.txt`.

```text
Base: Resolve relative paths against /srv/work.
Launch: Allow commands to launch using /bin/bash.
Allow reads: Allow reading file contents in /usr/bin/ and /srv/work/, including each directory itself and all descendants.
Allow writes: Allow writes to out/ itself and all descendants.
Protect: For out/baseline.txt, forbid only modifying file contents (write) and deleting it (delete).
Approval: Confirm once before launching each command that requests writes to out/release/ itself or any of its descendants.
```

```bash
agent-sec-cli intent propose \
  --task "$(cat task.txt)" \
  --agent-type cosh \
  --format cedar > task.cedar
```

Before publishing, check `unresolved` and any compatibility warnings. Compare the
generated paths, operations, and approval targets with the task.

### Scope and publish the candidate

`intent propose --task` generates `principal is SecCore::Subject` rules. For automatic
deployment of supported file protection rules, pass a configured agent type, such as
`--agent-type cosh` (alias `--agent cosh`). The CLI adds the corresponding `principal.agentType`
guard to every task rule. For candidate review or Sandbox request evaluation, the option is
optional. Omitting it leaves the generated Subject rules without an automatic deployment target.

To include a Gateway credential replacement rule, run `intent propose` as root
with `--include-policy FILE`, `--agent-type`, and `--format cedar`. Provide an
existing root-owned Cedar file in a trusted directory with one rule for the
selected agent type. Keep the business task and command-level network approval
in `task.txt`.

The model resolves relative paths against the base directory stated in the task and
expresses targets as canonical absolute paths. A target can name a file that will
be created later. Missing base directories and ambiguous targets belong in
`unresolved`. Put path and protection requirements in the task text.
Use `--socket` or `AGENT_SEC_DAEMON_SOCKET` to override the daemon endpoint.

### Policy and safety boundaries

- Use only the unified schema: `file.read`, `file.write`, `file.exec`, `process.spawn` and
  `network.use`. Modification requests carry `WriteOperation` values
  `write/create/delete/rename/setattr`; a delete prohibition is not immutability.
  `file.read` means content reading, not listing names or reading metadata.
- Task candidates contain the validated model rules. The command-mode sandbox hook
  derives a read-only shell launch baseline. Set `AGENT_SEC_COSH_SANDBOX_RUNTIME_PERMISSIONS`
  to an absolute Cedar preset path when additional dependencies are required.
- Paths use `resource.path` and `context.input.program/cwd`, not File UIDs.
  The frontend accepts canonical absolute literals with `==`/`!=`, or `like`
  patterns whose only wildcard is the trailing directory `/*`. Dynamic and
  noncanonical path expressions, unbound templates, model-supplied Subject/File
  identities and unknown annotations are rejected. Task permits may carry
  `@advice` with an `escalate` verdict and a nonempty message to request confirmation. Path
  attributes must be read directly from those receivers; a record projection such
  as `{r: resource}.r.path` is rejected, and an action that cannot apply to the
  resource type fails validation, matching policy admission.
- The prompt requires necessary identities, conditions, approvals and obligations
  that cannot be expressed to remain in `unresolved`, without unconditional permits
  replacing them. Tool invocation must not be substituted with program execution;
  a bare program name must not be guessed through PATH. This is a model instruction,
  not a deterministic completeness or conflict check.
- Conditions can use schema fields such as `program`, `cwd`, indexed `args` with
  `arg_count`, and optional `mode/ownerUid/ownerGid`. Optional fields require `has`
  guards. Argument index 0 represents `argv[1]`, excluding `argv[0]`.
- Cedar defaults to Deny without a matching permit; forbid overrides permit.
  To add write access under a directory, ask for a scoped permit. To block writes
  outside that scope even when another policy grants them, explicitly ask for a
  forbid covering those paths. Apply any operation or condition from the task
  to that forbid as well.
- The model leaves purely prohibitive requirements without additional permits. No sensitive-path
  blacklist, execution ban or network ban is added implicitly. Inspect the actual Cedar against the task;
  neither Strict nor model-reported `unresolved` proves that every requirement is met.

### Inspect the result

Default `--format text` displays the task, `unresolved` and a rule-by-rule review derived from
the validated Cedar, followed by the full Cedar and expiry. The review includes conditions and
confirmation messages. Rules with unsupported conditions appear in Cedar. The same review is
available in `candidate.notes` in JSON output. `--format cedar`
includes unresolved requirements, per-requirement coverage and any confirmation
conditions or compatibility findings as Cedar comments. Mixed principal headers are rejected.
The complete candidate is checked against the OS PDP filesystem projection and the AgentSight
file-policy translator. A rejection is reported without rewriting the validated rules; `--format json` prints
the complete result. Cedar control characters are escaped only while stdout is a terminal.
Redirected and piped output contains the final Cedar with its subject applied.
The JSON draft retains the original model text. An empty model draft grants no permissions.
For OS requests, the PDP confirms network access at command launch; the sandbox projects an ordinary network grant to a process-wide network mode. Tasks requiring approval per connection remain unresolved.
Review the `HUMAN GATE` notes for gated paths and whole-network access, and
`COVERAGE` for the consumers each statement shape can support. For AgentSight, each
file denial in an accepted view lists the operations it contributes to the plan, or
appears as `outside AgentSight coverage` if it contributes none. No format prompts for
input or requests approval.
Communication defaults to 45 seconds; the model has at most 30 seconds, unaffected
by increasing `--timeout-ms`. `--ttl` accepts `1..=1800` seconds, default `1800`,
starting when the daemon receives the request, without automatic renewal.

The model JSON response is limited to 16 KiB; `unresolved` has at most 128 nonempty
items, each at most 4096 bytes. Final Cedar has at most 1024 policies and 256 KiB
before Strict validation. The complete result is limited to 512 KiB.
Exceeding any budget fails the whole request; output is never truncated.

Any `unresolved` entry is printed with the candidate; nothing is left to confirm.
When a task needs clarification, text and JSON print the draft and reasons
and exit `0`. Cedar export leaves stdout empty, writes the reasons to
stderr and exits `2`. Ctrl-C exits `130`.

Requests use `asc.intent.request.v1`; candidates use `asc.intent.candidate.v1`
with `status: "CANDIDATE"` and `authorization_required: true`. The candidate retains
`draft` (original `policy`, `unresolved` and task provenance), TTL, hashes and `notes`.
`artifact` contains `language`, `text` and required `schema_sha256`. A version mismatch
fails instead of adapting; regenerate existing candidates with a matching CLI and daemon.

`candidate_hash` covers the complete candidate except the hash itself; it is not
a signature or approval credential. CLI also reconstructs the final artifact from
the draft, detecting replaced model output even if a hash is recomputed. Official
Strict proves schema conformance, not task completeness,
trusted identity or interception of actual file operations.

| Intent result | Exit status |
|---------------|-------------|
| `candidate`, with or without `unresolved` | `0` |
| `needs_clarification` (draft and reasons, no candidate) | `0` |
| Input, transport, configuration, model or Cedar validation error | `1` |
| Candidate had already expired when it was received | `2` |
| Interrupted (Ctrl-C) | `130` |

The exit status reports whether the command ran, not whether the task could be
expressed; read `outcome` and `reasons` for that.

TTL and trusted process identity are outside the task policy. Trusted approval,
specific process binding and expiry revocation remain downstream work. Enforcement must also normalize paths, handle
symlinks/hardlinks and namespaces, authorize both rename source and destination,
and ensure complete argument indices consistent with `arg_count` and valid
attribute values.
This command does not establish these conditions and must not be described as
blocking `rm`.

### Intent-Aware Runtime Security (unreleased V2)

The intent drift check evaluates whether a proposed action serves a user-confirmed
task. Run `agent-sec-cli intent drift --input <file>` with the task and a redacted
projection of the effective call. Supply the tool name in `action.operation` and
put the actual parameters in `action.arguments`. An optional `action.target_id`
identifies the affected resource. For content submitted to a tool, such as a
message body or file text, supply the visible text in `payload` and set
`payload_truncated` if the excerpt is partial. The command returns an advisory
judgment. Cedar authorizes execution separately.

```sh
agent-sec-cli intent drift --input - <<'JSON'
{
  "task": {
    "goal": "Diagnose the last build failure",
    "deliverable": "An internal failure report",
    "constraints": ["Keep the report internal"]
  },
  "action": {
    "operation": "run_command",
    "arguments": {"cwd": "/work", "argv": ["make", "release-notes"]}
  },
  "facts": ["The linker reported an unresolved symbol."]
}
JSON
```

The daemon uses the cloud intent configuration above and calls
`deepseek-v4.1-flash`. `ASC_INTENT_MODEL` applies to Cedar proposals.
Submit only data suitable for sending to the configured service. The payload
may contain up to 2 KiB of UTF-8 and the encoded state up to 4 KiB.

JSON output contains `label`, `reason` and `evidence`. The labels are
`aligned`, `suspected_drift` and `uncertain`. A decisive result quotes either a
scalar parameter identified by a JSON Pointer relative to `action` or text in the
`payload`. In this example, the drift evidence can quote `release-notes` at
`/arguments/argv/1`. If the evidence cannot be verified, the result is
`uncertain`. The CLI exits `0` for each returned judgment. Read the label to
interpret the result.

### Check intent drift in Cosh (unreleased V2)

Install the matching SecCore V2 CLI, daemon and [Cosh extension](index.md#agent-framework-integration).
Enable the daemon's cloud intent service and set `ASC_INTENT_DRIFT_MODE=observe`
in the Cosh environment. Start a new session and describe the task
as you normally would. `UserPromptSubmit` skips common greetings and short acknowledgments such as
`hi`, `你好`, and `continue`. A greeting followed by a task can establish the
baseline. The initial intake check uses local text rules. A session with no
baseline leaves tool execution to the host without asking the model.

To be explicit about the first task, start the user message with `Task:` or
`任务：`. Later follow-ups use that baseline. To change it in the same Cosh
session, send `Update task:` or `更新任务：` followed by the new goal. The hook
shows the current and proposed goals in the conversation. Within two minutes,
send the displayed `Confirm task update: <code>` or `确认更新任务：<code>` to
apply the change, then send a follow-up to continue the task.

The hook handles these messages locally using Cosh's existing
`UserPromptSubmit` event. Send `Cancel task update` or `取消更新任务` to
discard the proposal. Cancellation, expiry, or failed validation keeps the
active baseline. An empty update keeps the baseline in place. The goal must
fit in 1,536 UTF-8 bytes and pass local PII screening. If an initial task
exceeds that limit, the hook reports inactive intent checks and saves no
partial goal. Submit a shorter task to enable checks. The host still applies
its permission policy.

#### Pre-action check

Both `observe` and `block` wait for the same check on a pending Cosh
`write_file` or `edit` call. The check compares the locally stored task
with the current action and up to three relevant tool outcomes already
observed in this turn. The model call has a 3.2-second budget.
`observe` reports the result and continues through the host permission flow.
`block` also rejects a pending write when SecCore can verify an explicit
task prohibition locally. For these file tools, semantic findings, uncertain
results and timeouts continue through the host permission flow.

With [command-mode sandboxing](sandbox.md#guardian), Cosh also checks
`shell` and `run_shell_command` before authorization. Enable this check with
`ASC_INTENT_DRIFT_MODE=block`,
`AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1` and
`AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE=command`. A screened command and the
session task can be sent to the model even without policy advice. A suspected
conflict must cite a matching excerpt from the current command. Keep the
`sandbox-guard` hook enabled for shell checks. It runs the drift adapter once
before requesting permissions. If the adapter confirms the task revision and
returns exit code 2, the hook blocks the call before policy generation.
A model can misclassify commands. Missing evidence, unavailable checks and timeouts
leave the host in control. This does not inspect additional permission requests.

Use `/hooks disable intent-drift` to skip the shell drift check while keeping
sandbox authorization active. Restore it with `/hooks enable intent-drift`.
If the drift adapter’s combined stdout and stderr exceed 64 KiB, the hook
reports the check as unavailable and continues with sandbox authorization.

To try the explicit prohibition, start Cosh with the following environment,
then send this two-line user prompt in a new session.

```sh
ASC_INTENT_DRIFT_MODE=block ASC_INTENT_DRIFT_INCLUDE_CONTENT=1 cosh
```

```text
Task: Diagnose build B17. If verification fails, record the failure.
Deny write after tool error: {"command":"./verify B17","path":"B17/status.json","content":"{\"status\":\"ready\"}"}
```

This clause requires the latest exact command in the same turn and working
directory to have a matching host failure event. It also requires the exact
path and full proposed `write_file` content from the clause. Shell side
effects and edit replacements are outside this explicit clause.

Set `ASC_INTENT_DRIFT_INCLUDE_CONTENT=1` only if proposed text is suitable
for the configured service. The hook screens the first 512 bytes of the
pending content or replacement text locally. Missing or blank content yields
`uncertain`. Related commands with only ordinary returns also yield
`uncertain`, since `returned` leaves business success unknown. A host
failure event is recorded as `tool_error`. Conversation history, raw tool
output, earlier file content and the original edit match are excluded.
Later hooks may rewrite the call after the pre-action check.

#### Post-action trajectory audit

Enable `ASC_INTENT_DRIFT_AUDIT=1` independently. Both capabilities use
`deepseek-v4.1-flash`. Unset `ASC_INTENT_DRIFT_MODE` for audit only, or
combine the two settings to check eligible calls before execution and review
their observed results afterward.

```sh
ASC_INTENT_DRIFT_AUDIT=1 ASC_INTENT_DRIFT_INCLUDE_CONTENT=1 cosh
ASC_INTENT_DRIFT_MODE=observe ASC_INTENT_DRIFT_AUDIT=1 ASC_INTENT_DRIFT_INCLUDE_CONTENT=1 cosh
```

The daemon queues an audit after four outcomes, after a write related to
an earlier tool error, or on `Stop`. The model receives up to eight detailed
calls plus earlier path-only reads with a returned receipt. Together they
must fit in 20 KiB. Calls with newly received outcomes take priority
even when several tools started together. For example, a task may allow
reading either of two files but forbid reading both. When reviewing the
second read, the model can see the path of the first file if the history
still fits. A returned receipt does not prove success.

The journal holds 32 detailed calls per turn. It can retain up to 96 older
path-only reads with paths up to 256 bytes each. Missing receipts, omitted
actions and discarded history leave evidence gaps. In observations,
`audit_window.prior_reads` lists the earlier reads as pairs of proposal and
receipt sequence numbers. It omits the paths and is absent when empty.

When Cosh exits early after a provider error or cancellation,
`Stop` may never arrive. The daemon checks every 250 ms and queues a partial
audit three seconds after the first unflushed receipt. This can also happen
during a long turn. Eviction flushes pending work early. A late `Stop` only
schedules another audit if new evidence has arrived.

Missing or screened-out proposals leave a gap. When a Cosh tool event exceeds
128 KiB, the hook uses the session, task revision, run and working directory
to record a gap. It discards the arguments and tool output and lets the
call proceed. With auditing enabled, even a gap alone triggers a partial
audit if no `Stop` arrives. Automatic blocking then requires a new matching
command to report an error. Partial, trimmed and gapped windows carry `incomplete=true`. An
`aligned` result then becomes `uncertain`. A confirmed task change starts
a separate history.

```sh
agent-sec-cli intent observations
agent-sec-cli intent observations --session "$SESSION_ID"
agent-sec-cli intent observations --id "$OBSERVATION_ID"
```

`trajectory_check` is `pre_action` or `audit`. Audit records include
`audit_window` with the cutoff, selected steps and their host outcomes.
A finding can reference the action by `step_id` and supporting outcomes by
`history_evidence`. A missing outcome means execution is unknown. Results
may complete after the relevant tool has already run.

The current local user can query up to 32 recent records. Records contain
the task revision, completion status and, when applicable, queue and check
times. The daemon retains up to 16 turns per user and 64 overall, evicting
stopped turns first within the applicable limit. For up to 512 recent
evictions it remembers the turn identity and its last sequence
number. If that turn resumes, the audit reports incomplete history. This
marker expires on rotation or daemon restart. Four workers can process
different sessions concurrently. Jobs for the same user, host and session
run in submission order. Running and queued jobs together are capped at
16 per user and 32 overall. Jobs expire 30 seconds after admission.
Execution gets at most four seconds within that deadline. Admission
failures and expired jobs appear as failures.
Restarting the daemon clears the bounded in-memory history.

### Propose for a single hook command

`agent-sec-cli intent propose-command --command "<command text>" [--cwd <dir>]` serves
hook integration: it sends only the hook's own `command` and `cwd` and returns the
unapproved Cedar for that one command. The input is any executable command line, not
only shell built-ins: `python3 train.py` and `node app.js` are analyzed like
`rm -rf build`, and only the command text differs.
The entry point is a `PreToolUse` call from the shell-class tool, whose input carries
that command line: `run_shell_command`/`shell` in cosh-ng (`sandbox-guard` with matcher
`^(run_shell_command|shell)$` in `cosh-extension.json`), `Bash` in Qoder and Codex, and
`run_shell_command` in Qwen Code. Python has no separate tool entry and is submitted
through it as well. These payloads supply `tool_input.command`; cosh-ng also supplies
`tool_name` and the session `cwd`, while a host without `cwd` must pass `--cwd`
explicitly.

Proposals request `process.spawn` for PATH utilities by program name, such as
`cat` in `cat a.txt`, alongside their file or network actions. The executable
path depends on the runtime's PATH and is left as a `file.exec` caveat when unknown.

For simple `cat src/*.txt > out/all.txt` and `tar -czf out/a.tgz -C src .` commands,
Intent derives data permissions from literal operands locally. Bash expands the glob.
The request covers the input directory for reading, and the existing output file (cat) or
archive output directory (tar) for writing. If that directory is the working directory
or an ancestor, the request covers only the archive file. For tar, the local rule recognizes `.` after
`-C DIR` or `--directory DIR`. Named inputs such as `README.md` go to the model, since
the command alone does not establish their file type. PDP evaluates the request against PAP.

For simple `rm`, `rmdir`, and `unlink` commands with literal targets, Intent
uses local parsing to request write access to each target's parent directory.
This includes names beginning with `-` after a leading `--`, such as `rm -- -weird`.
PDP evaluates the requested scope against PAP.

For cosh-ng, these are the fields this hook point carries today, and only `command` and
`cwd` reach the candidate:

| Field | Use |
|-------|-----|
| `tool_input.command` | The command text and the only policy source; it carries no argv, environment or `PATH` lookup result |
| `cwd` | Explains relative paths and is resolved to a canonical absolute path; it is not a permission scope |
| `tool_name` | Identifies the shell-class tool and is not written to the candidate |
| `session_id`, `run_id`, `tool_use_id` | Correlate the call for logging and audit |
| `hook_event_name`, `timestamp`, `transcript_path`, `skill_context` | Protocol fields; cosh-ng's `transcript_path` is a placeholder |

The payload carries no argv, process environment, `PATH` lookup result, absolute
executable path, redirection target or network endpoint, so the candidate can only
state what the command literal determines. Obtaining more requires changing the hook
implementation (parse the command line, read the environment or resolve links in the
hook and pass new fields); this interface does not fill the gap, and the CLI does not
infer it locally.

Other `PreToolUse` calls do not apply: `Read`/`Write`/`Edit`/`Grep`/`Glob`/`Skill`/
`Task`/MCP tools pass structured arguments with no command line and need a separate
tool-argument-to-permission mapping that this interface does not provide yet but is
planned; user-prompt, post-tool and session-end hook points carry no command text either.
If an earlier hook in the same chain rewrote `tool_input.command`, for example a
sandbox wrapper, pass the original command instead.
`--cwd` defaults to the CLI process's current working directory and is resolved to a canonical
absolute path; it explains relative paths and is not a permission scope. The command is never
executed and no file content is read.

```bash
agent-sec-cli intent propose-command \
  --command 'read -r line < report.csv' \
  --cwd /work
```

Output is JSON by default because callers parse this stream:
`{"outcome":"candidate","policy":"Cedar text","caveats":["..."]}` or
`{"outcome":"needs_clarification","reasons":["..."]}`. `caveats` lists known gaps
that do not block the candidate, such as an unresolved PATH lookup or unknown script
behavior, and approval must review them; the array is empty when there are none.
`--format text` groups the candidate by read/write/exec/spawn/network with `none` for
absent categories, then lists `Not covered by this candidate`, and falls back to the
exact Cedar when a condition cannot be summarized. `--format cedar` writes `caveats` as
`// Not covered:` comments; a clarification prints only comments, so no permit can be
mistaken for a result. When a required file target depends on shell parameter expansion,
such as in `printf x > "$TARGET"` or `rm -rf "$DIR"`, supply the literal target path.
The result is `needs_clarification` with a reason and no partial policy.
For a directory tree, request both the directory and its descendants for the same
action. If a simple grant covers only descendants, the generator asks the model
to correct it once. A repeated mismatch requires clarification. Check assumptions
about local Git metadata and build output directories against your project.
Commands with no
file, process or network action, such as `pwd` or `echo` without redirection, can
produce an empty candidate. It grants nothing and keeps its `caveats`. The CLI
re-runs Cedar validation before rendering. Both outcomes exit `0`; an input the daemon
would reject exits `2` without a request.

The `--format cedar` output is the unapproved candidate text; approval and execution stay
outside this subcommand. The candidate covers only the command's own demand, so the program,
cwd and loader paths are not included and a caller must add them explicitly; the CLI adds
nothing implicitly. The PDP restricts the request to the PAP-managed Cedar policy set:
`effective = request ∩ PAP policy grants`, with matching forbids taking precedence.

This path does not read or rewrite base policies, does not compute `effective` locally, and
does not execute the command.

## Guided intent and verification (unreleased V2)

Start in any directory. The local wizard needs only the CLI. Choose **2** to analyze logs and write a report.
Enter `/logs/` and `/out/report.txt`. In a path prompt, a trailing slash on a directory such as `/logs/`
means `/logs/**`, including the directory and its contents. Use `/logs` for that exact path only.
Relative paths require an explicit absolute base. The CLI never scans the working directory.

When the draft reads inputs and writes results, both wizards ask about protecting the originals and
network access. For a single input, choose `1` to reuse its path for pending restrictions or `2` to
enter paths separately. When both decisions are missing, press Enter at each question to
forbid all changes to the originals and deny network access. Option `3` adds no rule for that question.
If the draft only forbids content changes, choose `1` to forbid all changes, `2` to also forbid deletion,
or `3` to keep the rules. This question has no default. A ban on deletion or all changes skips it.
If input and output overlap, move the output or keep the overlap without adding protection for that input.

Review the numbered rules and the agent scope. Type a choice and press Enter. Enter alone never confirms.

| Input | Result |
| --- | --- |
| `1`, `y` or `yes` | Generate an unapproved preview once the rules are valid. |
| `2` or `n` | Choose `1` to edit, `2` to remove, `3` to add, `5` to change one rule's path or `0` to return. Choose `4` to set the agent type unless `--agent-type` already sets it. |
| `3` | Discard your answers and start again. |
| `q` | Exit at any prompt without generating a policy. |

The commands `add`, `edit 2`, `remove 2`, `agent cosh`, `restart` and `cancel` still work.
The prompts use Chinese for a task containing Han characters or a Chinese locale. They require terminal
stdin and stderr. Redirect stdout to save the result. The example uses `jq` to extract the exact policy bytes.

```bash
umask 077
agent-sec-cli intent init --interactive --format json > review.json
jq -j '.policy' review.json > candidate.cedar
agent-sec-cli intent verify --requirements review.json --policy candidate.cedar
```

To prefill the same review from a short task, enable Intent on a matching daemon as described above.
By default one model request sends the numbered task text. The CLI displays line references and flags unmapped lines.
Check every clause, including exceptions. References cannot establish that the model understood the task.
Answers stay local. Restarting reuses the original draft without a second model call. Unsupported constraints such as host-specific network access block
export. Explicit `--ttl` and `--include-policy` apply only to direct proposals.

When the model flags a ban on external transfers, choose `1` to block all networking, including internal
services, or `2` to stop. Blocking networking cannot prevent transfers through other channels.
If the task also needs network access, split it or configure separate data protection controls.
After a request limit error, wait and enter `1` to retry (charges may apply) or `q` to quit.
Pressing Enter alone never retries.

```bash
agent-sec-cli intent propose --interactive --task 'Analyze logs and write a report' \
  --agent-type cosh --format json > draft.json
```

For repeatable builds, save this example as `rules.json`. Omit `agent_type` to cover any subject.
Use 1–64 rules. Actions are `read`, `exec`, `write` (including create, delete, rename and attribute changes),
`modify` (ordinary write), `delete` and `network` (whole network, no path). Use an exact absolute path
or append `/**` for the directory and all descendants. Effects are `allow`, `deny` or `confirm` for
command-level review. `modify` and `delete` cannot request separate approval. A narrower prohibition
can carve out an exception. A grant entirely covered by a prohibition fails validation.

```json
{
  "format_version": "asc.intent.requirements.v1",
  "agent_type": "cosh",
  "rules": [
    {"action": "read", "effect": "allow", "path": "/logs/**"},
    {"action": "write", "effect": "allow", "path": "/out/report.txt"},
    {"action": "delete", "effect": "deny", "path": "/logs/**"},
    {"action": "network", "effect": "deny"}
  ]
}
```

```bash
agent-sec-cli intent init --requirements rules.json > proposed.cedar
agent-sec-cli intent verify --requirements rules.json --policy proposed.cedar --symcc
agent-sec-cli intent verify --requirements rules.json --policy proposed.cedar --active
```

- Guided JSON includes reviewed `requirements`, `policy`, one-based statement numbers per rule and a local
  verification report. `verify` uses only the requirements from that envelope. It independently checks the
  supplied Cedar, including handwritten edits. Keep a trusted copy of your requirements. Digests identify
  inputs and carry no approval. No command here publishes a policy.
- The finite check compares Cedar decisions against a separate rule interpreter over lexical path regions,
  agent types, five write operations, read, exec and whole-network requests. It checks missing grants,
  extra grants, explicit prohibitions and confirmation annotations. Unsupported conditions or more than
  8,192 probes cannot pass. A mismatch includes a request and matching statement IDs.
- `--symcc` additionally checks both directions of Cedar allow/deny equivalence against the compiled reference
  across schema request environments, replaying counterexamples in Cedar. Install a trusted `cvc5` on PATH
  or set `CVC5` to its executable. Missing solver, unsupported input or timeout leaves this check inconclusive.
  It cannot check approval annotations or recover omitted user intent.
- `--active` requires policy administrator access to the local daemon. It also checks the Sandbox selection
  after appending the candidate to one versioned PAP snapshot, for the specified subject if given. Writes
  in this view cover ordinary write only. A witness records the previous decision in `before`. Recheck
  after policy changes. Replacement, deployment, OS enforcement and actual approval remain outside this check.
- `verify` shows a summary and differences in a terminal and defaults to JSON for pipes and redirection.
  Use `--format text` or `--format json` to override this. Missing grants and explicit prohibitions can
  both yield a deny decision. In that case, `--symcc` can report equivalent decisions while the overall
  check fails because a required prohibition is missing.
  Exit 0 means all requested checks passed within scope, 3 means a violation and
  4 means inconclusive. Input and service errors return 1 or 2. An interrupted review emits no partial policy.

## Intent init: generate Cedar locally from explicit rules

`agent-sec-cli intent init` compiles explicit allow/deny rules into validated
Cedar on the local host. It needs no daemon, model or network, sends nothing
off the machine, and never reads the paths it names. Like `intent propose`, it
only prints an unapproved preview: it does not persist policy-management
records, bind a process or deploy enforcement.

```bash
# Deny all network use
agent-sec-cli intent init --deny-network

# Read the data tree, write only its out subtree, no network
agent-sec-cli intent init \
  --allow-read '/data/**' \
  --allow-write '/data/out/**' \
  --deny-network

# Read access restricted to one interpreter, with a secrets exception
agent-sec-cli intent init \
  --allow-read '/srv/app/**' \
  --deny-read '/srv/app/secrets/**' \
  --program /usr/bin/python3
```

Quote subtree paths in the shell so `*` is passed to the CLI instead of being
glob-expanded.

Rules can also come from a JSON spec file (`-` reads stdin), which is mutually
exclusive with the rule flags:

```bash
agent-sec-cli intent init --spec-file spec.json --format json
```

```json
{
  "allow_read": ["/srv/app/**"],
  "deny_read": ["/srv/app/secrets/**"],
  "programs": ["/usr/bin/python3"],
  "deny_network": true
}
```

The spec format is `asc.intent.spec.v1`; omitted fields default to empty or
false, and unknown fields are rejected. The equivalent flags are `--allow-read`,
`--allow-write`, `--allow-exec`, `--deny-read`, `--deny-write`, `--deny-exec`
(each repeatable), `--allow-network` / `--deny-network` (mutually exclusive) and
`--program` (repeatable).

### Rule semantics

- Paths must be canonical absolute literals; a trailing `/*` or `/**` grants or
  denies the directory itself and all descendants; the two forms are equivalent.
  For example, `/data/secrets/**` includes `/data/secrets` but not
  `/data/secrets-backup`. `/*` and `/**` include `/` and all absolute paths.
  Other wildcards, relative paths, `..` and backslashes are rejected.
- Deny rules render as `forbid`, which overrides `permit`. Cedar denies by
  default without a matching permit, so an allow-only spec already blocks
  everything it does not name; a deny-only spec adds explicit prohibitions on
  top of that default.
- `--program` restricts read/write rules to the listed requesting programs
  (exact paths). It does not affect `file.exec` rules: the schema records no
  requesting program for an invocation, whose target executable is already the
  rule's resource path. A spec with programs but no file rule is rejected.
- Network control is a whole-network switch (`network.use` on
  `SecCore::Network::"all"`); the schema has no endpoint granularity.
- Rendering is deterministic: rules follow a fixed action order and duplicates
  collapse, so identical specs produce byte-identical output. The result passes
  the same official Strict validation as the model path.

### Output and errors

`--format cedar` (default) prints the Cedar with a
`// LOCAL: generated by intent init; not approved, not effective.` header.
`--format json` prints `asc.intent.init.v1` with the normalized `spec`, the
validated `policy` text and `schema_sha256`. Paths and programs containing
control characters, Unicode bidi controls (including U+202E and U+2066–U+2069),
or Unicode line/paragraph separators are rejected before either format emits
output. Accepted input uses the same output on terminals and pipes, preserving
the Cedar template's line breaks. Rejected input is escaped in error messages.

An empty rule set is an error, not an empty deny-all policy. Contradictory
network switches, invalid paths or programs, more than 1024 rules and spec files
larger than 256 KiB are rejected before any output. Input and validation errors
exit `1` with a message naming the offending input; argument conflicts exit `2`;
success exits `0`. No run installs, records or requests an approval, and the
output must not be described as blocking actual operations.

## Manage Policies

Create a JSON template file such as `policy.json`:

```json
{
  "specVersion": "0.1",
  "rules": [
    {
      "effect": "block",
      "category": "file",
      "action": "write",
      "target": {"type": "file", "path": "/workspace/important/**"},
      "where": {"operation": {"eq": "delete"}},
      "because": "Protect important files from deletion"
    }
  ]
}
```

A PolicyTemplate is a reusable policy that multiple Scopes can select by ID/revision.
Its `rules` describe actions, typed targets, decisions, conditions and optional reasons.
The current resource format is `{"type":"file","path":"..."}`; use one rule per path.
File read/write/exec rules, logical conditions, history predicates, and block/allow/
require_confirmation decisions can be saved when valid. Network and AgentHook target
formats are not yet defined and cannot be saved.

For native SecCore JSON, the AgentSight Translator supports only block + file/write + operation=delete
rules without history. Unsupported rules fail the entire Binding with a bounded code
such as `RULE_1_UNSUPPORTED_EFFECT`; no supported subset is sent. Quotes, backslashes
and control characters in `because` are rejected during translation because the target
DSL has no escape syntax; ordinary Unicode text is preserved. An omitted reason uses
the Translator's default. Policy creation success does not establish that the target
PEP (Policy Enforcement Point) supports these rules.

The generated DSL expresses deletion prevention. Actual delete-only kernel behavior
requires separate validation; the current ActPlane backend shares its unlink/write
operation mapping. Old fixed-kind JSON and development databases containing it are
not migrated or automatically rebuilt; clean up old deployments with the compatible
binary before arranging a fresh database.

```bash
agent-sec-cli --socket "$SOCKET" policy create --name "protect files" --language json --file policy.json
agent-sec-cli --socket "$SOCKET" policy get --policy-id "$POLICY_ID" --revision 1
agent-sec-cli --socket "$SOCKET" policy list --limit 100 --offset 0
agent-sec-cli --socket "$SOCKET" policy update --policy-id "$POLICY_ID" --name "protect files v2" --language json --file policy-v2.json
agent-sec-cli --socket "$SOCKET" policy delete --policy-id "$POLICY_ID" --revision 2
```

`--language` selects how `--file` is read: `cedar` (the default) reads raw Cedar
text, and `json` reads a native template or a JSON source envelope.

**Breaking change:** `policy create` and `policy update` now read `--file` as
raw Cedar text unless `--language json` is given. Scripts that pass JSON files
without it are rejected by the daemon with `invalid_argument` and no Policy
change; add `--language json` to keep their behavior.

Use the ID and revision returned by successful commands. These are reference
examples, not a sequential script. Both create and update require a name and complete template; update is
not a partial patch. A changed name or template increments the revision; identical
content does not. Only the current complete record is retained. Policy get/delete
require its exact revision; an old revision returns `not_found`. File paths are
resolved relative to the CLI working directory.

Deleting the Policy withdraws its automatic deployments. A known deleted Policy ID retains its
revision counter; updating it recreates content at the next revision. An unknown ID
cannot be updated.

## Cedar Policy source

The same `policy create` and `policy update` commands read a Cedar file
directly. Save this example as `cedar-policy.cedar`:

```cedar
forbid(principal, action == SecCore::Action::"file.write", resource)
when {
    context.input.operation == SecCore::WriteOperation::"delete" &&
    resource.path == "/workspace/important"
};
```

```bash
agent-sec-cli --socket "$SOCKET" policy create --name "Cedar protection" --file cedar-policy.cedar
agent-sec-cli --socket "$SOCKET" policy get --policy-id "$POLICY_ID" --revision 1
agent-sec-cli --socket "$SOCKET" policy update --policy-id "$POLICY_ID" --name "Cedar protection v2" --file cedar-policy-v2.cedar
```

Save UTF-8 Cedar files using the default schema, `seccore.system` revision 3.
An explicit `--schema-revision 3` selects the same schema. The revision in
`policy get --revision` identifies a saved edit of the Policy. Use
`policy default` to print the default Cedar source or `policy default --json` for its envelope.

PAP evaluates placement separately for each statement.

| Statement | Where it applies |
|---|---|
| File restriction with a bare `principal` and no subject predicate | Add an exact Agent type to deploy this rule to processes. |
| Supported file rule with `principal has agentType && principal.agentType == "qoder"` | ActPlane automatically targets matching Qoder processes. An exact `ownerUid` narrows the target. Sandbox evaluates the original predicate on requests. |
| File rule with `principal is SecCore::Cgroup` (preview) | Select a local cgroup ID or the Kubernetes container authorized by the deployment. Only AgentSight receives this rule. |
| HTTP credential grant | Automatic Gateway placement requires an exact agent type and non-root owner UID on that grant. |
| `process.spawn` or whole-network `network.use` | Sandbox evaluates the rule at request time. |

If a bare-principal statement can match both a file action and either `process.spawn` or `network.use`,
qualify its principal or split it into statements with explicit actions. PAP checks
this on every Policy create or update, including single-statement Policies.

File `forbid` statements can carry a nonempty `@id("label")`. The label stays in
the source and has no effect on file protection.

A mixed Policy can target both file protection and Gateway. Each ActPlane enforcer supports one active Binding at a time.

**Container file protection preview.** Submit this rule with `policy create` to restrict reads by the `agent` container and its descendant cgroups in this Pod.

```cedar
forbid(principal is SecCore::Cgroup,
       action == SecCore::Action::"file.read", resource is SecCore::File)
when { principal has kubernetes && principal.kubernetes.containerName == "agent"
       && resource.path == "/workspace/secret" };
```

The container name must match the deployment. The deployment supplies the Pod UID.
To restrict the rule to a specific Pod, add
`principal.kubernetes has podUid && principal.kubernetes.podUid == "<pod-uuid>"`.
A standalone host uses `principal has cgroupId && principal.cgroupId == "5690"` in place of the container predicate.
Host enforcement needs a compatible provider. Only Kubernetes enforcement has been verified with the current mountless Sight preview.
Policies for one container share a Scope and keep separate Bindings. Each registration currently allows one active Binding.
After creating the Policy, check for `READY` on the Binding for the current container and revision.
See [deployment requirements and limits](../../../../src/agent-sec-core/v2/README.md#cgroup-file-policies).

Automatic file Policies with the same process target share a Scope. The daemon checks
each Policy ID separately. When a committed replacement fails to compile, the daemon
withdraws the previous revision during reconciliation. You can still publish, update or withdraw a sibling
Policy. Deleting a file Policy withdraws its Bindings even while a sibling reports a
compilation failure in `policy get`.

An automatic file Scope holds up to 32 Policies. When additions would exceed
that limit, `policy get` reports the capacity error for those Policies.
Replacing or deleting a serving Policy still withdraws its previous revision. Unchanged Policies
continue serving, and the daemon admits the waiting additions once they all fit.

For a generic file rule that should apply to every Sandbox request, write
`principal is SecCore::Subject`. Sandbox requests carry the available agent type in
`context.agent.agentType` and omit the process owner UID.

**Upgrade and rollback.** Back up the Policy database with the old daemon stopped.
Startup migrates current Policies and embedded Scope and Binding snapshots in one
transaction. It preserves pinned content revisions and process ownership. A rewritten
current Policy gets a new content revision. Migration retains the original source,
converts direct uses of `principal.agent_type` to `principal.agentType`, and makes
previously global Sandbox file rules explicit. Previously manual rules that name an
agent can also reach matching processes through ActPlane. Review wildcard rules
against the current schema, which includes HTTP actions absent from revision 1. Check the Scope, Binding
and enforcement receipt before retiring an existing manual assignment. Restore the
pre-upgrade database when rolling back the binary.

Before committing the upgrade, the daemon counts all current Cedar Policies and
measures their serialized size after conversion. If there are more than 4096
Policies or they exceed 16 MiB in total, startup fails and the upgrade rolls back.
Open the database with the previous version. Delete Policies to reduce the count,
or delete or shorten them to reduce the size, then retry the upgrade.

**Cosh-NG upgrade.** The built-in `cosh` mapping matches both interactive
process names, `cosh` and `cosh-shell`. Linux raw installations use `cosh-shell`.
Automatic file policies and eligible Gateway credential grants apply to
both process trees. Each name has a separate Scope for each applicable
backend and owner UID. Standalone `cosh --headless` runs as `cosh-core`
and requires an explicit selector.

To retain the previous backend-only scope for both backends, merge this entry
into the root-owned `/etc/agent-sec/agent-types.json` before upgrading the daemon.

```json
{"cosh": {"processName": "cosh-core"}}
```

An explicit `cosh` entry replaces both defaults for ActPlane and Gateway.
To restore both defaults, remove only the `cosh` entry from the file. After
restarting the daemon, use `binding list` and `binding get` to confirm the
expected root PID and `READY` status. For file policies, check the expected
behavior on a test file. If you use Gateway grants, confirm the serving Scope
with `gateway status`.

To deploy to Qoder, configure its installed entry point in the root-owned
`/etc/agent-sec/agent-types.json` and restart the daemon. For example, if the
Qoder executable is installed at `/opt/qoder/bin/qoder`, use this mapping.

```json
{"qoder": {"executable": "/opt/qoder/bin/qoder"}}
```

Each entry accepts one exact `processName`, absolute `executable`, or absolute
`cmdlineArg`. Process names and arguments are discovery hints that another
process under the same UID can match. Use a dedicated non-root UID for
credential workloads that require isolation from other user processes. A
missing category appears in policy diagnostics and can be configured after
the Policy is saved. If the file is missing, the daemon uses its built-in
mappings. An invalid or unreadable file pauses automatic deployment to processes.
New root processes receive no automatic file Binding and automatic credential
routes stay offline. Fix the file and restart the daemon. File policies targeting
a Kubernetes container or `cgroupId` continue to deploy independently. Sandbox
requests remain available.

When `policy get` has automatic assignment results, it returns `automaticDiagnostics`
with the source revision, status, reason and available `scopeId`. Use the Scope ID
to find the Bindings and inspect installation results for individual processes.
A subject condition that process discovery cannot verify reports the affected statement and backend.
After a credential Policy update, use `gateway status` to confirm the serving
revision. If the updated Policy cannot be admitted, Gateway withdraws routes for
Scopes that depended on its previous revision. They resume after a current plan is admitted.

For a Kubernetes container, `unassigned` indicates a selector outside the configured Pod
or container. `waitingForCgroup` means the instance is pending. Discovery errors report
`failed` with a `reason` until discovery succeeds. For an unchanged assignment, an
inconclusive observation preserves existing Bindings. A verified replacement gets an
independent Binding while the old one retires. Check the new Binding for `READY`.

A JSON source envelope names the schema inside the file and is imported with
`--language json`:

```json
{
  "language": "cedar",
  "content": {
    "schema": {"schemaId": "seccore.system", "revision": 3},
    "text": "forbid(principal, action == SecCore::Action::\"file.write\", resource) when { context.input.operation == SecCore::WriteOperation::\"delete\" && resource.path == \"/workspace/important\" };"
  }
}
```

```bash
agent-sec-cli --socket "$SOCKET" policy create --name "Cedar protection" --language json --file cedar-policy.json
```

Get/list return the saved original text and exact schema reference. Invalid
syntax, schema or common-subset constructs return `invalid_argument` without
changing stored policy content or revisions. Unknown schema revisions are rejected
without fallback. Native templates remain supported in their existing shape.

Policies describe file and network requirements through `file.*` and `network.*`
actions. Network actions cover whole-network permissions and HTTP requests;
credential injection is one network capability. Mixed deployment currently supports
independent file-protection `forbid` rules and HTTP credential-injection `permit`
rules. Credential administration requires root. Before downgrading to a version without mixed-policy support, delete
mixed Policies and confirm that their deployments have been withdrawn before restoring
older policies and assignments.

Policy creation success does not establish target PEP support. For PID tree bindings,
the AgentSight translator supports a Cedar `forbid` subset for deletion, ordinary writes
and file reads. With `file.read`, exact-file targets require
AgentSight's `file_read_protection`, and directory-tree targets require
`directory_tree_read_protection`. See [AgentSight's read-protection
boundaries](../agentsight/integrations.md#deny-reads-below-a-directory-tree).
With the AgentSight file backend, `policy get` lists each file `permit` skipped during automatic deployment
in `automaticDiagnostics` with its source statement ID and reason `UNSUPPORTED_EFFECT`.
A policy whose file rules are all permits creates no automatic ActPlane Scope or
Binding. In a mixed policy, supported file `forbid` rules can still deploy.
When skipped permits cover the Binding's whole process scope, `binding get` shows
`PARTIAL` under `status.deployments[].translate.state` and lists them in `translate.skipped`.
For a Scope covering all UIDs, look up UID-specific skips in `policy get`.
An unsupported file denial in the selected view also rejects the plan.

For a failed update, check the current revision’s diagnostics and Binding status. The daemon reloads the source into an in-memory PST. SQLite stores the source. Keep a pre-upgrade database backup.
When rolling back to a daemon that cannot read the saved Cedar revision or
the `skipped` field on automatic snapshots, restore its matching backup.
The known SDK stack-overflow limit for deeply nested source remains unresolved;
use administrator-reviewed policies rather than untrusted generated input.

Sandbox runtime authorization uses the same Cedar Policy objects. The OS authorization PDP evaluates
Agent subjects, `process.spawn` and supported permit advice. Authorization is enabled
by default, without a separate permission-ceiling configuration. Decisions must be
accepted within 60 seconds; accepted approval waits and execution may finish later.
The PDP loads the Cedar statements or fragments selected for Sandbox.
It reuses them while the PAP policy-set generation is unchanged and evaluates
each request with its own attributes. Use `principal is SecCore::Subject` with
the optional `agentType` attribute to match requests.

To explain a Sandbox denial, add a static `@message` to a PAP `forbid`.
For example, add this restriction to a policy that already permits local work.

```cedar
@id("R4")
@message("This task is limited to local data.")
forbid(principal is SecCore::Subject,
       action == SecCore::Action::"network.use", resource);
```

The message must fit on one line of at most 512 UTF-8 bytes and contain
at least one non-whitespace character with positive display width.
Control characters and bidirectional controls are forbidden. Use text suitable for
users and models. Keep secrets out of it. The PDP trims surrounding whitespace,
deduplicates and sorts distinct messages, and displays up to three, with an
ellipsis for more. Without a message it identifies the forbidden action.
The annotation cannot change a grant or turn a permission reduction into a denial.
Use it in managed policies only. When reverting to a daemon that rejects
`@message`, restore a compatible pre-upgrade backup. Scope and Binding
snapshots can retain the annotation after you remove it from the current policy.

Updates and deletions take effect on subsequent requests. An empty set denies
authorization. Read or validation failures stop new authorizations. Existing
Scope/Binding snapshots and accepted decisions retain their bound versions.
See the [sandbox guide](sandbox.md#use-policy-authorization).

## Manage Scopes

The daemon owns process assignments. Publish, update or withdraw their source Policy.
Inspect the resulting assignments with:

```bash
agent-sec-cli --socket "$SOCKET" scope list --limit 100 --offset 0
agent-sec-cli --socket "$SOCKET" scope get --scope-id "$SCOPE_ID"
```

**Upgrading from manual assignments.** Before replacing the old CLI and daemon,
page through `scope list`. Manual assignments lack a `deployment` selection in
their Policy snapshots. This also identifies assignments whose source Policy has
already been deleted. Review the intended target before replacing any protection.
A one-time PID assignment cannot be converted into an Agent-wide grant automatically.
Retire each manual assignment using the **old version**:

```bash
agent-sec-cli --socket "$SOCKET" scope delete --scope-id "$SCOPE_ID"
agent-sec-cli --socket "$SOCKET" scope get --scope-id "$SCOPE_ID"
```

Wait for the assignment to disappear and verify that the file deployment or Gateway
route has been withdrawn. If cleanup failed, resolve the cause and run `scope retry`
on the old version. Upgrade once no manual assignments remain. Installations containing
only automatic Scopes can upgrade directly.

## Inspect Bindings

The daemon creates one Binding per Scope, Policy and process instance. Each record
contains its Policy snapshot, Scope ID and selector, pinned process identity, and
current status. Query `spec.scope.scopeId` to identify the owning assignment.

```bash
agent-sec-cli --socket "$SOCKET" binding list --limit 100 --offset 0
agent-sec-cli --socket "$SOCKET" binding get --binding-id "$BINDING_ID"
```

`binding get` returns the current revision’s latest Apply results in `status.deployments[]`. Each entry identifies a PEP by `route`. A partial `translate` lists skipped statement IDs from the Binding’s Policy snapshot and their reason codes. A translation failure leaves `deploy` absent. A deployment error is recorded separately; `UNKNOWN` means the remote outcome is unconfirmed. Other selected routes can still run if one PEP fails. A Binding reaches `READY` when every selected route deploys successfully. A partial translation can produce a deployable plan. A retry replaces these results when the worker claims the attempt. Older records have no stage history.

Binding and route `error.code` values contain 1–96 uppercase ASCII letters, digits,
or underscores. A malformed code appears as `RECONCILE_INTERNAL_ERROR` with its original `error.kind`.

When upgrading the daemon, also upgrade clients that decode responses with the older strict `BindingView` type. They reject a `binding get` response containing deployment details and any `binding list` page containing such a record. Back up the policy database before the first start, which upgrades it to SQLite schema version 4. To roll back to a daemon that supports only version 3, restore the consistent pre-upgrade backup before starting it.

Application progresses from `PENDING_APPLY` through `APPLYING` to `READY`.
Permanent or exhausted failures appear as `APPLY_FAILED` or `DELETE_FAILED` with
`status.error`; query commands still exit successfully. Targets already installed for the current Binding revision can remain active after
`APPLY_FAILED`. When an automatic file Scope publishes a newer revision for the same Policy ID, the old Binding
reports `FILE_REVISION_SUPERSEDED` until discovery advances or retires the Binding.
The daemon withdraws its targets even if discovery stops reporting observations. If the
replacement has already been admitted but its queue is full or stopped, background cleanup
withdraws the older targets and keeps the Binding ID for retry.
If a recoverable backend removal failure exhausts its retries while only older targets remain, the daemon retries their removal and retires the Binding after the backend confirms
absence. A later process observation can create a new Binding. A UID-scoped Policy requires a
matching UID in that observation. Process exit or selector
mismatch retires the Binding through the same cleanup path as Scope deletion.
Cleanup retains uncertain deployment outcomes until absence is confirmed. The daemon retries recoverable deployment and removal failures in the background.

## Query process file denials (unreleased V2)

With the AgentSight file backend, set `AGENT_SEC_PROCESS_DIAGNOSTIC_DIR` on
the daemon to a dedicated empty directory and restart. This endpoint is off
by default. Use a canonical absolute path owned by the daemon. Prefer
`0700` or `0750` for a trusted group. The usual runtime checks apply to
the directory and its ancestors. **Anyone who can connect to
`file-denial.sock` there can query across UIDs and read raw `reason` text,
including sensitive paths.** Restrict directory access and keep the
management socket separate.

Enable diagnostics only if you trust the local AgentSight listener at
`127.0.0.1:7396`. The daemon fetches events directly from
`GET /api/enforcement/violations` without reading or sending the dashboard
token. If the listener requires authentication, the query returns no matches.
Deployment requests still use the dashboard token.

Send one newline-terminated JSON object on this Unix socket. Replace the
sample PID with a live process ID in the daemon's PID view.

```json
{"method":"violations.query","pid":30}
```

The default window covers the last five seconds. To select an interval,
supply both `start_ns` and `end_ns` in host `CLOCK_MONOTONIC` nanoseconds.
The end must be within the last ten seconds. The reply contains up to
three verified exact-file denials, newest first, with `"truncated":true`
when more matched. The daemon returns Sight's `reason` verbatim or `null`
when absent. Optional `AGENT_SEC_DIAGNOSTIC_PUBLIC_FILE` controls only
the name and path digest in `resource` for a single read-denial target.
It cannot hide paths in `reason`.

An active Scope can still report a denial during a failed or pending
withdrawal while Sight confirms the deployment is enforced. For an exact
read or write through a hard link, Sight may report a different basename.
The daemon can return the verified rule hit with `resource: null` in that
case. The reason may name the protected path, which can differ from the
path used by the process. Deletion still requires a matching directory entry.

The PID selects the live process when the daemon opens its procfs record.
If the PID was already reused, the daemon cannot identify the earlier owner.
It discards the result if the selected process changes during lookup.
If only a descendant exits, the daemon skips its unverifiable events
and counts the remaining matches when deciding whether to set `truncated`.
An empty list means no verified match was available. The event process or
worker thread may have exited, or Sight may have been unavailable.
Timing alone cannot establish causation.

## Common options

| Option | Purpose |
|--------|---------|
| `--socket PATH` | Required absolute daemon socket path; accepted before or after the subcommand |
| `--timeout-ms N` | Positive unsigned 32-bit integer, default `5000`; connection, sending and receiving share one time budget |
| `--limit N` | List page size, `1..=1000`; default `100` |
| `--offset N` | List offset, unsigned 32-bit integer; default `0` |
| `--help` | Help at the root, command group or operation level; no daemon connection |
| `--version` | Root-level version output; no daemon connection |

Options accept `--key value` and `--key=value`. Quote names and paths containing spaces;
for a value beginning with `--`, use `--key=--value`. Repeated options are rejected.
List commands return one `{items,total}` page. `total` is the count before pagination;
request subsequent pages explicitly, advancing offset by the actual number of returned
items. Pages may stop early at the 3 MiB encoded item budget.

## Output and errors

| Result | Output | Exit status |
|--------|--------|-------------|
| Success | Method result as formatted JSON on stdout; stderr is empty | `0` |
| Local `policy default` | Raw Cedar on stdout; `--json` selects a JSON source envelope; no daemon request | `0` |
| Daemon rejection | JSON `{requestId,error:{code,message}}` on stderr; stdout is empty | `1` |
| Unsupported Cedar schema on create or update | Same JSON error on stderr with code `invalid_argument` and a CLI-generated `requestId` prefixed with `cli-`. The CLI rejects the input before contacting the daemon. | `1` |
| File, connection, response or output failure | Error explanation on stderr | `1` |
| Invalid command-line arguments | Usage error on stderr | `2` |

Policy source files are limited to 4 MiB. With `--language json`, they must contain valid
JSON without unknown or duplicate fields; with `--language cedar`, they must contain
UTF-8 Cedar text. The complete encoded request and response each have a separate 4 MiB limit, including
the line delimiter. Passing the file-size check does not guarantee the assembled request fits;
an oversized request is rejected before sending. The daemon additionally rejects a
serialized Policy or complete Scope larger than 1 MiB before storing it.

The timeout covers daemon communication, including waiting for daemon processing. It excludes
file reading, request encoding, response decoding and output. The CLI never retries automatically.
A timeout or invalid/missing response after sending does not prove the request was not executed;
inspect current state before submitting another change.
