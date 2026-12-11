# Installing ws-ckpt

[中文版](../../zh/ws-ckpt/installation.md)

Install the service and CLI on Linux (x86_64 or aarch64). If you already have them,
return to the [quick start](index.md) to create your first checkpoint.

## Installation

### Option 1: anolisa CLI (recommended)

```bash
sudo anolisa --install-mode system install ws-ckpt
```

### Option 2: YUM (Alinux, requires ANOLISA YUM repo)

```bash
sudo yum install ws-ckpt
```

| RPM | Contents |
|---|---|
| `ws-ckpt` | Compatibility aggregate: exact version/release dependencies on all three packages below |
| `ws-ckpt-core` | CLI, daemon, configuration, service unit and lifecycle, license, and documentation |
| `ws-ckpt-plugins` | OpenClaw/Hermes bundles and detection, registration, and removal scripts; requires matching core |
| `ws-ckpt-skills` | Bundled checkpoint skill; requires matching core |

Select `sudo yum install ws-ckpt-core` for the service and CLI alone; add
plugins or skills when needed. Core installation enables/restarts the service;
check `systemctl status ws-ckpt.service`. Register host plugins separately as
the Agent user. Install or upgrade local RPMs as one matching version/release
set with `yum install /absolute/path/to/matching-rpms/*.rpm`.

### Option 3: Source build (developers)

From the repository root on Linux:

```bash
make -C src/ws-ckpt build
```

The executable is `src/ws-ckpt/src/target/release/ws-ckpt`. To install it
system-wide after building:

```bash
sudo make -C src/ws-ckpt install
```

`make install` copies prebuilt files only; it does not enable or start the
service or register Agent plugins. The default prefix is `/usr/local`, placing
the CLI at `/usr/local/bin/ws-ckpt`. Check the actual layout with
`make -C src/ws-ckpt layout` and ensure its `bin` directory is in `PATH`.
To enable and start the service (restarting an existing service), run:

```bash
sudo systemctl daemon-reload
sudo systemctl enable ws-ckpt.service
sudo systemctl restart ws-ckpt.service
```

## Verify the installation

```bash
systemctl status ws-ckpt.service
ws-ckpt status
```

Confirm the service is running and the CLI can contact the daemon. If startup
fails, follow [Service startup failures](troubleshooting.md#service-startup-failures).

Installing the package does not replace host plugin registration. For automatic
checkpoints and Agent tools, continue with [Agent integration](framework-integration.md#plugin-installation).

[Back to the quick start](index.md)
