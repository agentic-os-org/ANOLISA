# Session Trace Tool-Result Images Contract

`ce_runner.session_trace_converter` converts OpenClaw `toolResult` messages into
ClawEval trace events. Tools such as `BrowserScreenshot` and `ReadMedia` can
attach image blocks to a tool result. Those images must survive conversion.

## Trace shape

Conversion emits the existing user message with the text-only nested
`tool_result` block, then emits a separate user trace message for the images:

- `type` is `"message"` and `trace_id` matches the trace start.
- `message.role` is `"user"`, `message.reasoning_content` is `null`.
- `message.content` contains only image blocks from the tool result.
- `usage` has zero input and output tokens.
- `timestamp` matches the converted tool-result message timestamp.

The nested `tool_result.content` remains text-only. A result without text keeps
the existing empty text fallback; unknown non-text blocks are ignored there.

## Image block fields

Each converted image block contains exactly `type: "image"`, `data` (or `""`
when absent), `mime_type`, and `source_path` (or `null` when absent).
`mime_type` uses `mime_type`, then `mimeType`, then `"image/jpeg"`. Payloads are
copied without decoding, re-encoding, or validation.

## Preserved behavior

Text-only tool results add no image message. Tool dispatch bodies, statuses,
call counts, token totals, and prompt image `media_load` events are unchanged.
The final-text scan treats the tool-result user message and its synthetic image
follow-up as tool continuations, so a session ending with an image result is not
reported as an unanswered user follow-up. Genuine non-tool follow-ups still
trigger the existing unanswered-follow-up check.
