# Input manifest mapping examples

These examples show accepted and rejected collector contributions.

## Accepted collector output

```python
CollectedInputManifest(
    files={"file_a": {"path": "/a", "exists": False}},
    sections={
        "shared": {"alpha": 1, "nested": {"x": 10}},
        "proxy": MappingProxyType({"deep": MappingProxyType({"n": 2})}),
    },
)
```

The proxy values become plain dictionaries in the merged manifest. Nested
lists and dictionaries remain independent copies.

## Deep merge result

Given two collectors with sections:

```json
{"shared": {"alpha": 1, "nested": {"x": 10}}}
{"shared": {"beta": 2, "nested": {"y": 20}}}
```

the merged section is:

```json
{"shared": {"alpha": 1, "beta": 2, "nested": {"x": 10, "y": 20}}}
```

A later scalar replaces an earlier scalar. A later mapping merges into an
earlier mapping instead of replacing it.

## Rejected collector output

- `files=None`, `files=[]`, or `files="text"` fails with a type error.
- `sections=42` fails with a type error.
- A key of `1`, `None`, `("a", "b")`, `""`, `" "`, or a newline fails
  with a value error.
- Metadata that is not a mapping or has a non-string key fails with a type
  error before a collector sees it.

## Isolation checks

Mutating the merged manifest must not change the collector's original nested
dictionaries or lists. Mutating one collector's metadata view must not change
the original metadata or the view received by a later collector.
