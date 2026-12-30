# Connect application-owned instances

[中文版](../../../zh/aw/deployment/independent-instances.md)

Use `aw instance` when your application owns process startup and shutdown while AW manages policy preparation, native readiness, and Hook cleanup.
Each Adapter connects its supported entrypoint and confirms native callbacks before marking the instance `ready`.

## Prepare native startup

Share one `aw.yaml` across the AW service, native startup, and later updates. Setup installs wiring for your configured entrypoint; it does not turn an arbitrary unprepared process into a managed instance.

| Application | Initial connection | Runtime ownership |
| --- | --- | --- |
| Qoder SDK, AgentScope, Pi, Claude SDK | Run `aw instance prepare --agent TARGET` as a direct child, apply returned `environment`, and enter the documented AW factory in the same process | Child Scope per task/session |
| QwenPaw App | Run `aw instance setup` in the dedicated venv, then restart the App once | Existing resident plugin and reply Scopes |
| OpenClaw Gateway, Hermes local chat | Run `aw instance setup`, then restart the native command once | Root native bridge reserves runs/turns and tracks callback cleanup |
| Qoder CLI | Run `aw instance setup` for future TUI/print launches (or [attach before first request](process-attach.md) on an existing TUI) | Root bridge registers at `SessionStart` |

- `aw instance setup` writes only its reported `files` manifest and outputs `environment` (it creates no running instance).
- `aw instance prepare` validates the Adapter and returns `instance_id`, `environment`, private `binding`, `command`, and `state: pending_ready`. Apply `environment` and confirm readiness in the original owner process—never launch `command` as an unrelated replacement process.
- After readiness, pause new work, edit policy fields in `aw.yaml`, and activate:

```bash
aw update --agent TARGET
aw service status --config aw.yaml
```

See [Agent guides](../native-agents.md) for per-framework bootstraps and [Policy updates](policy-updates.md) for drain rules.

## Connect and select a generation

For low-level integrations using `aw instance` directly:

1. Start the service with your configuration and discover its generation and config digest:

```bash
AW_SOCKET=/absolute/private/state/aw.sock
aw instance --socket "$AW_SOCKET" --connect
```

   Confirm `api_version: "aw-instance/v1"` and `result.connected: true`, and keep the returned `identity` for subsequent requests (never starts a daemon or runs target `argv`).

2. Pipe one JSON request (`<= 1 MiB`) per call and close stdin (`--timeout-ms 1..60000`, default `30000`):

```bash
aw instance --socket "$AW_SOCKET" --timeout-ms 10000 < request.json
```

## Request and response

Example `register` request (replace `identity`, `pid`, and `start_ticks`—field 22 of `/proc/PID/stat` as a string—with live values):

```json
{
  "api_version": "aw-instance/v1",
  "identity": {"generation": "DISCOVERED_GENERATION", "config_revision": "DISCOVERED_DIGEST"},
  "command": {
    "action": "register",
    "key": {"request_id": "application-instance-1", "owner": {"pid": 1234, "start_ticks": "5678"}},
    "target": "target",
    "capabilities": {
      "adapter": "qoder-sdk", "version": "1.0.56", "entrypoint": "sdk-worker",
      "events": {"tool.before": ["observe", "block"], "tool.after": ["observe"]},
      "failure_actions": {}
    },
    "cwd": "/absolute/application/workspace",
    "environment": {"PATH": "/usr/bin:/bin"}
  }
}
```

- **Peer & owner check**: The daemon pins UID, PID namespace, and `start_ticks`. Call directly from the owner process or its direct CLI child (shell/proxy wrappers are rejected). Keep the owner alive through preparation and confirmation.
- **Explicit context**: `cwd` must be absolute; `environment` is never inherited from the daemon.

| Action | Required `command` fields |
| --- | --- |
| `register` | `key`, `target`, `capabilities`, `cwd`, `environment`, optional `config` (YAML/JSON string; policy fields only) |
| `register_native` | Same fields (admitted Qoder/OpenClaw/Hermes root bridge only) |
| `query` | Original `key` |
| `ready` | Unmodified returned `handle` and `policy_revision` |
| `release` | Unmodified returned `handle` |

Responses always include `api_version`, `service_protocol`, `identity`, `result`, `error`, and `audit_key` (exit `0` when `error` is `null`; exit `1` otherwise; always check `result.state` even on exit `0`).

## Ready and task scopes

