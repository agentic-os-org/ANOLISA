# Session Trace Tool-Result Images Examples

## Text and image tool result

A `toolResult` with text `URL: fixture` and an image using `mimeType: image/png`
converts to:

1. An assistant message with the `tool_use` block.
2. A user message whose `tool_result.content` is only the text block.
3. A user message whose `content` is the converted image block.

The image keeps `data` unchanged, sets `mime_type: image/png`, and uses
`source_path: null` when the session omitted it. An image-only result keeps the
nested empty text fallback and adds one separate user image message. Multiple
images in one result share that message in input order.

## Field fallbacks

| Session block fields | Converted `mime_type` |
|---|---|
| `mime_type: image/png` | `image/png` |
| `mime_type: ""`, `mimeType: image/webp` | `image/webp` |
| `mimeType: image/png` | `image/png` |
| Neither field present | `image/jpeg` |

`data` defaults to `""`. `source_path` keeps its original value, including
non-ASCII paths.

## Unchanged cases

- Text-only results add no synthetic image message.
- Prompt image blocks still produce `media_load`; tool images add none.
- Dispatch `response_body` and `response_status` reflect only text.
- An assistant reply after the image result remains `trace_end.final_text`.
- A session ending with an image result has `final_text: ""` and no error.
