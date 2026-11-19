# Workspace Checkpoints (ws-ckpt)

[中文版](../../zh/ws-ckpt/index.md)

ws-ckpt provides copy-on-write workspace checkpoint and rollback for AI Agents. It uses filesystem COW (Copy-on-Write) snapshots to support safe experimentation and recovery; operation latency depends on the filesystem, workload, and host environment.

## Overview

When AI Agents modify code, configurations, or data files, mistakes can be costly. ws-ckpt allows Agents (and users) to:

- Create COW snapshots before risky operations
- Roll back to a previous checkpoint when needed
- Compare differences between checkpoints
- Auto-checkpoint via native plugins or the AW ws-ckpt Provider

## Prerequisites

- Linux (x86_64 or aarch64).
- A btrfs workspace volume for native COW snapshots, or another filesystem on which ws-ckpt creates a btrfs loop image.
- OpenClaw >= 2026.4.24 or Hermes only if you use the Agent plugin; CLI use does not require either runtime.

**Choose the workspace before initializing it.** Do not use `/`, a path inside the
daemon's mount_path, or an active mount point. For plugins or AW, do not protect the
Agent startup directory or any parent directory. Unmount nested mounts before
initializing; see [workspace path constraints](troubleshooting.md#important-notes).

## Installation

With the anolisa CLI already installed, install ws-ckpt system-wide:

```bash
sudo anolisa --install-mode system install ws-ckpt
systemctl status ws-ckpt.service
ws-ckpt status
```

Confirm the service is running and the CLI can contact the daemon before
continuing. Other installation methods, RPM package selection, and verification
are in [Installing ws-ckpt](installation.md).
If startup fails, see [Recovery and troubleshooting](troubleshooting.md#service-startup-failures).

## Quick start with the CLI

Replace `/home/user/projects/my-project` with an existing directory you want to
protect that contains at least one file. Initialization moves the original directory aside and prepares a managed
workspace; try this with a recoverable copy first. Follow these numbered steps
in order; the [CLI reference examples](cli-reference.md#examples) are independent.

### 1. Initialize the workspace

```bash
ws-ckpt init -w /home/user/projects/my-project
```

### 2. Create and list a checkpoint

```bash
ws-ckpt checkpoint -w /home/user/projects/my-project -m "before changes"
```

**Continue only if the command exits 0 and its receipt confirms a snapshot was
created (`Checkpoint created: <id>`).** If creation fails or reports `Empty workspace, no snapshot created.`,
stop; fix the cause and retry before listing, previewing, or rolling back.
An existing snapshot in the list is not proof that this attempt succeeded.

Replace the placeholder below with the ID from this successful receipt. Keep
`SNAPSHOT_ID` in the same shell for all subsequent commands; after retrying,
update it from the new receipt.

```bash
SNAPSHOT_ID='<snapshot-id-from-successful-receipt>'
ws-ckpt list -w /home/user/projects/my-project
```

Confirm that exact ID appears in the listing before modifying workspace files.

### 3. Preview a rollback

```bash
ws-ckpt rollback -w /home/user/projects/my-project -s "$SNAPSHOT_ID" --preview
```

The preview reports file changes without applying them.
**Actual rollback discards workspace changes made after that checkpoint.** Only
if you want to restore that state, run:

```bash
ws-ckpt rollback -w /home/user/projects/my-project -s "$SNAPSHOT_ID"
```

This restores workspace files, not Agent sessions or external service state.
For pagination, JSON output, and other commands, see the [CLI reference](cli-reference.md).

## Quick start with an Agent

For Qoder, follow [Automatic snapshots with AW](framework-integration.md#automatic-snapshots-with-aw).

For OpenClaw or Hermes, register **one** plugin as the Agent user.
The commands below are alternatives, not consecutive steps. Install or update
while the Agent is idle: gateway restart may interrupt active turns.

For OpenClaw >= 2026.4.24, first check the [version restrictions](framework-integration.md#plugin-installation):

```bash
ws-ckpt plugin install --runtime openclaw
```

For Hermes:

```bash
ws-ckpt plugin install --runtime hermes
```

Set the protected workspace using the matching [plugin configuration](framework-integration.md#plugin-configuration),
then ask the Agent, with the ws-ckpt skill installed, “Take a snapshot before I start.”
Ask it to list checkpoints and confirm the new snapshot. Installing the component
alone does not confirm plugin registration or automatic checkpointing.

Permissions, default workspaces, automatic checkpoints, and uninstall steps are
in [Agent integration](framework-integration.md). Before rolling back an OpenClaw
workspace, read [its safety-block guidance](troubleshooting.md#rolling-back-an-openclaw-workspace-can-trigger-a-safety-block).

## Find the right guide

<a id="option-1-anolisa-cli-recommended"></a>
<a id="option-2-yum-alinux-requires-anolisa-yum-repo"></a>
<a id="option-3-source-build-developers"></a>

- [Installation](installation.md): installation methods, RPM contents, and service checks.

<a id="cli-commands"></a>
<a id="listing-large-snapshot-histories"></a>
<a id="examples"></a>
<a id="rollback-json-output"></a>
<a id="diff-output-markers"></a>

- [CLI reference](cli-reference.md): commands, independent examples, pagination, diff, and rollback output.

<a id="plugin-installation"></a>
<a id="openclaw-plugin-configuration"></a>
<a id="hermes-plugin-configuration"></a>
<a id="automatic-checkpoints-after-rollback"></a>
<a id="hermes-snapshot-list-pagination"></a>
<a id="natural-language-usage-agent-driven"></a>

- [Agent integration](framework-integration.md): Qoder with AW, OpenClaw/Hermes setup, plugin settings, automatic checkpoints, and natural-language use.

<a id="configuration"></a>
<a id="daemon-configuration"></a>
<a id="storage-backend-selection"></a>
<a id="cli-based-configuration"></a>

- [Configuration](configuration.md): storage backends, daemon defaults, workspace retention, and sidecar configuration.

<a id="service-startup-failures"></a>
<a id="snapshot-recovery-after-an-interrupted-cleanup"></a>
<a id="recovering-interrupted-initialization-and-stale-registrations"></a>
<a id="important-notes"></a>
<a id="the-workspace-root-cannot-be-a-mount-point"></a>
<a id="rolling-back-an-openclaw-workspace-can-trigger-a-safety-block"></a>
<a id="faq"></a>

- [Recovery and troubleshooting](troubleshooting.md): interrupted operations, missing registrations, mount restrictions, OpenClaw recovery, and FAQ.
