# AgentSight Integrations

[中文版](../../zh/agentsight/integrations.md)

AgentSight observes Agents without being wired into them, and it shows data from the other ANOLISA
components when they happen to be installed. Nothing on this page is required to use AgentSight.

## AW execution audit

On Linux, run AgentSight under the effective user that owns the AW state and
use an absolute path to an installed AW executable. Set `AW_STATE` to the
private AW service state directory and `SIGHT_DATA` to the AgentSight data
directory. `SOURCE_ID` is the `source_id` in the AW audit export inventory.
In a terminal, start the importer as part of `serve`:

```bash
agentsight serve --db "$SIGHT_DATA/genai_events.db" \
  --aw-binary "$(command -v aw)" --aw-audit-state-dir "$AW_STATE"
```

In another terminal, use the same data directory and a UTC range covering the run:

```bash
agentsight aw-audit --storage-base "$SIGHT_DATA" --source-id "$SOURCE_ID" \
  --from 2026-01-01T00:00:00Z --to 2026-01-02T00:00:00Z
```

The JSON timeline contains public execution objects, native association when
available, and per-chain history gaps. `pending` counts chains without a
confirmed terminal checkpoint. Restarting `serve` resumes pending chains from
their persisted checkpoints. For a previously discovered source, `ingestion.state`
reports the current attempt and `ingestion.last_success_at_ms` records the last
successful check even when the source is unavailable. The importer works with
eBPF disabled. Stop `serve` to stop the importer, or omit both import flags
on restart.

## Supported Agents

Any process matched by a discovery rule is traced. The shipped rule set (36 rules) covers:

| Agent | Reported name |
|---|---|
| cosh (Copilot Shell) | `Cosh` |
| cosh-ng (`cosh-shell`, `cosh-core`, `cosh-cli`) | `CoshNG` |
| Claude Code | `Claude` |
| Codex CLI | `Codex` |
| Qwen Code | `QwenCode` |
| OpenClaw (gateway) | `OpenClaw` |
| Hermes | `Hermes` |
| AgentScope | `AgentScope` |
| Qoder CLI | `QoderCLI` |
| Runloop Node server | `Runloop` |

