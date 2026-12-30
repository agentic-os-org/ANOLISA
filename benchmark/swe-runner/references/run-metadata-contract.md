# Run Metadata Instance Ownership Contract

`RunMetadataSnapshot` and `merge_run_metadata` persist per-instance mappings
such as session IDs, profile directories, trace paths, and custom artifacts.
Every mapping entry must belong to an instance declared in the payload's
`instance_ids` list.

## Snapshot filtering

`RunMetadataSnapshot.to_payload()` filters each metadata mapping against its
own `instance_ids`. Entries for unrelated instances are dropped without
mutating the caller's mapping. An explicit empty instance list owns no
bindings, so collector evidence is omitted from that payload.

## Merge rules

When merging an existing payload with a new payload, each side's mappings are
sanitized against that side's declared instance list before combining them.
A new payload cannot replace or add evidence for an unattempted sibling that
exists only in the saved metadata.

When the current payload has an explicit `instance_ids` list, those IDs are
treated as attempted: stale bindings for them are removed before current
evidence is installed. An explicitly empty update list leaves existing
bindings and counts intact. Legacy payloads without an `instance_ids` list
recover declared ownership from their mapping keys so their bindings are not
lost on the next merge.

## Trace collection

Persisted metadata that names a session outside the saved `instance_ids`
cannot be exported as that case's trace. The trace collection plan therefore
sees only the sanitized ownership map, keeping resumed runs aligned with the
cases they actually attempted.
