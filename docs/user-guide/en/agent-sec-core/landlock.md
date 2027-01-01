# Use the standalone Landlock CLI

[中文版](../../zh/agent-sec-core/landlock.md)

Use `agent-sec-cli landlock` to verify a Linux environment or apply a Cedar
file policy before starting a command. The standalone launcher applies Landlock
to the command and its descendants. The [sandbox runner](sandbox.md) uses
`sandbox run --landlock` to add a kernel write ceiling to its sandbox.

## Requirements

Use a [Linux Rust V2 source build](../getting-started/building.md) whose
`agent-sec-cli landlock --help` lists `--probe`. Run the probe as the workload
user, in the host or container that will run the workload. The kernel must
enable the Landlock LSM and allow its syscalls. The probe needs a writable
temporary directory (`TMPDIR` when set). It runs without root or a daemon.

The probe and best-effort launch accept Landlock ABI 1 or newer. Strict
policy checking and launch require ABI 3 or newer. The CLI selects filesystem
rights through ABI 5. The running kernel reports the ABI at runtime.

## Probe Landlock on a host or container

```bash
agent-sec-cli landlock --probe
```

The probe takes no policy or target program. It installs a test ruleset in a
worker thread and checks that operations succeed on their granted paths and
fail with `EACCES` on ungranted paths. It emits one JSON record on stdout.
Exit status `0` means installation, the applicable checks and cleanup succeeded.
A probe failure returns `1`.

| Field | Meaning |
| --- | --- |
| `version`, `operation` | Report format version and the operation name `probe`. |
| `kernel_abi` | ABI returned by the running kernel, or `null` when the query fails. |
| `installation` | `installed` confirms kernel installation. Earlier failures leave `not_attempted`. A ruleset setup or application failure reports `failed`. |
| `handled_access` | Rights installed in the test ruleset. The ruleset denies these operations by default and grants them through path rules. |
| `verified_access` | Operations tested both ways. The probe checks reads (`read_file`), writes (`write_file`), regular-file creation (`make_reg`), file removal (`remove_file`), including denial in a writable directory, and truncation (`truncate`) when supported. |
| `skipped_access` | Tested operations unavailable on the running ABI. ABI 1 and 2 list `truncate` here. |
| `allowed_read`, `blocked_read_errno` | `true` and `13` mean the granted file returned the expected contents and the other file returned `EACCES`. |
| `error` | `null` on success. Otherwise it contains `stage`, `message`, and `errno` when available. Operation failures identify the right in `access`. A cleanup failure includes `fixture_path`. |
| `cleanup_error` | Present when cleanup also fails after a primary error. It includes the cleanup error and `fixture_path` so you can locate the leftover fixtures. |

For example, `execute` in `handled_access` means the probe installed execution
control. Consult `verified_access` for the operations the probe exercised.

### Filesystem rights

| Right | First ABI | What Landlock can allow or deny |
| --- | --- | --- |
| `execute` | 1 | Run a file as a program. |
| `read_file` | 1 | Open a file for reading. |
| `read_dir` | 1 | Open a directory for reading or list its entries. |
| `write_file` | 1 | Open a file for writing. A ruleset that handles `truncate` also checks that right for `O_TRUNC`. |
| `truncate` | 3 | Change a file's length or clear it with `O_TRUNC`. |
| `remove_dir` | 1 | Delete an empty directory or remove its old name during a rename. |
| `remove_file` | 1 | Unlink a file or remove its old name during a rename. |
| `make_char` | 1 | Add a character device node. |
| `make_dir` | 1 | Add a subdirectory. |
| `make_reg` | 1 | Add a regular file. |
| `make_sock` | 1 | Add a pathname Unix-domain socket. |
| `make_fifo` | 1 | Add a named pipe. |
| `make_block` | 1 | Add a block device node. |
| `make_sym` | 1 | Add a symbolic link. |
| `refer` | 2 | Move or hard-link an entry across directories, subject to the other source and destination rights. |
| `ioctl_dev` | 5 | Issue device-specific `ioctl` operations on character and block devices. |

