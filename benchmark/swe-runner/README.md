# SWE-bench Runner

[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)

[Chinese](README_zh.md)

SWE-bench Runner is a local batch runner for SWE-bench. It loads SWE-bench
datasets, prepares isolated workspaces, invokes external coding agents, extracts
patches, writes SWE-bench-compatible `preds.json` files, and wraps the official
SWE-bench evaluation harness. It can also collect traces from OpenClaw local
session JSONL files and export CSV metrics.

The repository currently includes two built-in agent adapters:

- `cosh`: runs the local `cosh` CLI against Docker-backed SWE-bench workspaces.
- `openclaw`: runs OpenClaw local mode with one isolated profile and sandbox per
  SWE-bench instance.

## Features

- Run SWE-bench Lite, Verified, Full, Multilingual, or a custom HuggingFace dataset.
- Filter tasks by instance ID, regular expression, and slice.
- Run instances sequentially or with multiple workers.
- Skip already attempted instances by default, with `--redo` for forced reruns.
- Generate SWE-bench evaluation-compatible `preds.json`.
- Record per-instance results, run metadata, and input manifests.
- Evaluate patches with the official SWE-bench harness.
- Collect traces from OpenClaw local session JSONL files and export CSV reports.
- Load user-provided skill and per-case prompt resources from external
  directories.

## Requirements

Base requirements:

