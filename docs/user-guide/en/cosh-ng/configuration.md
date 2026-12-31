# cosh-ng configuration

[中文版](../../zh/cosh-ng/configuration.md)

Start with the defaults. Use `/auth`, `/mode`, and `/config language` for
interactive changes; edit TOML when settings must persist or be shared.

## Files and authority

| File | Read by | Scope |
|---|---|---|
| `/etc/copilot-shell/config.toml` | `cosh-core` and audit | Administrator defaults |
| `~/.copilot-shell/config.toml` | `cosh-core` and `cosh-shell` | User settings |
| `<workspace>/.copilot-shell/config.toml` | `cosh-core` | Project runtime preferences |

Core layers files in system → user → project order. Project config may set
Agent, Skill, session, `active_model`, and output-language preferences, but
`active_provider`, provider definitions, MCP servers, Hook definitions,
`agent.approval_mode`, `agent.allowed_tools`, and project audit settings are
ignored. `cosh-shell` reads the user file, not the system or project file.

For interactive Shell saves such as `/config language`, the configuration file
or its symlink target must be owned by the account running Cosh as a regular
user. Group write permission alone is insufficient. Cosh needs access to the
configuration locks and permission to replace the file in its target directory.

Interactive provider changes retain unrelated configuration sections and their
comments. Cosh supports ordinary, quoted and whitespace-separated `[ai]` table
headers. If the AI settings are written as top-level dotted keys or an inline
`ai` table, a provider change may be refused to avoid rewriting the file. Move
those settings into regular `[ai]` and `[ai.providers.<name>]` tables, then
retry. An invalid or unsupported document is left unchanged.

If the user configuration points to a shared or administrator-owned file,
ask the administrator for the settings intended for your account. Save them in
a private copy with mode `0600` that your account owns. Place that copy at
`~/.copilot-shell/config.toml` in a directory writable by your account. If the
path was a symlink, replace the link itself with your copy and keep the shared
file in place. Run `/config language` again to save your preference.

ECS automatic access (`aliyun` with `auth_source = "ecs_identity"`) always uses
the fixed model `auto`. Neither `active_model` nor provider `model` settings can
change it, and project models are never saved by selecting this access method.
Use `/auth` to configure another provider when you want to choose a model;
automatic ECS access does not require `/auth` first.

On non-ECS hosts without a configured provider, your first question offers
Alibaba Cloud login in the default browser or configuration of another model.
The menu does not open a browser by itself. Browser login is enabled in Linux
and macOS builds with `cosh-core/oauth-pre`, bound to preproduction and its
Native application. Default builds keep the login task unavailable; configuring another model
can continue the original question. Use a matching Core and Shell for the menu.
The unused preview `--oauth-login` entry is removed; login is managed by Shell.
Remote SSH browser login is not supported.
`/auth` also offers "Alibaba Cloud account login (browser)" and starts the same
task directly, without another browser-choice page. An unavailable login stays
on provider management without starting authorization. When the
login capability is available, Cosh uses the account authorized in the selected
browser. First login, relogin and account changes do not show a separate Cosh
account-confirmation page. The verified owning main account remains bound to
the login; Cosh does not request a RAM user ID. Normal STS renewal runs in the
background without opening a browser; an explicit relogin starts browser
authorization again. Cosh then uses short-lived STS to reach the existing SysOM
models and agents. A callback alone does not prove a successful exchange or
model access. Cosh uses the standard `xdg-open` or `open` command; temporary
authorization URLs may enter browser-opener arguments, but code, verifier,
refresh tokens and STS never do. No native account window, browser enumeration
or clipboard helper is used. Linux automatic opening requires a graphical
session; SSH forwarding is not supported. The refresh token lives in an isolated
namespace of the OS secure store; STS stays in memory only. Switching accounts
or re-logging in starts a new session generation, so old history is never sent
to the new identity; logout invalidates locally first, then attempts remote
revoke. When the account is not activated or the service-linked role is missing,
the same reviewed activation guidance as ECS is shown, and the original login
can resume renewing after the fix. The selection is written to a dedicated local
state file that older versions ignore; `[ai]` and the original credential
sources stay unchanged. This preview does not enable production browser OAuth.

