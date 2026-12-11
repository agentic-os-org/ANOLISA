# Installation

[中文版](../../zh/aw/installation.md)

Install AW on Linux to launch an existing Agent with optional Provider policies.
`anolisa install aw` and a published AW RPM channel are not yet available. Agent applications, model credentials and backend components are
installed separately.

For Qoder, use a signed-in CLI with native command Hooks; 1.1.64 is the verified
baseline. For other Agents, see [Configuration and Agent launch](configuration.md).

## Get a package

For a published `aw/vX.Y.Z` with release assets, download the core or Provider archives and `SHA256SUMS` from [GitHub Releases](https://github.com/agentic-os-org/ANOLISA/releases?q=aw%2Fv). The release also contains matching SDK wheels, npm packages and their source receipt.

Use artifacts from a [successful AW Integration run](https://github.com/agentic-os-org/ANOLISA/actions/workflows/aw-integration.yml) for the intended
source commit. Check the matching `SHA256SUMS`; checksums detect corruption and
are not publisher signatures. See [source builds](../../../../contribute/en/aw/building.md)
for the developer delivery entrypoint.

CI archives target Linux x86_64 with glibc 2.39 or later, such as Ubuntu 24.04.
For Linux aarch64 or a different build environment, follow the source build guide.

| Archive | Contents |
| --- | --- |
| `aw-core` | AW command-line tool |
| `aw-provider-sec-core` | Tool safety checks Provider |
| `aw-provider-tokenless` | Tool output compression and command rewriting Provider |
| `aw-provider-ws-ckpt` | Workspace snapshots on input submission, with the ws-ckpt Skill and Qoder template |

Provider archives ship the bridge and its resources. Install the backend through
its own release or native core package. For ws-ckpt, use a release or candidate
whose `SHA256SUMS` lists `aw-provider-ws-ckpt`, or build the archive from source.

## Install

From the downloaded artifact directory, install the prebuilt AW CLI as your user:

```bash
export AW_VERSION=0.2.4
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

The selected archive should report `OK`, followed by the installed AW version.

Change `AW_PREFIX` to choose an installation directory. For a system installation,
an administrator can use
`sudo make -C "$AW_BUNDLE_DIR" install PREFIX=/usr/local`.

To add a local Provider extension, install it into a separate extension prefix:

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

Use the independent sec-core archive in the same way when security checks are needed.

These extension commands use user scope. Root-managed extension writes require
`sudo` and explicit `--scope system`. Keep each extension prefix's scope consistent;
`sudo` alone does not select scope. Use `aw install` for local Provider bundles.

A Provider installed by RPM or another deployment owner can instead be referenced
by its absolute `transport.argv`. See [Provider bundles](../../../developer-guide/en/aw/reference/packages.md) for optional
raw extension management.

<a id="create-configuration"></a>
<a id="launch-and-verify"></a>

## Configure and start using AW

Continue with [Quickstart](index.md#2-create-configuration) to generate your first
configuration, launch Qoder, verify a tool call and stop the service. The first
run uses an empty policy and needs only AW core.

To enable a Provider, use its extension prefix and the template and backend paths
in [Tokenless](tokenless.md), [security checks](security.md), or
[workspace snapshots with ws-ckpt](../../../../providers/ws-ckpt/README.md#install-the-provider-archive).
Other Agent entrypoints are described in [configuration and launch](configuration.md).

See the [CLI reference](cli-reference.md) for the complete subcommand and option
inventory, defaults and usage constraints.
