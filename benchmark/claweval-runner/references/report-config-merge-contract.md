# Report configuration YAML merge-key contract

Report configuration files are parsed with a strict YAML loader that rejects
ambiguous mappings before report settings are resolved. Normal duplicate keys
are rejected, and duplicate merge keys in the same mapping are now rejected for
the same reason: the YAML merge key is still a key, and two merge entries in
one mapping silently discard one source.

## Duplicate merge keys

A mapping may contain at most one `<<` merge entry. A second merge key in the
same mapping raises a configuration error naming both the duplicate line and
the first merge-key line. This applies to block mappings, flow mappings,
nested mappings, and mappings reached through anchors.

A single merge key is still allowed. Merge values may be a mapping alias or a
sequence of mapping aliases, and chained merges keep their existing behavior.
An explicit key in the same mapping still overrides a key supplied by the
merged mapping.

## Error context

Configuration errors are reported as value errors containing the configuration
file path and the relevant line information. Duplicate normal keys keep their
existing message format. Non-string mapping keys, malformed explicitly tagged
scalars, and invalid YAML continue to be rejected with the same context.

## Compatibility

Files with one merge key per mapping, including the existing chained override
examples, load without changes. Duplicate normal key detection is unchanged.
