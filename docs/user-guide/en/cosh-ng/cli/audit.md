# Security Audit

[中文版](../../../zh/cosh-ng/cli/audit.md)

`cosh-cli audit` checks whether an action is allowed and reads the redacted audit events used for troubleshooting. It supports policy checks, bounded queries, correlated traces, incident exports, and retention previews. Every command returns the standard `CoshResponse<T>` JSON envelope.

## Commands

| Command | Purpose |
|---|---|
| `cosh-cli audit check` | Evaluate an action under the active policy |
| `cosh-cli audit log` | Read policy-decision events for a session |
| `cosh-cli audit status` | Show audit storage and reader health |
| `cosh-cli audit events` | Query a bounded page of events |
| `cosh-cli audit trace <id>` | Follow events for an ID or correlation identity |
| `cosh-cli audit export --output <dir>` | Write a redacted incident bundle |
| `cosh-cli audit prune --dry-run` | Preview retention candidates |
| `cosh-cli audit policy ...` | Inspect or validate policy files |

Use `cosh-cli audit --help` or an action's `--help` output for the complete option list.

## Check a policy decision

Pass either a raw action string or structured fields:

```bash
cosh-cli audit check --action-string "pkg install nginx"
cosh-cli audit check --subsystem pkg --operation install --target nginx
cosh-cli audit log --session abc123 --since 2h --limit 50
```

`--action` remains an alias for `--action-string`. Structured checks require `--subsystem` and `--operation`; `--target` and paired `--arg-key`/`--arg-value` fields are optional.

## Query and export events

```bash
cosh-cli audit status
cosh-cli audit events --since 2h --event approval.requested,approval.resolved --limit 100
cosh-cli audit trace 7fa4c0b0-0000-4000-8000-000000000001
cosh-cli audit export --since 2h --identity session-123 --output ./audit-incident
cosh-cli audit prune --dry-run
```

`--since` accepts a duration such as `30s`, `5m`, `2h`, or `1d`, or an RFC 3339 timestamp. `--until` accepts an RFC 3339 timestamp. `events` and `export` also accept repeated or comma-separated `--event`, `--component`, and `--outcome` filters, plus `--identity` and `--schema v1|legacy_v0`; `events` and `trace` support an opaque `--cursor` for the next page.

Inside `cosh-shell`, `/audit status`, `/audit trace current`, and `/audit export current <dir>` provide bounded wrappers for the same operations.

An export contains `events.jsonl`, `summary.json`, `manifest.json`, and `SHA256SUMS`. Cosh redacts the export and publishes it atomically. `--force` replaces an intact export containing only these four regular files with matching checksums. If you added attachments or edited a bundle file, choose a new output directory.

If `--force` reports `export published; could not clean backup`, the new bundle is already in place. Cosh still attempts to record `export.created` and exits with `AuditExportError`. Inspect the backup named in the error before removing any remaining files. You do not need to export again.

Version 1 supports retention preview only, so `audit prune` must include `--dry-run` and does not delete data.

The default audit budget is 100 MiB per user across active and closed v1
segments. Write-time admission counts buffered bytes under a shared lock, so
continued writes and concurrent writers remain subject to the same cap.

If required audit persistence fails during a Core tool batch, the turn fails
and Core starts no further tools in that batch. Saved history keeps completed
tool results and records failure or skipped results for the unanswered calls,
so the session can continue after audit storage recovers. This does not repair
older session files that already contain tool calls without matching results.

Retention returns `Blocked` when lifecycle evidence is malformed, unknown, or
exceeds the bounded scan limits. It preserves the evidence, leaves the last
successful retention time unchanged, and remains retryable. Session start/end
events are paired only by their actual line order within the same segment.
Without an invocation identity, unpaired Session evidence across segments is
kept conservatively; a long session spanning rotation may not be reclaimed
automatically.

Core session files have a separate per-user 100 MiB budget, including staging.
Atomic replacement admits the old file and the incoming staging file together
before writing; when that peak cannot fit, it preserves the old file and refuses
the commit.
Core/Shell diagnostic logs share 20 MiB and retain today plus the previous two
UTC dates. Storage ownership checks refuse unsafe entries before writes or
cleanup.

## Policy commands

```bash
cosh-cli audit policy show
cosh-cli audit policy list
cosh-cli audit policy validate ./audit.toml
cosh-cli audit policy explain "cat /etc/os-release"
```

The policy loader also accepts the legacy `cosh-cli audit check --action ...` form. For policy locations, audit settings, and storage overrides, see [Configuration](../configuration.md). System audit settings take precedence over user settings; project audit tables are ignored.
