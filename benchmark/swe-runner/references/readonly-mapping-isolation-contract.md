# Read-Only Metadata Mapping Isolation Contract

`ReadOnlyMapping` is the metadata view passed to agent extension collectors.
Collectors must be able to read metadata and take defensive snapshots without
being able to mutate the runner's original metadata or observe later changes
to it. The view is also deep-copyable because collectors commonly call
`copy.deepcopy(metadata)` and `MappingProxyType` cannot be deep-copied.

## Construction

- The constructor accepts any `Mapping` with string keys.
- Non-mapping inputs raise `TypeError` naming the received type.
- Non-string keys raise `TypeError` naming the key type.
- Construction snapshots the mapping recursively, so later changes to the
  caller's dictionary, nested dictionaries, lists, or tuples do not change
  the view.
- `MappingProxyType` and custom `Mapping` subclasses are accepted.

## Reads

- `view[key]` returns an isolated deep copy of the stored value. Mutating a
  returned nested dictionary or list does not change the view or future reads.
- Missing keys raise `KeyError` with the requested key.
- Iteration, keys, items, and length reflect the construction-time snapshot.

## Copies

- `view.copy()` returns a plain `dict` with recursively isolated values, not a
  shallow copy that shares nested containers.
- `copy.deepcopy(view)` returns a plain `dict` and memoizes the copy so
  repeated references in one deepcopy operation share the copied dictionary.
- Mutating a copy never changes the view or the original source mapping.

## Runner integration

`collect_result_metadata` already passes each collector its own deep-copied
mapping. The strengthened view guarantees the same isolation for direct
callers and for nested values within one collector's snapshot.

## Error messages

- Non-mapping: `ReadOnlyMapping requires a mapping, got <type>`.
- Non-string key: `ReadOnlyMapping keys must be strings, got <type>`.

Validation happens before any snapshot is stored, so a rejected construction
never exposes a partially copied view. The stored snapshot is a new plain
dictionary; source objects are never retained by reference.

## Compatibility

Existing collectors that read scalar metadata, call `copy.deepcopy`, or use
`dict(view.items())` see the same values and types as before. Collectors that
previously relied on shared mutable nested objects now receive independent
copies, matching the read-only contract.

## Verification notes

- Mutating the source after construction must not alter reads, iteration, or
  length.
- Mutating values returned by `__getitem__` must not alter later reads.
- Mutating a `copy()` or `deepcopy()` result must not alter the view.
- Deepcopy memoization keeps repeated references identical within one copy.
