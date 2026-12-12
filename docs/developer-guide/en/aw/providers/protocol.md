# Provider protocol and capability admission

[中文版](../../../zh/aw/providers/protocol.md)

[Design index](../../../../../src/aw/docs/design/en/README.md) · [Architecture](../../../../../src/aw/docs/design/en/architecture.md)

`aw-provider` defines the experimental `aw-provider/v1alpha2` interface for
external policy programs and checks their messages and requested capabilities
offline. It connects the unified configuration to a Provider contract without
starting a process, installing an Agent Hook or establishing a runtime binding.
Native integration belongs to `aw-adapter`, orchestrated by `aw-cli`; see the
[capability matrix](../../../../user-guide/en/aw/capabilities.md#hook-support-matrix) for supported capabilities.


## Transport contract

The execution contract is one process per method: the caller launches the
configured argv, writes one UTF-8 JSON object to stdin and closes stdin. The
Provider returns exactly one JSON object on stdout; diagnostic text belongs on
stderr. There is no implicit shell expansion. `aw-provider` specifies and validates
the messages; the [local Provider Host](../../../../../src/aw/docs/design/en/runtime/provider-host.md) executes them through `aw-exec`.

A policy block is a successful result and requires exit status zero. A nonzero
exit means execution failed, regardless of stdout. Invalid JSON, oversized
messages, mismatched identities and invalid output effects are failures, not
policy decisions. The Host must distinguish those failures when applying the
configured failure policy; this offline library does not apply native effects.

The request and response schemas are bundled with the crate:

- [Request schema](../../../../../src/aw/crates/aw-provider/schemas/request-v1alpha2.schema.json)
- [Response schema](../../../../../src/aw/crates/aw-provider/schemas/response-v1alpha2.schema.json)

`Protocol::new` compiles those schemas without network access.
`Protocol::parse_request` validates a request; `Request::as_value` exposes the
checked value. `Protocol::check_response` checks a response against that request
and returns `Reply::Description`, `Reply::Configuration` or `Reply::Invocation`.
Messages are limited to 1 MiB and 32 nesting levels; a Host may impose a smaller
output limit. Parsing rejects duplicate keys and additional JSON documents. Public envelopes
reject unknown fields; Provider-owned configuration and native payloads remain
JSON data rather than executable or interpreted settings.

During discovery, the Host rejects responses with a different Provider protocol
version. Upgrade the Provider binaries and configuration together.

## Three methods

Every request carries `api_version`, `method` and a request ID. The Provider must
return the same version and request ID. The caller supplies the ID and remains
responsible for its lifecycle and correlation with the chosen Provider instance.

| Method | Called when | Key request fields | Key success response fields |
| --- | --- | --- | --- |
| `describe` | Discovery / admission | `api_version`, `method`, `request_id` | `operations[]` (`name`, `events`, `effects`, optional `event_adapters`) |
| `validate_config` | Config admission | `config` (private JSON object) | `status: "ok"` (or `status: "error"`, `error_code`) |
| `invoke` | Runtime Hook evaluation | `operation`, `config`, `config_revision`, `budget_ms`, `allowed_effects`, `input_digest`, `identity`, `event` | `input_digest` (echoed), `effects[]` |

### `describe`

```json
{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"describe-1"}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"describe-1","status":"ok","operations":[{"name":"check","events":["tool.before"],"effects":["observe","block"]},{"name":"record","events":["tool.after"],"effects":["observe"]}]}
```

The description declares up to 64 operations and their supported events and
effects. Operation names must be nonempty and unique. A declaration is supplied by the Provider; it
cannot expand the Adapter's trusted capabilities or establish runtime identity.
The vocabulary recognizes all 16 configuration events. Provider execution
classifies runtime Hooks into three gate classes when the selected Adapter
supports the event and effect: lifecycle events (`session.start`,
`session.end`, `compact.after`), decision gates (`input.submit`, `permission.request`, `turn.stop`,
`model.before_request`, `compact.before`, `security.violation`) and slot-constrained mutation gates (`tool.before`,
`tool.after`).
Submission support requires a supported resident entrypoint such as Qoder SDK, QwenPaw or Pi; built-in Agent profiles declare `session.start`, `session.end` and `turn.stop` only after their native Sources are connected and verified.

An operation may restrict an event to specific Adapter IDs with optional
`event_adapters`, for example `"event_adapters":{"input.submit":["pi"]}`.
Each key must occur in that operation's `events`; each list has 1–64 unique IDs
of up to 128 lowercase ASCII letters, digits or hyphens, starting with a letter.
An omitted event has no Provider-declared Adapter restriction. Admission compares
the selected target's trusted Adapter ID with the list before native hooks become
ready. A mismatch rejects preparation regardless of `on_error`; it never silently
skips the step. This declaration constrains capability, not configuration selection.
Deploy a Host that understands this field together with such a Provider; older
Hosts reject the unknown field during discovery.

### `validate_config`

```json
{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"validate-1","config":{"rule_sets":["command-safety"]}}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"validate-1","status":"ok"}
```

`config` is a required JSON object. The Provider owns its schema and must reject unsupported or invalid
settings. AW checks the response and retains its association with the exact
validated configuration. A successful response does not validate Agent settings,
prove that rules were installed or authenticate the Provider executable.

### `invoke`

```json
{"api_version":"aw-provider/v1alpha2","method":"invoke","request_id":"invoke-1","operation":"check","config":{"blocked_tools":["Bash"]},"config_revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","budget_ms":5000,"allowed_effects":["observe","block"],"event":{"name":"tool.before","agent":{"adapter":"qoder","binding_id":"qoder","instance_id":"inst-1"},"session_id":"sess-1","tool":{"name":"bash","native_name":"Bash","call_id":"call-1","input":{"command":"ls"},"result":null},"native":{}},"identity":{"configuration":{"config_revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","deployment_id":null,"provenance":"platform_confirmed"},"instance":{"target":"qoder","instance_id":"inst-1","startup_generation":"f046ddf1d886f3288ab54ede06cc962b9adc8486e37313b6e3a85fb62c6dbccb","managed_target":null,"provenance":"platform_confirmed"},"session":{"instance_id":"inst-1","native_session_id":"sess-1","binding_generation":"8c7285878b143f2ae6854f6fff028852bfb1279335f100b9447e34874c7b27f1","provenance":"application_reported"},"invocation":{"task_id":null,"call_id":"call-1","tool_name":"bash","input_sha256":"4cf29611a66934862f29acfcc817e30b905c1ab73d5e65831413eb6b454d49db","provenance":"application_reported"}},"input_digest":"sha256:8755b1d11db881b393b36d752d17c984dd238793b3686649ac98c5e78ccf6b3d"}
```

```json
{"api_version":"aw-provider/v1alpha2","request_id":"invoke-1","status":"ok","input_digest":"sha256:8755b1d11db881b393b36d752d17c984dd238793b3686649ac98c5e78ccf6b3d","effects":[{"type":"block","reason_code":"tool_policy"}]}
```

An invocation supplies the configured operation, private configuration,
configuration revision, remaining budget, admitted effects, normalized event and
an opaque input digest. The bundled JSON Schema checks envelope and per-event
field shapes, while `Protocol` additionally enforces per-event gate effect
boundaries and request-response correlation. A checked successful response
returns that same digest and a list of candidate effects. An empty list imposes
no additional restriction; `observe` requests observation. `block` rejects a
pending submission, premature turn stop or tool call, or withholds a final tool
result at an Adapter boundary that supports `security.violation`; lifecycle
events (`session.start`, `session.end`, `compact.after`) accept `observe` only. Candidate effects
write no audit record in this library and grant no native permission.
`Outcome::requests_block()` reports only whether that candidate effect is present.

| Invocation field | Meaning |
| --- | --- |
| `operation`, `config` | Selected Provider operation and its validated private settings |
| `config_revision` | SHA-256 of the caller's exact configuration document, encoded as 64 lowercase hex characters |
| `budget_ms` | Positive remaining execution budget supplied and enforced by the Host |
| `allowed_effects` | Effects admitted for this operation and event |
| `event.cwd` | Optional Host-bound working directory. An absolute path starting with `/`, at most 4096 characters, with no control characters |
| `event.agent` | Adapter, configured `binding_id` and nullable runtime `instance_id` |
| `event.session_id`, `event.tool.call_id` | Native identifiers; non-empty string on session, turn, submission, model and compaction events, or null when unavailable on tool events |
| `event.tool` | `name`, `native_name`, `call_id`, `input` and `result` on `tool.before`, `permission.request`, `tool.after` and `security.violation`. The first two require a null `result` |
| `event.turn_id` | Required on `input.submit` and `turn.stop`. Model and compaction events carry the native turn ID when available and omit it for session-scoped work outside a turn. Tool and session lifecycle events omit it. |
| `event.input.text` | Submission-only complete user text; `tool` is absent |
| `event.native` | Empty on model and compaction events. Other Adapter callback snapshots retain native data; submission snapshots include an Adapter-issued `aw_turn_id` |
| `input_digest` | Opaque binding generated for the complete invocation |

The event preserves the configured Adapter and binding, native session and call
identifiers when available, the arbitrary tool name, JSON arguments, tool result
and original native payload. Missing identifiers remain null. JSON object keys
may contain Unicode. Negative integer literals must fit `i64`, and nonnegative
integer literals must fit `u64`; out-of-range integer literals are rejected.
Decimal and exponent forms use finite IEEE-754 `f64` values. Arbitrary-precision
numbers and lossless round trips of the original numeric spelling are not
supported; large identifiers represented as strings remain strings.

Private values and tool results retain their JSON types and Unicode data within
these numeric limits. A string result is not silently parsed as another object,
and a null result does not certify success. This protocol does not infer that an
unknown tool is a shell command or certify the provenance of its arguments.

`Protocol::bind_invocation` accepts a local invocation without `input_digest`,
hashes its compact JSON serialization and adds the `sha256:`-prefixed binding.
`parse_request` verifies that binding; the Provider echoes it in its response.
Providers need not reproduce the serialization. This digest domain is separate
from the stricter canonical wire encoding in `aw-contracts`. Matching digests do
not authenticate the sender or prove adoption. `config_revision` identifies the
configuration supplied by the caller; the library checks its shape, not the
existence or contents of a configuration file.

An error response uses `status: "error"` and `error_code`, without success fields.
A malformed response or a Provider error produces a protocol error. It cannot be
converted into a successful `block` result by the Provider protocol checker.
At most 64 effects may be returned. `reason_code` and `error_code` contain 1–128
ASCII letters, digits, underscores, hyphens or periods. The library's error
display omits untrusted codes and payloads; callers control any diagnostic use.

### Identity

Every `invoke` carries `identity` alongside `event`. Deployment and instance
authority come from the admitting runtime. The application supplies native
session and tool semantics through its Adapter.

| Layer | Identity fields |
| --- | --- |
| `configuration` | `config_revision` pins the exact policy bytes. `deployment_id` is reserved and null until a trusted deployment source exists. |
| `instance` | `target`, root `instance_id`, opaque `startup_generation`, and reserved `managed_target` with `kind`, `reference` and its own `provenance`; it remains null in the local Service. |
| `session` | Root `instance_id`, `native_session_id` and `binding_generation`. The correlation key is scoped to the admitted root instance and its process generation when available. |
| `invocation` | `task_id` when scoped, `call_id`, normalized `tool_name` and `input_sha256` for compact JSON tool input or submission input. |

Each layer carries `provenance`. `platform_confirmed` identifies authority
from the managed launcher or service configuration. `peer_verified` identifies
a process matched to operating-system peer identity. `application_reported`
identifies native semantic claims in that context. `unknown` identifies an
unavailable source. The local Service leaves deployment and managed-target
references null until a trusted deployment source supplies those facts.

`event.agent.instance_id` identifies the callback scope when a task is active.
Use `identity.instance.instance_id` and `identity.session.binding_generation`
to correlate session start, request and tool callbacks, and session end. A native
session name is local to its instance. When a native request has a reservation,
the eligible action binding records its generation in `binding.task_version`.
The Provider reuses the Host's `input_digest`, which covers the
complete identity and event along with the other invocation fields. Provenance is
asserted by the admitting runtime; a Provider cannot independently verify it.

An `execute_obligation` request carries the admitted action's `identity` and
`binding`. The binding instance must equal the invocation's task or root instance.
`Protocol::bind_obligation` requires that existing identity and never invents one
from an incomplete callback.

### Model sends and context compaction

The three events below use the existing `spec.events` policy, Provider envelope and task binding. Each requires a concrete instance and session. A native profile must independently demonstrate the event and each requested effect before admission. Applications that own the final send can [enable model checks explicitly](../deployment/native-sdk.md#check-each-model-send) with `sdk/application`. The [application SDK](../deployment/native-sdk.md#framework-free-integration) exposes `compact.before` for observation. Check the [capability matrix](../../../../user-guide/en/aw/capabilities.md) for each native entry.

| Event | Private invocation metadata | Effects and adoption boundary |
| --- | --- | --- |
| `model.before_request` | `model_request` carries a session-unique logical `request_id`, one-based `attempt`, effective `model`, protocol family `api` (e.g. `responses`), and `body_sha256` (lowercase SHA-256 of the final encoded application body before transport compression). | `observe` inspects metadata. `block` stops this exact send before the transport receives it. The first send, retry and fallback each require their own decision; a changed body invalidates the previous one. |
| `compact.before` | `compaction.id` identifies one session-local compaction attempt. `trigger` is `manual`, `automatic` or `unknown`. Optional `context_revision` names the active history before compaction. | `observe` observes a compaction attempt. A profile may declare `block` when native denial preserves the active history. |
| `compact.after` | The same compaction identity and trigger, with the committed `context_revision` when available. Both phases may omit `turn_id` outside a turn. | `observe` only after the native runtime commits the new history. Cancellation, a failed summary or a no-op produces no committed event. A profile may expose either phase independently. |

Once the runtime selects content to compact, the Source captures `compact.before` before the first fold or summary. Skip pressure checks, automatic triggers below threshold and empty selections. Omit `turn_id` for manual compaction outside a turn.

Each attempt has one logical event. Delivery can fail. Reuse `compaction.id` across batches, internal retries and redelivery. Assign a fresh ID to each independent attempt, even within the same turn. Failure, cancellation or unchanged history leaves the captured event intact.

The shared PreCompact command generates a fresh ID per invocation. Adapters using it must invoke it once per attempt.

Each profile must state whether the native entry waits for Providers to finish within budget. With asynchronous delivery, a Provider may run after the new history commits. The default event carries metadata only.

To share content with one structured Provider, the deployment owner sets
`include_compaction_context: true` alongside its `protocol` and `transport`.
The private Provider config and capability manifest cannot grant access.
The Host omits `event.compaction_context` for other Providers. On
`compact.before` a participating Source can supply `{"scope":"selected","messages":[{"role":"user","content":"example"}]}`.
Scope `selected` covers the chosen messages and `history` covers the application's full active history.
The snapshot holds 1–4096 JSON objects in native order, at most 256 KiB in compact JSON.
Message fields follow the Source. Treat missing content as unavailable and avoid
reading transcript paths. The lifecycle audit retains metadata only.
See [compress2file](../../../../../providers/compress2file/README.md) for a runnable example.

The Adapter maps native protocol identifiers to an AW API family before constructing the event. Use `responses` for OpenAI Responses, including Codex `wire_api="responses"` and Pi `api="openai-responses"`. Use `chat-completions` for OpenAI Chat Completions (Pi `openai-completions`) and `anthropic-messages` for the Anthropic Messages wire format (Pi `anthropic-messages`). A compatible custom endpoint uses the same family as its actual wire format. The shared request schema accepts only these three values. To introduce a wire protocol, add its public name to the schema before an Adapter advertises support.

Background title generation and manual compaction summaries can issue model requests within a session outside a user turn. Their request ID, attempt, session ID and instance ID still bind each decision.

A Provider can evaluate the target model, API family, send attempt and exact body fingerprint. This metadata profile exposes no headers, URL, message body or summary; its `native` object must be empty. Policies that inspect prompt text or tool schemas need a separately authorized content projection. A summarizer's model send and a history commit use their respective events. Acceptance for blocking must show zero matching sends at the model endpoint or an unchanged history on denied compaction. [Wire samples](../../../../../src/aw/crates/aw-provider/tests/fixtures/model-compaction.json)

## Offline admission

`admission::preflight(config, target, capabilities)` checks enabled configuration
requirements against the supported profile and trusted Adapter capabilities
without discovery or process execution. The Host runs it before starting any
Provider. Its returned steps remain candidates; preflight does not establish
Provider support.

`admission::admit` accepts a statically checked `aw_config::Configuration`, a
target ID, caller-trusted `AdapterCapabilities` and Provider evidence keyed by
the configured Provider IDs. Each Provider entry includes a checked description
and checked private-configuration validation. Adapter evidence identifies the
Adapter, version, entrypoint and supported event/effect pairs; the caller must
obtain those facts from a trusted source appropriate to the actual runtime.

Admission verifies that every enabled selected step has a supported operation,
event and effect, and that its validation evidence matches the Provider's exact
private configuration. Successful admission returns checked steps. It does not
return a Core `PreparedPlan`, install a binding, start an Agent or report `Ready`.
The current transport profile requires `stdio` at location `agent`. Disabled
events and steps need no discovery evidence. Step order within an event is
preserved; admission does not schedule distinct events or choose parallelism.

| Request | Admission result |
| --- | --- |
| `session.start`, `session.end`: `observe` | Accepted with Provider and Adapter support; blocking, mutations, active tool selectors and raw native-hook steps are rejected |
| `input.submit`: `observe`, `block` | Accepted with Provider and Adapter support; tool selectors and raw native-hook steps are rejected |
| `turn.stop`: `observe`, `block` | Accepted with Provider and Adapter support; mutations, active tool selectors and raw native-hook steps are rejected |
| `tool.before`: `observe`, `block`, `ask`, `replace_input` | Accepted when the selected operation and Adapter both support every requested effect |
| `tool.after`: `observe` | Accepted when both sides support it |
| `tool.after`: `replace_result` | One structured step with trusted text-replacement capability |
| `security.violation`: `observe`, `block` | Accepted for the DeepSeek Harness final-result boundary when both sides support it |
| Lifecycle blocking or `tool.after` block | Rejected |
| An enabled event without Adapter support | Rejected, including when `required: false` |
| `events.tool.before.guard` configuration field | Rejected by runtime admission; configure pre-execution checks as `tool.before` steps |
| Event and step `match.tools` | Accepted on tool events (`tool.before`, `tool.after`, `security.violation`); the Host invokes only tools matching both selectors |
| A guarantee beyond `native_hook` | Rejected |
| A missing Provider, operation, capability or matching configuration validation | Rejected with an explicit reason |

Lifecycle events (including `compact.after`) require `on_error: report`. Decision and pre-tool gates (including `model.before_request` and `compact.before`) allow `report`, or `block` when the Adapter supports
blocking. After-tool failures support `report`, or `withhold_result` when the
prepared Adapter explicitly declares that event-scoped failure action. Currently
ordinary Qoder SDK and QwenPaw resident entrypoints declare it. Other actions are rejected.

`required: false` does not authorize silently dropping an enabled unsupported
step. Every enabled structured Provider still supplies discovery and exact
configuration-validation evidence before runtime tool selection.

Event and step selectors intersect; omission or `["*"]` covers all tools at
that level. Standard selectors `bash`, `file_read` and `file_write` match
normalized `event.tool.name`. Exact `native:<adapter>:<name>` selectors match
`event.agent.adapter` and retained `event.tool.native_name`; names are
case-sensitive and no glob or regex patterns apply. See the
[configuration reference](../configuration.md#events-effects-and-tool-selection).
After normalization, binding checks and the once-only claim, an unmatched step
returns a Host-owned skipped result with no Provider invocation or effects.
Event validation, shared deadlines, cancellation, ordering and completion audit
still apply. The Provider receives only selected invocations and owns its
private tool extraction and backend policy.

Native denial and pending permission requests retain precedence over neutral
or skipped steps. Unsupported argument rewrites remain rejected; a Provider
result grants no native permission. For `permission.request`, supply the logical tool with a null `result`.
Its gates admit `observe`, `block` and `ask`. An admitted `ask` effect can
carry `reason_code`, `text` and `requested_permissions` (up to 16 categories,
32 distinct strings of up to 512 characters per category). A decision operation
can return `decision: "ask"` with `reason` in place of `text`. Without an
admitted `ask`, the latter blocks with `provider_decision_approval_required`.

`aw-host` enforces timeout, event budget and output-limit fields during local
execution. Offline admission itself cannot enforce elapsed time, process cleanup,
native scheduling or failure handling. Passing admission is therefore only one
prerequisite for a runnable native binding.


## Standalone stdio example

[policy.rs](../../../../../src/aw/crates/aw-provider/examples/policy.rs) implements all three
methods as a standalone program. From the repository root, run:

```bash
cd src/aw
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"demo-describe"}' | \
  cargo run --locked -q -p aw-provider --example policy
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"demo-config","config":{"blocked_tools":["example_tool"]}}' | \
  cargo run --locked -q -p aw-provider --example policy
```

Each command starts a separate Provider process. `printf` adds a newline and
closes the pipe; the example reads stdin through EOF before parsing its single
JSON request. The newline is JSON whitespace, not a second message. The first
command prints a JSON description of `check`; the second prints this JSON
acknowledgement on stdout, with field order immaterial:

```json
{"api_version":"aw-provider/v1alpha2","request_id":"demo-config","status":"ok"}
```

The example accepts exactly one private setting, `blocked_tools`, an array of
tool names. Its `invoke` method compares `event.tool.native_name` before execution
and requests `block` for a matching name when that effect was admitted. Other
calls, including after-tool events, return an empty effect list. This is a sample
policy, not a sec-core implementation or a built-in security rule set. Running
the example does not start an Agent or cause the AW library to execute commands.


## PostTool text replacement

A structured `tool.after` operation may request `replace_result` when its trusted
Adapter evidence supports it. It must be the event's last enabled step; earlier
observers, boolean Hooks and native Hooks are retained. A second replacement or
any enabled step after replacement is rejected. Boolean Hooks cannot request
replacement. Provider and Adapter evidence remain separately checked.
Tool selectors preserve this admission order. An unmatched replacement step
returns skipped and leaves the original result intact.
Only the admitted replacement step receives the optional projection; existing
observers keep their original event shape. The Adapter supplies `event.tool.result_projection` containing `text`,
`status`, `content_origin` and an optional shell `command`. The original `result`
and native payload remain available and participate in the request binding.

An optional `text_paths` pair contains two distinct JSON Pointers relative to
`tool.result`. Both must resolve to the projected string. The Adapter adopts
one replacement text at both locations and preserves the remaining fields.

A `replace_result` effect requires a string `text`. A `block` effect may include
a nonempty bounded `text` reason; all other effect types reject that field. Responses allow at most one replacement and require an input
projection. A missing projection permits only a no-replacement result. The
Adapter replaces its authorized text slot and preserves failure status.
The native envelope is preserved except for [Qoder SDK foreground Bash failures](../deployment/native-sdk.md#configuration-driven-qoder-integration).
On replacement the Worker keeps the exit code only in the message and drops
the structured `exitCode` field. AW's journal excludes replacement text.
Confirm model delivery separately.
Deploy matching
CLI, service and Providers from the same validated build. The Host adds
`event.cwd` to every invoke request. Providers validating the older closed
schema reject that field, so upgrade them together even when no sandbox
policy is enabled.

### Tokenless composition

A `tool.before` event can have one enforcing step that declares `replace_input`.
Every enforcing step on that event uses `on_error: block`. Put a logical
rewrite first with `replace_input` and optional `observe`. Later checks see the
revised arguments and the last successful callback publishes them. A replacement
after a preceding check, or one that also declares `block`, is an execution
handoff and must be last. A replacement reply carries one `replace_input`
effect with an object `input` retaining every original key. A `block` reply
records a policy denial.

Pi supports the handoff in its managed and SDK workers. When the current tool
matches both the event and step selectors, Pi checks the original arguments
with its native before callback. On success, AW runs the checks and the final
step can supply execution arguments for that call. Handoffs require the registered
Pi built-in executor. A matching SDK or extension override is blocked before
Provider invocation because it can use a different working directory. Unmatched tools retain their
native callback behavior. Hermes supports first-step logical rewrites. AW
rejects handoff policies for Hermes at admission because its terminal command
checks run inside the tool after the native before hook.

For Providers that need the binding's directory,
use top-level `event.cwd`. Tool arguments such as `event.tool.input.cwd` or
`workdir` can name another directory.

Legacy `block` retry suggestions remain supported. PostTool replaces only
authorized text slots. SDK-managed MCP handlers reject input replacement
before checking the candidate.
See the [Tokenless reference](tokenless.md) for RTK ownership, result classification and telemetry.
Current recovery capability is `none`; Schema/BeforeModel and Retrieve seams are not available.
See [Core execution](../../../../../src/aw/docs/design/en/core-execution.md) for the separate plan API contract.
