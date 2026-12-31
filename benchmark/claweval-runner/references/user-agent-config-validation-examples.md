# UserAgent Task Configuration Examples

## Accepted personas

- `terse`
- `line one\nline two`
- `tab\tseparated`
- `persona: careful, polite.`
- `\u4e2d\u6587\u4eba\u8bbe` and `emoji \U0001f680`

## Personas normalized to empty

- Non-strings: `None`, `123`, `1.5`, `True`, lists, mappings.
- NUL and C0 controls: `\x00`, `\x01`, `\x08`, `\x0b`, `\x0c`, `\x1b`,
  `\x1f`, and `\x7f`.
- C1 controls: `U+0080`, `U+0085`, `U+009F`.
- Format characters: zero-width space `U+200B`, BOM `U+FEFF`.
- Surrogates: lone high `U+D800` and lone low `U+DFFF`.
- Separators: line separator `U+2028` and paragraph separator `U+2029`.
- Any of the above anywhere in the string drops the whole persona to `""`.

## Accepted API keys

- `k`, `key`, `key-123`, `sk-test-123`
- ` sk-test `, ` key ` (outer spaces are ignored by the blank check)

## Rejected API keys

- Missing key, `None`, empty string.
- Whitespace-only: `" "`, `"   "`, `"\t"`, `"\n"`, `" \r\n "`, `"  \u00a0  "`.
- Non-strings: `1`, `True`, `["key"]`, `{"key": "value"}`, `b"key"`.
- Strings with controls or formatting: `key\x00`, `key\n`, `key\t`,
  `key\x7f`, `key\u200b`, `key\ufeff`, `key\ud800`, `key\u2028`.

## Disabled settings

When `enabled` is `False`, the dialogue stays disabled regardless of the API
key value. When `ua_config` is missing, not a mapping, or lacks `api_key`, the
dialogue is also disabled.

## Unchanged behavior

`max_rounds` still accepts only non-negative integers and falls back to `8`
for strings, floats, booleans, negatives, or other malformed values; `0`
remains valid. Non-mapping `user_agent` blocks still yield default settings.

## Helper usage examples

- `_normalize_persona("ok")` returns `"ok"`; `_normalize_persona(None)` and
  `_normalize_persona("bad\x00")` return `""`.
- `_valid_api_key("k")` returns `True`; `_valid_api_key("   ")`,
  `_valid_api_key(1)`, and `_valid_api_key("key\ud800")` return `False`.
- `_has_forbidden_persona_char("ok")` returns `False`; the same call with a
  NUL, ESC, DEL, C1 control, zero-width space, lone surrogate, or separator
  returns `True`.

## Dialogue selection examples

- Enabled with `{"api_key": "k"}` -> enabled.
- Enabled with `{"api_key": "   "}` -> disabled.
- Enabled with `{"api_key": 1}` -> disabled.
- Enabled with `{}` or `None` -> disabled.
- Disabled with `{"api_key": "k"}` -> disabled.

## Multi-line and Unicode personas

- `line one\nline two` stays intact because line feeds are allowed.
- `tab\tseparated` stays intact because tabs are allowed.
- `a\r\nb` stays intact because carriage returns are allowed.
- CJK text, accented text, punctuation, and emoji are preserved exactly.
- A persona containing `left\x00right` becomes `""` in full; only the bad
  character is not stripped out.

## Settings object examples

- `{"enabled": True, "persona": "bad\x00", "max_rounds": 3}` yields
  `UserAgentSettings(enabled=True, persona="", max_rounds=3)`.
- `{"enabled": False, "persona": "bad\ud800"}` yields
  `UserAgentSettings(enabled=False, persona="", max_rounds=8)`.
- Non-mapping `user_agent` values such as `None`, strings, lists, booleans,
  and numbers yield `UserAgentSettings()`.

## Validation ordering

Persona validation runs during settings normalization before any dialogue or
trace conversion decision, so invalid persona text never reaches prompt
construction. API-key validation runs only after the enabled flag and mapping
checks succeed.
