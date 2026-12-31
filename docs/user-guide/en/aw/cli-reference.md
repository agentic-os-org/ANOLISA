# AW command reference

[中文版](../../zh/aw/cli-reference.md)

Use this page to look up any `aw` subcommand, its required options, defaults, and side effects.
For a guided first run, start with [Quickstart](index.md); for installation steps, see [Installation](installation.md).

## Syntax and help

- Placeholders in ALL CAPS (`FILE`, `DIR`, `TARGET`) must be replaced with real values. `ABS_FILE`, `ABS_DIR`, and `ABS_PATH` require absolute paths.
- Put options after their subcommand. AW has no global `--config` or `--json` flags. You can repeat `--template-var`, `--source` in `aw plan`, and positional arguments. Supply each other option only once.
- `-h` / `--help` works on public commands; `-V` / `--version` prints the AW CLI version at the root. Pass help or version flags once as the final argument. Help, `commands`, and `completion` never load configuration or start services.
- `--agent TARGET` selects a key under `spec.agents` (such as `qoder`); it never installs the Agent. Expand shell variables in your shell before passing arguments—AW does not expand variables inside YAML files.

```bash
aw --help
aw --version
aw commands
aw commands --json
aw run --help
aw config init --help
```

## Public command index

| Command | Purpose |
| --- | --- |
| `aw run` | Launch a configured Agent with AW |
| `aw connect` | Register persistent native Hooks or attach a supported native/SDK application |
| `aw disconnect` | Detach a live native/SDK application while keeping its process running |
| `aw config init` | Generate configuration offline (`aw/v1alpha1` or `--short` `aw/v1alpha2`) |
| `aw config profile` | Generate a custom SDK profile for one tool function |
| `aw config descriptor` | Compile config-bound SDK deployment hints (`aw-deployment/v1alpha1`) |
| `aw config show` | Print full or filtered configuration as JSON |
| `aw config validate` | Validate configuration and optionally check `--against` update scope |
| `aw config add-provider` | Add one complete Provider definition |
| `aw config remove-provider` | Remove an unreferenced Provider |
| `aw config add-event` | Add one complete event definition |
| `aw config add-hook` | Append a step to an existing event |
| `aw config remove-hook` | Remove one event-scoped step |
| `aw config native-sources` | List redacted native source declarations |
| `aw config add-native-source` | Record a native source reference |
| `aw config remove-native-source` | Remove a native source reference |
| `aw service serve` | Run the local AW service in the foreground |
| `aw service status` | Query an existing service |
| `aw service stop` | Request service shutdown |
| `aw update` | Activate a new policy on one supported idle instance |
| `aw inspect` | Query service status and optional Provider summaries |
| `aw install` | Install local Provider extensions |
| `aw uninstall` | Remove locally managed Provider extensions |
| `aw list` | List registered Provider extensions or their declared capabilities |
| `aw doctor` | Verify installed local Provider files |
| `aw recover` | Recover interrupted local package operations |
| `aw commands` | Enumerate public commands and optional machine-readable metadata |
| `aw completion` | Print a shell completion script |
| `aw instance setup` | Install startup assets in a selected private directory |
| `aw instance exec` | Replace AW with the configured SDK application in the same process |
| `aw instance prepare` | Prepare the calling application's native factory and registration |
| `aw instance release` | Release the owner's registration and staged assets |
| `aw instance list` | Discover applications with installed cooperative SDK support |
| `aw instance` | Register, confirm, query, and release application-owned instances via stdin JSON |
| `aw audit-export` | Read one retained public audit page without a live service connection |
| `aw request` | Send one stdin JSON operation to an existing service (integration/diagnostics) |
| `aw policy` | Serve AW's command Provider protocol over stdin/stdout (custom rules) |

## Output options

Shared output options apply to: `install`, `uninstall`, `list`, `doctor`, `recover`, `config init`, `config validate`, `config add-provider`, `config remove-provider`, `config add-event`, `config add-hook`, `config remove-hook`, `config add-native-source`, and `config remove-native-source`.

| Option | Default and meaning |
| --- | --- |
| `--json` | Emit a versioned management JSON report instead of a human summary |
| `--quiet` | Suppress success summaries; keep errors and cleanup warnings |
| `--verbose` | Add operation-scope details on stderr |
| `--color auto\|always\|never` | Default `auto`; color human management summaries |