The `make_*` rights also govern adding a destination entry when renaming or
hard-linking the corresponding object type, where applicable. See the [Linux
filesystem rights](https://docs.kernel.org/6.6/userspace-api/landlock.html#filesystem-flags)
and [device ioctl support](https://docs.kernel.org/6.10/userspace-api/landlock.html#ioctl-support).

## Check a Cedar policy before launch

Run these commands from the directory containing your `policy.cedar`, with
the executable you intend to run after `--`. The example uses `/bin/true`.

```bash
agent-sec-cli landlock --check --policy policy.cedar -- /bin/true
agent-sec-cli landlock --check --best-effort --policy policy.cedar -- /bin/true
```

`--policy` also accepts inline Cedar text or a Cedar source envelope as one
argument. For example, to check a policy that allows reads across the filesystem,
run the following command.

```bash
agent-sec-cli landlock --check --policy 'permit(principal, action == SecCore::Action::"file.read", resource);' -- /bin/true
```

Use a file for large policies or to keep policy text out of process arguments.
Prefix a filename that looks like inline policy text with `./`.

`--check` rehearses projection and kernel installation without executing the
target. Its JSON lists the proposed path grants in `projected` and the
projection outcomes in `diagnostics`. Exit status `0` confirms successful
installation for the check. Rejection exits with `1` and reports
`error.stage`. Review diagnostics before relying on a best-effort result.
To run the target, omit `--check`. For supervised launch, `--status-fd FD`
writes newline-delimited reports to an inherited pipe. Read through EOF to
receive any later exec failure.

If a grant path crosses a symbolic link such as `/bin` on some systems, strict
mode rejects it. `--best-effort` skips that grant without following the link,
records a `skipped_grant` diagnostic and installs the remaining rules. It also
skips unsupported character devices such as `/dev/urandom`. The existing
`/dev/null` grant remains supported. If no grants remain, handled rights
stay denied. An installed ruleset can still
prevent the target from running. Use the real directory path when you intend
to grant access there.

### Execution rules

Use static Cedar `file.exec` rules to authorize exact executable paths or
directory trees. Include the target and any executables it needs, including
its interpreter when applicable. The rules apply to the target and its
descendants. An authorized interpreter can read a script as input when its
read access allows that operation.

For each directory tree, include both the directory and its descendants in
the same rule, as in `resource.path == "/usr" || resource.path like "/usr/*"`.
The policy printed by `agent-sec-cli policy default` uses this form for
`/bin`, `/usr`, `/lib` and `/lib64`. It grants no execution under `/tmp`.
In best-effort mode, review the diagnostics before running a workload.
The default policy also contains read restrictions that Landlock cannot
fully enforce, including patterns for private keys.

Argument and working-directory predicates require runtime authorization.
Strict mode rejects an applicable execution statement it cannot project.
`--best-effort` keeps execution under Landlock and withholds unprojectable
execution grants. If an execution restriction cannot be projected, it
withholds all execution grants. A policy with no applicable execution
statements preserves the workload's existing execution access.

### Launch errors

If the executable lacks an effective `file.exec` grant, the launcher names
the path and suggests using an authorized program. When a matching Cedar
`forbid` excludes that executable, its optional `@message` can explain why.
For example, on a host where `/usr/bin/true` is a regular executable, run

```bash
agent-sec-cli landlock --policy '@message("Use the approved tool.") forbid(principal, action == SecCore::Action::"file.exec", resource is SecCore::File) when { resource.path == "/usr/bin/true" };' -- /usr/bin/true
```

```text
agent-sec-cli: [Landlock] Cannot execute /usr/bin/true: Permission denied (os error 13). Cedar explicitly forbids file.exec. Use the approved tool.
```

If execution is already granted, check the interpreter and file permissions.
For policy errors, check that grant paths exist. The existing JSON report
carries the same hint in `error.message`. With Sandbox in `required` mode,
startup requires an enabled Landlock ABI 3 or later. If Cosh inherits too
many Landlock layers, the Shell tool returns this message before the command runs.

```text
Blocked by hook: [Landlock] Sandbox startup blocked: ruleset layer limit reached. Reduce nested Landlock sessions.
```

Start Cosh from a session with fewer nested Landlock launchers. These hints
cover startup only.
