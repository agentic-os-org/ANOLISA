# Provider development and distribution

[中文版](../../../zh/aw/providers/index.md)

Build, wire, and distribute custom AW Providers in any language using the `aw-provider/v1alpha2` stdio JSON protocol—no Rust crates or ANOLISA checkout required.
Each method runs as a one-shot process that reads one UTF-8 JSON request from stdin and writes one UTF-8 JSON response to stdout (exit `0` for both allow and policy `block`; exit nonzero only on execution failure).

## Directories and ownership

```text
ANOLISA/
├── src/aw/crates/           # AW framework
│   └── aw-provider/         # Shared protocol and admission
└── providers/               # Independent implementation workspaces
    ├── agent-sec-core/
    ├── tokenless/
    └── ws-ckpt/
```

- Component owners maintain each Provider's code, tests, dependencies, and releases.
- OS distributors select compatible versions, verify provenance, and ship packages/upgrades.
- Existing bundled binaries keep the names `aw-provider-sec-core`, `aw-provider-tokenless`, and `aw-provider-ws-ckpt`. See [Architecture boundaries](../../../../../src/aw/docs/design/en/architecture-boundaries.md).

## Build and wire a standalone Provider

### 1. Create a minimal 3-method Provider

Save this script as `/absolute/path/to/my-provider.py` and run `chmod 755 /absolute/path/to/my-provider.py`. It implements `describe`, `validate_config`, and `invoke`:

```python
#!/usr/bin/env python3
import json
import sys


def valid_config(cfg):
    return (
        isinstance(cfg, dict)
        and isinstance(cfg.get("blocked_tools"), list)
        and all(isinstance(name, str) for name in cfg["blocked_tools"])
    )


def main():
    req = json.load(sys.stdin)
    reply = {
        "api_version": "aw-provider/v1alpha2",
        "request_id": req["request_id"],
        "status": "ok",
    }
    method = req["method"]

    if method == "describe":
        reply["operations"] = [
            {
                "name": "check",
                "events": ["tool.before", "tool.after"],
                "effects": ["observe", "block"],
            }
        ]
    elif method == "validate_config":
        if not valid_config(req.get("config")):
            reply.update(status="error", error_code="invalid_config")
    elif method == "invoke":
        cfg = req.get("config")
        if req.get("operation") != "check" or not valid_config(cfg):
            reply.update(status="error", error_code="invalid_operation_or_config")
        else:
            tool = req["event"]["tool"]["native_name"]
            blocked = req["event"]["name"] == "tool.before" and tool in cfg["blocked_tools"]
            reply["input_digest"] = req["input_digest"]
            reply["effects"] = (
                [{"type": "block", "reason_code": "tool_policy"}]
                if blocked and "block" in req["allowed_effects"]
                else []
            )
    else:
        reply.update(status="error", error_code="unsupported_method")

    json.dump(reply, sys.stdout)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
```

### 2. Smoke-test outside AW

Pipe `describe` and `validate_config` requests to stdin and confirm exit `0` with `"status": "ok"` on stdout:

```bash
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"describe","request_id":"req-1"}' \
  | /usr/bin/python3 /absolute/path/to/my-provider.py
printf '%s\n' '{"api_version":"aw-provider/v1alpha2","method":"validate_config","request_id":"req-2","config":{"blocked_tools":["Bash"]}}' \
  | /usr/bin/python3 /absolute/path/to/my-provider.py
```

### 3. Wire into `aw.yaml` and verify

1. Configure `protocol: aw-provider/v1alpha2`, `transport.argv`, and an event step in `aw.yaml`:

```yaml
apiVersion: aw/v1alpha1
kind: AWConfiguration
metadata:
  name: custom-provider-demo
spec:
  daemon:
    startup: on_demand
    endpoint: auto
    state_dir: /absolute/path/to/aw-state
  execution:
    guarantee: native_hook
    default_event_budget_ms: 5000
  audit:
    enabled: true
    payload: metadata_only
  agents:
    qoder:
      adapter: qoder
      argv: [/absolute/path/to/qodercli]
  providers:
    my-policy:
      protocol: aw-provider/v1alpha2
      transport:
        type: stdio
        location: agent
        argv: [/usr/bin/python3, /absolute/path/to/my-provider.py]
      timeout_ms: 1000
      max_output_bytes: 65536
      config:
        blocked_tools: ["Bash"]
  events:
    tool.before:
      enabled: true
      required: true
      steps:
        - id: check-blocked-tools
          provider: my-policy
          operation: check
          effects: [observe, block]
          on_error: block
```

