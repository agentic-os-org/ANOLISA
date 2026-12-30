# AgentSight Deployment Client and Reconciler integration

Two clients implement `asc_policy_target_contracts::TargetDeploymentClient`.
`AgentSightClient<T, R>` sends process-tree policies over HTTP(S). `CgroupClient`
sends host and container cgroup policies to the enforcer over a private Unix
socket. Both accept `agentsight.actplane.binding.v2` plans, derive the target
UUID from Binding ID and revision, and return per-target observations. The core
records the target reference before deployment. Prepared content is call-local.

## Process trees over HTTP(S)

The composition root registers `AgentSightClientFactory::default()` in the
Reconciler's `TargetDeploymentClientFactory` registry. Registration performs no
credential or network I/O. Each attempt opens a Client, reads the current token
file and reuses that instance for preparation and create/update, or deletion.
Missing/unreadable/invalid credentials are retryable with sanitized codes
`AGENTSIGHT_CREDENTIAL_UNAVAILABLE` or `AGENTSIGHT_INVALID_CREDENTIAL`. Invalid
endpoint configuration is rejected as `AGENTSIGHT_INVALID_BASE_URL`. Credential
changes take effect on the next attempt; retry remains bounded by the core policy.
Tests can inject closures returning scripted Clients. The Client never reads or
writes a repository.

### Operations

| Client API | Behavior |
|---|---|
| `prepare_apply(plan)` | Decode the Translator's plan; derive UUIDv5 from Binding ID/revision; read boot ID and process start time; encode a fixed, non-secret request and cleanup reference. No HTTP. |
| `create(prepared)` | Validate format, digest, target reference and process identity; check PEP capability; recheck identity; send the exact saved request bytes. |
| `update(previous, prepared)` | Validate/preflight before deleting old enforcement; delete old targets; create only when all old targets are confirmed absent. Return partial observations on any failure. |
| `delete_targets(targets)` | Delete saved target references without reading the current Binding, PID or boot ID. Only 204 or typed `binding_not_found` 404 confirms absence. |

The trait's `delete(targets)` delegates to `delete_targets`. All deployments use
the prepared-replay path; the former `apply(plan)` and
`delete(binding_id, revision)` convenience APIs have been removed. Callers must
prepare a call-local request and register its target before `create` or `update`, then pass saved
target references to deletion. The former convenience-result enum
`AgentSightDeploymentState` is now private; mutation results use
`DeploymentReport`. Both DSL and structured policies use the same HTTP endpoint.
Cleanup schema version 2 includes endpoint and Binding ID/revision for deletion.

The default target route is `agentsight`. `with_reconcile_route("host-primary")`
selects another bounded non-secret configuration identity. The registry key must
match it. The composition root must not reuse a route for a different PEP
endpoint while saved targets refer to it; credential changes alone do not change
the target identity. A wrong route/ID/cleanup tuple is rejected before HTTP.

### Prepared request contract

Process plans use schema version 2 and pin PID, start time, boot ID and PID
namespace. `source.scopeId` records provenance. There is no `scopeRevision`.

The policy media type selects either `application/vnd.actplane.dsl.v1` or
`application/vnd.agentsight.file-protection.v1+json`. Structured content is decoded
using SecCore's shared `asc-agentsight-protocol` types and sent as
`file_protection_policy`, with `policy_dsl` omitted. The policy payload itself has
version 1 for both execution targets. Existing DSL
prepared requests retain their original bytes.
`protections.read` defaults to false and is omitted when false. Read denial
supports `exact_file` and `directory_tree`. Directory trees accept target-owned
exclusions. Read denial can be combined with deletion/write on the same target.

The Client supports its HTTP request/response contract explicitly. The Translator
and Client share payload types, the version and media type from
`asc-agentsight-protocol`. Unsupported structured versions, fields and enum
values are rejected. The Translator's output and Client's payload serialization
are checked against `fixtures/clients/agentsight/file-protection-v1.json` in the
V2 workspace. New payload versions require a Client change and compatibility
validation against the target release.

Structured preflight requires static mount topology and the protection flags
needed by each target: `file_entry_delete_protection`,
`directory_tree_delete_protection`, `ordinary_write_protection`, and either
`file_read_protection` or `directory_tree_read_protection` for the corresponding
read target kind. Unavailable read protection rejects with
`AGENTSIGHT_FILE_READ_PROTECTION_UNAVAILABLE` or
`AGENTSIGHT_DIRECTORY_TREE_READ_PROTECTION_UNAVAILABLE` before old-target cleanup or POST. Missing
structured capability fields default to unavailable. Legacy DSL retains the
`file_delete_guard` check. Neither path silently falls back to the other. See the
[Cedar mapping contract](../../../docs/design/AGENTSIGHT_CEDAR_TRANSLATION.md)
for supported expressions, backend limitations and protection flows.

