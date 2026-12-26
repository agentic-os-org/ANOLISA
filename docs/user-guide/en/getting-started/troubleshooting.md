# Troubleshooting

Common issues and solutions when using ANOLISA components.

---

## Diagnostic Tools

ANOLISA provides built-in diagnostic commands to help identify and resolve problems.

### anolisa doctor

Runs a comprehensive health check across all installed components:

```bash
anolisa doctor
```

Checks include:
- Component binary availability
- Configuration file validity
- Runtime dependencies (FUSE, btrfs, eBPF)
- Adapter connectivity
- Permission issues

### anolisa bug

Generates a diagnostic report for filing bug reports:

```bash
anolisa bug
```

The command prints a Markdown report to the terminal; it does not create a
report file by default. To save only the Markdown for review before sharing:

```bash
anolisa --quiet bug > anolisa-bug-report.md
```

### anolisa logs

View component logs:

```bash
# View logs for a specific component
anolisa logs <component>

# Show warning and error records (--level is an alias for --severity)
anolisa logs <component> --severity warn

# Show last N lines
anolisa logs <component> --limit 50
```

---

## Common Issues

### Permission Errors

**Symptom**: `Permission denied` when running `anolisa install`

**Cause**: Some components require system mode (root privileges).

**Solution**:

```bash
# For system-mode components (agentsight, agent-sec-core)
sudo anolisa install <component>

# For user-mode components, ensure ~/.local/bin is writable
ls -la ~/.local/bin/
```

---

**Symptom**: `Permission denied` accessing `/dev/fuse`

**Cause**: User not in the `fuse` group or device not available.

**Solution**:

```bash
# Add user to fuse group
sudo usermod -aG fuse $USER

# Verify device exists
ls -la /dev/fuse
```

---

### Component Installation Failures

**Symptom**: `anolisa install tokenless` fails with network error

**Solution**:

```bash
# Inspect the detected environment
anolisa env

# Retry with verbose output
anolisa --verbose install tokenless

# Alternative: use YUM
sudo yum install anolisa tokenless
sudo anolisa --install-mode system adopt tokenless
```

---

**Symptom**: `cargo build` fails during source compilation

**Solution**:

```bash
# Ensure Rust toolchain is installed
rustup show

# Update to latest stable
rustup update stable

# Inspect the detected build environment
anolisa env
```

---

### Adapter Issues

**Symptom**: Tokenless hook not activating in cosh

**Solution**:

```bash
# Verify hook installation
ls ~/.config/cosh/hooks/

# Reinstall the hook
/usr/share/tokenless/scripts/install.sh --cosh

# Check cosh hook config
cat ~/.config/cosh/config.toml | grep -A5 hooks
```

---

**Symptom**: ws-ckpt plugin not detected by OpenClaw

**Solution**:

```bash
# Reinstall the plugin
ws-ckpt plugin install --runtime openclaw

# Verify registration as the Agent user with the same profile and state directory
openclaw plugins list --json
```

Check for `ws-ckpt` in the list. The default plugin directory is
`~/.openclaw/extensions/ws-ckpt`; with a custom `OPENCLAW_STATE_DIR`, use its
`extensions/ws-ckpt` directory. Component installation does not confirm host
plugin registration. See [Plugin Installation](../ws-ckpt/framework-integration.md#plugin-installation).

---

### ws-ckpt Issues

**Symptom**: `ws-ckpt checkpoint` fails with "not a btrfs filesystem"

**Solution**:

```bash
# Check filesystem type
df -T /path/to/workspace
ws-ckpt config
```

Open the `Config file` shown in the output (normally `/etc/ws-ckpt/config.toml`):

```bash
sudoedit /etc/ws-ckpt/config.toml
```

If a fresh installation points `btrfs_mount` at an invalid mount, remove that
setting, set `[backend]`'s `type` to `"auto"`, and restart with
`sudo systemctl restart ws-ckpt`. For an existing installation, check
[storage backend selection](../ws-ckpt/configuration.md#storage-backend-selection)
before changing storage so you do not lose access to existing snapshots.

---

**Symptom**: "workspace path must not be Agent startup directory"

**Cause**: ws-ckpt workspace is set to the Agent's CWD or a parent directory.

**Solution**: Start the Agent outside the original target directory and set the
plugin's default workspace to a dedicated project directory. In OpenClaw, ask
the Agent to update `workspace` with the `ws-ckpt-config` tool, for example:
“Set the default workspace to `/home/user/projects/my-project`.” For Hermes:

```bash
hermes config set plugins.ws-ckpt.workspace /home/user/projects/my-project
```

`ws-ckpt config` configures daemon settings and workspace retention; it does not
provide `config set workspace.path`. Confirm the workspace is ready afterward;
see [Plugin Configuration](../ws-ckpt/framework-integration.md#plugin-configuration).

---

**Symptom**: `ws-ckpt checkpoint` or `init` fails with "workspace root is an
active mount point", or on older versions with "failed to rename original
directory to backup: Device or resource busy (os error 16)"

**Cause**: Initializing a workspace moves the original directory aside as a
backup, and `rename(2)` fails with `EBUSY` on a directory that is itself a mount
point. The usual trigger is mounting SkillFS in-place and then snapshotting the
same path.

**Solution**: Confirm whether the path is a mount point, unmount it, and retry:

```bash
# Confirm whether it is a mount point
findmnt --mountpoint /path/to/workspace

# In-place SkillFS mount
skillfs stop /path/to/workspace

# Any other FUSE mount
fusermount3 -u /path/to/workspace

ws-ckpt checkpoint -w /path/to/workspace -s my-snapshot
```

Only the workspace root itself is rejected. A mount nested inside the workspace
does not block `init`, but the mount stays attached to the backup directory moved
aside during initialization while the new workspace only receives a plain copy of
its contents — unmount nested mounts first, or keep mount points outside the
workspace tree. Mounting SkillFS after the workspace is already initialized also
leaves later snapshots working.

---

### SkillFS Issues

**Symptom**: `skillfs mount` fails with "FUSE not available"

**Solution**:

```bash
# Install FUSE3
sudo yum install fuse3 fuse3-devel

# Load FUSE kernel module
sudo modprobe fuse

# Verify
ls /dev/fuse
```

---

### AgentSight Issues

**Symptom**: AgentSight shows no eBPF data

**Cause**: Insufficient kernel capabilities or eBPF not supported.

**Solution**:

```bash
# Check kernel version (>= 5.4 recommended)
uname -r

# Inspect kernel capabilities, then diagnose the installed component
anolisa env
sudo anolisa --install-mode system doctor agentsight

# AgentSight requires system mode
sudo anolisa install agentsight
```

---

## Getting Help

If the above steps don't resolve your issue:

1. Run `anolisa bug` and attach the report
2. Check component-specific logs: `anolisa logs <component>`
3. File an issue on the ANOLISA GitHub repository
