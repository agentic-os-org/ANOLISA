# Read-only Provider presentation

[中文版](../../../zh/aw/providers/views.md)

`aw inspect --config ABS_FILE --json` emits one read-only `aw-panel/v1alpha1` desktop snapshot using AW's bounded executor and local service client.
It never binds instances, runs tool events, edits config, or starts services.

## Registration and compatibility

- Register an optional `spec.providers.<id>.view` with `protocol: aw-provider-view/v1alpha1`, `implementation`, and stdio `transport` (absolute executable path). See [Tokenless example](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml).
- `aw-provider-view/v1alpha1` is independent of `aw-provider/v1alpha2` and `aw-service/v1alpha7`; missing or failing views never affect event admission or enforcement. Deploy matching binaries (older binaries reject the `view` field).

## Executable contracts

[view-v1alpha1.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/schemas/view-v1alpha1.schema.json) defines `$defs/request`, `$defs/response`, and `$defs/panel` (timestamps in Unix ms; counts `0 .. 2^53 - 1`; duplicate keys, excessive nesting, and overflows rejected).

| Message | Contract |
| --- | --- |
| `describe` request | `protocol`, `operation`, `request_id`, `provider_id`, full `config_revision`, `budget_ms` |
| `query` request | Same identity + `view: metrics.summary`, `parameters: {limit: 200}` |
| Response | Echoes all identity fields + `operation`, plus `status`, `observed_at_ms`, `code`, `data` |
| `describe` data | `implementation`, nullable `version`, supported views |
| `query` data | Allowlisted totals/`by_operation`, explicit store/window scope, `unknown` recording state, `unverified` adoption |
| `Panel` | `api_version`, `generated_at_ms`, `config_revision`, `service`, `providers`, `recent_execution` |

Budgets: `2 s` per Provider (`describe` + `query` shared, executed serially), `3 s` total snapshot (`+ 1 s` executor cleanup grace), `1 MiB` output. Tokenless view reaps its nested CLI process group on termination. Consumers must coalesce requests and discard stale responses.

| Status | Meaning |
| --- | --- |
| `ok` | View returned valid data for its stated scope |
| `disabled` | No enabled event step references this Provider |
| `unsupported` | No registered/supported view, or unsupported stats-store override |
| `no_data` | Missing store (`code: store_absent`) or empty window (`code: null`) |
| `unavailable` | Query, transport, output, schema, or identity failure |
| `partial` | Reserved for consumer partial snapshots (cards keep actual status) |
| `stale` | Service state could no longer be confirmed; label retained data stale |

Unknown counts stay unset. Static config health does not prove live backend health, admission, or model adoption.

## Source boundaries and retention

- **Tokenless view**: Runs `stats summary --json --limit 200` (schema `1.1`) against explicit `stats.db` (skips launch if absent; rejects `TOKENLESS_STATS_DB`/DSH overrides; excludes dry runs; never claims daily/session/billed savings).
- **Service `recent_executions`**: In-memory ring of at most `20` completed step projections from the current service generation (newest first, populated after durable journal append; cleared on restart while durable audit remains). Contains metadata only (`provider`, step, method, duration, status, failure category/action, policy block, optional `kind`: `provider` \| `native` \| `skipped`)—no raw tool text, env, or credentials.
- **Consistency**: `aw inspect` pins `config_revision` and service generation, rechecks the service after view collection, and clears `recent_execution` if service confirmation fails.

## Regression and client fixtures

[Synthetic fixtures](https://github.com/agentic-os-org/ANOLISA/tree/main/src/aw/crates/aw-provider/examples/views) cover both methods and all six Panel states (validation, cancellation, no-start/no-init, generation reset, bounded history). Package CI also seeds real Tokenless CLI stats to verify dry-run exclusion and summary parity.
