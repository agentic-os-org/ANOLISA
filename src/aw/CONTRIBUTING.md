# Contributing to AW

[中文版](CONTRIBUTING_zh.md)

Use Linux to change the AW framework, Adapters or gates. See the [developer guide](../../docs/developer-guide/en/aw/index.md) for application integration and deployment, and [repository contributing](../../CONTRIBUTING.md) for PR rules.

## Build and check

Prepare rustup, Python 3.11+ and Node.js 22+ (CI uses 24.15.0). [rust-toolchain.toml](rust-toolchain.toml) pins Rust, rustfmt and Clippy.
Run from the repository root.

```bash
python3 src/aw/scripts/check.py
```

The gate runs Python behavior tests, formatting, Clippy, locked Rust tests, digest vectors, rustdoc, layout and capability inventory checks.
Logs identify failing commands; each command has a deadline and owned-process cleanup. AW implementation changes require the complete Linux gate. See [building](../../contribute/en/aw/building.md) for packages.

For an Adapter-only PR, CI selects the affected CLI suites and their shared
consumers from the full diff. A Pi change also runs the Qoder SDK suite because
both test tool selection across the two Adapters. Shared tests and layout checks cover every AW change.
PRs compile and test the ws-ckpt Provider only when its inputs change.
The local command above, merge queue, main and release pushes and manual runs
keep every suite. See the [CI selection rules](docs/design/en/development/validation.md).

| Change | Minimal local verification |
| --- | --- |
| Documentation and links | `bash scripts/docs-lint.sh && python3 scripts/docs-link-check.py && python3 -B -m unittest src/aw/tests/test_ci_scope_docs.py` |
| Python gates | `python3 -B -m unittest discover -s src/aw/tests -p 'test_ci_*.py'` |
| Python / TypeScript SDKs | From `src/aw`, `cargo test --locked -p aw-cli --test sdk_protocol` |
| Provider protocol (`aw-provider`) | From `src/aw`, `cargo test --locked -p aw-provider` |
| Host / service / CLI | From `src/aw`, `cargo test --locked -p aw-host -p aw-service -p aw-cli` |
| Package execution | From `src/aw`, `cargo test --locked -p aw-exec --test packages` |
| Package database / management | From `src/aw`, `cargo test --locked -p aw-package --lib store::tests` and `cargo test --locked -p aw-package --lib provider_tests` |
| Transaction recovery | From `src/aw`, `cargo test --locked -p aw-package --lib store::transaction::tests` |
| First-party Provider workspace | `cargo test --locked --manifest-path providers/PROVIDER/Cargo.toml` |

## Starter contribution areas

New contributors can start with self-contained tasks across three tracks:

| Track | Good first tasks | Starting point |
| --- | --- | --- |
| Agent framework integration | Test `LanguageSource` (`aw_sdk.sources` / `@anolisa/aw-sdk/sources`) on a new Python/Node.js Agent and contribute an example; add an optional SDK adapter package or thin native Adapter with `regression-matrix.json` coverage. | [Runtime SDKs](../../docs/developer-guide/en/aw/deployment/native-sdk.md) · [Agent index](../../docs/developer-guide/en/aw/native-agents.md) |
| Lightweight external Providers | Build a focused `aw-provider/v1alpha2` Provider (`describe` / `validate_config` / `invoke`) for workspace/file checkpointing, rule-based or semantic command/prompt checks, custom audit sinks or output filters. | [Provider development](../../docs/developer-guide/en/aw/providers/index.md) · [Provider protocol](../../docs/developer-guide/en/aw/providers/protocol.md) |
| Documentation and examples | Add runnable end-to-end examples, troubleshoot guides for new Agent versions, or refine bilingual (`en/` + `zh/`) parity and navigation. | [User guide](../../docs/user-guide/en/aw/index.md) · [Documentation standard](../../specs/documentation-standard.md) |

Before opening a PR for a new framework or Provider in this repository, open an issue describing the target framework/protocol boundary and expected local tests, and follow [repository contributing](../../CONTRIBUTING.md).

## Change capability support

1. Update the Adapter catalog, configuration schema and actual wiring.
2. Add real cases for each event/effect, security, Tokenless and lifecycle composition in [regression-matrix.json](tests/regression-matrix.json).
3. Run these commands from `src/aw` to synchronize both generated tables (the Hook support matrix and the 16-Hook coverage table) in the READMEs and capability pages.

```bash
python3 scripts/check_matrix.py --write-docs
python3 scripts/check.py
```

Missing, ignored or empty required tests fail the gate. [native-matrix.json](tests/native-matrix.json) separately records pinned native versions, commands and reports.
See [native and release acceptance](../../contribute/en/aw/testing.md) for execution and evidence requirements.

## Layout and ownership

Shared framework code lives in `crates/`; concrete Providers have independent workspaces under repository-root `providers/`.
`make -C src/aw build` builds only the AW CLI; `make -C src/aw install` copies prebuilt files using `PREFIX`, `AWPRJ` and optional `DESTDIR`. Providers build and install through their own Makefiles. Backend composition and source archives belong to the distribution Makefile and `distribution/packaging/aw/` scripts.
`aw install --bundle` manages local Provider extensions, not AW core or backend software. Native RPM/DEB packages retain their native owner; externally installed Providers use explicit `transport.argv` without an AW package record.
Adapters own native dialects, CLI owns arguments, signals and resources, and service owns state, budgets and audit.
See the [design index](docs/design/en/README.md) for architecture and [AGENTS.md](AGENTS.md#documentation-audiences-and-writing) for documentation audiences and writing rules.

Rust, Python and JavaScript files have a 699-line limit with an advisory at 600.
Update `scripts/check_layout.py` and behavior tests with boundary changes. Put test output under `target/` and explicitly clean owned processes, containers and temporary directories.

## CI results

`AW / required` joins AW and selected Tokenless compatibility checks for the same candidate SHA. Missing evidence, failures and cancellations block it.
Ordinary documentation changes use the AW fixture gate. Changes to Tokenless consumer source, protocol, executor and package inputs also select real backend compatibility.
Pinned SDK, package installation and real backend composition run through separate [integration acceptance](../../contribute/en/aw/testing.md).
