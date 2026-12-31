# UserAgent Task Configuration Validation Contract

`ce_runner.user_agent_config` normalizes the `user_agent` block from
`task.yaml` for every runner and the trace converter. Malformed values fall
back to documented defaults instead of reaching prompt construction or the
UserAgent LLM call with invalid text or credentials.

## Persona normalization

`persona` is accepted only when it is a string whose characters are safe for
prompt text:

- Non-string values become `""`, preserving the existing fallback contract.
- Tabs, line feeds, and carriage returns are allowed because personas may be
  multi-line text.
- NUL, other C0 controls, DEL, C1 controls, format characters (`Cf`), lone
  surrogates (`Cs`), and line/paragraph separators (`Zl`/`Zp`) cause the whole
  persona to normalize to `""`.
- Valid Unicode text, punctuation, CJK text, and emoji are preserved without
  normalization or trimming.

`_has_forbidden_persona_char` performs the character scan and
`_normalize_persona` applies the string-type check and fallback.

## API-key gating

`user_agent_dialogue_enabled` enables the multi-round dialogue only when:

1. `UserAgentSettings.enabled` is literal `True`;
2. `ua_config` is a `Mapping`; and
3. `api_key` is a nonblank string without control, format, surrogate, or
   line/paragraph separator characters.

`_valid_api_key` implements the key check. Leading and trailing spaces around
an otherwise valid key are accepted; whitespace-only strings, non-strings
(numbers, booleans, lists, mappings, bytes), and strings containing forbidden
characters are rejected.

## Compatibility

`max_rounds` validation, `enabled` literal-`True` handling, non-mapping
`user_agent` fallback, and trace converter behavior are unchanged. Existing
consumers still receive `UserAgentSettings` with the same field names and
types.

## Helper functions

- `_has_forbidden_persona_char(value)` scans a string for lone surrogates,
  controls outside tab/newline/carriage-return, DEL/C1, format categories,
  and line/paragraph separators.
- `_normalize_persona(value)` returns the string when it is safe and `""`
  for non-strings or strings with forbidden characters.
- `_valid_api_key(value)` requires a string, rejects whitespace-only values,
  and rejects characters in `Cc`, `Cf`, `Cs`, `Zl`, or `Zp` categories.

## Regression expectations

- Invalid personas are normalized even when `enabled` is false, so later trace
  conversion or direct agent calls never see unsafe prompt text.
- Persona normalization does not change `enabled` or `max_rounds`.
- API-key validation does not require `base_url` or `model_id`; those fields
  keep their existing fallback behavior.
- A nonblank string key with outer ASCII spaces remains accepted.

All validation is read-only and does not mutate the input task mapping.
