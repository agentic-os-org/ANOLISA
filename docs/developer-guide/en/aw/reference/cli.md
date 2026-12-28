# CLI automation reference

[中文版](../../../zh/aw/reference/cli.md)

Use this reference to integrate `aw` into scripts, CI pipelines, and audit exporters.
For public commands and interactive usage, see the user [CLI reference](../../../../user-guide/en/aw/cli-reference.md).
Run `aw commands --json` for machine-readable command discovery and `<subcommand> --help` for conditional rules.

## Hidden automation and protocol commands

Scripts and Adapters can invoke these commands directly. Parent help, shell completion and the public inventory omit them. Use the full command with `--help` for its options.

- `aw commands` lists public commands offline. Add `--json` for argument metadata. The inventory excludes `aw commands` itself.
- `aw request --socket ABS_PATH [--timeout-ms 1..60000]` sends one JSON request from stdin to an existing service and returns JSON. The default timeout is 5000 ms. See the [local service contract](../../../../../src/aw/docs/design/en/runtime/local-service.md).
- `aw policy` serves the [command Provider protocol](../providers/hooks.md) over stdin and stdout.
- The application owner runs `aw instance prepare --agent TARGET` as a direct child. Apply the returned `environment` and keep the private `binding`. After tasks drain, run `aw instance release --binding FILE` as a direct child. See [independent instances](../deployment/independent-instances.md).
- See the [configuration editor](configuration-editor.md) for `aw config add-*`, `aw config remove-*` and `aw config native-sources`.

## Output selection

| Entrypoint | Output contract |
| --- | --- |
| `install`, `uninstall`, `list --installed`, `doctor`, `recover`, `config init/validate/add-*/remove-*` | Optional local `--json` (human output accepts `--quiet`, `--verbose`, `--color auto\|always\|never`) |
| `service status/stop`, live-app `connect`, `disconnect`, `instance`, `request`, `config native-sources`, `config show`, `update` | Always JSON (do not pass `--json`) |
| `connect --agent TARGET` (without `--pid`) | Check exit code for persistent Hook wiring (may print setup text) |
| `inspect` | Requires `--json` |
| `run` | Preserves native Agent stdio, exit code, and signals; forwards args after `--` |

`--quiet` and `--verbose` are mutually exclusive, and all human-output options conflict with `--json`. `--quiet` retains errors and cleanup warnings.
After removal, `aw uninstall --keep-changed --quiet` writes one `KEPT PATH` line to stdout for each preserved path.

## Management reports

```bash
aw config validate --config "$HOME/aw/aw.yaml" --json
aw doctor --prefix "$AW_PREFIX" --json
```

Example report:

```json
{"format":1,"command":"config remove-hook","status":"succeeded","result":{"kind":"configuration_edited","changed":true}}
```

| Field / status | Consumer action |
| --- | --- |
| `format: 1` | Report schema version |
| `status: succeeded` | Exit `0`; read typed `result` |
| `failed` / `cancelled` / `partial` | Exit `1`; read `error.code` (`partial` = incomplete recovery) |
| `mutation.committed` | Whether package changes crossed the durable commit point |
| `mutation.recovery` | `not_attempted`, `complete`, or `incomplete` |
| `warnings` | Inspect paths and complete cleanup (committed uninstall may exit `0` with warnings) |
| `changed: false` | Edit left configuration bytes unchanged |
| `policy_update_scope: true` | Offline scope validation passed; run `aw update` to activate |
| `result.schema_only: true` | Only the short policy schema passed. The deployment binding was missing. Run validation with `--binding FILE` to check cross-references and capabilities before launch. AW omits this field for full checks. |
| `result.config_revision` | Lowercase SHA-256 of raw `v1alpha1` bytes, or deterministic expanded JSON for a bound `v1alpha2` policy (unbound short policy reports source digest only) |
| `result.policy_source_sha256`, `result.policy_mapping_sha256` | Short policy user-bytes digest and applied Adapter/target mapping digest (mapping omitted if unbound) |
| `result.provider_versions` | Enabled Provider manifest versions keyed by Provider ID (omitted when empty) |
| `result.candidate_config_revision`, `result.baseline_config_revision` | Revisions for `config validate --against` (candidate equals `result.config_revision`) |

