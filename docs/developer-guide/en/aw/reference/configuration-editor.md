# Configuration editor

[中文版](../../../zh/aw/reference/configuration-editor.md)

Use `aw config` editing commands to add or remove Providers, events, steps, and native source references atomically in an existing YAML/JSON file.
Before editing, exit all Agents using the file and stop the local service (or apply edits via [policy updates](../deployment/policy-updates.md) on supported idle instances).

The `aw/v1alpha1` editor commands (`aw config add-*`, `aw config remove-*` and `aw config native-sources`) remain available to scripts. Parent help, shell completion and the public command inventory omit them. Run a command with `--help` to check its options. See [CLI automation](cli.md) for output formats and other hidden entrypoints.

## Commands

| Command | Action |
| --- | --- |
| `aw config show --config ABS_FILE` | Print the complete working configuration as JSON (includes private values) |
| `aw config show --config ABS_FILE --provider NAME` | Print one Provider |
| `aw config show --config ABS_FILE --event EVENT [--id ID]` | Print one event or one event-scoped step |
| `aw config add-provider --config ABS_FILE --name NAME --definition FILE` | Add a complete Provider definition |
| `aw config remove-provider --config ABS_FILE --name NAME` | Remove an unreferenced Provider |
| `aw config add-event --config ABS_FILE --event EVENT --definition FILE` | Add a complete event definition |
| `aw config add-hook --config ABS_FILE --event EVENT --definition FILE` | Append a step (`id` comes from the definition file) |
| `aw config remove-hook --config ABS_FILE --event EVENT --id ID` | Remove one step from an event |
| `aw config add-native-source --config ABS_FILE --agent TARGET --definition FILE` | Append an AW-owned native source descriptor |
| `aw config remove-native-source --config ABS_FILE --agent TARGET --id ID` | Remove a descriptor while keeping the native file |
| `aw config native-sources --config ABS_FILE --agent TARGET` | Print redacted source categories and order without loading files |

### File safety and idempotence rules

- `--config` must be an absolute, symlink-free path owned by your user, with neither file nor parent writable by group or others (hard links, special bits, and extended ACLs are rejected; Linux `procfs` required).
- Definition files hold one YAML/JSON object (`<= 4 MiB`, max depth `32`).
- Re-adding an identical definition or removing an absent entry leaves the file unchanged; conflicting definitions under the same name fail. Remove referencing steps before removing a Provider.
- Each command rewrites the file atomically (comments and formatting are not preserved—back up first). See [Configuration editing contract](../../../../../src/aw/docs/design/en/configuration/configuration-editing.md).

## Add a rule to an empty configuration

Prerequisites: complete [Installation](../../../../user-guide/en/aw/installation.md) (keeping `AW_HOME`, `AW_PREFIX`, and `AW_QODER`) and have Python 3 installed.

1. Create a private demo directory and empty Qoder configuration:

```bash
export AW_DEMO="$(mktemp -d "$AW_HOME/hook-demo.XXXXXX")"
aw config init --prefix "$AW_PREFIX" \
  --config "$AW_DEMO/aw-core.yaml" --state-dir "$AW_DEMO/state" --qoder "$AW_QODER"
```

2. Write a boolean check script and definition files, set mode `600`, apply the edits, and validate:

