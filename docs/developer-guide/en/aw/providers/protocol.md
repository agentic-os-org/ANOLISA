# Provider protocol and capability admission

[中文版](../../../zh/aw/providers/protocol.md)

[Design index](../../../../../src/aw/docs/design/en/README.md) · [Architecture](../../../../../src/aw/docs/design/en/architecture.md)

`aw-provider` defines the `aw-provider/v1alpha2` stdio JSON protocol for external policy programs and validates requests, responses, and capabilities offline.
The Host (`aw-host`) executes Providers via `aw-exec`, and `aw-adapter` adopts returned effects in native frameworks; see the [capability matrix](../../../../user-guide/en/aw/capabilities.md#hook-support-matrix).

## Transport contract

- **One process per method**: The Host launches `transport.argv` (no shell expansion), writes one UTF-8 JSON object to stdin, and closes stdin.
- **Stdout vs. stderr**: Write one UTF-8 JSON object to stdout; write diagnostics to stderr.
- **Exit status**: Exit `0` for both allow and policy `block`. Any nonzero exit, invalid JSON, oversized payload, identity mismatch, or invalid effect is an execution failure governed by `on_error` (never converted into a policy `block`).
- **Limits & schemas**: Messages are capped at `1 MiB` and `32` nesting levels (a Host may set a lower limit), with no duplicate keys, trailing documents, or unknown envelope fields.
  - [Request schema](../../../../../src/aw/crates/aw-provider/schemas/request-v1alpha2.schema.json)
  - [Response schema](../../../../../src/aw/crates/aw-provider/schemas/response-v1alpha2.schema.json)
- **Version matching**: Discovery rejects protocol version mismatches; upgrade Provider binaries and configuration together.

In Rust, `Protocol::new` compiles both schemas offline, `Protocol::parse_request` validates requests, and `Protocol::check_response` returns `Reply::Description`, `Reply::Configuration`, or `Reply::Invocation`.

<a id="three-methods"></a>

## Provider methods

Every request includes `api_version`, `method`, and `request_id`; the Provider must echo `api_version` and `request_id`.

| Method | Called when | Key request fields | Key success response fields |
| --- | --- | --- | --- |
| `describe` | Discovery / admission | `api_version`, `method`, `request_id` | `operations[]` (`name`, `events`, `effects`, optional `event_adapters`), optional `approval_release` |
| `validate_config` | Config admission | `config` (private JSON object) | `status: "ok"` (or `status: "error"`, `error_code`) |
| `invoke` | Runtime Hook evaluation | `operation`, `config`, `config_revision`, `budget_ms`, `allowed_effects`, `input_digest`, `identity`, `event` | `input_digest` (echoed), `effects[]` |
| [`approval_release`](#optional-approval-release) | An opted-in Provider's `tool.before` approval ends without permission | `invoke_request_id`, `approval_id`, `event_id`, `step_id`, `outcome`, `config` | `status: "ok"` |

### `describe`

```json
{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"describe-1"}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"describe-1","status":"ok","operations":[{"name":"check","events":["tool.before"],"effects":["observe","block"]},{"name":"record","events":["tool.after"],"effects":["observe"]}]}
```

- Declares up to `64` uniquely named operations across the 16 AW events, grouped into lifecycle events (`session.start`, `session.end`, `compact.after`), decision gates (`input.submit`, `permission.request`, `turn.stop`, `model.before_request`, `compact.before`, `security.violation`), and mutation gates (`tool.before`, `tool.after`).
- Optional `event_adapters` (e.g. `{"input.submit":["pi"]}`) restricts an event to 1–64 Adapter IDs (`[a-z][a-z0-9-]{0,127}`). Admission rejects mismatched Adapters regardless of `on_error` (requires a Host supporting `event_adapters`).

### `validate_config`

```json
{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"validate-1","config":{"rule_sets":["command-safety"]}}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"validate-1","status":"ok"}
```

The Provider owns the `config` JSON schema and must reject invalid settings. AW binds the check result to that exact config object.

### `invoke`

```json
{"api_version":"aw-provider/v1alpha2","method":"invoke","request_id":"invoke-1","operation":"check","config":{"blocked_tools":["Bash"]},"config_revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","budget_ms":5000,"allowed_effects":["observe","block"],"event":{"name":"tool.before","agent":{"adapter":"qoder","binding_id":"qoder","instance_id":"inst-1"},"session_id":"sess-1","tool":{"name":"bash","native_name":"Bash","call_id":"call-1","input":{"command":"ls"},"result":null},"native":{}},"identity":{"configuration":{"config_revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","deployment_id":null,"provenance":"platform_confirmed"},"instance":{"target":"qoder","instance_id":"inst-1","startup_generation":"f046ddf1d886f3288ab54ede06cc962b9adc8486e37313b6e3a85fb62c6dbccb","managed_target":null,"provenance":"platform_confirmed"},"session":{"instance_id":"inst-1","native_session_id":"sess-1","binding_generation":"8c7285878b143f2ae6854f6fff028852bfb1279335f100b9447e34874c7b27f1","provenance":"application_reported"},"invocation":{"task_id":null,"call_id":"call-1","tool_name":"bash","input_sha256":"4cf29611a66934862f29acfcc817e30b905c1ab73d5e65831413eb6b454d49db","provenance":"application_reported"}},"input_digest":"sha256:8755b1d11db881b393b36d752d17c984dd238793b3686649ac98c5e78ccf6b3d"}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"invoke-1","status":"ok","input_digest":"sha256:8755b1d11db881b393b36d752d17c984dd238793b3686649ac98c5e78ccf6b3d","effects":[{"type":"block","reason_code":"tool_policy"}]}
```

| Field | Meaning |
| --- | --- |
| `operation`, `config` | Selected operation and validated private settings |
| `config_revision` | 64-char lowercase hex SHA-256 of the caller's exact configuration |
| `budget_ms` | Positive remaining execution budget enforced by the Host |
| `allowed_effects` | Effects admitted for this operation and event |
| `event.cwd` | Optional absolute Host-bound working directory (`<= 4096` chars, no control chars) |
| `event.agent` | Adapter ID, `binding_id`, and nullable `instance_id` |
| `event.session_id`, `event.tool.call_id` | Nonempty string on session/turn/submit/model/compaction events; nullable on tool events |
| `event.tool` | `name`, `native_name`, `call_id`, `input`, `result` (`result: null` on `tool.before` / `permission.request`) |
| `event.turn_id` | Required on `input.submit` and `turn.stop`; optional on model/compaction; omitted on tool/session lifecycle |
| `event.input.text` | Complete user submission text (`tool` absent) |
| `event.native` | `{}` on model/compaction; native callback snapshot otherwise (`aw_turn_id` on submissions) |
| `input_digest` | `sha256:<hex>` binding computed over compact JSON by `Protocol::bind_invocation`; echoed verbatim by Provider |

Response rules:
- Return up to `64` candidate effects (`[]` imposes no restriction; lifecycle events accept `observe` only).
- On error, return `status: "error"` and `error_code` without success fields (`reason_code` and `error_code`: 1–128 chars `[A-Za-z0-9._-]`).
- Integer literals must fit `i64` (negative) or `u64` (nonnegative); decimals/exponents use finite IEEE-754 `f64`.

### Identity

Every `invoke` carries four `identity` layers, each with `provenance` (`platform_confirmed`, `peer_verified`, `application_reported`, or `unknown`):

| Layer | Fields |
| --- | --- |
| `configuration` | `config_revision`, reserved `deployment_id` (`null` in local Service) |
| `instance` | `target`, root `instance_id`, `startup_generation`, optional process reference in `managed_target` |
| `session` | Root `instance_id`, `native_session_id`, `binding_generation` |
| `invocation` | Scoped `task_id`, `call_id`, normalized `tool_name`, `input_sha256` |

Use `identity.instance.instance_id` and `identity.session.binding_generation` to correlate across session start, tool callbacks, and session end (`event.agent.instance_id` identifies the active task scope; reserved task generation appears in `binding.task_version`). AW checks the grant separately for each `invoke` and `execute_obligation` recipient.

#### Root process identity

Set `include_process_identity: true` on the trusted `aw-provider/v1alpha2` definition, alongside `config`. Private configuration and Hook data cannot grant access. Enable this option only after the recipient supports the object form of `identity.instance.managed_target`.

**Migration from string references.** Earlier `aw-provider/v1alpha2` schemas allowed a string `reference` for `kind: linux_process`. This kind now requires an object with `pid`, `start_ticks`, `pid_namespace` and `boot_id`. To keep an opaque string, configure the sender and receiver to use a different `kind` that both support. Integrations that use the default `managed_target: null` need no changes.

The Service checks the root process before each authorized request. Child tasks use the same root. The reference identifies the managed Agent (`platform_confirmed`) or the verified owner of an application instance (`peer_verified`). A shared host can run several sessions. A tool worker can run in a separate process.

```json
{
  "kind": "linux_process",
  "provenance": "peer_verified",
  "reference": {
    "pid": 42,
    "start_ticks": 456,
    "pid_namespace": "pid:[123]",
    "boot_id": "12345678-1234-1234-1234-123456789abc"
  }
}
```

Treat `null` as unavailable. This is the default and also applies if the Service cannot verify the reference. Before you apply a process policy, verify the sender's authority and use the same Linux procfs PID view as the Service. Match all four fields against the live target. Read `start_ticks` from field 22 of `/proc/<pid>/stat`, `pid_namespace` from the `/proc/<pid>/ns/pid` link and `boot_id` from `/proc/sys/kernel/random/boot_id`. If the view or identity differs, stop the binding. A PID can be reused. The request digest covers this reference but grants no authority.

### Model sends and context compaction

Each event below requires a concrete instance and session (see [Model send checks](../deployment/native-sdk.md#check-each-model-send), [Framework-free SDK](../deployment/native-sdk.md#framework-free-integration), and [Wire samples](../../../../../src/aw/crates/aw-provider/tests/fixtures/model-compaction.json)):

| Event | Metadata | Effects and adoption boundary |
| --- | --- | --- |
| `model.before_request` | `model_request`: session-unique `request_id`, 1-based `attempt`, `model`, `api` (`responses` \| `chat-completions` \| `anthropic-messages`), `body_sha256` (pre-compression) | `observe`, `block` (stops exact send before transport; retries/fallbacks/body changes each require a fresh decision) |
| `compact.before` | `compaction.id`, `trigger` (`manual` \| `automatic` \| `unknown`), optional `context_revision` | `observe`, optional `block` (when native denial preserves active history); fires once per logical attempt after content selection |
| `compact.after` | Same `compaction.id` and `trigger`, plus committed `context_revision` | `observe` only after native commit (cancelled, failed, or no-op summaries emit no event) |

- **Compaction context opt-in**: By default, `compact.before` sends metadata only (`event.native: {}`). To share `event.compaction_context` (`{"scope":"selected"|"history","messages":[...]}`, 1–4096 objects, `<= 256 KiB`) with one structured Provider, the deployer must set `include_compaction_context: true` on that Provider's top-level definition (not inside private `config`). See [compress2file](../../../../../providers/compress2file/README.md).
- **API family mapping**: `responses` (OpenAI Responses, Codex `wire_api="responses"`, Pi `openai-responses`), `chat-completions` (Pi `openai-completions`), `anthropic-messages` (Pi `anthropic-messages`).

## Optional approval release

If your Provider reserves resources for a `tool.before` request, add `"approval_release": true` to the top level of its `describe` response.
Upgrade the Host first. Older Hosts reject unknown fields. Omit the field or set it to `false` to disable notifications.

After a pending `ask` ends without approval, AW sends at most one `approval_release` request to the originating Provider.
The outcome is `denied` for rejection, `expired` for approval timeout, or `cancelled` for cancellation, disconnection, closure or a changed snapshot.
Successful approvals and native `permission.request` prompts do not send this notification.

```json
{"api_version":"aw-provider/v1alpha2","method":"approval_release","request_id":"release-1","invoke_request_id":"invoke-1","approval_id":"approval-1","event_id":"event-1","step_id":"confirm","outcome":"denied","config":{}}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"release-1","status":"ok"}
```

Match the full `invoke_request_id` to the original `invoke` request ID. Release only that reservation.
If the target requires an opted-in Provider for a mandatory step or route, AW generates a random prefix at discovery.
This prefix keeps invocation IDs distinct across restarts and PID namespaces.
Providers that only perform `best_effort` observations on this target cannot request approval. Their invocation IDs keep the standard format.
The message also identifies the approval, Service event and step. It carries the original Provider configuration and omits tool and session data.
Echo the notification's own `request_id` and return only the acknowledgement above, or a standard error.
AW rejects effects and decisions on this channel.

AW returns the denial before cleanup. When you release an instance, AW waits for its cleanup to finish before it confirms the release.
If the wait times out, keep the instance files and retry the release. A notification timeout permits release once AW verifies process group cleanup.

If AW cannot verify cleanup, the instance stops accepting work. Release of the instance or its parent returns `instance_cleanup_unconfirmed`.
The affected bindings stay in `draining` for this Service generation. AW never resends the notification.
Keep the files. Verify that the Provider and its descendants have stopped before you remove the files.
Do not send a signal to a PID from the error. To reclaim the binding slots, drain other work, restart the Service and register again.

The exchange has an independent deadline of at most 250 ms, capped by the Provider timeout and the cleanup caller's deadline.
On timeout, AW sends SIGTERM to the process group. The wrapper has up to 250 ms to stop nested commands before forced cleanup. Group verification has a separate one-second limit.
AW reserves separate cleanup slots, up to the smaller of 8 and `spec.daemon.limits.calls`. AW skips delivery and records `release_limit` when all cleanup slots are busy. Make release idempotent and retain an expiry fallback for lost notifications.

If notification fails, AW keeps the tool blocked and records the failure in the private approval audit.
If AW cannot create or append to that audit, it increments `result.approval_release_audit_gaps` in `aw service status`.
The primary audit health stays unchanged.

## Offline admission

`admission::preflight(config, target, capabilities)` checks static requirements without starting processes; `admission::admit` validates every enabled selected step against checked Provider `describe` / `validate_config` evidence and trusted `AdapterCapabilities`.

| Request | Admission result |
| --- | --- |
| `session.start`, `session.end`: `observe` | Accepted with Provider + Adapter support (blocking, mutations, tool selectors, native steps rejected) |
| `input.submit`, `turn.stop`: `observe`, `block` | Accepted with Provider + Adapter support (tool selectors and native steps rejected) |
| `tool.before`: `observe`, `block`, `ask`, `replace_input` | Accepted when both Provider and Adapter support every requested effect |
| `tool.after`: `observe` / `replace_result` | `observe` when supported; one or more trailing structured `replace_result` steps (no non-replacement step after them) |
| `security.violation`: `observe`, `block` | Accepted on verified final-result boundaries (e.g. DeepSeek Harness) |
| Unsupported enabled event (even with `required: false`) | Rejected |
| `events.tool.before.guard` or guarantee beyond `native_hook` | Rejected |

- **Error actions**: Lifecycle events (`session.start`, `session.end`, `compact.after`) allow `report` only; decision/pre-tool gates allow `report` or `block` (if Adapter supports blocking); `tool.after` allows `report` or `withhold_result` (where declared by Adapter).
- **`permission.request`**: Carries logical tool with `result: null` and admits `observe`, `block`, `ask`. An `ask` effect may include `reason_code`, `text`, and `requested_permissions` (`<= 16` categories, `<= 32` strings of `<= 512` chars each). A decision operation returning `decision: "ask"` without admitted `ask` blocks with `provider_decision_approval_required`.
- **Tool selectors**: Event and step `match.tools` intersect (`*`, `bash`, `file_read`, `file_write`, `native:<adapter>:<name>`); unmatched calls return Host `skipped` without launching the Provider. See [Events, effects, and tool selection](../configuration.md#events-effects-and-tool-selection).

## Standalone stdio example

Run [policy.rs](../../../../../src/aw/crates/aw-provider/examples/policy.rs) from the repository root to test `describe` and `validate_config`:

```bash
cd src/aw
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"demo-describe"}' | \
  cargo run --locked -q -p aw-provider --example policy
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"demo-config","config":{"blocked_tools":["example_tool"]}}' | \
  cargo run --locked -q -p aw-provider --example policy
```

Confirm that the second command prints:

```json
{"api_version":"aw-provider/v1alpha2","request_id":"demo-config","status":"ok"}
```

## PostTool text replacement

- Put all structured `replace_result` steps together at the end of the enforcing `tool.after` steps. AW rejects a later enforcing step without `replace_result`. Earlier observers and native Hooks inspect the original result.
- AW runs matching replacements in declaration order. After each replacement, AW updates `event.tool.result` and `event.tool.result_projection`. It sets `event.native` to `{}` so later Providers cannot read an original copy there.
- AW updates only the text slot that the Adapter will replace. Independent fields keep their values even if they contain the same text. When the Adapter declares paired `text_paths`, AW updates both paths.
- Only replacement steps receive the projection. It contains `text`, `status`, and `content_origin`. Optional fields are `command` and `text_paths` (two distinct JSON Pointers into `tool.result`).
- Each `invoke` response can contain one `replace_result` effect at most. This effect requires an input projection and a string `text`. A `block` effect can include bounded `text`.
- A skipped step, an empty effect list, or a recoverable `best_effort` Provider failure preserves the last checked replacement. This also applies to the final step. For the generic SDK, a recoverable `on_error: report` failure also preserves the replacement when you omit `assurance`.
- A failure with `on_error: withhold_result` withholds the output and skips the remaining replacements. Some Adapters also withhold output for other failures. See the [Codex rules](../agents/codex.md).
- Replacement preserves the native envelope and failure status. For foreground Bash failures in Qoder SDK, the Worker keeps the exit code in the message and removes the structured `exitCode`.
- Deploy matching CLI, Service, and Providers together: Host includes `event.cwd` on every `invoke`, which older closed-schema Providers reject.

### Tokenless composition

- At most one enforcing `replace_input` step is allowed on `tool.before`, and every enforcing step on that event must use `on_error: block`.
- **First-step logical rewrite** (`[replace_input]` + optional `observe`): Later checks see rewritten arguments (supported on Qoder, Claude SDK, QwenPaw, Hermes, Pi, AgentScope).
- **Last-step execution handoff** (after preceding checks or with `block`): Supported on Pi managed/SDK workers for built-in executors only (rejected on Hermes at admission because terminal checks run inside the tool).
- Read `event.cwd` for the bound workspace directory (`event.tool.input.cwd` / `workdir` may name a different directory).
- Legacy `block` retry suggestions remain supported; SDK-managed MCP handlers reject input replacement; recovery capability is currently `none`. See [Tokenless reference](tokenless.md) and [Core execution](../../../../../src/aw/docs/design/en/core-execution.md).
