# AW package assembly

[中文版](README_zh.md)

Build independent AW core archives, Provider extension archives, matched SDK candidate sets, and offline RPMs from a clean Linux Git checkout.
Backend binaries (`agent-sec-core`, `tokenless`, and `ws-ckpt`) are delivered separately by their component owners; AW packages deliver only the AW core CLI and Provider bridges.

## Directory layout

```text
aw/
├── build.sh, build.py             # Build the selected AW/Provider workspaces
├── package.py                     # Assemble independent archives and SHA256SUMS
├── rpm_source.py                  # Stage deterministic RPM Source0/Source1 and SDKs
├── common.py                      # Bounded commands, cancellation and copying
├── core.Makefile                  # Archive install entry; reuses AW install.mk
├── build-integration.sh           # Explicit backend build entry for acceptance
├── integration.py                 # Build sec-core, Tokenless and ws-ckpt
├── templates/                     # Policy data with explicit program paths
└── tests/                         # Build selection and archive/install fixtures
```

## Build independent archives

Prerequisites: clean Linux Git checkout on one unchanged commit, Rust 1.97.1, Python 3.9+, and an empty absolute output directory.

1. Run the archive assembly target with explicit `VERSION`, `COMPONENTS` (`core`, `sec-core`, `tokenless`, `ws-ckpt`), and `OUTPUT`.

   ```bash
   make -C distribution aw-packages VERSION=0.3.1 \
     COMPONENTS='core sec-core tokenless ws-ckpt' OUTPUT="$PWD/target/aw-packages"
   ```

   `VERSION` labels the generated archives; it does not check out a different Git revision.

2. Verify the generated archive checksums.

   ```bash
   cd target/aw-packages
   sha256sum -c SHA256SUMS
   ```

   Confirm every archive line prints `OK`.

### Archive contents and template variables

| Archive | Contents | Install entry |
| --- | --- | --- |
| `core` | `bin/aw`, installation Makefile, license and source metadata | `make PREFIX=... AWPRJ=... DESTDIR=... install` |
| `sec-core`, `tokenless`, `ws-ckpt` | `package.json`, bridge binary and resources in `payload/`, policy templates (no backend binaries) | Existing `aw` CLI (`aw install --bundle ...`) |

Policy templates accept `PROVIDERS_DIR` (the root directory containing the installed Provider directories) plus `SEC_CORE_CLI`, `TOKENLESS_CLI`, `WS_CKPT_CLI`, and `SOCKET` as applicable. This supports `AWPRJ` namespaces and separate core/Provider prefixes.

If you need backend binaries for native integration acceptance, build them through the separate backend target (ordinary package assembly does not invoke it):

```bash
make -C distribution aw-integration-backends BACKENDS='sec-core tokenless ws-ckpt'
```

See the [source build guide](../../../contribute/en/aw/building.md) and [installation guide](../../../docs/user-guide/en/aw/installation.md).

## Build and verify matched SDK candidates

Prerequisites: clean Git commit SHA, empty output directory, Node 22+, and Python 3.11+ with `pip`, `setuptools`, and `wheel` preinstalled (builds run completely offline).

`sdk_candidate.py` builds 8 matched npm and wheel artifacts from a single Git archive (local uncommitted edits are ignored) and rejects any framework-private bridge code inside the core packages:
`@anolisa/aw-sdk`, `@anolisa/aw-sdk-qoder`, `@anolisa/aw-sdk-pi`, `@anolisa/aw-sdk-deepseek-harness`, `@anolisa/aw-sdk-openclaw`, `anolisa-aw-sdk`, `anolisa-aw-sdk-claude`, and `anolisa-aw-sdk-qwenpaw`.

1. Build the 8-package candidate set and its `aw-sdk-candidate/v4` receipt.

   ```bash
   python3 distribution/packaging/aw/sdk_candidate.py build \
     --repo "$PWD" --candidate <full-commit-sha> --output "$PWD/target/sdk-candidate"
   ```

   On failure or cancellation, the builder rolls back staged outputs so the output directory stays ready for retry.

2. Verify the receipt and every packaged file against a fresh rebuild from `<full-commit-sha>`.

   ```bash
   python3 distribution/packaging/aw/sdk_candidate.py verify \
     --repo "$PWD" --candidate <full-commit-sha> \
     --receipt "$PWD/target/sdk-candidate/sdk-candidate.json"
   ```

   Verification compares filenames and file payloads (ignoring archive timestamps). Historical `v1` (2-package), `v2` (6-package), and `v3` (7-package) receipts must be verified with the script from their original candidate commit.

3. (Optional) Pass four `--rpm /absolute/path/package.rpm` flags to `verify` to check AW and its three Provider RPMs (requires `rpm`, `rpm2cpio`, `cpio`, and Bash).
   - Embedded `source.json` must match `<full-commit-sha>` in `source_commit` (archive schema) or `commit` (native RPM schema), and agree when both appear.
   - All four RPMs must share the same version, release, and architecture.
   - Retain offline RPM build logs and source/vendor checksums separately; receipt checks do not replace binary reproducibility, install, or runtime acceptance gates.

## Build offline RPMs

Build offline RPMs (`aw`, `aw-provider-sec-core`, `aw-provider-tokenless`, `aw-provider-ws-ckpt`) with matched `/usr/share/aw/sdk/` archives, `sdk-candidate.json`, and `source.json` from a clean Git commit:

```bash
./scripts/rpm-build.sh aw
```

`aw-provider-ws-ckpt` requires the matching AW RPM and `ws-ckpt-core >= 0.8.0` for guarded checkpoints. Install `ws-ckpt-skills` separately for conversational controls.

`rpm_source.py` reads the admitted AW and Provider workspaces directly from the candidate commit, packages the SDK archives into `Source0` (`aw-<version>.tar.gz`), and vendors Cargo dependencies into `Source1` (`aw-<version>-vendor.tar.gz`) so `rpmbuild` runs offline using `src/aw/packaging/rpm/aw.spec.in`.

The stager renders the spec and checks all selected targets before replacing
any files. If another publisher holds an output directory lock, staging
reports the busy directory and exits without waiting. Retry when it is free.

Each rename replaces one file. `SOURCES/` and `SPECS/` can be on different
filesystems, so the set has no atomic switch or reader isolation. Readers
can see a mix of old and new files during publication. On a caught write
error, the stager attempts to undo replacements in reverse order. If recovery
fails, inspect the `.aw-rpm-stage-*` directories listed in the error under
the affected output directories before retrying.