`source.policyId` and `source.policyRevision` populate AgentSight's product-policy
attribution fields. Deployment identity remains the UUID derived from the source
Binding ID/revision, independently of Policy and Scope attribution.

New requests send `agent_id: ""` because the product Binding supplies no Agent
identity. Scope identity remains plan provenance and is never substituted for
Agent identity. The generic `/api/enforcement/bindings` endpoint accepts this
empty string; the separate file/credential convenience endpoints have different
validation rules. Existing prepared requests keep their saved attribution and
exact bytes on replay, preserving the target's request identity contract.

Production endpoint configuration accepts HTTP only for literal IPv4 loopback
addresses or IPv6 `::1`. All other hosts require HTTPS. Use `127.0.0.1` or `[::1]`
instead of `localhost` for local HTTP, avoiding reliance on name resolution.
Certificate verification remains enabled and redirects remain disabled.

`agentsight.enforcement.apply.v2` contains schema version 2, boot ID, PID
namespace, exact POST body bytes and their SHA-256 digest. The client checks
the returned request, state and domain. It queries the binding list to confirm
a matching existing installation. Cleanup schema 2 contains only the endpoint
and Binding ID/revision.

Each retry verifies the process against the immutable Binding's pinned identity.
Cleanup does not require a still-running process or regenerate a current policy.

Replays check boot ID and `/proc/<pid>/stat` start time without regenerating the
body. PID reuse, process exit or a different boot rejects Apply. Temporary
identity-read failure remains retryable. Identity is checked again after health
or old-target deletion, since either can take time. AgentSight's own process
identity validation remains necessary for the final check-to-use window.
Valid alternate UUID spellings of the same boot ID compare equal. Malformed or
nil UUIDs are invalid prepared payloads; normalization never rewrites POST bytes.

`ProcessIdentityResolver` requires explicit implementations of both process start
time and boot identity. There is no default failure or unguarded apply path.
`ProcProcessIdentityResolver` implements both. It distinguishes a vanished
`/proc/<pid>/stat` as `Exited`,
reported as `AGENTSIGHT_PROCESS_EXITED`; callers exhaustively matching that enum
must include the new variant.

### Failure and update semantics

The Translator generates native DSL or structured file protection. Client preflight
checks request integrity, process identity and target health/capability. Backend
DSL compilation and structured filesystem/topology validation still happen on
Apply. The Client has no remote validate-only call, so update can confirm old-target
deletion before a new policy is rejected by the backend. Transactional replacement
is outside this change.

The return value includes per-target Present/Absent/Unknown and a bounded safe
error. A timeout, malformed response, rejection or unconfirmed deletion never
silently clears a target. For example, after old A is deleted and creating B
fails, the report retains `A=Absent, B=Unknown` and the error. The core records
both facts before changing lifecycle status. No automatic rollback is attempted.
DELETE absence depends only on 204, or 404 with `error.code = binding_not_found`;
the `retryable` field is irrelevant to that observation. For other HTTP failures,
missing `retryable` defaults to false; 429 and 5xx still select retryable behavior.

`previous` must exclude the new target and contain no duplicate identities.
Every cleanup reference is validated before any modifying request; validated
UUIDs are reused throughout that operation. An invalid later reference therefore
cannot cause partial deletion of earlier valid references.
After partial cleanup, the core may retry `update([], prepared)`; this posts the
same new request and never deletes the new target first. A failed old deletion
prevents POST, but already-confirmed deletions are still returned.

## Cgroups over the private v5 Unix socket

The daemon opens route `agentsight-cgroup` at `AGENTSIGHT_ENFORCER_SOCKET`
(default `/run/agentsight/enforcer.sock`) without reading HTTP credentials.
Plan schema 3 pins the boot ID, hierarchy and cgroup ID. Kubernetes instances
also pin the Pod UID, container name and full container ID. Only structured
`application/vnd.agentsight.file-protection.v1+json` policies are accepted.

