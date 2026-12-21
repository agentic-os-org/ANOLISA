# Tokenless Provider

[中文版](README_zh.md)

The `Tokenless` Provider bridges the Tokenless CLI into AW to compress tool outputs and suggest shorter commands on Linux.
This directory maintains the AW bridge binary (`aw-provider-tokenless`); `src/tokenless` supplies the Tokenless CLI backend.

## Build, install, and test

Run these commands from the repository root on Linux:

1. Build the bridge binary.

   ```bash
   make -C providers/tokenless build
   ```

2. Stage an installation into a target root. Omit `DESTDIR` to install directly with your current permissions, or set `AWPRJ` to namespace private paths.

   ```bash
   make -C providers/tokenless install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
   ```

   Installation copies only the bridge binary (`aw-provider-tokenless`), examples, private schemas, and docs. Install the Tokenless CLI separately.

3. Run the Provider tests.

   ```bash
   cargo test --locked --manifest-path providers/tokenless/Cargo.toml
   ```

   Confirm that `cargo test` reports `0 failed`.

Configure `providers.tokenless.transport.argv` with the installed absolute path of `aw-provider-tokenless`.
To build independent distribution archives, follow the [build guide](../../contribute/en/aw/building.md).

## Ownership and references

- Maintainer: `@kongche-jbw` ([CODEOWNERS](../../.github/CODEOWNERS))
- License: [Apache-2.0](../../LICENSE)
- Backend source: [tokenless](../../src/tokenless/README.md)
- Full configuration and operations: [Tokenless Provider guide](../../docs/developer-guide/en/aw/providers/tokenless.md)
- Examples: [aw.yaml](examples/aw.yaml) · [Contribution and distribution](../README.md)