For `Sysom.Identity.SysomNotActivated`, opening the console alone does not
complete activation. A failed first exchange saves no new login; after service
activation or role authorization, select Alibaba Cloud account login in `/auth`
and press `Enter` to start a new authorization attempt. In the first-question
flow, Cosh retains the unsent question. Browser waiting has no Continue action;
a failed attempt must use a new challenge. First-use browser selection remains
unavailable in default builds. Cancelling does not send the question or replay
the failed attempt. A failed renewal keeps the existing login so renewal can
continue after the issue is resolved.

`Sysom.EntitlementUnavailable` means the service could not confirm account
eligibility. It preserves the login and requires a deliberate later retry,
not another OAuth authorization. HTTP 200 or an empty stream is not a successful
model answer; Cosh reports the business error rather than silently ending.

Unreadable OAuth state is an explicit error, not permission to fall back to
environment access keys. Resumed history and compaction retain their original
authentication generation; changing login cannot rebind that history to the new
account. OAuth history also carries a non-secret local domain binding for the
environment, application, configuration directory and login slot. A matching
numeric generation alone does not permit restoration across those domains.
Older OAuth history without that binding remains on disk but starts a new
session; legacy non-OAuth history keeps its existing behavior.
Cancelling while secure storage is waiting prevents the pending login
from replacing the existing one before its commit starts.

## Minimal user configuration

```toml
[ai]
active_provider = "dashscope"
active_model = "qwen3.7-plus"
output_language = "en"

[ai.providers.dashscope]
type = "dashscope"
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
api_key = "${DASHSCOPE_API_KEY}"
model = "qwen3.7-plus"

[agent]
approval_mode = "recommend"
max_turns = 50
max_tool_calls_per_turn = 10

[skills]
custom_paths = ["~/team-skills"]

[session]
auto_persist = true
persist_dir = "~/.copilot-shell/cosh-core/sessions"

[logging]
level = "info"

[ui]
language = "auto"

[shell]
default = "auto"
integration = "enhanced"
login_identity = true
adapter_default = "cosh-core"
analysis_mode = "smart"
approval_mode = "auto"
status_symbols = false
```

Use environment expansion or `/auth` instead of writing a raw secret into
TOML. See [Providers](core/providers.md) for provider choices.

