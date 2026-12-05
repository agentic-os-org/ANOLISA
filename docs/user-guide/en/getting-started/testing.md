# Testing ANOLISA

[中文版](../../zh/getting-started/testing.md)

Select the checks for the components you changed. Prepare their toolchains and
build prerequisites with [Building from source](building.md), then run the
component commands below. The aggregate runner covers only some components and
may skip tests when prerequisites are missing.

## 1. Component tests and quality gates

Run the commands from the repository root unless a `cd` is shown. These are
the smallest useful local gates; read the linked README and scoped developer
guide before changing component internals.

| Component | Test and quality gate |
| ----------- | ----------------------- |
| [AW](../../../../contribute/en/aw/building.md) | `python3 src/aw/scripts/check.py`; Linux only, uses the pinned Rust toolchain, Python 3 and Node.js. |
| [os-skills](../../../../src/os-skills/README.md) | No compilation target. Validate changed `SKILL.md` files and run changed scripts with their documented interpreter. |
| [agent-sec-core](../../../../src/agent-sec-core/README.md) | `cd src/agent-sec-core && make test` runs Python, Rust sandbox, and OpenClaw plugin tests. Python uses uv with Python 3.11.6. |
| [agentsight](../../../../src/agentsight/README.md) | Linux: `cd src/agentsight && make lint && make test`; macOS: run the tests relevant to the local viewer and trajectory collector. |
| [tokenless](../../../../src/tokenless/README.md) | `cd src/tokenless && make lint && make test` |
| [agent-memory](../../../../src/agent-memory/README.md) | `cd src/agent-memory && make fmt-check && make lint && make test`; `cd src/agent-memory && make smoke` covers the MCP stdio path. Linux only. |
| [ws-ckpt](../../../../src/ws-ckpt/README.md) | `cd src/ws-ckpt && make test`; install and service checks require Linux system mode. |
| [cosh-ng](../../../../src/cosh-ng/README.md) | `cd src/cosh-ng && cargo fmt --all -- --check`, then select the closest targeted test from its [contribution guide](../../../../src/cosh-ng/CONTRIBUTING.md). Full local gates are reserved for explicitly requested large or cross-cutting validation. |
| [anolisa](../../../../distribution/anolisa/README.md) | `cd distribution/anolisa && cargo fmt --all --check && cargo clippy --all-targets --locked -- -D warnings && cargo test --locked` |
| [SkillFS](../../../../src/skillfs/README.md) | `cd src/skillfs && cargo fmt --all --check && cargo clippy --workspace --all-targets -- -D warnings && cargo test --workspace`; on Linux, `cd src/skillfs && scripts/test.sh` adds the FUSE smoke test. |
| [ktuner](../../../../src/ktuner/README.md) | `cd src/ktuner && cargo fmt --all --check && cargo clippy --all-targets -- -D warnings && cargo test` |

Agent Memory's `make smoke` requires Python 3.8+ and checks the release binary in
a temporary userland namespace. It validates MCP responses and read-back data,
fails on server errors or the protocol deadline, and removes temporary data after
stopping the child process. It does not validate privileged mount isolation.
Run `python3 src/agent-memory/tests/test_smoke.py -v` to check the smoke runner's
failure detection without building the component.

For Agent Memory, `make smoke SMOKE_TIMEOUT=10` sets the protocol deadline to 10 seconds (default: 30); forced process cleanup has an additional two-second bound. The sandbox check reads a known existing file outside the temporary namespace and must be rejected.

For a public API or rustdoc change, add `cargo doc --workspace --no-deps` to
the affected Rust component's gate. `ktuner tune`,
FUSE mounts, eBPF tracing, and system daemons need host privileges or kernel
features beyond a normal unit-test run.

The [Components workflow](https://github.com/agentic-os-org/ANOLISA/blob/main/.github/workflows/ci.yaml)
selects tests for each PR. To find the commands for a selected component,
follow its `uses` entry to `ci-<component>.yaml`. Editing the Tokenless
workflow runs the Tokenless checks. Editing only the dispatcher exercises
the routing and repository checks without starting component suites.
Shared build inputs can select multiple components. AgentSight resource
measurements have their own selection rule in the dispatcher.

## 2. Aggregate tests and pull-request gates

`tests/run-all-tests.sh` is a partial convenience runner. Use `--filter` to
select agent-sec-core, agentsight, tokenless, or agent-memory. It does not test
cosh-ng, os-skills, ws-ckpt, anolisa, SkillFS, or ktuner.

```bash
./tests/run-all-tests.sh --filter sec
./tests/run-all-tests.sh --filter sight
./tests/run-all-tests.sh --filter tokenless
./tests/run-all-tests.sh --filter memory
```

With `--filter sec`, the runner checks two prerequisites independently. Without
`uv`, it skips the agent-sec-core Python suite. It still runs the sandbox e2e
script if it finds `linux-sandbox` in `/usr/bin`, on `PATH`, or in the legacy
`/usr/local/bin` location. The runner locates the e2e script relative to the
repository, not the directory you invoke it from.

AgentSight is skipped without `cargo`, tokenless when neither `make` nor
`cargo` is available, and agent-memory outside Linux or without `cargo`.
Check the skip messages: the runner prints a success line even when both
`sec` checks were skipped. Use the component Makefiles for a reliable local gate.

For a pull request, select the rows in the component matrix that correspond to
the changed files and run their build, lint, and test commands. Add platform,
integration, smoke, frontend, or documentation checks when the changed files
require them. Keep the aggregate runner as a quick signal rather than the
pull-request acceptance criterion.

## 3. Required regression evidence

`python3 tests/acceptance.py /path/to/evidence/manifest.json` validates collected
JUnit reports and prints one JSON result (exit 0 for passed, 1 otherwise).
It does not launch tests. Run component entry points first and retain their
logs and exit codes alongside the reports. For Python suites, pytest's
`--junitxml=/path/to/evidence/report.xml` produces compatible reports.

The manifest has this shape; replace the commit and digest placeholders with
the tested candidate's full Git SHA and the report file's SHA-256:

```json
{
  "schema_version": 1,
  "candidate_sha": "<40-character-lowercase-commit-sha>",
  "reports": [
    {
      "id": "tokenless-attribution",
      "component": "tokenless",
      "kind": "regression",
      "required": true,
      "exit_code": 0,
      "path": "report.xml",
      "sha256": "<64-character-report-sha256>"
    }
  ]
}
```

Declare each required suite explicitly with a unique ID and a component ID
from `.github/components.json`; at least one report must be required. Report
paths stay inside the manifest directory. Required missing, changed, malformed,
empty or skipped evidence fails acceptance. Record the actual process exit code;
a nonzero exit fails even when XML reports success. An executed failure also fails an
optional suite; optional blocked/skipped reports remain visible without failing
the whole result. Reports are limited to 16 MiB and must have consistent JUnit
case counts. A case without a failure/error/skip element is counted as passed.

This first stage aggregates **component regression** evidence. It counts test
cases, not individual assertions, and does not certify cross-component journeys,
native SDK behavior, or how a report was produced. The caller is responsible
for the candidate SHA and trusted report provenance; hashes detect changes to
the declared artifacts. Keep native and regression acceptance separate.

## 4. Further documentation

- [Build from source](building.md)
- [Troubleshooting](troubleshooting.md)
- [Contribution guide](../../../../CONTRIBUTING.md)
- [Developer guide index](../../../developer-guide/en/index.md)
