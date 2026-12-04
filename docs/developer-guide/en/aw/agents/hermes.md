# Hermes

[中文版](../../../zh/aw/agents/hermes.md)

## Prepare

The pinned 0.23.1 managed chat uses its internal Gateway to observe `compact.before` on an active
bound session after removing earlier handoffs from the selected window and
before summary generation. Empty selections stay silent. AW forwards the native
attempt ID. For a bound summary, AW reports `auto`, `idle`, `turn_start_threshold`,
`engine_preflight`, `pre_api`, `post_tool`, `overflow` and `gateway_hygiene` as
`automatic`. Manual attempts retain `manual`. Unrecognized triggers map to `unknown`.
The event includes the native `turn_id` while that turn is active. A manual
compression after the turn ends omits it. The observation cannot veto the
summary. This integration covers fixed launch policies. SDK attachment,
reloadable policies and compression paths that bypass summary dispatch remain
outside its scope.

The in-process baseline is commit `952c941e741e922a9be8fc403c8944c6e96318bb`.
Hermes `0.23.1` is pinned at commit `3b421578588243f920886e6fe79a6faa87ea026e`
in the native acceptance matrix. Its CLI chat turns run in the internal Gateway; AW binds that
Gateway's plugin to the launched session before submitting each turn. Both use
the same AW configuration. AW records the actual checkout revision and accepts
other revisions with the required native interfaces. Keep tracked files clean and
retain the checked installation and loader environment. Install the Python console
script with an absolute Python shebang; the entrypoint is local `chat`.
Build AW with the [tutorial](../integration.md), copy the [Hermes configuration](../../../../../src/aw/crates/aw-service/examples/aw.hermes.yaml), and set argv to the installation's absolute path.
Initialize the profile and model credentials with Hermes first.

## Install the plugin and launch

```bash
cd src/aw
target/debug/aw connect --config /absolute/aw.hermes.yaml --agent hermes \
  --native-profile /absolute/hermes-profile
target/debug/aw run --config /absolute/aw.hermes.yaml --agent hermes \
  --native-profile /absolute/hermes-profile
```

connect backs up configuration, installs the AW plugin and reports `backup` and `displaced` paths. Retain both files.
Use the same profile for launch. The CLI first reports `AW hermes CLI plugin ready`;
for Gateway-backed chat, wait for `AW hermes Gateway callbacks active` before
[validating native behavior](../validation.md).

## Deployment constraints

| Item | Requirement |
| --- | --- |
| Entrypoint | Python console script with local `chat --cli`, including the internal Gateway in `0.23.1`; standalone Gateway clients, TUI, ACP and session/profile/worktree switching remain outside this entrypoint |
| Paths | Working directory, profile, venv, checkout and AW paths must be UTF-8; profile and `.env` must be current-user-owned and protected from other writers |
| Git environment | Unset `GIT_DIR`, `GIT_COMMON_DIR`; use absolute HOME/XDG and Git configuration paths; filter and fsmonitor helpers are rejected |
| Native options | Safe mode and chat help flags are rejected before integration; use `hermes chat --help` directly |
| Tool arguments | An AW checked `replace_input` result is accepted; later native Hook or middleware changes are denied before dispatch, including calls inside `execute_code` |
| Budget | At most 55000 ms per event, within the native callback deadline |

