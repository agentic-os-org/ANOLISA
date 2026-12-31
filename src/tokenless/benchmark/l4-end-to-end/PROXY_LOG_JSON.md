# Proxy log JSON resilience

`extract_tool_results.py` reads proxy JSONL logs and skips lines that fail
JSON decoding. Deeply nested JSON (`RecursionError`) and oversized integer
literals (`ValueError` from Python's integer-string digit limit) are now skipped
the same way as truncated JSON, so one bad line cannot abort tool-result
extraction.
