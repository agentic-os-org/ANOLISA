# OpenClaw input-manifest control-text contract

This contract defines how `swe_runner.agents.openclaw.input_manifest` validates
OpenClaw metadata before producing input-manifest files and sections.

## Forbidden characters

The collector rejects any value containing a Unicode character in these
general categories:

- `Cc` control: NUL, tab, newline, CR, ESC, DEL, C1 controls
- `Cf` format: ZWSP, BOM, bidi overrides
- `Zl` line separator and `Zp` paragraph separator

Validation runs against the raw metadata value before any whitespace trimming.
Leading or trailing tabs and newlines are rejected instead of being silently
removed by `strip()`. Spaces around a valid value are still trimmed.

## Field normalization

`openclaw_profile` and `openclaw_injection_mode` pass through `_normalize_text`:
a forbidden character or blank value becomes `None`; a valid value keeps its
stripped text. The four path fields (`openclaw_profile_dir`,
`openclaw_config_path`, `openclaw_workspace_root`, `openclaw_agents_path`)
pass through `_normalize_path` before `resolve_optional_path` is called. A
forbidden value becomes `None` immediately and never reaches the resolver,
`file_record`, `directory_tree_record`, or `redacted_json_file`.

## Section suppression

For an agent whose name is not `openclaw`, the collector emits an empty
`CollectedInputManifest` when every normalized OpenClaw field is `None` or
falsy. Control-only metadata produces no `openclaw` section and no `openclaw_*`
file records. For the `openclaw` agent, the section and file records remain
present with `None` values.

## Layer boundary

`artifacts.resolve_optional_path` keeps its own control-character check, and
`metadata.collect_openclaw_metadata` is a separate output path. This collector
contract guarantees that input-manifest OpenClaw text fields, path fields, and
record inputs never carry forbidden characters.
