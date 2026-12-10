# sec-core Provider integration reference

[中文版](../../../zh/aw/providers/sec-core.md)

This reference is for integration and maintenance. For installation and daily use,
see the [user guide](../../../../user-guide/en/aw/security.md).

`aw-provider-sec-core` lets an AW policy invoke sec-core via the public `agent-sec-cli`
commands (`--transport cli`, default) or directly over the local V2 daemon Unix
socket (`--transport daemon`). You choose which tool inputs contain code and whether reported risks
produce an observation or a block candidate. sec-core supplies the scanner and
rules; AW supplies configuration, protocol validation and bounded invocation.

See the [user guide](../../../../user-guide/en/aw/security.md) for installation and backend setup. This page covers input mapping, failures and standalone bridge validation.

## Prerequisites and build

Install sec-core using the [sec-core guide](../../../../user-guide/en/agent-sec-core/index.md).
Scans on either transport require an accessible, running Rust V2 sec-core daemon (`--socket`).
`--transport daemon` connects directly over its Unix socket without `agent-sec-cli`,
except for `check_skill` and `sandbox_bash`. `--transport cli` (default) and `check_skill` also require
the Rust V2 CLI (`--cli`) supporting `--socket`, `--timeout-ms` and
`scan-code --code --language --mode`. Check the deployed CLI's help; the legacy
Python CLI is not certified by this bridge. AW adds no command or dependency to sec-core.

Build the AW Provider and local Host example from source:

```bash
cd src/aw
cargo build --locked --manifest-path ../../providers/agent-sec-core/Cargo.toml
cargo build --locked -p aw-host --example host
```

The Provider binary is `../../providers/agent-sec-core/target/debug/aw-provider-sec-core`. Its invocation is:

```text
aw-provider-sec-core [--transport cli|daemon] [--cli ABSOLUTE_PATH] --socket ABSOLUTE_PATH [--wait-for-backend]
```

`--transport` selects `cli` (default) or `daemon`. `--socket` selects the existing
daemon Unix socket and is always required and absolute. `--cli` selects the public
`agent-sec-cli` executable as an absolute path; it is required for `--transport cli`
and optional for `--transport daemon` unless the policy calls `check_skill` or `sandbox_bash`.
`--help` prints usage.
The process reads one EOF-terminated AW Provider JSON request on stdin and writes
one response on stdout. It is normally launched by the Host, not interactively.

## Bind Linux tool sessions

A resident agent can share a process across sessions. The `bind_session`
operation publishes a stable nonzero u32 slot for each admitted session. The
Python or Node.js tool carrier publishes that slot on the native thread executing the tool.
Create an owner-controlled directory (mode `0700`) under trusted ancestors and
use its canonical absolute path. The Provider and SDK must run as its owner.

In the security Provider's private configuration, set:

```yaml
version: 1
mode: observe
session:
  registry_path: /run/aw-agent/sessions.json
  notify_daemon: false
```

Configure the following step on each supported lifecycle event under
`spec.events`. For QwenPaw use the native `session.start` route. A lifecycle
owner with `session.end` coverage can also publish retirement.

```yaml
session.start:
  enabled: true
  required: true
  steps:
    - {id: bind, provider: security, operation: bind_session, effects: [observe], on_error: report}
```

The registry has version `aw-sec-session-registry/v1alpha2`, a `next_slot`
counter starting at 1 and a `sessions` object keyed by the admitted root instance
from `identity.instance.instance_id` and native session ID. The key joins these
IDs with a NUL separator, encoded as `\u0000` in JSON. Callback scopes do not
create additional session rows. An existing bare session key remains attached to
its original recorded instance. The Provider reads `v1alpha1` history and writes
`v1alpha2` after the next change; older binaries reject that new snapshot during
rollback. Drain active sessions before upgrading or rolling back and retain the
allocation history.
An entry contains `slot`, Host-bound `cwd`, `adapter`, `binding_id`,
`instance_id` and `active`. Starts return `session_bound`. Repeating the
same active binding returns the same slot. Conflicting metadata or re-opening a
retired ID yields `session_binding_conflict`. An end returns `session_ended`
and retains the inactive entry. End and start must match the same workspace,
adapter, target, instance and binding epoch. The Provider stores native
`session_binding_epoch` in the registry’s `session_epoch` field, falling back
to native `session_epoch` when the binding field is absent. QwenPaw keeps
`session_binding_epoch` fixed across retries and sends a fresh native
`session_epoch` for each AW callback delivery. A matching pending or active reservation
is the Provider’s receipt for a binding attempt. The adapter keeps acknowledgements
for the other start steps when reconciling a lost binding reply. Exhausting u32 slots fails admission.

Writers serialize on the adjacent `.lock` file and publish a synced replacement
by rename. Registry and lock must be regular owner-only files (mode `0600`).
Use a private registry for the consumer's deployment.
Retain the allocation history until all producers, inherited tasks and kernel
policies using this registry have drained, including across restarts.

