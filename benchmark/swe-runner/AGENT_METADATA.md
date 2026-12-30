# Agent result metadata collectors

OpenClaw and other agents contribute run metadata (session ids, profile
directories, error logs) through `collect_result_metadata()` in
`swe_runner.agents.metadata`. Collectors are declared on an `AgentDescriptor`
or registered through the legacy `register_metadata_collector()` hook.

Each collector receives the result metadata as a read-only
`ReadOnlyMapping` (`swe_runner.agents.readonly_mapping`):

- item access, iteration, and `len()` behave like a plain mapping;
- assigning or deleting keys raises `TypeError`, so a collector cannot leak
  changes into sibling collectors or the saved result;
- `copy()` and `copy.deepcopy()` return a plain dictionary snapshot, which
  lets a collector hand the metadata to a model or helper that copies its
  argument.

The input-manifest collector registry (`collect_input_manifest()`) shares the
same read-only view, so both extension points have one contract.

## Input-manifest destination safety

The runner writes one manifest per instance under `input-manifests/`.

- Destination components are inspected without following symlinks.
- The output directory, manifest root, instance directory, and file ancestors
  must all be regular filesystem paths.
- A symlink in any ancestor is rejected before collector output is serialized.
- The destination is checked again after collectors return and after missing
  directories are created. This protects the atomic replace from a path that
  changed during manifest construction.
- A rejected destination leaves the existing manifest and external link target
  untouched.
- Extension file and section keys are emitted in sorted order after reserved
  core keys have been applied, which makes equivalent manifests reproducible.

The detailed behavior and examples are documented in
`references/input-manifest-contract.md`.
