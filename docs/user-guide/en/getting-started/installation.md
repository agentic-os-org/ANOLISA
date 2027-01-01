# Installation Guide

[中文版](../../zh/getting-started/installation.md)

This guide covers the progressive installation of ANOLISA — from the CLI tool to individual components and adapter setup.

For preinstalled systems, cloud environments, or a container base image, see
[Images and cloud services](images.md).

---

## Step 1: Install the ANOLISA CLI

The `anolisa` CLI is the unified entry point for managing all ANOLISA components.

### Option A: Install script (recommended)

```bash
curl -fsSL https://get.agentic-os.sh | bash
```

The same installer can manage one published component immediately after it
prepares the CLI. Pass the registry name, backend, and scope. Raw is the
default backend. On Alibaba Cloud Linux 4, install cosh-ng through the RPM
backend so dnf selects the matching system libraries:

```bash
curl -fsSL https://get.agentic-os.sh | bash -s -- --component cosh-ng --backend rpm --install-mode system
export PATH="$HOME/.local/bin:$PATH"
```

`--cosh-ng` is shorthand for `--component cosh-ng`. Component, backend, and
platform checks remain owned by the CLI, so the installer does not maintain a
second component allowlist. In explicit system mode, the script uses `sudo`
only for the component action; the CLI remains in the current user directory.
Without `--install-mode`, scope follows the normal ANOLISA euid default.

The script installs the CLI to `~/.local/bin` by default, but the shell runs
the first `anolisa` found in `PATH`. If an older npm or Homebrew installation
comes first, the installer reports both paths and versions and exits without
printing `done`. It never removes another channel's files. Put the standalone
installation first and refresh the current shell:

```bash
export PATH="$HOME/.local/bin:$PATH"
hash -r
```

Persist that `export` in the profile read by Bash or Zsh. Fish users can run
`fish_add_path --move "$HOME/.local/bin"`. To remove the older installation instead,
use its owner: `npm uninstall -g @anolisa/cli` or `brew uninstall anolisa`.

### Option B: YUM (Alinux)

```bash
sudo yum install anolisa
```

After installation, verify:

```bash
anolisa --version
```

Before installing a component that uses the current raw package contract,
update an older CLI through the tool that owns it:

```bash
# CLI installed by get.agentic-os.sh
anolisa update self

# RPM-owned CLI
sudo anolisa update self
```

AgentSecCore requires `anolisa` 0.2.17 or later. The CLI reports an update hint
and stops before changing the host when it cannot safely read a package
contract.

---

## Step 2: Environment Detection

Run the environment check to identify your system capabilities:

```bash
anolisa env
```

This displays:
- OS and architecture
- Available filesystems (btrfs for ws-ckpt)
- FUSE availability (for skillfs)
- Installed Agent runtimes (cosh-ng, OpenClaw, Hermes)
- Kernel features (eBPF for agentsight)

---

## Step 3: Install Components

Install components individually based on your needs:

```bash
anolisa install <component>
```

### Available Components

| Component | Description | Supported modes |
|-----------|-------------|-----------------|
| `cosh-ng` | AI-native terminal and deterministic Agent runtime (experimental) | system (Linux), user or system (macOS 11+ (arm64 / x86_64)) |
| `os-skills` | System management and DevOps skills | user, system |
| `tokenless` | Token optimization (compression) | user, system |
| `ws-ckpt` | Workspace checkpoint/rollback | **system** |
| `skillfs` | FUSE virtual skill filesystem | **system** |
| `agent-memory` | MCP-based persistent memory | user, system |
| `agentsight` | eBPF tracing and dashboard | **system** |
| `sec-core` | Local security runtime, scanners, and adapters | **system** |
| `ktuner` | Deterministic kernel-tuning engine for agents | **system** (RPM, Linux x86_64) |

> **Note**: System-only components require `sudo` and an explicit system scope:
> ```bash
> sudo anolisa --install-mode system install agentsight
> ```

On Alibaba Cloud Linux 4, install cosh-ng from the RPM backend in system mode,
then start the terminal with `cosh`:

