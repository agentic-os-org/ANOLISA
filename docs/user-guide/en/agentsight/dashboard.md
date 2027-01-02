# AgentSight Dashboard Guide

[中文版](../../zh/agentsight/dashboard.md)

The Dashboard is a web UI embedded in the `agentsight` binary. It reads the same SQLite databases
the tracer writes, so it needs no extra service. Default address: `http://127.0.0.1:7396`.

## Start it

```bash
# local only (default)
sudo agentsight serve

# reachable from other hosts
sudo agentsight serve --host 0.0.0.0 --port 7396
```

The packaged `agentsight.service` already runs `serve --host 0.0.0.0` alongside the tracer, so on a
normal install you only need to open the URL. Binding to `0.0.0.0` exposes the port on every
interface — restrict it in your firewall or cloud security group first.

## Authentication

Token authentication is on by default.

| Access path | What is required |
|---|---|
| `http://127.0.0.1:7396` (or `localhost`) from the same host | Read-only page requests normally skip authentication; API exceptions apply |
| `http://<host>:7396` from elsewhere | The Dashboard token, as `?token=<TOKEN>` in the URL, as `Authorization: Bearer <TOKEN>`, or typed into the login form |

Security observability reads under `/api/security/` require an enabled Dashboard credential, including on loopback. If Dashboard authentication is disabled, these requests return `401` and the Security Observability page cannot load its data. Enable authentication and sign in to use the page. Each endpoint accepts its own query filters and returns `400` for unsupported keys. The Dashboard query token is consumed locally.

Saved Tokenless record lists require the Dashboard credential even on loopback. This changes
metadata access control; the existing page, login flow and statistics calculation remain unchanged.

`GET /api/preferences?llm=true` also requires the Dashboard credential on loopback because it uses
the server-saved LLM credential. Rule-only preference queries, `/api/preferences/export`, and
`/api/preferences/turns` keep their existing access behavior.

Loopback access is only a location shortcut for local, non-browser callers and the dashboard's own
same-origin calls. A browser page loaded from a *different* origin inherits neither this shortcut
nor the auth-disabled pass-through: protected Linux API endpoints return `401` without a valid
credential, while the token-less local viewer returns `403 cross_origin_forbidden`. A page whose
`Origin` and `Host` merely match each other is not trusted either — the `Host` must name the
loopback endpoint itself, so a DNS-rebound domain or a reverse-proxy public name in front of a
loopback server does not inherit the loopback shortcut.

![Dashboard login screen](../../../images/agentsight/en/dashboard-login.png)

The token is generated on the first `serve` start (64 hex characters) and stored next to the
databases in `/var/log/sysak/.agentsight/.dashboard_token`. It is reused across restarts. Read it
with:

```bash
sudo agentsight dashboard --no-open
```

A successful login exchanges the token for an httpOnly session cookie, so you do not have to keep
the token in the URL.

An invalid-token message means the server rejected the token; check it with the command above.
A connection-error message can also mean the server or a reverse proxy returned an HTTP error.
Check that AgentSight is running and reachable, then retry the login.

To turn authentication off — only sensible on a trusted internal network, and only for direct
loopback use; with authentication disabled, browser calls that arrive through a reverse proxy or
under a non-loopback `Host` are rejected rather than served, so a token-less public binding no
longer exposes the data to visited web pages:

```json
{ "server": { "auth": { "enabled": false } } }
```

```bash
sudo systemctl reload agentsight.service
```

> `sudo agentsight dashboard --no-open` prints the complete token; the login screen links to that
> command.

## Navigation and page availability

The navigation bar only shows pages the host can actually serve. AgentSight probes for companion
components on every page load and reports the result through `GET /api/auth/status`:

| Page | Appears when |
|---|---|
| Agent Dashboard, Agent Observability, Sessions, Reuse Labels, Optimization, Skill Metrics, Trajectory Viewer, Settings | Always |
| Resource alerts | Linux and macOS servers advertise `resource_anomalies` |
| Token Savings | `tokenless` is installed, its statistics database exists, or a Tokenless API is configured |
| Security Observability, System Audit | `agent-sec-core` is installed (daemon or CLI) |
| Risk Enforcement | `agentsight-enforcer` is installed or its socket exists |

So a Dashboard that shows fewer entries than this guide is not broken — the matching component is
simply not installed.

A fresh visit to `http://<host>:7396/` lands on the Agent Dashboard (`#/health`). The bare root
renders no page of its own: it redirects to the first entry in navigation order whose capability is
advertised, so a host that does not report `agent_health` lands on Agent Observability instead.
Agent Observability is reachable at `#/observability`, whether or not it is the landing page.

