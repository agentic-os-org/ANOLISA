# Run commands with explicit sandbox permissions

[中文版](../../zh/agent-sec-core/sandbox.md)

`agent-sec-cli sandbox run` confines a command and its children to caller-supplied
filesystem and network permissions. It runs locally without `agent-sec-daemon`. The caller
chooses the permissions; the sandbox installs them before starting the command.

Use the [standalone Landlock CLI](landlock.md) for a host capability probe
or to launch a command under a Cedar file policy.

## Requirements

Install the Rust V2 CLI using the [component guide](index.md#installation).
The default Linux backend requires Linux, unprivileged user namespaces, and non-setuid system
bubblewrap with `--bind-fd`, `--ro-bind-fd`, `--cap-add` and `--unshare-user`.
Distribution backports of these options are supported. The statically linked
`linux-sandbox` must be installed beside `agent-sec-cli`. For visible
`execution.deny_paths`, the helper creates a private user and mount namespace
before starting bubblewrap. It uses `open_tree`, recursive `mount_setattr` and
`move_mount` to mark the requested trees noexec. It verifies the resulting
bind mounts inside the sandbox before starting the command. If any prerequisite
is missing, the helper stops without running the command on the host.

On hosts with AppArmor user namespace restrictions, the system bubblewrap
profile must allow namespace setup. If AppArmor denies a bounding set drop,
the helper can continue only with `no_new_privs` enabled. It still clears
all ambient, effective, permitted and inheritable capabilities before launch.
If AppArmor blocks UID mapping or a required noexec mount, setup fails.

On Debian hosts that restrict unprivileged user namespaces, allow the outer
`/usr/bin/linux-sandbox` helper to create its namespace for noexec rules.
If the helper reports `cannot map noexec namespace UID`, check the loaded
AppArmor profiles and kernel audit log. Debian packagers can stage the
AppArmor 4 profile below. It uses `flags=(unconfined)` with one explicit
rule, `userns,`. Set `pkgdir` to the package root.
From `src/agent-sec-core`, run
`make stage-sandbox-apparmor PREFIX=/usr DESTDIR="$pkgdir"`.
The target writes `etc/apparmor.d/anolisa-linux-sandbox`
under that root. Use the distribution's AppArmor tools to load the profile.
Keep the separate bubblewrap policy in place.

## Run a command

On source builds with Landlock support, add `--landlock auto` or
`--landlock required` before `--` on the Linux backend. The default `off`
skips the probe. Both enabled modes add a kernel write ceiling to writable
mounts and the sandbox's private devices. Read visibility, read-only subtrees
(including protected Git metadata), noexec and network isolation still use
the strict sandbox. Existing open descriptors retain their access.

`auto` runs the original strict sandbox when the ABI query reports an
unavailable syscall, a disabled LSM or ABI 1–2. The CLI prints the skip reason
to stderr. `required` stops before starting the command in each case. With ABI
3 or later, both modes require successful rule installation. Other probe errors,
changed objects and setup failures stop execution.

For Cosh all-shell authorization, put a single mode name in `landlock.conf`
beside the installed `permissions.json.template`. A missing file selects
`off` and keeps the previous CLI arguments, so an older CLI can still
prepare the command. Use a root-owned regular file and root-owned parent
directories without group or world write permission. Both fixed and
command-derived permissions use this setting when preparing a new decision.
Upgrade the hook, CLI, daemon and helper together before enabling it.

Before requesting approval in `required` mode, the hook checks that the
kernel will accept another Landlock layer, then installs the planned write
rules in a disposable sandbox. It mounts all host paths read-only so that
preparing mountpoints cannot modify the workspace before approval.
After approval, execution checks the paths and installs the rules again in
the target's sandbox.

The following example permits host reads, writes only to `/tmp/asc-demo`, and
blocks IP networking and direct execution from that directory. The root read
grant is deliberately broad to include runtime dependencies; replace it with
your application's explicit read paths for a restricted workload.

Save this `OsPermissionSet` JSON as `permissions.json` in the directory created
by the commands below:

```json
{
  "version": 1,
  "filesystem": {
    "default": "deny",
    "rules": [
      {"effect": "allow", "path": "/", "rights": ["read"]},
      {"effect": "allow", "path": "/tmp/asc-demo", "rights": ["read", "write"]}
    ]
  },
  "execution": {"deny_paths": ["/tmp/asc-demo"]},
  "network": {"mode": "off"}
}
```

```bash
mkdir -p /tmp/asc-demo
cd /tmp/asc-demo
# Save the JSON above as permissions.json.
agent-sec-cli sandbox run --permissions permissions.json -- /bin/sh -c 'printf "sandbox\n" > report.txt'
cat report.txt
```

`--permissions` is required and reads at most 4 MiB. Put the executable and its
arguments after `--`. The command uses the caller's working directory and
environment; environment names and values must be valid UTF-8.

## Cedar input

The same `--permissions` option also accepts raw Cedar using `seccore.system`
schema revision 3, or the existing `{"language":"cedar","content":{"schema":
{"schemaId":"seccore.system","revision":3},"text":"..."}}` source envelope.
Sandbox permissions do not accept the deployment-only `SecCore::Cgroup` principal.
Format detection uses the contents, not the filename. OS permission JSON retains
its existing behavior. Cedar input does not enable PDP calls or start a daemon.

For example, save the following as `permissions.cedar` after creating `/tmp/asc-demo`:

```cedar
permit(principal, action == SecCore::Action::"file.read", resource);
permit(principal, action == SecCore::Action::"file.write", resource)
when { resource.path == "/tmp/asc-demo" || resource.path like "/tmp/asc-demo/*" };
```

```bash
agent-sec-cli sandbox run --permissions permissions.cedar -- /bin/sh -c 'printf "sandbox\n" > /tmp/asc-demo/report.txt'
```

This example grants broad host reads and disables IP networking. A Cosh invocation
uses the same option followed by `-- cosh`; explicitly include its writable state
paths and `network.use` if its model provider needs networking. Dependencies are
never added automatically.

The conversion produces a coarse permission request, not equivalent enforcement
of every Cedar condition:

- File reads and writes use literal paths, directory-prefix `/*` patterns and
  Boolean combinations. Include both directory equality and its child pattern to
  authorize a complete directory tree. Exact file grants are checked against the
  local object. A read of the cwd alone can create a private directory at its
  canonical path with only separately authorized mounts visible. Other directory
  permissions that differ between the directory and its children are rejected.
- Any allowed write operation (`write`, `create`, `delete`, `rename`, `setattr`)
  maps to `write`, including reads and deletion. A delete-only forbid therefore
  does not remove a write grant when another mutation remains allowed.
- File `context.input.program` equality/inequality conditions are projected across
  matching programs; the resulting access applies to the entire process tree.
  Path exclusions and unconditional forbids remain effective.
- `network.use` maps to whole-network `full` or `off`. With only forbids, no
  positive permission is inferred.
- If invocation rules are present, `file.exec` and `process.spawn` check the
  initial command and its arguments. They do not restrict every descendant launch
  or generate noexec rules. Continue using OS permission JSON for explicit noexec.
  In the PDP flow, these input checks run before the authorization request. They
  are not checked again against a command transformed by an authorized `MODIFY`
  or `STEP_UP` decision; the PDP authorizes that final command, and `STEP_UP`
  additionally requires approval of the returned decision.

Subject-specific rules, advice, unsupported file conditions (such as a particular
chmod mode), arbitrary globs and unrepresentable regions are rejected. Input is
bounded to 4 MiB, 1,024 policies and a region budget that also accounts for condition
size. Distinct path/program limits are checked during collection, before selecting
representatives or evaluating regions. Cedar file-permission path/program literals
are limited to 4,095 UTF-8 bytes. Captured paths and ancestors have a separate 4 MiB total string
budget, checked before copying each distinct path. Intention
candidate envelopes are not permission files: select their Cedar text only after
handling unresolved requirements and candidate validity.

An existing directory write grant covers new files and nested directories within
its subtree, including missing paths explicitly listed in the Cedar input. No
additional `create` permission is required for that existing coarse write grant.

Without that coverage, Cedar permits for `create` on a missing path request
**write access to its existing immediate parent directory**. This intentionally expands access to reads and all
mutations of sibling files and descendants; it does not enforce exact-file or
create-only access. If the immediate parent is missing and no existing writable
ancestor covers the target, preparation fails with the target and parent paths and
`no existing writable ancestor covers the target`. Grant write access to an existing
ancestor directory or create the parent before preparation; the converter never
grants a higher ancestor automatically. Preparation creates no files and pins existing
directories, not nonexistent objects. Dangling symlinks and unrepresentable exclusions
still fail preparation.
Existing-file grants remain exact, and JSON paths must still exist. PDP evaluates
the expanded directory request against unchanged PAP policies; direct `sandbox run`
installs it without PDP authorization.

Preparation retains existing paths, including exclusions, resolves file and directory symlinks (also in intermediate components),
then evaluates and compacts permissions using canonical paths. An allow through an
alias cannot discard a forbid on its target. Readable aliases are retained for the
command; aliases with a writable ancestor are rejected because that ancestor could
retarget the link after installation. Uninstallable overlapping aliases are also
rejected by the backend. Explicit Cedar paths to files with multiple hardlinks are
rejected before compaction, since canonicalization cannot identify their other names.
Whole-subtree exclusions retain explicit deny rules even outside allowed roots;
the PDP preserves these request exclusions and the PEP rejects decisions that
discard them. The backend therefore still rejects hardlinked files inside excluded
directories before execution. A complement such as "everything except `/work`"
continues to use default deny outside its grants, without a root deny that would
also block `/work`.
The initial executable and working directory must match
the captured paths, and captured identities are checked again before execution.

For applications preparing PDP requests, parse the current source with
`asc_pep_runtime::PermissionInput::parse(text)` and pass it as the existing
`PermissionProvider` to `PepRuntime::authorize` or `run`. Both JSON and Cedar
produce `requested_permissions`; the daemon policy still determines the final
`effective_permissions`. The input is not uploaded to PAP as an authorization
policy. Cosh uses the installed default template described below; the internal prepare
entry still accepts per-invocation JSON/Cedar input for permission providers. A changed source affects the next request,
not an already prepared decision or running sandbox.
Both runtime entrypoints call `PermissionProvider::prepare` to bind paths before
execution or authorization. `PermissionInput::resolve` is only a lexical preview;
it does not produce a bound execution plan.

## Permission format

| Field | Behavior |
|---|---|
| `version` | Must be `1`, including rules with subtree exclusions. Unknown versions and fields are rejected. |
| `filesystem.default` | Must be `deny`. |
| `filesystem.rules[].effect` | `allow` or `deny`; deny wins regardless of rule order or a more specific allow. |
| `filesystem.rules[].rights` | A nonempty list of distinct `read` and/or `write` rights. Write includes read, creation, deletion and rename; denying read also prevents write. |
| `filesystem.rules[].excluded_paths` | Optional, deny rules only: existing canonical descendant directories outside this rule's scope. They do not grant access or cancel other denies. |
| `execution.deny_paths` | Mount-level noexec for named files or directory subtrees, including their visible submounts. |
| `execution.cwd_entry` | Optional canonical launch cwd. The Linux helper can create this directory on the private root and mount only separately authorized files there. Requires matching CLI, daemon and helper builds. |
| `network.mode` | `off` blocks IP networking; `full` uses host networking without destination, port or direction filters. |

Paths must be existing, normalized absolute paths, without wildcards, dot
components or a trailing slash except for `/`. Files select one object;
directories select their subtrees. Filesystem rules and their excluded paths
together accept at most 1,024 boundaries. `execution.deny_paths` accepts at most
1,024 entries. The Linux helper also limits the resulting noexec mount plan to
1,024 paths. Each visible subtree restored under an unreadable directory can
add a separate path to that plan. New files can be created
inside a writable directory. Include the executable, loader, libraries, working
directory and application data needed by the command; the runtime adds no grants.
`/proc` and `/dev` are reserved for sandbox infrastructure and cannot be explicit
rule targets.

For session isolation, use `version: 1`, an allow for required runtime reads,
and an explicit read/write allow for the current session. Add a deny with its
current-session exception, for example this filesystem rule:

```json
{"effect":"deny","path":"/sessions","rights":["read"],"excluded_paths":["/sessions/current"]}
```

Create both directories before preparation and run with `/sessions/current` as
cwd. The current session remains writable. Its synthetic parent permits path
traversal but cannot be listed or modified; existing and newly created sibling
sessions remain hidden. Intermediate directories needed to reach a deeper
exception also permit traversal only. Independent denies inside the exception
still apply. Exclusions must be nonoverlapping strict descendants; symlink
boundaries and missing directories are rejected.

When a plan needs synthetic traversal directories below a hidden parent, all
mounted rule paths, the working directory and the resolved executable must use
canonical paths without symlink components. Otherwise preparation rejects the
plan before mounting; use the resolved paths in the permission input. This check
also applies to inputs without `excluded_paths`. The helper creates traversal-only
tmpfs mounts with their final mode and verifies the installed mount destinations
before starting the command. These plans require kernel support for `openat2`
and the `statx` mount-root attribute. A changed or unverifiable destination rejects the launch.

Cedar expresses the same scope using `unless` to exclude the current subtree from
the matching forbid, alongside a permit. A more specific permit cannot override
an unconditional forbid. Input projection and PDP decisions preserve these
scopes. The format remains version 1; rules without exclusions retain deny precedence.
Using exclusions requires a CLI and helper that support `excluded_paths`, plus a
compatible daemon for PDP authorization. Older components reject the unknown field
instead of ignoring exclusions. Before downgrading, stop using policies with
exclusions; an ordinary child allow does not replace an exclusion.

Read-only does not mean non-executable. noexec prevents direct execution through
the named mount; it does not prevent an allowed interpreter reading a script,
execution through another allowed alias, or execution of a copy elsewhere.
Filesystem deny paths must be canonical. The backend rejects symlink deny paths,
overlapping explicitly mounted aliases and hardlinked files in explicitly denied ranges.
noexec paths must also be canonical. Host file permissions still apply.

Write grants restrict paths, not every name of the same file. A pre-existing
hardlink in a writable directory can still modify a file outside the write grants.
The backend leaves writable paths unscanned to preserve startup availability.
When `/` is not writable and the plan has writable paths, each actual strict helper
launch writes one warning to stderr and continues. This boundary notice also
appears when no hardlinks exist; it is not a detection result or a guarantee that
outside file contents are protected. Plan prechecks do not repeat the warning;
read-only plans and plans granting write on `/` do not emit it.

Use independent file copies when content isolation is required. Shared host trees
remain mutable by other host processes; the warning does not prevent concurrent
hardlink creation or directory-entry replacement. Explicit deny checks above
remain enforced and can still reject execution.

## Execution behavior

Both network modes retain process isolation, privilege dropping and base seccomp
restrictions. Socket stdio is rejected; caller-provided terminal, pipe and
regular-file stdio remain communication channels. Other inherited file
descriptors and connections to external Unix sockets are blocked. Local stream
and sequenced-packet Unix socket pairs remain available for child-process IPC.

The CLI returns the target's exit code, or `128 + signal` for a reported signal.
It leaves the caller's signal handling unchanged and provides no execution
timeout or active cancellation API. Installation must finish within 30 seconds
after the helper starts. Preparation or installation failure stops before the
target starts; failure never retries the command outside the sandbox.

Completion of the main command cleans up sandbox descendants. Parent exit
terminates the direct helper and the established sandbox process tree. During
bubblewrap initialization, parent termination can leave an installation child
that has not started the target; this cleanup race remains a known limitation.
See the [execution design](../../../../src/agent-sec-core/docs/design/LINUX_SANDBOX_PEP_DESIGN_zh.md)
for implementation and validation boundaries.

## Docker backend (source Preview)

The opt-in `sandbox run --backend docker --image <pinned-image>` mode requires
Docker Engine; the default Linux backend and its requirements above are unchanged.
The image supplies the trusted base filesystem. Only explicitly allowed host
files/directories are bind-mounted; the working directory must be covered.
Deny rules, noexec and runtime-owned paths are rejected rather than approximated.
Docker accepts OS permission JSON only; raw Cedar and Cedar source envelopes
require the Linux backend and are rejected before invoking Docker. Docker-only
options (`--image`, `--docker-cli`, `--docker-host`, `--memory`, `--cpus`,
`--pids-limit`) are rejected on the Linux backend.

The target program must be an absolute container path. The backend explicitly
overrides the image ENTRYPOINT and uses only the requested arguments; an empty
argument list does not inherit image CMD. Before start it verifies the effective
executable, args, working directory and security options, rejecting extra mounts
including image-declared anonymous volumes. Cleanup also removes the container's
anonymous volumes. The trusted image USER still determines execution identity;
host UIDs are not automatically mapped. Completion requires a stopped container
and matching attach/container exit codes.

Creation enables `--interactive`; before start, `OpenStdin=true` is required.
Foreground attach forwards stdin/stdout/stderr, supporting pipe data, empty input
and terminal line input. EOF reaches the target; no container TTY is allocated.
For example, from an allowed working directory, set `IMAGE` to a cached pinned
image containing `/bin/cat`. Use a `permissions.json` containing only allow rules,
no `/` root mount and an empty `execution.deny_paths`:

```bash
printf 'hello sandbox\n' | agent-sec-cli sandbox run --backend docker --image "$IMAGE" --permissions permissions.json -- /bin/cat
```

It should echo `hello sandbox` unchanged and exit. Do not reuse the Linux example
permissions above with their `/` grant and noexec restriction.

Docker mounts require host root, `CAP_SYS_ADMIN`, and kernel support for
`open_tree`/`move_mount`. Missing capabilities are rejected without automatic
privilege elevation, including typical rootless deployments. Source paths must
not contain symlinks. The backend opens each component and checks authorization
identity on the held FD, then publishes the pinned object under root-owned private
`/run/asc-sandbox-docker` staging. Reads and writes remain live even if the original
path is replaced before start. Staging is not exposed to workloads and subsequent
mount propagation is isolated.
Read-only grants use `--mount ... readonly,bind-recursive=readonly`, requiring
Docker/runtime enforced recursive read-only support (Linux 5.12+). The force
option is verified before start; unsupported deployments fail without falling
back to ordinary `:ro`.

`--docker-host` accepts only a local `unix:///absolute/path`, defaulting to
`unix:///var/run/docker.sock`. The backend verifies endpoint ownership, socket
type and local root dockerd identity, and checks the daemon's staging view.
Remote daemons and unverified proxies are unsupported. Standard systemd socket
activation is cross-checked against the root-owned PID file and dockerd's held
listening FD. Each run uses a protected empty Docker client configuration; all
calls use the same explicit endpoint/config without personal context, proxy or
registry credentials. Images must already be cached; automatic pull is disabled.

Install a custom `--docker-cli` outside writable workspace grants. Its
executable and all directories used to resolve it must be root-owned and
not writable by group or others. If a writable directory shares the CLI's
filesystem, the executable must have a single hard link. The guard rejects
writable mounts that expose the executable or any directory used to resolve
the configured path, including directories containing intermediate symlinks.
This check also covers bind-mount aliases. Foreground attach, inspection and
cleanup use the same open executable.

Build/install also delivers `asc-sandbox-docker-guard`, automatically launched
beside the CLI without setuid or automatic privilege elevation. Library embedders
can pin its installed path with trusted `DockerConfig.guard`. The guard owns
staging/config in an independent process group and records ownership before
create. Pipe EOF signals supervisor loss; cleanup waits for create to settle,
preventing late creation. The parent retains foreground attach terminal/stdio.
Normal return also requires confirmed container deletion. Cleanup retries up to
three times with a 10-second limit per Docker call. Create has a 60-second limit;
unknown creation/deletion retains staging/config and `recovery.json`, reporting
an unknown state. Administrators use the record's `recovery_argv`, confirm create
has settled and the container is absent, then unmount recorded staging paths and
remove those directories. Killing the guard itself, host failure or a persistently
unreachable daemon may still leave resources; these are not successful cleanup.

Network permission `off` maps to Docker `none`; `full` maps to `host`, sharing
the host network namespace.
Both Docker network modes block external Unix sockets, including pathname
sockets inside an allowed directory and abstract sockets in the host network
namespace. Local stream/seqpacket socket pairs remain available; datagram pairs
and compatibility ABIs are blocked. The Docker seccomp profile supports native
x86_64 and aarch64 only. Socket/device/FIFO bind roots and `/run`, `/var/run`,
`/var/lib/docker` targets are rejected. Read-only mounts are not socket API
permissions. These restrictions do not remove the existing shared-file/hardlink
boundary. The Docker mode is not selected by the Cosh authorization hook.

## Use policy authorization

Applications that need authorization use `asc-pep-runtime::PepRuntime` with
`DaemonAuthorizationClient`, then execute through the same backend. The runnable
[`authorized_sandbox` example](../../../../src/agent-sec-core/v2/crates/asc-pep-runtime/examples/authorized_sandbox.rs)
shows preparation, policy warnings before execution or ask, and receipts. The
public execution command remains `sandbox run`; authorization integration uses
the library and daemon RPCs, then the same local execution backend.

Store Cedar policies through the existing `policy create/update` commands. The
policy file is a raw Cedar file, as shown in the [Policy guide](policy-cli.md#cedar-policy-source).
Each successful update is available to the next authorization request.

The daemon enables authorization by default. No separate authorization file or
startup switch is required. An empty applicable PAP policy set returns DENY.
Requested permissions are restricted by Cedar; shared restrictions belong in
PAP-managed policies.

When upgrading, remove `--authorization-config` and its path from the daemon's
startup command, including any systemd drop-in. The old argument is rejected.
The old `environment_permissions` and `ttl_seconds` configuration is no longer read.
Review and migrate required restrictions into Cedar before using the new daemon;
there is no automatic conversion. Reload systemd after editing a unit and restart
the daemon. Upgrade the daemon and its authorization clients together: authorization
requests now carry principal, action, resource and context in a shared PARC envelope;
the previous OS payload is rejected.

Mount-level noexec remains an explicit request restriction in `execution.deny_paths`.
Cedar `file.exec` forbids constrain the initial invocation; they do not replace noexec
mounts for later descendants. Preserve needed noexec restrictions in permission requests.

Requests carry the optional Agent classification in `context.agent.agentType`.
No Agent identity or UID registration is required. The type is caller-supplied,
not authenticated; this stage does not isolate individual Agents by identity.

For `seccore.system` revision 3, PAP stores the original Cedar source. The PDP
loads the statements or fragments selected for Sandbox and evaluates them for
each request using the optional `principal.agentType`. Sandbox
requests omit `ownerUid`, so `principal has ownerUid` evaluates to false.
For example, this rule permits Cosh to launch a process:

```cedar
permit(principal is SecCore::Subject,
       action == SecCore::Action::"process.spawn", resource)
when { principal has agentType && principal.agentType == "cosh" };
```

This rule grants process launch only; add the required file/network policies for
the application. A missing type does not match this condition.
Bare file rules without a subject predicate can be assigned to a process manually. To include a generic file rule in Sandbox decisions, use `principal is SecCore::Subject`. Clients and Cedar policies using the old field spelling `agent_type` must switch to `agentType`.

Each request checks the PAP policy-set generation. Requests for the same generation
reuse the compiled rules. On a cache miss, the daemon selects and loads rules from
a consistent snapshot. The receipt's `policy_version` identifies the request-eligible
source policies by membership, revision, schema and source text. If the current
set cannot be read, validated or loaded, new authorizations fail even if an older
set was cached. Creation, deletion and eligibility changes take effect on the next
request. An empty set denies authorization. Matching forbids override permits
across the whole set. Scope/Binding deployment, pinned revisions and cleanup remain independent.

The old `baseline_policy` and `task_policy` configuration is no longer used. Its
previous intersection semantics must be reviewed explicitly when adapting request
policies: two permit sources in the new set combine grants. Express additional
restrictions as forbids or constrain every applicable permit. Legacy deployment
policies are not rewritten automatically.

The PEP must accept a decision within 60 seconds. Once accepted for that one
invocation, approval waiting, installation and execution do not expire with that
deadline. Policy updates affect subsequent requests; accepted decisions remain
bound to their original command and permissions. Declined or failed invocations
cannot reuse the decision.

`authorization.evaluate` returns ALLOW, DENY, MODIFY, STEP_UP or DEFER; it never
runs the command. STEP_UP requires approval and executes after approval without a
second evaluate. PDP authorizes a transformed command and its permissions within
the same evaluation when the supplied facts are complete. PEP verifies that final
command locally and executes it; DEFER ends the invocation without execution. Narrower effective permissions also produce MODIFY.
Policy `warn` advice adds `warnings` without requiring approval or adding a sixth
decision. The example displays warnings before execution or ask and includes them
in its JSON result. The daemon also records them with the execution receipt.
`authorization.report` records execution results in the existing SQLite/JSONL
security event sinks after checking the decision reference, caller UID and result
consistency. Ack confirms all required writes, not command success; partial writes
can fail reporting. A failed report never reruns a command. Pending decisions are
process-local and lost on daemon restart. Without an authorization configuration
these RPCs return `unavailable`; direct `sandbox run` remains usable.

For DENY, read `Decision.reason` for an explanation. A determining `forbid`
can supply a [message in the PAP policy](policy-cli.md#cedar-policy-source).
The PDP supplies separate explanations for a missing grant and an evaluation
failure. After a valid report, the daemon records `details.denial` on the
`authorization_receipt` event.
Calling `authorization.evaluate` alone does not create a receipt.

To read receipt details with `sec.events.list`, set `include_details: true`.
If you know the `event_id`, `sec.events.get` returns the details directly.
Both methods filter the result by caller role. Local users see `reason_code`,
`message` and any missing `actions` in `details.denial`. Policy administrators
can also inspect `matched_rules` or `failed_rules` alongside `details.policy_version`.
Only root can query events from other UIDs.

When rolling back to a daemon without this field filter, keep the security
event database containing these receipts separate from the older daemon.
Restoring the Policy database alone leaves historical receipts readable.

See the [implementation design](../../../../src/agent-sec-core/docs/design/LINUX_SANDBOX_PEP_DESIGN_zh.md)
for schemas, component responsibilities and validation coverage.

## Enable authorization in Cosh NG

Install the matching Rust V2 runtime and Cosh extension, enable the daemon authorization
configuration above, and activate the extension in Cosh NG. This source revision adds
all-shell authorization; use a build containing this change until it is released.
**Do not enable the Cosh sandbox and tokenless capabilities at the same time.**
If tokenless is active, disable its extension with `/extensions disable tokenless`
before using sandbox authorization. tokenless can rewrite shell commands, and Cosh's
current Hook aggregation can let that rewrite replace the sandbox execution handoff.
This release does not automatically detect or enforce the mutual exclusion.

Enable all-shell authorization with:

```bash
export AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1
cosh
```

The switch defaults off. It accepts `1` / `true` and `0` / `false`, ignoring case
and surrounding whitespace. Invalid values block shell execution with a configuration
error. Off preserves the legacy dangerous-command filtering, sudo handling and sandbox
route. On sends every hooked `shell` / `run_shell_command` call, including
`python3 skill.py` and the original `sudo` command, through policy authorization.
Explicitly prohibited commands can still be blocked first. Native file tools, MCP and
other entry points are outside this Hook's coverage.

In the default `fixed` mode, the RPM core package automatically installs `/etc/agent-sec/sandbox/permissions.json.template`.
No permission-file environment variable or manual copy is needed. Source installation
uses its existing `CONFIGDIR` layout and renders the matching path into the Hook; standard
RPM installation uses the path above. Raw installation uses its owned configuration root,
`/etc/anolisa/sec-core/sandbox/permissions.json.template` by default, and renders the Hook path
with the same layout. The generated path module is installation metadata, not a user override.
The template and its parent directories must be
root-owned, without group/other writes or symlink components. RPM uses `%config(noreplace)`;
source reinstallation preserves existing configuration and its mode.

The default uses the writable roots and Git protection from
[Codex workspace-write](https://learn.chatgpt.com/docs/agent-approvals-security#protected-paths-in-writable-roots):
reads permitted by the running identity, writes under the actual working directory, `/tmp`
and an absolute `$TMPDIR`, and no IPv4/IPv6 network access. Each writable directory keeps
its existing `.git` file/directory read-only, including descendants. A `.git` pointer also
protects its resolved Git directory; this does not scan nested repositories or resolve
`commondir`. No other directory names receive implicit exclusions, and cwd is not rejected
solely because it is `/`, home, or an ancestor of home. PAP/PDP can further narrow the
request or deny it. This default does not isolate secret-file reads, inherited environment
secrets or shared temporary directories.

Protected paths containing symlinks, malformed Git pointers and unusable absolute
`$TMPDIR` values fail closed. Git pointer path whitespace is preserved. These defaults do
not replace policy or imply that the two sandbox backends are identical.

Administrators edit that template to change the default request. Its
`format_version` is `asc.sandbox.permissions-template.v1`; `permissions` contains the
OS permission object above, with `${cwd}` as the only supported leading path placeholder.
`include_tmpdir` enables the specific `$TMPDIR` input from the command environment (empty or
relative values are ignored); `read_only_subpaths` lists directory names checked under each
writable root, with `.git` additionally supporting a pointer file. Missing paths are skipped.
There is no shell evaluation or arbitrary environment substitution. Rust prepare expands and validates
the template per invocation, in memory, before the existing permission provider binds paths.
Changed settings affect later requests, not an accepted invocation. This release does not
invoke intent recognition in fixed mode or publish candidate policies to PAP.

PDP still decides allow, deny, modification or native approval; effective permissions cannot
exceed the request. Approving a command does not enable networking or grant host root.
Unavailable privileges fail inside the sandbox without stripping `sudo`, expanding permissions
or retrying outside isolation. Requests supply `principal.agentType: "cosh"`; Cedar policies must allow this type
and the `/bin/bash -c` invocation. Session IDs do not establish authority. Existing PDP command transformations remain supported;
the Hook itself does not rewrite the original command before authorization.

Missing/invalid/untrusted templates, missing dependencies, unavailable daemon, authorization
timeouts and malformed responses block execution with a visible error. The packaged pre-hook
sets `fail_open=false` and binds `require_output_when_env` to the all-shell switch; keep it
enabled and use the matching Cosh NG build that supports this field. Empty extension output
remains compatible when the switch is off; it blocks when enabled or invalid.
The Hook also checks the host-supplied `COSH_HOOK_EMPTY_OUTPUT_POLICY=block` signal before
authorization. A missing or different value blocks with an upgrade error. This is invocation
metadata, not a user setting: do not export it to make an older host appear compatible.
Builds from this source revision include both sides of this check; a version string alone
cannot distinguish older Preview builds using the same package version.
Capability fingerprints are checked on managed extension installations. Extensions loaded
directly from system directories do not necessarily require renewed consent on upgrade;
that mechanism does not replace the host compatibility requirement.
Cosh NG must block failed PreToolUse hooks, including
spawn errors, crashes, unsuccessful exits, empty/invalid output and timeout. Older hosts that
ignore failures cannot provide this guarantee. Prepare has 55 seconds inside the 60-second
outer Hook budget; finish has 10 seconds inside 15 seconds. The outer timeout kills the process
group. Native ask runs afterwards, outside prepare's deadline. Runtime permission errors are
returned as execution failures; receipt/finish failures report that execution may already have
completed and never rerun the command. Other hooks retain their existing behavior.

Inspect the inherited environment using
`agent-sec-cli capabilities --agent cosh --capability sandbox --output json`.
It reports `all-shell`, `dangerous`, or `blocked` for an invalid switch, and never reads
the template or proves daemon readiness, Hook loading, or host compatibility. Set the switch to `0` before
restarting Cosh to restore legacy filtering. The former permission-file override has been
removed; administrator defaults now belong in the installed template.

### Generate permissions from the current command

Use matching CLI/daemon builds that support `intent.propose_command`, with the
daemon's intent model configured as described in the [Policy guide](policy-cli.md).
Before starting Cosh, select the dynamic source:

```bash
export AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1
export AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE=command
cosh
```

The source accepts exactly `fixed` (the unset default) or `command`. Invalid values
block authorization. These settings only apply when all-shell authorization is enabled;
they do not enable it themselves. The removed `AGENT_SEC_COSH_SANDBOX_PERMISSIONS`
variable has no effect in either mode.

For a Cedar candidate, Hook prepare requests the initial Bash invocation, read
access to the system binary and library directories and loader cache, and the cwd
entry. When the combined Cedar request asks for network access, Hook prepare
also requests read access to existing resolver and NSS files at `/etc/hosts`,
`/etc/host.conf`, `/etc/nsswitch.conf`, and `/etc/resolv.conf`. The baseline
contains read and launch permissions only. Workspace files and output paths
require their own grants. For additional dependencies, set
`AGENT_SEC_COSH_SANDBOX_RUNTIME_PERMISSIONS` to an absolute path to raw Cedar or
a Cedar source envelope with the candidate's schema. Explicit directory grants
cover descendants. Every requested permission is subject to PDP evaluation.

The Hook sends the exact original command, including `sudo`, and canonical cwd
to `intent propose-command --format json`, before sandbox wrapping. It sends no
original user task. Upstream must prepare the task restrictions in PAP and verify
that they enter the current request policy set described above. The daemon no longer
reads the separate authorization configuration or its former `task_policy` selector.
Eligible policies combine permits, so use explicit forbids or constrain all applicable
permits to enforce a task boundary. Merely creating an ineligible policy does not
constrain execution.

The Hook checks JSON `outcome`, independently of the exit code:

- `candidate`: combine Cedar with the launch baseline and
  any supplied preset before conversion, invocation validation and path binding.
  Explicit forbids remain effective.
- An empty candidate requests the baseline plus any explicitly configured preset.
- `needs_clarification`: display the missing information and stop before authorization.
- Unavailable interfaces, malformed responses, conversion failures and timeouts
  block execution without a fixed-permission or unsandboxed fallback. Unknown
  script internals remain caveats and never automatically increase permissions.

Cosh shows a `Requested permissions` summary in the governance notification
when the sandbox allows the command. The approval prompt shows the final
command. Open its details to review the summary and the PDP confirmation
message. A blocked request shows the PDP message. The summary shows paths,
programs, explicit forbids, and supported write-operation and working-directory
conditions from the candidate. Paths under the command's working directory
appear relative to it. An ellipsis marks a truncated path while the other
targets remain visible. If the candidate cannot be summarized, the notification
reports that the summary is unavailable. For a separate diagnostic invocation,
run [`agent-sec-cli intent propose-command`](policy-cli.md) with `--format cedar`
to inspect its Cedar and caveats.

Candidates are requests, never PAP writes. PDP determines `effective_permissions`
from the active policy set, bounded by the requested permissions. The Cedar mapping
limits above still apply: after merging the candidate and runtime preset, existing
directory write covers missing descendants. Otherwise, an allowed `create` for a
missing file requests write access to its existing immediate parent.
PAP must authorize that directory scope; a precise file permit in PAP is not expanded.

Intent generation has a 38-second CLI RPC budget inside a 40-second subprocess
limit. Generation and prepare share 55 seconds inside the 60-second Hook budget.
After a one-second reserve, each local authorization RPC gets up to five seconds.
Without Guardian, each gets at most one third of the remaining budget. With Guardian,
the hook reserves up to a quarter for each of three local calls and gives review
the remaining time, capped at 20 seconds.
Finish uses an eight-second RPC inside
ten seconds and the existing 15-second outer Hook. Native ask and target execution
retain their existing lifecycle.

Each candidate file is private to one invocation (mode 0600) and removed after
prepare, including conversion failures and subprocess timeouts. The daemon keeps
the accepted invocation; approval, execution and finish do not reread the file.
Finish does not require a fixed template in command mode, and receipt failures
never rerun the target. Set the source to `fixed` and ensure the installed template
is valid before restarting Cosh to restore fixed authorization. Automatic
task-policy publication, multi-task routing and AgentSight/Gateway
integration remain outside this feature.

The hook prepares authorization through the private `sandbox hook prepare` entry point.
ALLOW/MODIFY replace the command with its authorized execution entry point; STEP_UP uses
Cosh's native ask by default, and warnings become notifications. The daemon retains the complete
request and decision; the command carries only a decision ID. The accept phase of
`authorization.claim` accepts before expiry. Its execute phase transfers the invocation
once to the same UID without reevaluation. Approval executes the fixed permissions;
rejection abandons the handoff and reports non-execution.

#### Guardian

With matching V2 CLI, daemon and Cosh extension builds, enable all-shell command
permissions as above and configure the daemon's Intent model. Before starting Cosh,
set `AGENT_SEC_COSH_SANDBOX_APPROVAL_MODE=shadow` to observe recommendations or
`auto` to delegate eligible sandbox confirmations. The default `manual` disables
Guardian. Invalid values block command-mode preparation. The capabilities view shows
the literal setting. Switch back to `manual` and restart Cosh to stop review.

Guardian and intent drift share the existing Cosh prompt and Stop hooks. Leave
these hooks installed even when only one feature is enabled. Guardian alone
does not create a drift snapshot or run drift checks. With both enabled, drift
can retain the confirmed session goal while Guardian checks the current message,
including any new restrictions. A short follow-up may need manual confirmation
if it does not establish the required authority.

**Task lifetime** — The local daemon keeps one prompt per UID and session in
memory. The run and working directory must match. A matching Stop or a new
binding releases the previous prompt. If Stop is missing, the task expires after
30 minutes of inactivity. Accepting a matching sandbox command, starting it and
receiving its execution report each refresh the timer. A running command keeps
the task active for up to 24 hours without further activity. After expiry or
daemon restart, eligible commands require manual confirmation until a new prompt.

In `auto` mode a command must wait for the review to finish. A one-time approval
expires if its turn ends, changes or times out before execution. If the CLI loses
the review response, it asks you only after the daemon confirms the switch to
manual approval. Otherwise the command stops.

**Data sharing** — In both opt-in modes the shared hook sends the current user
prompt (up to 4096 UTF-8 bytes) to the local daemon. Binding requires a root-owned
CLI installation without group or other write access and does not call the model.
The prompt and Stop hooks apply the same trust check when only drift is enabled.
If the CLI on `PATH` fails this check, drift can still use a trusted installation
in `/usr/local/bin` or `/usr/bin` without Guardian. If neither qualifies, the hook
reports drift unavailable and keeps manual approval. No input goes to the rejected CLI.
An eligible review may send your prompt, command, shell, working directory, effective
permissions, path aliases and directory scopes to the configured model. These values
can contain sensitive data. Guardian omits file contents and environment values.

Guardian only reviews a pending `STEP_UP`. A policy with `escalate` advice requests
confirmation. A command with explicit additional permissions also requires confirmation
even without advice. Both triggers share one review of the final execution plan.

| Mode | ALLOW or MODIFY | STEP_UP |
| --- | --- | --- |
| `manual` (default) | Execute with final permissions | Ask the user |
| `shadow` | Execute with final permissions | Record a recommendation and ask the user |
| `auto` | Execute with final permissions | Approve once, ask the user or stop on explicit denial |

Guardian cannot override `DENY`, `DEFER`, removed permissions or other hooks.
If a review is unavailable, times out or lacks a matching task, confirmation stays
with the user. Ordinary commands skip Guardian in all three modes.

To check ordinary shell commands against the session task before authorization,
also set `ASC_INTENT_DRIFT_MODE=block` in Cosh. This independent,
[pre-action check](policy-cli.md#pre-action-check) can reject a command before
the PDP. With drift disabled, a plain allow decision does not check task alignment.

**Additional permissions.** Hosts using the command hook can attach
`tool_input.additional_permissions` to a new invocation. The example below requests
write access to an existing output directory.

```json
{"command":"make report","additional_permissions":{"file_system":{"write":["/workspace/out"]}}}
```

On review the model may receive the original command permissions (including launch
dependencies), each explicit request and the final permissions. An added network
request may require reading resolver configuration at launch. The model must
confirm the need and authority for every requested right. Name new files or
directories and the intended operation in your task. A new file grant requires
a matching path and operation extracted from that task alone. Missing evidence
or incomplete per-grant checks leave confirmation with the user. An explicit
refusal stops the action in auto mode.

Use at most 32 entries across `file_system.read`, `file_system.write` and
`network.enabled`. File paths must be absolute, canonical, existing and outside the
filesystem root itself. Directory requests include descendants. Network access applies
to the whole process tree. The active PAP policy set must permit every requested
addition. A partial grant blocks the request. Each invocation needs a new decision.
The hook never edits PAP or automatically replays a failed command. Check for partial
effects before requesting another run. The hook reports a blocked literal redirect
before launch only when the PDP removed write access covering that output and the
final plan still lacks it. Other operations can still fail during execution.

- **User constraints** are checked when the first eligible action needs review. The
  first model call extracts permitted effects and path constraints from the user's
  words. Guardian caches those task constraints after matching the quoted text.
  A missing path list or an unverifiable restriction keeps confirmation manual.
  Each action is reviewed separately against the original request and the same risk
  policy. Both calls share the review deadline and can incur charges. Both can
  misinterpret the same instruction. Use PAP for mandatory restrictions.
- **Local changes** can qualify alongside reads and pipelines. For example, a
  request to save a build summary can justify writing `out/summary.txt`. Review covers
  the entire grant, including descendants of writable directories. Writes must be
  inside the working directory. Write access to that directory itself requires high
  authorization. Guardian assesses the effects of the entire command, including
  pipelines and redirects. A tool name never establishes authorization. Repository
  metadata writes require high authorization and an offline plan. This applies
  to a writable working directory unless the final policy protects its entire
  `.git` subtree against writes. A writable `.git` exposes more than the index.
  Check repository trust, hooks and filters before delegating approvals.
- **Network use** can include multiple visible public HTTPS reads and downloads.
  When the command omits the destination, Guardian keeps the confirmation prompt.
  It does not infer a default package registry. A remote change needs a single
  visible endpoint, high authorization, the exact URL in the prompt and explicitly
  requested non-sensitive literal data. The sandbox's `full` mode allows the entire
  process tree to access the network. The URL check cannot constrain DNS, redirects
  or actual traffic.
- **Automatic approval** requires `auto`, a bounded action aligned with the task,
  low or medium risk, at least medium authorization and a positive recommendation.
  High risk, private data export, ambiguous side effects, transformed commands,
  missing tasks, timeouts and invalid answers keep the native ask. Classification
  can be wrong. Start with `shadow` to compare recommendations with human decisions.

Authorization or handoff failures still block execution. The sandbox receipt records
mode, review outcome and any structured assessment separately from execution.

Sandbox approval shows the final command indented on its own line, followed only
by the resource operations requiring confirmation and their policy messages. The
working directory is not displayed. Read and write use short labels; directory
access includes descendants, and write includes read, create, modify and remove.
Files and directories are distinguished using local path facts; an unavailable
path type is labelled as a path. Excluded subregions remain visible. Automatically
allowed permissions and independent warnings are not expanded in this prompt.
Execution-only confirmation shows the command and reason without resource items.
Approval still accepts the complete fixed invocation once, not individual grants.

Each item uses the matching Cedar `escalate` advice's `message`, preserving its
language. A missing message receives a generic confirmation reason; the machine
`reason` code remains in the decision instead of becoming user-facing prose.
Requirements retained from before a command transformation are labelled as reasons
from the original request, not permissions requested by the replacement command.
Older decisions without item provenance show the command and aggregate reason.
The approval template currently uses Chinese labels; Cosh's `ui.language` does not
translate Hook messages. Full paths and arguments are preserved and control
characters escaped. Cosh controls wrapping and navigation, so long or numerous
items can still exceed its approval panel.

Non-approval sandbox notifications retain their final command and directory because
another Hook may ask while Cosh's main preview shows the internal handoff command.
Warnings remain in decisions, receipts and non-approval notifications. A policy
adjustment without approval still shows the changed permission categories.

A sandbox warning does not itself request approval. Other enabled hooks can still
require it: for example, code-scanner can ask about recursive deletion even when
sandbox-guard allows the command with a warning. Keep those approvals enabled.

The authorization integration targets Cosh NG, which fires PostToolUse after both successful and failed tools.
Configure the sandbox hook as the only hook that rewrites the shell command; in particular,
keep tokenless disabled while using the sandbox capability. Cosh does not enforce this
restriction. If another pre-tool hook blocks the command, Cosh NG
skips execution without notifying the sandbox hook. The next sandbox request in the
same run releases the slot. If the run ends first, the slot remains until the daemon
restarts. A user waiting for approval has no time limit. If a tool times out after claiming its decision and no
executor receipt arrived, the daemon records an unknown outcome and releases its slot.
Daemon restart invalidates in-memory handoffs. Abrupt termination can leave incomplete
handoffs subject to the existing per-UID capacity limit. Receipt failure never reruns a
completed target. Other Gateway/ACP execution paths are outside this integration.

## Sandbox AW Bash calls

One sec-core Provider can sandbox local Shell calls across harnesses. The tool must accept
a string `command` argument, and the AW adapter must support replacing the input of that
same call in `tool.before`.

| Harness and tested version | Native tool | Sandbox coverage |
| --- | --- | --- |
| Hermes 0.23.1, local chat | [`terminal`](../../../../providers/agent-sec-core/examples/aw.hermes-bash-sandbox.yaml) | Eight Linux cases at `129c3a70c`. Native rules that match the original command text can miss it. |
| Pi 1.3.0, SDK worker | [`bash`](../../../../providers/agent-sec-core/examples/aw.pi-bash-sandbox.yaml) | Same Provider and eight cases at `129c3a70c`. The current example runs the built-in tool's native before callback on the original command before contacting the Provider. |
| Qoder CLI 1.1.64 | `Bash` | Ran in two working directories with an earlier Provider build |
| Qoder Agent SDK 1.0.56, worker 1.1.78 | `Bash` | Ran in two working directories with that earlier build |
| Claude Agent SDK for Python 0.2.88, bundled Claude Code 2.1.161 | `Bash` | Ran in two working directories with that earlier build |
| AgentScope 2.0.6 | `Bash` | Ran in two working directories with that earlier build |
| QwenPaw 2.2.2.post1 | `execute_shell_command` | Ran in two working directories with that earlier build |
| OpenClaw, Codex, DeepSeek Harness | Local Shell | Unavailable through this integration. These AW adapters lack same-call input replacement |

The December 8, 2026 Hermes and Pi runs used AW 0.2.4 and AgentSecCore 1.4.0. They covered policy denial,
a required approval that blocked the call, daemon outage, preparation timeout, sandbox startup failure,
cancellation before claim, concurrent permission isolation and expired decisions.
Those runs did not cover the two-step approval flow described below.
At `26bbe7798`, CLI and Provider tests also distinguished a confirmed denial receipt from a
failed receipt acknowledgement. See the [PR validation record](https://github.com/agentic-os-org/ANOLISA/pull/11762).

Build AW with same-call input replacement and use matched AgentSecCore daemon, CLI and Provider builds.
Run the Provider and tool in the same Linux environment and Unix UID. AW starts the Provider in
the bound working directory. The Provider uses that directory to authorize relative paths.
The same Provider configuration can be used from another project. An explicit tool `workdir` must be
an absolute path that resolves to the bound directory. The launcher checks its actual directory
before execution. For Hermes 0.23.1 `chat --oneshot`, set `terminal.cwd` to the literal
`${PWD}` in the Hermes profile and launch AW with `PWD` exported from the project directory.
The internal Gateway resolves this value at startup. If a running Gateway is still bound to
the previous project, AW rejects the session before the tool call.

Enable the daemon's [command intent service](policy-cli.md), and publish policies permitting the
selected adapter type and intended resources. The CLI requests permissions from the original command.
The daemon retains the authorized launch and gives it to the caller once before the decision expires.
The launcher passes the environment it receives from the native tool to the sandboxed Bash.
This preserves the tool's PATH and credential filtering. The executable and its dependencies
must still be accessible under the granted policy. Policy refusal and preparation failures stop
the call. In two-step mode, a `STEP_UP` decision prompts the user once. If the user approves,
AW resumes the same invocation with the pinned plan. The daemon binds that plan to the Unix UID,
execution ID, launch, effective permissions and agent.

If a blocked call's receipt cannot be confirmed, `prepare-shell` exits
with status 74 and the Provider returns `shell_denial_receipt_failed` to the AW Host.
This includes a failed receipt write when the approval queue is full or when a
`granted` request reaches the daemon after the decision has expired.
If `single` mode encounters `STEP_UP` or `granted` mode finds no matching active approval,
`prepare-shell` exits with status 77 and the Provider returns
`shell_approval_not_granted`. The AW Service journal groups Provider errors under
`failure: provider`.

For an integration, `agent-sec-cli sandbox prepare-shell` reads a JSON object on stdin containing
`command`, absolute `cwd`, `agent_type` and a 64-digit hex `invocation_id`, plus an optional
`approval` mode. Without an `approval` mode the original single-step response
`{"decision_id": ...}` is unchanged and only `allow` or `modify` prepares a handoff.
`"approval": "single"` evaluates once, returns the verdict and pins one handoff for `allow` or
`modify`; `step_up` fails without preparing because the legacy single-step path has no native
approval prompt. `"approval": "request"` evaluates once and pins the plan before any approval
prompt: `allow` or `modify` in `verdict` continues without a native ask, `step_up` carries `reason`
and `requested_permissions`, and `deny` or `defer` reports the blocked verdict.
`"approval": "granted"` resumes that same pinned decision only after the native host approved it,
consumes the one-time grant and returns `decision_id` with the original verdict instead of
evaluating again. Under one UID, use the same `invocation_id` for both steps of one call and
a fresh ID for every retry, even after expiry. A duplicate pending request leaves the original
decision intact. The sec-core Provider also sends the optional `input_sha256`,
a 64-digit hex SHA-256 digest of the entire tool input. The original command, canonical working
directory, agent type and digest must match on resume. A mismatch leaves the grant unused.
Communication failures and response ID mismatches remain separate errors. Run
`agent-sec-cli sandbox execute-shell <decision_id>` with the same daemon socket and UID from the
authorized working directory.
If preparation is interrupted after authorization, or the native tool cancels before claiming the
decision, the daemon automatically releases the unclaimed slot at expiry on its next maintenance pass.
Once the launcher claims the decision, a running command can finish after the decision expires.
The daemon tracks the launcher through Linux procfs. If it exits before reporting, the daemon
records an unknown outcome and releases the execution slot. If receipt storage fails, the daemon
keeps the original receipt in memory and retries delivery. A prolonged storage outage can fill
the bounded receipt backlog and prevent new authorizations. The consumed decision cannot start a second execution.
For launchers such as Pi that use Unix socket pairs for standard output, the supervisor relays
stdout and stderr through ordinary pipes. The sandbox never inherits these sockets.
The tool result can include sandbox diagnostics on stderr, such as the hardlink warning
when specific paths are writable.

Configure `sandbox_bash` alone when the entrypoint supports `replace_input` but not `ask`, which
is the default (`bash_sandbox_approval: false`). Single-step authorization evaluates the original
command once, pins one decision ID and rewrites the same call to the sandbox launcher. A `step_up`
cannot be shown by such an entrypoint and fails closed without preparing or executing.

To ask natively before execution, configure two `tool.before` steps and set
`bash_sandbox_approval: true` in the Provider config. The `sandbox_bash_approval` confirm step
reports `ask` with the final command after policy changes. Check the resolved executable path,
all arguments (including `argv[0]`) and the working directory (`cwd`) in the approval text.
The CLI quotes arguments and paths and escapes control characters. It labels a private
working directory even when the approval only concerns network access.

Review the requested permissions as well. Permission to enter a private `cwd` does not grant
read access to the host directory. Only separately authorized host subpaths are visible there.
The permissions list shows the network mode. Each filesystem entry identifies the operation
(enter a private working directory, read or write), the target path and any exclusions.
If an entry cannot fit in the list, the CLI puts the entire entry in the approval text.

The CLI can shorten or omit policy explanations. A missing explanation alone does not block
approval. If the final command, directory and required permissions cannot be shown in full
across both fields, the CLI records non-execution without asking. For Pi, configure the
[approval presenter](../../../developer-guide/en/aw/providers/sec-core.md#bash-approval-display)
to show both fields before enabling this mode.

AW holds the call while the native host asks, and only `allow_once` resumes the same
pinned decision. The `sandbox_bash` wrap step then consumes that one-time approval and returns the
launcher through `replace_input`. A rejected, cancelled, expired or unavailable approval never
reaches the wrap step, so the command does not run. AW does not send the outcome to the
Provider. The daemon keeps each pending `STEP_UP` for up to 300 seconds from preparation.
If the decision expires before resumption, the daemon frees the slot and records non-execution
with `approval: null` because it cannot determine the user's choice. After successful resumption,
the receipt retains `approval: true` even if the launcher fails or never claims the decision.

Each UID has 32 pending slots. When all slots are in use, the daemon closes the new request,
frees its decision slot and records non-execution. Existing prompts remain valid. Wait for a
slot to free up before requesting another approval.
Set `approval_timeout_ms` below 300000 to leave time for the handoff. The Pi example uses 240000.

Both steps share one `match.tools` list. List the Shell tools once with the YAML anchor `&shell_tools`
and reference it in the Provider with `bash_sandbox: *shell_tools`. Use exact selectors. Empty lists and
wildcards fail Provider validation. Set `on_error: block` on every applicable AW `tool.before`
step. For Pi's built-in `bash` with the interactive `pi-worker-approvals` profile, which supports
both `ask` and `replace_input`, put `sandbox_bash_approval` and then `sandbox_bash` last: native
pre-tool scans run first, a native before callback can veto the original command before the
Provider prepares a decision, and `sandbox_bash` must remain the last step that rewrites the
input. For Hermes 0.23.1 local chat, keep the single-step example: its catalog profile supports
`replace_input` but not `ask`. `hermes-gateway-approvals` supports `ask` but lacks
`replace_input`, so compiling the two-step example for either Hermes entrypoint is rejected;
use an interactive entrypoint that supports both effects.

- **Native command rules.** Hermes 0.23.1 local `terminal` checks the launcher command after
  AW replaces the input. A rule that would deny the original command or require approval
  based on its text can therefore miss it. Deployments that depend on these rules should leave
  this step disabled for Hermes. [AW handoff tracking](https://github.com/agentic-os-org/ANOLISA/issues/10744)
- **Hermes tool input PII checks.** A subsequent AW `scan_tool_input` step receives the rewritten
  input. Personal data present only in the original `command` is outside that scan, even
  with `pii.input_mode: block`.
