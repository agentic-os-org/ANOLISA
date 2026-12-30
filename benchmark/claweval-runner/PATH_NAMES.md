# Windows-safe path names in ce_runner

`ce_runner.worker_paths` (`validate_file_path`, `validate_dir_path`) and
`ce_runner.runtime_paths` (`normalize_runtime_file_path`,
`validate_runtime_file_path`, `validate_output_file_path`) validate the
OpenClaw config, task and trace paths before any file is opened. Both modules
now refuse a final component that Windows would silently retarget or rewrite:

- Reserved device names `CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9` and
  `LPT1`–`LPT9`, matched case-insensitively on the first dot-separated
  component (so `nul.json`, `aux.txt` and `CON` are rejected). On Windows these
  names address devices rather than files, so a trace or config path such as
  `C:\work\nul.json` would write to the NUL device and vanish.
- A final component ending with a dot (`trace.`). Windows strips the trailing
  dot, so the file would land at `trace` instead of the requested path.

Names that merely resemble a device (`nul1.json`, `console.log`, `com10.txt`,
`aux-1.log`) and spaces inside or at the edges of a name stay valid, matching
the existing contract that literal spaces are preserved. This mirrors the
reserved-name check `swe_runner` applies to run and instance IDs.

## Regression coverage

`tests/test_worker_and_runtime_path_device_names.py` covers the rejected device
names and trailing dots for file, directory and output validators, plus the
safe lookalike names.

## 中文说明

`worker_paths` 与 `runtime_paths` 现在会拒绝 Windows 设备名（`CON`、`PRN`、
`AUX`、`NUL`、`COM1`–`COM9`、`LPT1`–`LPT9`，带扩展名同样生效）以及以点结尾
的最终路径段，避免路径被 Windows 静默改写到设备或其它文件。像 `nul1.json`、
`console.log`、`com10.txt` 这样的近似名称以及字面空格仍然有效。
