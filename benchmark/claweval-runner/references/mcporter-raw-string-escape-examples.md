# Raw MCPorter JavaScript escape examples

The raw output mode prints a Node-inspected object containing a JavaScript
string literal. The decoder evaluates only the supported literal escapes and
never executes JavaScript.

## Accepted escapes

| Input escape | Decoded value |
|---|---|
| `\\n`, `\\r`, `\\t` | newline, carriage return, tab |
| `\\x41` | `A` |
| `\\u0041` | `A` |
| `\\u{1F600}` | `😀` |
| `\\uD83D\\uDE00` | one astral character |
| `\\uD800` | one lone surrogate code unit |

A high surrogate followed by a valid low surrogate is combined into one
Unicode character. A high surrogate followed by anything else remains a single
code unit, matching the original JavaScript string value. Code point escapes
accept one to six hexadecimal digits and must not exceed `0x10FFFF`.

Line continuations join adjacent text without adding a separator:

- backslash followed by LF;
- backslash followed by CR;
- backslash followed by CRLF;
- backslash followed by Unicode line separator U+2028 or paragraph separator
  U+2029.

## Rejected inputs

The decoder returns no value for:

- truncated `\\x`, `\\u`, or `\\u{...}` escapes;
- non-hexadecimal digits in an escape;
- an empty code point escape or one longer than six digits;
- a code point above `0x10FFFF`;
- an unescaped LF, CR, U+2028, or U+2029 inside a quoted string literal;
- a trailing backslash with no escape character.

A raw payload wrapped in Node warning diagnostics is trimmed before parsing.
For example, a plain `(node:123) Warning: ...` line at the top and the trace
warning hint at the bottom do not prevent the inner text from being returned.

## Raw payload shape

A raw payload contains one text block and an `isError` marker. A successful
payload looks like:

```text
{ content: [ { type: 'text', text: 'ok' } ], isError: false }
```

A failing payload adds a structured status:

```text
{ content: [ { type: 'text', text: 'oops' } ], structuredContent: { clawEvalStatus: 503 }, isError: true }
```

Only the text field is decoded. Structured status fields must be unquoted
numeric HTTP error codes in the range 400 to 599. A quoted status, an extra
field, or a second text block is rejected as an ambiguous receipt.

## Decoding examples

- `'a\\u{1F600}b'` becomes `a😀b`.
- `'a\\uD83D\\uDE00b'` becomes `a😀b`.
- `'a\\\nb'` becomes `ab` because the backslash-newline pair is a line
  continuation, while `'a\\nb'` becomes a two-line string.
- `'a\\x41b'` becomes `aAb`.
- `'a\\uD800b'` keeps one lone surrogate code unit between the letters.
- `'a\\uZZZZb'` and `'a\\u{110000}b'` are rejected.
- `'a\\u{12G4}b'` is rejected because the code point digits must be hex.

## Interaction with diagnostics

Warnings are trimmed before the raw payload is decoded. A plain Node warning
at the top of the output and a trace warning hint at the bottom therefore do
not hide the text block. A raw payload without warnings follows the same code
path and returns the same value.
