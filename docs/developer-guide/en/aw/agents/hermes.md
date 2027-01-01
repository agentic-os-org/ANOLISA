# Hermes

[中文版](../../../zh/aw/agents/hermes.md)

Use this guide to integrate Hermes (in-process baseline commit
`952c941e741e922a9be8fc403c8944c6e96318bb`; pinned `0.23.1` acceptance revision
`3b421578588243f920886e6fe79a6faa87ea026e`) with AW across managed CLI chat,
dedicated native Gateways, SDK Gateways, and single-use terminal approvals.

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed CLI chat | `aw connect` + `aw run --agent hermes --native-profile ...` | `tool.before` (`observe`/`block`/`replace_input`), `tool.after` (`observe`/`replace_result`/`withhold_result`), `compact.before`, `check_skill`, `input.submit` (quiet oneshot), `session.start`/`turn.stop`/`session.end` |
| Native startup + idle updates | `aw instance setup` + `aw update` | Keep `/absolute/hermes-venv/bin/hermes chat --cli`; update policy between completed turns |
| Dedicated native Gateway (background attach) | `aw connect` + `AW_HERMES_GATEWAY_CONFIG` + `hermes gateway run` | Background attach after Gateway readiness; idle updates across workspaces; tool + lifecycle events |
| Application-owned SDK Gateway | [Hermes SDK attachment](../deployment/python-sdk.md#hermes-gateway-workers) (`hermes-installed-native-hooks` or `hermes-gateway-approvals`) | Cooperative PID attach; optional single-use `terminal` approvals |

## Prepare

1. Build AW using the [integration tutorial](../integration.md).
2. Install Hermes as a Python console script with an absolute Python shebang,
   keep tracked files clean, and initialize its profile and model credentials
   with Hermes first.
3. Copy the
   [Hermes configuration](../../../../../src/aw/crates/aw-service/examples/aw.hermes.yaml)
   and set `argv` to the absolute path of your Hermes installation (`chat --cli`
   is the local entrypoint; on `0.23.1`, CLI chat runs turns in its internal
   Gateway).

### Context compaction (`compact.before`)

On pinned `0.23.1` managed chat with a fixed policy, the internal Gateway
observes `compact.before` after removing earlier handoffs from a nonempty
selected window and before summary generation (empty selections stay silent).

- AW forwards the native attempt ID and active `turn_id` (omitted for manual
  compaction after a turn ends).
- Triggers map as follows: `auto`, `idle`, `turn_start_threshold`,
  `engine_preflight`, `pre_api`, `post_tool`, `overflow`, and `gateway_hygiene`
  -> `automatic`; manual -> `manual`; unrecognized -> `unknown`.
- Observation cannot veto compaction. SDK attachment, reloadable policy, and
  paths bypassing summary dispatch are outside this scope.

## Install the plugin and launch

1. Install the AW plugin into your Hermes profile and launch chat using the
   exact same profile:

```bash
cd src/aw
target/debug/aw connect --config /absolute/aw.hermes.yaml --agent hermes \
  --native-profile /absolute/hermes-profile
target/debug/aw run --config /absolute/aw.hermes.yaml --agent hermes \
  --native-profile /absolute/hermes-profile
```

2. Retain the `backup` and `displaced` paths reported by `aw connect`.
3. Verify startup messages before running
   [native validation](../validation.md): wait for `AW hermes CLI plugin ready`
   and, for Gateway-backed `0.23.1` chat, `AW hermes Gateway callbacks active`.

## Deployment constraints

| Item | Requirement |
| --- | --- |
| Entrypoint | Python console script with local `chat --cli` (including `0.23.1` internal Gateway); standalone Gateway clients, TUI, ACP, and session/profile/worktree switching are excluded |
| Paths | Working directory, profile, venv, checkout, and AW paths must be UTF-8; profile and `.env` must be owned by the current user and not writable by others |
| Git environment | Unset `GIT_DIR` and `GIT_COMMON_DIR`; use absolute HOME/XDG and Git config paths; filter and fsmonitor helpers are rejected |
| Native options | Safe mode and chat help flags fail before integration; run `hermes chat --help` directly |
| Tool arguments | AW-checked `replace_input` is accepted; later native Hook or middleware rewrites are denied before dispatch (including inside `execute_code`) |
| Budget | At most `55,000 ms` per event, fitting within the native callback timeout |

Runtime and binding guarantees:

- **Dedicated profile for managed `0.23.1`**: Let `aw run` start its own
  Gateway on a dedicated profile. If an earlier Gateway is still running on that
  profile, stop it after its sessions finish; a new managed CLI cannot
  authenticate callbacks from an older Gateway (for a persistent Gateway, use
  [Hermes SDK attachment](../deployment/python-sdk.md#hermes-gateway-workers)).
- **Binding and seven-callback verification**: Before confirming a turn, the
  Gateway verifies all seven bridge callbacks (tools, compaction, and session
  lifecycle) are active in the native registry—even for an empty policy. Forced
  plugin reload during an active turn or tool call is rejected; committed
  compaction keeps the turn's AW binding. On CLI exit, AW waits for queued,
  started, and unknown admissions to settle before releasing launch files. If
  draining fails, AW preserves the launch directory and `hermes-sessions.json`
  for reconciliation (keep AW Service and Hermes Gateway running while
  reconciling; forced process kill cannot complete handshake).
- **Result replacement and withholding**: On pinned `0.23.1`, SDK and strict
  `tool.after` routes check results before Hermes commits them to history
  (combined observation + replacement policies share that boundary; single
  best-effort replacement uses the native transform). If a selected replacement
  fails, both `report` and `withhold_result` return `AW result withheld` to the
  model while the model can continue (executed tool side effects remain). Other
  native callbacks can still run after before-denial, and after can observe
  failed or blocked calls.

## Observe a Gateway conversation

Managed CLI, dedicated native Gateway, and SDK Gateway on Hermes `0.23.1`
support three lifecycle observation events:

| AW event | Hermes callback | When the observer runs |
| --- | --- | --- |
| `session.start` | `on_session_start` | First protected session start (including tool-free turns); prompt rebuilds on model switch keep the same session |
| `turn.stop` | `on_session_end` | Turn finishes with native turn ID and exit reason |
| `session.end` | `on_session_finalize` | Conversation finalizes (for example after last viewer closes and pending turns settle) |

- **Dedicated native Gateway**: Enable desired lifecycle events at startup. If
  finalization happens after the turn Scope closes, the plugin opens a
  short-lived Scope in the recorded workspace. Managed CLI waits for pending
  `session.end` observers before retiring its launch binding.
- **SDK Gateway (`hermes-installed-native-hooks`)**: Set
  `plugins.hook_callback_timeout: 0` when observing `session.start` so the first
  callback can wait for PID attachment. With a positive timeout, ensure
  `turn.stop` fits attach wait + 5 s Task prep + (event budget + 5 s) per
  observer, and each `tool.before` step fits its budget + 5 s cleanup (AW
  rejects oversized updates; restart the SDK worker after changing the native
  timeout).

## Single-use terminal approvals

A dedicated in-process Hermes `0.23.1` Gateway (frozen revision
`3b421578588243f920886e6fe79a6faa87ea026e`) can present local foreground
`terminal` calls to its host application. Background/remote terminals and
unattended `aw run` reject `ask` policies; `post_permission` stays `false`.

1. Install the native hooks and Python SDK as above. In `/absolute/aw.yaml`,
   scope `permission.request` (`steps: []`, using Hermes' built-in approval
   transport for native dangerous commands) and/or a `tool.before` `ask` step
   (`on_error: block`) to `native:hermes:terminal`, set `approval_timeout_ms`,
   verify Hermes timeouts, and validate `/absolute/aw.yaml`:
   - Finite `plugins.hook_callback_timeout` >= `tool.before` budget + approval
     window per asking step + 5 s settlement.
   - `approvals.timeout` (seconds) >= `permission.request` budget + approval
     window + 5 s settlement.

```sh
aw config validate --config /absolute/aw.yaml
```

2. After finalizing `/absolute/aw.yaml`, compile the read-only `0400` approval
   Descriptor:

```sh
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config /absolute/aw.yaml --agent hermes \
    --profile hermes-gateway-approvals > "$staged"
  install -m 0400 "$staged" /absolute/hermes-descriptor.json
)
```

3. Start the Gateway with that matched pair and install
   `on_approval_requested=confirm_terminal` on the Gateway loop before
   publishing the API:

```python
from aw_sdk.hermes import listen

control = listen(runner, config_file="/absolute/aw.yaml",
                 descriptor_file="/absolute/hermes-descriptor.json",
                 on_approval_requested=confirm_terminal)
```

Presenter rules: Display `toolCall.rawInputJson` (verbatim or parsed with
`json.loads(raw, parse_float=Decimal)`), call ID, effective directory, and
reason; return `allow_once`, `reject_once`, or `cancelled` and close the prompt
on cancellation. Each reply settles one request ID (a second identical command
requires its own decision). Integers like `9007199254740993`, decimals like
`1000.5`, and Unicode keys pass; lossy floats like `1.0000000000000001`,
duplicate keys, and unverified directories block before presentation and
execution.

## Run a native Gateway with background attachment

Prerequisites (dedicated Hermes `0.23.1` Gateway at pinned revision):

- Keep `chat --cli` in `aw.yaml` target `argv` for Adapter selection.
- Configure `gateway.multiplex_profiles: false`, in-process tools, and
  `plugins.hook_callback_timeout` >= `60` seconds (or `0` unlimited; if
  `session.start` or `turn.stop` is enabled, add `AW_HERMES_GATEWAY_WAIT_MS` on
  top of 60 s—for example `>= 63` s for the default 3 s wait).
- This mode rejects AW Skill checks at admission (use local `chat` for
  directory-based Skill checks).

1. Under the Gateway's operating user, install the plugin and start the Gateway:

```bash
export HERMES_HOME=/srv/hermes/profile
export AW_HERMES_GATEWAY_CONFIG=/srv/hermes/aw.yaml
aw connect --config "$AW_HERMES_GATEWAY_CONFIG" --agent hermes --native-profile "$HERMES_HOME"
hermes gateway run
```

2. If using `daemon.startup: external`, start AW Service and Provider backends
   after Gateway HTTP readiness.
3. Verify the log prints `AW Hermes attach ready`. Set
   `AW_HERMES_GATEWAY_TARGET` for a non-`hermes` target name, or
   `AW_HERMES_GATEWAY_BINARY` if `aw` is not `/usr/bin/aw`.

Runtime and teardown:

- Model requests run without `input.submit`. The first tool in a turn waits up
  to `AW_HERMES_GATEWAY_WAIT_MS` (default 3000 ms) for attach and workspace
  admission; timeout blocks tools in that turn. Idle updates apply to subsequent
  turns across all workspaces.
- Restart the Gateway to recover from a failed registration or restarted AW
  Service. Normal shutdown releases the binding after drain. To return to native
  operation, stop the Gateway and unset `AW_HERMES_GATEWAY_CONFIG`.

## Upgrade and cleanup

- **Plugin mismatch**: Stop Hermes and config writers, move
  `<profile>/plugins/aw-native-hooks` outside `plugins` as a backup, and rerun
  `aw connect`.
- **Rollback**: Inspect `backup` and `displaced`, restore chosen settings while
  keeping intentional later edits (AW has no Hermes uninstall command). Stop AW
  only after exiting Hermes. See the
  [Hermes contract](../../../../../src/aw/docs/design/en/adapters/hermes-adapter.md).

## Skill trust

Enable `check_skill` on `tool.before` with selector `native:hermes:skill_view`
using the [sec-core Provider](../providers/sec-core.md#validate-skills-before-loading).
AW checks the canonical Skill directory's main `SKILL.md` and supplies the
checked manifest to native rendering (keeping native disabled, platform, and
quarantine rules). Plugin-qualified sources, legacy flat files, and `file_path`
references return resolution errors (`on_error: block` denies loading). Slash
commands, preloads, direct file reads, and inline Skill commands need separate
policies.

## Check user submissions

1. Copy the
   [submission configuration](../../../../../src/aw/crates/aw-service/examples/aw.hermes-submission.yaml),
   set Hermes, `sec-core` Provider, CLI, and socket paths, and install the
   plugin on the same profile.
2. Run a quiet single-query CLI request (`argv` includes `chat --oneshot --quiet`;
   `--query-file /absolute/prompt.txt` may replace `--query`):

```bash
aw run --config /absolute/aw.hermes-submission.yaml --agent hermes \
  --native-profile /absolute/hermes-profile -- --query 'Summarize the current task.'
```

A policy denial exits with code `2` and zero model calls. Inputs must be
nonblank UTF-8 within 256 KiB of encoded callback data. Interactive chat,
`--image`, Python factories, Gateway sessions, and `/steer` are outside this
submission entrypoint.

## Prepare native startup and update policy

Prerequisites: Run `aw connect` first, and set Hermes'
`plugins.hook_callback_timeout` >= `60` seconds (or `0`) so the `55,000 ms` max
event budget and cleanup can complete. Keep the exact native arguments in
`aw.yaml` (mismatches abort before dispatch).

1. Install the three startup assets into your dedicated Hermes venv's
   `site-packages` (replace `python3.14` with your environment's version; AW
   refuses to overwrite existing startup assets), export `AW_INSTANCE_BOOTSTRAP`,
   and launch Hermes:

```bash
aw instance setup --config /absolute/aw.yaml --agent hermes \
  --directory /absolute/hermes-venv/lib/python3.14/site-packages \
  --native-profile /absolute/hermes-profile > hermes-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("hermes-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
/absolute/hermes-venv/bin/hermes chat --cli
```

2. Update policy while idle between confirmed completed turns (supports tool
   routes, quiet single-query `input.submit`, and adding/removing `check_skill`;
   interactive targets reject adding `input.submit`):

```bash
aw update --config /absolute/aw.yaml --agent hermes
```

   If cancellation, exceptions, or unfinished callbacks keep the update gate
   busy, fix the cause and restart the Hermes process.

3. To remove native-start preparation, stop Hermes in that venv and delete only
   the three files listed by `setup`: `aw-native-bootstrap.pth`,
   `aw_native_startup.py`, and `aw-native-bootstrap.json`. Plugin rollback
   follows [Upgrade and cleanup](#upgrade-and-cleanup).