Most pages share the same header: a start/end time range with `Last 1h / 6h / 24h / 7d` shortcuts,
an Agent filter, and a **Query** button. Pages that show cost or savings figures wait for you to
press **Query**; the observability pages load the last 24 hours immediately.

## Agent Dashboard

Live Agent health plus the interruption inbox: every unresolved event with its type, severity,
session, and conversation. **Resolve** closes an event, **Details** opens the captured evidence.
The latency panel switches between the last 24 hours, 7 days, and 30 days.

The **Prompt cache** panel below the Agent cards uses the same range. Each row is one Agent,
provider, and model with its token-weighted hit rate, the rate of the preceding window of the same
length, and a status; rows that need review open by default and list the causes of low hits with a
link to an example session. The figures and causes match
[`agentsight cache`](cli-reference.md#agentsight-cache).

![Agent Dashboard with the interruption inbox](../../../images/agentsight/en/dashboard-agent-health.png)

"No agents discovered" only means no Agent process is running right now; historical sessions stay
visible on the other pages.

## Agent Observability

The main analysis page: session count, input/output Tokens, interruption count by severity, Token
time series (total and per model), and the session table.

![Agent Observability page](../../../images/agentsight/en/dashboard-observability.png)

Click a session row to expand the conversations it contains. Each conversation row shows the user
query, its Tokens, an interruption badge, and a quality **Eval** action:

![Expanded session showing its conversations](../../../images/agentsight/en/dashboard-session-expanded.png)

The expanded Session also shows CPU and RSS memory curves for its associated Agent processes. Blue
background bands mark captured LLM calls, violet bands mark matched Tool Call intervals, and orange
bands mark idle time between observed activities. Values from multiple associated PIDs are summed.
The chart is process-level context, so a shared Agent process serving concurrent Sessions cannot be
split into exact per-Session resource consumption.

The `SAVED TOKENS` column is filled in when Tokenless is active for that session.

## Sessions

A session browser rather than a metrics page: filter by capture source (`eBPF capture` versus
`Log collection`), filter by Agent, or search sessions by meaning — the search uses the configured
optimization LLM to rank candidates by intent, e.g. "fix build error".

If the eBPF session query fails, successfully collected log sessions remain visible alongside
the error message. If log collection is unavailable, captured eBPF sessions remain visible.

![Sessions page with source filters and semantic search](../../../images/agentsight/en/dashboard-sessions.png)

**Analyze** sends the session to the Optimization page.

Opening a session captured by both sources retains its captured steps and Token metrics,
and includes its collected subagent trajectories in the ATIF viewer. A captured Codex UUID
can resolve children under one matching collected rollout parent; ambiguous rollout parents
are not combined. If collected children are unavailable, the captured session remains readable.

### Workspace snapshots in execution Steps

When a recorded ws-ckpt operation identifies a registered workspace, the ATIF viewer shows its
path beside **Interaction trajectory** and attaches workspace snapshots to Agent Steps by
timestamp. This includes snapshots created by other sessions or CLI users; a Step association
does not identify the snapshot's creator. Within each Step, snapshots appear oldest first;
equal creation times are ordered by snapshot ID. The server provides the association, and the viewer
checks that it describes the displayed trajectory. Local JSON imports and embedded child
trajectories do not inherit the root's snapshot buttons. Unresolved workspaces or unavailable
snapshot queries leave the existing trajectory view unchanged.
If a registered workspace is available and the snapshot API requires a token, the viewer
opens the Dashboard login form and returns to the same trajectory after sign-in.

If the server rejects a continuation cursor with HTTP 409, the viewer restarts the snapshot
list once from its first page.

Select **View snapshot / Roll back** to open the file change list, comparing the target snapshot
with the current workspace. Lists longer than 20 files show the total and page controls
in the dialog footer, alongside the rollback confirmation. M/A/D/R mark modified,
added, deleted and renamed files; rollback
reverses these changes. No line-by-line file contents are shown. **Confirm rollback** is enabled
only when the server allows restoration and you confirm that no other process will write
to the workspace during rollback. Restore resets the entire managed workspace to the target
snapshot, overwriting changes from other sessions. If the file list changes before confirmation,
refresh it and confirm again. When a rollback is rejected before execution, **View failed rollback**
reopens the original snapshot. **Cancel rollback** clears the failure. To retry that snapshot,
confirm that there are no other writes and select **Confirm rollback**. The server rechecks the
preview before executing.
If the result is uncertain, the dialog automatically checks the submitted operation.
**View pending rollback** in the page banner reopens the original snapshot and resumes checking.
**Close** retains it
on the page. **Cancel rollback** and **Confirm rollback** are unavailable while the
submitted operation's outcome is unknown. You can still view other snapshots and their
file changes. Reloading or leaving the viewer clears the pending operation
from the page. Setup and platform requirements: [ws-ckpt integration](integrations.md#ws-ckpt-workspace-snapshots-linux).

## Resource alerts

Open **Resource alerts** (`#/resources`) on Linux or macOS. Enable
[resource sampling and SQLite storage](data-and-storage.md#resource-anomalies) on the collector
to record new events. This page shows the latest 200 observations within the selected hour,
24 hours (default) or seven days. Search these results by Agent name or PID. Select a recently sampled process and open **Trend over the last four minutes** to see write rate and CPU before its first alert. Normal periods use minute averages.

Select a process, then choose an event from its history. The list shows the latest transition.
Details open at the most recent trigger when available. Switch between **Write rate** and **CPU**
to inspect the two minutes before and after the event. Gaps indicate missing samples. Older
records may have no trend. Use **Refresh** to load new samples.

Open the Dashboard (sign in on Linux) and choose **Diagnose hot files for 15 seconds** for a process with recent samples. Keep the process writing during capture. The result appears as a separate event. Manual and automatic captures share a 60-second cooldown per process generation. macOS shows writable file candidates and modification-time changes. Linux lists up to ten hot files by written bytes. Pending results
refresh every five seconds for up to a minute. Compare the path suffix, device and inode, then
check how often writes started on an empty file. The chart uses process storage accounting,
while the table counts successful logical writes during the probe. These values can differ.

![Example of a sustained write alert, the process write-rate trend and the files rewritten during capture](../../../images/agentsight/en/dashboard-resource-alerts.png)

## Reuse Labels

Reviews collected trajectories for later Agent reuse. Run deterministic triage first, then confirm or override `good`, `bad`, `useless`, or `unknown` labels individually or in batch. The rules never assign `bad`; that verdict requires a human decision or an LLM judgement with a cited trajectory step.

The optional model judge is available only after enabling `features.reuse_llm_judge` and configuring an optimization LLM. It runs billed requests and reports batch progress while it works. Choose **Stop after current** to finish the submitted request and skip the remaining rows. The current request may still be billed. The page is advertised through the always-present `reuse_labels` capability; if `reuse.db` is unavailable, it remains visible and explains that labels cannot be read.

## Token Savings

Compares actual Token consumption against the baseline Tokenless would have consumed, broken down by
optimization type, plus a savings ranking and concrete tips.

![Token Savings page](../../../images/agentsight/en/dashboard-token-savings.png)

Press **Query** after choosing a range; the page starts empty on purpose. Setup:
[Integrations](integrations.md#tokenless-token-savings).

With `tokenless_api` configured, **Query** refreshes statistics for captured tool-call IDs
before computing savings. The existing page and controls stay unchanged. Only uniquely associated
`active` records returned by the source query contribute; source failures display an error instead
of stale totals. The existing AgentSight login is required, including on loopback. Saved metadata
and explicitly requested content remain available through the [recording API](integrations.md#record-statistics-through-the-api).

Click the input tokens, output tokens, saved tokens or savings rate column heading
to sort highest first. Click it again for lowest first, then once more to restore
the query order. Saved tokens and savings rate use the displayed values including
compounding. Equal values retain the query order; your sort choice also applies
to the next query result. The arrow marks the current direction, and headings
work with the keyboard.

**Export CSV** downloads the displayed sessions from the last successful query as
`token-savings.csv`, in their displayed order. It includes session IDs, Agent names,
request counts and Token metrics; rates use fractions (for example, `0.4` means 40%).
The export omits tool content and uses UTF-8 with a BOM for spreadsheet compatibility.
Text beginning with a spreadsheet formula prefix is prefixed with an apostrophe.
Export is disabled while querying, after a query error, or when there are no sessions.

To compare a subset, check the box on each session row (or the box in the table header
to select or clear every session) and press **Export Selected (N)**. The download uses
the same columns, escaping, units and file lifecycle as the full export, keeps the
displayed row order, and reads only the already loaded results — it never issues another
request. Checking a box does not expand or collapse the row; the selection is keyed by
session ID, and it is cleared whenever a new successful query replaces the snapshot.
The button stays disabled while querying, after a query error, or while nothing is selected.

## Optimization

Runs LLM-assisted analysis over one session in six dimensions: `perf`, `perf-issues`, `cost`,
`cost-waste`, `accuracy`, and `summary`. Analyses need an LLM configured on the Settings page and
take roughly 10–60 seconds; results are stored, so the page also lists earlier runs.

![Optimization page](../../../images/agentsight/en/dashboard-optimization.png)

## Skill Metrics

Skill adoption computed on demand from GenAI events: analyzed calls, discovered Skills, load counts,
usage ratio, per-call distribution, and a weekly hotness ranking. The unit of counting is one LLM
call.

![Skill Metrics page](../../../images/agentsight/en/dashboard-skill-metrics.png)

## Security Observability and System Audit

Present when agent-sec-core is installed. Security Observability shows scan verdicts (prompt
injection, PII, code scanning) per session and run; System Audit aggregates audit events into cases
you can review and, with the enforcer present, contain.

![System Audit page](../../../images/agentsight/en/dashboard-system-audit.png)

## Secret-file read protection template

With enforcer installed, select **Deny secret file reads** under **Policy template** on the Risk Enforcement
page, enter the Agent ID, root PID, and absolute regular-file path, then submit. This policy always enforces;
no trusted network endpoint is needed. Read denials appear as `read` violations. Submission is disabled when
the backend does not advertise `file_read_protection` or is not ready. The credential exfiltration template
remains available. See [read-protection boundaries](integrations.md#deny-secret-file-reads) for file identity,
existing mappings, and secret rotation.

## Trajectory Viewer

Loads any session or conversation as an ATIF v1.7 trajectory: Agent metadata, step and Token totals,
Tokenless comparison, and the full interaction timeline — system preamble, each round, tool calls,
and results. **Download JSON** exports the trajectory; **Import JSON** replays one captured
elsewhere.

If the captured export returns a server error, the viewer opens the same session from the
collected logs when a valid copy is available. Otherwise it displays the original export error.

![Trajectory Viewer for one session](../../../images/agentsight/en/dashboard-session-trajectory.png)

This is the page to open when you need to know exactly what the Agent sent and received.

**Filter round content** searches the currently selected trajectory locally. It matches a
case-insensitive literal substring in messages, reasoning, tool names, arguments, and result content,
and shows the matching and total round counts. Use **Previous match** or **Next match** to cycle
through matching rounds. With focus in the filter field, press **Shift+Enter** or **Enter**
respectively. The count shows your position when a match is selected. Editing or clearing the
filter keeps the current round detail open. **Clear filter** restores the full list, and switching
trajectories or importing or loading a new document clears the filter. Searching sends no model
request and leaves **Download JSON** unchanged.

## Settings

The SQLite storage card consumes schema v2 from authenticated `GET /api/storage/status`. On Linux,
it includes every AgentSight-owned store plus the external Tokenless target, including the new reuse
and causal entries. Each card shows the effective retention and size policy, physical and logical usage,
cleanup state, and coverage (`full`, `partial`, or external). Trajectories, security audit, reuse,
causal, and enforcement are partial because maintenance intentionally protects bookkeeping,
active graphs, the newest cache entry, human decisions, or live control state.

The same card now shows `scheduled`, `worker_running`, the worker heartbeat, last attempt, last
successful attempt, `last_result`, consecutive failures, and the next run. These runtime fields describe
only the process serving the endpoint; an unscheduled trace-owned store does not prove that a separate
trace process is stopped. A `lock_busy` result means another process held that database's maintenance lock. Do not infer worker health from
`within_policy`: logical usage can be within the limit while a job is unscheduled, the worker is
stopped, or recent attempts failed. Logical usage excludes reusable freelist pages, so a large
physical file can also be healthy. The API never exposes filesystem paths.

This page also configures the LLM used by optimization and semantic search (provider, base URL,
model, API key, and the semantic-search ranking timeout). A timed-out ranking returns no results and
is recorded as a server warning. The key is masked when read back and stored in
`optimization_config.json` next to the databases.

## Language

The UI follows the browser language and offers a manual switch in the top-right corner; the choice
persists across reloads.

## Query the API instead

Everything on these pages comes from the HTTP API, and the route list is served by the API itself:

```bash
curl -s http://127.0.0.1:7396/api/docs | python3 -m json.tool | head -30

# remote access needs the token
curl -s -H "Authorization: Bearer $TOKEN" http://<host>:7396/api/sessions
```

See [Data and storage](data-and-storage.md#http-api) for the endpoint groups.

## Related pages

- [Interruption detection](interruption-detection.md) — what the badges mean
- [Configuration](configuration.md#dashboard-authentication) — authentication switch
- [Troubleshooting](troubleshooting.md) — 401, unreachable port, empty pages
