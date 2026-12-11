# Build AW from source

[中文版](../../zh/aw/building.md)

Build AW and its Provider bridges on Linux x86_64 or aarch64. For prebuilt
archives, see [Install AW](../../../docs/user-guide/en/aw/installation.md).

## Build environment

Install [rustup](https://www.rust-lang.org/tools/install), the pinned Rust toolchain
from each workspace's `rust-toolchain.toml`, Python 3.11+, and Node.js for the AW
checks. On Ubuntu / Debian, prepare the compiler dependencies:

```bash
sudo apt-get update
sudo apt-get install -y git build-essential pkg-config libssl-dev python3
```

Uncached Cargo dependencies need network access. Build for the destination's
architecture and compatible glibc. Backend components have their own build
requirements and are not built by the AW or Provider targets.

## Build and install components

From the repository root, build only the components you need:

```bash
make -C src/aw build
make -C providers/agent-sec-core build
make -C providers/tokenless build
make -C providers/ws-ckpt build
```

Each target builds its own release binary using its locked Cargo workspace.
`CARGO_TARGET_DIR` selects the output directory; the default is that component's
`target/`. Installation consumes those prebuilt files without rebuilding:

```bash
make -C src/aw install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
make -C providers/agent-sec-core install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
make -C providers/tokenless install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
make -C providers/ws-ckpt install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
```

`DESTDIR` adds a temporary root; omit it to install into `PREFIX` with the caller's
permissions. No target invokes `sudo`, creates an AW package record, registers
Hooks or starts services. `BINARY` may select an already built executable.

| Component | Files below `PREFIX` |
| --- | --- |
| AW | `bin/aw`; `share/doc/aw/` |
| sec-core Provider | `libexec/aw/providers/sec-core/aw-provider-sec-core`; `share/aw/providers/sec-core/{schemas,examples}/`; `share/doc/aw-provider-sec-core/` |
| Tokenless Provider | `libexec/aw/providers/tokenless/aw-provider-tokenless`; `share/aw/providers/tokenless/examples/`; `share/doc/aw-provider-tokenless/` |
| ws-ckpt Provider | `libexec/aw/providers/ws-ckpt/aw-provider-ws-ckpt`; `share/aw/providers/ws-ckpt/examples/`; `share/doc/aw-provider-ws-ckpt/` |

`AWPRJ` defaults to empty. A value such as `AWPRJ=anolisa` inserts that namespace
before `aw/` in private program and resource paths and before `doc/` in document
paths. It does not change `bin/aw`. Override `BINDIR`, `LIBEXECDIR`, `DATADIR` or
`DOCDIR` as appropriate. Runtime configuration must name the resulting Provider
executable explicitly; installation paths are not discovered automatically.

## Build independent archives

Use a clean source checkout and an empty absolute output directory:

```bash
make -C distribution aw-packages VERSION=0.2.4 COMPONENTS='core sec-core tokenless ws-ckpt' \
  OUTPUT="$PWD/target/aw-packages"
cd target/aw-packages
sha256sum -c SHA256SUMS
```

The explicit `COMPONENTS` list selects independent archives:

| Entry | Archive | Contents |
| --- | --- | --- |
| `core` | `aw-core-0.2.4-linux-<arch>.tar.gz` | `bin/aw`, ordinary installation Makefile and source/license documents |
| `sec-core` | `aw-provider-sec-core-0.2.4-linux-<arch>.tar.gz` | Provider `package.json`, bridge payload, schema, examples and configuration templates |
| `tokenless` | `aw-provider-tokenless-0.2.4-linux-<arch>.tar.gz` | Provider `package.json`, bridge payload, examples and configuration templates |
| `ws-ckpt` | `aw-provider-ws-ckpt-0.2.4-linux-<arch>.tar.gz` | Provider `package.json`, bridge payload, bundled Skill, example and Qoder template |

Select one or more entries without `all` or a combined archive. `VERSION` labels
artifacts; it does not select a source tag. `distribution/packaging/aw/` owns
archive assembly and concrete templates. Backend executables are delivered by
their own core packages. Native acceptance builds its selected backends through
the separate `aw-integration-backends` target; those files are not AW archives.

## Verify the installation

Run `python3 src/aw/scripts/check.py` on Linux for the normal offline contract
checks. Then use [installation](../../../docs/user-guide/en/aw/installation.md)
to configure an installed Agent and launch a session. After installing the backend
components, verify the effects of [security checks](../../../docs/user-guide/en/aw/security.md),
[Tokenless](../../../docs/user-guide/en/aw/tokenless.md), or ws-ckpt snapshots.
For ws-ckpt installed by Makefile, follow the [native configuration steps](../../../providers/ws-ckpt/README.md#configure-the-native-installation).
For archive validation, start by [installing the Provider archive](../../../providers/ws-ckpt/README.md#install-the-provider-archive).
Provider file installation alone does not enable them.

Other components use the [repository build guide](../../../docs/user-guide/en/getting-started/building.md).

SDK wheel construction and its offline install test also require packaging tools:

```bash
python3 -m pip install setuptools==68.1.2 wheel==0.42.0
python3 -m pip wheel --no-build-isolation --no-deps src/aw/sdk/python --wheel-dir src/aw/target/sdk-package
```

## GitHub Release

Push `aw/vX.Y.Z` at the release commit on `main`. The tag workflow checks
main ancestry and package versions, builds and tests installation of the four
Linux x86_64 archives listed above, then assembles the matching SDK packages and
verifies their receipts and checksums. It installs the release wheels and npm
tarballs and runs the SDK protocol tests against the binary from the verified
core archive.
After approval in the `release` environment,
GitHub publishes the verified assets with `SHA256SUMS` and `sdk-candidate.json`.

To preview the same packages before tagging, dispatch **Release / AW** on
`main` at the intended commit. Preview artifacts are retained for 28 days.
See [integration testing](testing.md#integration-and-resident-containers) for
the nightly and manual native and resident matrix.
