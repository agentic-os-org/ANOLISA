# COSH manifest contract

`cosh_manifests.py` keeps the checked-in `cosh-extension.json` files aligned
with `packaging/released-skills.txt`. The catalog owns the `skills` list; every
other manifest field is preserved.

## Manifest locations

| File | `skills` entries |
|------|------------------|
| `cosh-extension.json` (repository root) | `category/skill` for every released Skill |
| `<category>/cosh-extension.json` | `skill` for released Skills in that category |

A category manifest is expected for every category that has a released Skill
or an existing category manifest. Categories are checked in sorted order.

## Validation rules

- Duplicate object members are rejected before any comparison or rewrite, and
  the diagnostic includes the JSON path of the repeated key (for example
  `$.metadata.source` or `$.items[0].id`). Decoding happens with
  `object_pairs_hook`, so escaped spellings such as `"\u0073kills"` collide
  with `skills`, and nested objects and arrays are checked too.
- Check mode (`cosh_manifests.py`) exits `1` and lists the relative paths of
  manifests whose `skills` list differs from the catalog. It never writes.
- Write mode (`cosh_manifests.py --write`) validates every manifest before
  rewriting any of them. A duplicate or malformed manifest leaves all earlier
  manifests byte-for-byte unchanged.
- Rewrites keep the existing key order, preserve non-ASCII text, and end with
  one newline. Running write mode twice is idempotent.

## Related checks

`release_catalog.py` reads the same catalog for manifest filtering and staging.
Run the focused COSH manifest tests and the adjacent release-catalog tests
after changing either script.
