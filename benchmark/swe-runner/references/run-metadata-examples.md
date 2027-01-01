# Run Metadata Examples

## Snapshot example

With `instance_ids=["a"]` and `session_ids={"a": "s1", "b": "s2"}`,
`to_payload()` emits `session_ids={"a": "s1"}` and leaves the input mapping
unchanged. With `instance_ids=[]`, no session or artifact mapping is emitted.

## Merge examples

| Saved metadata | Incoming metadata | Merged mapping |
| --- | --- | --- |
| `ids=["keep","retry"]`, `session_ids={keep: old, retry: old}` | `ids=["retry"]`, `session_ids={retry: new, keep: unrelated}` | `{keep: old, retry: new}` |
| `ids=["old"]`, `session_ids={old: prior, extra: ghost}` | `ids=["new"]`, `session_ids={new: fresh}` | `{old: prior, new: fresh}` |
| `ids=["case"]`, `session_ids={case: initial}` | `ids=[]`, `session_ids={case: spurious}` | `{case: initial}` |

A redo removes old evidence for attempted IDs even when every incoming entry
is rejected as blank or non-string. Unlisted keys and keys from other cases
never enter the merged mapping.

## Resume example

If saved metadata declares `instance_ids=["kept"]` while its session mapping
also mentions `outside`, a resumed write for `["new"]` exports only the
session for `kept`. The resulting `instance_ids` list is `["kept", "new"]`.
