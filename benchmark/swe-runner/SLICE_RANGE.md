# Dataset slice ranges

`run --slice START:END` (and `DatasetConfig.slice_range`) selects a contiguous
range of instances after the dataset and filters are applied.

## Accepted forms

- `0:5` — the first five instances.
- `10:` — from instance 10 to the end of the list.
- `:5` — the same as `0:5`.
- `-131:` — a negative bound is passed through to Python slicing.

An empty start means `0` and an empty end means `-1` (open ended).

## Validation

`parse_slice_range()` in `swe_runner.common.models` validates the string and
returns a `(start, end)` tuple. `DatasetConfig` runs it as a field validator
(`validate_slice_range`), so a malformed value such as `0:abc`, `1:2:3`, `5` or
an empty string fails with a Pydantic validation error naming `slice_range`
instead of raising a bare `ValueError` later inside `get_slice()`.

Bounds must be plain decimal integers with an optional sign; whitespace,
decimals and other characters are rejected.

## Regression coverage

`tests/unit/common/test_slice_range_validation.py` covers the supported forms,
the malformed inputs above, the field-level rejection, and `get_slice()`
returning `None` when no slice is configured.
