# JSON column parsing safety

`parse_json_column()` in `trace_extraction/helpers.py` is documented to return
`[]` for malformed JSON columns. It now also returns `[]` for deeply nested
arrays (`RecursionError`) and oversized integer literals (`ValueError` from
Python's integer-string limit), so a bad SQLite JSON column cannot abort or
crash trace extraction.
