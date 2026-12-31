# Model credential validation

Use this reference when a ClawEval configuration or probe script reports
that a field contains whitespace, control or format characters.

## Which inputs are checked?

The scripts pass API keys, base URLs and model IDs to
[`clean_credential`](../scripts/credential_validation.py). Validation applies
to the text received by the helper, including decoded YAML strings.

| Script | Input sources | Action on invalid characters |
| --- | --- | --- |
| `configure_model.py` | CLI flags and model environment settings, including interactive defaults | Exits with status 1 before writing YAML |
| `check_api_key.py` | Direct flags or model, judge and simulator YAML fields | Exits with status 2 before probing any role |
| `check_judge_multimodal.py` | CLI flags, judge YAML or selected `JUDGE_*` variables | Exits with status 1 before probing |

## What counts as blank?

- Missing or null values and strings containing only ASCII spaces, tabs,
  carriage returns and line feeds produce an empty result. Each caller
  decides whether to use a default, inherit a setting or require a value.
- Unicode space separators (`Zs`), including nonbreaking spaces, are trimmed
  at the edges. A string made entirely of these spaces also becomes empty.
- Line and paragraph separators (`Zl` and `Zp`) always fail validation.
  In a double-quoted YAML scalar, `"\L"` and `"\P"` decode to these characters.
  Neither can select a fallback address or another role's key.
- Outside the ASCII blank exception, controls, format characters and
  surrogates are rejected anywhere. Internal whitespace is invalid.
  Accepted text keeps its original case and Unicode spelling.

## Correct a rejected value

Use the field name in the diagnostic to locate the flag, variable or YAML
entry. Re-enter the intended value on a single line and rerun the command.
Keep the value out of terminal logs and issue reports. To request a default,
omit the optional setting where the script allows it.

Callers should pass the original text to the helper. Python's `str.strip()`
can erase a line separator before validation. Interactive prompt text in
`configure_model.py` already undergoes this trimming before the helper runs.
