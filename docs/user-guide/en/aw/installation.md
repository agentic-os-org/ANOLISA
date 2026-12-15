# Installation

[中文版](../../zh/aw/installation.md)

Install AW on Linux to launch existing Agents with optional Provider policies.
`anolisa install aw` and published AW RPM repositories are not yet available. Install your Agent, model credentials, and Provider backends (`agent-sec-core` or `tokenless`) separately.

For Qoder CLI, use a signed-in release with native command Hooks (verified baseline: `1.1.64`). See [Configuration and launch](configuration.md) for other Agents.

## Get a package

Choose an artifact source for your platform:

| Source | Target platform | Where to download |
| --- | --- | --- |
| GitHub Releases (`aw/vX.Y.Z`) | Linux `x86_64`, `glibc >= 2.39` (such as Ubuntu 24.04) | [GitHub Releases](https://github.com/agentic-os-org/ANOLISA/releases?q=aw%2Fv) (archives, `SHA256SUMS`, matched Python/npm SDKs, and source receipt) |
| CI Integration build | Linux `x86_64`, `glibc >= 2.39` | [Successful AW Integration run](https://github.com/agentic-os-org/ANOLISA/actions/workflows/aw-integration.yml) for the target commit |
| Source build | Linux `aarch64` or other glibc versions | [Source build guide](../../../../contribute/en/aw/building.md) |

Always verify downloaded archives against `SHA256SUMS` before extracting. Checksums detect file corruption; they are not publisher signatures.

| Archive | Contents |
| --- | --- |
| `aw-core` | AW CLI (`aw`) |
| `aw-provider-sec-core` | Security scanning Provider bridge (no backend binary) |
| `aw-provider-tokenless` | Output compression and command rewrite Provider bridge (no backend binary) |
| `aw-provider-ws-ckpt` | Workspace snapshots on input, with the ws-ckpt Skill and Qoder template |

Install the Tokenless CLI and the `agent-sec-core` CLI/daemon separately from their own component releases or OS packages. Use a release or candidate with `aw-provider-ws-ckpt` listed in `SHA256SUMS`, and install its backend separately.

## Install

### 1. Install AW core

Run these commands from the directory containing your downloaded archives and `SHA256SUMS`.

1. Verify the archive checksum, extract `aw-core`, install into `$HOME/.local`, and check the installed version:

```bash
export AW_VERSION=0.3.0
export AW_BUNDLE_KIND=aw-core
export AW_BUNDLE="$AW_BUNDLE_KIND-$AW_VERSION-linux-$(uname -m)"
export AW_BUNDLE_DIR="$PWD/$AW_BUNDLE"
export AW_PREFIX="$HOME/.local"
export PATH="$AW_PREFIX/bin:$PATH"

verify_aw_archive() {
  awk -v archive="$1" '$0 == $1 "  " archive' SHA256SUMS | sha256sum --strict --check -
}

(
  set -e
  verify_aw_archive "$AW_BUNDLE.tar.gz"
  tar -xzf "$AW_BUNDLE.tar.gz"
  make -C "$AW_BUNDLE_DIR" install PREFIX="$AW_PREFIX"
  aw --version
)
```

2. Confirm that `sha256sum` prints `OK` for the archive and `aw --version` prints the installed version.

To install into a different user directory, change `AW_PREFIX`. For a system-wide installation, an administrator can run `sudo make -C "$AW_BUNDLE_DIR" install PREFIX=/usr/local`.

### 2. Install optional local Provider extensions

Install local Provider archives into a dedicated extension prefix (`$AW_EXTENSION_PREFIX`).

> [!IMPORTANT]
> The commands below use user scope. If an administrator installs extensions as root, pass both `sudo` and explicit `--scope system`. `sudo` alone does not switch scope; keep one consistent scope per extension prefix.

1. Verify, extract, and install the Tokenless Provider bundle (repeat with `aw-provider-sec-core` if you need security checks):

```bash
export AW_PROVIDER_BUNDLE="aw-provider-tokenless-$AW_VERSION-linux-$(uname -m)"
export AW_EXTENSION_PREFIX="$HOME/.local/lib/aw/extensions"
(
  set -e
  verify_aw_archive "$AW_PROVIDER_BUNDLE.tar.gz"
  tar -xzf "$AW_PROVIDER_BUNDLE.tar.gz"
  install -d -m 700 "$HOME/.local/lib/aw"
  aw install --prefix "$AW_EXTENSION_PREFIX" --bundle "$PWD/$AW_PROVIDER_BUNDLE"
  aw list --installed --prefix "$AW_EXTENSION_PREFIX"
)
```

2. Confirm that `aw list --installed` displays the installed Provider package ID and version.

If an RPM or another deployment tool already installed a Provider binary, point `providers.<id>.transport.argv` directly to its absolute path. See [Provider bundles](../../../developer-guide/en/aw/reference/packages.md) for raw extension management details.

<a id="create-configuration"></a>
<a id="launch-and-verify"></a>

## Configure and start using AW

1. Follow [Quickstart](index.md#2-create-configuration) to create an initial empty-policy configuration, start Qoder, verify a tool call, and stop the service.
2. Enable optional Providers using [Tokenless](tokenless.md), [security checks](security.md), or [workspace snapshots](../../../../providers/ws-ckpt/README.md#install-the-provider-archive).
3. Configure other Agents in [Configuration and launch](configuration.md), or look up all flags in the [CLI reference](cli-reference.md).