Other native callbacks may still run after before denial; after can observe failed or blocked attempts.
Forced plugin reload during an AW-bound Gateway turn or in-process tool execution is rejected. A committed context compaction keeps the same AW binding for later tools in that turn. An empty policy still requires the plugin and runs zero AW tool steps.
The Gateway creates a binding when it claims an admitted turn and releases it when native execution returns, including automatic unknown settlement. A manually resolved unknown admission releases its binding at the next claim or retirement. On CLI exit, AW waits for queued, started and unknown admissions to settle and for the session to close before releasing its launch files and service instance. If a signal or drain failure prevents retirement, AW reports the retained instance and launch directory. Keep the AW service and Hermes Gateway available while resolving the admissions; the private `hermes-sessions.json` in that directory lists sessions requiring reconciliation. A forced process kill cannot complete the handshake.
For a managed `0.23.1` chat, use a dedicated profile and let the current `aw run` start its Gateway. If an earlier run left that profile's Gateway running, stop it after its sessions finish. A later managed CLI cannot authenticate tool callbacks from that earlier process. For a persistent Gateway, use [Hermes SDK attachment](../deployment/python-sdk.md#hermes-gateway-workers).
The CLI refuses to submit a turn if its Gateway cannot confirm the AW session binding.
The Gateway checks that its seven bridge callbacks for tools, compaction and session lifecycle are active in the native Hook registry
before confirming, including when the policy has zero tool steps.
On the pinned 0.23.1 revision, the SDK and strict `tool.after` routes check results before Hermes commits them to history. Managed policies that combine observation and replacement use the same boundary so both Providers see one result. A single best-effort replacement uses the native result transform. If a selected replacement fails, both `report` and `withhold_result` return `AW result withheld` to the model. The tool has already run and the model can continue. The application-owned API also supports [Hermes SDK attachment](../deployment/python-sdk.md#hermes-gateway-workers).

## Observe a Gateway conversation

Hermes 0.23.1 runs managed CLI conversations in its Gateway worker. The managed
CLI, dedicated native Gateway and SDK Gateway support three observation events.

| AW event | Hermes callback | When the observer runs |
| --- | --- | --- |
| `session.start` | `on_session_start` | The first protected session start, including a turn without tools. A model switch that rebuilds the prompt keeps the same session. |
| `turn.stop` | `on_session_end` | A turn finishes with a native turn ID and exit reason. |
| `session.end` | `on_session_finalize` | Hermes finalizes the conversation, for example after the last viewer closes it and pending turns settle. |

For a dedicated native Gateway, enable the desired lifecycle events at startup.
A workspace Scope reads the current policy for those events, including updated
observer steps. Finalization can happen after the turn Scope closes. The plugin
then opens a short-lived Scope in the recorded session workspace for the close
callback. A managed CLI waits for a pending session-end observer to finish before
retiring its launch binding. If the retirement deadline expires, AW retains the
binding and launch files for cleanup.

For an SDK Gateway, compile the `hermes-installed-native-hooks` descriptor.
Set `plugins.hook_callback_timeout: 0` when observing session start so the
first callback can wait for PID attachment. Supply a protected Hermes source
tree and a separate dependency environment for SDK source verification. With a
positive timeout, a resident `turn.stop` policy must fit the registered callback
window. Allow the attach wait plus 5 seconds for Task preparation, then the
configured event budget plus 5 seconds per observer. Each `tool.before` step
has its own native timeout and must leave 5 seconds for cleanup. AW rejects an oversized
update before activation. Restart the SDK worker after changing the native timeout.

## Single-use terminal approvals

A dedicated in-process Hermes 0.23.1 Gateway can present the local foreground
`terminal` call to its application. The frozen source revision is
`3b421578588243f920886e6fe79a6faa87ea026e`. Install the native hooks and the
Python SDK as described above, then compile the presenter profile.

```sh
aw config descriptor --config /absolute/aw.yaml --agent hermes \
  --profile hermes-gateway-approvals > /absolute/hermes-descriptor.json
```

Select `native:hermes:terminal` in the event or approval step's tool selectors.
For a native dangerous-command prompt, enable `permission.request` with
`steps: []` and use Hermes' built-in approval transport. For a separate policy
prompt, enable `tool.before` with a Provider step declaring `ask` and
`on_error: block`. Set `approval_timeout_ms` on each event. A finite Hermes
`plugins.hook_callback_timeout` must cover the before-event budget, one approval
window per asking step, and five seconds for callback settlement. For native requests,
Hermes `approvals.timeout` in seconds must cover the `permission.request` budget,
its approval window and five seconds for settlement. Admission checks both limits.

Install the presenter on the Gateway loop before publishing the application API.
The application's `confirm_terminal` displays the complete request and returns
`allow_once`, `reject_once` or `cancelled`. Use its cancellation event to close
a withdrawn prompt.

```python
from aw_sdk.hermes import listen

control = listen(runner, config_file="/absolute/aw.yaml",
                 descriptor_file="/absolute/hermes-descriptor.json",
                 on_approval_requested=confirm_terminal)
```

The presenter receives the model's original argument text in
`toolCall.rawInputJson`, the native tool-call ID, the effective absolute
directory and the reason. Display the raw text or decode it with
`json.loads(raw, parse_float=Decimal)`. The bridge checks that Hermes will
execute the displayed values. The integer `9007199254740993`, the decimal
`1000.5` and Unicode keys survive this check. Hermes parses
`1.0000000000000001` as `1.0`, so the bridge blocks that call before display
and execution. Duplicate keys and unverified working directories also block.

One native reply resolves one pending request ID. Rejection, cancellation,
expiry and native denial prevent execution. A second identical command needs
its own decision. Background and remote terminals are outside this profile.
Unattended `aw run` rejects a policy requiring `ask` at admission. Hermes
retains `post_permission: false` for terminal input replacement.

## Run a native Gateway with background attachment

For a dedicated Hermes 0.23.1 Gateway at the pinned revision above, install the
Hermes plugin with `aw connect` before deploying the Gateway. Use the same AW
configuration for the service and plugin. Keep the target's local `chat --cli`
argv for Adapter selection and configure the tool events. This entrypoint
requires `gateway.multiplex_profiles: false`, in-process tools and
`plugins.hook_callback_timeout` of at least 60 seconds or zero (unlimited).
When startup enables `session.start` or `turn.stop`, a positive timeout must also
cover `AW_HERMES_GATEWAY_WAIT_MS` in addition to those 60 seconds. For example,
the default 3-second attach wait requires at least 63 seconds. Hermes runs
session finalization synchronously.
The plugin uses the Gateway's launch profile. Each turn that calls tools
opens an AW Scope in the session's working directory and inherits the
Gateway's active policy. Idle updates apply to subsequent turns in every
workspace. This entrypoint rejects AW Skill checks during
admission. Use the local chat entrypoint for directory-based Skill checks.

Run both commands with the Gateway's operating user. Replace the sample
absolute paths with the actual deployment paths.

```bash
export HERMES_HOME=/srv/hermes/profile
export AW_HERMES_GATEWAY_CONFIG=/srv/hermes/aw.yaml
aw connect --config "$AW_HERMES_GATEWAY_CONFIG" --agent hermes --native-profile "$HERMES_HOME"
hermes gateway run
```

For `daemon.startup: external`, the supervisor can start the AW service and the
configured Provider backends after the Gateway HTTP readiness check succeeds.
The plugin starts native registration in the background after Hermes publishes
runtime readiness. The log message `AW Hermes attach ready` confirms the
registration. Set `AW_HERMES_GATEWAY_TARGET` for a target other than `hermes`,
or `AW_HERMES_GATEWAY_BINARY` for an absolute AW executable other than
`/usr/bin/aw`.

This mode supports tool events and admits model requests without an
`input.submit` hook. The first tool of a turn waits up to
`AW_HERMES_GATEWAY_WAIT_MS` (default 3000 ms) for attachment and workspace admission. A timeout
blocks tools in that turn. Set `on_error: block` on required `tool.before`
steps to block on Provider errors, including an unavailable security backend.
Restart the Gateway to retry a failed registration or to bind to a restarted
AW service. Normal Gateway shutdown releases the binding after tool work drains. To return to native operation, stop the Gateway and remove
`AW_HERMES_GATEWAY_CONFIG` from its launch environment.

## Upgrade and cleanup

For plugin mismatch, stop Hermes and configuration writers, move `<profile>/plugins/aw-native-hooks` outside plugins as a backup, then run connect again.
To roll back, inspect `backup` and `displaced`, restore selected configuration and retain intentional later edits. AW has no Hermes plugin uninstall command.
Stop AW after exiting Hermes. Inspect reported paths on publication or cleanup failure; preserve unknown files.
See the [Hermes contract](../../../../../src/aw/docs/design/en/adapters/hermes-adapter.md) for probes, atomic publication and conflicts.

## Skill trust

Enable `check_skill` on `tool.before` with selector `native:hermes:skill_view`,
using the [shared security Provider](../providers/sec-core.md#validate-skills-before-loading).
AW resolves the native registry and local directory selection, checks the canonical
Skill directory, then supplies the checked manifest to native rendering. Native
disabled, platform and quarantine decisions remain effective.

This supports the main `SKILL.md` of directory-based `skill_view` calls. Plugin-qualified
sources, legacy flat files and `file_path` references return resolution errors;
`on_error: block` denies their loading. Slash commands, preload, direct file reads
and inline Skill commands need their own policy boundaries.

## Check user submissions

Use the [submission configuration](../../../../../src/aw/crates/aw-service/examples/aw.hermes-submission.yaml), set the Hermes, sec-core Provider, CLI and socket paths, then install the plugin with the same profile. It runs `scan_prompt` and `scan_user_input` before the quiet single-query CLI constructs its Agent:

```bash
aw run --config /absolute/aw.hermes-submission.yaml --agent hermes \
  --native-profile /absolute/hermes-profile -- --query 'Summarize the current task.'
```

The configured argv includes `chat --oneshot --quiet`. `--query-file /absolute/prompt.txt` can replace `--query`. A policy denial exits the CLI with code 2 and zero model calls; the checked text never enters the native conversation. Callback faults follow `on_error`, and pending scanners are closed before dispatch or rejection. Inputs must be nonblank UTF-8 text and fit within 256 KiB of encoded callback data.

Enabling `input.submit` requires a quiet query and rejects interactive chat or `--image`. This boundary checks the text after native query-file parsing and before image routing; later native context or Skill expansion retains its separate contract. Native API request plugins remain responsible for their own rewrites. Without submission steps, the existing native chat options remain available. Python factories, gateway sessions and interactive `/steer` are outside this CLI entrypoint.

## Prepare native startup and update policy

After connecting the plugin, install the startup module in the explicitly
selected, dedicated Hermes virtual environment. The example uses Python 3.14;
select the existing `site-packages` path for that environment. AW creates three
new files and refuses to replace existing startup assets.

```bash
aw instance setup --config /absolute/aw.yaml --agent hermes \
  --directory /absolute/hermes-venv/lib/python3.14/site-packages \
  --native-profile /absolute/hermes-profile > hermes-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("hermes-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
/absolute/hermes-venv/bin/hermes chat --cli
```

Use the same native arguments in the configured target. Argument mismatches
abort before native dispatch. Restart once after preparation. The startup module retains native main and reuses AW's registration,
argument-integrity and completion guards in that process. Version and management
commands remain native. Preparation failure prevents chat dispatch.

```bash
aw update --config /absolute/aw.yaml --agent hermes
```

Updates activate between confirmed completed chat turns. The native request
includes model work, tool execution and callback cleanup. Cancellation returning
no reply, exceptions or unfinished callbacks retain the busy gate; restart the
process after resolving the failure. Budgets for this update path are at most
55,000 ms. Before preparation, set the native `plugins.hook_callback_timeout`
to at least 60 seconds (or explicitly unlimited) so the full event budget and
callback cleanup can complete. AW validates this prerequisite without changing
the native configuration.

Tool observation, denial and result replacement use stable routes. Quiet
single-query text mode also reserves admission before `input.submit` and keeps
that admission through the chat turn; interactive targets reject submission
policy additions. `check_skill` can be enabled or removed between turns; it
uses the same directory resolution, source-integrity checks and checked rendering
as the [Skill integration](#skill-trust). A turn with no Skill checker retains
the native loading behavior.

To remove native-start preparation, stop the dedicated environment's Hermes
processes, then remove exactly the three files listed by `setup`:
`aw-native-bootstrap.pth`, `aw_native_startup.py` and
`aw-native-bootstrap.json`. Keep other environment and plugin files. Plugin
rollback follows the existing [cleanup procedure](#upgrade-and-cleanup).