Use `skills.custom_paths` for preferred shared Skills or `skills.system_paths`
for additional installed collections at system priority. See
[Skills](core/skills.md#add-shared-directories) for directory examples.

## Approval and turn budgets

Core approval modes apply to direct integrations:

| Mode | ReadOnly | FileEdit | Shell, network, MCP, external |
|---|---|---|---|
| `trust` | Run | Run | Run |
| `auto` | Run | Run (asks on sensitive writes) | Ask |
| `recommend` | Run | Ask | Ask |

In `auto` mode, sensitive `FileEdit` calls still ask for approval (`write_file`
with sensitive content, and `save_memory` with `scope: "global"` or a
secret-bearing fact). Core and the shell use the same canonical names: `recommend`, `auto`, and
`trust`. Existing `balanced`, `suggest`, and `strict` values are read as
`recommend`; invalid configuration values also fall back to `recommend`.
`agent.max_turns` limits one Agent request (default `50`), while
`max_tool_calls_per_turn` defaults to `10`. A new prompt starts a fresh turn
budget.

## Sessions and compaction

```toml
[session]
auto_persist = true
persist_dir = "~/.copilot-shell/cosh-core/sessions"

[session.compaction]
enabled = true
auto = true
trigger_ratio = 0.70
emergency_ratio = 0.90
target_ratio = 0.30
preserve_recent_runs = 2
# auto_compact_token_limit = 89600
# model_context_window = 128000
# model_max_output_tokens = 8192
```

Keep `target_ratio <= trigger_ratio <= emergency_ratio`. Compaction changes
only the model-visible history; the persisted transcript remains complete. Set
`auto_persist = false` to disable resumability for the process.

## MCP and other optional sections

Define MCP clients only in system or user config. Each server uses one of
`command` (stdio) or `url` (Streamable HTTP); `allowed_tools` omitted means all,
while `[]` means none. Follow [Connect an MCP server](mcp.md) for examples,
OAuth, and lifecycle commands.

For shell recommendations and health checks, add only what you need:

```toml
[shell.recommendations]
enabled = true
bash_history = false

[health]
enabled = true
role = "web-server"
critical_mounts = ["/", "/var"]
expected_writable_mounts = ["/data"]
pressure_notices = false
network_capacity_notices = false
fs_event_notices = false
host_event_notices = false

[[health.services]]
name = "nginx"
expected = "active"
```

`integration` accepts `native` or `enhanced`. Enhanced is the default and starts
in Assisted mode, with marker-based Agent routing and command events.
At an empty prompt, `Shift+Tab` switches between Assisted and Shell-only;
Shell-only keeps command events and post-command insights but sends
ordinary input to bash or zsh. Native leaves input, Shell options, traps, and
startup files under bash or zsh ownership and provides no Cosh observation or
insights. The integration value is read when `cosh` starts, so changing it
requires a new session. Invalid values reject startup with a visible error.

`status_symbols` is `false` by default. Set it to `true` (or
`COSH_SHELL_STATUS_SYMBOLS=1` for one session) to show a `◇ ` (Assisted) or
`◌ ` (Shell-only) status line above each Enhanced prompt. Native sessions
never show status symbols. The value is read at startup, and invalid values
fall back to `false`.

`analysis_mode` accepts `smart`, `auto`, or `manual`; shell approval accepts
`recommend`, `auto`, or `trust`. `health.services.expected` accepts `active` or
`inactive`.

The `[health]` notice switches default to off. They only control whether the
matching notice appears in the login banner; fact collection in the diagnostic
detail (`cosh doctor`) is unaffected:

- `expected_writable_mounts` (default `[]`): mounts expected to be writable.
  Only a read-only deviation on these mounts raises a notice; ordinary
  read-only mounts stay in the diagnostic detail.
- `pressure_notices` (default `false`): when enabled, a tight current-cgroup
  memory quota combined with sustained same-group PSI stall raises a notice
  (J19), and sustained dual-window memory/IO/CPU PSI pressure on the host or
  current group raises notices (J20/J21/J22). When disabled, these facts
  remain visible in the diagnostic detail.
- `network_capacity_notices` (default `false`): when enabled, conntrack
  connection-tracking capacity near its limit raises a notice (J23); an
  ordinary 90% water level stays in the diagnostic detail.
- `fs_event_notices` (default `false`): gates filesystem-event notices
  (J24–J29: ext4 error/forced read-only, journal abort/flush, XFS shutdown,
  block I/O). These notices are part of the progressive rollout and stay off
  by default; filesystem-event promotion is additionally held pending
  device-lifecycle evidence, so enabling this switch alone does not authorize
  default exposure.
- `host_event_notices` (default `false`): gates kernel host-event notices
  (J30 hung task, J31 soft lockup). Off by default under the same progressive
  rollout; enabling it is a per-rule pilot decision, not a default-on change.
- `[health.checks]`: toggles individual collectors by check ID, for example
  `"filesystem.mounts" = true` enables volume statistics for all declared
  mounts (by default only the root mount is checked).
- `[health.maintenance]`: declares a maintenance/drill window. Set
  `enabled = true`, describe the `reason`, and optionally set
  `until_epoch_seconds` (Unix seconds; omitted means open-ended). During the
  window only the login-banner notice card is suppressed; fact collection
  and state recovery continue, and notices resume automatically after it.

File-handle water level (R07), pids task quota (R06), and kernel hardware
events/process segfaults/NIC timeouts (E08-E10) stay diagnostics-only in this
batch and raise no notice. The ext4/JBD2/XFS/block-I/O fault chains (E02-E05,
J24-J29) and recent complete hung-task/soft-lockup records (J30/J31) are
gated by `fs_event_notices` and `host_event_notices` respectively: both default
off, so they raise no notice until explicitly enabled, and filesystem-event
promotion is additionally held pending device-lifecycle evidence. All notices
keep the two-hour cooldown, silent recovery, and ten-minute recurrence gate,
and the 300ms login health budget is unchanged.

`login_identity` (default `true`) gives an interactive Enhanced login shell a
real login identity: the inner bash starts as a login shell (`shopt -q
login_shell` == yes) and reads `/etc/profile` and `~/.bash_profile` like `bash
-l`. Set `login_identity = false` to fall back to the previous non-login startup
(`--rcfile`). Bash 4 and newer use the login-identity path when the bounded
real-launch capability probe succeeds. Bash 3.2 (including the macOS system
Bash), probe failures, and parent environments that export function names POSIX
startup cannot import all fall back automatically. The fallback marker still
reads the login profile exactly once.

For an Enhanced Bash login, Cosh captures the final startup PATH once after the
login profile and the first user `PROMPT_COMMAND` hook, but before the first Cosh
prompt boundary. Only provider child processes inherit this value; Cosh does not
change its process-wide PATH. A missing, malformed, oversized, forged, or late
report leaves providers on the inherited PATH. Set `COSH_SHELL_BOOTSTRAP_PATH=0`
to disable both legacy PATH probes and this Bash startup PATH handoff. Zsh and
Bash non-login probe behavior is otherwise unchanged.

## Login upgrade notice

At login, `cosh-shell` checks for an available managed `cosh-ng` update in the
background and shows a notice when it finds one. The check is enabled by
default. Set `COSH_SHELL_UPGRADE_CHECK` to `off`, `0`, `false`, or `no`
(case-insensitive) to disable it for the next session. Set
`COSH_SHELL_UPGRADE_CHECK_CACHE` to override the cache file path; the default
is `~/.copilot-shell/cosh/upgrade-check.json`.

When `cosh-ng` was installed by `anolisa` in system scope with the default raw
backend, the notice appears only for root sessions. A regular user cannot run
the system-scope update check because it needs write access to
`/var/cache/anolisa`, so the notice stays hidden. To check manually, run
`sudo anolisa --install-mode system update cosh-ng --dry-run`. RPM-backend
installations are not affected.

## Logging

`[logging].level` sets the log filter for both `cosh-shell` and `cosh-core`
(default `info`). The resolution order is:

1. `COSH_LOG` environment variable
2. `RUST_LOG` environment variable
3. `[logging].level`

`[ui].log_level` is still accepted as a legacy alias for existing configs;
`[logging].level` wins when both are set. `[ui].debug = true` raises the
effective level to `debug` while the level is still the default `info`.

The value is a `tracing` `EnvFilter` expression, so per-module control works:
`COSH_LOG=cosh_core=debug` turns on cosh-core debug records only.

Logs are written to `~/.copilot-shell/logs/` as `cosh-shell.log.<date>` and
`cosh-core.log.<date>`. If the directory is not writable, records go to
stderr instead. Retention keeps today plus the previous two UTC dates within
a per-user budget of 20 MiB shared by both components; when the budget is
exhausted, the process stops writing log records (announced on stderr) until
older files are removed and the session restarts.

## Audit settings

Audit settings come from the system file when it has an `[audit]` table;
otherwise the user table is used. Project audit tables are ignored.

```toml
[audit]
mode = "best_effort"         # best_effort | required
retention_days = 30
max_disk_bytes = 1073741824
```

`retention_days` and `max_disk_bytes` must be greater than zero. The storage
root is `$XDG_STATE_HOME/cosh/audit` or `~/.local/state/cosh/audit`; set
`COSH_AUDIT_DIR` to an absolute path to override it.

## Telemetry opt-out

cosh-ng collects anonymous operational metrics to improve service quality.
This includes tool call counts, token usage, approval statistics, OS
type/architecture, and a persistent installation UUID for cross-session
correlation. **No user prompts, code content, or conversation content is
collected.**

Telemetry is enabled by default. To disable it for the current user, create
the per-user sentinel file:

```bash
mkdir -p ~/.copilot-shell
touch ~/.copilot-shell/telemetry_disabled
```

A system administrator can disable telemetry for all users on the machine by
creating the system-level sentinel file:

```bash
sudo mkdir -p /etc/anolisa
sudo touch /etc/anolisa/.telemetry_disabled
```

Either sentinel takes effect immediately for running processes; no restart is
required.

## Environment overrides

| Variables | Effect |
|---|---|
| `COSH_AI_PROVIDER`, `COSH_MODEL`, `COSH_OUTPUT_LANGUAGE` | Core provider, model, and response language |
| `COSH_APPROVAL_MODE`, `COSH_MAX_TURNS` | Core approval and per-request turn budget |
| `DASHSCOPE_API_KEY`, `OPENAI_API_KEY`, `OPENAI_BASE_URL` | OpenAI-compatible credentials and URL fallbacks |
| `ALIBABA_CLOUD_ACCESS_KEY_ID`, `ALIBABA_CLOUD_ACCESS_KEY_SECRET`, `ALIBABA_CLOUD_SECURITY_TOKEN` | Aliyun credential fallbacks |
| `COSH_SHELL_DEFAULT_SHELL`, `COSH_SHELL_ADAPTER`, `COSH_SHELL_ANALYSIS_MODE`, `COSH_SHELL_APPROVAL_MODE` | Interactive shell choices |
| `COSH_SHELL_INTEGRATION` | `native` or `enhanced` Shell integration for the next session |
| `COSH_SHELL_LOGIN_IDENTITY` | `on`/`off` real login identity for the next Enhanced login shell (default on) |
| `COSH_SHELL_BOOTSTRAP_PATH` | Set to `0` to disable startup PATH discovery and the Bash login PATH handoff |
| `COSH_SHELL_LANG`, `COSH_SHELL_AI` | Shell language and AI toggle |
| `COSH_SHELL_INPUT_WAIT_TIMEOUT_SECS` | Seconds an approved command can [wait for terminal input](shell/approval.md#configuration). Use `0` to disable automatic interruption. |
| `COSH_SHELL_UPGRADE_CHECK` | Login upgrade notice check; enabled by default, set `off`, `0`, `false`, or `no` to disable |
| `COSH_SHELL_UPGRADE_CHECK_CACHE` | Override the login upgrade notice cache path (default `~/.copilot-shell/cosh/upgrade-check.json`) |
| `COSH_RECOMMENDATIONS_BASH_HISTORY` | Opt in to Bash-history recommendations |
| `COSH_LOG`, `RUST_LOG` | Log filtering (`COSH_LOG` wins) |
| `COSH_AUDIT_DIR` | Audit storage root |
| `COSH_CORE_APPROVAL_TIMEOUT_SECS` | Core approval response timeout in seconds (1 to 2592000; invalid values warn and fall back) |
| `COSH_CORE_PATH` | `cosh-core` binary used by the built-in shell adapter |
| `COSH_CLAUDE_MAX_BUDGET_USD` | Spend cap passed to the `claude` adapter (default `1.00`) |
| `COSH_AGENT_START_TIMEOUT_SECS`, `COSH_AGENT_IDLE_TIMEOUT_SECS`, `COSH_AGENT_APPROVAL_WAIT_TIMEOUT_SECS`, `COSH_AGENT_HARD_TIMEOUT_SECS`, `COSH_AGENT_CANCEL_GRACE_MS` | Agent watchdog timeouts: 20 s start, 90 s idle, 600 s approval wait, 600 s hard, 2000 ms cancel grace; zero or unparsable values fall back to the defaults |
| `COSH_AGENT_STDERR_TAIL_BYTES` | Bytes of agent stderr kept for failure reports (default 4096) |
| `COSH_SHELL_EVIDENCE_IDLE_TIMEOUT_SECS` | Idle window before pending shell evidence is closed |
| `COSH_SHELL_HANDOFF_TIMEOUT_SECS` | Enhanced shell handoff timeout in seconds |
| `COSH_SHELL_DEBUG` | Shell debug flag; upgrades the log level to `debug` when it is still at the default |
| `COSH_SHELL_RAW_SHELL` | Shell binary used by `cosh --raw` |
| `COSH_SHELL_RENDER` | `plain` or `text` disables styled rendering |
| `COSH_SHELL_STARTUP_BANNER` | Show the startup banner (`1`/`true`/`yes`/`on`/`always`); anything else turns it off, defaulting to terminal detection |
| `COSH_SHELL_STARTUP_HOOKS` | Run startup hooks (`1`/`true`/`yes`/`on`/`builtin`/`built-in`); off by default |
| `COSH_SHELL_ANIMATION` | `always` or `never` for animated indicators |
| `COSH_SHELL_WIDTH` | Rendering width override (clamped to the supported range) |
| `COSH_SHELL_HEALTH_SCAN` | Health scan mode: `0`/`off`/`false`/`disabled` disables it, `fixture:<path>` loads a fixture, any other value runs a live scan (the startup scan is Linux-only) |
| `COSH_RECOMMENDATIONS_ENABLED` | `1`/`true`/`yes`/`on` turn recommendations on when the user has not opted out (a persisted opt-out wins, and the Bash-history source still requires `recommendations.enabled` in the configuration); `0`/`false`/`no`/`off` force them off unconditionally |
| `COSH_SLASH_VIA_SHELL` | Route exact slash submissions through Bash history; `0` keeps the built-in intercept path |
| `COSH_AUDIT_LOG` | Audit log file path override |
| `COSH_AUDIT_POLICY` | Audit policy TOML file override |
| `COSH_SYSOM_VPC_PROXY_HOST`, `COSH_SYSOM_PROBE_TIMEOUT_MS` | SysOM endpoint probing: VPC proxy host and probe timeout in milliseconds |
| `COSH_METADATA_HOST` | ECS metadata endpoint used for region detection (default `100.100.100.200:80`) |
| `COSH_SHELL_PROJECT_TRUST_STORE` | Project trust store path override |
| `COSH_SHELL_HOOK_FEEDBACK_STORE` | Hook feedback store path override |
| `COSH_SHELL_HEALTH_SUPPRESSION_STORE` | Health suppression store path override |
| `COSH_GATEWAY_EXECUTABLE` | Absolute path of the `cosh-gateway` binary used by `/task` |
| `COSH_CLI_BIN` | `cosh-cli` binary invoked by `/audit` |

Environment values take precedence when the relevant binary supports them.
Logs rotate daily under `~/.copilot-shell/logs/`; see [Logging](#logging) for
retention.

Test-oriented path overrides (`COSH_STATES_DIR`, `COSH_TELEMETRY_DISABLED_PATH`,
`COSH_INSTALLATION_ID_PATH`, `COSH_SLS_LOG_PATH`, `COSH_SLS_TRACK_URL`,
`COSH_METADATA_PROBE_TIMEOUT_SECS`) relocate state, telemetry, and metadata
probing for isolated test runs; normal installs never need them.
