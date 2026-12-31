# Attach external processes

[中文版](../../../zh/aw/deployment/process-attach.md)

Attach AW to an already-started native process before its first request while your container or process controller retains ownership of its PID, terminal, dispatch, and shutdown.

## Supported entrypoints

| Entrypoint | Attachment support |
| --- | --- |
| Qoder `1.1.73` TUI | `ConfigChange` confirmation before first input; native idle-prompt between requests (ordinary Qoder CLI minimum version does not apply here) |
| QwenPaw `2.2.2.post1` / AgentScope `2.0.10` App | Initialized exclusive profile on loopback HTTP (`127.0.0.1`); direct API supported |
| Qoder print/headless/SDK; QwenPaw ACP/TUI/desktop | Unsupported for PID attach; use [managed factories](../agents/qoder-sdk.md) |

## Prepare and attach

1. Assign one exclusive, canonical, user-owned mode `0700` profile directory per process. Share user, PID, and mount namespaces between AW and the Agent (and network namespace for QwenPaw).
2. Configure native prerequisites before launching:
   - **Qoder**: Use default `$HOME/.qoder/settings.json` (user-owned regular file, no group/other write); omit `--settings`, custom config roots, and Hook-disabling flags.
   - **QwenPaw**: Set absolute `QWENPAW_WORKING_DIR` in the initial process environment and bind `127.0.0.1` (every sibling App in the same environment must also set explicit profiles).
3. Start the native process, record `NATIVE_PID`, and hold first-request dispatch.
4. Prepare `current.yaml` per the [Agent guide](../native-agents.md), then attach, update when idle, and detach before stopping the native process:

```bash
aw connect --config current.yaml --agent TARGET --pid "$NATIVE_PID"
aw update --config current.yaml --pid "$NATIVE_PID"
aw disconnect --config current.yaml --agent TARGET --pid "$NATIVE_PID"
```

5. Dispatch requests only after `aw connect` returns instance ID, policy revision, and process identity.
6. Before `aw disconnect` or `aw update`, pause dispatch and wait for in-flight requests to finish (`busy` keeps the attachment for retry; successful `disconnect` keeps the native process, unrelated Hooks, and user config intact). Always run `aw disconnect` before stopping the external process.

## Cleanup failures

| Failure | Recovery action |
| --- | --- |
| `aw disconnect` cannot confirm native removal | AW keeps ownership and bridge files. Restore native callbacks, the plugin API, a deleted loaded plugin directory, or a moved Qoder AW config group, then rerun the exact `aw disconnect` command. |
| Forced termination during installation | Stop affected services via the supervisor, then inspect and remove leftover staging files or unrecorded bindings manually (no automatic crash collector). |

See [Policy update design](../../../../../src/aw/docs/design/en/runtime/policy-reload.md) for ownership and removal contracts.
