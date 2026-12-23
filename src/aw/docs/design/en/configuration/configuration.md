# Unified configuration boundary

[中文版](../../zh/configuration/configuration.md)

[Design index](../README.md) · [Architecture](../architecture.md)

`aw-config` owns desired configuration parsing. `aw-contracts` continues to own
capability wire schemas, canonical encodings and record invariants. Configuration
must not change those schemas or make the existing registry accept arbitrary
Provider JSON as canonical wire metadata.

The `AWConfiguration` envelope separates version, object kind and identity from
`spec`. Runtime status is not accepted as desired input. This borrows a
declarative object shape without introducing Kubernetes APIs or dependencies.
Provider instances are named objects referenced by ordered event steps; one
implementation can have multiple instances with different private configuration.

The compiled immutable configuration schema is shared within each process.
Every document still passes parsing, shape and cross-field validation; no
configuration or admission result is cached. Independent service processes
continue to validate their own input.

The schema is the authoritative field shape. A reusable offline validator parses
bounded YAML or JSON documents into the JSON data model, validates that shape,
then checks static relationships. JSON travels the same bounded path as a
YAML 1.2 subset.
`Configuration::as_value` exposes the validated document; there is no duplicate
public Rust field model or implicit default insertion. Provider-owned objects
preserve finite JSON decimals and Unicode keys; existing wire encoding remains
unchanged. The Host and service derive their revision from the complete original
configuration bytes, so even formatting changes select a different revision.

## Short policy and deployment binding

`aw/v1alpha2` contains only capability intent. `aw-deployment/v1alpha1` binds an
existing `AWConfiguration` with empty events, versioned capability Providers and
optional application-specific Shell mappings. `ShortPolicy::expand` combines that
binding with `aw_adapter::policies()` and validates deterministic v1alpha1 JSON
through the existing `Validator`.

The source, mapping and effective configuration digests are independent. Legacy
Host and Service revisions retain exact original bytes; short-policy runtime
snapshots use expanded JSON bytes. Expansion belongs to CLI configuration and
instance-preparation boundaries, so callbacks do not read YAML or reconstruct
Provider mappings. Custom Provider and native/boolean Hook forms remain v1alpha1
inputs and are not inferred from capability names.

## Provider and native step forms

An omitted Provider `protocol` selects the invoke-only `aw-hook/v1alpha1`
contract. Its step omits `operation` or sets `invoke`, declares matched `effects`
and may declare `reason_code`. The command receives the normalized event and
returns one JSON boolean by default. Hook `config` is omitted or empty.
The short policy compiler copies an explicit `reply: decision` to the command Provider
and sets the corresponding [output limit](../../../../../../docs/developer-guide/en/aw/configuration.md#command-hook-replies). The Host locally
admits effects against Adapter capabilities without executing discovery or
private-validation methods. True projects all configured step effects, false
projects none; execution and decoding errors retain the step's failure action.

A structured Provider uses `protocol: aw-provider/v1alpha2`; its step declares
`operation` and `effects`. Preparation performs `describe` and `validate_config`
then checks requested effects against trusted Adapter capabilities. The current
runtime admits submission `observe`/`block`, before-tool `observe`/`block`/
`replace_input`, after-tool `observe`/`replace_result`, and DeepSeek Harness
final-result `observe`/`block`.

An existing native Hook command uses `protocol: native-hook/v1alpha1`, an empty
`config` object and steps with `native: {}`. Those steps omit `operation` and
`effects`; mixing both forms is rejected. There is no structured handshake for
a native command. The Host retains its byte output and native exit status for
the Adapter to relay, with the same bounded execution and audit metadata as
structured steps. Native output does not claim portable AW effects.

`spec.agents.<id>.qoder.sequential` is an optional Qoder-only setting applied to
the generated native Hook groups. It belongs to the Adapter configuration,
not to a Provider or the shared execution policy. Qoder retains control of how
all matching native groups are scheduled; false cannot force parallel execution
when another group requests sequential execution.

Static checks reject unknown public fields, duplicate keys and step IDs,
unresolved Provider/guard references, invalid tool selectors, mismatched event
effects/failure actions and mismatched step protocols. Active `tool.before` and
`permission.request` steps can declare `ask` when the target admits a presenter.
On these events, `approval_timeout_ms` sets the human response window from
100 to 300000 ms (default 60000 ms), independent of Provider `budget_ms`. DeepSeek Harness admits an independent `security.violation` final-result
step at its verified Agent-loop commit boundary. The runtime still rejects
`tool.before.guard` and does not establish global Hook ordering.

Control effects and their failure actions cannot be discarded via
`required: false`. Runtime admission and native adoption are separate stages.
The Qoder launcher connects the supported tool callbacks; QwenPaw, OpenClaw and
Hermes adapters, sec-core integration and package installation remain subsequent
work. cosh, desktop clients and Herdr can independently use the public service
interface; no field or library dependency requires them.

See the [complete field reference](../../../../../../docs/developer-guide/en/aw/configuration.md)
and [local service contract](../runtime/local-service.md) for runtime limits and callback
correlation. Sequential input-rewrite chains and portable approval remain outside
the current native adapter contract.
