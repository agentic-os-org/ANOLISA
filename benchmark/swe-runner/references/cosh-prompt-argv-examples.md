# Cosh prompt argv examples

These examples show how prompt text is transformed before it becomes the final
argument to the cosh executable.

## Prompt text

| Input prompt | Argument text |
|---|---|
| `fix the bug` | `fix the bug` |
| `line1\nline2` | unchanged two-line text |
| `a\x00b` | `a\\x00b` |
| `a\ud800b` | `a\\ud800b` |
| `\U0001f680` | unchanged emoji character |

The escaped forms are literal text. The original NUL byte and lone surrogate
code unit never appear in the command argument. Newlines, tabs, and printable
Unicode are not escaped.

## Commands

With a zero or negative turn limit:

```text
[cosh, --yolo, <normalized prompt>]
```

With a positive turn limit of seven:

```text
[cosh, --yolo, --max-session-turns, 7, <normalized prompt>]
```

The prompt is always last. The turn option is placed before the prompt and is
omitted when the limit is not positive.

## Path handling

Accepted path examples include `cosh`, `./cosh`, `/opt/bin/cosh`, paths
with literal spaces, and tilde paths that expand to an available home
directory. Rejected path examples include empty or whitespace-only text,
directory syntax, control characters, NUL bytes, and lone surrogate code
points.

## Preparation and execution

Preparation builds the prompt, normalizes it, and stores the normalized value
on the prepared run. Execution normalizes the prepared prompt again and builds
the final command. Both entry points therefore produce the same argument text
for the same prompt.

## Edge cases

- A prompt containing two NUL bytes produces two literal escape markers.
- A prompt containing both a NUL byte and a lone surrogate escapes both
  values and preserves the surrounding text in order.
- A prompt that is only a NUL byte still produces a non-empty escaped
  argument and is not treated as a blank prompt.
- A prompt with a valid emoji character keeps the emoji unchanged.
- A prepared run whose prompt is replaced after preparation is normalized
  again during execution.
- A cosh path containing a lone surrogate is rejected during adapter
  construction even when the rest of the path is valid.

## Verification checklist

1. Construct the adapter with the intended executable path.
2. Confirm ordinary prompt text is unchanged in the command.
3. Confirm no NUL byte or lone surrogate appears in any command argument.
4. Confirm the prompt remains the final argument.
5. Confirm the turn-limit option appears before the prompt only when the
   limit is positive.
