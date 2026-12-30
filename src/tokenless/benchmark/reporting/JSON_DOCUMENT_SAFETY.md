# Reportgen JSON document safety

`reportgen.model.read_json()` and `reportgen.l4.read_predictions()` decode
UTF-8 input and treat malformed JSON, deeply nested documents, and oversized
integer literals as unreadable report input. On interpreters whose decoder
enforces the recursion and integer-digit limits, these inputs raise
`ReportError` instead of leaking `RecursionError` tracebacks.
`read_predictions()` additionally requires its document to be an object or
array.