```bash
cat > "$AW_DEMO/check-tool.py" <<'PYTHON'
import json
import sys

event = json.load(sys.stdin)
print(json.dumps("AW_DENY_TEST" in json.dumps(event["tool"]["input"], ensure_ascii=False)))
PYTHON
cat > "$AW_DEMO/provider.yaml" <<YAML
transport:
  type: stdio
  location: agent
  argv: [/usr/bin/python3, "$AW_DEMO/check-tool.py"]
timeout_ms: 1000
max_output_bytes: 32
YAML
cat > "$AW_DEMO/event.yaml" <<'YAML'
enabled: true
required: true
steps: []
YAML
cat > "$AW_DEMO/hook.yaml" <<'YAML'
id: check-marker
provider: company
effects: [block]
reason_code: demo_marker_denied
on_error: block
YAML
chmod 600 "$AW_DEMO/check-tool.py" "$AW_DEMO/provider.yaml" "$AW_DEMO/event.yaml" "$AW_DEMO/hook.yaml"
"$AW_PREFIX/bin/aw" config add-provider --config "$AW_DEMO/aw-core.yaml" \
  --name company --definition "$AW_DEMO/provider.yaml"
"$AW_PREFIX/bin/aw" config add-event --config "$AW_DEMO/aw-core.yaml" \
  --event tool.before --definition "$AW_DEMO/event.yaml"
"$AW_PREFIX/bin/aw" config add-hook --config "$AW_DEMO/aw-core.yaml" \
  --event tool.before --definition "$AW_DEMO/hook.yaml"
"$AW_PREFIX/bin/aw" config show --config "$AW_DEMO/aw-core.yaml" \
  --event tool.before --id check-marker
"$AW_PREFIX/bin/aw" config validate --config "$AW_DEMO/aw-core.yaml"
```

   Confirm that `aw config validate` prints `configuration valid`.

3. Launch Qoder, verify that `AW_OK` runs while `AW_DENY_TEST` is blocked, then stop the service and remove `$AW_DEMO`:

```bash
aw run --config "$AW_DEMO/aw-core.yaml" --agent qoder
aw service stop --config "$AW_DEMO/aw-core.yaml"
rm -r -- "$AW_DEMO"
```

## Native source references

`spec.agents.<target>.native_config.sources` stores an ordered list of references for an embedding Adapter:

- Required fields: `id` (unique per target), `kind` (`file`, `environment`, `argument`, or `discovery`), `scope`, and `reference` (path or lookup key; keep secrets in native files). Optional: `base_dir`.
- The editor never opens referenced native files, preserves order, rejects conflicting IDs, and drops the `native_config` section when the last entry is removed (remove `native_config` from every target before downgrading to an older AW build).
- Source descriptors are launch settings: `aw config validate --against` rejects changing them during a policy update.
- `aw config native-sources` prints redacted entries (`native: declared_not_loaded`, `aw: not_admitted`) without changing built-in `aw run` source selection.

For this example, set `AW_HOME` to a private directory with an `aw/v1alpha1` file named `aw.yaml` and a `qoder` target. Check that the file name `native-source.json` and the source ID `project` are both available.

1. Write a private mode `600` source definition, register it for `qoder`, and inspect recorded sources.

   ```bash
   cat > "$AW_HOME/native-source.json" <<'JSON'
   {"id":"project","kind":"file","scope":"project","reference":"./native.yaml"}
   JSON
   chmod 600 "$AW_HOME/native-source.json"
   aw config add-native-source --config "$AW_HOME/aw.yaml" --agent qoder \
     --definition "$AW_HOME/native-source.json"
   aw config native-sources --config "$AW_HOME/aw.yaml" --agent qoder
   ```

2. Confirm that `aw config native-sources` prints `declared_not_loaded` / `not_admitted` with the source index and category (no native contents or credentials appear).

3. Remove the reference without deleting the original native file when finished.

   ```bash
   aw config remove-native-source --config "$AW_HOME/aw.yaml" --agent qoder --id project
   ```

## Embedding a native loader

1. Pass ordered references directly to your native loader via `aw_adapter::configuration::NativeConfiguration::new(&config, target)?.load(loader)`. Keep original cwd, environment, argv, credentials, and options intact; propagate native errors unchanged.
2. Return `NativeLoad { value, sources }` containing the original value/live handle and the actual consumed sources in native precedence order (include discovered sources; omit unused ones).
3. Call `LoadedConfiguration<T>::admit(capabilities, provider_evidence)` to run standard Provider admission (`admitted_not_active`; runtime activation still requires service route adoption and revision gating). Keep the admitted result paired with its runtime revision.

The `native_configuration` consumer suite verifies unknown fields, source order, live updates, native errors, Provider failures, editing conflicts, and redaction on a deterministic fixture.
