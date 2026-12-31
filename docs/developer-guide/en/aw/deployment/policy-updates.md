# Update instance policies

[中文版](../../../zh/aw/deployment/policy-updates.md)

Use `aw update` to activate a new complete policy on a supported idle instance without restarting the host process.
The deployer owns pausing and resuming task dispatch; AW activates the policy only after confirming the instance is idle. Configure a supported worker with its [Agent guide](../native-agents.md) first.

## Select a runtime mode

| Mode | Readiness condition | Drain boundary before updating |
| --- | --- | --- |
| Python / TypeScript `sdk/application` | `LanguageSource.create(..., reloadable=True / reloadable: true)` connected | All sessions closed, including pending approvals and cleanup |
| Ordinary or prepared Qoder SDK `1.0.56` / Worker `1.1.78` | Managed `startDaemon()` (or `createQuery()` within `30 s` without explicit daemon) | All Queries closed; callbacks and leases cleaned up |
| Ordinary or prepared AgentScope `2.0.6` | First `AwBridge.create_agent()` | All replies, tools, and Scope cleanup finished |
| Ordinary or prepared QwenPaw `2.2.2.post1` / AgentScope `2.0.10` | Managed App plugin startup | All replies and cleanup finished |
| Prepared Claude SDK resident | `prepare_native()` in a dedicated process group | Every client disconnected; SDK, relay, and MCP cleanup confirmed |
| Prepared Pi worker | `runNativeWorker()` with `createSession` / `runWorker` | All sessions closed (preparation, abort, disposal complete) |
| Prepared OpenClaw Gateway | Plugin confirmed at `gateway_start` | Successful `agent_end` and drained tool callbacks (max `12,000 ms` budget; excludes `tools.invoke`) |
| Prepared Hermes local chat | Connected plugin and guarded chat startup | Completed turn and drained callbacks (max `55,000 ms` budget; `input.submit` quiet single-query text only) |
| Prepared Qoder CLI (TUI/print), or `--reloadable`/attached TUI | Installed startup Hooks (or [pre-request attach](process-attach.md) in exclusive profile) | All native requests and background cleanup finished |
| `--reloadable` Qoder SDK / QwenPaw, or attached QwenPaw App | Native stable bridge (SDK also needs explicit daemon + Query) | Same restricted bridge (no resident strict Post or private leases) |

Key rules:
- `aw update` applies only to the selected live instance and cannot add Hook coverage to an unprepared process. Ordinary `aw run` Pi, Claude SDK, OpenClaw, and Hermes still require a restart.
- For `sdk/application`: requires a Service supporting `scope_reload` on `register_sdk`. Install all needed callbacks at startup even if initially inactive; wrap work in `async with source.session()` / `source.withSession()` (or `await session.prepare()` + `finally: await session.close()`). See [Ask example](../../../../../providers/ask/README.md).
- New registrations load the Service startup config unless they supply their own snapshot; check the active revision on a new instance before resuming dispatch.

## Use one default configuration

Keep `aw.yaml` in the controller's working directory. After the prepared instance is ready:

1. Pause new task dispatch and wait for active work to drain.
2. Edit policy fields in `aw.yaml` (or update your `aw/v1alpha2` short policy).
3. Activate and verify the new revision:

```bash
aw update --agent TARGET
aw service status --config aw.yaml
```

If multiple instances share `TARGET`, select one with `--instance ID` or `--pid PID`. Changes outside policy fields require a restart.

## Apply a candidate policy

1. Pause new tasks for the target instance and wait for its drain boundary above.
2. Prepare `next.yaml` changing **only** `providers`, `events`, and `execution.default_event_budget_ms` (keep launch, audit, and evidence fields unchanged).
3. Validate offline, apply, and verify:

```bash
aw config validate --config next.yaml --against current.yaml
aw update --config current.yaml --agent TARGET --policy next.yaml
aw service status --config current.yaml
```

4. Confirm that `aw update` returns the new `policy_revision`, previous revision, and `audit_key`, then resume dispatch.

With `--pid PID`, run as the same user in the same PID namespace (add `--agent TARGET` to constrain the match). `--policy` never rewrites `current.yaml`; copy the desired policy into `current.yaml` before running a single-file update later.

## Failures and recovery

| Symptom / Result | Cause | Action |
| --- | --- | --- |
| `busy` | Active sessions, Queries, or pending approvals remain | Old policy stays active. Wait for drain and explicitly retry (updates never queue). |
| PID unavailable or matches `0` / multiple instances | Wrong PID or multiple targets | Inspect `aw service status` and pass `--instance ID`. |
| Preparation failure, revision conflict, or unsupported capability | Invalid candidate or stale revision | Fix candidate or query active revision before retrying. |
| Timeout or uncertain outcome | Lost reply during activation | Query `aw service status` for the active revision before dispatching work. |
| `policy_activation_indeterminate` (audit failure after activation) | Audit write failed during activation | Stop dispatch, fix audit storage, and restart Service and worker with the intended policy. |
| Persistently `busy` after unconfirmed cleanup | Native cleanup stalled | Stop the worker and recreate the instance. |

To roll back a policy, submit the complete previous policy through the same `aw update` flow. Changes to AW, SDKs, credentials, or launch fields require [redeployment](lifecycle.md).

## Controller integration

Use `--socket` with `--instance` (or `--pid`), required `--policy`, and optimistic concurrency `--expected-revision`:

```bash
aw update --socket "$AW_SOCKET" --instance "$AW_INSTANCE" \
  --policy next.yaml --expected-revision "$AW_POLICY_REVISION"
```

In read-only containers, share one user-owned mode `0700` `XDG_RUNTIME_DIR` across launch, update, status, and stop (`$XDG_RUNTIME_DIR/aw/connections`, fallback `/tmp/aw-UID/connections`) until both worker and service stop. See [Policy reload contract](../../../../../src/aw/docs/design/en/runtime/policy-reload.md).
