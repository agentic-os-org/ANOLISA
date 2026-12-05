# Terraform validate diagnostic replay

[中文版](README_zh.md)

Replay local Terraform configuration checks through the native CLI, embedded
RTK, and Tokenless PostTool. The fixtures cover a valid configuration, one
failure, and repeated failures across two files. They use no external providers
or modules.

Use Python 3.11+, `tiktoken`, and local Terraform and Tokenless executables.
Run from the repository root and choose a new report directory.

```sh
python src/tokenless/benchmark/terraform-validate/bench.py \
  --terraform /path/to/terraform \
  --tokenless /path/to/tokenless \
  --report-dir src/tokenless/benchmark/terraform-validate/reports/local
```

On Windows, pass paths to `terraform.exe` and `tokenless.exe` and use the same
arguments on one line. The tokenizer vocabulary must be available to `tiktoken`.

The replay verifies the native text against `terraform validate -json`. Each
retained diagnostic must match severity, summary, detail, filename, and line.
Detail matching uses the explanation below any source and value excerpts.
Duplicate diagnostics are counted separately. The report records the process exit
codes, PostTool disposition, and `o200k_base` token counts for the combined
stdout and stderr text with LF line endings. A result is comparable when it
retains every diagnostic and any reported exit code matches the native run.
PostTool receives the native shell command and exit status. The report records
that input status separately from any exit code returned in the response.
The report also records
distinct explanations to show how much repetition comes from repeated instances
of the same diagnostic. Keep the generated inputs, outputs, and `report.json`
with the run evidence.

Run the matcher regressions from the repository root with
`python -m pytest src/tokenless/benchmark/terraform-validate/tests`.