```bash
sudo anolisa --install-mode system install cosh-ng --backend rpm
cosh
```

The public installer combines CLI bootstrap and component installation:

```bash
curl -fsSL https://get.agentic-os.sh | bash -s -- --component cosh-ng --backend rpm --install-mode system
export PATH="$HOME/.local/bin:$PATH"
```

On macOS 11+ (arm64 / x86_64), the cosh-ng raw package has a separate user-scope contract:

```bash
curl -fsSL https://get.agentic-os.sh | bash -s -- --component cosh-ng --backend raw --install-mode user
export PATH="$HOME/.local/bin:$PATH"
```

Use the component name `sec-core` with the ANOLISA CLI. The Alinux RPM keeps
its package name `agent-sec-core`:

```bash
sudo anolisa --install-mode system install sec-core

# If you install the RPM directly, let ANOLISA track it before adapter setup
sudo yum install anolisa agent-sec-core
sudo anolisa --install-mode system adopt sec-core
```

Continue to [Step 4](#step-4-adapter-setup), then run
`anolisa adapter enable sec-core <framework>` as the user who owns the target
Agent configuration.

### Install All Components

```bash
anolisa install --all
```

### YUM Alternative (Alinux)

For each component, you can also use YUM. Install the system CLI in the same
transaction so sudo can find it without relying on a user-local PATH. A direct
RPM installation does not create an ANOLISA state record, so adopt it before
using lifecycle or adapter commands:

```bash
sudo yum install anolisa <rpm-package>
sudo anolisa --install-mode system adopt <component>
```

---

## Step 4: Adapter Setup

Adapters bridge components to specific Agent frameworks. Enable an adapter after installing the component:

```bash
anolisa adapter scan
anolisa adapter enable <component> [framework]
```

### Examples

```bash
# Tokenless hook for cosh
/usr/share/tokenless/scripts/install.sh --cosh

# Tokenless plugin for OpenClaw
/usr/share/tokenless/scripts/install.sh --openclaw

# ws-ckpt plugin for OpenClaw (requires OpenClaw >= 2026.2.13)
ws-ckpt plugin install --runtime openclaw

# ws-ckpt plugin for Hermes
ws-ckpt plugin install --runtime hermes

# AgentSecCore plugin for OpenClaw
anolisa adapter enable sec-core openclaw
```

The system installation owns the component files. Adapter enablement runs as
the user who owns the target Agent configuration, so it does not need `sudo`
for a normal user-scoped framework installation.

---

## Step 5: Start Long-running Services

Installing a component and starting its resident service are separate actions.
AgentSight installs `agentsight.service` and its enforcer dependency without
enabling either unit. Start the main unit when the machine is ready to collect
events:

```bash
sudo systemctl enable --now agentsight.service
sudo systemctl status agentsight.service
```

The main unit runs eBPF tracing and the Dashboard together as root and keeps its
data private under `/var/log/sysak/.agentsight`. Use `sudo` for commands that
query service data. For foreground troubleshooting, stop the unit first, then
run the tracer and server as root in separate terminals:

```bash
sudo systemctl stop agentsight.service

# Terminal 1
sudo agentsight trace

# Terminal 2
sudo agentsight serve
```

---

## Step 6: Verify Installation

Check the status of all installed components:

```bash
anolisa status
```

Run the built-in diagnostic:

```bash
anolisa doctor
```

---

## Uninstallation

Remove a specific component:

```bash
anolisa uninstall <component>
```

The public installer also accepts an installed component name for removal. It
refreshes the stable CLI first, then delegates to `anolisa uninstall`:

```bash
curl -fsSL https://get.agentic-os.sh | bash -s -- --component cosh-ng --install-mode system --uninstall
```

There is no batch uninstall command. List the installed records, then remove
each intended component explicitly so its authority and package-removal policy
are reviewed independently:

```bash
anolisa list --installed
anolisa uninstall <component>
```

---

## Upgrade

Update a specific component:

```bash
anolisa update <component>
```

Update a selected component and the script-installed stable CLI together:

```bash
curl -fsSL https://get.agentic-os.sh | bash -s -- --component cosh-ng --install-mode system --upgrade
```

Update all installed components:

```bash
anolisa update all
```

`update all` updates recorded components but not the CLI binary. Use
`anolisa update self` for a script-installed CLI or `sudo anolisa update self`
for an RPM-owned CLI.

A script-installed CLI keeps the component integration contracts in
`share/anolisa/components/` next to its `bin/` directory. `anolisa update self`
replaces those contracts together with the CLI and restores the previous files
when the update fails. It refuses to overwrite a contract owned by an RPM
package; upgrade that package first.

The updater in `anolisa` 0.5.1 and earlier replaces only the programs and leaves
the old contracts in place. After updating from such a version, run the install
script once more so the contracts match the new CLI. Set the same
`ANOLISA_INSTALL_DIR` if you used one for the first installation:

```bash
curl -fsSL https://get.agentic-os.sh | bash
```

### Retiring anolisa-system-helper

Older releases provided `anolisa system setup`, which copied the CLI binary to
a separate root helper executable and enabled `anolisa-system-helper.service`.
Upgrading the CLI does not remove that helper or its systemd unit, and
`anolisa system teardown` has been removed.

On Linux hosts where `anolisa-system-helper.service` was previously set up,
inspect the installed unit first to find both the unit file (`FragmentPath`)
and the helper binary path in `ExecStart` (setup allowed `--helper-path` to
override the default `/usr/local/libexec/anolisa/anolisa-system-helper`):

```bash
systemctl show -p FragmentPath -p ExecStart anolisa-system-helper.service
```

Stop and disable the service, remove the unit file reported by `FragmentPath`
(default `/usr/local/lib/systemd/system/anolisa-system-helper.service`),
reload systemd, and remove the helper binary from `ExecStart` along with the
retired `/etc/anolisa/sandbox.toml` config and `/run/anolisa/system-helper.sock`
socket file if present (leave `/run/anolisa` itself intact because other
components such as `agent-memory` use it):

```bash
sudo systemctl disable --now anolisa-system-helper.service
sudo rm -f /usr/local/lib/systemd/system/anolisa-system-helper.service
sudo systemctl daemon-reload
sudo rm -f /usr/local/libexec/anolisa/anolisa-system-helper \
  /etc/anolisa/sandbox.toml \
  /run/anolisa/system-helper.sock
```

Replace the unit and helper paths above with the paths reported by
`systemctl show` if your host used a custom `--prefix` or `--helper-path`.
Verify cleanup with `systemctl status anolisa-system-helper.service`, which
should report that the unit could not be found.

---

## Container health

Images built from `distribution/docker/Dockerfile.alinux` probe AgentSight's loopback
`/health` endpoint every 30 seconds, after a 30-second startup grace period.
Three consecutive failures mark the container unhealthy. The probe emits JSON
with `ready`, `degraded`, or `blocked` status in Docker's health log.

AgentSight is optional by default: an unavailable HTTP service reports
`degraded` and exits successfully so shell-only containers remain usable.
Set `ANOLISA_REQUIRE_AGENTSIGHT=1` to make the HTTP service required; its loss
then fails the health check. `ANOLISA_AGENTSIGHT_PORT` selects the probe port
(default `7396`) and must match the separately configured server port.
Invalid settings always fail the check. Requests use a two-second socket
timeout, a four-second total deadline and a 64 KiB response limit.

Run `python3 /usr/local/lib/anolisa/healthcheck.py` inside the container to
inspect the same JSON directly. This check verifies HTTP availability only;
it does not certify eBPF attachment or event capture. It does not wait before
starting the main command, restart services, or change signal forwarding.
Use Docker's `--no-healthcheck` to disable this probe.

## Next Steps

- [anolisa CLI Reference](anolisa-cli.md)
- [cosh-ng Quick Start](../cosh-ng/index.md)
- [Troubleshooting](troubleshooting.md)
