# AW layout and CI development rules

[中文版](../../zh/development/validation.md)

These are required development rules for the tasks indexed in [AGENTS.md](../../../../AGENTS.md). Read the relevant sections before editing.

The checkout directory name does not select another component's skills or
validation workflow.

Keep workspace/native acceptance under `tests/` and runtime bridge assets under
`crates/aw-adapter/native/`. When changing crate boundaries, update `scripts/check_layout.py`
and its behavior tests alongside the architecture documentation.

Rust, Python and JavaScript (`.js`, `.mjs`, `.cjs`) files share a 699-line ceiling,
including tests and embedded fixtures; the gate reports files at 600 lines.
Split by responsibility before crossing the ceiling. Keep related helpers in
named sibling modules, preserve test entrypoints and assertions, and avoid
compressing code or adding size exemptions. Never add `mod.rs` except the
repository-approved `tests/common/mod.rs` convention.

AW and Provider PRs run the shared regression inventory, workspace tests, format and lint checks. Main and release branch pushes and manual checks also run the two-umask package tests and rustdoc. A change confined to Tokenless backend inputs runs the real consumer compatibility job. A mixed change also runs the AW workspace checks.

Keep daily checks credential-free. The nightly integration workflow builds all
packages once and reuses checksummed candidate-SHA binaries for pinned
native acceptance. Preserve exact version evidence, bounded processes, complete
reports and visible manual boundaries. Missing or skipped suites must fail the
integration result. Prepare private native tool environments; do not weaken
admission to accommodate runner loader overrides or writable shared caches.
Release validation must cover the exact tag commit. See the
[candidate publication procedure](../../../../../../contribute/en/aw/building.md#github-release).

The existing `AW / required` check joins parallel AW and Tokenless jobs after
scope selection. Keep independent build caches, whole-job results and tested
SHAs; a late artifact failure or cancellation must still block the result.
Local entrypoints retain the same checks without requiring Actions orchestration.
Scope selection must use the complete change and preserve candidate/tested SHA
identity.

Check the layout of every workspace. On pull requests, include the ws-ckpt
Provider in formatting, Clippy, inventory compilation and unit tests when
the diff touches that Provider, its bundled Skill, the shared `aw-provider`
protocol, or related build, packaging and CI inputs. Check all other
Providers on every AW run. Outside pull requests, check all Providers.
Reuse the build for two concurrent AW groups, shared tests and dedicated CLI
Adapter suites. Both groups and the subsequent doctests share 600 seconds.

Only a PR confined to recognized Adapter sources, packages, tests and
fixtures may omit unrelated CLI suites. Accompanying AW user and developer
guide pages do not expand the selection. Keep cross-Adapter consumers. Shared security,
Tokenless and lifecycle tests, mixed-framework harnesses and new targets
always run. Changes to shared code, gate inputs or unknown paths require
every suite. Gate changes need negative tests for omissions, ignored tests
and failure paths.

Keep source files, protocol schemas and test fixtures separate from generated
artifacts. Store build/test output under `target/`, bound process lifetimes and
clean up owned child processes, profiles, sockets and temporary state.
