# OS Skills

OS Skills is a system management and DevOps skill library for AI Agents. It provides pre-built skills that enable Agents to perform common system administration and automation tasks.

---

## Overview

OS Skills covers three main areas:

- **System Administration** — user management, service control, package operations, filesystem tasks
- **Cloud Integration** — cloud resource queries, instance management, network configuration
- **DevOps Automation** — CI/CD pipeline management, container operations, deployment workflows

---

## Installation

```bash
anolisa install os-skills
```

Source installation requires Python 3.6 or newer and GNU Make. The release
catalog selects the default collection; the installer uses only the Python
standard library. From a source checkout, install the collection for cosh:

```bash
make -C src/os-skills install
```

If `python3` is unavailable or too old, pass `PYTHON3=/path/to/python3` to the
same command. Installation checks the interpreter before changing files.

For a regular user, this keeps the existing `~/.copilot-shell/skills/`
directory; root installs to `/usr/local/share/anolisa/skills/`.
`AWPRJ` defaults to `anolisa` for system resources and can be overridden.
Use `SKILLS_DIR=/absolute/path` to select another collection directory;
use the same value when uninstalling. Start a new cosh session and run
`/skills` to check the installed collection.

`INSTALL_PROFILE=user` derives its default paths from `HOME`; when `HOME` is
unset, empty, relative or `/`, the install fails instead of writing under `/`.
Pass `PREFIX`, `DATADIR` and `SKILLS_DIR` explicitly to install without a home
directory.

Local system copies take precedence over RPM copies in
`/usr/share/anolisa/skills/` when their skill names match. Use one delivery
method for the collection; when managing an older source installation,
set `SKILLS_DIR` to its original directory.

`make uninstall` removes only the skill directories recorded by
`make install` in `<datadir>/anolisa/components/os-skills/install-manifest`.
A collection without that manifest is left untouched and the target exits
non-zero, so it never removes a same-name skill directory that os-skills did
not install. `make install` follows the same rule in the other direction: a
same-name directory it did not create is refused unless you pass
`REPLACE_UNOWNED=1`, which replaces it and records it for later removal. Only
`1` enables this; `0` or an unset value keeps the refusal, and any other value
is rejected before anything changes. An
installation made before the manifest existed therefore needs one
`REPLACE_UNOWNED=1 make install` before it can be removed. Recorded directories
are managed as a whole and replaced on every install, so keep personal files out
of them and give your own skills a different name. If an install fails or is
interrupted, it puts the previous skills back and leaves the manifest unchanged.
An interruption after the manifest has recorded the new skills keeps them
installed instead and asks you to run `make install` again to finish.
When it cannot undo a step, for example because the collection directory
became read-only, the error names what is left: a new copy it could not remove,
or the `.os-skills.*/.old` directory that still holds a previous skill. Names
recorded by earlier installs stay in the manifest, so a skill dropped from a
newer release is removed as well. RPM installations are removed by the package
manager and raw
`anolisa install` deployments by `anolisa uninstall os-skills`, not by
`make uninstall`.

A receipt belongs to a single collection: `make install` refuses a directory
that the receipt does not record, and `make uninstall` removes the receipt
together with the skills, so pass a separate `MANIFEST=` for each collection
you keep. Uninstalling one collection keeps the receipts and shared component
metadata of the others.

---

## Quick Start

Once installed, OS Skills are available to any ANOLISA-compatible Agent runtime. The Agent can invoke skills via natural language:

```
> "Check disk usage on all mounted filesystems"
> "Restart the nginx service"
> "Show running containers and their resource usage"
```

To locate the ANOLISA handbook after a user install, run:

```bash
python3 ~/.copilot-shell/skills/anolisa-guide/scripts/check_docs.py
```

On success, the last line is the directory to read. If a refresh fails, the
guide looks for `reference/` in its own installation. If you set `SKILLS_DIR`,
run the script from that collection instead.

---

## Reuse an existing OpenClaw installation

Before configuring an existing OpenClaw installation, check its dependencies:

```bash
python3 ~/.copilot-shell/skills/install-openclaw/scripts/install_openclaw.py \
  --skip-install-openclaw --precheck-only
```

