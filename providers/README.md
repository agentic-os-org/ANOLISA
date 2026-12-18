# AW Providers

[中文版](README_zh.md)

This directory holds concrete AW Providers. Each subdirectory owns one Provider implementation, its contract tests, configuration examples, and build instructions.
AW framework and protocol crates stay in `../src/aw/crates/`.

| Provider | Capability | Source |
| --- | --- | --- |
| [Ask](ask/README.md) | Per-call shell approval | Application approval callback |
| [model-policy](model-policy/README.md) | Exact API and model allowlist | Standalone Python 3 example |
| [sec-core](agent-sec-core/README.md) | Code, PII, Skill, and Bash sandbox checks | First-party sec-core CLI/daemon |
| [Tokenless](tokenless/README.md) | Tool output compression and command suggestions | Separately installed Tokenless CLI |
| [compress2file](compress2file/README.md) | Pre-compaction snapshots and metadata | Standalone Python 3 example |
| [ws-ckpt](ws-ckpt/README.md) | Workspace snapshots on input submission | Separately installed ws-ckpt CLI and daemon |
| [Semantic Arbiter](semantic-arbiter/README.md) | Observe-only `task_scope` shadow evaluation | First-party `src/semantic-arbiter` library |

Semantic Arbiter uses the independent `aw-provider-semantic-arbiter` package and
binary. Shadow evaluation does not approve or block tool execution. It is not
included in the AW installer or distribution packages.

## Choose a hosting and delivery path

| Path | When to use | Runtime wiring |
| --- | --- | --- |
| In-tree (`providers/<name>/`) | Contribute a shared or first-party Provider to ANOLISA | Set `providers.<id>.transport.argv` to the installed executable |
| External repository | Maintain and release a Provider independently | Implement `aw-provider/v1alpha2` over stdio and set `transport.argv` |
| Bundled archive / RPM | Distribute `sec-core` or `tokenless` with AW packages | Build with `distribution/packaging/aw/` scripts or RPM spec |

Runtime loading uses only the `aw-provider/v1alpha2` stdio protocol and the executable path in `transport.argv`. AW never requires a specific Cargo package name or source path at runtime.

## Contribute a Provider

When you add a Provider under `providers/<name>/`, include these artifacts:

1. Maintainer contact, upstream source, license, supported backend versions, and paired `README.md` / `README_zh.md`.
2. Implementation, offline contract tests wired into the AW gate, and a runnable configuration example.
3. Build, install, backend dependency, data path, and cleanup instructions.

Follow these workspace rules:

- Give each Rust Provider its own `Cargo.toml` and `Cargo.lock`. `providers/` has no shared Cargo workspace.
- Keep framework crates independent of concrete Providers.
- Keep native framework adaptation in `aw-adapter` and backend logic in the Provider.
- Use any language toolchain that speaks `aw-provider/v1alpha2` over stdio.

## Packaging and distribution

Component owners maintain each Provider implementation, its dependencies, and its releases.
OS distributors select compatible framework, Provider, and backend versions, validate the combination, and deliver installation or upgrade packages.

Current build boundary: the bundled Rust Providers (`agent-sec-core` and `tokenless`) currently reference local AW crates in this repository, and Tokenless composition tests also use the `sec-core` bridge. Standalone out-of-tree Rust builds require future SDK publication.

To assemble independent `core`, `sec-core`, `tokenless`, and `ws-ckpt` archives from a clean checkout, run:

```bash
make -C distribution aw-packages VERSION=0.3.1 COMPONENTS='core sec-core tokenless ws-ckpt' OUTPUT="$PWD/target/aw-packages"
```

Adding a new subdirectory under `providers/` does not bundle it automatically. To include a new Provider in distribution archives, also add its package manifest, build script hooks, installation logic, and lifecycle tests in `distribution/packaging/aw/`.

### Local extension installer and RPM boundaries

- AW's local raw extension installer accepts only `package.json` bundles that declare `aw-provider/v1alpha2`. It rejects legacy `manifest.json` bundles, core bundles, and backend binaries.
- You do not need the local extension installer to run a Provider. Point `providers.<id>.transport.argv` to any installed executable.
- If you package a Provider as an RPM, declare its backend dependency and let backend owners deliver their binaries and services.

See [Provider development and distribution](../docs/developer-guide/en/aw/providers/index.md) for the protocol specification, minimal skeleton, and validation commands.
