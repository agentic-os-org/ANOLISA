# Agent Memory (agent-memory)

[中文版](../../zh/agent-memory/index.md)

agent-memory is ANOLISA's file-form memory MCP server, providing AI agents with a persistent, searchable, sandboxed memory space. Agents read and write memory like a filesystem; the system injects relevant context into subsequent turns via BM25/vector hybrid retrieval and automatic capture/recall, reducing repeated communication and improving task continuity.

- **File-form memory**: read/write memory with filesystem semantics via MCP tools; namespace isolation and path sandboxing.
- **Hybrid semantic search**: BM25 + dense vector + RRF fusion with automatic fallback.
- **Auto capture & recall**: automatically extracts observations at conversation end (deduped) and injects relevant memory when building the next prompt.
- **Safe injection**: prompt-injection detection and escaping for memory content injected into LLM prompts.
- **Versioning & snapshots**: optional auto git commit + tar.gz snapshots for file-level and mount-level rollback.

Use Agent Memory when context must persist across sessions. Tokenless addresses
a different part of the workflow by compressing content that still needs to
enter the current context window.

---

## Requirements

- Linux on x86_64 or aarch64
- An Agent runtime that supports stdio MCP servers

---

## Installation

### Via anolisa CLI (recommended)

```bash
anolisa install agent-memory
```

Produces: `agent-memory` binary, default config, MCP service descriptor, systemd user template, tmpfiles rule, OpenClaw adapter bundle.

### RPM package (AnolisOS / RHEL)

```bash
sudo yum install agent-memory
```

| RPM | Contents |
|---|---|
| `agent-memory` | Compatibility aggregate: exact version/release dependencies on core and plugins |
| `agent-memory-core` | MCP server, default configuration, MCP descriptor, user unit, tmpfiles rule, license, and documentation |
| `agent-memory-plugins` | OpenClaw bundle, adapter manifest, and detection, registration, and removal scripts; requires matching core |

For stdio MCP clients alone, select `sudo yum install agent-memory-core`.
The user service remains opt-in; ordinary MCP clients spawn the server
directly. Add the plugins package for OpenClaw and register it separately as
the Agent user. Install or upgrade local RPMs as one matching version/release
set with `yum install /absolute/path/to/matching-rpms/*.rpm`.

RPM installs to system-level FHS paths:

| Purpose | Path |
|------|------|
| Service binary | `/usr/bin/agent-memory` |
| Default config | `/usr/share/anolisa/agent-memory/default.toml` |
| MCP service descriptor (auto-discovery) | `/usr/share/anolisa/mcp-servers/agent-memory.json` |
| systemd user template | `/usr/lib/systemd/user/anolisa-memory@.service` |
| tmpfiles rule (creates `/run/anolisa/{,sessions}`) | `/usr/lib/tmpfiles.d/anolisa-memory.conf` |
| OpenClaw adapter bundle | `/usr/share/anolisa/adapters/agent-memory/` |
| Docs | `/usr/share/doc/agent-memory/` |

