# Local service demo

[中文版](../../zh/aw/local-service.md)

Run a local daemon and synthetic tool events to inspect socket communication and audit records.

## Run the local service demo

This demonstration needs no Agent account or model request. From `src/aw`:

```bash
cargo build --locked -p aw-cli --bin aw
cargo build --locked -p aw-provider --example policy
AW_DEMO_ROOT="$(mktemp -d "$PWD/target/aw-demo.XXXXXX")"
printf 'Socket: %s\n' "$AW_DEMO_ROOT/state/aw.sock"
target/debug/aw service serve --config crates/aw-service/examples/aw.yaml \
  --state-dir "$AW_DEMO_ROOT/state"
```

In a second terminal in `src/aw`, use the printed absolute socket path:

```bash
AW_DEMO_SOCKET=/absolute/socket/path/printed/above
target/debug/aw service status --socket "$AW_DEMO_SOCKET"
cargo run --locked -p aw-service --example local -- "$AW_DEMO_SOCKET"
```

The example supplies synthetic capabilities and events. It checks `read_demo`,
blocks `delete_demo`, observes an after event and prints audit keys. No native
Agent or tool is started. Replace `AUDIT_KEY` with a reported preparation key or
event ID to inspect its records:

```bash
printf '%s\n' '{"method":"audit","key":"AUDIT_KEY"}' | \
  target/debug/aw request --socket "$AW_DEMO_SOCKET"
target/debug/aw service stop --socket "$AW_DEMO_SOCKET"
```

`terminal: false` means no terminal record is present; the operation may be
active or interrupted. A timed-out call must not be retried as a new step.
The stop response acknowledges the request; wait for the foreground service to
exit before removing this demo directory in its original terminal:

```bash
rm -r -- "$AW_DEMO_ROOT"
```

Normal shutdown removes the service sockets and retains the journal. After a
forced exit, restart the service in its original state directory. Direct and
on-demand starts reclaim refused, same-user mode-0600 Unix sockets at
`aw.sock` and `io.sock` under the existing private service lock. An active listener,
occupied lock or unsafe entry prevents replacement. External mode requires its
owner to restart the service. The new generation preserves audit history and
does not replay interrupted events.

When reconnecting through a recorded configuration path, waiting for another
launcher shares the command's timeout. If the previous service still owns its
lock during recovery, switching endpoints fails with `recorded_service_busy`.
Wait for recovery to finish and stop the previous service before switching.

The [configuration reference](configuration.md)
covers every field and event name. The [local service contract](../../../../src/aw/docs/design/en/runtime/local-service.md)
describes operation JSON, deadlines and lifecycle for Adapter developers.

Connect sec-core scanning through `aw-provider-sec-core`; see the [Provider guide](../../../user-guide/en/aw/security.md).

Model-visible PostTool compression uses the optional [Tokenless Provider](../../../user-guide/en/aw/tokenless.md).
