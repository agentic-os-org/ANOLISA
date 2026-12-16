# compress2file

[中文版](README_zh.md)

`compress2file` is a standalone Python 3.11+ stdio Provider example on Linux that appends one JSON line per delivered `compact.before` callback.
It uses only the Python standard library and requires no LLM, Tokenless, or sec-core backend.
AW packages do not install this directory; copy it when building your own pre-compaction observer.

## Run the example

Prerequisites: Linux host, repository-pinned Rust toolchain, and Python 3.11+.

> [!WARNING]
> Output files contain private conversation history when `--include-context` is enabled. Write to a trusted private directory using a new file or an owned, single-link regular file with mode `0600`, and delete the output when finished.

Run these steps from the repository root (using the default Cargo target directory):

1. Build `aw` from this checkout.

   ```bash
   cargo build --locked --manifest-path src/aw/Cargo.toml -p aw-cli
   ```

2. Run the demo with compaction context enabled and inspect the output.

   ```bash
   export PYTHONPATH="$PWD/src/aw/sdk/python/src"
   out=$(mktemp -d)
   python3 providers/compress2file/demo.py "$out/attempts.jsonl" \
     --aw "$PWD/src/aw/target/debug/aw" --include-context
   cat "$out/attempts.jsonl"
   ```

3. Confirm that the JSON line includes `Keep the blue notebook.` and `"scope": "history"`.

The demo starts a temporary AW service, delivers a sample history before local replacement, verifies the written entry, and stops the service.
Omit `--include-context` to log metadata with `"context": null`. Native hosts may supply only selected messages (`"scope": "selected"`) or metadata only.

4. Delete the temporary directory after verification.

   ```bash
   rm -rf "$out"
   ```

## Customize and deploy

1. Review [aw.yaml](aw.yaml) (`save_context: best_effort`) and [capabilities.json](capabilities.json).
2. In your deployment file (see [demo.py](demo.py) for a complete example), bind `compress2file` with `aw-provider/v1alpha2` using absolute paths for Python, `provider.py`, and private `config.path`.
3. Set `include_compaction_context: true` on the Provider binding only when you intend to share conversation content with this Provider.
4. Edit `append_event` in [provider.py](provider.py) to change the storage target.
5. Run the standalone unit tests after changes.

   ```bash
   python3 -m unittest discover -s providers/compress2file/tests
   ```

   Confirm that `unittest` finishes with `OK`.

6. To disable this Provider, remove `save_context` from your policy and restart the application.

### Delivery semantics

- Correlate repeated deliveries by root instance, session, binding generation, and compaction ID. A task ID can change when a session opens a new scope.
- Writes can fail or arrive after the native summary finishes. This observer cannot veto compaction or confirm a history commit.

Maintained by the AW maintainers under [Apache-2.0](../../LICENSE).