1. `prepare_apply` verifies the instance and calls `get_capabilities`. Read or
   ordinary write requires `file_syscalls` coverage. Delete-only uses `full`.
   The `agentsight.cgroup.apply.v2` content is the version-1 file policy bytes.
   Cleanup schema 1 stores the socket, source Binding and Policy IDs and revisions,
   Scope ID, instance, coverage mode (omitted for full) and a mode-bound digest.
2. Each create, update or replay rechecks identity, sends a complete
   `register_observed_cgroup_target` or `register_cgroup_target` and verifies the
   response. SecCore never caches the registration. It checks `list_bindings`
   for the requested installation and prior ownership. When Apply is needed,
   `apply_cgroup_file_policy` uses the registration ID and file view generation
   from this response, plus the expected generation from the checked history.
3. A same-instance update confirms the new generation before retiring previous
   versions in that call. A separate recovery scan can withdraw a failed Binding
   with only older deployments. Protection can lapse before a replacement is ready.
4. Withdrawal uses `get_binding` by the saved UUID, checks the instance and
   policy, and sends `detach_cgroup_file_policy` for that registration, Binding
   and generation. A matching detached status or correlated `not_found` on
   lookup or detach confirms absence. Unconfirmed targets remain for retry.
   On deletion, release of a verified retired registration is best effort and
   requires no committed Binding. A conflict alone never authorizes release.
   If registration succeeded but no Binding exists, v5 cannot recover the ID
   by Binding lookup. The client reports `AGENTSIGHT_REGISTRATION_CONFLICT`
   if the enforcer rejects a subsequent registration for that reason.

### Session deny policies

Schema 4 uses the same cgroup route for observed Kubernetes memory-v1 targets.
The [Session client](src/client/cgroup/session.rs) derives the authorization UUID
from the full instance identity and the exact Session key. It can therefore
look up a saved target after restart without registering a replacement container.

Before reading the remote version on each create or update attempt, the client
calls `session.get_capabilities`. A `session_execution_disabled` gap rejects the
plan with `AGENTSIGHT_SESSION_DISABLED`. The client requires carrier ABI 3,
`file_syscalls` and `shell_inheritance` even when the cgroup baseline is available.
Missing support returns `AGENTSIGHT_SESSION_UNSUPPORTED`. Cleanup uses the saved
target without this probe. Only the current attempt retains the remote version.
The repository stores the stable target reference before the first write.

After registration the client checks Session ownership and version, then sends
the complete deny policy with `lifetime=instance` and `coverage_mode=file_syscalls`.
An identical effective policy needs no write. After a failed Apply the client
queries the same authorization once. Success requires a matching request,
`enforced`, `policy_committed` and `coverage_ready`. A blocked installation may
already have consumed the version. A fresh attempt reads it before retrying.

Removing the last source applies an empty deny policy to the saved authorization.
This never calls terminal Revoke, detaches the baseline or releases the registration.
The [scripted socket tests](tests/cgroup/session.rs) cover replacement, cleanup
and reapplication against the candidate protocol.

## Executable evidence

From `v2`:

```sh
cargo test -p asc-agentsight-client --locked --offline
```

`tests/client.rs` tests request identity, wire errors, capability gating and exact
absence signals through the prepared APIs. It shares the `Wire` and `Identity`
test ports with `tests/prepared_client.rs`, which compares complete frozen
prepared artifacts and exercises replay, partial errors, validation and cleanup independently of the
core. The shared ports are in `asc-policy-target-contracts`; data types are in
`asc-policy-types::target`. This crate has no runtime or test dependency on
`asc-pcp` or its repository.

The Reconciler crate owns the subsequent `agentsight_integration` suite, which
connects Translator, Reconciler, Client, Ureq and the SQLite repository to an HTTP mock
and checks exact requests and registration before modification.

This establishes real Client/transport wiring, not live AgentSight or kernel
enforcement. PAP notifications and worker timers live in `asc-policy-runtime`; the daemon
composes them when target credentials are configured. SQL recovery and full
real-process E2E require their own acceptance evidence.

`tests/factory.rs` verifies deferred credential loading, retryable credential failures,
and actual HTTP authorization using separate Client instances before and after
a token-file update. No daemon/CLI token configuration option is added.

`tests/file_protection.rs` checks structured requests against fixed version-1 JSON,
rejects unsupported versions and fields, and checks exact-byte retry, required
capabilities before update cleanup, invalid artifacts and acknowledgements with
changed protection flags.

`tests/cgroup.rs` exercises registration, replay, generation checks, turnover
and precise retirement against a scripted v5 socket.
