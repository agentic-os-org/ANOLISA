# Session map separator contract

## Scope

The ClawEval token audit reads `session_map.json` entries written on the host
that produced the batch. Windows hosts write relative references with
backslashes; POSIX hosts and the audit index use forward slashes.

## Normalization

- Replace every backslash in `session_file` and `trace_file` with a slash.
- Strip leading `./` segments before matching local audit files.
- Keep parent references such as `../outside.session.jsonl` unchanged so they
  never match discovered local evidence.
- Normalize only for lookup and ambiguity counting; never open a path supplied
  by the session map.

## Ambiguity

Both separator spellings identify the same source file. Two entries that name
`sessions/T001_t1_saved.session.jsonl` and
`sessions\\T001_t1_saved.session.jsonl` count as duplicate claims for the same
session, and the audit leaves the files unmatched instead of choosing one.

## Compatibility

Forward-slash mappings, same-stem direct pairs, legacy trace headers without a
`task_id`, and invalid external references keep their existing behavior.

See `tests/test_session_map_separator_lookup.py` for separator regressions.
