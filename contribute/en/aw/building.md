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
```

Each target builds its own release binary using its locked Cargo workspace.
`CARGO_TARGET_DIR` selects the output directory; the default is that component's
`target/`. Installation consumes those prebuilt files without rebuilding:

```bash
make -C src/aw install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
make -C providers/agent-sec-core install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
make -C providers/tokenless install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
```

`DESTDIR` adds a temporary root; omit it to install into `PREFIX` with the caller's
permissions. No target invokes `sudo`, creates an AW package record, registers
Hooks or starts services. `BINARY` may select an already built executable.

| Component | Files below `PREFIX` |
| --- | --- |
| AW | `bin/aw`; `share/doc/aw/` |
| sec-core Provider | `libexec/aw/providers/sec-core/aw-provider-sec-core`; `share/aw/providers/sec-core/{schemas,examples}/`; `share/doc/aw-provider-sec-core/` |
| Tokenless Provider | `libexec/aw/providers/tokenless/aw-provider-tokenless`; `share/aw/providers/tokenless/examples/`; `share/doc/aw-provider-tokenless/` |

`AWPRJ` defaults to empty. A value such as `AWPRJ=anolisa` inserts that namespace
before `aw/` in private program and resource paths and before `doc/` in document
paths. It does not change `bin/aw`. Override `BINDIR`, `LIBEXECDIR`, `DATADIR` or
`DOCDIR` as appropriate. Runtime configuration must name the resulting Provider
executable explicitly; installation paths are not discovered automatically.

## Build independent archives

Use a clean source checkout and an empty absolute output directory:

```bash
make -C distribution aw-packages VERSION=0.2.3 COMPONENTS='core sec-core tokenless' \
  OUTPUT="$PWD/target/aw-packages"
cd target/aw-packages
sha256sum -c SHA256SUMS
```

The explicit `COMPONENTS` list selects independent archives:

| Entry | Archive | Contents |
| --- | --- | --- |
| `core` | `aw-core-0.2.3-linux-<arch>.tar.gz` | `bin/aw`, ordinary installation Makefile and source/license documents |
| `sec-core` | `aw-provider-sec-core-0.2.3-linux-<arch>.tar.gz` | Provider `package.json`, bridge payload, schema, examples and configuration templates |
| `tokenless` | `aw-provider-tokenless-0.2.3-linux-<arch>.tar.gz` | Provider `package.json`, bridge payload, examples and configuration templates |

Select one or more entries without `all` or a combined archive. `VERSION` labels
artifacts; it does not select a source tag. `distribution/packaging/aw/` owns
archive assembly and concrete templates. Backend executables are delivered by
their own core packages. Native acceptance builds its selected backends through
the separate `aw-integration-backends` target; those files are not AW archives.

## Verify the installation

Run `python3 src/aw/scripts/check.py` on Linux for the normal offline contract
checks. Then use [installation](../../../docs/user-guide/en/aw/installation.md)
to configure an installed Agent and launch a session. Verify the actual effects
of [security checks](../../../docs/user-guide/en/aw/security.md) and
[Tokenless](../../../docs/user-guide/en/aw/tokenless.md) after installing their
backend core components. Provider file installation alone does not enable them.

Other components use the [repository build guide](../../../docs/user-guide/en/getting-started/building.md).

SDK wheel construction and its offline install test also require packaging tools:

```bash
python3 -m pip install setuptools==68.1.2 wheel==0.42.0
python3 -m pip wheel --no-build-isolation --no-deps src/aw/sdk/python --wheel-dir src/aw/target/sdk-package
```

## Manual before-release checks

In **Actions → before release → Run workflow**, select the release branch
or tag and a scenario. The summary identifies the selected commit and reports each framework. Run this check manually before tagging or after a
feature change. Version PRs and tags run independently.

Choose `all` for six frameworks, `offline` for the five local frameworks, or
one framework to retest.

### Tool output masking

The default `tool-after` scenario checks the sec-core Provider call and the
downstream result. Plain text must survive unchanged. A synthetic card number
must become `[REDACTED_CARD:1111]` with both surrounding strings intact.

Five frameworks use a local model endpoint in isolated containers. Qoder needs
the existing `QODER_PERSONAL_ACCESS_TOKEN` Actions secret for its online SDK.
Its evidence is the native tool result and the model's exact repetition.
The optional `token_plan` checkbox sends only the already verified synthetic
masked text from each local framework to Alibaba Cloud Token Plan for a second
readback. Store the API key in the `TOKEN_PLAN` Actions secret.

### Paired cold startup

Select `cold-start` and a pair count. Two pairs give a quick comparison in both
orders. Choose eight for a larger sample. Qoder needs its own login. Token Plan
is unused. Run on an idle runner when comparing commits.

Each sample starts a new application in a fresh container with one CPU and
2 GiB of memory. The host page cache can persist. Timing starts at process
launch, after image and package setup. The AW arm uses release binaries,
the same tool policy as the masking scenario, and already running AW and
sec-core services. The workflow alternates native-first and AW-first pairs.

The summary shows median application readiness, AW attachment and cumulative
first-session times in milliseconds. Each delta is the median of paired
AW minus native times. Positive values mean extra latency. Download the
`aw-cold-start` artifact for order, endpoints and individual samples. An
incomplete pair fails the run. There is no latency threshold.

| Framework | Application ready | First session ready |
|---|---|---|
| Pi | Worker ready | Agent session created |
| DeepSeek Harness | Cordis ready | Agent created and task entered |
| Codex | App-server initialized | Thread started |
| Hermes | Gateway ready | Session created |
| QwenPaw | First successful plugin API response. JSON records the subsequent AW plugin wait in `pre_attach_wait_ms` | First chat request reaches the local model |
| Qoder | WarmQuery returned | Ready to submit, including AW admission when enabled |

### Runner setup

Maintainers set the repository variable `AW_SDK_REPOSITORY` to the private ACR
repository path without a scheme, tag or digest. The workflow pins the digest.
Use `AW_BEFORE_RELEASE_RUNNER` to select a trusted Linux x86_64 runner with
Docker, read-only registry access, Rustup and native build tools. The default
label is `anolisa-k8s-general-ci-x64`. Select trusted refs when using secrets.

## GitHub Release

Push `aw/vX.Y.Z` at the release commit on `main`. The tag workflow checks
ancestry and package versions, builds the three Linux x86_64 archives and
matching SDK packages, and verifies their receipts and checksums. It installs
AW and both Providers in a temporary directory, checks the installed records,
executables and example configurations, then tests the wheel and npm SDK
contracts with the installed AW binary. Nightly tests cover backend integration.
After approval in the `release` environment,
GitHub publishes the verified assets with `SHA256SUMS` and `sdk-candidate.json`.

To preview the same packages before tagging, dispatch **Release / AW** on
`main` at the intended commit. Preview artifacts are retained for 28 days.
See [integration testing](testing.md#integration-and-resident-containers) for
the nightly and manual native and resident matrix.
