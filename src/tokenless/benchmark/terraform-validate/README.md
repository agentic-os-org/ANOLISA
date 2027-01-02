# Terraform validate diagnostic replay

[中文版](README_zh.md)

Replay provider-free Terraform configuration checks through the native CLI,
embedded RTK, and Tokenless PostTool. The fixtures cover a valid configuration,
one error, and repeated errors across two files.

Use Python 3.11+, `tiktoken`, and local Terraform and Tokenless executables.
Run from the repository root and choose a new or empty report directory.

```sh
python src/tokenless/benchmark/terraform-validate/bench.py \
  --terraform /path/to/terraform \
  --tokenless /path/to/tokenless \
  --report-dir src/tokenless/benchmark/terraform-validate/reports/local \
  --fail-on-incomparable
```

On Windows, pass paths to `terraform.exe` and `tokenless.exe` and use the same
arguments on one line. The tokenizer vocabulary must be available to `tiktoken`.

Native and embedded RTK commands use the same executable. RTK receives an
absolute command ending in `terraform` so its built-in filters match. On
Windows the runner checks the corresponding `.exe` and rejects an extensionless
sibling. If names such as `terraform.exe` and `terraform.EXE` refer to different
files in the same directory, the replay stops before running either binary.
On POSIX it creates a profile-local symlink for a
`terraform.exe` input. An RTK command path that cannot round-trip through UTF-8
stops the replay before any fixture runs.

The replay ignores inherited `RTK_*` variables and uses a fresh profile under
the report directory. Built-in filters remain enabled. If the OS still points
RTK to an existing `config.toml` or `filters.toml`, run in a clean account or
container. The replay stops before measuring an unverified profile and records
`rtk_profile` as `built-in` on success.

The replay verifies native `-no-color` text against `terraform validate -json`.
A retained diagnostic matches the severity, summary, explanation below any
source excerpts, filename, and line. Repeated diagnostics count individually.
The fixtures cover errors because Terraform can consolidate repeated warnings
in the plain view while listing each one in JSON.

| Path | What the replay checks in addition to full diagnostic retention |
| --- | --- |
| `native` | Terraform exit code and agreement with the JSON diagnostics |
| `rtk` | Exit code from the embedded RTK command agrees with native Terraform |
| `post_tool_rtk` | Models a future RTK-owned route with `output_optimization: rtk`. It must preserve the RTK text, accepts `tool_error` for a failed command, and requires the preceding RTK exit code to match Terraform's. |
| `post_tool_native` | Replays the current route in both `cloud_net` modes. PostTool receives native Terraform text and the process exit code with `output_optimization: none`. |

RTK recognizes `terraform plan` and `tofu validate`. It has no filter for
`terraform validate`, so PreTool passes the command through in both
`pretool_rtk` and `posttool_native` modes. The report's `post_tool_routes`
records the current modes and identifies the prospective RTK-owned case.

The two PostTool views record the input exit code, disposition, recoverability,
applied operations, and Tokenless's own token estimates. The external benchmark
counts `o200k_base` tokens in the combined text after normalizing line endings
to LF. `--recovery shell` is the default capability; use `--recovery none` for a
lossless-only replay. Keep the generated inputs, outputs, and `report.json` as
run evidence. `--fail-on-incomparable` returns 1 for a failed comparison after
writing the report and its per-path failure summary.

Windows x64 replay with Terraform 1.14.4 and Tokenless 0.9.9. Cells show
retained diagnostics / total, followed by text tokens. Both recovery settings
produced this matrix.

| Fixture | Native | Embedded RTK | RTK-owned PostTool | Native-output PostTool |
| --- | ---: | ---: | ---: | ---: |
| Valid | 0/0, 7 | 0/0, 7 | 0/0, 7 | 0/0, 7 |
| Single error | 1/1, 66 | 1/1, 66 | 1/1, 66 | 1/1, 66 |
| Repeated errors | 18/18, 1,297 | 18/18, 1,297 | 18/18, 1,297 | 18/18, 1,297 |

Run the offline regressions with
`make -C src/tokenless test-benchmark-terraform-validate`. They need only pytest.
On POSIX, build `tokenless-cli` in `src/tokenless/target/debug` to also exercise
the embedded `terraform plan` filter with a local `terraform.exe` fixture.