- `--json` conflicts with `--quiet`, `--verbose`, and `--color`; `--quiet` conflicts with `--verbose`.
- `service status`, `service stop`, live-app `connect`, `disconnect`, `update`, `request`, `config show`, and `config native-sources` always emit JSON and reject `--json`. `inspect` requires `--json`.
- `run` preserves the native Agent's stdout/stderr, exit code, and signals. For `aw connect --agent TARGET` persistent Hook wiring, check the exit code. See [CLI automation](../../../developer-guide/en/aw/reference/cli.md) for JSON report schemas and exit codes.

## Launch and connect

### `aw run`

| Argument | Required / default | Meaning |
| --- | --- | --- |
| `--config FILE` | Required | AW configuration file (`aw/v1alpha2` or `aw/v1alpha1`) |
| `--binding FILE` | Optional (sibling `.deployment.json`) | Target and Provider binding for an `aw/v1alpha2` short policy |
| `--agent TARGET` | Required | Configured target name under `spec.agents` |
| `--native-profile NAME` | Adapter-specific | Required existing Hermes profile directory; rejected by OpenClaw |
| `--native-settings FILE` | Adapter-specific | Optional Qoder overlay; required with `--native-state-dir` for OpenClaw; rejected by Hermes |
| `--native-state-dir DIR` | Adapter-specific | Required existing OpenClaw state directory; rejected by Hermes |
| `--reloadable` | Off | Opt into restricted reloadable bridge on supported entrypoints (ordinary resident Qoder SDK and QwenPaw support updates without it) |
| `-- AGENT_ARGS...` | Optional | Literal arguments appended to the native command |

```bash
aw run --config "$AW_HOME/aw.yaml" --agent qoder
aw run --config "$AW_HOME/aw.yaml" --agent qoder -- -p 'Read the current directory with a tool.'
```