Local binding works with `--transport daemon --socket /run/agent-sec-core/daemon.sock`
even before daemon startup. Setting `notify_daemon: true` requires a backend
implementing the V2 method `session.bind`. Its parameters contain `version`
(the registry version), `session_id` and the wire `binding` with desired
`active` state. The backend session ID is the stable
`identity.session.binding_generation`, shared by lifecycle and tool callbacks
across task scopes. The daemon must durably apply the requested binding
before returning V2 success and accept identical retries. Queue acceptance
alone is insufficient. The ordinary Provider checks the success envelope.
Whether that also confirms enforcement depends on the backend contract. A new slot stays reserved with
`pending: true, active: false` until acknowledgement. Retirement makes the
entry inactive before notification. RPC failures follow AW's reporting policy.
The Provider checks the remaining budget after the RPC and immediately before
renaming each synced snapshot. Expiry before activation leaves a new session
absent or pending. If the caller loses the reply after rename, replay the same
event with the original ownership fields and epoch to reconcile the slot.
A new application registration receives an independent binding for the same native session ID. The SDK requires an active slot for entry.

The native layout and fork/inheritance responsibilities are defined in the
[ABI header](../../../../../providers/agent-sec-core/include/tid_session_abi.h).
See the [Python carrier setup](../deployment/python-sdk.md#attribute-native-tool-threads).

### Require explicit confirmation from the execution backend

If your daemon already guarantees enforcement on ordinary success, use
`notify_daemon: true`. For deployments that need an explicit execution result
before the first protected tool, also set `session.require_policy_receipt: true`
(default `false`). Enable this option only with a compatible daemon. The
backend selects and maintains the applicable policy for each binding.

The Provider adds `require_policy_receipt: true` to the `session.bind` parameters.
The wire binding contains `slot`, `cwd`, `adapter`, `binding_id`, `instance_id`,
the optional `session_epoch` and the requested `active` state. After the execution
backend confirms the operation, the daemon returns these V2 `result` fields.

| Field | Required value |
|---|---|
| `status` | `installed` once the complete policy is effective, or `removed` once removal finishes |
| `session_id` | Backend session generation from this request |
| `slot` | Integer slot from this request's binding |

A slot identifies one immutable owner and epoch within a private registry and
is never reassigned. The Provider also records the backend generation as
`receipt_session_id`. Changing generation or receipt mode on that binding
returns `session_binding_conflict`. A missing or mismatched receipt in a success
result returns `session_policy_receipt_mismatch`.

An initial start or pending retry holds the registry writer lock across the RPC.
Other writers wait within their budgets. Readers can still use published slots.
Once published, an identical start reuses the active slot locally, including
after a lost reply. The backend must maintain enforcement across restarts and
policy changes for the lifetime of the binding.

The lifecycle owner drains tools and descendants before ending the session.
The Provider retires the slot locally first. With `on_error: report`, the owner
must check the Provider outcome or reconcile with the backend. Keep the original
identity and retry an uncertain or failed end until removal is confirmed.
An inactive row alone records local retirement. Release the binding only after
confirmation. Keep allocation history. Before switching modes or rolling back
to a Provider that rejects the added registry field, drain all bindings and
rules, then start fresh instances with a separate registry.

### Attribute custom SDK tools

Use an acknowledged SDK Task with `availability: required`. On that Task, emit
`session.start` with `session_id` and a fresh `session_epoch`. Retain both values
through `session.end`. Invoke the carrier inside the tool body after adopting
`tool.before`, using the approved absolute file path. Keep the usual
`tool.after` handling. The carrier checks local Task validity and the active
registry row against the workspace, adapter, target, root registration instance
and epoch before calling the function. The callback Task's scope ID remains
separate from that root identity. A missing or conflicting binding stops entry.

Use trusted application code in the host PID namespace. Set `pin` to the absolute
path of the writable ABI map and `registry_path` or `registryPath` to the configured
registry. An active row and a writable map establish identity only. Before
allowing protected work, the operator must ensure that the matching kernel
consumer and session policies are active. Keep the Task, session and map alive
until all tool work and attributed children finish.

```python
from pathlib import Path
from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier

carrier = TidCarrier.from_bpf_pin(pin, SessionSlotResolver(registry_path))
# Inside an admitted tool
text = carrier.run_tool(task, session_id, epoch, Path(path).read_text)
```

For an `async def` tool, await `carrier.run_tool(...)`. Admission occurs on first
execution. Coroutine steps and the event loop's thread executor reuse the
Python carrier. This entry point requires an eager result. Close the carrier
after draining work.

For Node.js, compile the optional addon once from the application directory
after installing the core npm package. Use a Linux C compiler and matching Node
headers. Set `NODE_INCLUDE` to the directory containing `node_api.h` if needed.

```bash
sdk="$(npm root)/@anolisa/aw-sdk/dist"
cc -shared -fPIC -O2 -I"${NODE_INCLUDE:-/usr/include/node}" \
  "$sdk/tid-carrier.c" -o "$sdk/tid-carrier.node"
```

```js
import { readFileSync } from "node:fs";
import { TidCarrier } from "@anolisa/aw-sdk/tid-carrier";

const carrier = TidCarrier.fromBpfPin(pin, registryPath);
// Inside an admitted tool
const text = carrier.runToolSync(task, sessionId, epoch, () => readFileSync(path, "utf8"));
```

Use a synchronous leaf function. For `spawn()`, return the child from the
callback and wait for completion outside it. Child attribution requires kernel
inheritance. Async functions and generators are rejected. Returning a Promise
is an error, but work already scheduled cannot be recalled. Do not dispatch
`fs.promises`, other pool work or remote tools inside this callback. Synchronous
file operations block the calling event loop.

## Overlap backend and Agent startup

Append `--wait-for-backend` to the Provider's `transport.argv` to let the
service owner start sec-core in parallel with the Agent. Keep AW Service
readiness, policy admission and native Hook installation before protected work.
The bridge still leaves daemon startup and shutdown to the external owner.

```text
aw-provider-sec-core --cli ABSOLUTE_PATH --socket ABSOLUTE_PATH --wait-for-backend
```

Pass `--transport daemon` (default `cli`) to execute `scan_code`, `scan_prompt`, `scan_user_input`, `scan_tool_input`, `scan_tool_output`, and `check_final_tool_output` directly over the local sec-core V2 daemon socket (`SO_PEERCRED` UID 0 check, strict `DaemonRequest` / `TraceCarrierV1` `version: 1` framing, and zero retries). When `--transport daemon` is used without `--cli`, `describe` omits `check_skill` and `sandbox_bash` so Host preparation rejects policies that require either operation at admission time; switch back to `--transport cli` to roll back.

Discovery, configuration validation and `observe_tool` do not wait. A scan or
Skill check waits only while the configured socket is absent, within the same
invocation budget used by the actual check. Socket appearance does not prove
health or a safe verdict: `--transport cli` still relies on the public CLI, while
`--transport daemon` verifies `SO_PEERCRED` UID `0` directly before exchanging one
strict V2 `DaemonRequest` frame. Neither mode retries failed scans.
A missing socket at the deadline, an invalid socket path or a failed check remains
a Provider error, handled by the configured `on_error` action. Without this flag,
the existing immediate CLI invocation is unchanged.

Paths that need no backend keep their local result: an unmapped tool configured
as `observe`, plain Pi input with no requested Skill, and an empty Prompt scan
do not wait. Input and effect validation also complete before any backend wait.

For predictable first-request latency, warm the capabilities actually used by the
policy in the background while the App initializes. Record App readiness,
capability readiness and the first protected response separately. Waiting only
on the first request shifts cold initialization into that request's latency.

## External backend and explicit health diagnostics

The Provider package contains the bridge, schema, examples and configuration
resources, not `agent-sec-cli`, `agent-sec-daemon` or `agent-sec-daemon-health`.
Install and maintain these through the [sec-core guide](../../../../user-guide/en/agent-sec-core/index.md)
and the backend's own service lifecycle. Reuse its actual socket. Root services
must not execute programs from user-writable installations.

An installer or diagnostic consumer can explicitly query the installed helper:

```bash
AW_SEC_PROVIDER="$AW_EXTENSION_PREFIX/libexec/aw/providers/sec-core"
"$AW_SEC_PROVIDER/aw-provider-sec-core" --health \
  --helper "$(command -v agent-sec-daemon-health)" \
  --socket /run/agent-sec-core/daemon.sock
```

This is an optional component diagnostic, not an additional Agent startup step.
Continue starting Agents with `aw run`. The command invokes only the existing
`daemon.health` probe, with a one-second process deadline and 4 KiB stream
limits. It never starts a daemon, scans code, or performs target admission.
The helper authenticates the daemon's root peer credentials; AW strips the
sec-core testing bypass environment variable. Nonzero helper exits, invalid or
unhealthy replies, a non-root peer, missing components and deadlines remain
unavailable. Private helper output is not returned.

The separate `aw-sec-core-health/v1alpha1` JSON schema is published at
`providers/agent-sec-core/schemas/health-v1alpha1.schema.json` with
reachable/unavailable fixtures in `tests/fixtures/`. `helper_installed` means
only that the helper file exists; `socket_configured` means an absolute socket
path was supplied. Only successful authenticated health yields
`backend: authenticated_reachable`. `admission` and `check_result` remain
`unknown`: neither health nor a recent execution's `status=ok` proves that a
target admitted a Provider or that a scanner found no risk. This does not change
`aw inspect`, the existing Provider view protocol, or their `unknown` fields.
Diagnostic success/failure does not replace each invocation's configured
`on_error` behavior; backend loss still blocks when `on_error: block` applies.

AW uninstall removes only its managed bridge/resources and retains the
independently managed system service, `/etc` configuration and backend data.
Upgrade or remove that backend through its owning system package. AW currently
has no automatic service installation, upgrade or removal bridge.

## Warm input scanners

For a target using fast Prompt checks and input PII checks, prepare the same
daemon's scanners before accepting traffic. These commands were verified with
sec-core 1.2.0; check the deployed CLI's help when using another release:

```bash
SEC_CORE_SOCKET=/run/agent-sec-core/daemon.sock
agent-sec-cli --socket "$SEC_CORE_SOCKET" --timeout-ms 10000 \
  scan-prompt warmup --mode fast
printf 'AW startup readiness\n' | \
  agent-sec-cli --socket "$SEC_CORE_SOCKET" --timeout-ms 10000 \
  scan-pii --stdin --source user_input --format json
```

Prompt warmup must succeed and the harmless PII probe must return
`verdict: pass`. A daemon health reply alone does not establish scanner readiness.
Keep the backend's actual identity, Skill directories and startup configuration;
warmup must reach the socket used by `transport.argv`. Each real input is still
scanned. See [traffic readiness](../deployment/lifecycle.md#prepare-before-accepting-traffic)
for overlapping scanner preparation with a framework's admitted request object.

## Configure a Provider

Copy [the complete sample](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/agent-sec-core/examples/aw.yaml)
to `aw.sec-core.yaml` and replace its executable and socket paths. It selects
Qoder CLI `Bash` with `native:qoder:Bash`, maps `Bash` to `/command`, and uses
`mode: block`, `[observe, block]` and `on_error: block`. Both before scanning and
after observation use this explicit range. Other native tools, MCP calls and
new tool names retain native behavior and produce `skipped` for these steps.
A skip carries no security approval; native permission denial remains effective.

Step and event selectors intersect. For a selected call, missing mappings,
invalid extraction input, timeouts, Provider crashes and backend failures block
execution through `on_error: block`. Missing event identity is an input failure
before selection. Scanner risks retain their separate `code_risk` result.
Use `mode: observe` with `on_error: report` only for an explicit observation policy.

The shipped code-scanning templates use the following names and select `/command`.
For Shell execution, see the [Bash sandbox coverage by harness](../../../../user-guide/en/agent-sec-core/sandbox.md#sandbox-aw-bash-calls).

| Template | Native selector | Provider mapping key |
| --- | --- | --- |
| Distribution / Qoder CLI | `native:qoder:Bash` | `Bash` |
| Distribution / OpenClaw | `native:openclaw:exec` | `exec` |
| SDK security / Qoder SDK | `native:qoder-sdk:Bash` | `bash` |
| SDK security / QwenPaw | `native:qwenpaw:execute_shell_command` | `execute_shell_command` |

The [SDK security example](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)
adds application Hooks with their own selectors and failure actions. Native
argument changes must pass the Adapter's existing reauthorization path or be
rejected before dispatch. A previous scan does not authorize changed arguments.
Structured MCP authorization uses its own policy contract; a shell/Python input
mapping does not grant remote MCP permission.

Host selectors accept `*`, standard names `bash`, `file_read`, `file_write`, or
`native:<adapter>:<native_name>`. A native selector matches the event's Adapter
and retained `event.tool.native_name`. Provider `config.tools` independently
uses normalized `event.tool.name` keys, so configure both against the Adapter's
event fields. For example, a native Qoder `Bash` call can be selected with
`native:qoder:Bash`; its Provider mapping uses the normalized tool name.

The Provider's private `config` accepts:

| Field | Meaning |
| --- | --- |
| `version` | Required, exactly `1` |
| `mode` | Required, `observe` or `block`; affects `scan_code` and `check_skill` |
| `unmapped_tool` | Optional, `error` (default) or `observe`; controls `scan_code` for a selected tool with no mapping |
| `prompt` | Optional `{mode: observe\|block, scan_mode: fast}` for `scan_prompt` |
| `pii` | Optional `{input_mode: observe\|block, output_mode: observe\|mask\|replace_result}`; input mode covers user/tool input; output mode covers tool results |
| `skill` | Optional boolean, default `false`; enables `check_skill` |
| `bash_sandbox` | Exact Shell selectors from the step's `match.tools` for `sandbox_bash` |
| `tools` | Up to 128 exact normalized code tool names. Optional when `skill`, `prompt`, `pii`, `session` or `bash_sandbox` is configured |
| `tools.<name>.language` | `bash` or `python` |
| `tools.<name>.input_pointer` | JSON Pointer into `event.tool.input`; the selected value must be a string |

Unknown fields, unsupported languages and invalid pointers are rejected.
An empty pointer selects a root string. `/command` selects a field;
`/items/0` selects an array element. Names are case-sensitive and use
`event.tool.name`; `native_name` does not select a mapping. A selected unmapped
tool returns the Provider error `tool_unmapped` by default, without candidate
effects. This strict default also applies to existing configurations that omit
`unmapped_tool`. To retain observation without scanning for such tools, set
`unmapped_tool: observe` explicitly; the result is `observe/tool_unmapped`.

`mode: observe` records mapped scan results without blocking on risk. It does
not suppress missing-mapping, extraction or backend errors. A mapped tool with
missing or non-string code fails with `invalid_tool_input`, including when
`unmapped_tool: observe` is set. Keep observation-only error handling explicit
with `on_error: report`.

| Operation | Event | Result |
| --- | --- | --- |
| `sandbox_bash` | `tool.before` | Returns `replace_input` after authorization. When `block` is admitted, a tool or working directory outside the configured scope returns `block`. |
| `scan_code` | `tool.before` | `ok: true, verdict: pass` → `observe/code_pass`; `warn` or `deny` → `observe/code_risk` or `block/code_risk`, according to `mode` |
| `check_skill` | `tool.before`, `input.submit` | Valid signed content → `observe/skill_pass`; other completed trust states observe or block according to `mode` |
| `observe_tool` | `tool.after` | `observe/tool_observed`; no scanner call |

`describe`, private-config validation and after observation do not contact
sec-core. Before scanning uses literal arguments and `--mode regex`; code is
never run as a shell command. Exit 0 means the CLI completed a scan, not that its
verdict was `pass`. Nonzero/signal exits, malformed JSON, invalid verdicts,
timeouts and stream limits produce Provider errors without candidate effects.

The caller must enforce a deadline for the entire Provider process, including
stdin receipt and stdout delivery. `aw-host` does this through `aw-exec`. A direct
caller must also close stdin after the request and terminate the process if I/O
stalls; the Provider does not enforce a standalone wall-clock timeout. After EOF,
the bridge charges time already spent reading and parsing against the invoke
budget, capped at 60 seconds, and gives only the remainder to scanning.
CLI stdout is capped at 1 MiB and stderr at 64 KiB.
It forwards its Host-selected environment to the CLI. Responses contain
reason codes and the bound input digest, not source code, findings or CLI stderr.
The CLI receives code through argv, subject to OS argument visibility and size
limits. No stdin/file fallback is provided by this CLI contract.

## User submission checks

Claude SDK 0.2.88 / CLI 2.1.161 foreground and resident factories use the same operations. The [Claude example](../../../../../src/aw/crates/aw-service/examples/aw.claude-submission.yaml) contains the text-only configuration; the [Agent guide](../agents/claude-sdk.md#check-user-text-before-submission) specifies supported input and recovery.

The [SDK security example](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)
adds `input.submit` to ordinary resident Qoder SDK 1.0.56 / Worker 1.1.78 and
QwenPaw 2.2.2.post1 / AgentScope 2.0.10 launches. Keep the native application's
configuration, permissions, model and startup. Add this Provider setting and
submit step to that configuration:

```yaml
# spec.providers.security.config
prompt: {mode: block, scan_mode: fast}
pii: {input_mode: block, output_mode: observe}
# spec.events
input.submit:
  enabled: true
  required: true
  steps:
    - id: scan-prompt
      provider: security
      operation: scan_prompt
      effects: [observe, block]
      on_error: block
    - id: scan-user-pii
      provider: security
      operation: scan_user_input
      effects: [observe, block]
      on_error: block
```

`scan_prompt` reads `event.input.text` and performs a fast prompt scan using the
selected transport. With `--transport cli` (default), it calls the public V2 CLI
`scan-prompt --mode fast --source user_input --format json`, with text on stdin.
With `--transport daemon`, it sends an `action.prompt_scan` RPC (`mode: "fast"`,
`source: "user_input"`) directly over the daemon Unix socket. Both modes use the
configured daemon socket and remaining timeout. Fast mode runs L1 rules;
`standard`, `strict`, ML model options and `multi_turn` are rejected by
private-config validation. Whitespace-only text needs no scanner call. All other
responses must identify a completed rule-engine scan of the entire stripped input:
truncation, missing layers, degradation, empty/malformed output or CLI failure
returns a Provider error. Prompt Scanner's `ok=false` plus `warn`/`deny` is a
completed risk decision. `prompt.mode` selects observation or blocking on risk;
`on_error` separately controls failures. Responses expose `prompt_pass` or
`prompt_risk` without findings or raw text.

`scan_user_input` reads the same complete `event.input.text` through the shared
PII scanner transport. With `--transport cli`, it calls
`scan-pii --stdin --format json --source user_input`; with `--transport daemon`,
it sends an `action.pii_scan` RPC directly. It checks the scan source, byte count
and completion state, retaining the turn's trace context and remaining budget.
`pii.input_mode` controls risk blocking; errors follow `on_error`. Responses
contain only `pii_pass` or `pii_risk`. The `output_mode` field belongs to the
shared PII configuration; this operation never replaces user text.

Qoder awaits the public `UserPromptSubmit` snapshot and returns a native block
decision on denial. Existing native Hook decisions remain effective. QwenPaw
awaits the checks before native reply admission and memory insertion. Fresh user
text is scanned once; confirmation, interruption and external execution-result
events resume the native workflow without resubmitting old text. A rejected
QwenPaw submission leaves the next fresh input usable after scope cleanup.
Both Adapters issue a fresh turn UUID, retain session identity and share one event
budget across all steps. Submission events contain no tool/call identity.

Only text submission is covered. QwenPaw non-text user blocks are mapping errors
subject to `on_error`. Restricted reloadable entrypoints reject this event at
admission; use ordinary resident mode. Keep each PII/Prompt check under one chosen
native or AW policy to avoid duplicate scans; AW does not remove user Hooks.

## Tool PII policy

The [two-framework example](../../../../../providers/agent-sec-core/examples/aw.tool-pii.yaml)
adds input PII, code scanning and output PII to one Provider. `scan_tool_input`
scans the complete tool arguments with source `tool_input`; a risk
returns `block/pii_risk` when `pii.input_mode: block`. `scan_tool_output` scans
the actual complete result with source `tool_output`. Pass returns
`observe/pii_pass`; observe modes return `observe/pii_risk` for risks.

Structured arguments and results are scanned as JSON to retain field/value context,
then each decoded string value and object key is scanned separately. This preserves
newlines, tabs and custom-rule anchors. A plain string is scanned directly.
All scans, including the retained-envelope check, share the invocation's remaining
budget; an exhausted budget fails the check.

Use a V2 agent-sec-core backend (CLI or daemon) for `pii.output_mode: mask`.
Every scan in a `scan_tool_output` invocation must return the same nonempty
`summary.ruleset_id`. A missing field returns `missing_ruleset_id`. A changed
ID returns `ruleset_changed`. In both cases the Provider returns no
effects and the Host applies `on_error`. V1 reports that omit the field are
still supported in `observe` and `replace_result` modes.

Both `mask` and `replace_result` require the `replace_result` effect. On a risk,
the Provider clears the Adapter-authorized text slot in a private copy and scans
the retained fields, including stderr and metadata. A missing or ambiguous slot
or a risk in the retained fields returns `unsupported_pii_result`.

With an explicit `text_paths` pair, the Provider verifies both original strings,
scans the retained envelope with both slots cleared and rechecks the reconstructed
result. Changes outside either authorized path in a full JSON redaction fail the check.

- `replace_result` replaces the whole slot with
  `Sensitive data detected by AW; content withheld.`
- `mask` requests a redaction of the authorized slot and scans the proposed
  text. A nested slot also requires a redaction of the original JSON. If that
  JSON has findings, its redaction must show that changes are confined to the
  slot. An absent, omitted, empty or unchanged full-JSON redaction, or changes
  outside the slot, return `unsupported_pii_result`. The same error applies if
  the initial JSON scan found a risk and the redaction scan reports a pass.
  The Provider adopts a
  candidate only when it accounts for the full-JSON redaction byte for byte
  (if the JSON had findings) and the reconstructed result passes.
- When only the slot is at risk, an unavailable, unchanged, still risky or
  oversized candidate yields the fixed message. A whole JSON projection must
  also decode unambiguously, preserve its structure and keys, and pass checks
  on its decoded keys and values. Each changed string must match the backend's
  redaction of its original decoded value, including any literal newlines.
  A transport failure or incomplete scan at any stage follows `on_error`.

Set the Provider's `max_output_bytes` for the expected masked reply, for example
65536–524288 bytes. If the reply exceeds this configured Host limit, the step
follows `on_error`. Results that pass the initial checks return `observe/pii_pass`
without a redaction request. Replacement preserves native error state and metadata.
Safe failed-tool results retain their original error semantics; a Qoder
`PostToolUseFailure` containing PII is withheld because that callback cannot
replace the native error text.

Configure input `on_error: block` and output `on_error: withhold_result` for
required checks. CLI/backend unavailability (including a non-root peer with
`--transport daemon`), nonzero exits or daemon/protocol errors, empty or malformed
responses, wrong source, truncated or incomplete scans, byte-count mismatch and
invalid or failed custom rules produce errors, separately from risk. With
`--transport cli`, text travels over stdin; with `--transport daemon`, it is sent
over the root-owned daemon's Unix socket. A mask response carries the selected
replacement text. Scan findings stay with the backend. The shared PII transport also supports `Source::UserInput` for
submission consumers.

Qoder SDK ordinary resident Queries return the native `updatedToolOutput` directive;
restricted `--reloadable` mode rejects replacement at admission. QwenPaw ordinary
App replies buffer selected replacement/withholding tool streams, including the
Coordinator's public stream, until final adoption. Select supported native tools
explicitly for production. Multiple text blocks, media, managed MCP and background
result delivery need their own native acceptance; a Post callback alone does not
establish replacement support for those modes.

Choose AW or native PII for each tool phase. Explicitly remove the native PII
PreToolUse/PostToolUse registrations when AW owns those phases, retaining any
UserPromptSubmit registration needed for user text. AW preserves native settings
and does not remove Hooks. Keeping both tool registrations causes duplicate scans.

## Validate Skills before loading

Reuse the Provider from the [SDK policy example](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)
for Qoder SDK, QwenPaw and AgentScope. Set `config.skill: true` and
add a `tool.before` step with `operation: check_skill`, `effects: [observe, block]`,
`on_error: block`, and selectors `native:qoder-sdk:Skill`,
`native:qwenpaw:Skill` and `native:agentscope:Skill`. The shared `mode: block` allows only `pass`.
`tools` continues to map code inputs; Skill checks do not need an input pointer.
A Skill-only Provider may omit `tools` when `skill: true`.

The Adapter supplies `event.native.aw_skill` with the requested `name`, canonical
`directory` and `source`. Resolution failures supply an `error_code` instead.
The Provider never derives paths from framework names: it calls
`agent-sec-cli skill-ledger check DIRECTORY` with the remaining budget.
The daemon administrator must authorize the actual canonical directories and
make their files accessible. AW neither expands that authorization nor signs Skills.
Use the [Skill Ledger guide](../../../../user-guide/en/agent-sec-core/skill-ledger.md)
to review, scan and sign content separately.

Pi Coding Agent uses the same operation on `input.submit`. Its Adapter supplies
`native.aw_skill_request` and the resolved `native.aw_skill`; matching names are
required. Pi also supplies `aw_skill.digest`, the `sha256:<hex>` of the captured raw
`SKILL.md` bytes. The existing V2 `check` response supplies an authenticated
`manifestHash`. After `pass`, the Provider reads the local `.skill-meta/latest.json`
regular file (up to 8 MiB), removes `manifestHash` and `signature`, recursively sorts
object keys and hashes compact JSON with SHA-256. The computed hash must equal the
CLI result; the manifest must bind the selected canonical directory, V2 format and
`pass` status. Its `fileHashes["SKILL.md"]` must then match Pi's captured digest.
The Provider identity needs read access to that artifact. Missing, unreadable,
changed or forged artifacts and snapshot mismatches produce `skill_drifted`, which
blocks under `mode: block` even with `on_error: report`. A missing or invalid CLI
manifest hash is a Provider error handled by `on_error`; use `block` for required
trust. This consumes existing Ledger fields and artifacts. Explicit `null` values for both fields mean ordinary text and produce
`observe/skill_not_requested` without a backend call. Missing metadata is an error.
The description declares `event_adapters: {"input.submit": ["pi"]}` for this operation.
Other Adapters are rejected during admission regardless of `on_error`. Use a separate
Pi configuration; other Agents retain their applicable tool-time checks. See [Pi Skill submissions](../agents/pi.md#validate-skill-submissions).

| Ledger status | Reason code | `mode: block` |
| --- | --- | --- |
| `pass` | `skill_pass` | Continue native loading |
| `none` | `skill_unsigned` | Block |
| `drifted` | `skill_drifted` | Block |
| `warn`, `deny` | `skill_warn`, `skill_deny` | Block |
| `tampered` | `skill_tampered` | Block |
| `error`, malformed/empty output, transport failure or timeout | Provider error | Apply `on_error` |

Ledger exit 1 can contain a completed negative trust state; it is decoded as
such. A nonzero exit with `pass`, an unknown status, a signal, or other exit code
is an error. Risk decisions and failed checks remain separate in AW auditing.
`mode: observe` reports trust states without blocking; `ask` is unsupported.
Choose either AW or the native Skill Ledger Hook for this check to avoid
performing it twice. Existing native permission refusals retain authority.

Skill checking uses the supported ordinary `aw run` factories; Qoder SDK and
QwenPaw `--reloadable` admission rejects it. Idle updates retain each Adapter's
existing support and task snapshot boundary. Resolution and pinning run only when a Skill check is
selected; other policies keep native Skill behavior.

Qoder SDK 1.0.56 / Worker 1.1.78 checks a unique local asset among the catalogs
enabled by the Query's `settingSources`, including explicitly enabled
`.agents/skills`. Frontmatter `name` is a display name; nested directories use
the leaf name. Same-name assets in multiple directories, including names differing
only in case, produce `skill_resolution_error`. This also applies when the native
parser would skip one asset: the control API exposes no selected path to prove
which fallback would execute. Use unique names or limit the enabled sources.
AW refreshes the native cache before checking and rejects source edits across
refresh and Provider execution. The refresh response is a UI list and does not
gate model-only Skills such as `user-invocable: false`; native invocation and
permission rules continue to apply. Local Workflow scripts in any enabled
user/project catalog produce a resolution error, including scripts whose filename
differs from their metadata name and directory entrypoints `workflow.js`/`index.js`.
Their JavaScript metadata can introduce a competing Skill without a provable
selected signing root; remove these assets or exclude their source for required
Skill checks. This conservative boundary also applies when native Workflows are
disabled, because their effective gate is not exposed by the control API.
Native `Read` can populate a dynamic Skill cache that survives `reload_skills`.
The control API cannot identify its selected path. Once a Query has attempted
`Read`, Skill checking with project sources enabled returns `skill_resolution_error`,
even if the read failed/was denied or a later idle update enables checking.
Use a fresh Query or select `settingSources: ["user"]` from Query creation for
required Skill checks. Source reads and policy updates never clear this fence.
Legacy command resources, dynamic ancestor
conflicts, additional directories and sources without a local resolved directory
produce resolution errors. Plugin-qualified names and built-in Skill sources
are unsupported. The checked public Hook argument snapshot retains the Adapter's
existing contract for subsequent native argument changes.

Standalone AgentScope 2.0.6 and QwenPaw 2.2.2.post1 / AgentScope 2.0.10 use
the same actual SkillViewer resolver and activated
Toolkit groups. Native duplicate-name precedence selects the object. AW verifies
that its in-memory markdown matches `SKILL.md`, checks its canonical directory,
and pins that object for this invocation. Source edits during checking block
loading. Unavailable or memory-only sources fail resolution. Concurrent calls
retain separate snapshots. AW decodes supplied files with AgentScope's UTF-8-SIG
semantics, including BOM. The stock QwenPaw 2.2.2.post1 App runtime cache itself
skips BOM assets before AW runs; that native loading path remains unsupported.
Standalone AgentScope 2.0.6 also skips BOM files in its native loader. Its
`skill-objects` suite checks the actual Toolkit; `skill-provider` exercises
the real AW and sec-core Provider with a controlled Ledger CLI and model HTTP
endpoint, including trust states, backend failure, timeout and next-model
instruction withholding. Real signing/daemon authorization stays covered by
the Qoder SDK/QwenPaw Ledger suites. Read-file loading, automatic context
injection and Skill-internal commands require their own policies.

Hermes local chat uses `native:hermes:skill_view` with the same Provider and
`check_skill` step. The Adapter obtains the actual native registry handler and
`_locate_skill` selection, checks its canonical directory, and pins raw `SKILL.md`
text before native preprocessing. Directory aliases and native project precedence
are preserved. Source edits, a changed handler or a competing selection cannot
replace the checked content. Concurrent invocations retain independent snapshots.
Native disabled, platform and quarantine gates retain authority.

The supported source is a local directory's main manifest. Plugin-qualified
Skills, legacy flat files and `file_path` references produce resolution errors;
use `on_error: block` to deny them. Slash/preload injection and direct reads need
separate boundaries. Skill scripts/templates retain native execution after the
trust decision and need their own execution policies. The `skill-provider` suite
uses the real AW, Provider and Hermes CLI with a controlled Ledger CLI and local
model endpoint; signing and daemon authorization remain in the existing Ledger suites.

## Trace correlation

The bridge passes native IDs to sec-core through the JSON `--trace-context` argument, with `agent_name` set to the Adapter name. It reads `trace_id`, `session_id`, `run_id`, `call_id` and `tool_call_id` from `event.native`, accepting snake_case and camelCase aliases. OpenClaw uses `native.event` then `native.context`; Hermes uses `native` then `native.extra`.
Qoder, Qoder SDK and Claude SDK prefer native `tool_use_id` for the tool call; Pi, QwenPaw and AgentScope use `native.tool_call.id`. Missing native IDs remain absent; AW-generated IDs are kept separate.
Values must be strings. The bridge trims surrounding whitespace, omits empty values and caps each value at 256 Unicode characters including the `...[truncated]` suffix. Field precedence is defined in [trace_context.rs](../../../../../providers/agent-sec-core/src/trace_context.rs).

## Try candidate effects locally

From `src/aw`, after editing `aw.sec-core.yaml` and setting `mode: block`:

```bash
./target/debug/examples/host aw.sec-core.yaml tool.before Bash '{"command":"echo safe"}'
./target/debug/examples/host aw.sec-core.yaml tool.before Bash '{"command":"rm -rf /"}'
./target/debug/examples/host aw.sec-core.yaml tool.after Bash '{"command":"echo safe"}'
```

These commands submit synthetic tool events; they do not execute the code being
scanned. With the built-in regex rules, the expected candidates are `code_pass`,
`block/code_risk` and `tool_observed`. The Host prints `adoption: not_tested`:
a block candidate does not prove an Agent blocked a tool. Native before/after
integration and persistent AW auditing still require the daemon and adapters.

Remove the Provider and its event steps to disable this integration. There is no
sec-core patch or packaging change to roll back. Existing Agent-native sec-core
Hooks continue using the same public CLI.