When installation is skipped, starting Gateway or installing the DingTalk plugin
requires an existing OpenClaw CLI. A missing CLI stops the precheck before model
pre-flight or configuration changes. To generate configuration only, combine
`--skip-install-openclaw` with `--skip-gateway` and omit
`--install-dingtalk-plugin`. In this mode the dependency precheck skips local
commands and installation privilege checks. The model pre-flight still runs
before writing unless you pass `--skip-preflight`. You can also use `--dry-run`
without the CLI.

Local installers take turns reading, merging and writing the OpenClaw
configuration. On POSIX systems, this also applies to different config files
in the same directory. After about two seconds of contention, the waiting
installer exits with `OpenClaw config busy` without writing the config or its
backup. Wait for the other installer to finish, then retry the same command.
This coordination does not cover manual edits or Gateway operations.

---

## Kernel development setup

On Debian or Ubuntu, run these commands from the repository root to prepare
for module development. The installer updates the apt package index and
installs the headers for the running kernel.

```bash
sudo bash src/os-skills/devops/kernel-dev/scripts/install-deps.sh
bash src/os-skills/devops/kernel-dev/scripts/check-env.sh
```

The check uses `dpkg-query` and shows `All dependencies are installed!` on
success. Installed packages on hold count as present if dpkg reports no
error. Leave the hold in place. If apt cannot find matching headers,
get them from the kernel provider. Run the check again before you build
a module.

For an upstream kernel build, `build-kernel.sh upstream` installs its own
build dependencies. If the package index update or installation fails,
the script stops before compilation. The SRPM workflow requires Alinux4.

From a source checkout on Alinux4, run the kernel development setup script:

```bash
sudo bash src/os-skills/devops/kernel-dev/scripts/setup.sh
```

If the common dependency installation fails, setup writes an error to stderr
and exits with status 1. It skips the kernel-package installation and does not
report a ready development environment, even if GCC and the kernel build tree
already exist. Resolve the package installation failure before rerunning the
script; packages installed before the failure are not automatically rolled back.

---

## Skill Categories

### System Administration

| Skill | Description |
|-------|-------------|
| `disk-usage` | Check filesystem disk usage |
| `service-ctl` | Start/stop/restart system services |
| `process-mgmt` | List and manage processes |
| `user-mgmt` | User and group management |
| `package-ops` | Package install/remove/query |

### DevOps Automation

| Skill | Description |
|-------|-------------|
| `container-ops` | Docker/Podman container management |
| `log-analysis` | Search and analyze system logs |
| `network-diag` | Network diagnostics (ping, traceroute, port check) |
| `cron-mgmt` | Cron job management |

---

## Usage with Agent Runtimes

OS Skills integrates with cosh and other ANOLISA-compatible runtimes automatically. Skills are discovered at startup and made available to the Agent's tool inventory.

```bash
# Verify skills are loaded
anolisa status os-skills
```

---

## Configuration

Configuration file: `~/.config/os-skills/config.toml`

```toml
[skills]
# Enabled skill categories
enabled = ["system", "devops"]

[safety]
# Require confirmation for destructive operations
confirm_destructive = true
```

---

## OpenAI-compatible OpenClaw preflight

The OpenClaw installer validates both `anthropic-messages` (the default) and
`openai-completions` before writing configuration or starting Gateway:

```bash
python3 SKILL_DIR/scripts/install_openclaw.py --billing payg \
  --api-key-env BAILIAN_API_KEY --provider-api openai-completions \
  --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 --model-id "$OPENAI_MODEL"
```

Replace `SKILL_DIR` with the installed `ai/install-openclaw` directory and set
`OPENAI_MODEL` to a model accepted by your configured endpoint. Supply the
complete compatible API base with `--base-url`. This protocol selection does
not replace the billing plan's default Base URL. The check appends
`/chat/completions` to the base path, preserving query parameters, and accepts
an already complete endpoint without duplicating the path. It sends a Bearer
API key and a user `ping` message with `max_tokens: 1`, using
`--preflight-timeout` (default 20 seconds). HTTP/authentication/network failures
stop before config writes and reuse the existing provider diagnostics.
Use the final HTTPS endpoint. The compatible preflight warns for plaintext
HTTP and stops on redirects.

`--skip-preflight` explicitly defers endpoint validation. Unsupported provider
protocols retain the existing skip notice. `--dry-run` still performs the
preflight unless it is skipped, while `--precheck-only` performs local checks
without a model request. Endpoints must accept the standard chat request.
Models requiring additional provider-specific parameters need validation
through their own supported configuration.

---

## See Also

- [anolisa CLI](../getting-started/anolisa-cli.md)
