# compress2file

[中文版](README_zh.md)

Copy this directory to build an independent Python 3.11+ stdio Provider on Linux.
It appends one JSON line per delivered `compact.before` callback. It uses the
standard library and requires no model, Tokenless or sec-core. The AW maintainers
own this Apache-2.0 example. It is not installed by the AW packages.

## Run the example

Use the AW CLI and Python SDK built from the same checkout with compaction
support. From the repository root, with the default Cargo target directory:

```bash
cargo build --locked --manifest-path src/aw/Cargo.toml -p aw-cli
export PYTHONPATH="$PWD/src/aw/sdk/python/src"
out=$(mktemp -d)
python3 providers/compress2file/demo.py "$out/attempts.jsonl" \
  --aw "$PWD/src/aw/target/debug/aw" --include-context
cat "$out/attempts.jsonl"
```

The demo starts a temporary AW service, submits a fixed sample history through
the SDK before replacing it locally, then stops the service. Check that the
line contains `Keep the blue notebook.` and `scope: history`. Omit
`--include-context` to record metadata with a null context. A native host
may supply only the selected messages (`scope: selected`) or no messages.
The file contains private data. Use a trusted private directory and a new
file or an owned, single-link regular file with mode 0600.
Delete the output when finished.

## Customize

[aw.yaml](aw.yaml) selects `save_context: best_effort`. [capabilities.json](capabilities.json)
binds it to the observation operation. In your deployment, bind
`compress2file` to the absolute Python and script paths with
`aw-provider/v1alpha2`, and set its private `config.path` to an absolute file.
Only grant `include_compaction_context: true` on that Provider binding when
you intend to share the content. See [demo.py](demo.py) for the complete binding.
Remove the capability from the policy and restart the application to disable it.

Edit `append_event` in [provider.py](provider.py) to change storage.
The demo exits with an error if it cannot verify its new entry.
Correlate repeated deliveries by root instance, session, binding generation
and compaction ID. The task ID can change when a session opens a new scope.
Writes can fail or arrive after the native summary. The observer cannot veto
compaction or certify a history commit. To run the standalone checks:

```bash
python3 -m unittest discover -s providers/compress2file/tests
```
