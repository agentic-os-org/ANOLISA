# Native Node TAP captures

[中文说明](README_zh.md)

Node.js 20.20.2 recorded the passing fixture on Windows x64 with the older
duration-only TAP records. Node.js 24.13.0 recorded the mixed fixture with
a real assertion failure, a skip, a TODO, nested tests, and typed pass records.

Each log came from the adjacent JavaScript fixture using
`node --test --test-reporter=tap`. [Provenance](provenance.json) records the
actual exit codes and SHA-256 digests. The capture paths are replaced with
a fixture path. The UTF-8 files use LF, and the integration test also
replays them with CRLF and shell output framing.