Anything else works too — add a rule, as described in
[Agent discovery rules](configuration.md#agent-discovery-rules). Integration details worth knowing:

- **Claude Agent SDK** trajectories use the Claude Code JSONL converter. Standard
  `~/.claude/projects` and inherited `CLAUDE_CONFIG_DIR` locations are automatic. If SDK options set
  the config only for the CLI subprocess, expose the same variable to AgentSight. For one `.claude`
  per tenant workspace, add the workspace parent to `features.trajectory_collection.scan_dirs`;
  bounded nested discovery labels those sessions as `claude-code` rather than Qoder.
- **OpenClaw** is observed through its `openclaw-gateway` daemon, not the client. If Token data is
  missing, check that the client actually reaches the gateway.
- **Codex CLI** statically links its TLS library. The embedded offset table includes the official
  Linux x86_64 musl builds of 0.147.0 and 0.162.1, validated for OpenSSL-based HTTPS Responses calls.
  Entries match the executable size and fingerprint, not just its version string. Updating
  `codex_offsets` in a deployed config alone has no effect: the table is compiled into AgentSight,
  so use a binary rebuilt with the new entries. Requests sent before the probe attaches may still
  be missed. Custom CA settings such as `CODEX_CA_CERTIFICATE` or `SSL_CERT_FILE` can select rustls;
  these OpenSSL offsets do not cover that transport or WebSocket TLS.
- **Cline** trajectories are collected automatically from each task's
  `api_conversation_history.json` under
  `~/.config/Code/User/globalStorage/saoudrizwan.claude-dev/tasks` on Linux or
  `~/Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev/tasks` on macOS.
  The task directory name becomes the session ID. Project names come from the basename of
  `cwdOnTaskInitialization` in `state/taskHistory.json`, matched by task `id` or `ulid`, and fall
  back to `(default)` when metadata is missing or invalid. The sibling `ui_messages.json` is merged
  for message timestamps, Token usage, and cost rather than collected as a separate session. The
  local session viewer reads the same task files. When overriding
  `features.trajectory_collection.scan_dirs`, include either the `saoudrizwan.claude-dev` directory
  or its `tasks` child.
- **Gemini CLI** trajectories are collected from the session files under
  `~/.gemini/tmp/<project>/chats/session-*.jsonl`, no configuration needed. Project names come from
  each project directory's `.project_root` marker. The collector replays the CLI's correction records
  (`$rewindTo`, `$patch`, `$set`) before converting, so a collected trajectory matches the
  conversation the CLI itself would resume; sub-agent transcripts nested under the parent session id
  are collected as sub-agent trajectories.
- **Qwen Code** trajectories come from `~/.qwen/projects/<project>/chats/*.jsonl` and the
  project's `subagents/<session>/agent-*.jsonl` files. On macOS, the default trace and
  the local viewer use the same root. A nonempty `QWEN_RUNTIME_DIR` takes precedence
  over `QWEN_HOME`. Both point to a directory containing `projects`. An explicit
  `scan_dirs` list replaces the default trace roots. To include Qwen Code, specify
  `.qwen`, `.qwen/projects`, or the directory selected by the override. The collector replays
  the active branch and uses the transcript's working directory for the project name. The local
  session viewer uses that same branch for previews.
- **Hermes** trajectories are also available without eBPF. The trajectory collector opens
  `$HERMES_HOME/state.db` read-only, converts active messages, reasoning, tool calls, tool results,
  and session Token totals to ATIF v1.7, and follows committed SQLite WAL updates. When `scan_dirs`
  is set, include either the Hermes home directory or the `state.db` path explicitly.
  Malformed session rows or messages are logged and skipped per session; healthy sessions continue.
  Unchanged sessions are checked using metadata only, without loading their stored ATIF content.
  Their per-session fingerprints are stored separately from trajectory payloads, so capacity eviction
  does not cause unchanged sessions to be reingested. New source messages still trigger collection.
  Payload and scan state are saved atomically; state expires with source-message age under the
  configured retention policy or when the source database disappears.

Hermes allows caller-defined session IDs. To keep multiple databases independent, the collector
uses a stable `hermes:<SHA256>` ID derived from the canonical database path and original session ID.
The database row and ATIF `session_id` agree. Use this collected ID for trajectory APIs; the original
ID is retained in `extra.hermes_session_id` for Hermes API and external correlation. Parent references
use the same namespace, with the original parent in `extra.hermes_parent_session_id`. These IDs are
not automatically joined to eBPF sessions that use the original ID. The database path itself is not
embedded in the exported ID or extra metadata.

Keep each source database mounted at a stable path across collector restarts. Path aliases pointing
to the same canonical location share one identity; moving a database to a different canonical path
or mounting a copy elsewhere creates a separate collected identity. Earlier preview builds stored
raw Hermes IDs: use a fresh output database when comparing previews, or expect old raw-ID rows to
coexist until retention cleanup. Source Hermes databases are never modified by this transition.

## Tokenless: Token savings

With [Tokenless](../tokenless/index.md) installed, AgentSight shows how many
Tokens compression actually saved — no configuration on either side:

- the Token Savings page compares actual consumption against the baseline, by optimization type;
- the `SAVED TOKENS` column appears next to each session on the Agent Observability page;
- the Trajectory Viewer shows original versus optimized Tokens for the loaded session;
- `agentsight summary` includes a savings line;
- `GET /api/token-savings` exposes the same numbers.

![Token Savings page](../../../images/agentsight/en/dashboard-token-savings.png)

The page reads Tokenless's own statistics database, so numbers appear only after Tokenless has
optimized something. A savings figure of 0 usually means Tokenless is installed but not active for
the Agent that produced those sessions.

Savings association also requires AgentSight to capture and parse the corresponding output tool-call
ID. Non-SSE HTTP/1.1 responses split across TLS reads are assembled using Content-Length or chunked
framing before usage and tool calls are extracted. Oversized responses are discarded with a collector
warning. Incomplete responses, including close-delimited responses without Content-Length or chunked
framing, cannot supply complete usage or tool-call IDs; Tokenless stats can therefore remain
unassociated. When SQLite storage is enabled, idle calls retain their request as pending evidence
for interruption detection and can still complete if the response resumes. Response buffering remains
bounded by the connection capacity and per-connection body limit.

## agent-sec-core: security observability and audit

When [agent-sec-core](../agent-sec-core/index.md) is installed, two more
Dashboard pages appear:

| Page | Content |
|---|---|
| Security Observability | Prompt-injection, PII, and code-scan verdicts per session and per run |
| System Audit | Audit events aggregated into cases you can review, and contain when the enforcer is present |

AgentSight detects the component by its daemon socket or its CLI binary, so the pages stay reachable
even while the daemon restarts.

One side effect worth knowing: agent-sec-core and Tokenless hooks run as short-lived helper
processes, and AgentSight records those too. They can dominate `agentsight audit` output — filter
them out with repeated `--exclude`:

```bash
sudo agentsight audit --last 1 --exclude agent-sec-cli --exclude observability_hook.py
```

## agentsight-enforcer: risk enforcement

Pre-operation `block` rules for exec without argv conditions, file open/write, and connect require
an active BPF LSM and the matching loaded hooks. Without that support, initial policies and runtime
policy updates are rejected with a missing-hook error. A full hook profile alone cannot enable
blocking on a kernel without BPF LSM; supported `notify` and `kill` rules remain available through
tracepoints.

`agentsight-enforcer` is the privileged daemon that can block risky Agent actions. It ships with the
package and is started by `agentsight-enforcer.service`. When its socket
(`/run/agentsight/enforcer.sock`) is missing, `serve` logs:

```
AgentSight enforcement unavailable: enforcer I/O failed: No such file or directory (os error 2)
```

Capture and analysis are unaffected; the Risk Enforcement page and
`/api/enforcement/*` endpoints are unavailable. On Linux 7.0.x, the packaged launcher intentionally
skips the enforcer even when its systemd unit is started separately. See
[Packaged install with systemd](deployment.md#packaged-install-with-systemd-recommended) for the
compatibility limit and [Source build](deployment.md#source-build) for source installation.

A dedicated `cgroup-only` worker accepts only `cgroup` commands. Check
`cgroup.get_capabilities` and the individual policy's `coverage_ready` result.
The regular `health`, PID binding and event subscription requests return
`unsupported_environment`. Use a PID profile if you need those interfaces.

ActPlane policy application supports both the host's initial PID namespace and a container's
default PID namespace. `hostPID: true` / `--pid=host` remains supported but is not required when
the enforcer and its target share a container PID namespace. Capture and analysis are unaffected
by policy-application errors.

Binding installation attempts to adopt pre-existing descendants in at most four passes, then checks coverage read-only.
The check retains observed PID/start-time identities, including live descendants reparented outside the tree.
Failed map writes preserve partial inactive state instead of deleting keys a concurrent fork may activate;
retries reuse identical state only, and conflicting state remains a visible coverage gap.
Generic file bindings return `Degraded` on missing coverage, map/procfs errors, or PID namespace mismatches.
The HTTP API redacts `message`; inspect enforcer daemon logs for PID/map/procfs details.
Credential policy application rejects partial coverage and removes the partial binding. Failed cleanup is
persisted as `Detaching` for a detach retry; rejected credential intent is not automatically reapplied.
Cleanup starts only after this intent is stored. If SQLite cannot store it, partial backend protection may
remain; restore database availability so reconciliation can retry. A storage error is not a cleanup acknowledgement.
A live child reparented to a subreaper retains its adopted protection. Builds containing the namespace-adoption
fix also adopt existing descendants from a verified container procfs view, translating each process to its
validated kernel identity for policy checks and updates. The native host path keeps direct PID keys.
Unverifiable live descendants still produce a coverage gap. When a process identity changes after an update,
the enforcer reports the gap rather than deleting a PID key that may now belong to another process.
Earlier builds, including 0.17.1, support container-local root binding but report existing-descendant coverage
as incomplete. A child that establishes a different filesystem mount after binding is not automatically
protected at the new objects: bind that inner process after its mounts are established.
Keep the tree quiescent during Apply: this is not atomic isolation. Treat `Degraded` as incomplete protection.
Quiesce or restart the tree before detaching and applying again; detach temporarily removes protection.

The daemon itself logs to the journal — engine startup, socket bind, policy apply outcomes
(including rollback detail when a kernel step fails), and poller errors:

```
$ sudo journalctl -u agentsight-enforcer
[INFO  agentsight_enforcer] agentsight-enforcer listening on /run/agentsight/enforcer.sock
```

The default level is `info`; add `Environment=RUST_LOG=debug` to the unit for verbose output.

System-level file deletion protection is not available out of the box with the default
profile. Even when `ready=true`, check `capabilities.file_delete_guard`; the default
`credential-exfiltration` profile does not provide it. See
[Enable system-level file deletion protection](deployment.md#enable-system-level-file-deletion-protection)
for prerequisites, the mutually exclusive capability, maintenance window, and re-apply steps.

For a same-container target, `root_pid` remains the namespace-local PID shown by procfs. The
enforcer independently resolves and validates the corresponding kernel identity instead of
translating or guessing a host PID from an `NSpid` chain. Apply fails closed when the local PID,
PID namespace, process start time, or procfs clock cannot be validated, including stale or reused
PIDs and inconsistent container-uptime clocks. With the `agent-file-guard` profile and active
BPF-LSM, the same initial-or-container PID namespace support applies to `file_delete_guard`.

Blocking also depends on the engine's hook budget: a `block` rule can only deny an operation when
the matching BPF LSM hook was reserved at engine start and BPF LSM is active on the kernel
(`bpf` listed in `/sys/kernel/security/lsm`). Plain-exec, file open/write, and connect rules with
missing support are rejected as described above. Rules without a dedicated block feature bit retain
degraded reporting: for example, when a `block recv` rule matches without an active
`enforce_socket_recvmsg` hook, the engine reports the match as a violation with `effect=block` and
`blocked=false`. Treat such degraded reports as a signal that the policy cannot actually deny;
check the engine profile (`ACTPLANE_HOOK_PROFILE` / `ACTPLANE_PINNED_PROFILE`) and the kernel's LSM
configuration.

Protocol v5 adds a versioned `file_protection_policy` payload, mutually exclusive with
`policy_dsl`. The mock backend still rejects structured policies. Existing DSL semantics are
retained, but v4 clients must upgrade with the enforcer because protocol v4 frames are rejected.

### Deny secret file reads

On the Risk Enforcement page select **Deny secret file reads**, then enter the Agent ID, root PID,
and absolute secret-file path. The template calls `POST /api/enforcement/file-read-bindings` with
the same `agent_id`, `root_pid`, and `path` fields as `POST /api/enforcement/file-bindings`, producing
a structured `exact_file` policy with `protections.read: true` and fixed `enforce` mode. The separate
route makes an older `agentsight serve` answer 404 instead of applying an open-only policy; the
existing file-binding route rejects `deny_read: true` with `file_read_route_required`. Omitting
`protections.read` in old policies means false.
Apply and detach retain Dashboard authentication: even loopback calls require a valid token or login session.

- Requires the `agent-file-guard` profile and BPF LSM; health must advertise
  `file_read_protection: true`. Older enforcers reject the new policy field instead of silently allowing access.
- Denies reads, reads through previously opened read-only descriptors, and file mappings for the bound process
  tree. Hard links and symlinks to the same protected file are denied too. `O_PATH` identity handles remain
  allowed. Unbound processes are unaffected; detaching restores read access.
- Existing private or shared file mappings reject activation; restart the affected processes. Previously
  read memory cannot be revoked. Keep file access and process-tree changes quiescent during Apply;
  atomic isolation for concurrent activation is not guaranteed.
- Protects the regular-file identity held at Apply. To cover a whole directory, use
  [directory-tree read denial](#deny-reads-below-a-directory-tree). Re-apply after external file
  replacement or secret rotation. Read protection does not imply write or delete protection; combine
  `ordinary_write` and `delete` independently when needed.
- This is not a complete sandbox: io_uring/AIO, process-memory access, and dynamic mounts are outside coverage.

### Deny reads below a directory tree

Use this when secrets live in a directory whose contents change, such as a mounted secret volume.
One binding covers existing files, deeper subdirectories, and files created, replaced, or moved in
after Apply, without re-applying.

Send the same request to `POST /api/enforcement/file-read-bindings` with `"kind": "directory_tree"`
and an absolute directory path. The binding carries a structured `directory_tree` target with only
`protections.read: true`:

```bash
curl -s -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"agent_id":"demo-agent","root_pid":<PID>,"path":"/run/asc-demo/secrets","kind":"directory_tree"}' \
  http://127.0.0.1:7396/api/enforcement/file-read-bindings
```

To add exclusions, or to combine read denial with `delete` or `ordinary_write`, submit the
structured target through `POST /api/enforcement/bindings`:

```json
{
  "path": "/run/asc-demo/secrets",
  "kind": "directory_tree",
  "protections": { "delete": false, "ordinary_write": false, "read": true },
  "exclusions": []
}
```

- Health must report `directory_tree_read_protection: true`: the `agent-file-guard` profile with
  the file read hooks and the hard-link hook. Older enforcers reject a directory-tree read target,
  and an older `agentsight serve` ignores `kind` and rejects the directory as not a regular file;
  neither applies a narrower policy silently. The file-binding route rejects `directory_tree` with
  `file_read_route_required`.
- The bound process tree cannot read, map, or read through previously opened descriptors any regular
  file reached through a path inside the tree, including bind-mount aliases of the tree and mounts
  below it. Directory listings, `stat`, and writes keep working. Unbound processes are unaffected,
  and detaching restores reads. Denials are recorded as `read`; the event reason names the protected
  tree root.
- Coverage follows the location of the opened file: a symlink inside the tree that points outside
  it is not protected, while a symlink from outside into the tree is. Exclusions work as they do for
  delete and write protection.
- A protected file that also has a hard link outside the tree could be read through that name, so
  Apply rejects a tree holding a regular file with more than one link; remove the extra links or
  exclude the entry. Apply also rejects trees with more than 100,000 entries to check.
- While bound, the process tree cannot hard-link protected files to a name outside the protected
  scope (recorded as `link`), move protected entries out of the tree or into an excluded subtree, or
  rename, replace, or exchange the tree root or its ancestor directories (recorded as `rename`). Hard
  links created later by unbound processes are not covered. If an unbound process replaces the tree
  root directory itself, re-apply the binding.
- Existing file mappings under the tree reject activation, as for exact files, including mappings
  made through a bind-mount alias or another path to the same file; data read into memory before
  activation cannot be revoked.
- If a file's position cannot be established within the 256-step ancestry budget, the read is
  allowed. Overlay filesystems that intersect the tree reject Apply. io_uring/AIO and process-memory
  access remain outside coverage.

### Structured file protection: phase-one boundaries

The `file_protection_policy` payload protects exact file entries or directory trees, including
future children, with per-target exact-entry and directory-subtree exclusions. `delete` and
`ordinary_write` are independent protections; `read` is described in the two read-denial
sections above. Check `/api/enforcement/health` for
`file_entry_delete_protection`, `directory_tree_delete_protection`, `ordinary_write_protection`,
`file_read_protection`, `directory_tree_read_protection`, and `static_mount_topology` before
applying the corresponding policy. The ActPlane backend
requires explicit `policy_mode: "enforce"` for structured policies; omitted mode, `audit`, and
`observe` are rejected before topology preparation or kernel changes. This restriction does not
change legacy DSL handling.

- Ordinary-write protection blocks `write` and `pwrite` through protected paths, including
  descriptors opened before activation. Reads and opening a writable descriptor remain allowed.
- Ancestry walks are bounded to 256 steps each, including mount transitions. If no protection
  can be established within that budget, classification is UNKNOWN: ordinary writes are allowed,
  while deletion and rename fail closed only when the active domain requests delete protection.
  Deep descendants can therefore be writable; an explicit file target or a nearby directory-tree
  root can still establish protection at the same depth.
- An otherwise unprotected hardlink outside the policy scope can still write the same inode and
  change the protected file's content. Protect that alias explicitly when needed. Removing the
  outside hardlink is allowed because it does not remove the protected directory entry.
- `truncate`, `ftruncate`, `O_TRUNC`, shared writable `mmap`/`mprotect`, and `fallocate` hole punching
  are outside this protection contract, even for protected files. io_uring/AIO and chmod/chown are
  also outside the phase-one coverage guarantee; `complete_content_protection` remains false.
- With builds containing the target-mount preflight fix, exact-file write preflight and activation
  reuse the same target identity; the enforcer does not need a second workload-volume mount.
  Existing writable descriptors and shared mappings for trees are checked by file identities
  in the target view, including bind aliases, while excluded subtrees remain writable.
  The preflight visits at most 100,000 entries and rejects Apply on unreadable or oversized trees;
  narrow the target or exclude large subtrees.
- Mount topology is fixed at apply time. Existing supported bind aliases/submounts are resolved,
  but later mount/bind/unmount changes and dynamic overlay changes are not supported.
- Preparation and pre-activation checks re-resolve path identities, but do not atomically lock
  pathnames through activation. Keep targets, exclusions, ancestors and the process root stable
  until Apply returns; concurrent rename/exchange or root changes during Apply are unsupported.

This is bounded operation protection, not a guarantee that protected content is immutable.

## cosh: ask in natural language

AgentSight ships a conversational Skill for cosh, so Token and audit questions can be asked in the
terminal instead of through the CLI:

- "How many Tokens did I use today?"
- "Show me today's LLM calls"
- "Were there any interruptions in the last hour?"

## Prometheus and Grafana

```bash
curl -s http://127.0.0.1:7396/metrics
```

`/metrics` is loopback-only by design. Scrape it with a node-local Prometheus agent (or a local
reverse proxy) using the counters `agentsight_token_input_total`, `agentsight_token_output_total`,
`agentsight_token_total_total`, and `agentsight_llm_requests_total`, all labelled by `agent`.

For richer panels, poll the JSON API instead — `/api/timeseries` for Token trends,
`/api/metrics/latency` for latency percentiles, `/api/interruptions/count` for open problems.

## Trajectories for offline analysis

`GET /api/export/atif/session/{id}` returns an ATIF v1.7 trajectory containing prompts, tool calls,
results, and Token totals. Use it to feed evaluation pipelines, attach a reproduction to a bug
report, or import the session into another AgentSight instance through the Trajectory Viewer.

## Related pages

- [Configuration](configuration.md) — add rules for your own Agent
- [Dashboard guide](dashboard.md#navigation-and-page-availability) — which pages appear when
- [Data and storage](data-and-storage.md#http-api) — API details

### Record statistics through the API

With `tokenless_api` configured, authenticated `POST /api/tokenless/refresh` accepts
`{"session_id":"source-session"}`, `{"tool_use_id":"captured-tool-id"}`, or `{}` to record one source page (100 records). Unfiltered replies include an optional
string `next_before_id`; pass `{"before_id":"42"}` to record the next page. This is an ordinary
query parameter, without a persisted checkpoint or restart-recovery guarantee. It records a
bounded query (at most 1,000 records / 8 MiB) atomically. An oversized query fails without
saving a partial result; narrow the filter. Refresh requires an AgentSight credential,
even from loopback. `GET /api/tokenless/records` lists saved metadata with optional
`start_ns`, `end_ns`, `session_id`, `tool_use_id`, and `limit` (1–100); the default window
is the last 24 hours. Network/query failures are explicit, and saved records remain readable.
Original fields are preserved. `agentsight_session_id` is populated only when a captured
tool-call ID uniquely matches a local session; missing or ambiguous associations remain null.

Saved lists also accept `before_cache_id` for descending local-ID pagination and return
`next_before_cache_id`. `GET /api/tokenless/records/{cache_id}?include_content=true` requests
full content; omitting the flag returns metadata. Configured API copies supply the existing
savings endpoints, excluding DryRun/unknown modes and avoiding duplicate local-database accounting.

The existing `GET /api/token-savings` and `GET /api/token-savings/session/{id}` refresh metadata
for their captured tool-call IDs before calculating results. No separate refresh request is needed
for these views. They require the existing AgentSight credential when an API is configured,
including loopback requests. The query deduplicates IDs and shares a 5-second, 1000-record/request,
8-MiB budget across source requests. A failed or oversized refresh returns an error without saving
a partial batch or presenting cached rows as current. Source records absent from this response are
excluded from current totals; saved records remain available through the records API. Without
`tokenless_api`, the existing local-database behavior is unchanged. If the shared configuration is
malformed JSON, `serve` continues with embedded defaults but disables the Tokenless API integration;
see [configuration recovery](configuration.md#verify-a-change).

Historical call IDs remain available for compounding calculations. Source lookup batches at most
128 IDs per request, so a long session with few matching records can complete without discarding
earlier savings. All batches and their pages share the same recording budget. Saved metadata
lists also require the existing AgentSight credential, including on loopback.

The API-backed savings path requires the batch POST endpoint; upgrade AgentSight and the
Tokenless query service together. Existing single-filter GET queries remain available.

## ws-ckpt workspace snapshots (Linux)

The [snapshot backend](data-and-storage.md#workspace-snapshot-api) combines existing
ATIF steps with a local ws-ckpt workspace. Explicit successful tool/Bash operations
identify the workspace; omitted arguments require an explicitly configured host
plugin binding. Snapshots of every origin are grouped by creation time, without
native session-ID matching or a new collection pipeline. AgentSight reads file
changes through `ws-ckpt diff --format json` in read-only mode. With restore
enabled, Sight displays the guarded CLI preview and rechecks its generation
and diff digest after the operator confirms that the workspace will have no
concurrent writes.
See
[configuration](configuration.md#workspace-snapshot-backend-linux) and
[Step snapshot controls](dashboard.md#workspace-snapshots-in-execution-steps).
