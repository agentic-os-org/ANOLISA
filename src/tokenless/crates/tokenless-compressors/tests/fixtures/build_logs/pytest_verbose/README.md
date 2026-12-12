# Native pytest verbose logs

[中文](README_zh.md)

The passing run contains 48 parametrized results. The mixed run adds failure,
skip, expected-failure and unexpected-pass results. Both captures came from
Windows pytest. [Provenance](provenance.json) records the exact arguments, runner
versions, exit codes, and SHA-256 digests.

The capture script removes the machine's working-directory and interpreter
paths and writes UTF-8 with LF. The public BuildLog integration test also
replays the captured rows with CRLF. The elapsed time reflects the capture run.

```powershell
python tests/capture_pytest_verbose.py --output .\pytest-captures
```