For a stdio MCP client, leave `anolisa-memory@.service` disabled and use
the [client configuration](#integration) below. Starting the unit with
`systemctl --user` alone gives the server no client to send `initialize`.
The server exits. The template uses `Restart=no` because only the client
can open a new session. If you followed an older standalone enablement
hint, stop that instance with
`systemctl --user disable --now "anolisa-memory@$USER.service"`
before switching to the client.

Use the template only with a launcher that connects the client's requests
to the server's stdin and returns stdout to the client for the entire
session. For that setup, prepare the state directory as the user running
the unit before the first start:

```bash
mkdir -p -m 700 "$HOME/.anolisa"
```

Without this directory, systemd cannot apply the unit's writable path and may
fail with `status=226/NAMESPACE` before launching Agent Memory.

### Source build (developers)

```bash
git clone https://github.com/agentic-os-org/ANOLISA.git anolisa
cd anolisa/src/agent-memory

make build         # cargo build --release --locked
make install       # install to ~/.local
```

Run these commands as your normal user; the executable is installed to
`~/.local/bin/agent-memory`.

Only `INSTALL_PROFILE=system` installs the tmpfiles rule at
`$PREFIX/lib/tmpfiles.d/anolisa-memory.conf`. To change the directory, set
`TMPFILESDIR` to the same absolute path for installation and removal.
The user unit stores sessions in `%t/anolisa/sessions/%i` and can start
without the legacy `/run/anolisa` directory.

Source installs default to the `anolisa` namespace. Existing files from an
earlier source installation stay in the previous layout; use `make install AWPRJ=`
to keep managing that layout, or run `make uninstall AWPRJ=` with the original
path overrides before installing into the new default layout.

Build deps: Rust ≥ 1.85 (edition 2024; CI pins 1.89 to share the monorepo toolchain), cmake (libgit2 vendored), systemd-devel (journald audit fan-out).

### Cross-platform development

Runtime is Linux-only (depends on user_namespace, mount(2), cgroup v2, inotify, journald). On macOS / Windows use the remote flow:

```bash
make remote-build   # push the memory branch and ssh to a Linux host for cargo build
make remote-test    # same + adapter install test + cargo test --release + clippy
```

The targets drive a dedicated Linux checkout over SSH. Defaults live in the
component `Makefile` and can be overridden per invocation:

| Variable | Default | Meaning |
|----------|---------|---------|
| `REMOTE_REPO` | `shiloong` | Git remote name in your monorepo checkout |
| `REMOTE_BRANCH` | `memory` | Branch pushed and checked out on the host |
| `REMOTE_HOST` | `aos2` | SSH destination of the Linux host |
| `REMOTE_PATH` | `/root/anolisa` | Dedicated monorepo checkout on the host |

Prerequisites: a Git remote named `REMOTE_REPO` in your local monorepo
checkout, the `REMOTE_BRANCH` branch present locally, SSH access to
`REMOTE_HOST`, and that host holding a full monorepo checkout at
`REMOTE_PATH` that fetches from the same `REMOTE_REPO` remote.

Each target first pushes your local `REMOTE_BRANCH` to `REMOTE_REPO`
(`remote-push`), then connects over SSH: the host fetches
`REMOTE_REPO/REMOTE_BRANCH` and hard-resets `REMOTE_PATH` to it before running
the build, or for `remote-test`, the adapter install test,
`cargo test --release` and clippy with `-D warnings`. A dirty remote checkout
refuses the reset so that `remote-test` cannot wipe uncommitted debugging
work; set `REMOTE_FORCE=1` to override on a known-clean checkout. Because the
reset is hard, keep the host checkout dedicated to this flow and commit local
work before pushing.

On Linux, build and test locally instead: `make build` and `make test` in
`src/agent-memory` (see [Source build](#source-build-developers) above).

---

## Integration

### Claude Code / Cursor / Continue / any stdio MCP client

Add this entry to your MCP client configuration. Replace `alice` with
your user ID and set `command` to the installed binary's absolute path.
The example uses the RPM path. For a source install, use the command
printed by `make install`. With no arguments the binary defaults to `serve`.

```json
{
  "mcpServers": {
    "agent-memory": {
      "command": "/usr/bin/agent-memory",
      "args": [],
      "env": {
        "USER_ID": "alice",
        "MEMORY_PROFILE": "advanced"
      }
    }
  }
}
```

Connect from the client and verify that `tools/list` returns Agent Memory
tools after initialization. Disconnecting closes the server's stdin and
ends the session.

The descriptor lists tool names for auto-discovering clients. A source
installation for your user places it at
`${XDG_DATA_HOME:-$HOME/.local/share}/anolisa/agent-memory/mcp-servers/agent-memory.json`;
a system source installation uses
`/usr/local/share/anolisa/agent-memory/mcp-servers/agent-memory.json` by default.
RPM uses `/usr/share/anolisa/mcp-servers/agent-memory.json`.

### OpenClaw

For a source installation for your user, register the plugin with this
command instead of the RPM path shown below:

```bash
bash "${XDG_DATA_HOME:-$HOME/.local/share}/anolisa/adapters/agent-memory/openclaw/scripts/install.sh"
openclaw gateway restart
```

The bundled plugin forwards 4 memory-contract tools (`anolisa_memory_search`, `anolisa_memory_get`, `memory_observe`, `memory_get_context`) to agent-memory:

```bash
bash /usr/share/anolisa/adapters/agent-memory/openclaw/scripts/install.sh
openclaw gateway restart
```

Or via anolisa adapter management:

```bash
anolisa adapter enable agent-memory openclaw
anolisa adapter status agent-memory
```

**Prerequisite**: put the `openclaw` CLI on `$PATH`. For an RPM installation,
select `agent-memory-plugins`. The install script logs clearly and exits 0 if
the CLI is missing; rerun after installing OpenClaw. Removing only the
compatibility package leaves a separately retained plugins package and its
registration in place.

To remove the plugin through the standalone script:

```bash
bash /usr/share/anolisa/adapters/agent-memory/openclaw/scripts/uninstall.sh
```

The script calls `openclaw plugins uninstall memory-anolisa --force` and leaves
configuration routing and managed plugin-directory removal to the host. It does
not rewrite `openclaw.json` afterward, so it does not add overrides to `$include`
configurations or touch a different file when `OPENCLAW_CONFIG_PATH` is set.
A missing CLI now returns 1 before changing any files, including for plain JSON
configurations that older scripts cleaned manually. Restore the CLI and retry.
A CLI exit of 1 whose complete diagnostic is only
`Plugin not found: memory-anolisa` (ignoring surrounding whitespace and case)
means the plugin is already unregistered. Other CLI failures retain their status;
no extra cleanup is attempted. After host success or that exact missing-plugin
result, the script checks `${OPENCLAW_STATE_DIR}/extensions/memory-anolisa` and
`${OPENCLAW_STATE_DIR}/plugins/memory-anolisa`. A remaining path, including a
dangling symlink, is reported and returns 1. Inspect it before removing anything
manually; the script never deletes these paths itself. OpenClaw may already have
changed configuration before reporting a failure or leaving files behind. This
is not a rollback guarantee.

Success means the host accepted removal (or the plugin was already unregistered)
and both known paths are absent. It does not promise deletion of external source
bundles, linked directories or custom install locations. With OpenClaw 2026.5.7,
the shipped `install.sh` copies the bundle into the managed extensions directory;
uninstall removes that copy and retains the source bundle. On that host,
uninstalling the selected `memory-anolisa` slot resets it to `memory-core`, while
an existing `none` selection is preserved. Slot handling remains host-owned;
the wrapper does not enforce these values on other host versions.

`ANOLISA_DRY_RUN=1` previews the host command or the missing-CLI refusal and
returns 0 without modifying files. Removing `agent-memory-plugins` invokes the
script best-effort through its RPM `%preun`; failure does not abort package
removal. Run the script successfully before removing `agent-memory-plugins`
if the plugin is still registered in OpenClaw.

Running `anolisa adapter enable agent-memory openclaw` or the agent-memory OpenClaw `install.sh` accepts the plugin's declared capabilities. Both entry points pass `--accept-capabilities` only when `plugins install --help` advertises that exact option, so older hosts keep working. Set `AGENT_MEMORY_ACCEPT_CAPABILITIES=0` when running `install.sh` to withhold consent — gating hosts then reject the install until you grant it yourself, e.g. via an interactive `openclaw plugins install`.

Install-time environment variables (runtime `MEMORY_*` variables are listed separately under Environment variables):

| Variable | Default | Effect |
|---|---|---|
| `AGENT_MEMORY_ACCEPT_CAPABILITIES` | accept | `1`/`true`/`yes`/`on` grant consent when the host advertises the flag; `0`/`false`/`no`/`off` withhold it, so gating hosts reject the install; any other value aborts with an error (exit code 2) before install |
| `AGENT_MEMORY_SAFE_INSTALL` | unset | `1` declines `--dangerously-force-unsafe-install` on hosts that would still receive it; hosts advertising it as a deprecated no-op omit it either way |
| `OPENCLAW_BIN` | `openclaw` | openclaw CLI binary to invoke |
| `OPENCLAW_STATE_DIR` | `~/.openclaw` | state directory passed to every openclaw CLI invocation |
| `OPENCLAW_HOME` | `~/.openclaw` | default for `OPENCLAW_STATE_DIR` only; never passed to the CLI (unset for every call) |

The standalone `install.sh` negotiates the unsafe-install bypass the same way: it passes `--dangerously-force-unsafe-install` only while the installer advertises that option as effective. OpenClaw 2026.6.1 and earlier run an install-time safety scan that blocks `child_process` plugins non-interactively — this plugin spawns the agent-memory MCP server over stdio — so those hosts receive the bypass. OpenClaw 2026.6.5 and later dropped install-time dangerous-code blocking and list the option as a deprecated no-op, so they never receive it; there install-time safety is decided by the operator-owned `security.installPolicy`, which no script flag can override. `AGENT_MEMORY_SAFE_INSTALL=1` declines the bypass on hosts where it still has effect and changes nothing on current ones — the install log states which case applied. If the `plugins install --help` probe itself fails, the host cannot be classified: the script keeps the bypass so pre-2026.6.2 hosts still install, logs a WARNING, and `AGENT_MEMORY_SAFE_INSTALL=1` declines it there too.

When an install fails, the script reports only what it can verify. An unwritable `${OPENCLAW_STATE_DIR}/extensions` is named as the filesystem-permission failure that on its own would break the install — fix that directory, and do not touch the policy for it. Otherwise the `openclaw` output above the script's note is the evidence, and `security.installPolicy` appears only as a conditional to confirm there, never as an asserted cause: a host that advertises the bypass as a deprecated no-op says nothing about why an install failed.

The OpenClaw plugin exposes `anolisa_memory_search` and `anolisa_memory_get` for
ANOLISA memories. OpenClaw's `memory_search` and `memory_get` remain host tools;
the namespaced tools do not compete for those names. Both `install.sh` and
`anolisa adapter enable agent-memory openclaw` install the same plugin bundle.
The scripts no longer explicitly disable or re-enable `memory-core`. OpenClaw
still manages its memory slot and plugin loading according to its own configuration.

When upgrading, update prompts, skills, tool allowlists and direct callers that
used the plugin's old `memory_search` / `memory_get` names. There are no old-name
aliases; restart the gateway and start a new conversation so its tool list and
memory instructions use the new names. Internal MCP names and stored memories
are unchanged.

The plugin declares all four contract tools for the `coding` profile through
its manifest's `toolMetadata`. OpenClaw 2026.9.2 conversation tool resolution
honors this declaration, so both installation paths expose search, read,
observe, and context tools without modifying your tool policy. Explicit
allow/deny restrictions still apply.
`group:memory` expands only to OpenClaw's `memory_search` and `memory_get`; it
does not include the ANOLISA names.

Profile metadata support is not an installation requirement: older hosts can
use explicit tool grants. OpenClaw 2026.5.7 does not honor
`toolMetadata.profiles`; automatic profile contributions are
verified separately on 2026.9.2. For a host or tool surface that does not honor
this metadata, add `anolisa_memory_search`, `anolisa_memory_get`, `memory_observe`,
and `memory_get_context` to the effective `tools.alsoAllow`
(or the corresponding agent/provider policy). Merge these entries into your
existing list rather than replacing it. For example, when no list exists:

```json
{
  "tools": {
    "profile": "coding",
    "alsoAllow": [
      "anolisa_memory_search",
      "anolisa_memory_get",
      "memory_observe",
      "memory_get_context"
    ]
  }
}
```

Sandbox sessions have an additional policy: the default sandbox does not allow
memory tools, including the old names. If you intend to allow ANOLISA search/read
there, also add the two new names to `tools.sandbox.tools.alsoAllow` (or the
agent's sandbox policy). An existing sandbox `allow: ["group:memory"]` needs this
addition too. Add `memory_observe` and `memory_get_context` there only if those
capabilities are intended as well. Keep explicit deny rules and other
agent/provider restrictions;
`alsoAllow` does not override a deny. Installers do not grant these permissions.
Restart the gateway and start a new conversation after editing the policy.

If an earlier installer left
`${OPENCLAW_STATE_DIR}/.anolisa-memory-anolisa-disabled-memory-core`, the scripts
warn and retain it for manual recovery. Inspect `plugins.slots.memory` and
`plugins.entries.memory-core.enabled` first. To allow the bundled sidecar while
keeping your current slot, set `plugins.entries.memory-core.enabled` to `true`
with `openclaw config set`, then restart the gateway; host policy and version
still determine whether the sidecar loads. To select `memory-core` as the active
backend after removing this plugin, use `openclaw plugins enable memory-core`.
That command changes the memory slot, so do not use it if you want to keep
`memory-anolisa`, another backend, or `none`. Remove the marker only after you
have confirmed the desired state, including an intentional choice to keep
`memory-core` disabled. The new tools work without restoring it.

Plugin contract ↔ agent-memory MCP tool mapping:

| OpenClaw contract | agent-memory MCP tool |
|---|---|
| `anolisa_memory_search` | `memory_search` (BM25 default; `mode=vector\|hybrid` with embedding) |
| `anolisa_memory_get` | `mem_read` |
| `memory_observe` | `memory_observe` |
| `memory_get_context` | `memory_get_context` |

Plugin config (via OpenClaw UI or `openclaw.json` `plugins.entries["memory-anolisa"].config`):

| Key | Default | Purpose |
|---|---|---|
| `binaryPath` | auto-discovery: `$PATH` → `/usr/bin/agent-memory` → `/usr/local/bin/agent-memory` → `~/.local/bin/agent-memory` | absolute binary path |
| `userId` | env `USER_ID` → OS `uid` → env `$USER` | namespace `user_id`; same validation as Rust side |
| `profile` | `advanced` | profile gate, passed as `MEMORY_PROFILE` env; `basic` or `advanced` only — the plugin rejects `expert` at load (see Profiles below) |
| `maxReadBytes` | `1048576` (1 MiB) | `mem_read` cap, passed as `MEMORY_MAX_READ_BYTES` |
| `maxWriteBytes` | `16777216` (16 MiB) | `mem_write` cap, passed as `MEMORY_MAX_WRITE_BYTES` |
| `sessionId` | env `MEMORY_SESSION_ID` → new `ses_<random>` | namespace session; must be fixed |
| `sessionDir` | env `MEMORY_SESSION_DIR` → `/run/anolisa/sessions` | session scratch + log root |

The plugin passes a minimal env allowlist to the subprocess (`PATH`, `HOME`, `USER`, `USER_ID`, `LANG`/`LC_ALL`/`LC_CTYPE`, `TZ`, `TMPDIR`, `XDG_RUNTIME_DIR`, and all `MEMORY_`/`RUST_`-prefixed vars); other env does not leak. `USER_ID` matches exactly — `USER_IDX` is not allowed.

---

## MCP tool set (38 tools)

All tools are invoked via MCP `tools/call` with JSON object arguments. Errors return `CallToolResult { isError: true }` so clients can distinguish business errors from "successful but content contains 'failed'". Profile is enforced at both `tools/list` and `tools/call`.

### Tier A — file operations (11)

| Tool | Required | Optional | Returns |
|------|------|------|------|
| `mem_read` | `path` | — | UTF-8 file content |
| `mem_write` | `path`, `content` | `overwrite` | `wrote N bytes to <path>` |
| `mem_append` | `path`, `content` | — | `appended N bytes to <path>` |
| `mem_edit` | `path`, `old_str`, `new_str` | — | `edited <path>` (`old_str` must match exactly once) |
| `mem_list` | — | `dir`, `recursive`, `glob` | `{path, kind, size}` array, capped at 5000 entries (the log warns only if additional matching entries are omitted; exactly 5000 does not warn) |
| `mem_grep` | `pattern` | `dir`, `type`, `max`, `case_insensitive` | `{path, line, text}` array |
| `mem_diff` | `path1`, `path2` | — | unified diff |
| `mem_mkdir` | `path` | — | `created <path>` |
| `mem_remove` | `path` | `recursive` | `removed <path>` |
| `mem_promote` | `session_path`, `store_path` | — | copy session scratch file into a new persistent-store file |
| `mem_session_log` | — | — | current session JSONL |

`mem_grep` skips lines containing invalid UTF-8 and continues searching later
lines in the same file. Returned line numbers are 1-based positions in the
original file, including skipped lines.

`mem_write(overwrite=false)` and `mem_promote` refuse existing destinations. On a
write failure, they remove the incomplete file they created so the same request
can be retried; a cleanup failure is reported alongside the write error. This is
not atomic publication: concurrent readers can see a write in progress, and a
process crash can leave a partial file. Serialize external replacements of the
same destination against these operations.

`mem_edit` and `mem_write` with `overwrite=true` prepare a complete
replacement for an existing regular file before publishing it. A write failure
before publication leaves the original content intact. New files retain normal
exclusive-create behavior and their destination parent's default ACL and group.

Replacement requires readable/writable destination and metadata directories on
the same filesystem, Linux procfs, and enough free space for the complete new
content. Temporary files staged under `.anolisa/` stay outside ordinary
listings, searches, Git history and snapshots. See the mount-open sweep in
[Configuration](#configuration) for cleanup after an interruption.
File mode, POSIX access ACLs and `user.*`
attributes must be preserved; failures abort before replacement. Owner and group
are preserved when permitted; otherwise a warning records that writer ownership
or the staging group is retained. Changed ownership can change owner/group-based
access. Host-managed labels and integrity signatures
are not copied: the replacement uses host defaults, so custom SELinux/IMA/EVM
policies require host-specific validation. Set-ID bits and file capabilities are
not retained. Other hard links and already-open handles keep the old content.
An error saying the replacement was published but directory sync failed means
new content is already visible; read the file before retrying.

`mem_edit` requires exactly one occurrence of `old_str`, including overlapping occurrences. For example, `aba` occurs twice in `ababa`; the edit fails and leaves the file unchanged. Include more surrounding text to identify the intended occurrence.

### Tier B — structured retrieval (7)

For keyword search, pass ordinary text to `memory_search`, for example
`{"query":"config.toml","mode":"bm25"}`. Dotted filenames, domains, and version
numbers remain searchable terms. `AND`, `NOT`, and `OR` are literal words:
searching `NOT NULL` looks for that text. Separate search terms with spaces
instead of inserting `OR`. Multiple terms first require all terms to match; if none do, the existing fallback can return
partial matches. Short terms, including two-character CJK words, retain their
substring-search fallback.

| Tool | Required | Optional | Returns |
|------|------|------|------|
| `memory_search` | `query` | `top_k` (default 5), `mode` (bm25/vector/hybrid), `category` | `{path, score, snippet, suspicious}` array |
| `memory_observe` | `content` | `hint`, `type` | `observed at notes/observed/<ulid>.md` |
| `memory_capture` | `content` | `hint`, `type` | observation path, or `automatic capture skipped by consent` |
| `memory_get_context` | — | `max_tokens` (default 2048) | markdown preview of recently modified files; each entry has `suspicious` |
| `memory_sessions` | — | `limit` (default 10) | historical session list |
| `memory_timeline` | `session_id` | `limit` (default 50) | tool-call timeline for a specific session |
| `mem_index_refresh` | — | — | refresh the MEMORY.md directory index |

### Tier C — governance & versioning (7)

| Tool | Required | Optional | Returns |
|------|------|------|------|
| `mem_snapshot` | — | `name` | `{id, name, created_at, size, backend}` |
| `mem_snapshot_list` | — | — | array sorted by `created_at` |
| `mem_snapshot_restore` | `id` | — | `restored <id>` |
| `mem_log` | — | `limit` (default 20; `0` returns `[]`), `path` | `{hash, summary, author, time}` array (requires git) |
| `mem_revert` | `path` | — | `reverted <path> (from commit <hash>)` (requires git) |
| `mem_consolidate` | — | — | `consolidation complete: N facts written` |
| `mem_compact` | — | — | `compacted N files to cold storage` |

`mem_revert` restores only the requested file's working-tree content from HEAD. It leaves Git history and the index unchanged, including any staged changes to that file, and returns the source HEAD hash. A later manual commit without restaging can therefore commit the pre-restore index contents; stage the restored file explicitly if that is what you intend to commit. Other files remain available for separate undo operations. This applies with either value of `memory.git.auto_commit`; ordinary write tools retain their existing auto-commit behavior.

Snapshot restore preserves read-only directory modes. Disposable extraction
staging is cleaned after a failed attempt and before a retry. The previous live
tree remains recoverable with its original modes in a separate directory under
`.anolisa/trash/` for each successful restore, including repeated restores of the
same snapshot within one second. Existing recovery directories are never reused
or overwritten. If trash creation or a move fails, the remaining old data stays
in that attempt's `.anolisa/.<id>.rollback.<timestamp>[-<suffix>]/` directory;
warnings identify the retained paths. If a rollback directory cannot be reserved,
restore fails before moving live files. Older rollback leftovers remain in place
and do not block new restores. Restore does not automatically delete retained
trash or rollback data. Manual purging of read-only directories may require
restoring owner write permission first.

Restores and snapshot reclamation share a per-mount lock across `serve` processes.
If that lock is busy, restore fails before changing files with
`another snapshot restore or reclaim is in progress`; retry after the operation
finishes. Reclamation skips that mount-open sweep if it cannot acquire the lock.
The lock is released when its holder exits, but `.anolisa/.restore.lock` remains:
do not delete this file while any process is using the mount. Restart all `serve`
processes sharing the mount after upgrading, since older versions ignore the lock.
This coordination covers restores and reclamation; pause other file writers when
you need the restored tree to remain unchanged.

### Sovereignty & import/export (13)

| Tool | Required | Optional | Returns / notes |
|------|------|------|------|
| `memory_about` | `topic` | `limit` (default 10) | matching memory paths and snippets for a topic |
| `memory_auto_created` | — | `limit` (default 20) | JSON array of auto-extracted facts |
| `memory_consent` | — | `action` (query/allow/deny), `scope` (all/consolidation/capture) | grant/revoke memory operations |
| `memory_forget` | `topic` | `confirm` (default `false`=preview, `true`=delete) | delete memory entries about a topic |
| `mem_export` | — | `category`, `source` | export the store as an AMA JSON string (does not write a file) |
| `mem_import` | `json_data` | `strategy` (skip-existing/overwrite, default skip-existing), `dry_run` (default false) | import memory from an AMA JSON string |
| `memory_task_save` | `title` | `status`, `progress`, `next_steps`, `blockers`, `files_modified`, `decisions`, `context`, `id` | save/update a task; returns the task id (pass `id` to update an existing task) |
| `memory_task_list` | — | `status` (in-progress/blocked/done/cancelled) | JSON array of task summaries, newest update first across time zones, with missing or invalid timestamps last |
| `memory_task_resume` | `id` | — | resume task context (formatted for continuing in a new session) |
| `memory_task_close` | `id` | `reason` | close a task (mark done) |
| `memory_summary` | — | `recent_limit` (default 10) | memory store statistics overview JSON |
| `memory_session_context` | — | `limit` | session-start context injection |
| `mem_dream` | — | — | user profile synthesis JSON |

If you edit `tasks/<id>.md` outside Agent Memory, keep each `---` frontmatter
fence on its own line. The task tools and `mem_export` recognize task headers
with LF or CRLF line endings, with or without a UTF-8 BOM. Both preserve line
endings in the task body when reading it.

`memory_consent` with `{"action":"deny","scope":"capture"}` (or scope `all`)
stops automatic OpenClaw observations. The hook uses `memory_capture`, which reads
the persisted consent on each call, including changes made by another MCP client.
Missing settings retain the default allow policy; unreadable or malformed settings
report an error without writing. Allowed captures carry `source: auto-capture`
and appear in `memory_auto_created` and the automatic count in `memory_summary`.
Revocation applies to subsequent captures; it does not abort a capture that has
already passed its consent check. This opt-out governs the hook, not all writes:
`memory_observe` and `mem_write` remain ungated, including when an agent calls
them on its own initiative. A denied or failed attempt can be retried by a later
hook invocation; successful captures and overlapping identical calls remain
deduplicated.

The source field identifies automatic notes; audit entries and git commit labels
still use `memory_observe` to preserve existing versioning and consolidation
behavior. Consent is re-read on every gate rather than cached, so a change made
through another client takes effect on the next pass.

An absent `consent.toml` defaults to allow, and so does any key the file omits —
each field is `#[serde(default)]` and the default is `allow`. A file that exists
but cannot be interpreted at all — zero bytes, whitespace only, or TOML that does
not parse — denies automatic capture and consolidation, and `memory_consent query`
reports the error instead of a settings view. Touching an empty file is therefore
enough to stop automatic writes until an allow/deny repairs it. Every gate that
reads consent at run time — capture and consolidation alike — goes through the
same sandboxed read and denies when the file is unreadable or is a symlink, so a
revocation cannot be undone by pointing the path elsewhere. A repair of one scope
does not grant the other: a single-scope allow/deny on such a file leaves the
scope the caller did not name denied, matching what the gates were enforcing while
the file was unreadable. Consent updates publish by rename, so a reader sees either
the previous settings or the new ones, never a partial body. For a malformed
regular settings file,
repair it with an explicit `memory_consent` allow/deny operation. If the
settings path is a symlink, safe writes reject it too: inspect and remove the
link itself (not its target), then repeat the allow/deny operation to create
a regular settings file. The server does not remove symlinks automatically.

Upgrade the server and adapter together. The four tools exposed to the OpenClaw
agent remain unchanged; `memory_capture` is used by the hook. If the server lacks
this tool, the hook logs the failure and does not fall back to `memory_observe`.
Previously stored observations are not relabeled or deleted.

`memory_summary` counts the `concepts` and `files` frontmatter lists in
`top_concepts` and `top_files`. It accepts JSON string arrays and the block lists
written by `mem_import`, so these rankings survive an AMA export/import round trip.
For example, `concepts: ["parser, writer", "rust"]` contains two concepts, and
`files: ["src/a,b.rs"]` contains one file reference. Commas, quotes and backslashes
inside each single-line JSON string remain part of that entry.

`recent_memories`, `memory_auto_created` and `memory_sessions` sort entries
by the time represented by `created_at`, newest first. Date-times without an
offset are interpreted as UTC and can use `T` or a space between the date
and time. A date without a time means midnight UTC. Entries without a usable
timestamp come last.

For tied entries, all three tools sort the original timestamp text in
descending order. If the text also matches, `recent_memories` and
`memory_auto_created` sort by source path in ascending order.
`memory_sessions` sorts by session ID in ascending order, then by source
path in ascending order. It applies `limit` after sorting. All three tools
return the original `created_at` text.

Import replaces ASCII control characters, including newlines, with spaces
before storing frontmatter. Summary rankings reflect those normalized entries;
control characters are not preserved by an AMA import round trip.

After `mem_import`, use `memory_task_resume` to check the task before updating it.
A tab in one step becomes a space and the other steps remain visible. If an
older server omitted a list, upgrade before saving or closing the task. Lists
still present in the task file are readable without another import. If an
earlier update already removed them, recover the missing entries from an
intact archive or another copy.

Two leading Markdown `---` rules can enclose prose rather than metadata. If
the section contains text or repeated fields that the AMA metadata map would
discard, `mem_export` saves the whole note in `content` with an empty
`frontmatter` map. Recognized fields still participate in export filters.
This also applies to backups made by `overwrite`. If an older archive is
already missing text, export again from the original note or another intact copy.

A missing store root is an export error, not an empty archive. Scan and read failures include the affected mount-relative path and are audited best-effort; an unavailable store can also prevent audit persistence.

`mem_export` stops with an error naming the affected path if it cannot scan a directory or read a Markdown file as UTF-8. It does not return a partial AMA archive as a successful export. Check file permissions or encoding and retry. Category and source filters require reading metadata, so a read failure can also block a filtered export. Metadata directories and non-Markdown files remain excluded.

The `category` filter matches an explicit `category` in frontmatter or the category directory in `facts/<category>/...`. A folder such as `notes/lesson/` does not by itself tag its notes as `lesson`.

Rust API callers using `ExportFilter.include_tasks = false` exclude the `tasks/` subtree before traversal or reading, so unreadable task directories or files do not block the requested export. The MCP `mem_export` tool includes tasks and retains error reporting for them.

`mem_import` checks memory and task paths before an `overwrite` clears existing
Markdown files. Empty, non-Markdown, duplicate, absolute, traversal, reserved and
symlink paths skip the whole-store clear. Valid entries still import, including
replacing matching paths, while invalid entries appear in the error list.
`dry_run=true` performs validation without writing or creating a backup.
For a valid overwrite, an existing regular Markdown file that will be cleared
may become a directory, such as `notes/old.md` for `notes/old.md/new.md`.
The preview accounts for this conversion; symlink ancestors remain invalid.

Before clearing a valid archive's destination, `overwrite` saves an AMA backup
under `<mount>/.anolisa/import-backup-<ULID>.json`, readable only by its owner.
Export, write or sync failure aborts before clearing or importing. The result
includes a `Backup:` path after a successful backup and clear. To recover missing
memories, read that file on the host and pass its contents as `json_data` to
`mem_import` with `strategy="skip-existing"`; existing paths remain unchanged.
Backups remain until manually removed. This is not an automatic rollback:
later write failures can leave a partial import. Pause other writers during an
overwrite to keep the backup and imported state consistent.

### Error code semantics

| MCP code | Meaning |
|------------|------|
| `-32601` METHOD_NOT_FOUND | tool hidden by current profile |
| `-32602` INVALID_PARAMS | missing or wrong-type param |
| `-32603` INTERNAL_ERROR | server fault |
| `isError: true` | tool ran but returned a business error (path missing, sandbox rejection, size limit, etc.) |

---

## Core features

### File-form memory

Agents organize memory by path, matching the human filesystem model:

```
notes/day1.md
decisions/2026-05/db-pick.md
context/project-overview.md
```

Namespace layout:

```
~/.anolisa/memory/user-<uid>/        # mount root
├── README.md                        # auto-generated overview
├── notes/                           # free-form notes
├── decisions/                       # user-defined subdirs
└── .anolisa/                        # OS-managed, not writable by agents
    ├── manifest.toml                # namespace metadata
    ├── audit.log                    # JSONL tool-call audit
    ├── index.db                     # FTS5 SQLite
    ├── snapshots/                   # tar.gz archives + sidecar
    ├── trash/                       # entries retained on restore
    └── git/                         # bare git mirror (when git enabled)
```

Session dir (tmpfs, 0700):

```
/run/anolisa/sessions/<sid>/
├── meta.toml
├── log.jsonl
└── scratch/                         # session-only drafts; promoted via mem_promote
```

### Sandbox protection

Every file open is anchored at the mount root via kernel `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS)`:

- Rejects `..` traversal
- Rejects symlinks (including mid-call replacement; recursive deletes use `fdopendir` + `fstatat(AT_SYMLINK_NOFOLLOW)` + `unlinkat` so swaps can't race)
- Rejects access to metadata dirs (`.anolisa`, `.git`, `.gitignore` via `TargetIsReserved`)
- `mem_snapshot_restore` filters tar entry types — rejects `Symlink`/`Hardlink`/`Device`/`Fifo`
- Oversized payloads rejected per `max_*_bytes`

**Mount strategies**:

| Strategy | When | Behavior |
|------|------|------|
| `userland` | any environment | mount is just a directory; sandbox enforced by `openat2` |
| `userns` | Linux ≥ 4.6 with unprivileged user namespace | `unshare` into a new user+mount namespace, mount a private tmpfs, then bind-mount the backing dir; host-side processes can't see `/mnt/memory/<ns>/` |
| `auto` (CLI default) | runtime probe | try `userns` and fall back to `userland` on recoverable errors |

The optional `anolisa-memory@.service` user unit sets
`MEMORY_MOUNT_STRATEGY=userland`. Its syscall filter can stop the `auto`
probe with `SIGSYS` before fallback. The unit uses the backing directory
directly. It requires a writable memory directory and a client connected
to stdin and stdout. For a stdio MCP client, let the client launch
`agent-memory serve` directly.

### Version control

Optional auto git commit (libgit2 vendored):

```bash
MEMORY_GIT_ENABLED=true MEMORY_GIT_AUTO_COMMIT=true agent-memory
```

With git on, `mem_log` exposes change history and `mem_revert` gives the agent a real "undo" button. `mem_snapshot*` provides mount-wide tar.gz point-in-time backups independent of git.

### Full-text search

SQLite FTS5 BM25 index. A background thread watches the mount via `inotify`; events are debounced 200 ms, with each file's index update applied transactionally. Tokenizer is `trigram` (substring matching for ≥3-char terms). The trigram tokenizer emits one token per 3-character window, so a query term shorter than 3 characters (common for CJK words like "花名" / "小云") produces no tokens and would silently match nothing; `memory_search` detects this case and falls back to a `body LIKE '%term%'` substring scan so short CJK queries still recall. `IN_Q_OVERFLOW` triggers a full rescan.

Failed index writes during startup or incremental updates schedule an automatic
rescan, with retry delays doubling from 1 second up to 64 seconds after repeated
failures. Recovery does not require changing the file again or restarting the
server. While a known failure awaits recovery, `memory_search` reports
`search index is incomplete` instead of successful empty or partial results.
Retry after recovery, or use `mem_grep` to search the files directly. If the error
persists, inspect the index worker warnings for the failing path and database
error; the memory files remain available through file tools.

Only supported UTF-8 text files up to 4 MiB are indexed. When an indexed file grows beyond this limit or becomes non-UTF-8, its old text and vector entries are removed and the eviction is logged; the file itself is unchanged. The default 16 MiB write limit and the per-call append limit do not guarantee search eligibility: repeated appends can grow a file past 4 MiB. Split large memories into smaller files to keep them searchable.

### Hybrid vector search

BM25 + dense vector hybrid retrieval, fused via RRF (Reciprocal Rank Fusion, k=60). Vectors come from a pluggable Embedding Provider:

| Provider | Configuration | Notes |
|----------|---------|------|
| OpenAI | `MEMORY_EMBEDDING_BACKEND=openai` + `MEMORY_OPENAI_API_KEY` | calls OpenAI Embeddings API |
| Ollama | `MEMORY_EMBEDDING_BACKEND=ollama` + `MEMORY_OLLAMA_BASE_URL` | local Ollama instance |

`memory_search` supports `mode`: `bm25` (default) / `vector` (cosine similarity) / `hybrid` (RRF fusion). Without embedding config, `vector`/`hybrid` auto-degrade to BM25 — no error.

### Auto consolidation

On shutdown, automatically extracts atomic facts from the session audit log (`mem_consolidate`) using 6 heuristic rules (zero LLM calls) — identifies high-frequency paths, search patterns, etc., and persists them as structured memory. Also manually triggerable via the `mem_consolidate` tool. Includes episodic memory extraction and conflict detection (BM25 threshold). An edit-verify episode is successful only when the search, initial read, edit, and verification read all succeed; a failed step keeps the episode partial even if the final read succeeds.

### Audit & observability

Every successful tool call appends a JSONL line to `<mount>/.anolisa/audit.log`; with sessions enabled, also to `/run/anolisa/sessions/<sid>/log.jsonl`. `audit.journald=true` fans out to systemd-journald with structured fields (`MESSAGE_ID`, `AGENT_MEMORY_TOOL`, etc.) for `journalctl --user-unit=anolisa-memory@<user>` filtering.

---

## Configuration

### Config file

Default location: `~/.anolisa/memory.toml`. The file is optional; Agent Memory
uses built-in defaults when it is absent. A file named with `--config` must
exist: a missing explicit path fails at startup instead of using the defaults. All structs enable
`serde(deny_unknown_fields)` — typos hard-fail at load, and so do
out-of-range ranking parameters: `[memory.index].time_decay_lambda` must be
a finite number ≥ 0 and `[memory.index].time_decay_alpha` a finite number
within 0.0–1.0, the same ranges the `MEMORY_INDEX_TIME_DECAY_*` environment
overrides enforce. Startup reports the offending key and value instead of
silently inverting search ranking. Minimal config:

```toml
[global]
user_id = "alice"

[memory]
profile = "advanced"           # basic | advanced | expert
max_read_bytes = 1048576       # 1 MiB
max_write_bytes = 16777216     # 16 MiB
max_append_bytes = 4194304     # 4 MiB

[memory.paths]
base_dir = "~/.anolisa/memory"

[memory.session]
base_dir = "/run/anolisa/sessions"
end_action = "discard"         # discard | keep

[memory.mount]
strategy = "auto"              # auto | userland | userns

[memory.index]
enabled = true
time_decay_lambda = 0.01       # finite, ≥ 0 (0 disables recency decay)
time_decay_alpha = 0.3         # finite, 0.0–1.0
cold_after_days = 30
exclude_cold_on_search = true

[memory.audit]
journald = false

[memory.cgroup]
enabled = false
memory_max = "512M"

[memory.git]
enabled = false
auto_commit = true

[memory.consolidation]
enabled = true
max_facts = 20
min_tool_calls = 3
episodic_enabled = true
min_episode_steps = 3
max_episodes_per_session = 10
conflict_detection = true
conflict_bm25_threshold = -2.0

[memory.snapshot_reclaim]
enabled = true
# Minimum artefact age before removal, in seconds. Hard floor: 60.
# A TOML value below 60 fails startup; the env override below 60 is
# ignored with a warning instead.
min_artifact_age_secs = 86400
```

With reclaim enabled, a mount-open sweep also removes crash leftovers under
`.anolisa/snapshots/` once they exceed the age guard: incomplete `*.partial`
archives, archives without a sidecar, sidecars without an archive, and hidden
`.<id>.staging` directories left by an interrupted restore. A crashed restore's
staging directory contains a full copy of the mount tree, so reclaim is also
what keeps that failure mode from consuming disk.

The same sweep removes stranded regular `.memory-write-*.tmp` files directly
under `.anolisa/`, even when `.anolisa/snapshots/` does not exist. A file is
eligible once its modification time is at least `min_artifact_age_secs` old
(24 hours by default). This also protects in-flight foreground writes. If a
write stalls after its last modification for longer than the configured age,
another process opening the same mount can remove its staging file. Publishing then
fails and the previous file stays in place. Set `enabled = false` in
`[memory.snapshot_reclaim]` to disable the mount-open sweep, including this
temporary-file cleanup.

The sweep also repairs a truncated or unparseable sidecar when its archive is
structurally valid — a full gzip stream whose entries all pass the same
pre-extraction checks `restore` applies (only regular files and directories;
no `..` traversal, duplicate file names, or a file landing on an
already-extracted path) — by
regenerating the sidecar from the archive's own metadata. These checks also
apply to archives with parseable sidecars once the archives exceed the age
guard. Invalid archives are deleted and counted separately in the sweep
summary; their sidecars are removed once they too exceed the age guard.
Valid pairs are retained without rewriting their metadata. This validation
reads each eligible archive in full during mount opening.
If opening or reading an archive fails, the sweep retains the archive and
its sidecar, logs a warning, and counts a validation failure. Permission or
storage access failures do not establish corruption; restore access and
open the mount again to retry validation.

`mem_snapshot_list` excludes entries without a regular archive file; it does
not perform a full integrity check. A directory named `<id>.tar.gz` cannot
keep a stale sidecar alive: the sweep removes the sidecar after its age guard
but leaves the directory and its contents untouched.

The repair itself stages its replacement as a hidden `.memory-write-*.tmp`
file next to the archives; one left by a hard kill mid-repair is removed by
later sweeps once it ages past the guard.

### Environment variables

Environment variables override `config.toml`, which overrides built-in defaults.
For a valid mount configuration, `--mount-strategy` takes precedence over
`MEMORY_MOUNT_STRATEGY`. Configuration loads before the flag is applied, so
the flag cannot override an invalid environment value.

For `MEMORY_PROFILE`, `MEMORY_SESSION_END` and `MEMORY_MOUNT_STRATEGY`,
agent-memory trims surrounding whitespace and ignores case. Empty or
whitespace-only values act like unset variables and keep the file setting
or default. Any other unrecognized value or non-UTF-8 input stops startup
with exit code 1 before creating a mount or opening a session.

| Variable | Description | Default |
|----------|------|------|
| `USER_ID` | user identity (validated; invalid values warn-and-ignore) | — |
| `MEMORY_PROFILE` | Tool profile (`basic`, `advanced` or `expert`) | advanced |
| `MEMORY_BASE_DIR` | memory store root | `~/.anolisa/memory` |
| `MEMORY_SESSION_DIR` | session root | `/run/anolisa/sessions` |
| `MEMORY_SESSION_ID` | fixed session id (required for `mem_promote`) | new `ses_<random>` |
| `MEMORY_SESSION_END` | Action on session close (`discard` or `keep`) | discard |
| `MEMORY_MOUNT_STRATEGY` | `auto` (alias `default`), `userland` (alias `home`) or `userns` (aliases `user-ns` and `namespace`) | auto |
| `MEMORY_MAX_READ_BYTES` | per-read cap | 1 MiB |
| `MEMORY_MAX_WRITE_BYTES` | per-write cap | 16 MiB |
| `MEMORY_MAX_APPEND_BYTES` | per-append cap | 4 MiB |
| `MEMORY_INDEX_ENABLED` | enable FTS5 index | true |
| `MEMORY_INDEX_TIME_DECAY_LAMBDA` | time decay (finite, ≥0) | 0.01 |
| `MEMORY_INDEX_TIME_DECAY_ALPHA` | time weight ratio (0–1) | 0.3 |
| `MEMORY_INDEX_COLD_AFTER_DAYS` | cold archive days | 30 |
| `MEMORY_INDEX_EXCLUDE_COLD` | exclude cold from search | true |
| `MEMORY_AUDIT_JOURNALD` | fan out to journald | false |
| `MEMORY_CGROUP_ENABLED` | enable cgroup limits | false |
| `MEMORY_CGROUP_MEMORY_MAX` | cgroup memory cap | 512M |
| `MEMORY_GIT_ENABLED` | enable git versioning | false |
| `MEMORY_GIT_AUTO_COMMIT` | auto commit | true |
| `MEMORY_EMBEDDING_BACKEND` | embedding backend (none/openai/ollama) | none |
| `MEMORY_OPENAI_API_KEY` | OpenAI API key (falls back to `OPENAI_API_KEY`) | — |
| `MEMORY_OPENAI_MODEL` | OpenAI embedding model | text-embedding-3-small |
| `MEMORY_OPENAI_BASE_URL` | OpenAI-compatible base URL | https://api.openai.com |
| `MEMORY_OLLAMA_MODEL` | Ollama embedding model | nomic-embed-text |
| `MEMORY_OLLAMA_BASE_URL` | Ollama base URL | http://localhost:11434 |
| `MEMORY_CONSOLIDATION_ENABLED` | enable auto consolidation | true |
| `MEMORY_CONSOLIDATION_MAX_FACTS` | max facts per run | 20 |
| `MEMORY_CONSOLIDATION_MIN_CALLS` | min tool-call threshold | 3 |
| `MEMORY_EPISODIC_ENABLED` | episodic extraction | true |
| `MEMORY_MIN_EPISODE_STEPS` | min episode steps | 3 |
| `MEMORY_MAX_EPISODES` | max episodes per session | 10 |
| `MEMORY_CONFLICT_DETECTION` | conflict detection | true |
| `MEMORY_CONFLICT_THRESHOLD` | BM25 conflict threshold | -2.0 |
| `MEMORY_SNAPSHOT_RECLAIM_ENABLED` | enable mount-open cleanup of snapshot artefacts and stranded atomic-write temporary files | true |
| `MEMORY_SNAPSHOT_RECLAIM_MIN_AGE` | minimum artefact age (seconds) before removal; values below the 60 s floor are ignored with a warning (a TOML value below 60 fails startup instead) | 86400 |

Data storage: `~/.anolisa/memory/<namespace>/`.

### Profiles

Profiles are UX hints, not security boundaries, but enforced at both `tools/list` and `tools/call`:

- **basic** — all 38 tools shown; weaker models can use the Tier B structured API.
- **advanced** (default) — all 38 tools shown; stronger models should prefer Tier A file ops.
- **expert** — hides Tier B (`memory_search`, `memory_observe`, `memory_capture`, `memory_get_context`, `mem_consolidate`, `memory_forget`, `memory_consent`); `tools/call` returns `METHOD_NOT_FOUND`. For proficient models that only need Tier A and Tier C.

`expert` is a setting for direct MCP clients, which drive the Tier A file tools
themselves. The OpenClaw adapter rejects
`plugins.entries["memory-anolisa"].config.profile = "expert"` when the plugin
loads: three of the four tools it registers for the host's memory contract
(`anolisa_memory_search` → `memory_search`, `memory_observe`, `memory_get_context`)
use Tier B MCP methods, and so do
the two paths that call `memory_search` on the agent's behalf — auto-recall
before each prompt and the `corpus=all` supplement. Forwarding the profile would
leave the memory slot loaded while every one of those calls came back
`METHOD_NOT_FOUND`, so the adapter fails at boot and says why instead.

### Embedding config

When `backend` is selected in TOML, leave `MEMORY_EMBEDDING_BACKEND` unset
to retain that provider's file settings. Its `MEMORY_OPENAI_*` or
`MEMORY_OLLAMA_*` variables override only the fields supplied; for example,
`MEMORY_OPENAI_API_KEY` supplies the key without repeating the backend selector.
Direct server use still falls back to `OPENAI_API_KEY` when the effective key is
empty; the OpenClaw adapter forwards the prefixed variable, not that generic one.
Setting `MEMORY_EMBEDDING_BACKEND` explicitly retains its existing behavior:
provider fields come from environment variables or provider defaults, rather
than inheriting TOML values. Field variables alone do not activate a backend
configured as `none`.

Unset means the variable is absent: remove `MEMORY_EMBEDDING_BACKEND` from the
environment rather than setting it to `""`. An empty or unknown selector keeps
the TOML configuration and ignores provider field overrides. Empty field values
are supplied overrides and replace the corresponding TOML values. In particular,
`MEMORY_OPENAI_API_KEY=""` clears a file key, then uses the generic-key fallback
or leaves embedding disabled. An empty model name can cause request failures.
`MEMORY_OPENAI_BASE_URL=""` selects the public `https://api.openai.com` default,
not the TOML endpoint, so requests use that public endpoint instead of a
file-configured proxy. `MEMORY_OLLAMA_BASE_URL=""` leaves the endpoint empty and
requests fail URL construction. Remove a field variable to keep its file value.

Keep a populated index on the model that produced its vectors until you have a
controlled re-embedding plan; different models can have incompatible semantics
even with equal dimensions. Restarting does not re-embed existing vectors, and
`mem_index_refresh` only refreshes the `MEMORY.md` directory index. The proposed
[dimension-change recovery](https://github.com/agentic-os-org/ANOLISA/pull/4077)
is tracked separately and is not implemented by this configuration fix. Restoring
the old model setting does not undo vectors already produced with a new model.

```toml
[memory.embedding]
backend = "openai"                # or "ollama"
api_key = ""                      # empty: auto-read OPENAI_API_KEY
model = "text-embedding-3-small"
# Ollama: backend = "ollama", model = "nomic-embed-text", base_url = "http://localhost:11434"
```

---

## Use cases

- Cross-session persistence of notes and decisions (Claude Code, Cursor, Continue, custom rmcp clients).
- Multi-agent systems where Agent A writes and Agent B reads shared notes.
- Operation audit and state recovery (`mem_log`, JSONL audit, journald, `mem_revert`, `mem_snapshot_restore`).
- Multi-turn "draft first, persist when decided" pattern (`mem_promote` copies files from session scratch into the persistent store).

---

## SDK / client integration

### Python (official `mcp` SDK)

```python
import asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    server = StdioServerParameters(
        command="/usr/bin/agent-memory", args=[],
        env={"USER_ID": "alice"},
    )
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print([t.name for t in tools.tools])
            result = await session.call_tool(
                "mem_write",
                {"path": "notes/from-python.md", "content": "hello"},
            )
            assert not result.isError

asyncio.run(main())
```

### TypeScript (`@modelcontextprotocol/sdk`)

```typescript
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const transport = new StdioClientTransport({
  command: "/usr/bin/agent-memory", args: [],
  env: { USER_ID: "alice" },
});
const client = new Client({ name: "my-app", version: "1.0.0" }, {});
await client.connect(transport);
const result = await client.callTool({
  name: "mem_grep",
  arguments: { pattern: "TODO", recursive: true, max: 50 },
});
```

### Rust (`rmcp`)

```rust
use rmcp::transport::child_process::ChildProcessTransport;
use rmcp::ServiceExt;

let transport = ChildProcessTransport::new(
    tokio::process::Command::new("/usr/bin/agent-memory"),
).await?;
let client = ().serve(transport).await?;
let tools = client.list_tools(Default::default()).await?;
```

### Promote workflow (multi-turn)

1. Set `MEMORY_SESSION_ID=<sid>` and `MEMORY_SESSION_DIR=/run/anolisa/sessions` for each agent run.
2. Agent writes drafts to `/run/anolisa/sessions/<sid>/scratch/`.
3. When a draft is worth keeping, the agent calls `mem_promote` to copy it into the persistent store, retaining the scratch original.

---

## Testing & verification

### Automated tests

```bash
cd src/agent-memory
cargo fmt --check
cargo clippy -- -D warnings
cargo test                              # full suite
cargo test --test e2e_agent_test        # tool E2E
cargo test --test mcp_integration_test  # protocol layer
cargo test --test linux_userns_test -- --ignored  # needs unprivileged userns
make smoke                              # one-shot end-to-end smoke
```

CI runs `fmt --check` + `clippy -D warnings` + `cargo test` on Rust 1.89.

### Interactive `mcp-harness`

On Linux, build the server first and point the harness at that binary. Without
`--binary`, the harness starts `agent-memory` from your `PATH`, which may be a
different build.

```bash
cd src/agent-memory
cargo build --locked --bin agent-memory --target-dir target
data_dir=$(mktemp -d)
cargo run --locked --example mcp-harness -- "$data_dir" --binary ./target/debug/agent-memory
```

| Command | Description |
|------|------|
| `list` | list visible tools |
| `call <tool> <json_args>` | invoke a tool |
| `help` | help |
| `quit` | quit |

To run a preset instead of the interactive prompt, append `--scenario full`,
`--scenario git`, or `--scenario promote` to the last command. The `git` scenario
enables Git versioning automatically. Add `--verbose` to print raw JSON-RPC.

### Raw JSON-RPC (protocol-level debugging)

```bash
mkdir -p /tmp/mem-test/__sessions__
MEMORY_BASE_DIR=/tmp/mem-test \
MEMORY_SESSION_DIR=/tmp/mem-test/__sessions__ \
MEMORY_MOUNT_STRATEGY=userland \
USER_ID=tester \
agent-memory
```

Handshake + tool call:

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"manual","version":"1.0"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"mem_write","arguments":{"path":"test.md","content":"hello"}}}
```

### Sandbox escape verification

```json
{"name":"mem_read","arguments":{"path":"../../etc/passwd"}}
```
→ `isError: true`, message `path outside mount root`.

```json
{"name":"mem_write","arguments":{"path":".anolisa/audit.log","content":"x"}}
```
→ `isError: true`, message `target is reserved`.

---

## Troubleshooting

### Diagnostic tools

```bash
# Component-level diagnosis (follow the reported fix plan manually)
anolisa doctor agent-memory

# Adapter status
anolisa adapter status agent-memory

# Debug startup
RUST_LOG=agent_memory=debug agent-memory
```

### Common issues

| Symptom | Likely cause | Fix |
|------|----------|------|
| startup `unshare(NEWUSER\|NEWNS): EPERM` | unprivileged user namespace disabled | `sysctl kernel.unprivileged_userns_clone=1`, or `MEMORY_MOUNT_STRATEGY=userland` |
| `tmpfs /mnt: EBUSY` | `/mnt` occupied in new namespace | restart the process |
| macOS / Windows `cargo build` fails on `libsystemd`/`nix` | non-Linux host | `make remote-build` / `remote-test` |
| `tools/call memory_search` returns `METHOD_NOT_FOUND` | `MEMORY_PROFILE=expert` hides Tier B | switch to `advanced`, or use Tier A directly |
| config typos silently ignored | — | now hard-fail; check startup stderr |
| Startup exits with code 1 or the supervisor repeatedly restarts the process | Invalid `MEMORY_PROFILE`, `MEMORY_SESSION_END` or `MEMORY_MOUNT_STRATEGY` | Check stderr for the variable, its value and the accepted choices. Correct or unset it in the launcher, then restart. |
| `mem_log` reports that Git versioning is disabled | Git versioning is disabled | Set `MEMORY_GIT_ENABLED=true` |
| `mem_log` returns `[]` after a write | No commits match the query | Check the path filter and whether the write was committed |
| search misses just-written content | inside the 200 ms debounce window | retry, or use `mem_grep` (regex on the filesystem, no index) |
| startup warns `index unavailable` with `duplicate column name`; search stays disabled | older builds can repeat a schema migration when clients start against the same index concurrently | update agent-memory and restart the affected MCP client after the other clients finish starting; preserve the memory files. If the warning persists, inspect the index schema: an index already made inconsistent by the old race may need repair |
| `mem_promote` reports `session not found` | `MEMORY_SESSION_ID`/`MEMORY_SESSION_DIR` unset or scratch missing | see Promote workflow |
| OpenClaw plugin not loaded | `openclaw` CLI not on PATH | rerun `install.sh` after installing OpenClaw |
| OpenClaw calls the host memory backend or reports `plugin tool name conflict` | Old plugin bundle, stale gateway/session, or old tool names in prompts | Update the plugin, restart the gateway, start a new session, and use `anolisa_memory_search` / `anolisa_memory_get` for ANOLISA memories |
| install.sh reports `Plugin "memory-anolisa" requires capability consent` | OpenClaw >= 2026.8.1 consent gate; installer-options probe failed, `AGENT_MEMORY_ACCEPT_CAPABILITIES=0` is set, or script predates the fix | check install output for the probe WARNING or opt-out refusal line; update agent-memory, unset the opt-out, or run `openclaw plugins install <plugin-dir> --force --accept-capabilities` manually. A withheld install rejected by the gate exits with code 3; if OpenClaw rewords the rejection message, the script falls back to exit 1 with the opt-out note |
| install.sh reports the install target is not writable | `${OPENCLAW_STATE_DIR}/extensions` (or its nearest existing parent) is not writable by the user running the script, so OpenClaw's `mkdir extensions/memory-anolisa` fails with `EACCES` | fix that directory's ownership/permissions — or point `OPENCLAW_STATE_DIR` at a writable state directory — and re-run. This is a filesystem failure, not a policy refusal: do not relax `security.installPolicy` for it |
| install.sh fails on a host that lists `--dangerously-force-unsafe-install` as a deprecated no-op | OpenClaw 2026.6.5+ runs no install-time scan, so the script sent no bypass and cannot shape install-time safety there; the cause is in the `openclaw` output | read the CLI output above the script's note. Only if it names `security.installPolicy` is that operator-owned policy what to relax — re-running the script or setting `AGENT_MEMORY_SAFE_INSTALL` cannot override it |
| install.sh reports the safety scan blocked the plugin | OpenClaw 2026.6.1 or earlier scans plugin sources at install time and flags the plugin's `child_process.spawn` MCP transport | unset `AGENT_MEMORY_SAFE_INSTALL` so the script passes the bypass it declined, or upgrade OpenClaw |
| system state out of sync after manual dnf | — | `sudo anolisa --install-mode system repair agent-memory`; use system-scoped `forget` / `adopt` only when intentionally rebuilding the record for a present RPM |

For deeper investigation: start with `RUST_LOG=agent_memory=debug` and inspect both stderr and `<mount>/.anolisa/audit.log`.

---

**License**: Apache-2.0
**Version**: 0.2.10
**Document version**: 2.0 (aligned with ANOLISA-design user-guide structure)