- Python 3.12+
- Docker, with the current user able to access the Docker daemon
- [uv](https://github.com/astral-sh/uv)
- Access to the HuggingFace datasets used by SWE-bench
- Access to SWE-bench evaluation Docker images, or permission to build them
  locally

Agent-specific requirements:

- `cosh`: the `cosh` executable must be available on `PATH`.
- `openclaw`: the `openclaw` executable must be available on `PATH`.

Quick environment checks:

```bash
docker info
which cosh
which openclaw
```

## Installation

Clone the repository and install runtime dependencies:

```bash
git clone <repository-url>
cd swebench-runner
uv sync
uv run swe-runner --help
```

For development dependencies:

```bash
uv sync --group dev
uv run --group dev pytest
```

Build a wheel:

```bash
uv build --wheel
```

## Quick Start

Run one SWE-bench Lite instance:

```bash
swe-runner run \
  --agent cosh \
  --subset lite \
  --split test \
  --instance-id django__django-11999
```

Run the first 10 Lite instances:

```bash
swe-runner run \
  --agent cosh \
  --subset lite \
  --slice 0:10
```

Run with multiple workers:

```bash
swe-runner run \
  --agent cosh \
  --subset lite \
  --workers 4
```

Evaluate generated patches:

```bash
swe-runner evaluate \
  --predictions ./output/run/preds.json \
  --subset lite
```

Collect and analyze OpenClaw traces from run metadata:

```bash
swe-runner analyze-traces \
  --run-metadata ./output/run/run_metadata.json
```

## Commands

```text
swe-runner
├── sample-cases    Select a small suite across repositories
├── run             Run instances and generate patches
├── evaluate        Run the official SWE-bench evaluator
├── analyze-traces  Collect traces and export CSV reports
└── matched-usage   Compare model usage on shared cases
```

## `swe-runner sample-cases`

To exercise several projects on a small budget, create a reusable list
before launching the agent. Use the same dataset revision and split for
both commands.

```bash
swe-runner sample-cases --subset lite --split test --count 6 --seed 42 --output smoke.txt
swe-runner run --agent cosh --subset lite --split test --instances-file smoke.txt
```

Each round takes one case from each repository that still has cases.
The last round stops at `--count`. The seed (default `0`) orders both
repositories and cases. With the same seed and split contents, changing
row order leaves the list unchanged and increasing the count extends it.
Grouping uses the exact `repo` field. This favors project coverage, so
the sample's solve rate need not reflect the full split.

The command reads the split without starting an agent. It requires a
positive count within the split size, unique IDs that round-trip through
`--instances-file`, and nonblank repositories. Choose a new file in an
existing directory. The UTF-8 list records selection order. As usual,
`run` selects those IDs in dataset order.

## `swe-runner run`

`run` is the main workflow command. It:

1. Validates the selected `--agent` name and CLI options before creating logs or running environment checks.
2. Checks Docker, disk space, and the selected agent executable.
3. Loads the dataset and applies filters.
4. Prepares one workspace per instance.
5. Invokes the selected agent adapter.
6. Extracts the workspace diff as `model_patch`. An untracked nested Git repository without a commit is skipped so edits in the parent project are retained.
7. Writes per-instance results, `preds.json`, input manifests, and run metadata.

### Patch extraction scope

`model_patch` extraction applies the same exclude policy at the repository
root and at nested paths: every root-anchored exclude rule has a `**/`
counterpart. Nested paths such as `pkg/foo.patch`, `pkg/build/lib/x.py`,
`pkg/pyproject.toml`, and `pkg/docs/guide.md` are therefore dropped just
like their root-level counterparts, while production source such as
`pkg/src/app.py` is kept. This intentionally also drops nested project/build
configuration (`pyproject.toml`, `setup.py`, `Makefile`, `Dockerfile`,
`package.json`, lockfiles) and documentation (`docs/**`, `doc/**`, `*.md`,
`*.rst`) from the submitted `model_patch`, matching the root-level policy.
Root-level behavior, binary and gitlink stripping, and `REPO_EXCLUDE_RULES`
are unchanged.

When you start the runner from a Git hook, it reads the revision and
status of the selected checkout and stages edits in the task workspace.
Those Git commands ignore inherited paths to another repository, worktree,
index or object store. The caller's environment stays unchanged.

The runner uses Git's default file order for `model_patch`. A personal
`diff.orderFile` can point to a file missing from the instance workspace.
Patch extraction ignores that setting without changing your Git configuration.

The runner applies the same file exclusions and requests three lines of
diff context even when your shell sets `GIT_LITERAL_PATHSPECS`,
`GIT_GLOB_PATHSPECS`, `GIT_NOGLOB_PATHSPECS`, `GIT_ICASE_PATHSPECS` or
`GIT_DIFF_OPTS`. For example, edits to `tests/check.py` stay out of the
patch with `GIT_LITERAL_PATHSPECS=1`. Only the Git commands used to stage
and extract the patch ignore these settings.

### Subprocess isolation and timeout cleanup

On POSIX systems, external commands launched through `swe-runner` (such as
`cosh`, `openclaw`, `docker`, `git`, and environment checks) run in their own
isolated process group (`start_new_session=True`). When a command exceeds its
timeout or is aborted (for example via `KeyboardInterrupt`), the runner sends
`SIGTERM` to the isolated process group, waits a short grace period, escalates
to `SIGKILL` to reap surviving descendants (including `SIGTERM`-ignoring
grandchildren), drains partial output within a bounded window, closes pipe
descriptors, and reaps the child process before propagating the timeout or
interrupt.

### Datasets

`--subset` supports four built-in aliases:

| Alias | HuggingFace dataset |
|---|---|
| `lite` | `SWE-bench/SWE-bench_Lite` |
| `verified` | `SWE-bench/SWE-bench_Verified` |
| `full` | `SWE-bench/SWE-bench` |
| `multilingual` | `SWE-bench/SWE-bench_Multilingual` |

If the expanded name is a directory in the current working directory,
`run` stops before opening the run log. Launch from another directory
to use the Hub, or select the checkout explicitly with, for example,
`--subset ./SWE-bench/SWE-bench_Lite`.

You can also pass a custom HuggingFace dataset path:

```bash
swe-runner run \
  --agent cosh \
  --subset your-org/your-swe-dataset \
  --split test
```

For a single local file, pass its path directly, for example
`--subset ./cases.jsonl`. The file supplies the requested split. Use a JSON
array (`.json`), one object per line (`.jsonl`), or a Parquet table
(`.parquet`). The usual ID, regex and slice filters still apply.
For local JSON and JSONL files, `run` checks every row for duplicate keys
before applying those filters. As in `evaluate`, each field must appear
only once per object, including in nested metadata.
If you replace a JSON or JSONL file and preserve its modification time,
`run` uses the new contents when selecting cases and checking saved results.

For a symbolic link such as `tasks.jsonl` pointing to a cache object without
an extension, both `run` and `evaluate` use the format named by the link.
Changing the linked contents requires a new evaluation run ID.

For a local directory, `run --subset ./cases --split dev` first looks for
`cases/dev.parquet`, then for a Datasets split saved in `cases/dev/` with
`save_to_disk`. This matches the order used by SWE-bench during evaluation.
If neither exists, Datasets uses its usual split discovery. Use the same
directory and split for both commands.

If a local `--subset` path does not exist, `run` and `evaluate` stop before
opening logs or checking the agent environment and report
`Error: Local dataset path not found: ...`. When HuggingFace `datasets` raises
an `OSError` while loading a local dataset, both commands print `Error: ...`
and exit with status 1 instead of a traceback.
This also protects earlier outputs when a parent directory has a literal
name such as `cases[1]`. A broken dataset link stops both commands before
logging. Restore its target or select an existing file before retrying.

Custom datasets must expose SWE-bench-compatible fields: `instance_id`, `repo`,
`version`, `base_commit`, `problem_statement`, `patch`, and `test_patch`.
`image_name` and `docker_image` are optional.

### Filtering

Filters are applied in this order:

1. `--instance-id` or `--instances-file`
2. `--filter`
3. `--slice`

For standard text columns, the runner scans only the instance IDs to
choose rows, then reads the selected tasks in batches in dataset order.
A slice alone needs no ID scan. Splits with missing, null or non-text
required values still go through full row validation before filtering.

The CLI checks the syntax of the Python regular expression in `--filter`
before checking the agent environment or loading the dataset.

Examples:

```bash
swe-runner run --agent cosh --instance-id django__django-11999
swe-runner run --agent cosh --filter "django__.*"
swe-runner run --agent cosh --slice 10:20
```

`--instance-id` accepts a comma-separated list (duplicate IDs are ignored after
their first occurrence; empty IDs, Unicode `Cc` control characters, and Unicode
line/paragraph separators are rejected):

```bash
swe-runner run \
  --agent cosh \
  --instance-id django__django-11999,matplotlib__matplotlib-18869
```

For a reusable selection, put one instance ID per line in a UTF-8 file:

```text
# reviewed subset
django__django-11999
matplotlib__matplotlib-18869
```

```bash
swe-runner run --agent cosh --instances-file selected-instances.txt
```

Blank lines, full-line `#` comments, LF/CRLF line endings, and an optional
UTF-8 BOM are accepted. Duplicate IDs are ignored after their first occurrence.
Records are split only on LF/CRLF endings, and Unicode `Cc` control characters
(including bare CR, tabs, `U+000B`, and `U+0085`) as well as Unicode
line/paragraph separators (`U+2028`/`U+2029`) are rejected before trimming so
hidden characters cannot split one line into multiple IDs. `--instances-file`
and `--instance-id` are mutually exclusive; empty or unreadable files stop the
run before execution. The file is read once into the run settings. Matching
instances retain dataset order, then `--filter` and `--slice` apply as usual;
IDs absent from the selected dataset do not match any instance.

The Git diff kept after patch filtering must be valid UTF-8. If it contains
undecodable bytes, the instance fails with a post-processing error instead
of submitting a prediction with altered bytes or only part of the edit.

### Resume and Rerun

Each selected instance needs a distinct result path. For example,
`team/case` and `team//case` both write `results/team/case.json`.
The same file cannot also serve as the directory for `team/case.json/part`.
Choose different IDs before running the batch, including with `--redo`.

By default, runner checks `<output>/run/results/*.json` and skips instances that
already have result files. Use `--redo` to force a rerun:

```bash
swe-runner run --agent cosh --subset lite --redo
```

When a rerun fails to produce a prediction, its previous entry is removed from
`run/preds.json` so evaluation reflects the latest saved attempt. Predictions
for other instances are retained.

When calling `RunOutputStore.save_instance_result` directly, use the same
`instance_id` for the instance and its prediction, including case and namespace.
A mismatch raises `ValueError` before the store writes the prediction or the
result used for resume. A failed attempt can still omit the prediction.

During resume checks, the runner reads one prediction at a time from an ID
map or array in `preds.json`. It validates each record and keeps only instance
IDs and agent names for the batch. The largest record must still fit in memory.

When updating the batch, the runner reads and writes the JSON incrementally.
Memory still needs to fit the decoded predictions and the largest individual
entry. Escaping non-ASCII patches can make the file much larger than that.

If a batch aborts after saving results, the runner still reports the error.
It tries to include completed attempts in `run/run_metadata.json` before
exiting so a resume can skip them without losing their trace bindings.
Queued cases that never started do not count as attempts. A hard process
kill or an unwritable metadata file can still leave the record incomplete.
If that metadata write fails, the runner logs the failure without replacing
the original batch error.

Per-instance result files must stay inside `<output>/run/results/`. Before
writing a result or mutating `run/preds.json`, the runner validates
`instance_id` with `ValueError`—rejecting blank or untrimmed values, Unicode
control characters, backslashes, absolute or Windows drive-qualified paths,
empty or whitespace-only slash segments, `.` or `..` traversal segments,
segments ending with a dot, and Windows-reserved device names—and
refuses symlinks or junctions at `results/`, nested parent directories, or the
target JSON file. Standard SWE-bench IDs (for example `django__django-11099` or
`foo.bar-1_2`) and relative slash-namespaced IDs (for example
`team/project/case-1`) remain supported, and nested resume scans ignore files
whose saved `instance_id` does not resolve to that exact relative path.
If an earlier run saved `team/case`, a later run cannot use
`team/case.json/part` in the same output directory, or vice versa. The
runner detects the file/directory conflict before preparing the agent,
including with `--redo`. Choose another `--output` for the conflicting case.

Before a resumed batch schedules pending work, it validates each retained trial's
required fields, including non-negative integer input and output token counts.
Missing counts remain compatible with legacy checkpoints, while fractional,
negative, or non-numeric counts stop recovery before new work or checkpoint
rewrites. This validation extends the retained-trial recovery introduced by
[`3d92de5`](https://github.com/agentic-os-org/ANOLISA/commit/3d92de54d8e14510271abdecdecfd201ec121672).

### Docker Registry

Use `--docker-pull-registry` to pull SWE-bench images from a custom registry.
Runner validates the value before creating logs, running environment checks, or
pulling images: it must be an explicit registry host with optional `:port` (for
example `registry.example.com`, `localhost:5000`, `127.0.0.1:5000`, or
`[::1]:5000`) plus optional lowercase repository path segments, without URL
schemes, tags, digests, whitespace, or blank/slash-only values. A single
trailing `/` is normalized away. Runner pulls from that registry first, then
tags the image back to the original name used by the rest of the workflow.

```bash
swe-runner run \
  --agent cosh \
  --subset lite \
  --docker-pull-registry registry.example.com
```

### Docker image names

Workspace APIs validate the image name before starting Docker or resetting the
checkout. A name consisting only of whitespace raises
`ValueError("Docker image name must not be empty")`. A nonblank name containing
any Unicode control character (category `Cc`) raises `ValueError`, including a
control character at the beginning or end. For example, `"org/image:v1\n"`
fails, while `"  org/image:v1  "` pulls `org/image:v1`.

The check applies to `pull_docker_image()`, `prepare_workspace_from_image()`,
and `DockerManager`. The manager validates the name again at `start()` in case
the caller changed it after construction. Registry and mirror rules remain in
[`DOCKER_REFS.md`](DOCKER_REFS.md).

### Docker workspace timeouts

Workspace bootstrap commands apply explicit timeouts so a stalled Docker daemon
or hung `/testbed` copy cannot block a worker thread indefinitely:

- `docker pull`: `1200` seconds by default (`DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS`,
  override via `pull_timeout`).
- `docker create` / `docker run -d`: `120` seconds by default
  (`DEFAULT_DOCKER_START_TIMEOUT_SECONDS`, override via `create_timeout` on
  `prepare_workspace_from_image()` or `start_timeout` on `DockerManager`).
- `docker cp` (`/testbed/.` extraction): `300` seconds by default
  (`DEFAULT_DOCKER_COPY_TIMEOUT_SECONDS`, override via `copy_timeout` on
  `prepare_workspace_from_image()` or `DockerManager`).

Timeout overrides must be positive finite non-boolean numbers; invalid values
raise `ValueError` before Docker runs or `work_dir` is modified (`DockerManager`
re-validates them on `start()`). When `docker create`, `docker run -d`, or
`docker cp` expires with `subprocess.TimeoutExpired`, cleanup removes both the
container and any partial `work_dir` before propagating the timeout.

### Prompt Resource Directories

`--use-skill` and `--per-case-prompt` are mutually exclusive. Both options load
their resources from user-specified directories.

Run settings expand home prefixes such as `~/` in `output.output_dir`,
`dataset.subset`, `agent.skills_dir`, `agent.prompts_dir`, and
`agent.base_config`. All CLI path options (`run` `--subset`, `--output`,
`--skills-dir`, `--prompts-dir`, `--base-config`, `--instances-file`;
`evaluate` `--predictions`, `--subset`, `--output`; `analyze-traces`
`--output`, `--trace-root`, `--openclaw-profiles-dir`, `--run-metadata`; and
`token-report` `--profiles-dir`, `--output`) accept quoted home paths so
profiles, logs, results, and reports use the same expanded paths. Relative paths
retain their working-directory meaning, HuggingFace dataset IDs stay unchanged,
and tilde characters inside names stay literal. Leading `~` expansion in run
settings, dataset resolution, and disk-space checks requires a non-blank,
absolute home directory (failing fast before logging or environment checks when
home is empty, relative, or unavailable), rejects blank or NUL-byte paths, keeps `./~/...`
anchored to the working directory without expanding `~`, and preserves literal
spaces. CLI summaries and diagnostics across `run`, `evaluate`,
`analyze-traces`, and `token-report` render dynamic paths, instance IDs, and
error messages literally without Rich markup parsing, emoji substitution, or
mid-path line breaks (so names such as `./out[/v1]` or `[eval]/run` print
intact).

#### Skill

With `--use-skill`, runner looks for:

```text
<skills-dir>/swe-bench-patch-generation/SKILL.md
```

Example:

```bash
swe-runner run \
  --agent openclaw \
  --subset lite \
  --use-skill \
  --skills-dir ./resources/skills
```

Behavior:

- `openclaw` merges the skill text into each instance workspace `AGENTS.md`.
- `cosh` adds a prompt instruction to use that skill.
- If the file does not exist, runner skips skill injection and continues.
- Direct prompt/skill loaders and `CoshAdapter` validate `skills_dir`,
  `prompts_dir`, `cosh_path`, and `instance_id` before starting Docker
  containers: blank or control-character values (including Unicode `Cc`),
  non-directory resource roots/ancestors, unavailable `~` home prefixes, and
  symlinks escaping `skills_dir` or `prompts_dir` are rejected, while `./~/...`
  stays anchored under the working directory and literal spaces are preserved.

#### Per-case Prompt

With `--per-case-prompt`, runner looks for one file per instance:

```text
<prompts-dir>/<instance_id>
```

Example:

```bash
swe-runner run \
  --agent openclaw \
  --subset lite \
  --per-case-prompt \
  --prompts-dir ./resources/prompts
```

Behavior:

- `openclaw` appends matched text to the instance user prompt inside
  `<task_guidance>`.
- `cosh` places matched text inside `<custom_instructions>`.
- If the file is missing or empty, runner skips per-case prompt guidance for
  that instance and continues.

### Tokenless

`--tokenless` is available only for agents that declare support for it. Among
the built-in adapters, only `openclaw` supports this option.

```bash
swe-runner run \
  --agent openclaw \
  --subset lite \
  --tokenless
```

When enabled, runner:

- Enables `plugins.entries.tokenless.enabled` in each OpenClaw per-case profile.
- Exposes the host tokenless OpenClaw extension to that profile.
- Finds and copies the `tokenless` binary into the instance workspace under
  `.runner/tokenless/bin/`. RTK runs as `tokenless rtk`, so no `rtk` binary is
  needed.
- Prepends `/workspace/.runner/tokenless/bin` to `PATH` inside the sandbox.
- Writes tokenless evidence into run results so the configuration and runtime
  hook state can be inspected.

When collecting tokenless session evidence, the runner prefers
`<session_id>.jsonl` (`session.source: "jsonl"`) and falls back read-only to
`agents/<agent_id>/agent/openclaw-agent.sqlite` (`session.source: "sqlite"`)
when no readable session JSONL is present (such as on OpenClaw 2026.8.2). The
SQLite fallback matches only rows with the exact text `session_id`, applies
optional `agent_id` and `instance_id` checks across ordinary and generated
columns, prefers non-NULL `event_json`, and decodes packed `event_zstd` rows
(bounded to 4 MiB compressed and uncompressed, verified against
`event_utf8_bytes`) on Python 3.14+ with `compression.zstd`. Malformed,
oversized, or undecodable packed rows (including when `compression.zstd` is
unavailable on Python <3.14) degrade to `observation_status: "partial"` while
preserving valid neighboring `exec` and RTK calls.

RTK evidence counts any shell simple-command segment that invokes `rtk` or
`tokenless rtk`, including segments behind reserved words
(`if`/`then`/`elif`/`else`/`while`/`until`/`do`/`!`/`{`), `time` options
(`-p`, `--`), `env` wrappers and assignments, `case` pattern arms, and
`name()` or `function name { ...; }` function bodies.

Tokenless and Headroom use the session header (`type: session`, `id`) to
exclude another session's turns until the requested session resumes. A
conflicting session, agent or instance ID on an individual event excludes
only that event. If either check drops records, the JSONL evidence is
`partial`. The runner keeps matching calls and does not add SQLite counts.
Older transcripts without IDs still use the session filename.

In JSONL and SQLite session evidence, only assistant messages contribute tool
calls. A `custom` event quoting an RTK command or a Headroom retrieval still
counts toward the line count, but supplies no hook evidence. A tool result
counts as a result even when its content quotes a call. Legacy messages
without an event type or role remain supported.

Only executable regular files (including executable symlink targets) are
eligible host binaries. Non-executable candidates are skipped so later
installed candidates remain available. Both helpers must resolve before any
injected files are written; source permissions are preserved when copied.

### Run Options

| Option | Default | Description |
|---|---:|---|
| `--agent, -a` | required | Registered agent name: `cosh` or `openclaw`; unknown names fail before log setup or environment checks |
| `--subset, -s` | `lite` | Non-empty dataset alias, HuggingFace dataset ID, or local dataset path (expands `~/`) |
| `--split` | `test` | Non-empty dataset split |
| `--output, -o` | `./output` | Output root; run artifacts go under `run/` |
| `--timeout` | `1200` | Positive agent timeout per instance, in seconds |
| `--step-limit` | `0` | Nonnegative max steps; `0` means unlimited. Currently maps to a cosh CLI turn limit |
| `--slice` | none | Instance slice, for example `0:10`, `10:`, `:5` |
| `--filter` | none | Regex filter for instance IDs |
| `--instance-id, -i` | none | Instance ID, or comma-separated instance IDs |
| `--instances-file` | none | UTF-8 ID file, one per line; excludes `--instance-id` |
| `--workers, -w` | `1` | Number of parallel workers |
| `--docker-pull-registry` | none | Explicit registry host[:port] (with optional lowercase repo prefix) used as the Docker pull source |
| `--use-skill` | `false` | Load skill resources from `--skills-dir` |
| `--skills-dir` | none | Skill resource root directory |
| `--per-case-prompt` | `false` | Load per-instance prompt files from `--prompts-dir` |
| `--prompts-dir` | none | Per-instance prompt resource root directory |
| `--tokenless` | `false` | Enable tokenless/rtk injection; currently supported by `openclaw` |
| `--headroom` | `false` | Enable the Headroom context engine; mutually exclusive with `--tokenless`, currently supported by `openclaw` |
| `--base-config` | none | Agent base config copied into per-instance profiles; currently supported by `openclaw` |
| `--temperature` | none | Sampling temperature override (`0.0` to `2.0`); currently supported by `openclaw` |
| `--seed` | none | Sampling seed override (takes effect above temperature `0`); currently supported by `openclaw` |
| `--redo` | `false` | Rerun instances that already have result files |
| `--retry-failed` | `false` | Retry unsuccessful saved runs and run new instances; keep saved successes |
| `--verbose, -v` | `false` | Write DEBUG logs |

Agent-specific options (`--tokenless`, `--headroom`, `--base-config`,
`--temperature`, `--seed`) are checked against the selected agent's declared
capabilities before creating logs or running environment checks. Passing an
unsupported option fails fast instead of silently ignoring it.

Selected batches must have unique `instance_id` values. Duplicate IDs are
reported before agent preparation because cases share workspace and output
paths by ID. This also applies to custom datasets and direct `run_batch` calls.

Use a separate `--output` directory for each agent. Failed per-instance results
(`run/results/*.json`) also record `agent_name` across preparation, manifest,
agent, no-patch, and post-processing failures. If saved results, predictions,
run metadata, or input manifests identify another agent, the runner stops before
starting the batch—even when a prior run aborted before writing
`run_metadata.json`. This also applies to `--redo` and `--retry-failed` because
predictions outside the selected batch remain on disk. Older output without
agent information still uses the instance IDs to resume.

If `run/preds.json` contains an array of prediction records, resume checks
their agent names just as it does for a map. The next update writes a map
keyed by `instance_id`, keeping the other records. Each array entry must
have a unique nonblank ID. In a map, a recorded ID must match its key.
Resolve conflicts before resuming or choose a different `--output`.

If `run/preds.json` repeats an instance ID or a field within a prediction,
the runner stops before replacing the log or the predictions. It also stops
if `run/run_metadata.json` contains duplicate keys, such as two entries for
one case in a session map, to preserve the previous run history. Restore a
copy with unique keys or use a new `--output` directory. This also applies
to `--redo` and `--retry-failed`.

If a number or nesting depth in `run_metadata.json` exceeds the JSON decoder's
limits, resume stops before overwriting earlier history. Restore readable
metadata or use a separate output directory.

If a number or nested value in `run/preds.json` exceeds the JSON decoder's
limits, the runner preserves the file and stops. Check the indicated file
or select a new output directory before retrying. This also applies to
non-finite values, including numbers such as `1e400` that overflow on read.
Otherwise appending a prediction could turn the file into invalid JSON.
The same guard protects saved decimal values that would change on rewrite.
For example, appending a case would silently turn `1e-400` into zero and
`9007199254740993.0` into `9007199254740992.0` in an older case's metadata.
Ordinary decimals such as `0.1` and equivalent forms such as `1.2300`
remain valid. Keep exact identifiers as strings or JSON integers.

By default, resume skips instances with readable results. Each new result
stores the dataset row hash (`row_sha256`) alongside the outcome. An
interrupted `--redo` can replace the input manifest while the previous
result is still on disk. Before skipping a selected case, the runner checks
the row hashes available in both the result and the current input manifest.
If either differs, for example after a base commit change, the batch stops
before agent preparation. Use a new `--output` directory to keep both
versions or `--redo` to rerun the selected cases.

New manifests require a row hash in the corresponding result. If a rerun
after an upgrade stops after writing the manifest but before replacing
the legacy result, resume refuses to reuse that result. Run `--redo` again
to finish the update. For an untouched older run, resume checks the
manifest hash when available and otherwise falls back to the instance ID.
Before reusing a result, the runner checks that the manifest at the
selected case's path names that case. A malformed dataset record, invalid
hash requirement or explicit null or empty hash also prevents reuse.
Backup copies do not supply row evidence.

If an existing `input_manifest.json` cannot be decoded as a JSON object
with unique keys, the runner cannot verify the agent or the dataset row.
Restore the file named in the error or choose a fresh `--output` directory.
This check also runs with `--redo` and `--retry-failed`.

If the runner cannot list an OpenClaw profile directory or inspect an
entry while building the input manifest, it keeps the previous manifest
and stops before calling the agent for that instance. Restore read access
or wait for the profile to stop changing, then retry the failed instance.

`--retry-failed` skips only results with `success: true`, so preparation failures,
agent failures, and missing success values are retried. A successful run means
the agent completed and produced a patch; it does not mean the evaluator accepted
that patch. `--retry-failed` and `--redo` are mutually exclusive.

If a legacy top-level summary and a valid `results/<instance_id>.json`
identify the same case, resume uses the latter for the outcome and dataset
row check. This includes IDs such as `team/project/case`. After a failed
`--redo`, an older success can no longer suppress `--retry-failed`. The
runner still checks both files for agent conflicts and leaves legacy
files in place.

If `results/<instance_id>.json` is unreadable, malformed or lacks a valid
instance ID, resume and `--retry-failed` retry that case. The same applies
when a nested file such as `results/team/task.json` identifies a different
case. An older success in a top-level copy cannot suppress the retry.
Valid legacy summaries still work when the current file is absent.

If the runner cannot list the results directory or one of its subdirectories,
resume stops before preparing the agent. Restore access and retry rather than
rerunning a saved success. A missing results directory is normal on the first
run. Individual unreadable or malformed result files are still skipped.
Saved results with duplicate fields are malformed as well: they are skipped
with the same warning as other unreadable result files, so resume and
`--retry-failed` decisions do not depend on which value comes last.

## Agent Adapters

### `cosh`

The `cosh` adapter starts a SWE-bench Docker workspace for each instance and
builds a prompt containing the problem statement, workspace path, container
name, and execution rules. The command shape is:

```text
cosh --yolo <prompt>
```

If `--step-limit N` is set, runner also passes:

```text
--max-session-turns N
```

After the agent exits, runner extracts git diff from the workspace and writes
it into `preds.json`.

### `openclaw`

The `openclaw` adapter uses OpenClaw local mode. Each instance gets an isolated
OpenClaw profile, session, and sandbox agent.

Main behavior:

- Prepares the SWE-bench repository in a temporary workspace.
- Mounts the repository into the OpenClaw sandbox at `/testbed`.
- Uses a separate OpenClaw workspace mounted at `/workspace`.
- Writes per-instance profiles under `<output>/run/openclaw-profiles/<profile_dir>/`.
- Copies the base OpenClaw config and mutates only the per-instance profile.
- Runs through `openclaw --profile <profile> agent --local --json ...`.
- Cleans profile symlinks, temporary workspaces, and sandbox containers after
  execution.

When IDs map to the same directory name, the runner gives each a separate
profile. It adds a suffix if a file, symlink, or directory without matching
ownership already occupies the path. Only an exact instance ID match allows
`--redo` to replace a profile. Find the actual paths in `openclaw_profile_dirs`
in `run_metadata.json`. Before pulling Docker images or setting up workspaces,
the adapter validates each `instance_id` with `ValueError`: it rejects untrimmed
IDs (leading or trailing whitespace), requires at least one letter or digit, and
rejects control characters and standalone `.` or `..` segments separated by
either slash or backslash. IDs such as `org/repo__1` and `.v1-test` remain valid.

`OpenClawAdapter` also validates `cli_path` on initialization with `ValueError`,
rejecting blank values, control characters (including Unicode `Cc`), bare `~`,
trailing-separator or `.`/`..` directory paths, and explicit paths pointing to
an existing directory (for example `./openclaw` when that directory exists in
the working directory). Leading `~/` expands against a non-blank absolute home directory,
`./~/...` stays anchored to the current working directory without expanding `~`,
and bare command names such as `openclaw` still resolve via `PATH` even if a
same-named directory exists locally.

A zero OpenClaw exit can still carry a failed turn. In a single JSON reply on
stdout, the runner checks for `meta.aborted: true`, a `meta.stopReason` of
`aborted` or `error`, or a nonblank string in `meta.error.kind`. It keeps
`openclaw_returncode: "0"`, marks the case unsuccessful and omits its patch
from `preds.json` so `--retry-failed` can retry it. Plain text and stderr
diagnostics do not override a zero exit.

For these turn failures, non-zero exits and watchdog timeouts
(`AgentTimeoutError`), the adapter saves a per-instance diagnostic log under
`<output>/run/openclaw-errors/`
(prefixed with `instance_id=` and `session_id=`). Distinct instance IDs whose
sanitized stems collide or exceed filename limits write to separate bounded
SHA-256 fallback files rather than overwriting another instance's log, while
reruns for the same `instance_id` update its existing file in place. Watchdog
timeouts record `openclaw_returncode: "timeout"` (distinguishing them from
numeric exit codes and pre-run failures) and still write requested `--tokenless`
partial-output evidence and `--headroom` proxy counter deltas under
`openclaw-tokenless-evidence/` and `openclaw-headroom-evidence/` using the same
collision-safe naming. Check `openclaw_error_log`,
`metadata.openclaw_tokenless_evidence_path`, and
`metadata.openclaw_headroom_evidence_path` in `run/results/*.json` for the exact
artifact paths.

For baseline and single-treatment runs, the runner disables any inherited
`tokenless` or `headroom` plugin the run did not request. It removes the plugin
from `plugins.allow` and its paths from `plugins.load.paths`, then adds it to
`plugins.deny` to prevent rediscovery. Requested plugins are removed from
`plugins.deny` in the per-instance profile.

Tokenless and Headroom check both spellings of session, agent and instance IDs
in SQLite events, just as they do in JSONL. For example, a matching `agent_id`
cannot override a conflicting `agentId`. Both readers skip that event and
keep matching calls from the same store. Missing or blank IDs remain optional.

When Headroom falls back to SQLite for session evidence, it counts only
rows with the exact text session ID. Generated agent, instance and timestamp
columns participate in the same checks as ordinary columns. SQLite fallback
prefers non-NULL `event_json` and decodes packed `event_zstd` rows (bounded
to 4 MiB compressed and uncompressed, verified against `event_utf8_bytes`)
on Python 3.14+ with `compression.zstd`, applying the same session/identity
and run-window timestamp filters to unpacked rows. Non-UTF-8 `TEXT` cells do
not abort the query: unreadable `event_json` rows and malformed, oversized,
or undecodable packed rows (including when `compression.zstd` is unavailable
on Python <3.14) mark the SQLite observation `partial` while valid rows are
still counted, and non-UTF-8 identity or timestamp cells are excluded or
ignored per row without wiping the session.

Base OpenClaw config resolution order:

1. Adapter-provided config path
2. `OPENCLAW_CONFIG_PATH`
3. `$OPENCLAW_STATE_DIR/openclaw.json`, `$OPENCLAW_HOME/openclaw.json`, or `~/.openclaw/openclaw.json`

OpenClaw checks the base config before pulling the image or clearing the
previous workspace. A missing explicit config, a broken link, or a path
that is not a regular file stops preparation. A missing default config
still starts the profile with `{}`.

While those host environment variables select the base config template and host
plugin discovery roots, every per-instance `openclaw` CLI subprocess
(`sandbox recreate`, `sandbox explain`, and `agent --local`) runs with an
isolated child environment that removes inherited `OPENCLAW_CONFIG_PATH`,
`OPENCLAW_STATE_DIR`, `OPENCLAW_HOME`, and `OPENCLAW_CONFIG`, and pins
`OPENCLAW_CONFIG_PATH` and `OPENCLAW_STATE_DIR` to the instance's per-case
profile config and directory without mutating the parent environment.

Leading `~` paths and default `~/.openclaw` or home profile-link roots require a
non-blank absolute home directory (failing before workspace preparation instead
of falling back to `/`), reject Unicode control characters, and keep relative
`./~/...` paths anchored under the current working directory. Host extension and
Tokenless helper discovery resolves home paths lazily rather than freezing
`Path.home()` at import time.

Direct OpenClaw helpers and `RunReport` also validate paths and identifiers
before disk, subprocess, or aggregation work: `write_evidence_json`,
`write_headroom_evidence`, and `write_tokenless_evidence` require valid
`output_dir` paths (rejecting blank, control-character, and unavailable `~`
paths before running probes) and single-component `subdir` names (no `.`, `..`,
path separators, or `:`); `resolve_proxy_url` and
`RunReport` / `RunReport.from_results` reject blank, control-character,
unavailable `~`, directory, non-directory-ancestor, or trailing-separator file
paths; `OpenClawClient` rejects blank or Unicode `Cc` control characters in
`profile`, `agent_id`, `session_id`, and `cli_path` and validates path-like
`cli_path` values while keeping bare command names for `PATH` lookup; and
`build_openclaw_prompt` validates `instance_id` and `prompts_dir` up front even
when `use_per_case_prompt=False`. Similarly, `check_disk_space`,
`check_agent_binary`, `OpenClawCaseProfileManager`, `OpenClawSandboxManager`,
`validate_staged_openclaw_profile`, and `install_repo_exclude_rules` reject
blank values, Unicode `Cc` control characters, unavailable `~` homes,
broken symlinks, non-directory ancestors, and file/directory mismatches before
disk or subprocess side effects. Shared path helpers (`resolve_file_path`,
`resolve_directory_path`, `resolve_filesystem_path`, and `expand_home_path`),
OpenClaw host state/config resolution (`OPENCLAW_STATE_DIR`, `OPENCLAW_HOME`,
`OPENCLAW_CONFIG_PATH`, and `load_openclaw_config`), and Headroom `proxyUrl`
validation likewise reject broken symlinks, directory-only file syntax
(`.`), non-directory ancestors, control characters in home variables or
`proxyUrl` (including leading/trailing C0 and C1 `Cc` characters), and
Windows `~user` home prefixes. Likewise, `CoshAdapter` rejects control
characters and directory-only `cosh_path` syntax (`.`, `..`, `~`, `*/.`, `*/..`,
and trailing separators) up front while preserving bare `PATH` commands and
launch-time error classification, prompt and skill resource resolution
(`resolve_builtin_skill_path`, `resolve_custom_prompt_path`, and
`validate_prompt_resources`) rejects non-directory skill subdirectories,
directory file targets, and in-bounds broken symlinks, `write_input_manifest`
rejects file/directory collisions under `input-manifests` and refuses symlinks
or Windows junctions at the output directory, `input-manifests`, its instance
directory, or the manifest file before running git metadata probes,
`load_dataset` validates local broken symlinks and `*/.` /
`*/..` subset paths and rejects a missing local `.json`, `.jsonl`, or
`.parquet` path before calling HuggingFace `datasets`, `openclaw_sqlite`
usage readers (`read_store_usage`, `find_agent_stores`, `read_profiles_usage`,
and `build_usage_report`) and `openclaw_source` trace source resolution
validate store and profile directory paths with `SqliteUsageError` /
`ExtractionError` up front, and `AgentConfig.base_config` / config text fields
reject directory-only file syntax (`.`, `..`, `~`, `*/.`, `*/..`, and trailing
separators) and Unicode `Cc` control characters before blankness checks.
Relative `./~/...` paths stay anchored to the working directory and literal
spaces are preserved.

If the base config file does not exist, runner writes an empty config object for
the instance profile and then adds the required sandbox config.

During sandbox setup, `openclaw sandbox explain --json` strips an optional UTF-8
BOM and ignores leading or trailing non-JSON log lines (such as `[tokenless]`
verbose registration output) while rejecting empty, malformed, non-object, or
multi-object stdout as well as explicit disabled `sandbox.mode` (`off`, `none`,
`false`) or non-`docker` `sandbox.backend` values. Subprocess timeouts and OS
execution errors from `sandbox recreate` and `sandbox explain` surface as
structured `RuntimeError` diagnostics with bounded partial output, and
`recreate` still reaps stale Docker containers on failure.
`OpenClawSandboxManager.configure()` also deduplicates matching `agents.list`
entries in place, rejects POSIX `testbed_dir` paths containing `:` (preserving
Windows drive colons) and existing non-directory `workspace_root` targets up
front, strips setuid/setgid/sticky bits and normalizes injected `tokenless`
binaries to at least `0o755`, safely removes stale `.runner/tokenless`
artifacts without following symlinks when configuring non-`--tokenless` arms on
a reused workspace, and resolves `plugins.load.paths` entry files, direct
`openclaw.plugin.json` paths, and JSON5 manifests for arm isolation.

## `swe-runner evaluate`

`evaluate` wraps the official SWE-bench evaluation flow. It reads `preds.json`
and evaluates only instances with non-empty `model_patch` values.

If the report returned by SWE-bench lists every submitted instance ID
in `error_ids` and contains no verdicts, `evaluate` prints the report
path and exits with status 1. Check the evaluation logs before retrying.
A batch with at least one verdict still exits with status 0, even if
all graded patches are unresolved or other instances had errors.

SWE-bench lowercases instance IDs in container names. Parallel evaluation
rejects IDs that differ only in case. With `--workers 1`, the runner checks
the log filesystem before grading such a pair. On a case-insensitive volume
the second instance would reuse the first instance's `report.json` without
running its patch. Use separate run IDs or run serially on a case-sensitive
volume.

Use one `model_name_or_path` per evaluation. SWE-bench names the combined
report after the first model. To avoid attributing other models' results to
it, the runner rejects missing, blank, non-string or differing model names
on submitted patches. Split mixed predictions by model and evaluate each
file separately. Skipped empty patches do not affect this check.

The instance ID, model name and patch of each submitted prediction must
encode as UTF-8. Evaluation rejects unpaired JSON surrogates in these
fields before writing prediction files.

Choose a different `--output` if `evaluate/swe-runner.evaluate.log` points to
`--predictions` or a local `--subset` file. The runner checks this before
opening the log, including when two paths are hard links to the same file.
The runner also refuses an existing log that is a hard link to any other file,
even when that file is not an input to the current invocation.

Before checking a previous run, `run` verifies that `--instances-file`,
`--base-config` and local `--subset` files are separate from the run log,
`run/preds.json` and `run/run_metadata.json`. This includes symbolic and
hard links. A file with the same name elsewhere is fine.
For a local directory, `run` and `evaluate` check the selected
`<split>.parquet` before opening their logs. If a saved split is selected
instead, they check its metadata and the shards listed in `state.json`.
For automatic split discovery, both commands check the local source files
listed by Datasets. Keep them separate from the logs, predictions and final
report even when Datasets reads rows from an Arrow cache.
For OpenClaw, the check covers the selected base config even when you omit
`--base-config`. The runner uses `OPENCLAW_CONFIG_PATH` if set to a nonblank
path. Otherwise it checks `openclaw.json` in the active state directory.
If the paths overlap, choose a different `--output`.

Before reading each JSON file under `run/results/`, including nested paths,
`run` checks it against the same inputs. This prevents the runner from
counting an input as a completed case or overwriting it with a result.

The `analyze-traces` log check protects `--run-metadata`.
Trace analysis with `--dry-run` does not open the log.

SWE-bench writes `<model>.<run-id>.json` in the evaluation directory, replacing
`/` in the model name with `__`. Choose a different `--run-id` or `--output` if
the report would overwrite the predictions or a local dataset. The runner
reserves `predictions.normalized.json` regardless of case. You can refresh an
existing report if it is a separate regular file. Report symlinks and hard-linked
report files are refused, even when the other name is not an input to the
current invocation. The returned report must also identify this invocation's
batch: `submitted_ids` must match the nonempty predictions actually dispatched,
and `resolved_ids` / `unresolved_ids` must not reference other IDs.
A submitted patch can have only one outcome across `resolved_ids`,
`unresolved_ids` and `error_ids`. When all four lists are present, each
submission needs an outcome. An instance count must match its corresponding
list when both appear. A mix of verdicts and worker errors is valid.

Before grading, the runner records the original model name and run ID under
`.report-owners/` in the evaluation directory. Keep this directory with the
reports. For example, model `agent.v2` with run ID `test` and model `agent`
with run ID `v2.test` both produce `agent.v2.test.json`. Only the original
pair can reuse a reserved name, even after an interrupted run. Older reports
have no ownership record. Check their origin before the first rerun or use
a fresh output directory.

When `--subset` points to a local dataset, a relative or `~/` home-prefixed
path is expanded and resolved from the directory where you invoke the command,
including when `--output` is elsewhere.

If Python reaches its recursion limit while decoding predictions or a local
JSON or JSONL dataset, `evaluate` names the file and exits with status 1.
Even a prediction that loads successfully can be too deeply nested to encode
after normalization. In either case, the runner preserves the last published
predictions and stops before recording a dataset digest or starting grading.
Reduce the nesting in the JSON document or the affected JSONL row and retry.
If you change a dataset used by a previous run, choose a fresh `--run-id`.

On a rerun, the evaluator checks the saved prediction snapshot against the
SHA-256 of the current normalized predictions. If the file has changed,
`evaluate` stops before grading and preserves both the snapshot and the last
published `predictions.normalized.json`. Use a fresh `--output` directory to
continue while you inspect the old snapshot.

Keep the local grading file separate from `evaluate/predictions.normalized.json`.
If both paths name the same file, even through a symbolic or hard link,
choose a different `--output` directory. Evaluation stops before binding
the run or publishing predictions. For a directory, keep the selected Parquet
file, saved split metadata and backing Arrow files separate from both the
latest predictions and the final report. Only the selected split is checked.

Keep the same dataset and split when reusing `--run-id`. If SWE-bench saved
`run.json`, the runner checks the resolved dataset and split before publishing
predictions. Use a fresh ID if the grading source changes, if the runner
cannot read or decode `run.json`, or if the file contains duplicate fields.
Older runs without `run.json` still use the per-instance checks.

For a local `.json`, `.jsonl` or `.parquet` file, keep one dataset row per
instance ID you evaluate. Two rows with the same ID would share one verdict.
If a selected ID is missing or repeated, `evaluate` stops before publishing
predictions or recording a dataset digest. Correct the inputs and retry
with the same ID if this was a new run. Duplicates outside the selection
do not block grading.

SWE-bench collects all instance IDs before filtering rows. If an
`instance_id` is an array or object, even outside the selection,
`evaluate` reports the row number and leaves the latest predictions
untouched. Replace the ID with a string and retry the new run with the
same `--run-id`.

Use each JSON field once within an object. A repeated `test_patch` can
silently replace the grading tests. The runner names the duplicate key
and local dataset before saving a run digest.

Save local JSON arrays and JSONL datasets as UTF-8 without a byte order
mark (BOM). SWE-bench reads each JSONL line as a record. Remove blank
lines and escape line separators inside strings (for example, `\u2028`).
A final newline is fine.
The streaming reader ignores empty chunks, stops at a definite syntax
error without reading the rest of the file, reports JSONL errors with
the original line and character, and rejects non-object rows or scalars.

For new runs using a local `.json`, `.jsonl` or `.parquet` file, the runner
records its SHA-256 in `local-dataset.sha256` in the run log directory.
Changing the file, even at the same path, requires a fresh `--run-id`.
For a local directory containing `<split>.parquet`, the runner checks
the selected file's instance IDs and digest. For example, with
`--subset ./dataset --split dev`, changing `dev.parquet` requires a new
run ID, but changing `test.parquet` does not. Keep the file unchanged
while grading.

For JSON arrays and JSONL, the runner checks IDs and computes the digest
in one pass before grading. It still reads every row, including unselected
ones. A single large record must fit in memory. This does not change how
the SWE-bench harness loads the dataset.

For a split saved with Hugging Face Datasets in `<split>/`, SWE-bench
uses that split when there is no `<split>.parquet`. The runner checks
the selected IDs across shards and records a combined digest of the
saved state, dataset information and backing Arrow files in load order.
Changing those files requires a new run ID. Unrelated cache files and
other splits do not affect the check.

For other local layouts such as `data/test-00000-of-00002.parquet`,
Datasets discovers the split before grading. The runner checks selected
IDs across the split and hashes its backing Arrow files in load order.
Rebuilding the cache with different bytes requires a fresh `--run-id`.
These checks do not establish a digest for Hub datasets or older runs
without one.

Evaluating a single Parquet file requires SWE-bench 5.0.0 or later.
With SWE-bench 4.x, use a local JSON array or JSONL file for `evaluate`.
This version requirement does not apply to `swe-runner run`.

Quote a single Parquet path such as `--subset './cases[1].parquet'` so
the shell passes it literally. The evaluator selects that exact file
and escapes pattern characters in the path passed to SWE-bench. This
also applies to local splits such as `--subset './cases[1]' --split test`.
If the path to `test.parquet` contains pattern characters, the evaluator
records and checks that file directly on subsequent runs. If an
older run used a path with `[`, `?` or `*`, use a fresh `--run-id` to
avoid reusing results from a different file.

When resuming, SWE-bench rereads `run.json` and any saved `report.json`
for the submitted instances. Use UTF-8 without a byte order mark (BOM).
A BOM can interrupt the run or cause a completed instance to count as an
error. If either file starts with a BOM, `evaluate` stops before replacing
the latest predictions. Use a fresh `--run-id` to keep the old run intact.

If the runner cannot decode a saved `report.json` or finds duplicate fields,
it cannot verify the verdict. Use a fresh `--run-id` to regrade the patches
and keep the original run directory for inspection.

For a saved `resolved: true` verdict, any recorded patch flags must show
that the patch existed and applied. Each `FAIL_TO_PASS` or `PASS_TO_PASS`
group present in `tests_status` must have an empty `failure` list. If a
check fails, `evaluate` stops before replacing the latest predictions.
Use a fresh `--run-id` to regrade. Older reports containing only `resolved`
still work.

Only one `evaluate` process can use a given run ID in the same output
directory at a time. A competing evaluation stops before reading saved
verdicts or publishing predictions. Wait for the first command to finish
or choose another `--run-id`. Runs with different IDs in separate processes
can proceed in parallel. Within one Python process only one evaluation may
run at a time because SWE-bench uses a process-wide working directory.
Both the Python API and the CLI stop an overlapping call before resolving
relative inputs, opening the evaluation log or publishing predictions.
The files under `evaluate/.evaluation-locks/` stay in place
after exit. The operating system releases the lock when the process exits.
Leave those files in place while evaluations are running.

When reusing `--run-id`, keep the same patch for each completed instance.
SWE-bench skips instances with a saved `report.json`. Before publishing new
predictions, the runner compares each such instance's `patch.diff` with the
requested patch byte for byte. If the file differs or cannot be verified,
use a new `--run-id` to grade the patch without overwriting the old run.
Instances without a report can still run. SWE-bench writes their
`patch.diff`, instance log, `eval.sh` and test output in place. A retry
requires independent regular files for those existing outputs and for
`run.json`. If you copied a run using hard links, use a fresh run ID or
make independent copies before retrying. A completed instance with a
matching patch can still reuse its saved verdict.

Default evaluation:

```bash
swe-runner evaluate
```

Use UTF-8 with or without a BOM and supply one non-empty patch per `instance_id`.
The runner skips blank mapping keys and list or JSONL records with missing,
blank or non-string IDs. In a JSON mapping,
each usable record must have an instance ID equal to its key. In a JSON array or JSONL file,
an empty patch does not replace a non-empty one. Repeated JSON keys, conflicting
IDs or two non-empty patches for one task stop evaluation before the runner
writes a snapshot or replaces `predictions.normalized.json`. The runner reads JSON
arrays and keyed objects one entry at a time, and JSONL one line at a time.
It keeps usable predictions and tracks object keys (including skipped entries)
to detect duplicates. One large entry can still require substantial memory.
If two patches conflict, the error identifies both records by their one-based
array positions or original JSONL line numbers, including blank lines in the count.

Specify predictions and output:

```bash
swe-runner evaluate \
  --predictions ./output/run/preds.json \
  --output ./output \
  --subset lite \
  --workers 4
```

`evaluate --subset` accepts the built-in aliases `lite`, `verified`, `full`,
and `multilingual`, a custom Hugging Face dataset ID, or a local dataset path.
For a Hub dataset, pass the same `--subset` value to `run` and `evaluate`,
for example `--subset your-org/your-swe-dataset`.
If `<output>/evaluate/your-org/your-swe-dataset/` exists, the harness can
read local data instead. Evaluation stops before publishing predictions.
Choose another `--output` for the Hub dataset or pass the local directory
explicitly with `--subset`. This also applies to expanded aliases such as
`SWE-bench/SWE-bench_Lite` for `lite`. The check follows the harness's
case-insensitive shorthand expansion too. For example, `SWEbench-Lite`
looks in that same directory and `swe_bench` looks in `SWE-bench/SWE-bench`.

Blank and null `model_patch` values are skipped.
If no usable patch remains, `evaluate` reports an input error before calling
the SWE-bench harness.

Numbers in retained predictions, including nested metadata, must be finite.
Evaluation rejects overflow before replacing the normalized predictions.

`evaluate` also validates `--workers` (`>= 1`), `--timeout` (`> 0`),
`--cache-level` (`none`, `base`, `env`, `instance`), non-empty `--subset` and
`--split`, single-component `--run-id` values (no path separators, `..`,
trailing dots, Windows-reserved device names, or surrounding whitespace), and `--namespace` (`none` for local builds, or a
valid Docker image namespace with an optional registry `host[:port]` and
lowercase repository path segments) before creating evaluation logs or
prediction snapshots.

Evaluation preserves the spelling of a decimal namespace port in the range
1–65535, including leading zeros (for example, `registry:05000/team`).
Docker pull mirror ports still require canonical spelling without leading zeros.

To build evaluation images locally:

```bash
swe-runner evaluate --namespace none
```

### Evaluate Options

| Option | Default | Description |
|---|---:|---|
| `--predictions, -p` | `./output/run/preds.json` | Predictions file |
| `--subset, -s` | `lite` | Built-in alias, custom dataset ID, or dataset path |
| `--split` | `test` | Dataset split |
| `--output, -o` | `./output` | Output root; evaluation artifacts go under `evaluate/` |
| `--workers, -w` | `4` | Positive number of SWE-bench evaluation workers (`>= 1`) |
| `--timeout` | `1800` | Positive evaluation timeout per instance, in seconds (`> 0`) |
| `--run-id` | auto-generated | Single-component SWE-bench evaluation run ID |
| `--cache-level` | `env` | Docker cache level: `none`, `base`, `env`, `instance` |
| `--namespace` | `swebench` | Valid Docker image namespace (optional registry `host[:port]` and lowercase repository path segments); `none` builds locally |
| `--verbose, -v` | `false` | Write DEBUG logs |

## `swe-runner matched-usage`

To estimate usage for one attempt per task, compare two or more model labels
in one recorded trace directory. This command reads `<case>/trace*.json` and
prints JSON to stdout. It leaves the traces and CSV reports untouched.

```bash
swe-runner matched-usage --trace-root ./traces --model A --model B
```

Use the exact labels from `trace_model_summary.csv`, including any combined
model names. Select distinct, nonblank labels. A missing model or an empty
case intersection produces an error on stderr and exit code 1.

The command first averages attempts for each model on each case. It then
averages those results across shared cases, giving each case equal weight.
For example, if A spends 110 tokens on a small case and 1,100 on a large one,
its mean is 605 even if it repeats the small case nine times. B spending
100 and 1,000 on those cases averages 550. The existing CSV still weights
each execution equally.

- `coverage` counts cases and executions for each selected model before matching.
- `common_cases` counts case IDs present for every selected model.
- `metrics` reports `input_tokens`, `output_tokens`, `total_tokens` and `steps`.
  Each metric has its own `cases` count and per-model `means`, rounded once
  to two decimal places as strings. If no cases qualify, the means are `null`.

A case qualifies for a metric only if all selected models have a valid
sample for that metric. Totals require input and output from the same
attempt. The trace reader uses the same counting rules as `analyze-traces`,
including zero for missing or blank counts. Usage alone tells you nothing
about whether a patch passed evaluation.

## `swe-runner analyze-traces`

`analyze-traces` reads trace JSON files and exports per-trace details,
per-case summaries, and detailed metric CSVs. It can also use `run_metadata.json`
and OpenClaw profiles to collect traces from session JSONL files. Collection
checks each selected profile. A profile with only a SQLite transcript raises an
error pointing to the SQLite reader, even when other profiles contain JSONL.
Files named `<id>.trajectory.jsonl` are trajectory sidecars, not session
transcripts. They neither contribute usage nor make a SQLite-only profile
readable by the JSONL collector.

An unused profile need not have a sessions directory. If the collector
cannot inspect or list an existing profile, agents or sessions directory,
it reports the path and stops before replacing prior traces or CSVs.

If multiple paths point to the same OpenClaw profile directory, collection
reads it once per invocation. Where available, the collector uses the
directory’s device and inode to recognize aliases even when paths differ
in case or Unicode spelling. Otherwise it compares resolved paths. Traces
keep the first selected path. Distinct profile directories still count
separately even when they contain matching session IDs.

In linked OpenClaw JSONL sessions, `analyze-traces` follows the last entry's
`parentId` chain. If OpenClaw replaces a tool result, only the turns on that
path contribute to the trace and CSV metrics. Flat sessions keep file order.
For linked logs the reader indexes IDs and reads the file a second time.
If links are ambiguous or the file changes during analysis, retry with a
complete, stable copy.

Only `message` entries and legacy rows without a `type` supply prompts,
tool activity and usage. A `custom` entry can select the active branch
through its parent link, but a message it quotes does not add a turn
or change the case ID.

Keep each OpenClaw session in its own JSONL file. If a selected file
contains messages or usage after a second, different session ID, collection
reports the path and stops before writing traces or CSVs. Split the file at
the session headers and retry. A repeated header with the same ID is valid.
A trailing header without a new turn does not start a second conversation,
including in sessions with parent links.

For each OpenClaw turn, `analyze-traces` reads token counts and cost from
one object. If the top-level `usage` contains any recognized token or cost
field, it supplies all measurements for the turn. For example, with
`"usage": {"input": 0}`, both input and output count as zero even if
`message.usage` reports more tokens. If `usage` is missing, empty or
contains only metadata such as `model` or `provider`, the reader uses
`message.usage`.

When reconstructing OpenClaw JSONL, a negative token count is skipped.
The reader tries the next supported name for that count and defaults
to zero if none is usable. An explicit zero still takes precedence.

The JSONL reader accepts content blocks in both `message.content` and
top-level `content` arrays. It uses the prompt's `Issue ID` for time-window
collection and includes tool calls and responses in the trace metrics.
Session totals include assistant tool calls even if the provider omits
usage for that message. Only measured turns produce steps, so a session
can have more calls than the sum across its steps. A session without
any measured turn still produces no trace.
If a user message has blank content, the reader checks other fields
on that message before moving to the next turn. For example, when
`message.content` contains only spaces, an `Issue ID` in `message.text`
still identifies the case. The first nonblank prompt takes precedence.

Direct executable paths count too. For example, `.venv/bin/pytest -q`
counts as a test command and `/usr/bin/git -C src diff` counts as a diff.
Reading a file with `cat .venv/bin/pytest` does not count as a test.
For direct invocations, the counters ignore tool names in arguments.
For example, `rg pytest tests` counts only a search, `pytest -k rg` counts
only a test, and `git diff -- pytest` counts only a diff inspection.
The same rules apply after recognized wrappers. In `env -u pytest /usr/bin/grep pytest README.md`,
`pytest` names a variable and a search pattern. Only the search counts.
A separate command after a pipe or inside `$(...)` still counts.

The diff counter recognizes Git global options such as `-C`, `-c` and
`--no-pager`. For example, `git -C src diff` counts as a diff inspection,
while `git -C diff status` selects a directory named `diff`.

The pytest, git diff and search counters ignore README examples in complete
quoted `cat` heredocs, including those inside `bash -c` and
`docker exec ... bash -lc` scripts. Commands after the delimiter still count,
even between two blocks that reuse it. The reader also counts commands fed
to a shell via `sh <<'DOC'` or a direct pipe such as `cat <<'DOC' | sh`.
Incomplete or expanding heredocs keep the previous heuristic behavior.

For OpenClaw `exec` and `process` results, a signal name or positive signal
number in `details.exitSignal` counts as a failure even when the process
returned no exit code. A result contributes at most one failure to the
session and its step. Boolean values in `exitCode` are ignored.

The JSONL reader skips empty or whitespace-only model and provider labels.
It checks `model`, `modelId`, `runtimeModel`, then `message.model`. For the
provider it checks `provider` then `message.provider`. For each missing
label, it checks the top-level `usage` first, then `message.usage` if that
object supplies the measurements. For example, if `usage.provider` contains
only spaces, the reader can use `message.usage.provider` while keeping
`usage.model`.

New OpenClaw traces list each model once in the order it first appeared.
For example, turns using `b`, `a`, then `b` contribute to the `b;a` row
in `trace_model_summary.csv`. A session using `a` then `b` contributes to `a;b`.
To recover the order in older sorted lists, collect the original JSONL again.

When neither `models` nor `model` provides a name, the exporter uses distinct
nonblank model names from the `steps` array in first-seen order. If `steps`
is missing or is not an array, the model cell stays empty and analysis
continues with the other metrics.

If an OpenClaw JSONL record repeats a field in one object or exceeds
Python's integer conversion or JSON nesting limit, the reader logs
the file and record number, skips that record, and continues. Check
these warnings before comparing token totals because skipped turns
do not contribute to the report.

Concurrent recorders publish each completed session under a distinct `traceN.json` name.
Analysis can run during recording and reads only numbered traces whose contents have
been written and closed. On filesystems without hard links, run the same version of
the recorder across concurrent writers so they share the same reservation protocol.

OpenClaw JSONL traces can share a directory when their original instance IDs
map to the same directory name. Analysis uses the recorded `issue_id` when it
maps back to that directory. Older traces without this information and traces
moved to a differently named directory keep the directory name as their ID.
For sanitized names longer than 255 bytes, the recorder shortens the directory
name and adds a stable digest suffix. Analysis and CSV rows retain the full ID.

`trace_model_summary.csv` groups executions by the reported model and includes distinct
case counts, execution counts, total input/output tokens, and mean tokens/steps per execution.
Counts show each model's case coverage; means weight executions equally. A session using
multiple models stays in its reported model-combination group and is counted once. Traces
without a recorded model use a blank model group.

CSV means, including trimmed means, are rounded from the exact counts
to two decimal places. Ties go to the even hundredth. For example,
107 input tokens over 40 executions give `2.68`.

If an object in a trace JSON file or `run_metadata.json` repeats a field,
analysis stops and reports the file path and field name. Both normal and
`--dry-run` invocations check metadata before collecting sessions. A case
can appear in both `session_ids` and `openclaw_profile_dirs`, but only once
in each object.

Within each case, analysis counts a trace file once even if several names
point to it. A directory link that exposes the same file under the same
recorded ID also counts only once, for both scans and explicit selections.
This covers symbolic links and, on file systems that expose
file IDs, hard links. Separate files with identical contents still count
as separate executions. Explicit file selections resolve a trailing
`..` in the case directory and reuse the first sorted spelling of the
same directory on case-insensitive filesystems.

Case and model summaries count every execution. When a trace JSON file
contains a negative or unreadable count, the detail CSV keeps the value
for diagnosis and the summaries exclude it from the affected statistics.
For example, if the input count is negative, a valid output count still
contributes to the output average. Combined totals and averages require both counts
to be valid in the same execution. Missing and blank counts still default
to zero.

Each instance has a CSV under `trace_details/`. If instance IDs map to the
same filename, the exporter gives the unchanged ID priority and adds a
short hash of the original ID to disambiguate other names. Use the instance ID in
the first column to match a file to its summary row.

When scanning existing traces, the command stops if it cannot list the root
or inspect a case directory. Previous CSVs stay in place. Restore access to
the reported path and rerun the command. An empty directory is still valid.

Keep `trace_details/` and `trace_metrics/` as regular directories. The exporter
rejects symbolic links and junctions there to avoid replacing another report's
CSVs. To relocate a report, link the whole analysis directory instead.

Keep `swe-runner.analyze-traces.log` separate from imported trace JSON
and OpenClaw session files. Before opening an existing log, the command
checks for hard links and symbolic links to the files it will read,
including sessions it must inspect to select the requested window.
Choose a different `--output` if the command reports a conflict.

Keep `--run-metadata` outside the summary and metrics CSV paths and
`trace_details/*.csv`. A real export checks the resolved input before
collection because it also removes detail CSVs for cases no longer selected.
If a generated filename also matches an unrelated file on the output
volume, publication stops and restores the previous report.

The exporter finishes writing all CSVs before replacing the previous report.
Close any program locking a report file before rerunning. If publication fails,
the exporter tries to restore the previous CSVs. If a file cannot be restored,
look in `.trace-csv-backup-*` under the analysis output directory. Do not run
concurrent exports into the same directory.

When collecting sessions, the command reserves the report directory and
checks existing report paths before opening the log or recording traces.
If another writer holds the lock or a report path is blocked, resolve the
conflict and retry. An I/O failure later in the export can still leave
numbered traces. Check the trace directory before collecting again.

The collector reads `exec` arguments as an object or a string containing
one JSON object. It uses `command` first and falls back to `cmd` for a
missing, blank or non-string command. If the string is malformed or has
duplicate keys, the trace retains the tool call and its original arguments
without counting a command. Recollect archived sessions to update metrics.

For each recorded `exec` call, the test, diff and search counters inspect the
script in direct or wrapped shell `-c` commands such as `bash -lc 'pytest -q'`,
`docker exec -w /repo container bash -c 'pytest -q'`, `timeout 120 bash -lc '...'`,
`env FOO=1 sh -c '...'`, or `conda run -n testbed bash -c '...'` (peeling
leading environment assignments and transparent wrappers such as `docker exec`,
`timeout`, `env`, `conda run`, `sudo`, `command`, `nohup`, `nice`, and `stdbuf`,
while ignoring `$0`/trailing operands and lookup probes such as `command -v`).
A quoted search term such as `grep "run pytest here" notes.md` counts as a
search. Shell comments such as `pwd # pytest -q` do not count as tests.
Commands on the next line still count. Outside quotes, an unescaped backslash
immediately followed by a newline joins the lines without adding a space. For
example, splitting `git diff` after the space preserves the diff count.

A redirect can follow a command without a space. For example, `pytest>log`,
`git diff>patch` and `rg<log FAIL` count once each, while `echo>log pytest`
and `cat > pytest` do not count as test runs. These heuristics do not
establish that a test passed.

Approximate tool-output token metrics use `cl100k_base` and count literal
tokenizer markers, such as `<|endoftext|>`, as ordinary text.
Only tool output from selected sessions needs the tokenizer. Before going
offline, run `python -c 'import tiktoken; tiktoken.get_encoding("cl100k_base")'`
in the runner environment to populate the cache for that user.

Trace files must contain UTF-8 JSON objects. Unreadable files, symlink loops
or path-resolution failures, invalid JSON,
over-nested trace JSON, and non-object roots are reported as analysis errors
with the affected path. Over-nested run metadata is reported the same way with
the metadata path. Boolean values in numeric usage or metric fields are
excluded from integer summaries rather than counted as `0` or `1`.

Malformed timestamps in session entries emit a warning and use another supported
timestamp field when available. The CLI accepts `now` as a window bound.
OpenClaw traces and Headroom SQLite evidence treat a saved `now` as an
invalid time and try the next recorded field. Entries without a usable time
keep their messages and token usage. Explicit analysis bounds are still
validated.
Window selection uses the first timestamped assistant step. If no step has a
usable time, the first valid timestamp on a matching session header is used
instead. Both endpoints are inclusive. Sessions without either clock remain
eligible, and explicit session IDs still bypass the window.

Analyze existing traces:

```bash
swe-runner analyze-traces \
  --trace-root ./traces \
  --output ./output
```

Infer the trace window and OpenClaw profiles from run metadata:

```bash
swe-runner analyze-traces \
  --run-metadata ./output/run/run_metadata.json \
  --output ./output
```

With run metadata, the default `--end now` uses the recorded end plus ten
seconds when available. Letter case and surrounding spaces do not change
that choice. Pass an explicit timestamp to override the recorded end.

Specify OpenClaw profiles explicitly:

```bash
swe-runner analyze-traces \
  --run-metadata ./output/run/run_metadata.json \
  --openclaw-profiles-dir ./output/run/openclaw-profiles
```

When `--openclaw-profiles-dir` is passed with `--run-metadata`, trace collection
scans that directory instead of the `openclaw_profile_dirs` paths recorded in
`run_metadata.json`, while keeping the recorded `session_ids` and instance
bindings.

If a redo records a new session ID without its profile path and other
instances retain their paths, `analyze-traces` looks up the run-local
profile by its instance marker. This keeps the new session in the report
even when two IDs such as `org/repo` and `org-repo` share a directory name
before the runner adds a suffix. Recorded paths still take precedence.

With `--run-metadata`, keep one transcript per bound session ID in the
selected profiles. If two files match the same binding, collection reports
both paths before writing any numbered traces or replacing CSVs. Move
backup copies outside the scanned profiles and retry. Time-window scans
without metadata still count distinct profiles separately.

The recorder reads each selected transcript again to build its trace.
In both time-window and run-metadata scans, a changed session ID or a
transcript that no longer qualifies stops collection before any new
numbered traces are published or CSVs are replaced. Wait for profile
updates to finish and retry. The failed read leaves no extra copy of
an earlier session for a later full-directory analysis (without
`--start` or `--run-metadata`) to count.

`--openclaw-profiles-dir` and `--end` require `--start` or `--run-metadata`.
Both normal and `--dry-run` invocations reject invalid collection options before
creating output directories, writing logs, or analyzing existing traces.

`analyze-traces` also validates `--output`, `--trace-root`,
`--openclaw-profiles-dir`, `--run-metadata`, and recorded
`openclaw_profile_dirs` entries before setting up logs, collecting sessions,
or exporting CSVs (including in `--dry-run`): paths must be non-empty and free
of control characters, directory targets and their existing ancestors cannot be
non-directories, leading `~` paths require an available home directory, and
relative `./~/...` paths and literal spaces are preserved.

### Analyze Options

| Option | Default | Description |
|---|---:|---|
| `--trace-root` | `<output>/analyze-traces/traces` | Trace JSON root directory |
| `--output, -o` | `./output` | Output root |
| `--trim-ratio` | `0.1` | Finite numeric tail trim ratio in `[0, 0.5)` (rejects booleans, non-numeric values, non-finite floats, and out-of-range integers including arbitrarily large integers with an analysis error instead of `OverflowError`/`ValueError`). Both normal and dry runs reject invalid values before writing logs or collecting traces. |
| `--openclaw-profiles-dir` | inferred from `--run-metadata` | OpenClaw local profiles directory (requires `--start` or `--run-metadata`) |
| `--start` | none | Trace collection window start, ISO-8601 or epoch |
| `--end` | `now` | Trace collection window end (requires `--start` or `--run-metadata`) |
| `--run-metadata` | none | `run_metadata.json` produced by `run` |
| `--dry-run` | off | Preview the collection plan, trace root and all four report locations as JSON, including `planned_report_paths.model_summary_csv`. Writes no files. |

## `swe-runner token-report`

The report counts one active SQLite store per original instance ID. After
`--redo`, a marked profile supersedes an unmarked directory with the same
normalized name, unless `run_metadata.json` identifies another owner for
that directory. Other legacy profiles keep their directory names. Distinct
marked IDs remain separate even when their normalized names match.

If two instance IDs claim a retained legacy profile, or the metadata
selects two installed profiles for the same instance, `token-report` stops
before replacing the report. Check `openclaw_profile_dirs` in
`run_metadata.json` and keep one verified directory per instance.

If the runner cannot list the agents or check a possible SQLite store in
an active profile, it stops before creating or replacing the report.
Check directory permissions and symbolic links, then retry. An agent
without a store still contributes no usage.

Choose a separate report path such as `--output report.json`. The report
cannot replace the run's `run_metadata.json` or write a profile's
`.swe-runner-instance-id`, even in a legacy profile without a marker.
SQLite also reserves the database filename with `-wal`, `-shm` and
`-journal` appended. Do not use these paths for a report or its parent
directory, even when the files are absent.
Save reports outside the profiles directory or directly in its root.
Creating a visible subdirectory there would add an empty profile to the next scan.

For OpenClaw transcripts with compressed turns (`event_json` is NULL and
`event_zstd` holds the payload), run `token-report` on Python 3.14 or later
with the standard `compression.zstd` module. The reader checks the recorded
UTF-8 byte count and limits both the frame and decoded event to 4 MiB.
If the decoder is unavailable or the frame fails validation, the command
stops before replacing the report. Retry with a supported interpreter or
restore the original store. Plain JSON rows still work on Python 3.12+.

For SQLite transcripts, `token-report` counts assistant usage only in
`message` events and older entries without a `type` field. An event marked
`custom` can quote a reply without adding a request. Two turns with the
same usage still count separately.

If a SQLite event repeats a field used to select a billed message or read
its usage, `token-report` stops and identifies the store and field. The
same check applies to the session aggregate. Repeated fields in unrelated
tool payloads do not affect accounting.

When the runtime events table has a `session_id` column, only aggregates
from the billed session can confirm or contradict its turn totals.
Session IDs must match as exact text, including case and trailing spaces.
For example, an aggregate for `Run-A` cannot confirm usage for `run-a`
even if the column uses SQLite's `NOCASE` collation.
If only other sessions have aggregates, the instance appears in
`instances_without_aggregate`. A disagreement within the billed session
still produces a report and a nonzero exit. Stores without that column
retain the store-wide check. This check also applies when there are no
billed turns, so missing turns cannot hide nonzero usage. Multiple billed
sessions remain an error.

`token-report` validates `--arm` (non-empty and free of control characters),
`--profiles-dir` (non-empty, free of control characters, and not a regular
file, broken symlink, symlink loop, or path under a non-directory ancestor),
and `--output` (non-empty, free of control characters, directory syntax,
symlink loops, non-directory parents including resolved symlink targets, or
existing non-regular files such as directories) before scanning SQLite stores
or writing `report.json`. Leading `~` paths require an
available home directory and are rejected when home is empty or unavailable;
relative paths such as `./~/...` stay under the current working directory, and
literal spaces in paths are preserved.

## Output Layout

The default output root is `./output`. Each command writes to its own subdir:

```text
output/
├── run/
│   ├── preds.json
│   ├── run_metadata.json
│   ├── swe-runner.run.log
│   ├── results/
│   │   └── <instance_id>.json
│   ├── input-manifests/
│   │   └── instance-<prefix>--<id-sha256>/input_manifest.json
│   ├── openclaw-profiles/
│   │   └── <instance_id>/
│   ├── openclaw-errors/
│   │   └── <instance_id>.log
│   ├── openclaw-tokenless-evidence/
│   │   └── <instance_id>.json
│   └── openclaw-headroom-evidence/
│       └── <instance_id>.json
├── evaluate/
│   ├── swe-runner.evaluate.log
│   ├── <model>.<run_id>.json
│   ├── prediction-inputs/<sha256>.json
│   ├── predictions.normalized.json
│   └── logs/run_evaluation/<run_id>/<model>/<instance_id>/
└── analyze-traces/
    ├── swe-runner.analyze-traces.log
    ├── traces/
    │   └── <instance_id>/trace*.json
    ├── trace_details/
    │   └── <instance_id>.csv
    ├── trace_metrics/
    │   └── trace_metrics.csv
    ├── trace_summary.csv
    └── trace_model_summary.csv
```

Important files:

| File | Description |
|---|---|
| `run/preds.json` | Predictions file consumable by SWE-bench evaluation |
| `run/results/*.json` | Per-instance run summaries, written for successes and failures |
| `run/run_metadata.json` | Run timing, agent, worker, instance, and collector metadata mappings (see below) |
| `run/input-manifests/*/input_manifest.json` | Per-instance input snapshot with dataset row, settings, prompt hash, resource records, and runner info |

Manifest directories include a bounded readable prefix and the full SHA-256 of
the raw instance ID. Different IDs remain distinct even when their display names
normalize to the same component or differ only by case; the payload retains the
exact ID. Use the recorded `input_manifest_path` / `manifest_path` to locate files.
New writes use this convention; older recorded paths remain valid and no legacy
directories are removed automatically.

Manifest redaction (`swe_runner.run.io.manifest_records`) scrubs expanded
credential keys (`jwt`/`jwts`, `session_key`, `master_key`, `app_key`,
`consumer_key`, `tls_key`, `ssl_key`, `hmac_key`, `aws_access_key_id`,
`secret_access_key`), embedded URL userinfo (`scheme://user:pass@host` ->
`scheme://<redacted>@host`), inline sensitive `KEY=VALUE` assignments, and
HTTP `Bearer`/`Basic` auth headers while preserving safe config fields such as
`max_tokens`, `auth_mode`, and credential-free URLs. Manifest file hashing and
redacted JSON reads open regular files with `O_NOFOLLOW | O_NONBLOCK`, verify
opened-FD `(st_dev, st_ino)` identity, enforce a 16 MiB cap on redacted JSON
inputs (logging `INPUT_MANIFEST_JSON_REDACTION_FAILED` on rejection), reject
non-finite floats in canonical JSON, hash lone UTF-8 surrogates deterministically,
sort directory tree entries by canonical POSIX relative paths, and skip both
symlinks and Windows NTFS directory junctions.
| `run/openclaw-profiles/` | OpenClaw local per-instance profiles and session artifacts |
| `run/openclaw-errors/*.log` | Per-instance stdout/stderr for failed OpenClaw turns, non-zero local exits and timeout diagnostics (including partial output) for watchdog timeouts; colliding or overlong stems use bounded SHA-256 suffixes (exact path in `openclaw_error_log` inside `run/results/*.json`) |
| `run/openclaw-tokenless-evidence/*.json` | Configuration and runtime evidence for `--tokenless` runs, including partial-output hook markers captured on watchdog timeouts (collision-safe filenames; exact path in `metadata.openclaw_tokenless_evidence_path`) |
| `run/openclaw-headroom-evidence/*.json` | Configuration and proxy-delta evidence for `--headroom` runs, including counter deltas captured on watchdog timeouts (collision-safe filenames; exact path in `metadata.openclaw_headroom_evidence_path`) |
| `evaluate/<model>.<run_id>.json` | SWE-bench evaluation summary report |
| `evaluate/prediction-inputs/<sha256>.json` | Exact normalized predictions passed to the harness. The evaluation log records the path and run ID. |
| `evaluate/predictions.normalized.json` | Latest published normalized predictions, for compatibility |
| `analyze-traces/trace_details/*.csv` | Per-trace basic metrics |
| `analyze-traces/trace_summary.csv` | Per-instance summary metrics |
| `analyze-traces/trace_model_summary.csv` | Token budgets and case coverage grouped by model |
| `analyze-traces/trace_metrics/trace_metrics.csv` | Detailed trace, tool-call, and token metrics |

`run/run_metadata.json` keeps all 13 `RUN_METADATA_CORE_KEYS` (`started_at_ns`,
`ended_at_ns`, `started_at`, `ended_at`, `agent_name`, `agent_names`,
`workers`, `instance_ids`, `instance_count`, `attempt_count`, `succeeded`,
`failed`, `run_count`) authoritative. If a metadata collector emits a colliding
top-level key, `swe-runner` ignores that collector mapping and logs a
`RUN_METADATA_RESERVED_KEY_IGNORED` warning in `run/swe-runner.run.log`
(`RUN_METADATA_RESERVED_KEY_IGNORED key=<name>`). Blank or non-string metadata
mapping entries, blank or non-string top-level mapping keys, and empty mappings
are omitted on both first-run writes and merges.

## Project Structure

```text
src/swe_runner/
├── cli.py                  # Typer CLI entry point
├── cli_commands.py         # CLI command handlers and settings assembly
├── agents/                 # Agent adapter abstraction, registry, and built-in adapters
│   ├── cosh/
│   └── openclaw/
├── common/                 # Pydantic models, logging, and dataset aliases
├── run/                    # run workflow
│   ├── dataset.py          # Dataset loading and filtering
│   ├── session.py          # run session entry point
│   ├── execution/          # Concurrent scheduling and single-instance lifecycle
│   ├── io/                 # results, metadata, manifests, and report output
│   ├── prompting/          # Prompt and external resource loading
│   └── workspace/          # Docker, git, patch, and workspace rules
├── evaluation/             # SWE-bench evaluation wrapper
└── trace_extraction/       # OpenClaw trace collection, reconstruction, analysis, and export
```

## Development

Run tests:

```bash
uv run --group dev pytest
uv run --group dev pytest tests/unit/cli/test_cli.py
```

Static checks:

```bash
uv run --group dev ruff check src tests
uv run --group dev mypy src/swe_runner
```

Format:

```bash
uv run --group dev ruff format src tests
```

## Troubleshooting

### Docker Is Unavailable

```bash
docker info
```

Make sure the Docker daemon is running and the current user can access it.

For `evaluate` without an explicit `DOCKER_HOST`, check `docker context show`.
The runner checks `DOCKER_CONTEXT` first, then the active client config
(`$DOCKER_CONFIG/config.json`, default `~/.docker/config.json`). For the
`rootless` context it uses the existing `/run/user/<uid>/docker.sock` for that
evaluation only. A relative `DOCKER_CONFIG` is anchored before switching to
the output directory. If it has no config file or context override, the
default context applies. Set `DOCKER_HOST` explicitly for a custom endpoint.

During `evaluate`, the runner temporarily patches SWE-bench's container copy
helper to normalize tar archive entries to `root:root` (`uid=0`, `gid=0`) for
rootless Docker compatibility and restores the original SWE-bench hooks when
evaluation exits or raises. Container destinations are validated as absolute
POSIX paths (rejecting empty, relative, root `/`, trailing-slash, `.`/`..`,
and control-character paths) and missing or invalid local sources fail before
Docker is called; parent directories are created with an argv list
(`mkdir -p -- <parent>`, preserving spaces and leading `-` characters without
shell splitting), and non-zero `exec_run` exit codes or a `False`
`put_archive` result raise `RuntimeError` with diagnostic details.

### Low Disk Space

SWE-bench images, containers, and workspaces can use substantial disk space.
Check available space:

```bash
df -h
```

Clean Docker cache:

```bash
docker system prune -a
```

### Agent Executable Not Found

```bash
which cosh
which openclaw
```

Make sure the selected agent CLI is installed and visible on the current
shell's `PATH`.

### HuggingFace or Docker Pulls Are Slow

Configure HuggingFace caching, Docker registry mirrors, or use
`--docker-pull-registry` to select the image pull source.

### OpenClaw Local Fails

Check:

- `which openclaw`
- `OPENCLAW_CONFIG_PATH`
- `~/.openclaw/openclaw.json`
- `output/run/openclaw-profiles/<profile_dir>/openclaw.json` (find the exact
  `<profile_dir>` via `openclaw_profile_dirs` in `output/run/run_metadata.json`)
- `output/run/results/*.json` (inspect `error`, `openclaw_returncode`,
  `openclaw_error_log`, and `metadata.openclaw_tokenless_evidence_path` /
  `metadata.openclaw_headroom_evidence_path`)
- `output/run/openclaw-errors/` (use the exact file from `openclaw_error_log`;
  colliding or overlong sanitized stems receive bounded SHA-256 fallback
  filenames instead of overwriting `<stem>.log`, and symlinked `output_dir` or
  `openclaw-errors/` directories are skipped)
- `output/run/openclaw-tokenless-evidence/` and
  `output/run/openclaw-headroom-evidence/` when `--tokenless` or `--headroom`
  was requested (use the paths in `metadata` from `output/run/results/*.json`)

How to distinguish failure types:

- **Watchdog timeout vs. non-zero exit**: Watchdog timeouts record
  `openclaw_returncode: "timeout"` in `output/run/results/*.json`, save the
  timeout message and any captured partial output to `openclaw_error_log`, and
  still emit requested `--tokenless` / `--headroom` evidence files and metadata
  (if evidence collection itself failed, `metadata` records
  `openclaw_tokenless_evidence_error` or `openclaw_headroom_evidence_error`).
  Non-zero CLI exits record a numeric `openclaw_returncode` alongside
  `openclaw_error_log`.
- **Fast-fail CLI path or instance ID validation (`ValueError`)**: Invalid
  `cli_path` values (blank strings, control characters, bare `~`, `.`/`..`,
  trailing-separator paths, or explicit paths to an existing directory such as
  `./openclaw`) fail immediately with `ValueError` when constructing
  `OpenClawAdapter`, distinct from a missing executable on `PATH` (bare command
  names like `openclaw` still resolve via `PATH`). Untrimmed `instance_id`
  values (leading/trailing whitespace) and unsafe IDs fail fast with
  `ValueError` in `prepare()` before Docker image pulls, recording a
  `Prepare error:` in `output/run/results/*.json` with no `openclaw_returncode`
  or `openclaw-errors/` log.

The OpenClaw adapter does not mutate the base config file. It copies the base
config and modifies only the per-instance profile config.

## License

This project is licensed under the Apache License 2.0. See [LICENSE](LICENSE).

## Acknowledgements

- [SWE-bench](https://www.swebench.com/)
- [SWE-bench official evaluation harness](https://github.com/SWE-bench/SWE-bench)
