# Read-Only Metadata Mapping Examples

## Source isolation

```python
source = {"session_id": "sess-1", "nested": {"k": 1}}
view = ReadOnlyMapping(source)
source["session_id"] = "changed"
source["nested"]["k"] = 2
```

`view["session_id"]` remains `"sess-1"` and `view["nested"]` remains
`{"k": 1}`. Adding or deleting source keys does not change `len(view)` or
`list(view)`.

## Nested read isolation

```python
view = ReadOnlyMapping({"nested": {"items": [1, 2]}})
nested = view["nested"]
nested["items"].append(3)
```

A subsequent `view["nested"]` still returns `{"items": [1, 2]}`.

## Copy isolation

`view.copy()` and `copy.deepcopy(view)` both return plain dictionaries. Their
nested lists and dictionaries can be mutated freely without changing the view.
In one `copy.deepcopy([view, view])` call both list entries reference the same
copied dictionary, while the view remains unchanged.

## Rejected inputs

- `ReadOnlyMapping(None)`, lists, tuples, strings, bytes, and iterators raise
  `TypeError` mentioning that a mapping is required.
- `ReadOnlyMapping({1: "a"})`, `ReadOnlyMapping({b"k": 1})`, and
  `ReadOnlyMapping({None: 1})` raise `TypeError` mentioning string keys.

## Accepted inputs

- Plain dictionaries with string keys, including empty dictionaries.
- `MappingProxyType` snapshots; later changes to the backing dictionary do
  not leak into the view.
- Custom `Mapping` subclasses; nested values are snapshotted during
  construction.

## Preserved behavior

- Missing keys still raise `KeyError`.
- Iteration order follows the source mapping order at construction time.
- Scalars such as strings, numbers, booleans, and `None` round-trip unchanged.

## Nested containers preserved by value

- Lists of dictionaries remain equal after snapshotting.
- Tuples containing lists are deep-copied, so mutating the source list does
  not change the tuple inside the view.
- Sets and other deep-copyable values round-trip through `view.copy()`.
- `None`, integers, floats, booleans, and strings are returned unchanged.

## Empty mapping behavior

`ReadOnlyMapping({})` has length zero, iterates empty, returns `{}` from
`copy()`, and returns `{}` from `copy.deepcopy(view)`. Source mutation after
construction cannot make an empty view non-empty.
