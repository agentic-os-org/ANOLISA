# JSON document safety in L4 analysis helpers

`extract_tool_results.py` and `analyze_reproducibility.py` consume JSON
written by benchmark runs. Malformed,
deeply nested, or oversized integer documents are treated as unreadable input:
the individual document or report/result cell is skipped and a clean diagnostic
is returned instead of a `RecursionError` or `ValueError` traceback.
