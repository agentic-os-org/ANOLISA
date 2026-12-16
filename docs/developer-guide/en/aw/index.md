# AW developer guide

[中文版](../../zh/aw/index.md)

Use this guide to integrate AW into applications, deploy resident workers, or build custom Providers on Linux.
For installation and routine CLI usage, start with the [user guide](../../../user-guide/en/aw/index.md).

## Choose a starting point

| Goal | Start here |
| --- | --- |
| Run a local allow/block/failure smoke test | [Integration tutorial](integration.md) |
| Connect a supported CLI or framework Agent | [Agent / SDK integration](native-agents.md) |
| Instrument a custom Python or Node.js app | [Runtime SDK packages](deployment/native-sdk.md) · [Python SDK](deployment/python-sdk.md) |
| Build or wire a custom Provider or rule | [Provider development](providers/index.md) · [Custom Hooks](providers/hooks.md) |
| Deploy resident services or hot policy updates | [Independent instances](deployment/independent-instances.md) · [Policy updates](deployment/policy-updates.md) |

## Integrate applications and rules

- [Integration tutorial](integration.md) — Verify allow, block, and failure behavior locally with a boolean script.
- [Agent / SDK integration](native-agents.md) — Verified framework versions, factories, and launch modes.
- [Runtime SDK packages](deployment/native-sdk.md) — Core and adapter packages, `LanguageSource`, Descriptors, and cooperative PID attach.
- [Python SDK](deployment/python-sdk.md) — `anolisa-aw-sdk`, `aw_sdk.sources`, QwenPaw, and Claude worker integration.
- [Provider development](providers/index.md) — Minimal 3-method `aw-provider/v1alpha2` skeleton, `aw.yaml` wiring, `sec-core`, `Tokenless`, and read-only views.
- [Custom Hooks](providers/hooks.md) — Boolean scripts and native commands.

## Deploy and validate

- [Independent instances](deployment/independent-instances.md) — Prepare native startup, confirm Ready, update, and release application-owned instances.
- [Resident SDKs](deployment/resident.md) — Task factories, managed MCP, and client cleanup.
- [Services and containers](deployment/lifecycle.md) — Persistence, shutdown grace, upgrades, and concurrency limits.
- [Policy updates](deployment/policy-updates.md) — Prewarm, drain, activate, and recover from faults.
- [External process attachment](deployment/process-attach.md) — Attach before the first request and detach cleanly.
- [Native behavior validation](validation.md) — Verify tool outcomes and audit records end to end.
- [Local service demo](local-service.md) — Inspect socket requests and audit records without a model.

## References

[Configuration fields](configuration.md) · [Configuration editing](reference/configuration-editor.md) · [CLI automation](reference/cli.md) · [Packages](reference/packages.md) · [AgentSight](agentsight.md)

To modify AW itself, see [Contributing](../../../../src/aw/CONTRIBUTING.md).
Architecture decisions and protocol invariants live in the [design index](../../../../src/aw/docs/design/en/README.md).