Syntax errors print to stderr with empty stdout and exit `1`. If an I/O error occurs after publication, inspect state before retrying.

## Uninstall, discovery, and independent instances

- **Non-interactive uninstall**: Always pass `--yes` (`aw uninstall --prefix ABS_PREFIX --yes`; system scope also requires `sudo` and `--scope system`). `--dry-run` previews only. See [Package management](packages.md) for `needs_recovery`, `package_in_use`, and `plan_blocked`.
- **Command discovery**: `aw commands --json` returns `format`, `name`, `version`, and `commands` offline (`required` marks unconditional flags only; for example, `aw config descriptor --help` lists all 17 built-in `--profile` values and `--profile` is optional only when the target declares `sdk.profiles` or `sdk.profile_files`). `aw completion <shell>` supports `bash`, `zsh`, `fish`, `powershell`, and `elvish`. `aw -V` reports CLI version.
- **Independent instances**: `aw instance` uses the `aw-instance/v1` envelope (`result.state`, operation errors, preparation audit keys). See [Independent instances](../deployment/independent-instances.md).
- **Cooperative SDK listeners**: Use `aw instance list`, `aw connect --sdk-pid PID` (or `--sdk-instance ID` when a process has multiple listeners), and `aw disconnect --sdk-instance ID`. With `--config` and `daemon.startup: on_demand`, `--sdk-pid` starts or reuses AW; `--socket` requires an existing service. See [Cooperative attach and detach](../deployment/native-sdk.md#cooperative-attach-and-detach).

## Public audit export

`aw audit-export` reads one bounded page from an existing same-user service state directory (the service may be stopped).

Prerequisites:
- Use the real service state directory (do not create an empty placeholder).
- Journal directory owned by effective user with mode `0700`; source descriptor and chain files with mode `0600`.
- Request file is a regular file `<= 16 KiB`.

1. Write an enumeration request and run `aw audit-export`:

```bash
AW_STATE=/absolute/private/state
AW_QUERY="$HOME/aw-audit-query.json"
cat > "$AW_QUERY" <<'JSON'
{"api_version":"audit-export.aw/v1alpha1","operation":{"type":"enumerate","cursor":null,"limit":64}}
JSON
aw audit-export --state-dir "$AW_STATE" --request "$AW_QUERY"
```

2. Page through keys by passing `result.next_cursor` until it is `null` (`result.changed` signals key-set changes while paging continues; start a fresh scan periodically to pick up keys outside the initial `through` ceiling).
3. For each key, replace `operation` with `{"type":"read","chain_id":"KEY","cursor":null,"limit":64}` and follow `result.cursor` until both `caught_up` and `terminal` are `true`.
4. Persist records and cursors atomically, deduplicate by producer and UID, compare object digests on replay, and delete `"$AW_QUERY"` when finished.

Responses never contain private journal records. Protocol errors return `result: null` with a stable `error` code and exit `1`. See [Audit export contract](../../../../../src/aw/docs/design/en/runtime/audit-export.md).

## Manual RPC completion audit

A same-user integration can report a completed `tool.after` call over `aw request` using `event.tool.result_projection.status` (when text projection exists) or operation-level `result_status` (`success`, `error`, `interrupted`, `denied`; must agree if both or a recognized native status are supplied; operation-level `result_status` requires `tool.after` and valid public tool-call identity).

- For Qoder, Qoder SDK, and Claude SDK `PostToolUse` events, boolean `tool.result.isError: false` or `tool.result.is_error: false` also reports `success` (explicit failure/interruption takes precedence; missing flags or string `"false"` do not establish success).
- For framework-independent reports, send `native: {}` and keep arbitrary JSON in `tool.result`. AW stores `resultStatus` and the digest of the original `tool.result` unchanged by later Provider text replacement.
- Requires matching CLI and daemon support (`result_status: None` in Rust `aw_service::Operation::OpenEvent` omits it).

### Integration verification script

Prerequisites: running private test service with a configured `tool.after` Provider step (e.g. Tokenless `post_tool`), `aw` on `PATH`, and Python 3. Set `AW_STATE`, `AW_TARGET`, and `AW_ADAPTER` before running (sends a synthetic event without launching an Agent or running shell commands):

```bash
export AW_STATE=/absolute/private/state
export AW_TARGET=openclaw
export AW_ADAPTER=openclaw
python3 - <<'PYTHON'
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid

state = Path(os.environ["AW_STATE"])
target = os.environ["AW_TARGET"]
adapter = os.environ["AW_ADAPTER"]

def rpc(operation):
    reply = subprocess.run(
        ["aw", "request", "--socket", str(state / "aw.sock")],
        input=json.dumps(operation), text=True, capture_output=True,
        check=True, timeout=10,
    )
    return json.loads(reply.stdout)["result"]

binding = rpc({
    "method": "bind", "target": target, "cwd": str(Path.cwd()), "environment": {},
    "capabilities": {
        "adapter": adapter, "version": "audit-example", "entrypoint": "manual-rpc",
        "events": {"tool.before": ["observe", "block"],
                   "tool.after": ["observe", "replace_result"]},
    },
})
instance = binding["instance_id"]
try:
    handle = rpc({
        "method": "open_event", "instance_id": instance, "result_status": "success",
        "event": {
            "name": "tool.after",
            "agent": {"adapter": adapter, "binding_id": target, "instance_id": instance},
            "session_id": "audit-example",
            "tool": {
                "name": "exec", "native_name": "exec", "call_id": str(uuid.uuid4()),
                "input": {"command": "printf AW_AUDIT_EXAMPLE"},
                "result": {"stdout": "AW_AUDIT_EXAMPLE", "exitCode": 0},
                "result_projection": {"text": "AW_AUDIT_EXAMPLE", "status": "success",
                    "content_origin": "command_output", "command": "printf AW_AUDIT_EXAMPLE"},
            },
            "native": {},
        },
    })
    try:
        for step in handle["steps"]:
            print(json.dumps(rpc({"method": "invoke_step", "instance_id": instance,
                "event_id": handle["event_id"], "step_id": step})))
    finally:
        rpc({"method": "close_event", "instance_id": instance, "event_id": handle["event_id"]})
    with tempfile.TemporaryDirectory() as directory:
        request = Path(directory) / "read.json"
        request.write_text(json.dumps({"api_version": "audit-export.aw/v1alpha1",
            "operation": {"type": "read", "chain_id": handle["event_id"],
                          "cursor": None, "limit": 64}}))
        subprocess.run(["aw", "audit-export", "--state-dir", str(state),
                        "--request", str(request)], check=True, timeout=10)
finally:
    rpc({"method": "release_instance", "instance_id": instance})
PYTHON
```

Confirm that `aw audit-export` prints `"error": null`, `ExecutionEvent` with `details.resultStatus: "success"` and `details.resultDigest`, and a `provider.completed` entry per step (`event.closed` keeps `incomplete` because manual RPC does not prove native adoption).

### RPC completion error codes

| Error code | Cause | Action |
| --- | --- | --- |
| `result_status_conflict` | Declared, projected, and recognized native statuses disagree | Align status fields before opening a new event. |
| `result_status_requires_tool_after` | `result_status` sent on a non-`tool.after` event | Omit `result_status` for other event types. |
| `event_invalid` | Invalid normalized event or result projection | Fix event schema fields. |
| `public_event_invalid` | Operation-level `result_status` missing valid public identity metadata | Populate `call_id` and public identity fields. |

Rejected requests never create a journal chain or execute a Provider.
