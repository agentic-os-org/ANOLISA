# Local service demo

[中文版](../../zh/aw/local-service.md)

Run a local AW daemon and synthetic tool events to inspect Unix socket communication and audit records without an Agent account or model API key.

## Run the local service demo

1. From `src/aw`, build `aw` and the sample policy Provider, then start the foreground daemon in a temporary state directory:

```bash
cargo build --locked -p aw-cli --bin aw
cargo build --locked -p aw-provider --example policy
AW_DEMO_ROOT="$(mktemp -d "$PWD/target/aw-demo.XXXXXX")"
printf 'Socket: %s\n' "$AW_DEMO_ROOT/state/aw.sock"
target/debug/aw service serve --config crates/aw-service/examples/aw.yaml \
  --state-dir "$AW_DEMO_ROOT/state"
```

2. Open a second terminal in `src/aw`, set `AW_DEMO_SOCKET` to the printed absolute socket path, verify service status, and run the synthetic event client:

```bash
AW_DEMO_SOCKET=/absolute/socket/path/printed/above
target/debug/aw service status --socket "$AW_DEMO_SOCKET"
cargo run --locked -p aw-service --example local -- "$AW_DEMO_SOCKET"
```

   Confirm that the client checks `read_demo`, blocks `delete_demo`, observes `tool.after`, and prints audit keys (no native Agent or shell tool executes).

3. Replace `AUDIT_KEY` with a printed preparation key or event ID to query its audit record, then stop the daemon:

```bash
printf '%s\n' '{"method":"audit","key":"AUDIT_KEY"}' | \
  target/debug/aw request --socket "$AW_DEMO_SOCKET"
target/debug/aw service stop --socket "$AW_DEMO_SOCKET"
```

   Note: `"terminal": false` means no terminal record was written yet (the call may still be running or was interrupted). Never retry a timed-out call as a new step.

4. Wait for the foreground daemon in terminal 1 to exit, then remove the temporary directory:

```bash
rm -r -- "$AW_DEMO_ROOT"
```

## Socket recovery and concurrency

| Condition | Behavior and action |
| --- | --- |
| Normal shutdown | Removes `aw.sock` and `io.sock`, and retains the audit journal. |
| Forced exit / crash | Restart in the same private state directory. Direct and `on_demand` starts reclaim refused, same-user mode `0600` sockets under the private service lock while keeping audit history (interrupted events are never replayed). In `external` mode, the service owner restarts it. |
| Active listener, held lock, or unsafe socket entry | AW refuses socket replacement. |
| `recorded_service_busy` when switching endpoints | The previous service still holds its lock during recovery. Wait for recovery to finish and stop the previous service before switching. |

See [Configuration reference](configuration.md) for schema fields, [Local service contract](../../../../src/aw/docs/design/en/runtime/local-service.md) for JSON wire operations, [Use sec-core](../../../user-guide/en/aw/security.md) for security scanning, and [Use Tokenless](../../../user-guide/en/aw/tokenless.md) for PostTool compression.
