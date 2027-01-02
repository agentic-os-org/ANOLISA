# Terminal Control Text Contract

Model-authored text reaches several cosh-shell surfaces: question panels,
activity rows and details, tool invocation cards, recommendation panels,
approval receipts, and provider-native shell transcript command headings.
Those strings are untrusted terminal input.

## Contract

Before such text is wrapped, measured, or written, cosh-shell passes it
through `sanitize_terminal_text`:

- `\n` is preserved so multi-line content keeps its layout.
- `\t` becomes a single space so shell arguments remain readable.
- Other control characters (`char::is_control`, including ESC, C1, BEL,
  and lone CR) are removed.
- Unicode line and paragraph separators (U+2028 and U+2029) are removed.

The render path and the row-counting path must use the same sanitized
text so the recorded height matches the physical rows written. The
approval card already followed this contract; the shared helper extends
it to the remaining surfaces.

## Verification

`ui/agent_render/tests/terminal_controls.rs` and the provider transcript
test in `activity/runtime_tests.rs` assert that plain and styled output
contain no active control bytes while visible text and line breaks
survive.