2. Validate and test allow, block, and failure paths against a real Agent (or with the [Integration tutorial](../integration.md)):

```bash
aw config validate --config /absolute/path/to/aw.yaml
aw run --config /absolute/path/to/aw.yaml --agent qoder
```

   Confirm that `aw config validate` prints `configuration valid`.

### 4. Deploy independently

Distribute your executable through your own release channel and reference its absolute path in `transport.argv` (no AW package record required), or optionally package a local `aw install --bundle` archive ([Packages](../reference/packages.md)). Document backend credentials, sockets, and data directories with your Provider.

### Check a standalone Provider with one short policy

Use the [stdio conformance fixture](../../../../../src/aw/crates/aw-cli/tests/short_policy/provider_conformance.rs)
as a working example. It uses the Python SDK, the AW Pi Adapter with a simulated
Pi host, and a local tool. It needs no model or first-party Provider backend.
On Linux, install Rust, Python 3.11+ and Node.js 22+. From the repository root, run the fixture.

```bash
cargo test --manifest-path src/aw/Cargo.toml -p aw-cli --locked --test short_policy provider_conformance::
```

1. Include `share/aw/providers/NAME/capabilities.json` in the local bundle.
   Use the [manifest schema](../../../../../src/aw/crates/aw-config/schemas/provider-capabilities-v1alpha1.schema.json).
   After installation, run `aw list --installed --capabilities --provider NAME --json`.
   Check the public bindings and verify that `config` and `mode_config` are absent.
2. Bind the installed Provider and its manifest to both targets. Select a
   `tool.before` guard and a `tool.after` result replacement with `enforce`
   in one `aw/v1alpha2` policy. Keep the policy and Provider unchanged.
3. Count calls inside the tool for each target. Verify one execution and the
   transformed result on allow. Verify zero executions on denial.
4. Check the same policy with `aw config descriptor` on an entrypoint that
   lacks `withhold_result`. Verify that admission rejects the failure action
   before any tool runs.

### Common Provider patterns

| Pattern | Events & effects | Reference |
| --- | --- | --- |
| Safety / policy checking | `input.submit` or `tool.before` with `observe`, `block` | [sec-core](sec-core.md) · [policy.rs](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/examples/policy.rs) |
| Command rewrite & output compression | `tool.before` with `replace_input`; `tool.after` with `replace_result` | [Tokenless](tokenless.md) |
| Snapshots / audit observation | `tool.before`, `tool.after`, or `compact.before` with `observe` | [Provider protocol](protocol.md) · [Read-only views](views.md) |

See [Provider protocol](protocol.md) for complete schemas, budgets, error codes, and admission rules.

## Contribute an in-tree implementation

Place contributed Providers under `providers/<provider>/` with a maintainer, source, license, bilingual READMEs, offline tests wired into the AW gate, and (for Rust) an independent workspace matching [check_layout.py](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/scripts/check_layout.py). See [providers/README.md](../../../../../providers/README.md).

Build and test first-party Providers from the repository root:

```bash
cargo build --locked --manifest-path providers/agent-sec-core/Cargo.toml
cargo test --locked --manifest-path providers/agent-sec-core/Cargo.toml
cargo build --locked --manifest-path providers/tokenless/Cargo.toml
cargo test --locked --manifest-path providers/tokenless/Cargo.toml
cargo build --locked --manifest-path providers/ws-ckpt/Cargo.toml
cargo test --locked --manifest-path providers/ws-ckpt/Cargo.toml
```

Assemble independent `core`, `sec-core`, `tokenless`, and `ws-ckpt` archives:

```bash
make -C distribution aw-packages VERSION=0.3.2 COMPONENTS='core sec-core tokenless ws-ckpt' OUTPUT="$PWD/target/aw-packages"
```

Note: bundled Rust workspaces currently reference local AW crates in this repo (and Tokenless composition tests use the `sec-core` bridge), so out-of-tree Rust builds await future SDK publication.
