# ClawEval Runner Configuration Notes

## OpenClaw config updates

`scripts/configure_openclaw.py` rewrites `openclaw.json` atomically after
validating JSON numbers and repeated keys. Malformed JSON and unreadable paths
already exited with a clean error; configurations nested too deeply to decode
or serialize now do the same instead of printing a `RecursionError` traceback,
leaving the existing file and its permissions untouched with no temporary file.

The same rule applies to `--config`, `OPENCLAW_CONFIG`, the default path, and a
monkeypatched `OPENCLAW_CONFIG` global. Other tools that read or rewrite
`openclaw.json` (`check_openclaw_env.py`, the runner, `setup_env.py`, and
`prompt_task.py`) are out of scope for this change and tracked as a follow-up.

On CPython 3.12+ the C JSON scanner limit depends on C-stack headroom, so
moderately deep JSON (for example depth 2100) may parse and then fail during
serialization; Python 3.14 may parse deeply nested balanced JSON instead of
raising `RecursionError`. Either way the script exits cleanly, with a clean
error (non-object or failed write) or with a clean rewrite.

## Deep YAML configuration

`scripts/configure_model.py` treats a YAML document that exceeds the parser's
safe nesting depth as a configuration error and reports `YAML nesting is too
deep` without exposing a Python traceback. The failed read does not rewrite,
truncate, or replace the existing configuration file. The same unchanged-file
guarantee applies when a later validation or write step fails.

```bash
cd benchmark/claweval-runner
uv run pytest --noconftest -q \
  tests/test_openclaw_deep_json.py \
  tests/test_configure_openclaw_numbers.py \
  tests/test_configure_scripts_failures.py
```

## Duplicate YAML keys in credential checkers

`scripts/check_api_key.py` and `scripts/check_judge_multimodal.py` reject
repeated mapping keys when reading a ClawEval YAML config. Previously PyYAML
silently kept the last `model:` or `judge:` section; now both tools report a
clean `duplicate key` error without a traceback. Valid configs and merge-key
overrides continue to load normally.

```bash
cd benchmark/claweval-runner
uv run pytest --noconftest -q tests/test_credential_checkers_duplicate_yaml.py
```

## Non-UTF-8 consoles in task helpers

`scripts/run_task_compare.py` and `scripts/prompt_task.py` configure stdout and
stderr with `errors="replace"`, so emoji status markers or model replies never
abort on ASCII/GBK consoles. When the output encoding cannot represent the
status emoji, `run_task_compare.py` falls back to `OK` / `FAIL` in tables and
summaries instead of printing identical replacement characters.

```bash
cd benchmark/claweval-runner
uv run pytest --noconftest -q tests/test_task_scripts_ascii_stdio.py
```

## Runtime path home expansion

`ce_runner.runtime_paths` (used by trace conversion and MCP bridge
entrypoints) rejects relative, blank, or control-character home directories
before expanding `~`. A relative `HOME=.` previously turned `~/trace.jsonl`
into a path relative to the working directory, allowing output validation to
resolve or overwrite local files. Absolute homes, named-user homes with an
absolute password-database entry, literal `./~/` paths, and plain relative
paths keep their existing behavior.

```bash
cd benchmark/claweval-runner
uv run pytest --noconftest -q \
  tests/test_runtime_path_validation.py \
  tests/test_runtime_home_paths.py
```

See [the runtime path home contract](references/runtime-path-home-contract.md)
for accepted sources, expansion examples, and validation helper semantics.
