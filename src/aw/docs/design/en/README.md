# AW design index

[中文版](../zh/README.md)

Design documents explain implementation ownership, protocol invariants and trade-offs. Operational steps live in the [developer guide](../../../../../docs/developer-guide/en/aw/index.md). Start with [architecture](architecture.md) and [boundaries](architecture-boundaries.md), then follow the area you are changing.

`aw-package` owns local Provider management and configuration through a private
file-transaction store; `aw-exec` owns runtime file leases. Distribution Make
targets and scripts build release artifacts. Independently installed Providers
connect through the process protocol without AW package records.

## Development rules by task

[AGENTS.md](../../../AGENTS.md) defines the product contract and required reading.
Read the matching rules before changing the corresponding area.

| Area | Development rules |
| --- | --- |
| Framework, Providers and packaging | [Ownership and contracts](development/architecture.md) |
| Agent, SDK and Hook Source integration | [Semantics, lifecycle and support evidence](development/hooks.md) |
| Documentation and navigation | [Audiences, placement and generated support](development/documentation.md) |
| Source layout, CI and releases | [Validation and resource lifecycle](development/validation.md) |

## Request execution

| Area | Contract |
| --- | --- |
| Configuration | [Configuration](configuration/configuration.md) · [Short-policy expansion](architecture.md#short-policy-expansion) · [Editing and native sources](configuration/configuration-editing.md) |
| Policy admission, Source resolution and routes | [Core admission](core-admission.md) |
| Native startup ownership | [Registration and task/root bridges](architecture.md#application-owned-native-startup) · [Application integration](../../../../../docs/developer-guide/en/aw/deployment/independent-instances.md) |
| Native wiring | [Adapter dispatch](adapters/adapter-dispatch.md) |
| Runtime | [Service](runtime/local-service.md) · [Policy updates](runtime/policy-reload.md) · [Host](runtime/provider-host.md) · [Bounded execution](runtime/bounded-execution.md) |
| Capability plans | [Core execution](core-execution.md) |
| Provider extensions | [Local Provider management](packaging/package-management.md) |

## Adapters and extensions

[AgentScope](adapters/agentscope-adapter.md) · [Claude SDK](adapters/claude-sdk-adapter.md) · [Codex CLI](adapters/codex-adapter.md) · [DeepSeek Harness](adapters/adapter-dispatch.md#native-startup-evidence) · [Hermes](adapters/hermes-adapter.md) · [OpenClaw](adapters/openclaw-adapter.md) · [Pi](adapters/pi-adapter.md) · [QwenPaw](adapters/qwenpaw-adapter.md)

| Area | Contract |
| --- | --- |
| Resident tasks and Qoder SDK | [Resident SDK](adapters/resident-sdk.md) |
| MCP | [Structured MCP](adapters/structured-mcp.md) · [Claude MCP](adapters/claude-mcp.md) |
| Private execution | [Execution leases](adapters/private-execution.md) |
| sec-core | [Provider](providers/sec-core/sec-core-provider.md) · [Health](providers/sec-core/sec-core-health.md) |
| Semantic Arbiter | [Explicit task binding and private shadow records](../../../../../providers/semantic-arbiter/README.md); no execution effects or installer integration |

Tool selection and malformed-event failures are defined in the
[Provider Host contract](runtime/provider-host.md); shipped names and input
mappings are listed in the [sec-core configuration reference](../../../../../docs/developer-guide/en/aw/providers/sec-core.md#configure-a-provider).

## Evidence and observation

[Public runtime/audit objects](runtime/public-objects.md) · [Incremental audit reads](runtime/audit-export.md)

The service captures public metadata independently of Sight and projects each
verified Journal record using retained source identity and creation time.

[Connector](integrations/agentsight/agentsight-readonly.md) · [Evidence context](runtime/evidence-context.md) · [Integration roadmap](integrations/agentsight/agentsight-integration.md)

For independent process identity, request deduplication and Ready gating, see [local service](runtime/local-service.md#independent-registration).

[Application-owned SDK protocol](runtime/native-sdk.md)
