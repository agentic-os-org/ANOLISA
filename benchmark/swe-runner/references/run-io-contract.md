# Run I/O Contract

This note defines the file boundary shared by input manifests and OpenClaw
configuration redaction.

## Regular-file eligibility

`file_record(path)` resolves the supplied path without expanding a link. It
publishes a content digest only when the directory entry itself is a regular
file. The following shapes return the stable absent form

```json
{"path": "...", "exists": false}
```

- a missing path
- a directory
- a direct symbolic link, including a broken link
- an entry whose metadata cannot be read

The absent form has no `sha256` or `bytes` member. A regular file keeps both
members, and its digest is computed with bounded reads.

## Read identity

The digest helper checks the opened descriptor and compares its device and inode
with the entry observed before opening. A replacement during the read raises an
I/O error. This prevents a path that changes during manifest creation from
publishing evidence for a different object.

## JSON redaction

`redacted_json_file(path)` uses the same regular-entry check. A direct link
returns `null`, while a local regular file is decoded, finite-number checked,
and recursively redacted. The raw file record and the redacted section thus
cannot disagree about link eligibility.

Directory fingerprints apply the same policy to every descendant. Link entries
are omitted and are never traversed, even when they point back into the profile
or to an external directory.

## Consumer expectations

Consumers can compare records without special-casing a link

- `exists` is a boolean describing the entry at `path`.
- `path` is retained even when the entry is absent.
- `sha256` is present only for an eligible regular file.
- `bytes` is the number of bytes hashed from that file descriptor.
- an absent record never contains a stale digest from an earlier attempt.

Consumers can treat a null redacted section as an unusable configuration. The
raw file record still carries the path and absence state, which makes the
provenance decision observable without copying content.

## Replacement handling

The identity comparison is intentionally performed before content is consumed.
It uses the device and inode from `lstat` and the opened descriptor. A mismatch
means the path changed between the two observations. The helper raises an I/O
error, and callers do not publish a partial digest.

The redaction reader performs the identity comparison after decoding as well.
If a path is replaced during parsing, the decoded value is discarded and the
manifest records a null redacted section. This keeps a late replacement from
turning a safe path check into an external-content record.

## Write destinations

Evidence writers apply the same link boundary to their destinations.
`write_evidence_json()` returns `None` and logs a warning when the output
directory or the evidence subdirectory is a symbolic link or a Windows NTFS
directory junction, so evidence JSON cannot be published into a linked target
outside the output root. Regular directories continue to receive writes, and an
existing regular evidence file is replaced atomically.

## Local dataset digests

For local `.json` and `.jsonl` datasets, `evaluate` hashes the exact UTF-8
bytes yielded by the streaming reader into `local-dataset.sha256`. Empty
chunks do not change the digest, and decoding stops at the current member
boundary or a definite syntax error instead of reading the rest of the file.
A failed read aborts before any digest is written. A valid dataset still
yields every row and hashes the complete file; the original bytes and
resume comparison are unchanged.

## Compatibility

The record shape for ordinary files is unchanged. Existing consumers that read
`path`, `exists`, `sha256`, and `bytes` continue to work. Missing, directory,
permission-denied, broken-link, and direct-link inputs share the same absent
shape, so callers can handle them with one branch.

The digest loop remains bounded and does not retain the complete source in
memory. Directory fingerprints retain sorted relative paths and canonical JSON
hashing. These properties make repeated manifest generation deterministic for
unchanged regular entries while keeping link traversal out of the contract.
The contract is safe to consume on repeated resume and retry passes.
It also makes an absent entry distinguishable from an empty regular file.