AW starts its local service on demand and keeps it reusable after exit. See [Service and policy updates](#service-and-policy-updates), [Agent guides](../../../developer-guide/en/aw/native-agents.md), and [Policy updates](../../../developer-guide/en/aw/deployment/policy-updates.md).

Keep the configuration and the deployment binding outside the service state directory or use ordinary names such as `settings.yaml` and `settings.deployment.json` there.
AW reserves `aw.sock`, `io.sock`, `.aw.tmp`, `.io.tmp`, `service.log`, `service.lock`, `launch.lock`, `journal` and its contents, and `config-<revision>.yaml` (64 lowercase hexadecimal digits).
If either input path uses a reserved entry, AW exits with code `1` before launch. AW checks each symbolic link along the path and the final target. The same rules apply to bind mounts of the state directory. Move the file and update its path. `aw config validate` can still validate the file at its original location.

### `aw connect`

Native Hook registration, process attachment, and `--sdk-pid` without `--socket` apply the [input path restrictions](#aw-run) before changing the connection.

| Argument | Required / default | Meaning |
| --- | --- | --- |
| `--config FILE` | Default: `./aw.yaml` | AW configuration; conflicts with `--socket` |
| `--binding FILE` | Optional | Deployment binding for `aw/v1alpha2` short policy |
| `--agent TARGET` | Native mode | Configured native target; conflicts with SDK selectors |
| `--native-profile NAME` | Adapter-specific | Native profile for persistent registration; conflicts with `--pid` and SDK selectors |
| `--pid PID` | Optional with `--agent` | Attach to an idle, caller-owned Qoder TUI or QwenPaw App process |
| `--sdk-pid PID` or `--sdk-instance ID` | Select one (SDK mode) | Attach to an application with installed SDK listener; conflicts with native selectors |
| `--socket ABS_PATH` | Optional (SDK mode) | Connect to an existing service instead of resolving from `--config` |
| `--timeout-ms N` | `100..30000`, default `5000` | Wait limit for SDK application confirmation |

Without `--pid`, `aw connect --agent TARGET` performs persistent Hook registration. With `--pid`, ownership, readiness, and idle checks apply. See [Process attachment](../../../developer-guide/en/aw/deployment/process-attach.md) and [Applications with an installed SDK](#applications-with-an-installed-sdk).

### `aw disconnect`

Detach an idle connection while keeping the native process, persistent startup wiring, and AW service running:

- **Native process**: `aw disconnect --agent TARGET --pid PID` (optional `--config FILE`, default `./aw.yaml`).
- **SDK application**: `aw disconnect --sdk-instance ID` (get `ID` from `aw instance list`; accepts `--config FILE` or `--socket ABS_PATH`, and `--timeout-ms N` `100..30000`, default `5000`; does not accept `--pid`).

To remove inactive Qoder startup wiring, run `aw instance setup --remove`.

## Configuration

All `aw config` commands run offline without starting Providers, Agents, or services. Exit running Agents and stop the service before editing `aw.yaml`, or apply changes with `aw update` on supported idle instances.

### `aw config init`

| Argument | Required / default | Meaning |
| --- | --- | --- |
| `--prefix ABS_DIR` | Required | Existing installation prefix for package and template verification |
| `--config ABS_FILE` | Required | New private config path outside `--prefix`; refuses to overwrite existing files |
| `--state-dir ABS_DIR` | Required | Private AW runtime/audit directory (must be user-owned mode `0700` if existing, outside payloads) |
| `--qoder ABS_FILE` | Required unless `--openclaw` | Qoder executable |
| `--node ABS_FILE` | Required with `--openclaw` | Node executable |
| `--openclaw ABS_FILE` | Required unless `--qoder` | Readable OpenClaw entry script (requires `--node`) |
| `--provider none\|command` | `none` | Empty policy or boolean command rule; conflicts with `--template` |
| `--template ABS_FILE` | Optional | Explicit Provider/distribution template |
| `--short` | Off | Write an `aw/v1alpha2` policy and a sibling `<config-stem>.deployment.json` file. AW expands command rules to `aw/v1alpha1` during validation with the binding. |
| `--template-var NAME=VALUE` | Repeatable with `--template` | Literal substitution (`NAME`: 1–128 ASCII uppercase/digits/`_`; `PREFIX` and `STATE` are reserved) |
| `--check ABS_PROGRAM` | Required for `--provider command` | Boolean rule executable |
| `--effect block\|observe` | Required for `--provider command` | Action when `--check` returns `true` |
| `--reason-code CODE` | Required for `--provider command` | Use 1–128 ASCII letters, digits, `_`, `.`, or `-` in any order. For example, both formats accept `--reason-code=-x`. |
| `-- CHECK_ARGS...` | Optional for `--provider command` | Literal args passed to `--check` |
| Shared output options | Optional | See [Output options](#output-options) |

If you put `--config` inside `--state-dir`, you can use a name such as `settings.yaml`.
The AW service reserves `aw.sock`, `io.sock`, `.aw.tmp`, `.io.tmp`, `service.log`, `service.lock`, `launch.lock`, `journal`, and `config-<hash>.yaml` directly under `--state-dir`.
The value of `<hash>` is 64 lowercase hexadecimal digits.
Both full and `--short` modes reject these paths and all paths below them. This rule also applies to bind mounts of the state directory.

Generator targets Qoder and OpenClaw; configure other Agents using [Agent guides](../../../developer-guide/en/aw/native-agents.md). See [Configuration and launch](configuration.md) for templates.

### `aw config validate`

| Argument | Required / default | Meaning |
| --- | --- | --- |
| `--config FILE` | Required | Candidate configuration (relative paths accepted) |
| `--against BASELINE_FILE` | Optional | Check the policy update scope. An `aw/v1alpha2` baseline uses its own sibling `<stem>.deployment.json`. You can also use an expanded `aw/v1alpha1` baseline. |
| `--binding FILE` | Optional (sibling `<stem>.deployment.json`) | Deployment binding for the `aw/v1alpha2` candidate (`--config`) only. Use regular files or symlinks to regular files for `--config`, `--against` and all deployment bindings. |
| Shared output options | Optional | See [Output options](#output-options) |

Each target may select at most **64 enabled steps** across all enabled events (disabled events/steps and steps excluded by tool selectors do not count).
A successful check exits `0`. The summary shows which checks passed.

- `configuration valid` indicates full offline validation.
- `schema-only check passed` means the short policy has no default deployment binding. AW skipped cross-references and capability checks. Before launch, specify `--binding FILE` to require the binding.
- `policy update scope valid; runtime activation is not checked` indicates that the comparison with `--against` passed.

A failed check exits `1`. For configuration errors, `--json` reports `invalid_configuration`. See [CLI automation](../../../developer-guide/en/aw/reference/cli.md).

### `aw config profile`

Create an `aw-instrumentation-profile/v1alpha1` file in the application's environment.
Install the matching AW SDK and the target package first. Use only trusted code.
The probe imports the module and runs its initializers. It does not call the tool or install Hooks.
For Node.js, the probe clears `NODE_OPTIONS`. Use a writable named CommonJS export when the package supports `import`.
If `import` and `require()` select different files, both must expose a writable target with the same function fingerprint.

For example, run these commands from an application directory where `app-tools` exports synchronous `run(input)`.
Use a new output path.

```sh
aw config profile --runtime js --module app-tools --target run --output tools.json
sha256sum tools.json
```

AW creates a mode `0600` file with the package release and function fingerprint.
Add its absolute path and the printed file digest to [`sdk.profile_files`](configuration.md#pin-application-tool-functions).
After an upgrade, generate a new file and update both values. Keep the previous file and digest for rollback.

| Option | Use |
| --- | --- |
| `--runtime`, `--module`, `--target` | Required. Select `python` or `js`, the import name or npm specifier, and the dotted function or export path. |
| `--package` | Supply the Python distribution name if it differs from the top-level import. |
| `--id` | Set a unique profile ID. The default is the target path. |
| `--call` | Select `sync` (default), `async`, `sync_iter`, or `async_iter`. |
| `--event` | Use `tool.before` (default) for observation and blocking or `tool.after` for observation of a JSON result. Repeat to include both. |
| `--tool-name`, `--tool-name-from` | Set a literal name or read text from a field path. The default is the last target segment. |
| `--input-from` | Read JSON input from a field path. The default is `arg.0`. For `run(name, input)`, use `--tool-name-from arg.0 --input-from arg.1`. |
| `--resolve-from`, `--interpreter` | Select the application directory or entry file and interpreter. Defaults are the current directory and `python3` or `node` on `PATH`. |
| `--output` | Atomically create a new file. Omit this option to print formatted JSON to stdout. |

### `aw config descriptor`

Compile an offline `aw-deployment/v1alpha1` JSON descriptor (always JSON; do not add `--json`):

- Required: `--config ABS_FILE --agent TARGET`
- Conditionally required: `--profile PROFILE` — optional when the target declares instrumentation profiles (`sdk.profiles` or `sdk.profile_files`, where only `application-hooks` is accepted if specified); required for all other targets.
- Optional: `--binding FILE`, `--write-config ABS_FILE` (writes expanded private JSON config for SDK registration from a short policy)
- Built-in profiles: the CLI registers **17** built-in profiles (including `application-hooks`, resident Hook profiles such as `qoder-public-hooks`, `qwenpaw-installed-native-hooks`, `hermes-installed-native-hooks`, `claude-resident-hooks`, `pi-worker-hooks`, and interactive approval profiles). Run `aw config descriptor --help` for the complete list.

The command validates config, wiring support, and offline socket resolution (`aw.sock` within Linux socket path limits) without starting any process. The output contains config SHA-256, target, profile, service endpoint, input-wait flag, and availability (omitting Provider credentials). Publish the output as an application-user-owned private file and regenerate whenever config or wiring changes. See [SDK deployment](../../../developer-guide/en/aw/deployment/native-sdk.md).

### `aw config show`

| Argument | Required / default | Meaning |
| --- | --- | --- |
| `--config ABS_FILE` | Required | Existing private user-owned, symlink-free configuration |
| `--agent TARGET` | Optional | Show effective Hook requirements and revision for one bound target (exclusive) |
| `--binding FILE` | Optional | Expand a short policy using this binding file |
| `--provider NAME` | Optional | Show one Provider (conflicts with `--event`) |
| `--event EVENT` | Optional | Show one event |
| `--id ID` | Optional (requires `--event`) | Show one step within the event |
| `--sdk-target ADAPTER[/TARGET]` | Optional (exclusive) | Print SDK startup settings (`target`, `endpoint`, input flag, `target_requires_service`; `{"target":null}` if unknown/ambiguous) |

With no selector, `aw config show` prints the complete configuration as JSON (expanded `aw/v1alpha1` for short policies). Review output before sharing because it includes private Provider values.
All runtime/inspection commands (`run`, `plan`, `connect`, `instance setup`, `instance prepare`, `update`, `service`, `inspect`, `config descriptor`) accept `--binding FILE` for short policies (defaulting to sibling `.deployment.json`).
If you use only a full `aw/v1alpha1` configuration, omit `--binding`. AW rejects the option before it reads the binding file.

### `aw plan`

Check static Hook coverage before launching an agent. Pass one `--source FILE`
per candidate `SourceCapability` JSON document. Use `--binding FILE` to select
a deployment for a short policy.

```bash
aw plan --config ./aw.yaml --agent qoder --source ./native-source.json --require-complete > plan.json
```

By default, a resolved plan exits with status 0. With `--require-complete`, AW
writes the same JSON and exits with status 1 if `hook_plan.coverage.gaps`
has entries or any satisfied Hook lists `unavailable_optional_steps`.
Missing required Hooks remain errors in both modes. Planning starts no agent
or Provider and leaves `source_readiness` set to `unknown`.

### Configuration edit commands

All commands below require a private, user-owned, symlink-free `--config ABS_FILE`, accept [shared output options](#output-options), and atomically rewrite the full file (back up first if you keep comments/formatting). Definition files contain one YAML/JSON object.

| Command | Additional required arguments | Meaning |
| --- | --- | --- |
| `aw config add-provider` | `--name NAME --definition FILE` | Add a complete Provider definition |
| `aw config remove-provider` | `--name NAME` | Remove a Provider after removing its Hook references |
| `aw config add-event` | `--event EVENT --definition FILE` | Add a complete event and its steps |
| `aw config add-hook` | `--event EVENT --definition FILE` | Append one step (`id` comes from the file) |
| `aw config remove-hook` | `--event EVENT --id ID` | Remove one step (keeps empty event) |
| `aw config add-native-source` | `--agent TARGET --definition FILE` | Append a native source reference without reading the native file |
| `aw config remove-native-source` | `--agent TARGET --id ID` | Remove the source reference while keeping the native file |

See [Configuration editor](../../../developer-guide/en/aw/reference/configuration-editor.md) for permissions, idempotence, and source fields.

### `aw config native-sources`

Requires `--config ABS_FILE --agent TARGET`. Prints redacted native source declarations as JSON without loading native files or changing coverage. Does not accept shared output options.

## Service and policy updates

### `aw service serve`

AW checks the [reserved paths](#aw-run) under `--state-dir` before it creates sockets. On-demand startup uses a verified, read-only configuration snapshot in that directory.

Requires `--config FILE --state-dir ABS_DIR`. Runs the local AW service in the foreground until stopped (no systemd unit is installed). Routine use prefers on-demand startup via `aw run`.

### `aw service status` and `aw service stop`

Use `--config FILE` to locate the service. For a short policy, add `--binding FILE` to select a deployment binding. With `--binding` alone, AW reads `aw.yaml` in the current directory. AW rejects a binding with a full configuration or when the selected service differs from the recorded connection.
To use a socket directly, pass `--socket ABS_PATH` without `--config` or `--binding`.

Both commands return JSON without starting a service. Exit all sharing Agents before calling `aw service stop`. See [Routine operations](operations.md).

In the output of `aw service status`, `result.approval_release_audit_gaps` counts approval release notifications with incomplete audit records since the service started.
If the count increases, check the available space and write permissions in the audit directory. `result.audit_healthy` reports the health of the primary audit separately.

### `aw update`

| Argument | Required / default | Meaning |
| --- | --- | --- |
| `--config FILE` or `--socket ABS_PATH` | Default: `--config aw.yaml` | Select the running service |
| `--binding FILE` | Optional | Deployment binding for a short policy in `--config` or `--policy` |
| `--agent TARGET` | At least one selector required | Select unique target root, or constrain `--instance` / `--pid` |
| `--instance ID` | Conflicts with `--pid` | Select instance by AW ID |
| `--pid PID` | Conflicts with `--instance` | Select unique root for a caller-owned live PID in the same PID namespace |
| `--policy FILE` | Required with `--socket` (else defaults to `--config`) | Complete candidate policy |
| `--expected-revision SHA256` | Current instance revision | Optimistic concurrency guard (conflicts are not retried) |

The target must support idle updates and complete cleanup first. Output is JSON (do not pass `--json`). See [Policy updates](../../../developer-guide/en/aw/deployment/policy-updates.md).

### `aw inspect`

Requires `--config ABS_FILE --json`. Queries service status and executes configured Provider view commands. Never installs missing backends. See [Routine operations](operations.md).

## Local Provider extensions

These commands manage unpacked local Provider bundles declaring `aw-provider/v1alpha2` in `package.json`. They reject AW core, backend binaries, `manifest.json` bundles, URLs, and RPM/DEB files.

### `aw install`

| Argument | Required / default | Meaning |
| --- | --- | --- |
| `--bundle ABS_DIR` | Required | Unpacked local Provider bundle |
| `--prefix ABS_DIR` | Required | Target extension prefix |
| `--dry-run` | Off | Preview files and conflicts without writing |
| `--scope user\|system` | `user` | Package database scope (`system` requires root + explicit flag) |
| Shared output options | Optional | See [Output options](#output-options) |

### `aw uninstall`

| Argument | Required / default | Meaning |
| --- | --- | --- |
| `PACKAGE...` | Optional | Exact package IDs (omit to remove all packages in `--prefix`) |
| `--prefix ABS_DIR` | Required | Registered extension prefix |
| `--dry-run` | Off | Preview removal and blockers without writing |
| `--keep-changed` | Off | Keep changed/missing payload paths while clearing package records |
| `--scope user\|system` | `user` | Package database scope (`system` requires root) |
| `-y`, `--yes` | Off | Confirm removal (required for `--json` or non-TTY) |
| Shared output options | Optional | See [Output options](#output-options) |

External configuration and state remain intact. Blocked human plans print problems to stderr with empty stdout. See [Upgrade and uninstall](operations.md#upgrade-and-uninstall).

### `aw list`, `aw doctor`, and `aw recover`

| Command | Arguments | Meaning |
| --- | --- | --- |
| `aw list` | Required `--installed`; optional `--prefix ABS_DIR`, `--scope user\|system`, shared output options | Read local recorded installations |
| `aw doctor` | Optional `--prefix ABS_DIR`, `--scope user\|system`, shared output options | Check installed file integrity and permissions (read-only) |
| `aw recover` | Optional `--scope user\|system`, shared output options | Recover interrupted package transactions (`system` requires root) |

Being root never switches `--scope` automatically. See [Provider bundles](../../../developer-guide/en/aw/reference/packages.md) for database locations and recovery.

### `aw list --installed --capabilities`

Use the installed manifest declarations to select Provider capabilities for an
`aw/v1alpha2` policy. The command reads the user database by default. Use
`--scope system` for system records or `--prefix ABS_DIR` for one registered
installation. Add `--provider NAME` to match the exact short-policy Provider name.
The [shared output options](#output-options) apply.

```bash
aw list --installed --capabilities
aw list --installed --capabilities --provider tokenless --json
```

Each entry in `result.providers` gives the Provider name, manifest version,
capability names, modes, tool classes and Hook bindings (ID, event, operation
and effects). Only manifests recorded by `aw install` are eligible. An empty
array means no declarations matched. A missing, changed or invalid selected
manifest fails the query. Run `aw doctor` to check the installed files.
Each manifest can be up to 4 MiB. If the selected manifests exceed 16 MiB
in total, narrow the query with `--prefix` or `--provider`.
For `needs_recovery`, pause package writes and run `aw recover` with the same
scope. This query omits the recovery path.

Discovery omits private templates, starts no Provider and makes no service
connection. Use `aw config show --config ABS_FILE --binding FILE` to inspect
the private deployment, `aw plan` for static target coverage and
`aw service status` for live status.

## Discovery, completion, and integration

- **`aw commands [--json]`**: Lists public commands and optional argument metadata from the CLI parser.
- **`aw completion SHELL`**: Prints completion script (`bash`, `zsh`, `fish`, `powershell`, `elvish`) to stdout without installing it (e.g. `aw completion bash > aw.bash`).
- **`aw request --socket ABS_PATH [--timeout-ms 1..60000]`**: Sends one stdin JSON request to an existing service and returns JSON (default timeout `5000` ms). See [Local service contract](../../../../src/aw/docs/design/en/runtime/local-service.md).
- **`aw policy`**: Serves AW's command Provider protocol over stdin/stdout for custom rules (not a policy viewer). See [Custom Hooks](../../../developer-guide/en/aw/providers/hooks.md).

## Compatibility and internal entrypoints

Removed legacy commands (update scripts before upgrading AW):

| Removed command | Current command |
| --- | --- |
| `aw serve` | `aw service serve` |
| `aw status` | `aw service status` |
| `aw stop` | `aw service stop` |
| `aw validate` | `aw config validate` (use `--json` for scripts; `format: 1`, `status`, `result`/`error`) |
| `aw agent connect`, native `aw install --config FILE --agent TARGET`, `aw instance attach` | `aw connect` (`--config` defaults to `aw.yaml`) |
| Native `aw connect --pid PID --remove` / `aw instance attach --pid PID --remove` | `aw disconnect --agent TARGET --pid PID` |
| `aw instance detach --sdk-instance ID` | `aw disconnect --sdk-instance ID` |
| `aw instance update` | `aw update` |

Hidden internal commands (`aw hook`, `aw bridge`, `aw scope`) are invoked only by Adapters with version-matched private bindings and are omitted from `aw commands` and shell completion. Never handcraft calls or share bindings between workers; use the managed factories in [Agent guides](../../../developer-guide/en/aw/native-agents.md).

## `aw instance exec`

The [input path restrictions](#aw-run) apply before AW creates startup files.

```text
aw instance exec [--config FILE] [--binding FILE] --agent TARGET --directory ABS_DIR [-- ARGS...]
```

Select an SDK target with instrumentation profiles. The default configuration is `./aw.yaml`.
For Python profiles, set `argv` to start `python`, `python3`, or a versioned interpreter such as `python3.12`.
You can specify a path or use a plain `env` prefix, as in `[/usr/bin/env, python3, app.py]`.
AW rejects other launchers, `env` options, and variable assignments.
The preload uses `PYTHONPATH` to load `sitecustomize.py`. AW rejects `-I`, `-E`, and `-S` as interpreter options.
After the script, module, or command, these values pass to the application unchanged.
Use `--binding` to specify a deployment binding for an `aw/v1alpha2` short policy.
For each launch, specify a fresh directory that you own with mode `0700`.
AW creates the directory if necessary. After the application exits, remove the directory and its files manually.

The application replaces AW and keeps its PID and current working directory.
AW appends the arguments after `--` to the configured `argv` as literal values.
The SDK preload connects directly to the service. No launcher remains to check readiness or a `.closed` cleanup receipt.

Run the service and the application as the same user in the same PID namespace.
For `on_demand` startup, run `aw instance exec` under an init process that runs as PID 1 and reaps orphaned processes.
If `aw instance exec` runs as PID 1, it has no ancestor reaper in that namespace and cannot use a service.
If `aw instance exec` is a child subreaper (`PR_SET_CHILD_SUBREAPER`), it can only reuse a service outside its process subtree.
For this subreaper, start a matching service separately with `aw service serve` in either `on_demand` or `external` mode.
AW rejects direct children and indirect descendants.
If AW cannot use a service, a `required` policy stops the launch before `exec`.
With `native_fallback`, the application starts without the profile preload.
If the startup helper exits without confirmation, AW can reuse a service
that passes the configuration, identity, and health checks.
If cleanup remains uncertain, AW tries to write `service-cleanup-unconfirmed`
in the private startup directory. If application startup also fails,
the error includes the cleanup warning.
Before you retry after a warning, run `aw service status --config FILE`.
If you used `--binding FILE` at launch, specify the same binding for this check.

## `aw instance setup`, `prepare`, and `release`

The [input path restrictions](#aw-run) apply to setup and preparation. You can still remove an existing installation with `aw instance setup --remove` if a file occupies a reserved path.

Use these commands to keep an application's native startup command after one-time integration (`setup` for Qoder TUI/print, OpenClaw Gateway, Hermes local chat, and QwenPaw App; `prepare` and `release` for SDK application startup/teardown). Unprepared processes must be prepared and restarted before they can report Ready.

Before Qoder `setup` or `setup --remove`, stop Qoder and all other programs
that write `$HOME/.qoder/settings.json`. Close all writable handles to the file.
After the command finishes, reopen the current file by path. Online attachment,
probes and detachment do not require this shutdown.

The directory lock coordinates only AW setup and removal in the same startup
directory. AW protects replacements at the original descriptor path during
cleanup. Do not modify or replace AW's internal temporary files. AW can miss
concurrent writes and cannot guarantee recovery if a program replaces a
temporary file or writes through an old handle.

| Option | Commands | Meaning |
| --- | --- | --- |
| `--config FILE` | `setup`, `prepare` | Defaults to `./aw.yaml` |
| `--agent TARGET` | `setup`, `prepare` | Required configured target |
| `--directory ABS_DIR` | `setup` | Required user-owned directory with no group/other write (`0700` for Qoder; dedicated venv `site-packages` for Python) |
| `--remove` | Qoder `setup` only | Remove inactive startup wiring while keeping user Hooks (exit live owners first) |
| `--native-settings FILE`, `--native-state-dir DIR` | OpenClaw | Existing native settings and state directory |
| `--native-profile DIR` | Hermes | Existing connected native profile |
| `--binding FILE` | `release` | Exact private binding returned by `prepare` |

- `setup` outputs JSON with `environment` and created `files`, refuses overwrites, keeps existing Python `sitecustomize`, and leaves running processes unchanged. Apply `environment` and restart the target app.
- AW rejects detected conflicts before it publishes Qoder settings. After an exchange, AW keeps the displaced file and reports its path if directory sync or safe reading fails, or if the contents changed. If AW reports a retained file, keep Qoder stopped and follow the [recovery steps](../../../developer-guide/en/aw/agents/qoder.md#recover-from-a-setup-or-removal-error).
- `prepare` must run as a direct child of the app owner (no shell wrapper); it returns JSON (`instance_id`, `environment`, `binding`, `command`, `state: pending_ready`). Apply `environment` and enter the documented factory; native confirmation establishes readiness.
- After work and cleanup finish, call `aw instance release --binding FILE` as a direct child to remove staged files without stopping sibling instances or the daemon. See [Independent instances](../../../developer-guide/en/aw/deployment/independent-instances.md).

<a id="aw-instance-attach-and-aw-update"></a>

## `aw connect` and `aw update`

Run from the directory containing `aw.yaml` (or pass `--config FILE`). Native attachment currently supports Qoder TUI and QwenPaw App under [external-process prerequisites](../../../developer-guide/en/aw/deployment/process-attach.md). Pause dispatch before attaching, wait for native confirmation before resuming, and disconnect only when idle:

```bash
aw connect --agent TARGET --pid NATIVE_PID
aw update --pid NATIVE_PID --policy next.yaml
aw disconnect --agent TARGET --pid NATIVE_PID
```

If multiple instances share a target, select one with `--pid` or `--instance`. Busy or rejected updates leave the active policy unchanged.

### Applications with an installed SDK

For a cooperating app with an installed SDK plugin and `daemon.startup: on_demand`, attach by PID:

```bash
aw connect --config aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

If one process hosts multiple SDK listeners, select `--sdk-instance ID` from `aw instance list --config aw.yaml`. Detach when idle with `aw disconnect --sdk-instance ID`. For QwenPaw startup before AW, see [Deferred tool-after attachment](../../../developer-guide/en/aw/deployment/python-sdk.md#deferred-tool-after-attachment).

## `aw instance`

Low-level JSON registration protocol for explicit Adapters connecting to a same-user daemon (`--socket ABS_PATH` required; `--timeout-ms` `1..60000`, default `30000`). Use `--connect` to verify service identity without stdin; other operations read JSON from stdin and return JSON.

```bash
AW_SOCKET=/absolute/private/state/aw.sock
aw instance --socket "$AW_SOCKET" --connect
```

Confirm that output contains `"connected": true`. See [Independent instances](../../../developer-guide/en/aw/deployment/independent-instances.md).

## `aw audit-export`

Read one retained public audit page offline as the service owner (never starts or stops services; exits `1` on error):

- Required: `--state-dir ABS_DIR` (directory containing `journal/`), `--request ABS_FILE` (JSON request file)
- Optional: `--timeout-ms 1..60000` (default `5000`)

Journals without a source descriptor return `source_missing`; legacy chains return `unsupported_history`. See [Public audit export](../../../developer-guide/en/aw/reference/cli.md#public-audit-export) for pagination and checkpointing.
