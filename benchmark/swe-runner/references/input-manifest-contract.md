# Input-manifest destination contract

This contract defines how `swe_runner.run.io.input_manifest` chooses and
protects the destination for each per-instance manifest.

## Location and identity

Each manifest is written below `input-manifests/<component>/input_manifest.json`.
The component contains a readable instance prefix and a SHA-256 digest of the
raw instance ID. The digest keeps IDs with the same display prefix distinct.

## Path safety

Before writing, the runner inspects the output directory, manifest root,
instance directory, and file path. It examines every lexical ancestor with
`lstat`-style checks, so a symlink is detected without resolving it to a target.
Missing regular directories are allowed and created below the validated root.

Any symlink in the destination chain causes `ValueError` before the collector
payload is serialized. The runner repeats the check after collectors return,
then creates missing directories, and checks once more before opening the
temporary file. This keeps an external link target outside the write boundary
even when a collector changes the destination during manifest construction.

Existing non-directory ancestors and file targets keep the normal path
validation errors. A failed write removes its temporary file and leaves a
previous regular manifest available for inspection.

## Stable payload ordering

Reserved core fields are written first. Agent-provided file and section keys
are sorted before insertion, so collector registration order does not change
the serialized manifest when the collected values are equivalent.

## Selection collisions

`selected_manifest_paths` maps every selected instance ID to the writer path
computed by `_manifest_path`. If two distinct IDs somehow resolve to the same
path, the helper raises `ValueError` naming both IDs instead of silently
keeping only the last one.

The collision check compares the full path, not only the display prefix, so
IDs that share a readable prefix remain distinct through their digest
component. Existing callers that pass unique IDs receive the same mapping in
the original iteration order.

## Runtime image name

The manifest records `runtime.docker_image_name` through the Docker reference
helpers. An explicit `docker_image_name` metadata value is normalized with
`normalize_image_name()`: surrounding whitespace padding is removed, while
internal whitespace or control characters other than ASCII whitespace padding
raise `ValueError` before a manifest is serialized. A blank or padding-only
explicit value keeps the fallback to `get_docker_image_name(instance)`; a value
containing only control characters is invalid rather than blank. The fallback
path applies the same control-character and whitespace checks to explicit
instance image fields and derived instance IDs.