1. Registration returns `state: pending_ready`, `handle`, `policy_revision`, `routes`, and `confirmation_timeout_ms: 30000`. Pending roots cannot run Hooks.
2. Install `routes` at the native entrypoint, then send `ready` with the exact `handle` and `policy_revision`.
3. **Ordinary SDK roots**: Call `open_scope` from the owner (or descendant worker / direct CLI child), store the mode `0600` HookBinding, and acknowledge within `5 s`. Keep one Scope for the entire request including cleanup.
4. **Native root bridges (Qoder/OpenClaw/Hermes)**: Reserve each native run/turn before work and release after confirmed cleanup; callback peers must belong to the owner's process tree.
5. **Evidence**: Optional evidence starts after readiness or Scope acknowledgement and stays fixed for the instance lifetime.
6. **Release**: Stop dispatch and drain native work before closing Scopes or calling `release`. `release` cancels AW Provider descendants without stopping the app, sibling instances, or daemon. Never run a tool because a lifecycle call failed or timed out.

## Recovery and errors

| State | Meaning and action |
| --- | --- |
| `preparing` | Registration still running; run `query` again |
| `pending_ready` | Prepared; install routes and send `ready` before timeout (`30 s`) |
| `ready` | Active; admitted Scopes or native bridge may accept work |
| `closing` | Admission fenced; cleanup still draining |
| `released` | Resources reclaimed |
| `expired` | Confirmation window elapsed; start a new attempt with a fresh `request_id` |
| `failed` | Preparation failed; inspect nested `error` and `audit_key` |

- **Lost responses & replay**: Query with the original `key` and `identity`. Identical `register` retries return existing state; changed input returns `registration_request_conflict`. Replay table holds `4,096` keys per daemon generation (`registration_limit` when full—drain and restart daemon; restarts invalidate all old handles).

| Error | Action |
| --- | --- |
| `stale_service`, `protocol_version`, `registration_protocol_version`, `registration_unsupported` | Match client/daemon versions and reconnect explicitly |
| `registration_input_invalid`, `registration_input_unavailable` | Fix JSON or close stdin within timeout |
| `registration_request_id`, `registration_request_conflict` | Fix key format or use a new `request_id` |
| `registration_owner_mismatch`, `registration_peer_mismatch`, `stale_process`, `bridge_process_mismatch` | Fix owner identity or direct-child call relationship |
| `registration_handle_mismatch`, `registration_unknown` | Pass exact handle/key (`unknown` is not `ready`) |
| `registration_not_ready`, `registration_confirmation_expired`, `registration_unavailable` | Query, confirm, or re-register after cleanup |
| `registration_policy_mismatch` | Install the returned `policy_revision` before sending `ready` |
| `registration_requires_scope` | Run Hooks through a task Scope; release roots via `aw instance` |
| `binding_preflight`, `registration_adapter_unsupported`, `registration_cwd` | Fix target, capabilities, routing constraints, or absolute `cwd` |
| `binding_limit`, `registration_limit`, `connection_limit` | Drain/release resources or restart daemon |
| `instance_release_timeout`, `transport_unavailable` | Treat as unknown; query before retrying |
| `audit_unavailable`, `service_failure` | Stop dispatch and diagnose service/audit |

## Runnable contract fixture

Run the contract suite from `src/aw` (exercises [independent_owner.py](../../../../../src/aw/crates/aw-cli/tests/fixtures/independent_owner.py) with real CLI calls):

```bash
cd src/aw
cargo test --locked -p aw-service --lib runtime::registration
cargo test --locked -p aw-cli --test service registration::
```

Framework-specific native acceptance is tracked separately in [native-matrix.json](../../../../../src/aw/tests/native-matrix.json).

## Cleanup and rollback

For Hermes local chat and QwenPaw App installed with `aw instance setup`,
the native entrypoint calls `aw instance release` once when dispatch unwinds.
It waits up to 11 seconds for the helper, including the CLI's 10-second
Service deadline. A release failure preserves the native return value,
exception or exit status. QwenPaw respects custom and ignored SIGTERM
handlers and restores default signal termination after cleanup.

If release is unconfirmed, AW writes `AW: instance_release_unconfirmed` only
when stderr is writable and the host ignores SIGPIPE. Check Service state
before you remove any remaining files. Follow step 2 after the owner exits.

1. Stop dispatch, close native factories/tasks, and call `aw instance release --binding FILE` directly while the owner process is still alive (removes only that registration's private `native-*` directory).
2. After a crash, wait until the dead owner's resources drain in Service, then manually delete only that preparation's staged directory (a dead owner's binding cannot authenticate `release`).
3. To remove persistent `setup` wiring: stop affected apps, delete only the files listed by `setup`, restore prior startup environment (preserving unrelated `NODE_OPTIONS`/Python/native settings), clean up any plugin per its Agent guide, and restart.

See [SDK protocol](../../../../../src/aw/docs/design/en/runtime/native-sdk.md) for the negotiated direct callback extension.
