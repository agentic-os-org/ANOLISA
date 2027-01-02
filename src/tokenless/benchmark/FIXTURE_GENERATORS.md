# Fixture generator output contract

The L1 and L3 fixture generators are run by hand and their outputs are
committed, so regenerated files must be byte-stable across platforms for a
fixed reference revision. This contract covers the two generators below; other
benchmark scripts may use their own writers.

## Scripts

- [gen_fixtures.py](l1-compressor/python/gen_fixtures.py) writes the canonical
  L1 JSON fixtures under `l1-compressor/fixtures/`.
- [gen_scenarios.py](l3-scenario/assets/scripts/gen_scenarios.py) writes the
  generated L3 pipeline, scenario, and tool-schema JSON assets under
  `l3-scenario/assets/`. The four hand-maintained runtime overlays
  (`scenario/agentic/search_runtime.json`,
  `scenario/logs/buildlog_runtime.json`,
  `scenario/text/html_runtime.json`, and
  `scenario/text/tabular_runtime.json`) are not produced by this script.

Both scripts:

- encode JSON as UTF-8 bytes with explicit `\n` line endings, avoiding the
  CRLF translation that `Path.write_text` performs on Windows;
- write to a temporary file in the destination directory and replace the target
  with `os.replace`, so an interrupted or failed write cannot leave a partial
  fixture in place;
- preserve an existing target's mode, or apply the process umask for a new
  target, before replacement;
- remove the temporary file when replacement fails without masking the
  original error.

`gen_fixtures.py` reports the encoded payload size in bytes, not the character
count of the JSON string. `gen_scenarios.py` records the reference checkout's
revision and tracked-dirty state in each asset's `source` block. A valid
`git rev-parse HEAD` is kept even when `git status` fails or times out; only the
dirty state is then unknown, and malformed or empty revision output is recorded
as unknown.

## Regenerating

```sh
python3 src/tokenless/benchmark/l1-compressor/python/gen_fixtures.py
python3 src/tokenless/benchmark/l3-scenario/assets/scripts/gen_scenarios.py \
  --headroom ~/git_repo/the-reference
```

Review the generated diff before committing. The L3 generator intentionally
stays a manual step because the reference agentic conversation generator mints
UUID tool-call ids that are not controlled by `random.seed`.

## Tests

CI runs both suites through the plain-python3 Makefile targets
`test-benchmark-l1-worker` and `test-benchmark-l3-worker` (prerequisites of
`test-integration`). Run them directly with:

```sh
python3 src/tokenless/benchmark/l1-compressor/tests/test_gen_fixtures.py
python3 src/tokenless/benchmark/l3-scenario/tests/test_gen_scenarios.py
```
