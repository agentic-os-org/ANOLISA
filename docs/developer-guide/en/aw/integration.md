# Run a tool policy

[中文版](../../zh/aw/integration.md)

Use a local boolean script to verify allow, block, and fail-closed behavior with `aw-host`, then connect a real Agent.

## Prerequisites

- Linux host with `rustup` (repository-pinned Rust toolchain), a C compiler, and Python 3.
- For step 3 (native acceptance), install your target Agent and model credentials.

## 1. Build and prepare configuration

Run these commands from the repository root and keep the exported variables in the same shell:

1. Build `aw` and the `aw-host` example binary, then copy the sample config and script into a private temporary directory.

```bash
cd src/aw
cargo build --locked -p aw-cli -p aw-host --bins --examples
export AW_SOURCE="$PWD"
export AW_BIN="$AW_SOURCE/target/debug/aw"
export AW_HOST="$AW_SOURCE/target/debug/examples/host"
export AW_DEMO="$(mktemp -d "$AW_SOURCE/target/aw-onboarding.XXXXXX")"
export AW_CONFIG="$AW_DEMO/aw.yaml"
install -d -m 700 "$AW_DEMO/workspace" "$AW_DEMO/state"
cp "$AW_SOURCE/crates/aw-service/examples/aw.shared.yaml" "$AW_CONFIG"
cp "$AW_SOURCE/crates/aw-service/examples/check-tool.py" "$AW_DEMO/check-tool.py"
chmod 600 "$AW_CONFIG" "$AW_DEMO/check-tool.py"
printf 'AW_BIN=%s\nAW_CONFIG=%s\nAW_DEMO=%s\n' "$AW_BIN" "$AW_CONFIG" "$AW_DEMO"
```

2. Edit `$AW_CONFIG` and replace placeholders with real absolute paths (AW never expands shell variables in YAML):

| Field | Value |
| --- | --- |
| `spec.daemon.state_dir` | Printed `$AW_DEMO/state` |
| `spec.providers.check-tool.transport.argv[0]` | Absolute Python 3 path (e.g. `$(command -v python3)`) |
| `spec.providers.check-tool.transport.argv[1]` | Printed `$AW_DEMO/check-tool.py` |
| `spec.agents.<id>.argv` | Target framework entrypoint before native acceptance (local Host checks can keep placeholders) |

This wiring-test rule blocks `tool.before` calls whose input contains `AW_DENY_TEST` and observes `tool.after`. If AW core is already installed, you can alternatively initialize Qoder/OpenClaw with `aw config init` and edit it with the [configuration editor](reference/configuration-editor.md).

## 2. Verify the rule

1. Validate `$AW_CONFIG` and run three synthetic events through `$AW_HOST`.

```bash
"$AW_BIN" config validate --config "$AW_CONFIG"
cd "$AW_DEMO/workspace"
timeout 15s "$AW_HOST" "$AW_CONFIG" tool.before demo_shell '{"command":"printf AW_OK"}'
timeout 15s "$AW_HOST" "$AW_CONFIG" tool.before demo_shell '{"command":"printf AW_DENY_TEST"}'
timeout 15s "$AW_HOST" "$AW_CONFIG" tool.after demo_shell '{"command":"printf AW_OK"}'
```

2. Confirm the three responses (each with `"failure": null`):
   - Call 1: `candidate_effects: []`
   - Call 2: `block/demo_marker_denied`
   - Call 3: `observe/demo_tool_observed`

   `aw-host` sends synthetic events, prints `adoption: not_tested`, and never runs shell commands from event payloads.

3. Verify fail-closed handling: copy `$AW_CONFIG` to `$AW_DEMO/aw.failure.yaml`, point `argv[1]` to a nonexistent script, and rerun the first `$AW_HOST` command against that copy. Confirm a nonzero exit, non-null `failure`, and `failure_action: block`, then delete `$AW_DEMO/aw.failure.yaml`.

## 3. Connect a native Agent

1. Prepare your target framework using the [Agent index](native-agents.md).
2. Reuse `AW_BIN`, `AW_CONFIG`, and `AW_DEMO` in [native behavior validation](validation.md) to verify AW denials, tool markers, and audit logs together (if the model refuses before calling the tool, pick a prompt that reaches the tool callback).

Choose a rule form when extending beyond this demo:

| Form | Implementation | Reference |
| --- | --- | --- |
| Boolean Hook | Read event JSON, print `true` or `false`, exit `0` | [Hook tutorial](providers/hooks.md) |
| Native Hook | Framework-specific input, output, and exit code | [Hook tutorial](providers/hooks.md) |
| Structured Provider | `describe`, `validate_config`, and `invoke` over stdio JSON | [Protocol](providers/protocol.md) |

Security Providers also map real tool names and input pointers; see [sec-core](providers/sec-core.md).

## 4. Clean up

1. Exit your Agent, stop its AW service, and confirm all owned processes have exited.
2. Retain any needed evidence, then delete the temporary demo directory.

```bash
cd "$AW_SOURCE"
rm -r -- "$AW_DEMO"
test ! -e "$AW_DEMO"
unset AW_CONFIG AW_DEMO AW_HOST AW_BIN AW_SOURCE
```

Keep framework profiles separately; for Hermes plugins, follow [Hermes cleanup](agents/hermes.md#upgrade-and-cleanup). Build outputs stay under `src/aw/target/`. See [Contributing](../../../../src/aw/CONTRIBUTING.md) for checks after AW source changes.
