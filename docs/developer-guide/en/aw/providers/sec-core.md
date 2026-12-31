# sec-core Provider integration reference

[中文版](../../../zh/aw/providers/sec-core.md)

Use this reference to configure `aw-provider-sec-core` for code scanning, user submission checks, tool PII masking, failure diagnostics, Skill verification, session directory checks and Linux session binding.
For quick setup and daily usage, see [Use sec-core](../../../../user-guide/en/aw/security.md).

## Prerequisites and build

For [tool failure diagnostics](#tool-failure-diagnostics), grant the Provider UID access to the diagnostic method.

- Running Rust V2 `agent-sec-core` daemon reachable at `--socket` (see [sec-core guide](../../../../user-guide/en/agent-sec-core/index.md)).
- For `--transport cli` (default), `check_skill`, or `sandbox_bash`: Rust V2 `agent-sec-cli` (`--cli`) supporting `--socket`, `--timeout-ms`, and `scan-code --code --language --mode` (legacy Python CLI is unsupported).

1. Build the Provider binary and local `aw-host` example from `src/aw`:

```bash
cd src/aw
cargo build --locked --manifest-path ../../providers/agent-sec-core/Cargo.toml
cargo build --locked -p aw-host --example host
```

2. Use `../../providers/agent-sec-core/target/debug/aw-provider-sec-core` with this CLI syntax:

```text
aw-provider-sec-core [--transport cli|daemon]
aw-provider-sec-core [--transport cli|daemon] [--cli ABSOLUTE_PATH] --socket ABSOLUTE_PATH [--wait-for-backend]
```

| Flag | Requirement | Behavior |
| --- | --- | --- |
| `--transport cli\|daemon` | Optional (default `cli`) | `daemon` talks directly to `--socket` (checking `SO_PEERCRED` UID 0, `DaemonRequest`, `TraceCarrierV1`) without spawning `agent-sec-cli`. Switch back to `cli` to roll back. |
| `--socket ABSOLUTE_PATH` | Required for daemon operations | Absolute path to the V2 daemon Unix socket. |
| `--cli ABSOLUTE_PATH` | Required for management calls in `cli` mode, `check_skill`, `sandbox_bash_approval`, and `sandbox_bash` | Public `agent-sec-cli` path (omitting `--cli` in daemon mode omits `check_skill`, `sandbox_bash_approval`, and `sandbox_bash` from `describe`). |
| `--wait-for-backend` | Optional | Waits for absent socket within the invoke budget during parallel startup. |

**Before upgrading**, allow enough `max_output_bytes` for each complete
`describe`, `validate_config` and `invoke` reply. With `--socket`, Linux discovery lists
`inject_violation_reason` even when disabled. A low limit can cause
`OutputLimit` before any check runs.

## Check session directories before tool calls

Use `session_dir_isolation` to check explicit paths on every `tool.before` event.
Give each session a separate directory. Set the Host working directory to that
directory. For this check alone, set `transport.argv` to the absolute path of
`aw-provider-sec-core` as its only entry. The Provider needs no CLI or daemon.
Refresh the deployment manifest and apply this [short policy](../configuration.md).

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    session_dir_isolation: enforce
```

| Policy mode | Private `session_dir.mode` | Path outside the root | Provider error |
| --- | --- | --- | --- |
| `enforce` | `block` | Block the call | `on_error: block` |
| `best_effort` | `observe` | Report the path violation | `on_error: report` |

The policy binds only `check_session_dir`. It needs no session lifecycle Hook.
With `session.registry_path`, an active binding for the root instance and session
sets the directory boundary. A Host directory outside that boundary is a violation.
Without an active binding, the Provider uses `event.cwd` from the Host.
The root must resolve to an existing absolute directory. Invalid roots and
unreadable registries cause Provider errors.

The check reads nested path fields, local `file:` URIs and literal shell paths,
including executable paths and redirections. It resolves relative paths from
the working directory, including an in-root `workdir`, `cwd` or `working_directory`.
It follows existing symbolic links even for new files. It treats dangling links
and home shortcuts such as `~/file` as violations. Shell device exceptions include
`/dev/null`, `/dev/stdout`, `/dev/stderr`, `/dev/zero` and numeric `/dev/fd/` entries.

From the root, compare `cat ./notes` with `cat ../other/notes`.
Expect `session_directory_pass` and `session_directory_escape`, respectively.
The check covers the arguments available before execution. Shell expansion,
paths computed by programs and later filesystem changes remain outside its scope.
Use [Bash sandboxing](../../../../user-guide/en/agent-sec-core/sandbox.md#sandbox-aw-bash-calls)
for runtime restrictions.

You can combine this check with `shell_scan` and output masking.
Keep the backend arguments for those operations. To disable the check, remove
`session_dir_isolation` from the policy.

## Bind Linux tool sessions

Resident processes sharing multiple sessions use `bind_session` to assign a nonzero `u32` slot per admitted session so the Python/Node.js tool carrier can attribute native tool threads.

1. Create a user-owned mode `0700` directory under trusted ancestors (Provider and SDK run as its owner; registry and `.lock` files use mode `0600`).
2. Add `session` to the Provider's private config:

```yaml
version: 1
mode: observe
session:
  registry_path: /run/aw-agent/sessions.json
  notify_daemon: false
```

3. Bind `bind_session` on `session.start` (and `session.end` for retirement where supported):

```yaml
session.start:
  enabled: true
  required: true
  steps:
    - {id: bind, provider: security, operation: bind_session, effects: [observe], on_error: report}
```

Registry contract (`aw-sec-session-registry/v1alpha2`):
- Keys join root `identity.instance.instance_id` and native session ID with `\u0000` (callback scopes create no extra rows; reads `v1alpha1` and upgrades on next write—drain active sessions before upgrades or rollbacks).
- Starts return `session_bound` (idempotent on identical metadata; conflicting metadata or re-opening a retired ID returns `session_binding_conflict`); ends return `session_ended`. Stores `session_binding_epoch` (fallback `session_epoch`) as `session_epoch`.
- With `notify_daemon: true`, the Provider calls V2 daemon `session.bind` with `identity.session.binding_generation`. New slots stay `pending: true, active: false` until confirmation. After a lost reply, check the binding even if the event reports `coverage=checked`. If the event has closed, retry on a fresh Task under the same registration with the original session ID, ownership and epoch. Reusing the closed event returns `native_event_closed`.
- See [ABI header](../../../../../providers/agent-sec-core/include/tid_session_abi.h) and [Python carrier setup](../deployment/python-sdk.md#attribute-native-tool-threads).

### Attribute custom SDK tools

Use a trusted Linux application and an acknowledged SDK Task with
`availability: required`. Send `session.start` with a fresh `session_epoch` for
the `session_id`. Keep that epoch through `session.end`. Call the carrier inside
the tool body after `tool.before`. Keep the Task, session and map available
until all attributed children finish.

If [`ProfileSource`](../deployment/native-sdk.md#mark-synchronous-profile-tools)
wraps the admitted `call: "sync"` tool, pass the host's `TidCarrier` and dispatch
epoch to `probe()` as `thread_carrier` and `session_epoch` (Python) or
`threadCarrier` and `sessionEpoch` (TypeScript). Omit the manual carrier call
shown below for that tool. Return a completed result. Native fallback and
asynchronous or iterator targets skip publication.

The SDK writes the process and thread IDs visible to the worker. Use the host
PID namespace for consumers that compare host IDs. To use a different PID
namespace, the launcher must supply a separate, zeroed map for each process
instance. The consumer must select that map by process instance and compare
IDs in the worker's namespace. A PID alone can recur across workers or restarts.

A trusted launcher can pass a writable BPF array descriptor (`fd`) to a worker
that cannot open the pin. The launcher must verify the association between the
map, worker and consumer. The SDK checks the [array layout](../../../../../providers/agent-sec-core/include/tid_session_abi.h)
through `/proc/self/fdinfo` or a BPF information query if procfs is unavailable.
For userspace tests only, both descriptor factories also accept a 16384-byte
regular file with mode `0600` owned by the worker. Keep the file size fixed.
File tests verify publication and cleanup only. Kernel enforcement requires
a BPF consumer with the corresponding session policy.

| Map source | Python | Node.js |
| --- | --- | --- |
| Launcher descriptor | `TidCarrier.from_fd(fd, resolver)` | `TidCarrier.fromFd(fd, registryPath)` |
| BPF pin | `TidCarrier.from_bpf_pin(pin, resolver)` | `TidCarrier.fromBpfPin(pin, registryPath)` |
| Test file | `TidCarrier.from_mmap_file(file, resolver)` | `TidCarrier.fromMmapFile(file, registryPath)` |

Use absolute paths. Set `resolver` to `SessionSlotResolver(registry_path)`.
Keep the descriptor open during construction. The caller owns the original
descriptor and can close it when the factory returns or raises an error.
Node.js opens a path on the first admitted call. Both SDKs reuse the mapping
until `carrier.close()`, even if the path or descriptor number changes.
Each tool call still checks the session binding. After a fork, create a new
carrier with the child's own map. Drain outstanding work before closing.
An active thread marker prevents close and raises `tid_carrier_busy`.
A suspended Python coroutine can have no active marker. Wait for all such
coroutines to finish before closing. Repeated closes are safe.
After close, a new call raises `tid_carrier_closed`.

**Python** (for `async def` tools, `await carrier.run_tool(...)`; call `carrier.close()` after draining):

```python
from pathlib import Path
from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier

carrier = TidCarrier.from_bpf_pin(pin, SessionSlotResolver(registry_path))
# Inside an admitted tool
text = carrier.run_tool(task, session_id, epoch, Path(path).read_text)
```

Return the completed result from the tool. Python `run_tool` rejects async iterables with `tid_carrier_unsupported_tool`.

**Node.js**. Compile the optional native addon in the application directory
after each SDK upgrade. Set `NODE_INCLUDE` if `node_api.h` is outside
`/usr/include/node`.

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

Use synchronous leaf callbacks only (for `spawn()`, return the child and await outside; never return a Promise or call `fs.promises` inside `runToolSync`).

#### Read files on a Node.js worker

Use the [file worker example](../../../../../src/aw/sdk/typescript/examples/file-worker.mjs)
to keep the caller asynchronous. In the worker, connect an SDK instance and
create its carrier. Call `await serveFileReads(instance, carrier)`. Close the
carrier and instance when the function returns or throws.

After the session binding is active for that instance, send
`worker.postMessage({ sessionId, sessionEpoch, path })` from the trusted host.
Use the original dispatch epoch and an approved absolute path to a small
regular file. Keep the application's directory and size checks inside the
synchronous callback. The worker opens, checks, reads and closes the file
on one thread. It returns `{ bytes }` or a file error `{ error }` in request
order. Wait for the reply before sending the next request. Send `null` to stop.

If the worker reports an error or exits before the reply, fail the pending
request and retire the worker. A new worker needs its own binding.

## Overlap backend and Agent startup

With `--transport daemon`, `scan_tool_output` waits for a missing socket
before the first request of each scan. By default, all scans for one tool
result share up to 200 ms of wait time within the original invocation
deadline. If the path cannot fit in a Unix socket address, the Provider
returns `daemon_transport_error` immediately. With `--wait-for-backend`,
the wait can use the full remaining budget.

Append `--wait-for-backend` to `transport.argv` to start `agent-sec-core` in parallel with the Agent while keeping AW readiness before protected work:

```text
aw-provider-sec-core --cli ABSOLUTE_PATH --socket ABSOLUTE_PATH --wait-for-backend
```

- Waits only while `--socket` is absent and shares the invoke budget. `describe`, `validate_config`, `observe_tool`, `inject_violation_reason`, unmapped `observe` tools, plain Pi input and empty prompts never wait for that socket.
- With `--transport daemon`, the four PII operations (`scan_user_input`, `scan_tool_input`, `scan_tool_output`, `check_final_tool_output`) retry only if `scan_busy` confirms that the daemon rejected the request before scan admission.
  The retry uses the original deadline and skips the socket wait.
  The Provider does not retry after a connection failure, a lost reply or an unknown outcome.
  With `--transport cli`, the Provider never retries.

## External backend and explicit health diagnostics

The Provider package contains only the bridge, schema, and templates; manage `agent-sec-cli`, `agent-sec-daemon`, and `agent-sec-daemon-health` through the [sec-core guide](../../../../user-guide/en/agent-sec-core/index.md).

Run an explicit, read-only health probe (1-second deadline, 4 KiB cap; never starts a daemon or scans code):

```bash
AW_SEC_PROVIDER="$AW_EXTENSION_PREFIX/libexec/aw/providers/sec-core"
"$AW_SEC_PROVIDER/aw-provider-sec-core" --health \
  --helper "$(command -v agent-sec-daemon-health)" \
  --socket /run/agent-sec-core/daemon.sock
```

The output conforms to `aw-sec-core-health/v1alpha1` (`providers/agent-sec-core/schemas/health-v1alpha1.schema.json`). `backend: "authenticated_reachable"` confirms authenticated root-peer health only (`admission` and `check_result` stay `unknown`).

## Warm input scanners

Before accepting traffic on a target using fast Prompt + PII checks, warm the same daemon socket (verified on `sec-core 1.2.0`):

```bash
SEC_CORE_SOCKET=/run/agent-sec-core/daemon.sock
agent-sec-cli --socket "$SEC_CORE_SOCKET" --timeout-ms 10000 \
  scan-prompt warmup --mode fast
printf 'AW startup readiness\n' | \
  agent-sec-cli --socket "$SEC_CORE_SOCKET" --timeout-ms 10000 \
  scan-pii --stdin --source user_input --format json
```

Confirm that warmup exits `0` and the PII probe returns `"verdict": "pass"`. See [Prepare before accepting traffic](../deployment/lifecycle.md#prepare-before-accepting-traffic).

## Configure a Provider

For code scanning, copy [examples/aw.yaml](../../../../../providers/agent-sec-core/examples/aw.yaml) to `aw.sec-core.yaml` and update executable and socket paths.
Host `match.tools` matches `event.tool.native_name` (for `native:<adapter>:<name>`), while Provider `config.tools` keys match normalized `event.tool.name`:

| Template | Native selector | Provider mapping key (`config.tools`) |
| --- | --- | --- |
| Distribution / Qoder CLI | `native:qoder:Bash` | `Bash` |
| Distribution / OpenClaw | `native:openclaw:exec` | `exec` |
| SDK security / Qoder SDK | `native:qoder-sdk:Bash` | `bash` |
| SDK security / QwenPaw | `native:qwenpaw:execute_shell_command` | `execute_shell_command` |

For Bash sandboxing coverage by harness, see [Sandbox AW Bash calls](../../../../user-guide/en/agent-sec-core/sandbox.md#sandbox-aw-bash-calls).

### Private `config` fields

| Field | Contract |
| --- | --- |
| `version` | Required: `1` |
| `mode` | Required: `observe` or `block` (controls `scan_code` and `check_skill`) |
| `session_dir.mode` | Optional. Set `observe` or `block` for `check_session_dir` independently of `mode` and `pii`. |
| `violation_diagnostic` | Optional. Set to `true` for [tool failure diagnostics](#tool-failure-diagnostics). |
| `unmapped_tool` | Optional: `error` (default -> `tool_unmapped`) or `observe` (-> `observe/tool_unmapped`) |
| `prompt` | Optional `{mode: observe\|block, scan_mode: fast}` for `scan_prompt` |
| `pii` | Optional `{input_mode: observe\|block, output_mode: observe\|mask\|replace_result}` |
| `pii.min_severity` | Optional. Use `warn` (default) for both `warn` and `deny` findings. Use `deny` for `deny` findings only. |
| `pii.output_exempt_tools`, `pii.output_exempt_url_hosts` | Optional exact tool names and trusted hosts. See [Preserve signed download links](#preserve-signed-download-links). |
| `skill` | Optional boolean (default `false`); enables `check_skill` |
| `bash_sandbox` | Exact Shell selectors matching `match.tools` for `sandbox_bash_approval` and `sandbox_bash` |
| `bash_sandbox_approval` | Optional boolean (default `false`); when `true`, enables `sandbox_bash_approval` and makes `sandbox_bash` consume its one-time approval. Requires `bash_sandbox`; when omitted or `false`, `sandbox_bash` runs single-step |
| `tools` | Up to 128 normalized `event.tool.name` entries (optional if `skill`/`prompt`/`pii`/`session`/`session_dir`/`violation_diagnostic`/`bash_sandbox` set) |
| `tools.<name>.language` | `bash` or `python` |
| `tools.<name>.input_pointer` | JSON Pointer into `event.tool.input` resolving to a string (`""` = root, `/command`, `/items/0`) |

### Operations and outcomes

| Operation | Event | Result |
| --- | --- | --- |
| `sandbox_bash_approval` | `tool.before` | Requires `bash_sandbox_approval: true`; `ask` when the PDP requires approval (command, directory and permission summary; returns `block` when out of scope and `block` admitted), otherwise empty effects to continue the chain |
| `sandbox_bash` | `tool.before` | Single-step by default: evaluates once, pins one decision and returns `replace_input` for `allow`/`modify` while `step_up` fails closed. With `bash_sandbox_approval: true`, consumes the one-time approval from the confirm step and returns `replace_input` (returns `block` when out of scope and `block` admitted) |
| `check_session_dir` | `tool.before` | Observe `session_directory_pass`. Observe or block `session_directory_escape` per `session_dir.mode`. |
| `inject_violation_reason` | `tool.after` | Append a hint with `replace_result` on a reported tool error with recent denial evidence. Otherwise return `observe`. |
| `scan_code` | `tool.before` | `pass` -> `observe/code_pass`; `warn`/`deny` -> `observe/code_risk` or `block/code_risk` (runs `--mode regex`; never executes code) |
| `check_skill` | `tool.before`, `input.submit` | `pass` -> `observe/skill_pass`; untrusted states observe or block per `mode` |
| `observe_tool` | `tool.after` | `observe/tool_observed` (no backend call) |

Missing/non-string mapped inputs fail with `invalid_tool_input` even under `mode: observe` or `unmapped_tool: observe`. For CLI invocations, the usual stdout limit is `1 MiB`. The Provider allows `32 KiB` for `sandbox prepare-shell` and `4 MiB` for PII redaction. The stderr limit is `64 KiB` and the invoke budget is capped at `60 s`.

### Bash approval display

Upgrade the sec-core Provider, CLI and daemon together. Use the two-step profile only when
the host preserves the session, native call ID and entire tool input between confirm and wrap.
Use a fresh call ID for every retry, even after expiry. The daemon rejects duplicates while a
decision is pending. Once it is gone, the input digest alone cannot distinguish identical calls.
Even a change to the tool timeout prevents resumption and leaves the original decision intact.
Keep `approval_timeout_ms` below 300000 and discard late replies. When AW stops at the approval
step, the Provider receives no further call.

For [Pi Bash approvals](../agents/pi.md#single-use-bash-approvals), use `onApprovalRequested`
to show the session, native call ID, working directory and verbatim
`request.toolCall.rawInputJson` together with **both** `request.reason` and
`request.toolCall.requestedPermissions`. The command after policy changes can differ from the
original input. The reason shows the resolved executable path, the full argument vector
(including `argv[0]`) and the working directory (`cwd`). It also includes any filesystem entries
that exceed the list limits of 32 entries or 512 characters per entry. Permission to enter
a private `cwd` does not grant read access to the host directory. Only separately authorized
host subpaths are visible there.

Show the full reason (up to 4096 characters) and every permission before offering `allow_once`.
Cancel if the UI cannot display them or the signal aborts.

Missing policy prose is allowed. An incomplete CLI response, such as a missing reason or network
mode, produces `incomplete_shell_approval` without an `ask`. Keep `on_error: block` on both steps.
See the [Bash sandbox guide](../../../../user-guide/en/agent-sec-core/sandbox.md#sandbox-aw-bash-calls)
for the pending approval limit and expiry behavior.

## User submission checks

Use [aw.sdk-security.yaml](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml) (Qoder SDK / QwenPaw) or [aw.claude-submission.yaml](../../../../../src/aw/crates/aw-service/examples/aw.claude-submission.yaml) (Claude SDK; see [Claude input rules](../agents/claude-sdk.md#check-user-text-before-submission)):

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

- `scan_prompt`: Fast L1 rules only (`standard`/`strict`/ML/`multi_turn` rejected); whitespace-only text skips backend calls; returns `prompt_pass` or `prompt_risk`.
- `scan_user_input`: Scans complete text via `scan-pii --stdin --source user_input` (or `action.pii_scan`); returns `pii_pass` or `pii_risk` (never replaces user text).
- Ordinary resident mode only (`--reloadable` rejects `input.submit`). Choose one owner (AW or native) per check to avoid duplicate scans.

## Tool PII policy

### Select an output capability

For an [`aw/v1alpha2` short policy](../configuration.md), select the output capabilities under `providers.sec-core`.
For example, set `shell_output_mask: enforce` to mask results from the mapped Shell tools.
Other tools, including MCP tools outside that mapping, skip this check.
Use `tool_output_mask` for all tools. If you enable both masks, AW checks Shell results twice.
Refresh the deployment binding if its manifest lacks the selected capability.

| Shell tools only | All tools | Action | Minimum severity |
| --- | --- | --- | --- |
| `shell_output_observe` | `tool_output_observe` | Report risk and keep the result | `warn` |
| `shell_output_mask` | `tool_output_mask` | Mask detected spans | `warn` |
| `shell_output_withhold` | `tool_output_withhold` | Replace the entire text slot with a notice | `warn` |
| `shell_secret_mask` | `tool_secret_mask` | Mask detected spans | `deny` |

Use `best_effort` for observation. For masking or withholding, use `enforce` to withhold the result if the check fails.
With `best_effort`, a recoverable failure preserves the input to that step. This can expose unmasked text.
You can also enable `shell_scan` to check commands before execution.

To mask output before compression on the same target, list `sec-core` before `tokenless` under `providers`.
Set `sec-core.tool_output_mask` to `enforce` and `tokenless.tool_output_compression` to `best_effort`.
Check that `aw config show` lists `scan_tool_output` before `post_tool` under `tool.after`.
If masking fails, AW skips compression. If compression fails with a recoverable Provider error, AW keeps the masked result.

### Preserve signed download links

For `aw/v1alpha1`, edit `spec.providers.security.config` in [aw.tool-pii.yaml](../../../../../providers/agent-sec-core/examples/aw.tool-pii.yaml).
Keep `on_error: withhold_result` on the output step. To preserve only download links, use `output_exempt_url_hosts` alone. List only hosts whose download service you trust.

```yaml
pii:
  input_mode: block
  output_mode: mask
  output_exempt_url_hosts: [downloads.example.com]
```

For example, `scan_tool_output` can keep `https://downloads.example.com/file?token=Synthetic_1234567` intact while it masks a separate secret on the same line. If a rescan still detects a risk, the Provider withholds the entire text slot.
The Provider substitutes only the query key during scanning. The scanner still checks the value, path and surrounding text.
The host list applies to every tool in this step. The Provider does not verify the signature or the origin of the text.

- Use an exact lowercase ASCII DNS name with at least two labels and up to 253 characters. Each label accepts 1–63 letters, digits or internal hyphens. Start the last label with a letter.
- Use a standalone `https://host/path?key=value` delimited by ASCII whitespace, double quotes or text boundaries. With an ideographic space (U+3000) or a non-breaking space (U+00A0) as the delimiter, the Provider scans the link as usual.
- Use one key from `token`, `access_token` or `sig`. The path and nonempty value accept ASCII letters, digits and `-._~`. The path also accepts `/`.
- Other forms, including credentials in the authority, ports, fragments and additional parameters, receive the normal scan. An existing `?~` marker disables substitution for that scan. If masking changes a marked link or the marker sequence, the Provider returns `unsupported_pii_result`.

Use `output_exempt_tools: [mcp__files__link]` under `pii` only if you trust **all** output from that tool.
The Provider checks `event.tool.name` before it checks the host list. An exact, case-sensitive match skips the entire output scan and returns `observe` with `pii_tool_exempt`.
Even if the host also matches, this step leaves the entire result unchanged, including any secrets next to the link.
Use up to 256 ASCII characters per name, with at least one letter or digit. The other permitted characters are `_.:-`.

Each list accepts up to 128 entries and defaults to empty. Remove both lists to restore normal output scanning.
The lists affect only `scan_tool_output`. Input and final output checks still apply. In `replace_result` mode, a remaining finding at the configured threshold withholds the entire slot.

### Set the PII threshold

In `aw/v1alpha1`, set `config.pii.min_severity` for user input, tool input, tool output and final output checks.
For example, `pii: {input_mode: block, output_mode: mask, min_severity: deny}` lets a warning pass with `pii_pass`.
The backend rules determine the severity. Omit `min_severity` to restore the default threshold.

In `mask` mode, a `deny` finding triggers V2 masking of all detected spans, including warnings.
If the authorized slot contains the entire JSON result, this includes email addresses in other fields.
If masking changes a retained field such as `stderr`, even for a warning, the Provider returns `unsupported_pii_result` without a replacement.
This rule applies to single and paired text paths even when only the decoded text triggers `deny`.

For `shell_secret_mask` and `tool_secret_mask`, `best_effort` reports this error and keeps the original result, including the credential.
To prevent delivery of the original result, use `enforce` on an entrypoint that supports withholding.
In `aw/v1alpha1`, set `on_error: withhold_result` on the output step for the same protection.

Start from [aw.tool-pii.yaml](../../../../../providers/agent-sec-core/examples/aw.tool-pii.yaml) (`scan_tool_input` with `on_error: block`; `scan_tool_output` with `on_error: withhold_result`).

- Structured inputs/results are scanned both as JSON and per decoded string/key within the shared invoke budget.
- `pii.output_mode: mask` requires a V2 backend returning a consistent nonempty `summary.ruleset_id` across every scan (missing -> `missing_ruleset_id`, changed -> `ruleset_changed`). V1 backends still work with `observe` and `replace_result`.
- On a risk, the Provider clears authorized text slot(s) (supporting dual `text_paths`) and scans retained metadata/stderr. Risks outside authorized slots return `unsupported_pii_result`.
- `replace_result` writes `Sensitive data detected by AW; content withheld.`; `mask` adopts the backend's masked text only after verifying the full-JSON redaction is confined to the slot and the reconstructed result passes rescanning (otherwise falls back to the withheld message when risk is slot-only).
- JSON escapes or field context can change a match boundary. Whenever a full-JSON redaction differs from the masked slot, including warning-only full-JSON redactions triggered by a decoded `deny`, the Provider checks the V2 finding types and character ranges against the decoded slot. If the findings are incomplete or a match has no decoded counterpart, the Provider withholds the slot. It also rescans the masked text in its decoded field context.
- Size `max_output_bytes` for expected masked output (e.g. `65536`–`524288`). Remove duplicate native PreToolUse/PostToolUse PII hooks when AW owns those phases.

## Tool failure diagnostics

The [aw.violations.yaml example](../../../../../providers/agent-sec-core/examples/aw.violations.yaml)
enables only `inject_violation_reason` on Linux. It needs no `agent-sec-cli`, Policy administrator rights or PII configuration.

1. Enable the [unreleased V2 process diagnostic RPC](../../../../user-guide/en/agent-sec-core/policy-cli.md#query-process-file-denials-unreleased-v2)
   with `--diagnostic-uid` for the Provider's effective UID. Any Agent or tool
   sharing this UID and socket access can also read raw reasons across UIDs.
2. Copy `aw.violations.yaml` to your working directory. Set the absolute
   Provider path and `--socket` in `transport.argv`. Use the same daemon
   socket as scans. Replace any earlier socket mapping under
   `violation_diagnostic` with `violation_diagnostic: true`.
   Grant `include_process_identity: true` only to a trusted Provider.
   It shares the process reference without granting socket access.
   AW, the Agent and SecCore need the same PID view. The Agent and
   Provider must share a mount namespace and filesystem root.
3. Keep `observe` and `replace_result` on the `tool.after` step. Leave
   `match.tools` unset to cover all tools. No `config.tools` mapping is
   needed. With `qwenpaw` on `PATH`, [initialize QwenPaw and configure its
   model](../agents/qwenpaw.md#start-qwenpaw). Use its absolute working
   directory below. Configuration validation does not check it.

   ```bash
   aw config validate --config aw.violations.yaml
   export QWENPAW_WORKING_DIR=/absolute/qwenpaw-home
   aw run --config aw.violations.yaml --agent app -- --host 127.0.0.1 --port 8096
   ```

**When a query runs.** AW must explicitly report `error` in
`event.tool.result_projection.status`. The Provider verifies the managed
process generation and root socket peer, then sends only `violations.query`
and the Agent PID, waiting up to 250 ms. The Provider skips the query
without a trusted identity or projection, or for `denied`, `interrupted` or `success`.
OpenClaw can project native `denied`, `cancelled` or a nonzero exit code
alone as `error`. QwenPaw can report `error` for a refusal before execution.

**What a match means.** SecCore currently reports read, write and delete
denials for exact file targets in the same process tree over the last five seconds.
`resource: null` is valid. Other tools can trigger a lookup, but this
endpoint cannot report network denials. The query carries no call ID and
does not match paths or tool actions. Earlier or concurrent calls may
account for the events, so they cannot establish causation.

**Check visibility before enabling.** The model and user may see raw paths
or internal details in SecCore's `reason` even with `resource: null`.
The Provider lists up to three distinct nonblank reasons in response order
(up to 160 UTF-8 bytes each). If none are available, it reports only a recent denial.

**When text changes.** After lookup, the Provider appends an `[AgentSecCore]`
hint only to verifiable, nonblank projected text up to 16 KiB. Both declared `text_paths`
must agree with the projection. A single text replacement leaves status,
call ID and exit information to AW and the Adapter's native contract.
No access, missing or invalid evidence, truncated responses and timeouts
leave the original result unchanged.

Injection does not scan or redact text. To scan the combined result,
configure `scan_tool_output` separately after injection.

## Validate Skills before loading

Set `config.skill: true` with `mode: block` and add `check_skill` (`effects: [observe, block]`, `on_error: block`) on:
- `tool.before` for `native:qoder-sdk:Skill`, `native:qwenpaw:Skill`, `native:agentscope:Skill`, and `native:hermes:skill_view`.
- `input.submit` for Pi (`event_adapters: {"input.submit": ["pi"]}`; verifies `manifestHash` and `.skill-meta/latest.json` against captured `SKILL.md` digest; plain text with `null` skill fields returns `observe/skill_not_requested`). See [Pi Skill submissions](../agents/pi.md#validate-skill-submissions).

| Ledger status | Reason code | `mode: block` |
| --- | --- | --- |
| `pass` | `skill_pass` | Allow native loading |
| `none` | `skill_unsigned` | Block |
| `drifted` | `skill_drifted` | Block |
| `warn`, `deny` | `skill_warn`, `skill_deny` | Block |
| `tampered` | `skill_tampered` | Block |
| `error`, malformed output, transport/timeout | Provider error | Apply `on_error` |

Adapter resolution rules:
- **Qoder SDK `1.0.56` / Worker `1.1.78`**: Checks unique local assets across `settingSources` (refreshes cache, rejects duplicate/case-colliding names, local Workflow JS scripts, plugin-qualified/built-in Skills, and project-source Skill checks after any `Read` attempt—use a fresh Query or `settingSources: ["user"]`).
- **QwenPaw `2.2.2.post1` / AgentScope `2.0.6`**: Uses native `SkillViewer` resolver and pins `SKILL.md` per call (stock loaders skip BOM assets).
- **Hermes local chat**: Uses native `_locate_skill`, checks canonical directory, and pins raw `SKILL.md` (local directory main manifests only; flat files/`file_path`/plugins return resolution errors).

## Trace correlation

The bridge passes `--trace-context` JSON with `agent_name` set to the Adapter ID, extracting `trace_id`, `session_id`, `run_id`, `call_id`, and `tool_call_id` (snake_case/camelCase) from `event.native` (OpenClaw: `native.event` -> `native.context`; Hermes: `native` -> `native.extra`; Qoder/Claude prefer `tool_use_id`; Pi/QwenPaw/AgentScope use `native.tool_call.id`). Values are trimmed strings capped at `256` Unicode chars (`...[truncated]`). See [trace_context.rs](../../../../../providers/agent-sec-core/src/trace_context.rs).

## Try candidate effects locally

From `src/aw`, after configuring `aw.sec-core.yaml` with `mode: block`:

```bash
./target/debug/examples/host aw.sec-core.yaml tool.before Bash '{"command":"echo safe"}'
./target/debug/examples/host aw.sec-core.yaml tool.before Bash '{"command":"rm -rf /"}'
./target/debug/examples/host aw.sec-core.yaml tool.after Bash '{"command":"echo safe"}'
```

Confirm synthetic outputs `code_pass`, `block/code_risk`, and `tool_observed` (`adoption: not_tested`; no commands execute). To disable, remove the Provider and its steps from `aw.yaml`.
